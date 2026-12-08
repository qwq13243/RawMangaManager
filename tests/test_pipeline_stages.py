"""翻译流水线 Stage 测试：顺序、开关、钩子、失败语义。

不需要 torch/模型/网络：检测器/OCR/翻译/修复/渲染全部用桩替换，
只验证"流水线本身"（Stage 是否按顺序跑、hook 是否触发、错误是否变成结构化失败）。
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PIL import Image

from core.database import DBHelper, reset_db, set_db
from core.db import SettingsRepo
from core.saber import stages_impl
from core.saber.pipeline import SaberPipeline
from core.saber.stages import (FunctionStage, Hook, PageContext, PipelineRunner, StagePlan,
                               TranslatePlan)

CALLS = []


class _Block:
    def __init__(self, xyxy, text=""):
        self.xyxy = xyxy
        self.polygon = [(xyxy[0], xyxy[1]), (xyxy[2], xyxy[1]), (xyxy[2], xyxy[3]), (xyxy[0], xyxy[3])]
        self.original_text = text
        self.text = text
        self.translated_text = ""
        self.translation_successful = False
        self.text_direction = "vertical"


class _DetResult:
    def __init__(self, blocks, mask=None):
        self.blocks = blocks
        self.mask = mask


class _StubDetector:
    def __init__(self, blocks):
        self._blocks = blocks

    def detect(self, image):
        CALLS.append("detect")
        return _DetResult(self._blocks, mask="MASK")


class _StubOcr:
    def __init__(self, text="こんにちは"):
        self.text = text

    def recognize(self, crop):
        CALLS.append("ocr")
        return self.text


def _stub_pipeline(blocks):
    """不加载任何模型地造一个 SaberPipeline（绕过 __init__ 里的模型加载）。"""
    pipeline = SaberPipeline.__new__(SaberPipeline)
    pipeline.detector = _StubDetector(blocks)
    pipeline.ocr = _StubOcr()
    pipeline.runner = PipelineRunner(stages_impl.default_stages(pipeline.detector, pipeline.ocr))
    return pipeline


def _patch_heavy(translate_result=None, failed_bubbles=0):
    """替换翻译/修复/渲染三个重环节，并记录调用顺序。"""
    original = (stages_impl.translate_batch_text, stages_impl.inpaint_bubbles,
                stages_impl.render_bubbles_unified)

    def fake_translate(texts, **kwargs):
        CALLS.append("translate")
        if isinstance(translate_result, Exception):
            raise translate_result
        if translate_result is not None:
            return list(translate_result)
        return [f"译文{i}" for i in range(len(texts))]

    def fake_inpaint(image, coords, **kwargs):
        CALLS.append("inpaint")
        return "INPAINTED", "CLEAN_BG"

    def fake_render(image, blocks):
        CALLS.append("render")
        return Image.new("RGB", (10, 10), (0, 0, 0))

    stages_impl.translate_batch_text = fake_translate
    stages_impl.inpaint_bubbles = fake_inpaint
    stages_impl.render_bubbles_unified = fake_render
    return original


def _restore(original):
    (stages_impl.translate_batch_text, stages_impl.inpaint_bubbles,
     stages_impl.render_bubbles_unified) = original


def test_default_stage_order_and_names():
    pipeline = _stub_pipeline([])
    assert pipeline.stage_names() == ["detect", "ocr", "translate", "mask", "render"]


def test_runner_respects_enabled_gates():
    plan = StagePlan(enabled=("detect", "render"))
    runner = PipelineRunner([
        FunctionStage("detect", lambda ctx, plan: ctx.cache.setdefault("seen", []).append("detect")),
        FunctionStage("ocr", lambda ctx, plan: ctx.cache.setdefault("seen", []).append("ocr")),
        FunctionStage("render", lambda ctx, plan: ctx.cache.setdefault("seen", []).append("render")),
    ])
    ctx = runner.run_page(PageContext(), plan)
    assert ctx.cache["seen"] == ["detect", "render"], "没启用的 stage 不该跑"
    assert ctx.stats["stages"] == ["detect", "ocr", "render"]


def test_runner_fires_hooks_and_survives_broken_hook():
    events = []
    plan = StagePlan()

    def recorder(event, ctx, plan):
        events.append(event)

    def boom(event, ctx, plan):
        raise RuntimeError("钩子坏了")

    runner = PipelineRunner([FunctionStage("detect", lambda ctx, plan: ctx,
                                           hook_before="before_detect"),
                             FunctionStage("translate", lambda ctx, plan: ctx,
                                           hook_after="after_translate")],
                            hooks=[Hook("before_detect", recorder), Hook("after_translate", recorder),
                                   Hook("after_translate", boom)])
    ctx = runner.run_page(PageContext(), plan)
    assert ctx.ok, "钩子抛异常不该让整页失败"
    assert events == ["before_detect", "after_translate"]


def test_stage_failure_becomes_structured_error():
    def explode(ctx, plan):
        raise ValueError("显存不足")

    runner = PipelineRunner([FunctionStage("mask", explode)])
    ctx = runner.run_page(PageContext(stats={}), StagePlan())
    assert ctx.ok is False and "显存不足" in ctx.error
    assert ctx.stats["mask_error"].endswith("显存不足"), "失败原因要能被上层看见"


def test_no_bubble_page_keeps_original():
    tmp = tempfile.mkdtemp(prefix="rmm_stage_")
    source = os.path.join(tmp, "raw.jpg")
    target = os.path.join(tmp, "out.jpg")
    Image.new("RGB", (40, 40), (200, 200, 200)).save(source)

    CALLS.clear()
    pipeline = _stub_pipeline([])
    assert pipeline.process_image(source, target) is True
    assert os.path.exists(target) and CALLS.count("ocr") == 0, "没有气泡时不该跑 OCR"


def test_full_page_runs_every_stage_and_fills_stats():
    tmp = tempfile.mkdtemp(prefix="rmm_stage2_")
    source = os.path.join(tmp, "raw.jpg")
    target = os.path.join(tmp, "out.jpg")
    Image.new("RGB", (60, 90), (255, 255, 255)).save(source)

    CALLS.clear()
    original = _patch_heavy(translate_result=["你好"])
    try:
        pipeline = _stub_pipeline([_Block((5, 5, 30, 40))])
        hooks = []
        pipeline.add_hook("after_translate", lambda event, ctx, plan: hooks.append(event))
        stats = {}
        assert pipeline.process_image(source, target, glossary="术语", stats=stats) is True
    finally:
        _restore(original)

    assert CALLS[:2] == ["detect", "ocr"] and CALLS[4:] == ["render"], f"实际顺序 {CALLS}"
    assert set(CALLS[2:4]) == {"translate", "inpaint"}, f"translate 与 inpaint 应并发完成：{CALLS}"
    assert stats["bubbles"] == 1 and stats["failed_bubbles"] == 0 and stats["translated_ok"] == 1
    assert hooks == ["after_translate"], "注册的钩子要被调用"
    assert os.path.exists(target)


def test_ocr_stage_uses_batch_recognition_when_available():
    batch_calls = []

    class _BatchOcr:
        def recognize_batch(self, crops):
            batch_calls.append(len(crops))
            return [f"原文{i}" for i in range(len(crops))]

    blocks = [_Block((0, 0, 10, 10)), _Block((12, 0, 22, 10)), _Block((24, 0, 34, 10))]
    ctx = PageContext(image=Image.new("RGB", (40, 20), (255, 255, 255)), blocks=blocks)
    stages_impl.OcrStage(_BatchOcr()).run(ctx, StagePlan())
    assert batch_calls == [3], f"应一次性批量识别 3 个气泡，实际调用：{batch_calls}"
    assert [b.original_text for b in blocks] == ["原文0", "原文1", "原文2"]


def test_translate_and_mask_run_in_parallel():
    import time as _time

    def slow_translate(ctx, plan):
        _time.sleep(0.15)
        ctx.cache["t_done"] = True
        return ctx

    def slow_mask(ctx, plan):
        _time.sleep(0.15)
        ctx.cache["m_done"] = True
        return ctx

    runner = PipelineRunner([
        FunctionStage("translate", slow_translate),
        FunctionStage("mask", slow_mask),
    ])
    t0 = _time.perf_counter()
    ctx = runner.run_page(PageContext(), StagePlan())
    elapsed = _time.perf_counter() - t0
    assert ctx.ok and ctx.cache.get("t_done") and ctx.cache.get("m_done")
    assert elapsed < 0.27, f"translate 与 mask 应并行重叠执行，实际耗时 {elapsed:.3f}s"


def test_failed_translation_keeps_original_and_counts():
    tmp = tempfile.mkdtemp(prefix="rmm_stage3_")
    source = os.path.join(tmp, "raw.jpg")
    target = os.path.join(tmp, "out.jpg")
    Image.new("RGB", (60, 90), (255, 255, 255)).save(source)

    CALLS.clear()
    original = _patch_heavy(translate_result=["【翻译失败】请检查日志"])
    block = _Block((5, 5, 30, 40), text="こんにちは")
    try:
        pipeline = _stub_pipeline([block])
        stats = {}
        assert pipeline.process_image(source, target, stats=stats) is True
    finally:
        _restore(original)

    assert stats["failed_bubbles"] == 1 and stats["translated_ok"] == 0
    assert block.translated_text == "こんにちは", "翻译失败要保留原文（不能把占位符画进成品图）"
    assert block.translation_successful is False


def test_batch_translation_exception_marks_all_bubbles_failed():
    tmp = tempfile.mkdtemp(prefix="rmm_stage4_")
    source = os.path.join(tmp, "raw.jpg")
    target = os.path.join(tmp, "out.jpg")
    Image.new("RGB", (60, 90), (255, 255, 255)).save(source)

    CALLS.clear()
    original = _patch_heavy(translate_result=RuntimeError("接口 500"))
    try:
        pipeline = _stub_pipeline([_Block((5, 5, 30, 40), text="こんにちは")])
        stats = {}
        assert pipeline.process_image(source, target, stats=stats) is True, "整批失败也要出图（保留原文）"
    finally:
        _restore(original)
    assert stats["failed_bubbles"] == 1, "整批失败要按失败计数，交给上层重试"
    assert os.path.exists(target)


def test_plan_projects_translate_settings():
    # 用临时库：StagePlan 是"从设置投影"的唯一入口，这里验证它真的读设置（不碰真库）
    tmp_db = tempfile.mkdtemp(prefix="rmm_plan_db_")
    helper = DBHelper(os.path.join(tmp_db, "plan.db"))
    set_db(helper)
    SettingsRepo(helper._database).set("saber_render_font_min", "9")
    SettingsRepo(helper._database).set("saber_translate_item_retries", "4")
    # config 模块在 import 时就把 db 绑定了，这里显式换成临时库
    import core.saber.config as saber_config
    original_db = saber_config.db
    saber_config.db = helper
    try:
        plan = SaberPipeline.__new__(SaberPipeline).build_stage_plan(
            target_language="zh", translator_key="deepseek", api_key="k", model_name="m",
            glossary="g")
        assert isinstance(plan.translate, TranslatePlan)
        assert plan.translate.provider == "deepseek" and plan.translate.api_key == "k"
        assert plan.translate.model == "m" and plan.translate.glossary == "g"
        assert plan.translate.pair == ("ja", "zh")
        assert plan.render.font_min == 9, "字号下限要来自设置"
        assert plan.translate.item_retries == 4, "失败重试轮数要来自设置"
        assert plan.enables("render") and not plan.enables("不存在")
    finally:
        saber_config.db = original_db
        reset_db()


def test_process_chapter_batch_merges_multiple_pages_into_one_api_call():
    import threading
    import core.saber.pipeline as pipeline_mod
    tmp = tempfile.mkdtemp(prefix="rmm_ch_batch_")
    pairs = []
    for i in range(3):
        src = os.path.join(tmp, f"p{i}.jpg")
        dst = os.path.join(tmp, f"out_p{i}.jpg")
        Image.new("RGB", (60, 90), (255, 255, 255)).save(src)
        pairs.append((src, dst))

    class _PerPageDetector:
        def __init__(self):
            self.n = 0

        def detect(self, image):
            self.n += 1
            return _DetResult([_Block((5, 5, 25, 30)), _Block((30, 5, 55, 30))], mask="MASK")

    batch_calls = []
    page0_yielded_before_stream_end = []
    gate = threading.Event()

    def fake_stream_translate(texts, **kwargs):
        batch_calls.append(list(texts))
        on_item = kwargs.get("on_item")
        # 先吐出第 0 页的两个气泡，卡在 gate 等主线程立刻把第 0 页产出落盘
        on_item(0, "译0")
        on_item(1, "译1")
        gate.wait(timeout=3.0)
        for i in range(2, len(texts)):
            on_item(i, f"译{i}")
        return [f"译{i}" for i in range(len(texts))]

    original = _patch_heavy()
    orig_pipe_stream = pipeline_mod.translate_batch_stream
    pipeline_mod.translate_batch_stream = fake_stream_translate
    try:
        pipeline = SaberPipeline.__new__(SaberPipeline)
        pipeline.detector = _PerPageDetector()
        pipeline.ocr = _StubOcr("テスト")
        pipeline.runner = PipelineRunner(stages_impl.default_stages(pipeline.detector, pipeline.ocr))
        outcomes = []
        for outcome in pipeline.process_chapter_batch(pairs, glossary="术语"):
            outcomes.append(outcome)
            if len(outcomes) == 1:
                page0_yielded_before_stream_end.append(not gate.is_set())
                gate.set()
    finally:
        gate.set()
        pipeline_mod.translate_batch_stream = orig_pipe_stream
        _restore(original)

    assert len(batch_calls) == 1, f"3 页 6 个气泡应合并为 1 次流式请求，实际 {len(batch_calls)} 次"
    assert len(batch_calls[0]) == 6
    assert page0_yielded_before_stream_end == [True], "第 1 页应在流式响应尚未结束前就立刻渲染并产出"
    assert len(outcomes) == 3
    for _src, dst, ok, stats in outcomes:
        assert ok is True and os.path.isfile(dst)
        assert stats["bubbles"] == 2 and stats["failed_bubbles"] == 0 and stats["translated_ok"] == 2


def test_detect_preserves_tight_ocr_xyxy_when_expanding():
    from core.saber.stages import DetectPlan
    seen_sizes = []

    class _SizeCheckOcr:
        def recognize_batch(self, crops):
            for c in crops:
                seen_sizes.append(c.size)
            return ["テスト" for _ in crops]

    block = _Block((50, 50, 100, 150))  # 50x100
    plan = StagePlan(detect=DetectPlan(expand_global=40), enabled=("detect", "ocr"))
    runner = PipelineRunner([
        stages_impl.DetectStage(_StubDetector([block])),
        stages_impl.OcrStage(_SizeCheckOcr()),
    ])
    ctx = PageContext(image=Image.new("RGB", (300, 300), (255, 255, 255)))
    ctx = runner.run_page(ctx, plan)
    assert ctx.ok
    assert block.xyxy == (40, 30, 110, 170), f"渲染/抹字框应扩展 40%，实际 {block.xyxy}"
    assert block.ocr_xyxy == (50, 50, 100, 150), f"OCR 紧凑框应保留原尺寸，实际 {block.ocr_xyxy}"
    assert seen_sizes == [(54, 104)], f"OCR 裁剪应紧贴原框 +2px 边距，实际 {seen_sizes}"


def test_vertical_auto_font_size_respects_narrow_bubble_width():
    from core.saber.renderer import calculate_auto_font_size

    # 狭长竖排气泡（宽 60，高 240），旧代码把 W/H 互换会算出严重超框的大字号
    text = "因为从出生起就不在所以我也没办法"
    size = calculate_auto_font_size(text, bubble_width=60, bubble_height=240, text_direction="vertical")
    assert 12 <= size <= 28, f"狭长竖排气泡字号应适配宽度 60px，实际 {size}"


def test_connected_double_bubble_not_merged():
    import numpy as np
    from core.saber.data_types import TextLine
    from core.saber.detector_utils.textline_merge import merge_textlines

    # 1. 上下错位双气泡（白底连体葫芦气泡）
    upper = [
        TextLine(pts=np.array([[241, 16], [282, 16], [282, 125], [241, 125]], dtype=np.int32)),
        TextLine(pts=np.array([[202, 20], [236, 20], [236, 260], [202, 260]], dtype=np.int32)),
    ]
    lower = [
        TextLine(pts=np.array([[142, 204], [180, 204], [180, 433], [142, 433]], dtype=np.int32)),
        TextLine(pts=np.array([[96, 205], [136, 205], [136, 660], [96, 660]], dtype=np.int32)),
        TextLine(pts=np.array([[50, 207], [87, 207], [87, 545], [50, 545]], dtype=np.int32)),
    ]
    blocks = merge_textlines(upper + lower, 506, 678)
    assert len(blocks) == 2, f"上下错位连体双气泡应拆分为 2 个气泡，实际 {len(blocks)}"

    # 2. 左右紧贴但中间有黑色气泡描边隔墙的两个气泡
    img_gray = np.full((300, 300), 255, dtype=np.uint8)
    img_gray[50:250, 148:153] = 20  # 黑色气泡描边隔墙
    left_line = TextLine(pts=np.array([[110, 60], [140, 60], [140, 240], [110, 240]], dtype=np.int32))
    right_line = TextLine(pts=np.array([[160, 60], [190, 60], [190, 240], [160, 240]], dtype=np.int32))
    blocks_wall = merge_textlines([left_line, right_line], 300, 300, img_gray=img_gray)
    assert len(blocks_wall) == 2, f"中间存在气泡黑边隔墙时不应合并，实际 {len(blocks_wall)}"


def test_process_chapter_batch_cancels_fast_and_releases_page_memory():
    import threading
    import time
    from unittest.mock import patch
    from core.saber import pipeline as pipeline_mod
    from core.saber.stages import FunctionStage

    captured_ctxs = []
    mask_started = threading.Event()
    cancelled = threading.Event()

    def _detect_fn(ctx, plan):
        captured_ctxs.append(ctx)
        ctx.blocks = [_Block((10, 10, 80, 60))]
        ctx.det_mask = "dummy_mask"
        return ctx

    def _ocr_fn(ctx, plan):
        for b in ctx.blocks:
            b.original_text = "こんにちは"
        return ctx

    def _mask_fn(ctx, plan):
        mask_started.set()
        ctx.cache["inpainted"] = ctx.image
        return ctx

    def _render_fn(ctx, plan):
        ctx.cache["final"] = ctx.image
        return ctx

    pipe = pipeline_mod.SaberPipeline.__new__(pipeline_mod.SaberPipeline)
    pipe.detector = None
    pipe.ocr = None
    pipe.runner = PipelineRunner([
        FunctionStage("detect", _detect_fn),
        FunctionStage("ocr", _ocr_fn),
        FunctionStage("translate", lambda c, p: c),
        FunctionStage("mask", _mask_fn),
        FunctionStage("render", _render_fn),
    ])

    with tempfile.TemporaryDirectory() as tmp:
        pairs = []
        for idx in range(4):
            src = os.path.join(tmp, f"p{idx}.png")
            dst = os.path.join(tmp, f"out_{idx}.png")
            Image.new("RGB", (120, 120), (255, 255, 255)).save(src)
            pairs.append((src, dst))

        def _fake_stream(texts, **kwargs):
            cancel_cb = kwargs.get("cancel_check")
            # 模拟慢响应：取消后应立刻返回
            for _ in range(80):
                if cancel_cb and cancel_cb():
                    return ["【翻译失败】"] * len(texts)
                time.sleep(0.05)
            return ["你好"] * len(texts)

        threading.Timer(0.12, cancelled.set).start()
        t0 = time.monotonic()
        with patch.object(pipeline_mod, "translate_batch_stream", side_effect=_fake_stream):
            outcomes = list(pipe.process_chapter_batch(
                pairs,
                max_pages_per_batch=4,
                cancel_check=cancelled.is_set,
            ))
        elapsed = time.monotonic() - t0

        assert elapsed < 0.8, f"批量流式翻译取消应在 <0.8s 内完成，实际 {elapsed:.2f}s"
        assert len(outcomes) == 0, f"取消后不应再继续渲染剩余页面，实际 {outcomes}"
        assert captured_ctxs, "至少应完成前置 detect/ocr"
        for pctx in captured_ctxs:
            assert pctx.image is None and pctx.det_mask is None and not pctx.cache, \
                "取消/结束后必须立刻释放所有 PageContext 持有的全分辨率图像与缓存"


def test_pipeline_runner_stops_between_stages_on_cancel():
    from core.saber.stages import FunctionStage

    visited = []
    flag = {"stop": False}

    def _stage_a(ctx, plan):
        visited.append("detect")
        flag["stop"] = True
        return ctx

    def _stage_b(ctx, plan):
        visited.append("ocr")
        return ctx

    runner = PipelineRunner([
        FunctionStage("detect", _stage_a),
        FunctionStage("ocr", _stage_b),
    ])
    ctx = PageContext(image=Image.new("RGB", (64, 64), (255, 255, 255)))
    res = runner.run_page(ctx, StagePlan(enabled=("detect", "ocr")), cancel_check=lambda: flag["stop"])
    assert not res.ok and res.cache.get("cancelled") is True
    assert visited == ["detect"], f"取消后不应继续跑下一个 stage: {visited}"


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  [PASS] {test.__name__}")
        except AssertionError as error:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {error}")
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f"  [ERROR] {test.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(tests) - failed}/{len(tests)} 项通过")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
