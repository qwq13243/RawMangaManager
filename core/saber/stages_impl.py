"""内置 stage：把原来的五个步骤搬进来（代码逻辑与旧 `process_image` 一致）。

每个 stage 只做一件事，参数从 `StagePlan` 拿（**不读数据库**），中间结果放在 `PageContext`。
想加一步（译文润色、水印、对比检查）就加一个 Stage；想跳过一步就改 `StagePlan.enabled`。
"""
from __future__ import annotations

import logging

from .detector import expand_coordinates
from .inpainter import inpaint_bubbles
from .renderer import render_bubbles_unified
from .translator import _is_failed_result as _is_failed_translation
from .translator import translate_batch_text
from .stages import PageContext, StagePlan

logger = logging.getLogger("SaberPipeline.stages.impl")


def apply_auto_font_sizes(blocks, size_min: int = 14, size_max: int = 42, enabled: bool = True) -> None:
    """按气泡尺寸给每个 block 计算字号。

    旧实现里自适应字号的调用点只在 re_render_with_states(auto_font_size=True) 分支，
    主流程永远用 DEFAULT_FONT_SIZE=20，导致大图上文字小到看不清。这里把它接回主流程，
    并且只在我们真的把"原文字"画回去（翻译失败）时才允许更小/更大的范围。
    """
    if not enabled:
        return
    try:
        from .renderer import calculate_auto_font_size
    except Exception:      # noqa: BLE001
        return
    for block in blocks:
        text = getattr(block, "translated_text", "") or ""
        if not text.strip():
            continue
        try:
            x1, y1, x2, y2 = block.xyxy
            width, height = max(1, x2 - x1), max(1, y2 - y1)
            direction = getattr(block, "text_direction", "vertical")
            size = calculate_auto_font_size(text, width, height, direction)
            if size:
                block.font_size = max(int(size_min), min(int(size_max), int(size)))
        except Exception:      # noqa: BLE001
            logger.debug("自动字号计算失败", exc_info=True)


class DetectStage:
    """气泡检测 + 边框扩展。"""

    name = "detect"
    hook_before = "before_detect"
    hook_after = ""

    def __init__(self, detector) -> None:
        self.detector = detector

    def run(self, ctx: PageContext, plan: StagePlan) -> PageContext:
        logger.info("Detecting bubbles...")
        det_result = ctx.cache.get("det_result")
        if det_result is None:
            if hasattr(self.detector, "detect_with_plan"):
                det_result = self.detector.detect_with_plan(
                    ctx.image,
                    model_key=plan.detect.model_key,
                    detect_size=plan.detect.detect_size,
                )
            else:
                det_result = self.detector.detect(ctx.image)
            ctx.cache["det_result"] = det_result
        blocks = list(getattr(det_result, "blocks", []) or [])
        ctx.det_mask = getattr(det_result, "mask", None)
        ctx.blocks = blocks
        logger.info("Detected %d bubbles.", len(blocks))

        if not blocks:
            ctx.cache["no_bubbles"] = True
            return ctx

        im_w, im_h = ctx.image.size
        coords = [block.xyxy for block in blocks]
        # 保留扩展前的紧凑框供 OCR 裁剪，避免整体扩展带入气泡边框或相邻行文字
        for block, raw_box in zip(blocks, coords):
            block.ocr_xyxy = tuple(raw_box)
        expanded = expand_coordinates(
            coords, im_w, im_h,
            expand_ratio=plan.detect.expand_global,
            expand_top=plan.detect.expand_top,
            expand_bottom=plan.detect.expand_bottom,
            expand_left=plan.detect.expand_left,
            expand_right=plan.detect.expand_right,
        )
        for index, block in enumerate(blocks):
            block.xyxy = expanded[index]
        return ctx


class OcrStage:
    """批量气泡 OCR（若引擎支持 recognize_batch 则整页批处理，否则退回逐条识别）。"""

    name = "ocr"
    hook_before = ""
    hook_after = "after_ocr"

    def __init__(self, ocr) -> None:
        self.ocr = ocr

    def run(self, ctx: PageContext, plan: StagePlan) -> PageContext:
        cancel_check = ctx.cache.get("cancel_check")
        if cancel_check and cancel_check():
            ctx.cache["cancelled"] = True
            return ctx
        valid_blocks = []
        crops = []
        im_w, im_h = ctx.image.size
        for block in ctx.blocks:
            tight_box = getattr(block, "ocr_xyxy", None)
            x1, y1, x2, y2 = tight_box if tight_box is not None else block.xyxy
            if x2 <= x1 or y2 <= y1:
                block.original_text = ""
                block.text = ""
                continue
            pad = 2 if tight_box is not None else 0
            cx1 = max(0, int(x1) - pad)
            cy1 = max(0, int(y1) - pad)
            cx2 = min(im_w, int(x2) + pad)
            cy2 = min(im_h, int(y2) + pad)
            if cx2 <= cx1 or cy2 <= cy1:
                block.original_text = ""
                block.text = ""
                continue
            valid_blocks.append(block)
            crops.append(ctx.image.crop((cx1, cy1, cx2, cy2)))

        if crops:
            if hasattr(self.ocr, "recognize_batch"):
                texts = self.ocr.recognize_batch(crops)
            else:
                texts = [self.ocr.recognize(crop) for crop in crops]
            for index, (block, text) in enumerate(zip(valid_blocks, texts)):
                block.original_text = text
                block.text = text      # 兼容旧字段
                logger.debug("Bubble %d OCR: %s", index, text)

        ctx.ocr = [getattr(block, "original_text", "") for block in ctx.blocks]
        return ctx


