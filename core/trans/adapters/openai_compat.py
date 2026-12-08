"""OpenAI 兼容协议族（siliconflow / deepseek / volcano / custom）。

只做"一条 chat/completions 请求"，重试/限流/退避由调用方负责。
本地服务（localhost / 127.0.0.1）走 `create_openai_client` 的无代理分支，
避免系统代理把本地请求劫走（旧实现踩过这个坑，这里保持不变）。
"""
from __future__ import annotations

from typing import List, Optional

from core.ratelimit import CancelWatcher
from core.saber.openai_helpers import create_openai_client
from ..base import (DEFAULT_SYSTEM_PROMPT, HealthResult, ProviderError, ProviderSpec,
                    RequestContext, TextRequest, strip_base_url)


def list_models_via_http(base_url: str, api_key: str = "", timeout: float = 10.0) -> List[str]:
    """GET {base}/models（ollama 的 /api 会退到 /api/tags），失败返回空列表。"""
    import requests

    base = strip_base_url(base_url)
    if not base:
        return []
    candidates = [base]
    if "/v1" not in base.lower():
        candidates.append(base + "/v1")
    if base.lower().endswith("/api"):
        candidates.append(base + "/tags")

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    for candidate in candidates:
        try:
            response = requests.get(f"{candidate}/models", headers=headers, timeout=timeout)
            if response.status_code != 200:
                continue
            data = response.json()
            raw = data.get("data") if isinstance(data, dict) else None
            if raw is None and isinstance(data, dict):
                raw = data.get("models") or data.get("model") or []
            names = []
            for item in raw or []:
                if isinstance(item, dict):
                    name = item.get("id") or item.get("name") or item.get("model")
                else:
                    name = str(item)
                if name:
                    names.append(str(name))
            if names:
                return sorted(set(names))
        except Exception:      # noqa: BLE001  列模型失败不该影响主流程
            continue
    return []


class OpenAiCompatAdapter:
    """OpenAI 兼容服务商（靠 ProviderSpec 参数化，不再一家一段 if）。"""

    def __init__(self, spec: ProviderSpec, *, api_key_error: str = "",
                 require_base_url_error: str = "", default_prompt: str = DEFAULT_SYSTEM_PROMPT,
                 temperature: Optional[float] = None) -> None:
        self.spec = spec
        self.api_key_error = api_key_error or f"{spec.label} 需要 API Key"
        self.require_base_url_error = require_base_url_error
        self.default_prompt = default_prompt
        self.temperature = temperature

    # ---------- 内部 ----------
    def _client(self, request: TextRequest, ctx: RequestContext):
        if self.spec.capabilities.needs_api_key and not (ctx.api_key or "").strip():
            raise ProviderError(self.api_key_error)
        base_url = strip_base_url(ctx.base_url or self.spec.default_base_url)
        if not base_url and self.require_base_url_error:
            raise ProviderError(self.require_base_url_error)
        if not request.model and not self.spec.default_model:
            raise ProviderError(f"{self.spec.label} 需要模型名称")
        return create_openai_client(api_key=(ctx.api_key or "not-needed"), base_url=base_url,
                                    timeout=request.timeout or 60.0,
                                    proxy=(ctx.extra or {}).get("proxy"))

    # ---------- ProviderAdapter ----------
    def translate_text(self, request: TextRequest, ctx: RequestContext) -> str:
        cancel_check = (ctx.extra or {}).get("cancel_check")
        if cancel_check and cancel_check():
            return ""
        client = self._client(request, ctx)
        kwargs = {}
        temperature = request.temperature if request.temperature is not None else self.temperature
        if temperature is not None and self.spec.capabilities.supports_temperature:
            kwargs["temperature"] = temperature

        def _close_client():
            close_fn = getattr(client, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:      # noqa: BLE001
                    pass

        try:
            with CancelWatcher(cancel_check, _close_client):
                response = client.chat.completions.create(
                    model=request.model or self.spec.default_model,
                    messages=request.messages(self.default_prompt),
                    **kwargs,
                )
        except Exception:
            if cancel_check and cancel_check():
                return ""
            raise
        finally:
            _close_client()

        if cancel_check and cancel_check():
            return ""
        choices = getattr(response, "choices", None) or []
        if not choices:
            raise ProviderError(f"{self.spec.label} 返回空结果")
        content = getattr(getattr(choices[0], "message", None), "content", None)
        if content is None:
            raise ProviderError(f"{self.spec.label} 返回格式错误")
        return str(content).strip()

    def translate_text_stream(self, request: TextRequest, ctx: RequestContext, *,
                              on_delta=None, on_thinking=None, cancel_check=None) -> str:
        """流式调用 chat/completions，逐块回调正文增量，避免大批量响应长时间静默超时。"""
        cancel_check = cancel_check or (ctx.extra or {}).get("cancel_check")
        if cancel_check and cancel_check():
            return ""
        client = self._client(request, ctx)
        kwargs = {}
        temperature = request.temperature if request.temperature is not None else self.temperature
        if temperature is not None and self.spec.capabilities.supports_temperature:
            kwargs["temperature"] = temperature
        stream = None

        def _abort():
            if stream is not None:
                close_stream = getattr(stream, "close", None)
                if callable(close_stream):
                    try:
                        close_stream()
                    except Exception:      # noqa: BLE001
                        pass
            close_client = getattr(client, "close", None)
            if callable(close_client):
                try:
                    close_client()
                except Exception:      # noqa: BLE001
                    pass

        chunks: List[str] = []
        notified_thinking = False
        try:
            with CancelWatcher(cancel_check, _abort):
                stream = client.chat.completions.create(
                    model=request.model or self.spec.default_model,
                    messages=request.messages(self.default_prompt),
                    stream=True,
                    **kwargs,
                )
                for chunk in stream:
                    if cancel_check and cancel_check():
                        break
                    choices = getattr(chunk, "choices", None) or []
                    if not choices:
                        continue
                    delta = getattr(choices[0], "delta", None)
                    if delta is None:
                        continue
                    reasoning = getattr(delta, "reasoning_content", None) or ""
                    if reasoning and not notified_thinking and on_thinking is not None:
                        notified_thinking = True
                        on_thinking()
                    piece = getattr(delta, "content", None) or ""
                    if piece:
                        chunks.append(piece)
                        if on_delta is not None:
                            on_delta(piece)
        except Exception:
            if not (cancel_check and cancel_check()):
                raise
        finally:
            _abort()
        result = "".join(chunks).strip()
        if not result and not (cancel_check and cancel_check()):
            raise ProviderError(f"{self.spec.label} 流式返回空结果")
        return result

    def list_models(self, ctx: RequestContext) -> List[str]:
        if not self.spec.capabilities.supports_model_list:
            return []
        base_url = strip_base_url(ctx.base_url or self.spec.default_base_url)
        return list_models_via_http(base_url, ctx.api_key or "")

    def healthcheck(self, ctx: RequestContext) -> HealthResult:
        request = TextRequest(text="Hello", model=self.spec.default_model, timeout=15.0)
        try:
            text = self.translate_text(request, ctx)
        except Exception as error:      # noqa: BLE001
            return HealthResult(ok=False, message=f"{type(error).__name__}: {error}")
        return HealthResult(ok=True, message="连接成功！", sample=text)
