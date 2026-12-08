"""翻译流水线：一页从生肉到熟肉。

旧实现是一段 200 行的直线代码（检测→OCR→翻译→遮罩→渲染全部写在一个函数里），
想加一步或跳过一步都只能改这里。现在它只做三件事：

1. 打开图片，按设置投影出 `StagePlan`（stage 内不读数据库）；
2. 交给 `PipelineRunner` 跑 stage 列表（默认见 `stages_impl.default_stages`）；
3. 保存结果，把统计写回调用方传进来的 `stats`。

扩展点：`pipeline.runner.add_stage(...)` / `add_hook(Hook("after_translate", fn))`。
"""
import logging
from concurrent.futures import ThreadPoolExecutor

from PIL import Image

from .config import config
from .detector import SaberDetector
from .ocr import SaberOCR
from .stages import (DetectPlan, Hook, MaskPlan, OcrPlan, PageContext, PipelineRunner,
                     RenderPlan, StagePlan, TranslatePlan)
from .stages_impl import apply_auto_font_sizes, default_stages
from .translator import _is_failed_result as _is_failed_translation
from .translator import translate_batch_text

logger = logging.getLogger("SaberPipeline")

# 兼容旧名字（外部/测试可能引用）
_apply_auto_font_sizes = apply_auto_font_sizes