class TranslateStage:
    """批量翻译 + 失败条目计数（失败时保留原文，不写占位符）。"""

    name = "translate"
    hook_before = "before_translate"
    hook_after = "after_translate"

    def run(self, ctx: PageContext, plan: StagePlan) -> PageContext:
        texts_to_translate = []
        blocks_to_translate = []
        for block in ctx.blocks:
            if getattr(block, "original_text", "").strip():
                texts_to_translate.append(block.original_text)
                blocks_to_translate.append(block)
            else:
                block.translated_text = ""
                block.translation_successful = False

        ctx.translations = []
        if not texts_to_translate:
            logger.info("No text to translate.")
            return ctx

        translate_plan = plan.translate
        cancel_check = ctx.cache.get("cancel_check")
        if cancel_check and cancel_check():
            ctx.cache["cancelled"] = True
            return ctx
        logger.info("Batch translating %d bubbles (provider=%s)...",
                    len(texts_to_translate), translate_plan.provider)
        try:
            translated_results = translate_batch_text(
                texts_to_translate,
                target_language=translate_plan.pair[1],
                model_provider=translate_plan.provider,
                api_key=translate_plan.api_key,
                model_name=translate_plan.model,
                custom_base_url=translate_plan.base_url,
                rpm_limit_translation=translate_plan.rpm_limit,
                max_retries=translate_plan.max_retries,
                glossary=translate_plan.glossary,
                item_retries=translate_plan.item_retries,
                cancel_check=cancel_check,
            )
            if cancel_check and cancel_check():
                ctx.cache["cancelled"] = True
                return ctx
            failed_bubbles = 0
            for index, block in enumerate(blocks_to_translate):
                trans_text = translated_results[index]
                if _is_failed_translation(trans_text):
                    # 失败时不要把「【翻译失败】」画进成品图：保留原文
                    block.translated_text = getattr(block, "original_text", "") or ""
                    block.translation_successful = False
                    failed_bubbles += 1
                    logger.warning("气泡翻译失败（逐条重试后仍未成功），保留原文: %s",
                                   str(trans_text)[:40])
                else:
                    block.translated_text = trans_text
                    block.translation_successful = True
                ctx.translations.append({"text": trans_text,
                                         "ok": block.translation_successful})
            ctx.stats["bubbles"] = len(texts_to_translate)
            ctx.stats["failed_bubbles"] = failed_bubbles
            ctx.stats["translated_ok"] = len(texts_to_translate) - failed_bubbles
            ctx.stats["dialogue_pairs"] = [
                (getattr(b, "original_text", "") or "", getattr(b, "translated_text", "") or "")
                for b in blocks_to_translate
                if getattr(b, "translation_successful", False)
            ]
        except Exception as error:      # noqa: BLE001
            logger.error("Batch translation failed: %s", error)
            for block in blocks_to_translate:
                block.translated_text = getattr(block, "original_text", "") or ""
                block.translation_successful = False
            ctx.stats["bubbles"] = len(texts_to_translate)
            ctx.stats["failed_bubbles"] = len(texts_to_translate)
            ctx.stats["translated_ok"] = 0
        return ctx


class MaskStage:
    """抹掉原文（LAMA 或纯色填充）。"""

    name = "mask"
    hook_before = ""
    hook_after = ""

    def run(self, ctx: PageContext, plan: StagePlan) -> PageContext:
        cancel_check = ctx.cache.get("cancel_check")
        if cancel_check and cancel_check():
            ctx.cache["cancelled"] = True
            return ctx
        logger.info("Inpainting...")
        bubble_coords = [block.xyxy for block in ctx.blocks]
        bubble_polygons = [block.polygon for block in ctx.blocks]
        method = 'lama' if plan.mask.use_lama else 'solid'
        inpainted_image, clean_bg = inpaint_bubbles(
            ctx.image,
            bubble_coords,
            method=method,
            fill_color=plan.mask.fill_color,
            bubble_polygons=bubble_polygons,
            precise_mask=ctx.det_mask if plan.mask.precise_mask else None,
            mask_dilate_size=plan.mask.dilate_size,
            mask_box_expand_ratio=plan.mask.box_expand_ratio,
        )
        ctx.cache["inpainted"] = inpainted_image
        ctx.clean_bg = clean_bg
        return ctx


class RenderStage:
    """排版渲染（自动字号 + 统一渲染器）。"""

    name = "render"
    hook_before = "before_render"
    hook_after = "after_render"

    def run(self, ctx: PageContext, plan: StagePlan) -> PageContext:
        cancel_check = ctx.cache.get("cancel_check")
        if cancel_check and cancel_check():
            ctx.cache["cancelled"] = True
            return ctx
        logger.info("Rendering...")
        apply_auto_font_sizes(ctx.blocks, plan.render.font_min, plan.render.font_max,
                              bool(plan.render.auto_font))
        base = ctx.cache.get("inpainted")
        if base is None:
            base = ctx.image
        ctx.cache["final"] = render_bubbles_unified(base, ctx.blocks)
        return ctx


def default_stages(detector, ocr) -> list:
    """默认流水线：检测 → OCR → 翻译 → 遮罩 → 渲染。"""
    return [DetectStage(detector), OcrStage(ocr), TranslateStage(), MaskStage(), RenderStage()]
