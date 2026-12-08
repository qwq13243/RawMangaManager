"""翻译流水线的 Stage 扩展点：检测 → OCR → 翻译 → 遮罩修复 → 渲染。

旧实现是 `SaberPipeline.process_image` 里一条 200 行的直线代码：想加一步（术语表后处理、
译文润色、水印、对比检查）只能改主流程；想跳过一步（只 OCR 不翻译）也没地方下手。

现在：
- `StagePlan`：本次要用的参数（由设置投影而来，**stage 内不读数据库**）；
- `PageContext`：一页的中间结果（图 / 气泡 / mask / 译文 / 干净底图 / 页级缓存）；
- `PipelineRunner`：按顺序跑 stage，并在固定位置触发 hook；
- hook 点：`before_detect / after_ocr / before_translate / after_translate / before_render / after_render`。

新增一步 = 写一个 Stage 类塞进列表，不用动 `pipeline.py`。
"""
from __future__ import annotations

import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Protocol, Sequence, runtime_checkable

logger = logging.getLogger("SaberPipeline.stages")

HOOK_POINTS = ("before_detect", "after_ocr", "before_translate", "after_translate",
               "before_render", "after_render")


@dataclass
class DetectPlan:
    model_key: str = "default"
    detect_size: int = 1536
    expand_global: int = 0
    expand_top: int = 0
    expand_bottom: int = 0
    expand_left: int = 0
    expand_right: int = 0


@dataclass
class OcrPlan:
    model_key: str = "default"
    device: str = ""


@dataclass
class MaskPlan:
    use_lama: bool = True
    precise_mask: bool = True
    dilate_size: int = 10
    box_expand_ratio: int = 20
    fill_color: Any = 'auto'


@dataclass
class RenderPlan:
    auto_font: bool = True
    font_min: int = 14
    font_max: int = 42
    direction: str = "auto"


@dataclass
class TranslatePlan:
    provider: str = ""
    api_key: str = ""
    model: str = ""
    base_url: str = ""
    pair: tuple = ("ja", "zh")
    glossary: str = ""
    rpm_limit: int = 60
    max_retries: int = 3
    item_retries: int = 2
    use_json_format: bool = False


@dataclass(frozen=True)
class StagePlan:
    """一页要用到的全部参数（不可变，可在 stage 之间安全共享）。"""

    detect: DetectPlan = field(default_factory=DetectPlan)
    ocr: OcrPlan = field(default_factory=OcrPlan)
    mask: MaskPlan = field(default_factory=MaskPlan)
    render: RenderPlan = field(default_factory=RenderPlan)
    translate: TranslatePlan = field(default_factory=TranslatePlan)
    enabled: tuple = ("detect", "ocr", "translate", "mask", "render")

    def with_missing(self, **patch) -> "StagePlan":
        return replace(self, **patch)

    def enables(self, name: str) -> bool:
        return name in (self.enabled or ())


@dataclass
class PageContext:
    """一页的中间结果（stage 之间靠它传递，不再靠局部变量）。"""

    image: Any = None                       # RGB，唯一真源
    source_path: str = ""
    output_path: str = ""
    blocks: List[Any] = field(default_factory=list)
    det_mask: Any = None
    ocr: Optional[List[Any]] = None
    translations: Optional[List[Any]] = None
    clean_bg: Any = None
    stats: Dict[str, Any] = field(default_factory=dict)
    cache: Dict[str, Any] = field(default_factory=dict)     # 页级中间结果（支持局部重跑）
    ok: bool = True
    error: str = ""

    def fail(self, reason: str) -> "PageContext":
        self.ok = False
        self.error = reason
        return self

    def texts(self) -> List[str]:
        """待翻译的原文（按 block 顺序，空文本已剔除）。"""
        return [getattr(block, "original_text", "") or "" for block in self.blocks
                if (getattr(block, "original_text", "") or "").strip()]


@runtime_checkable
class Stage(Protocol):
    """一步处理：读 ctx、写 ctx。抛异常表示这一步失败。"""

    name: str
    hook_before: str
    hook_after: str

    def run(self, ctx: PageContext, plan: StagePlan) -> PageContext: ...


class FunctionStage:
    """把普通函数包成 Stage（写插件时最省事）。"""

    def __init__(self, name: str, func: Callable[[PageContext, StagePlan], Any],
                 *, hook_before: str = "", hook_after: str = "") -> None:
        self.name = name
        self.func = func
        self.hook_before = hook_before
        self.hook_after = hook_after

    def run(self, ctx: PageContext, plan: StagePlan) -> PageContext:
        result = self.func(ctx, plan)
        return result if isinstance(result, PageContext) else ctx


class Hook:
    """阶段钩子：`hook(event, ctx, plan)`。"""

    def __init__(self, event: str, func: Callable[[str, PageContext, StagePlan], None],
                 name: str = "") -> None:
        if event not in HOOK_POINTS:
            raise ValueError(f"未知的 hook 点: {event}（可用: {', '.join(HOOK_POINTS)}）")
        self.event = event
        self.func = func
        self.name = name or getattr(func, "__name__", "hook")

    def __call__(self, ctx: PageContext, plan: StagePlan) -> None:
        self.func(self.event, ctx, plan)