class SaberPipeline:
    def __init__(self):
        self.detector = SaberDetector()
        self.ocr = SaberOCR()
        # Translator is module based
        # Inpainter is module based
        # Renderer is module based
        self.runner = PipelineRunner(default_stages(self.detector, self.ocr))

    # ---------------- 扩展点 ----------------

    def add_stage(self, stage):
        """在流水线末尾加一步（返回 self 便于链式调用）。"""
        self.runner.add_stage(stage)
        return self

    def add_hook(self, event, func, name=""):
        """注册阶段钩子：`pipeline.add_hook("after_translate", my_hook)`。"""
        self.runner.add_hook(Hook(event, func, name=name))
        return self

    def stage_names(self):
        return self.runner.stage_names()

    # ---------------- 参数投影 ----------------

    def build_stage_plan(self, *, target_language='zh', detector_key='default',
                         translator_key=None, api_key=None, model_name=None,
                         glossary="", enabled=("detect", "ocr", "translate", "mask", "render")):
        """把当前设置投影成 StagePlan（唯一读数据库的地方）。"""
        provider = translator_key or config.model_provider
        return StagePlan(
            detect=DetectPlan(
                model_key=detector_key,
                expand_global=config.detect_expand_global,
                expand_top=config.detect_expand_top,
                expand_bottom=config.detect_expand_bottom,
                expand_left=config.detect_expand_left,
                expand_right=config.detect_expand_right,
            ),
            ocr=OcrPlan(model_key=detector_key),
            mask=MaskPlan(use_lama=bool(config.use_lama),
                          dilate_size=config.mask_dilate_size,
                          box_expand_ratio=config.mask_box_expand_ratio),
            render=RenderPlan(auto_font=bool(config.render_auto_font),
                              font_min=config.render_font_min,
                              font_max=config.render_font_max),
            translate=TranslatePlan(provider=provider,
                                    api_key=api_key if api_key is not None else config.api_key,
                                    model=model_name if model_name is not None else config.model_name,
                                    base_url=config.base_url,
                                    pair=("ja", target_language or "zh"),
                                    glossary=glossary or "",
                                    rpm_limit=config.rpm_limit,
                                    max_retries=config.max_retries,
                                    item_retries=config.translate_item_retries),
            enabled=tuple(enabled),
        )

    # ---------------- 主流程 ----------------

    def process_image(self, image_path, output_path,
                      target_language='zh',
                      detector_key='default',
                      translator_key=None, # e.g. 'siliconflow'
                      api_key=None,
                      model_name=None,
                      glossary="",
                      stats=None):
        """把一页从生肉处理成熟肉。

        stats：可选字典，调用方传进来后会被填入这一页的统计
        （bubbles / failed_bubbles / translated_ok），用于"这页要不要重试"的判断。
        """
        logger.info("Processing image: %s", image_path)

        # 1. Load Image
        try:
            image = Image.open(image_path).convert("RGB")
        except Exception as e:
            logger.error("Failed to load image: %s", e)
            return False

        plan = self.build_stage_plan(target_language=target_language, detector_key=detector_key,
                                     translator_key=translator_key, api_key=api_key,
                                     model_name=model_name, glossary=glossary)
        ctx = PageContext(image=image, source_path=str(image_path), output_path=str(output_path),
                          stats=stats if stats is not None else {})
        ctx = self.runner.run_page(ctx, plan)

        if not ctx.ok:
            logger.error("流水线失败: %s", ctx.error)
            return False

        # 没有气泡：原图直接当结果（与旧行为一致）
        if ctx.cache.get("no_bubbles"):
            logger.warning("No bubbles detected, keeping original image.")
            image.save(output_path)
            return True

        final_image = ctx.cache.get("final")
        if final_image is None:
            logger.error("流水线没有产出成图")
            return False

        logger.info("Saving to %s", output_path)
        final_image.save(output_path)
        return True

    def process_chapter_batch(self, page_pairs, *,
                              target_language='zh',
                              detector_key='default',
                              translator_key=None,
                              api_key=None,
                              model_name=None,
                              glossary="",
                              max_bubbles_per_batch: int = 100,
                              max_pages_per_batch: int = 15,
                              progress_cb=None,
                              cancel_check=None):
        """低 RPM 适配：把多页气泡合并为极少次批量翻译请求，并与 GPU 消字并行执行。

        逐页产出 `(src_path, dst_path, ok, stats)`，调用方可按原有清单逻辑记录每页状态。
        """
        base_plan = self.build_stage_plan(
            target_language=target_language, detector_key=detector_key,
            translator_key=translator_key, api_key=api_key,
            model_name=model_name, glossary=glossary,
        )
        detect_ocr_plan = base_plan.with_missing(enabled=("detect", "ocr"))
        mask_plan = base_plan.with_missing(enabled=("mask",))
        render_plan = base_plan.with_missing(enabled=("render",))
        trans_plan = base_plan.translate

        chunk_entries = []      # list of (src_path, dst_path, PageContext, text_blocks)
        chunk_bubbles = 0

        def _flush_chunk():
            nonlocal chunk_entries, chunk_bubbles
            if not chunk_entries:
                return []
            entries = chunk_entries
            chunk_entries = []
            chunk_bubbles = 0

            flat_texts = []
            flat_refs = []      # (entry_idx, block)
            for idx, (_src, _dst, pctx, text_blocks) in enumerate(entries):
                for block in text_blocks:
                    flat_texts.append(block.original_text)
                    flat_refs.append((idx, block))

            if progress_cb and flat_texts:
                progress_cb(
                    f"  - 低RPM合并翻译: {len(entries)} 页共 {len(flat_texts)} 个气泡（1次请求 + 并行消字）"
                )

            def _run_masks():
                for _src, _dst, pctx, _tb in entries:
                    if cancel_check and cancel_check():
                        return
                    self.runner.run_page(pctx, mask_plan)

            translated_results = None
            trans_error = None
            with ThreadPoolExecutor(max_workers=1) as pool:
                mask_future = pool.submit(_run_masks)
                if flat_texts:
                    try:
                        translated_results = translate_batch_text(
                            flat_texts,
                            target_language=trans_plan.pair[1],
                            model_provider=trans_plan.provider,
                            api_key=trans_plan.api_key,
                            model_name=trans_plan.model,
                            custom_base_url=trans_plan.base_url,
                            rpm_limit_translation=trans_plan.rpm_limit,
                            max_retries=trans_plan.max_retries,
                            glossary=trans_plan.glossary,
                            item_retries=trans_plan.item_retries,
                            batch_retry=True,
                        )
                    except Exception as error:      # noqa: BLE001
                        trans_error = error
                        logger.error("跨页合并翻译失败: %s", error)
                mask_future.result()

            if cancel_check and cancel_check():
                return []

            per_page_failed = [0] * len(entries)
            per_page_total = [len(tb) for _s, _d, _c, tb in entries]
            if trans_error is not None or translated_results is None:
                for entry_idx, block in flat_refs:
                    block.translated_text = getattr(block, "original_text", "") or ""
                    block.translation_successful = False
                    per_page_failed[entry_idx] += 1
            else:
                for pos, (entry_idx, block) in enumerate(flat_refs):
                    trans_text = translated_results[pos] if pos < len(translated_results) else "【翻译失败】"
                    if _is_failed_translation(trans_text):
                        block.translated_text = getattr(block, "original_text", "") or ""
                        block.translation_successful = False
                        per_page_failed[entry_idx] += 1
                    else:
                        block.translated_text = trans_text
                        block.translation_successful = True

            outcomes = []
            for idx, (src_path, dst_path, pctx, _tb) in enumerate(entries):
                if cancel_check and cancel_check():
                    break
                total_b = per_page_total[idx]
                failed_b = per_page_failed[idx]
                pctx.stats["bubbles"] = total_b
                pctx.stats["failed_bubbles"] = failed_b
                pctx.stats["translated_ok"] = max(0, total_b - failed_b)
                if not pctx.ok:
                    outcomes.append((src_path, dst_path, False, dict(pctx.stats)))
                    continue
                pctx = self.runner.run_page(pctx, render_plan)
                final_image = pctx.cache.get("final") if pctx.ok else None
                if final_image is None:
                    outcomes.append((src_path, dst_path, False, dict(pctx.stats)))
                    continue
                try:
                    final_image.save(dst_path)
                    outcomes.append((src_path, dst_path, True, dict(pctx.stats)))
                except Exception as error:      # noqa: BLE001
                    logger.error("保存渲染图失败 %s: %s", dst_path, error)
                    pctx.stats["save_error"] = str(error)
                    outcomes.append((src_path, dst_path, False, dict(pctx.stats)))
            return outcomes

        for src_path, dst_path in page_pairs:
            if cancel_check and cancel_check():
                break
            try:
                image = Image.open(src_path).convert("RGB")
            except Exception as error:      # noqa: BLE001
                logger.error("Failed to load image: %s", error)
                yield (src_path, dst_path, False, {"load_error": str(error)})
                continue

            pctx = PageContext(image=image, source_path=str(src_path),
                               output_path=str(dst_path), stats={})
            pctx = self.runner.run_page(pctx, detect_ocr_plan)
            if not pctx.ok:
                yield (src_path, dst_path, False, dict(pctx.stats))
                continue
            if pctx.cache.get("no_bubbles"):
                image.save(dst_path)
                yield (src_path, dst_path, True, dict(pctx.stats))
                continue

            text_blocks = []
            for block in pctx.blocks:
                if getattr(block, "original_text", "").strip():
                    text_blocks.append(block)
                else:
                    block.translated_text = ""
                    block.translation_successful = False

            if not text_blocks:
                image.save(dst_path)
                yield (src_path, dst_path, True, dict(pctx.stats))
                continue

            if chunk_entries and (chunk_bubbles + len(text_blocks) > max_bubbles_per_batch
                                  or len(chunk_entries) >= max_pages_per_batch):
                for outcome in _flush_chunk():
                    yield outcome
                if cancel_check and cancel_check():
                    break

            chunk_entries.append((src_path, dst_path, pctx, text_blocks))
            chunk_bubbles += len(text_blocks)

        if not (cancel_check and cancel_check()):
            for outcome in _flush_chunk():
                yield outcome
