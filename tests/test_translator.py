"""翻译层测试：服务商注册表、adapter 请求构造、限流/重试/失败语义。

全部跑在本地 HTTP stub 上（127.0.0.1 随机端口），**不联网、不读真库、不需要 API Key**。
独立运行：`python tests\\test_translator.py`
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.ratelimit import RetryPolicy
from core.trans import RequestContext, TextRequest, registry
from core.trans.base import HealthResult, ProviderCapabilities, ProviderSpec

HITS = []          # [(method, path, payload, headers), ...]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):      # 静音
        pass

    def _send(self, code, payload, extra_headers=None):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):      # noqa: N802
        HITS.append(("GET", self.path, None, dict(self.headers)))
        if self.path.endswith("/models"):
            return self._send(200, {"data": [{"id": "m-b"}, {"id": "m-a"}]})
        self._send(404, {"error": "not found"})

    def do_POST(self):      # noqa: N802
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8") if length else ""
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {"_raw": raw}
        HITS.append(("POST", self.path, payload, dict(self.headers)))

        if self.path.endswith("/translator"):
            return self._send(200, {"target": ["你好"]})
        if self.path.endswith("/api/chat"):
            return self._send(200, {"message": {"content": "你好"}})
        if self.path.endswith("/chat/completions"):
            return self._send(200, {"choices": [{"message": {"content": "你好"}}]})
        self._send(404, {"error": "not found"})


_server = None


def _base_url() -> str:
    global _server
    if _server is None:
        _server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        threading.Thread(target=_server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{_server.server_address[1]}"


def _last_hit(path_suffix: str, method: str = "POST"):
    for method_name, path, payload, headers in reversed(HITS):
        if method_name == method and path.endswith(path_suffix):
            return path, payload, headers
    return None, None, None


def _clear_hits():
    HITS.clear()


# ---------------- 注册表 ----------------

def test_registry_covers_all_builtin_providers():
    keys = registry.keys()
    for expected in ("siliconflow", "deepseek", "volcano", "caiyun", "gemini", "sakura",
                     "ollama", "custom"):
        assert expected in keys, f"缺少内置服务商 {expected}: {keys}"
        assert registry.create(expected) is not None, f"{expected} 没有 adapter 工厂"
    # 声明了但没实现的：注册表里有 spec，但没有 adapter（UI 能看到，调用会明确报错）
    for stub in ("baidu", "youdao"):
        assert registry.get(stub) is not None
        assert registry.create(stub) is None


def test_registry_capabilities_drive_ui():
    custom = registry.get("custom")
    assert custom.capabilities.base_url_from_settings is True
    assert registry.base_url_for("custom", "http://x/v1") == "http://x/v1"
    # 内置服务地址不可编辑：即使设置里有值也用默认地址
    assert registry.base_url_for("siliconflow", "http://stale/v1") == "https://api.siliconflow.cn/v1"
    assert registry.get("caiyun").capabilities.supports_model_list is False
    assert "ollama" in registry.keys_with(base_url_from_settings=True)
    # 新增一家只改注册表：能力声明 → UI 自动出现
    spec = ProviderSpec(key="test-tmp", label="test-tmp",
                        capabilities=ProviderCapabilities(needs_api_key=False))
    registry.register(spec)
    assert registry.get("test-tmp") is spec
    assert registry.create("test-tmp") is None


# ---------------- 各 adapter 的请求构造 ----------------

def test_caiyun_adapter_hits_translator_with_token_header():
    from core.trans.adapters import CaiyunAdapter
    base = _base_url()
    _clear_hits()
    adapter = CaiyunAdapter(registry.get("caiyun"))
    ctx = RequestContext(api_key="KEY-1", base_url=base)
    text = adapter.translate_text(TextRequest(text="こんにちは", model="", target_language="zh"), ctx)

    assert text == "你好"
    path, payload, headers = _last_hit("/translator")
    assert payload["source"] == ["こんにちは"]
    assert payload["trans_type"] == "auto2zh", "目标语言是中文且模型名无线索时用 auto2zh"
    assert headers.get("X-Authorization") == "token KEY-1"

    # 模型名里带 japan → 明确走 ja2zh
    adapter.translate_text(TextRequest(text="x", model="japan-1", target_language="zh"), ctx)
    _path, payload, _headers = _last_hit("/translator")
    assert payload["trans_type"] == "ja2zh"


def test_caiyun_adapter_requires_api_key():
    from core.trans.adapters import CaiyunAdapter
    adapter = CaiyunAdapter(registry.get("caiyun"))
    try:
        adapter.translate_text(TextRequest(text="x"), RequestContext(base_url=_base_url()))
    except Exception as error:      # noqa: BLE001
        assert "API Key" in str(error)
    else:
        raise AssertionError("没有 API Key 时应该报错")


def test_ollama_adapter_reads_message_content():
    from core.trans.adapters import OllamaAdapter
    base = _base_url()
    _clear_hits()
    adapter = OllamaAdapter(registry.get("ollama"))
    ctx = RequestContext(base_url=f"{base}/api")
    text = adapter.translate_text(TextRequest(text="こんにちは", model="qwen2.5"), ctx)

    assert text == "你好"
    _path, payload, _headers = _last_hit("/api/chat")
    assert payload["stream"] is False
    assert payload["model"] == "qwen2.5"
    assert payload["messages"][-1]["content"] == "こんにちは"
    assert "漫画翻译助手" in payload["messages"][0]["content"]


def test_ollama_adapter_requires_model():
    from core.trans.adapters import OllamaAdapter
    adapter = OllamaAdapter(registry.get("ollama"))
    try:
        adapter.translate_text(TextRequest(text="x", model=""), RequestContext(base_url=_base_url()))
    except Exception as error:      # noqa: BLE001
        assert "模型" in str(error)
    else:
        raise AssertionError("ollama 缺模型名时应该报错")


def test_sakura_adapter_uses_its_own_prompt():
    from core.trans.adapters import SakuraAdapter
    base = _base_url()
    _clear_hits()
    adapter = SakuraAdapter(registry.get("sakura"))
    ctx = RequestContext(base_url=f"{base}/v1")
    text = adapter.translate_text(TextRequest(text="こんにちは", system_prompt="自定义提示词",
                                              model="sakura-x"), ctx)

    assert text == "你好"
    _path, payload, _headers = _last_hit("/chat/completions")
    assert payload["messages"][0]["role"] == "system"
    assert "轻小说翻译模型" in payload["messages"][0]["content"], "sakura 用自带模板而不是调用方的提示词"
    assert payload["messages"][1]["content"].startswith("将下面的日文文本翻译成中文：")


def test_openai_compat_adapter_round_trip():
    from core.trans.adapters import OpenAiCompatAdapter
    base = _base_url()
    _clear_hits()
    adapter = OpenAiCompatAdapter(registry.get("siliconflow"))
    ctx = RequestContext(api_key="k", base_url=f"{base}/v1")
    text = adapter.translate_text(TextRequest(text="こんにちは", model="m-1",
                                              system_prompt="译成中文"), ctx)

    assert text == "你好"
    _path, payload, headers = _last_hit("/chat/completions")
    assert payload["model"] == "m-1"
    assert payload["messages"][0]["content"] == "译成中文"
    assert {k.lower(): v for k, v in headers.items()}.get("authorization") == "Bearer k"


def test_healthcheck_reports_failure_without_raising():
    from core.trans.adapters import CaiyunAdapter
    result = CaiyunAdapter(registry.get("caiyun")).healthcheck(RequestContext(base_url=_base_url()))
    assert isinstance(result, HealthResult)
    assert result.ok is False and "API Key" in result.message


# ---------------- 主流程：重试 / 失败语义 ----------------

class _FlakyAdapter:
    """前 N 次抛异常，之后成功（用来验证重试循环，不碰网络）。"""

    def __init__(self, spec, failures=2, result="好了"):
        self.spec = spec
        self.failures = failures
        self.result = result
        self.calls = 0

    def translate_text(self, request, ctx):
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError(f"boom {self.calls}")
        return self.result

    def list_models(self, ctx):
        return []

    def healthcheck(self, ctx):
        return HealthResult(ok=True)


class _BatchAdapter:
    """批量请求漏翻一条，单条请求能翻出来（验证逐条重试）。"""

    def __init__(self, spec):
        self.spec = spec
        self.calls = []

    def translate_text(self, request, ctx):
        self.calls.append(request.text)
        if ("[[0]]" in request.text and "[[1]]" in request.text) or ("<|0|>" in request.text and "<|1|>" in request.text):
            return "[[0]]甲\n[[1]]【翻译失败】"
        return "乙"

    def list_models(self, ctx):
        return []

    def healthcheck(self, ctx):
        return HealthResult(ok=True)


def _install_test_provider(key, adapter):
    spec = ProviderSpec(key=key, label=key, capabilities=ProviderCapabilities())
    registry.register(spec, factory=lambda _spec: adapter)


def _fast_retry():
    import core.saber.translator as translator_module
    original = translator_module._retry_policy
    translator_module._retry_policy = RetryPolicy(max_attempts=3, base_delay=0.01, max_delay=0.05)
    return translator_module, original


def test_single_text_retries_then_succeeds():
    from core.saber.translator import translate_single_text
    adapter = _FlakyAdapter(ProviderSpec(key="test-flaky", label="test-flaky"), failures=2)
    _install_test_provider("test-flaky", adapter)
    module, original = _fast_retry()
    try:
        text = translate_single_text("你好", "zh", "test-flaky", api_key="k", model_name="m",
                                     rpm_limit_translation=0, max_retries=3)
    finally:
        module._retry_policy = original
    assert text == "好了", f"重试后应该成功，实际 {text!r}"
    assert adapter.calls == 3, f"应该试 3 次，实际 {adapter.calls}"


def test_single_text_gives_up_after_max_retries():
    from core.saber.translator import _is_failed_result, translate_single_text
    adapter = _FlakyAdapter(ProviderSpec(key="test-always-fail", label="always-fail"), failures=99)
    _install_test_provider("test-always-fail", adapter)
    module, original = _fast_retry()
    try:
        text = translate_single_text("你好", "zh", "test-always-fail", api_key="k", model_name="m",
                                     rpm_limit_translation=0, max_retries=2)
    finally:
        module._retry_policy = original
    assert _is_failed_result(text), f"用尽重试要返回失败文本，实际 {text!r}"
    assert "翻译失败" in text
    assert adapter.calls == 2


def test_single_text_reports_unknown_and_unimplemented_provider():
    from core.saber.translator import translate_single_text
    unknown = translate_single_text("x", "zh", "不存在的服务商", max_retries=1)
    assert unknown.startswith("翻译失败") and "不支持的翻译提供商" in unknown
    declared = translate_single_text("x", "zh", "baidu", max_retries=1)
    assert declared.startswith("翻译失败") and "尚未实现" in declared


def test_batch_retry_recovers_failed_items():
    from core.saber.translator import translate_batch_text
    adapter = _BatchAdapter(ProviderSpec(key="test-batch", label="test-batch"))
    _install_test_provider("test-batch", adapter)
    module, original = _fast_retry()
    try:
        result = translate_batch_text(["a", "b"], "zh", "test-batch", api_key="k", model_name="m",
                                      rpm_limit_translation=0, max_retries=1, item_retries=2)
    finally:
        module._retry_policy = original
    assert result == ["甲", "乙"], f"失败条目应被逐条重试救回，实际 {result}"
    assert len(adapter.calls) == 2, "一次批量 + 一次单条"


def test_batch_keeps_original_when_item_never_recovers():
    from core.saber.translator import _is_failed_result, translate_batch_text

    class _DeadAdapter(_BatchAdapter):
        def translate_text(self, request, ctx):
            self.calls.append(request.text)
            return "<|0|>甲\n<|1|>【翻译失败】"

    adapter = _DeadAdapter(ProviderSpec(key="test-dead", label="test-dead"))
    _install_test_provider("test-dead", adapter)
    module, original = _fast_retry()
    try:
        result = translate_batch_text(["a", "b"], "zh", "test-dead", api_key="k", model_name="m",
                                      rpm_limit_translation=0, max_retries=1, item_retries=2)
    finally:
        module._retry_policy = original
    assert result[0] == "甲"
    assert _is_failed_result(result[1]), "救不回来的条目仍要标记为失败，交给渲染阶段保留原文"


# ---------------- 模型列表 ----------------

def test_list_models_returns_sorted_ids():
    from core.saber.translator import list_models
    models, error = list_models(f"{_base_url()}/v1", "k")
    assert models == ["m-a", "m-b"], f"实际 {models} / {error}"
    assert error == ""


def test_list_models_rejects_bad_url():
    from core.saber.translator import list_models
    models, error = list_models("")
    assert models == [] and error
    models, error = list_models("not-a-url")
    assert models == [] and "http" in error


def test_rate_limiter_sliding_window_and_reconfigure_preserves_state():
    from core.ratelimit import RateLimiter
    limiter = RateLimiter(2)
    assert limiter.acquire(timeout=0.05) is True
    assert limiter.acquire(timeout=0.05) is True
    # 相同速率 reconfigure 不能重置已有窗口计数（旧实现这里有 bug 会放行所有请求）
    limiter.reconfigure(2)
    assert limiter.acquire(timeout=0.05) is False, "第 3 次请求应被 2 RPM 滑动窗口拦截"


def test_batch_retry_merges_failed_items_into_single_call():
    import core.saber.translator as module
    calls = []

    class _BatchRetryAdapter:
        def translate_text(self, request, ctx):
            calls.append(request.text)
            if len(calls) == 1:
                return "<|0|>你好\n"   # 故意漏掉 1 和 2
            return "<|0|>世界\n<|1|>漫画"

    spec = ProviderSpec(key="test-batch-merge", label="测试合并重试",
                        capabilities=ProviderCapabilities(needs_api_key=False))
    registry.register(spec, lambda s: _BatchRetryAdapter())
    result = module.translate_batch_text(
        ["a", "b", "c"], "zh", "test-batch-merge", api_key="k", model_name="m",
        rpm_limit_translation=0, max_retries=1, item_retries=2, batch_retry=True,
    )
    assert result == ["你好", "世界", "漫画"]
    assert len(calls) == 2, f"2 条失败项应合并为 1 次补发请求（共 2 次），实际 {len(calls)} 次"


def test_translate_batch_stream_emits_items_incrementally():
    import core.saber.translator as module
    streamed = []

    class _StreamingAdapter:
        def translate_text(self, request, ctx):
            raise AssertionError("流式适配器应走 translate_text_stream")

        def translate_text_stream(self, request, ctx, *, on_delta=None, on_thinking=None, cancel_check=None):
            if on_thinking:
                on_thinking()
            for chunk in ("<|0|>早", "上好\n<|1|>你", "好啊\n<|2|>再见"):
                on_delta(chunk)
            return "<|0|>早上好\n<|1|>你好啊\n<|2|>再见"

    thinking_seen = []
    spec = ProviderSpec(key="test-stream-inc", label="测试流式增量",
                        capabilities=ProviderCapabilities(needs_api_key=False))
    registry.register(spec, lambda s: _StreamingAdapter())
    result = module.translate_batch_stream(
        ["a", "b", "c"], "zh", "test-stream-inc", api_key="k", model_name="m",
        rpm_limit_translation=0, max_retries=1, item_retries=0,
        on_item=lambda idx, txt: streamed.append((idx, txt)),
        on_thinking=lambda: thinking_seen.append(True),
    )
    assert thinking_seen == [True]
    assert streamed == [(0, "早上好"), (1, "你好啊"), (2, "再见")]
    assert result == ["早上好", "你好啊", "再见"]


def test_batch_parser_handles_swapped_and_fullwidth_tags():
    from core.saber.translator import _IncrementalBatchParser, _parse_batch_response

    raw = (
        "[[0]]之前那次…\n"
        "<|1>|嗯，因为从出生起就不在\n"
        "<｜2｜>母亲说想三个人一起生活\n"
        "<|3>DL-Raw.Se\n"
        "</4>我…\n"
        "<5|>当然明白啦!!"
    )
    expected = [
        "之前那次…",
        "嗯，因为从出生起就不在",
        "母亲说想三个人一起生活",
        "DL-Raw.Se",
        "我…",
        "当然明白啦!!",
    ]
    parsed = _parse_batch_response(raw, 6)
    assert parsed == expected, f"新旧/残缺编号标签应全部正确解析并清除：{parsed!r}"

    emitted = []
    inc = _IncrementalBatchParser(6)
    for ch in raw:
        emitted.extend(inc.feed(ch))
    emitted.extend(inc.finish())
    assert emitted == list(enumerate(expected)), f"流式解析器应兼容 [[n]] / <|n> / </n> / <|n>|：{emitted!r}"


def test_clean_translated_item_strips_leaked_multi_bubble_dump():
    from core.saber.translator import _clean_translated_item

    leaked = "<|6>|那我就先告辞了\n<|7>|啊，好的，多谢\n<|8>|说起来"
    assert _clean_translated_item(leaked) == "那我就先告辞了"
    assert _clean_translated_item("[[21]]对吧!!\n<|22>DL-Raw.Se\n<|23>我…") == "对吧!!"
    assert _clean_translated_item("<|12>|单独一条") == "单独一条"


def test_index_translate_adapter_protocol_and_prompt():
    from core.trans.adapters.index_translate import (
        INDEX_TRANSLATE_MODELS,
        IndexTranslateAdapter,
        build_index_translate_prompt,
    )

    spec = registry.get("index_translate")
    assert spec is not None and spec.capabilities.needs_api_key is False
    assert "index-translate.bilibili.com" in spec.default_base_url

    req = TextRequest(
        text="待翻译文本：\n[[0]]〆切は間に合ったけど\n[[1]]黒戸くん",
        system_prompt="术语表：\n- 黒戸 → 黑户（男）",
        model="Index-Translate-35B-A3B",
        target_language="zh",
    )
    prompt = build_index_translate_prompt(req)
    assert "【硬性要求】专名/术语对照: 黒戸→黑户" in prompt
    assert "黒戸→黑户（男）" not in prompt, "括号备注必须从译名右侧剥离，避免被写进译文"
    assert "黑户:男" in prompt
    assert "[[0]]〆切は間に合ったけど" in prompt
    assert "严格保留对应的 [[n]] 编号前缀" in prompt

    adapter = IndexTranslateAdapter(spec)
    headers = adapter._headers(RequestContext())
    assert headers["User-Agent"] == "Index-Translate-Client/1.0"
    assert "Authorization" not in headers
    payload = adapter._payload(req, stream=True)
    assert payload["chat_template_kwargs"] == {"enable_thinking": False}
    assert payload["stream"] is True
    assert adapter.list_models(RequestContext()) == INDEX_TRANSLATE_MODELS


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    started = time.time()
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
    print(f"\n{len(tests) - failed}/{len(tests)} 项通过（{time.time() - started:.1f}s）")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
