"""翻译流水线：一页从生肉到熟肉。

旧实现是一段 200 行的直线代码（检测→OCR→翻译→遮罩→渲染全部写在一个函数里），
想加一步或跳过一步都只能改这里。现在它只做三件事：

1. 打开图片，按设置投影出 `StagePlan`（stage 内不读数据库）；
2. 交给 `PipelineRunner` 跑 stage 列表（默认见 `stages_impl.default_stages`）；
3. 保存结果，把统计写回调用方传进来的 `stats`。

扩展点：`pipeline.runner.add_stage(...)` / `add_hook(Hook("after_translate", fn))`。
"""
import logging

from PIL import Image

from .config import config
from .detector import SaberDetector
from .ocr import SaberOCR
from .stages import (DetectPlan, Hook, MaskPlan, OcrPlan, PageContext, PipelineRunner,
                     RenderPlan, StagePlan, TranslatePlan)
from .stages_impl import apply_auto_font_sizes, default_stages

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