class PipelineRunner:
    """按顺序跑 stage，并在每个 stage 前后触发对应 hook。"""

    def __init__(self, stages: Sequence[Stage] = (), hooks: Sequence[Hook] = ()) -> None:
        self.stages: List[Stage] = list(stages)
        self.hooks: List[Hook] = list(hooks)
        self._by_event: Dict[str, List[Hook]] = {event: [] for event in HOOK_POINTS}
        for hook in self.hooks:
            self._by_event[hook.event].append(hook)

    # ---------- 组装 ----------
    def add_stage(self, stage: Stage) -> "PipelineRunner":
        self.stages.append(stage)
        return self

    def add_hook(self, hook: Hook) -> "PipelineRunner":
        self.hooks.append(hook)
        self._by_event[hook.event].append(hook)
        return self

    def stage_names(self) -> List[str]:
        return [getattr(stage, "name", stage.__class__.__name__) for stage in self.stages]

    def _fire(self, event: str, ctx: PageContext, plan: StagePlan) -> None:
        for hook in self._by_event.get(event, ()):
            try:
                hook(ctx, plan)
            except Exception:      # noqa: BLE001  钩子出问题不该毁掉整页翻译
                logger.warning("hook %s(%s) 执行失败", hook.name, event, exc_info=True)

    # ---------- 执行 ----------
    def _run_one(self, stage: Stage, ctx: PageContext, plan: StagePlan) -> PageContext:
        name = getattr(stage, "name", stage.__class__.__name__)
        before = getattr(stage, "hook_before", "")
        after = getattr(stage, "hook_after", "")
        if before:
            self._fire(before, ctx, plan)
        try:
            ctx = stage.run(ctx, plan) or ctx
        except Exception as error:      # noqa: BLE001  失败信息要能传到 UI/清单里
            logger.error("stage %s 失败: %s", name, error, exc_info=True)
            ctx.stats[f"{name}_error"] = f"{type(error).__name__}: {error}"
            return ctx.fail(f"{name} 失败: {error}")
        if after:
            self._fire(after, ctx, plan)
        return ctx

    def run_page(self, ctx: PageContext, plan: StagePlan, *, cancel_check=None) -> PageContext:
        if cancel_check is not None:
            ctx.cache["cancel_check"] = cancel_check
        else:
            cancel_check = ctx.cache.get("cancel_check")

        def _is_cancelled() -> bool:
            return bool(cancel_check and cancel_check())

        idx = 0
        total = len(self.stages)
        while idx < total:
            if _is_cancelled():
                ctx.cache["cancelled"] = True
                return ctx.fail("已取消")
            stage = self.stages[idx]
            name = getattr(stage, "name", stage.__class__.__name__)
            if not plan.enables(name):
                logger.debug("跳过 stage %s（plan 未启用）", name)
                idx += 1
                continue

            # TranslateStage（网络等待）与 MaskStage（GPU/CPU 消字）无数据依赖，并发重叠执行
            if (name == "translate" and idx + 1 < total and not ctx.cache.get("no_bubbles")
                    and getattr(self.stages[idx + 1], "name", "") == "mask"
                    and plan.enables("mask")):
                mask_stage = self.stages[idx + 1]
                before_trans = getattr(stage, "hook_before", "")
                before_mask = getattr(mask_stage, "hook_before", "")
                if before_trans:
                    self._fire(before_trans, ctx, plan)
                if before_mask:
                    self._fire(before_mask, ctx, plan)

                mask_error = None
                trans_error = None

                def _run_mask():
                    if _is_cancelled():
                        return
                    mask_stage.run(ctx, plan)

                with ThreadPoolExecutor(max_workers=1) as pool:
                    mask_future = pool.submit(_run_mask)
                    try:
                        stage.run(ctx, plan)
                    except Exception as error:      # noqa: BLE001
                        trans_error = error
                    try:
                        mask_future.result()
                    except Exception as error:      # noqa: BLE001
                        mask_error = error

                if _is_cancelled():
                    ctx.cache["cancelled"] = True
                    return ctx.fail("已取消")
                if trans_error is not None:
                    logger.error("stage translate 失败: %s", trans_error, exc_info=True)
                    ctx.stats["translate_error"] = f"{type(trans_error).__name__}: {trans_error}"
                    return ctx.fail(f"translate 失败: {trans_error}")
                if mask_error is not None:
                    logger.error("stage mask 失败: %s", mask_error, exc_info=True)
                    ctx.stats["mask_error"] = f"{type(mask_error).__name__}: {mask_error}"
                    return ctx.fail(f"mask 失败: {mask_error}")

                after_trans = getattr(stage, "hook_after", "")
                after_mask = getattr(mask_stage, "hook_after", "")
                if after_trans:
                    self._fire(after_trans, ctx, plan)
                if after_mask:
                    self._fire(after_mask, ctx, plan)
                idx += 2
                continue

            ctx = self._run_one(stage, ctx, plan)
            if _is_cancelled():
                ctx.cache["cancelled"] = True
                return ctx.fail("已取消")
            if not ctx.ok:
                return ctx
            idx += 1

        ctx.stats.setdefault("stages", self.stage_names())
        return ctx

    def run_chapter(self, pages: Sequence[str], plan: StagePlan, *,
                    progress=None, cancel=None,
                    load_page=None,
                    save_page=None) -> Dict[str, Any]:
        """批量跑一章（可选：注入加载/保存函数，方便测试与复用）。"""
        results: List[Dict[str, Any]] = []
        for index, page in enumerate(pages, 1):
            if cancel is not None and cancel():
                results.append({"page": page, "status": "cancelled"})
                break
            if progress is not None:
                progress(index, len(pages), page)
            ctx = PageContext(source_path=str(page), output_path=str(page))
            if load_page is not None:
                ctx = load_page(ctx, plan) or ctx
            ctx = self.run_page(ctx, plan, cancel_check=cancel)
            if ctx.cache.get("cancelled"):
                results.append({"page": page, "status": "cancelled"})
                break
            if save_page is not None and ctx.ok:
                save_page(ctx, plan)
            results.append({"page": page, "status": "ok" if ctx.ok else "failed",
                            "error": ctx.error, "stats": dict(ctx.stats)})
        return {"total": len(pages), "results": results,
                "failed": sum(1 for item in results if item["status"] == "failed")}
