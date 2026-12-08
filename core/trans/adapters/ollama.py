"""本地 ollama：`/api/chat`，不需要 API Key，模型名必须填本地已拉取的模型。"""
from __future__ import annotations

from core.http import build_session
from core.http import request as http_request
from ..base import (DEFAULT_SYSTEM_PROMPT, HealthResult, ProviderError, ProviderSpec,
                    RequestContext, TextRequest, join_url)


class OllamaAdapter:
    def __init__(self, spec: ProviderSpec, *, default_prompt: str = DEFAULT_SYSTEM_PROMPT) -> None:
        self.spec = spec
        self.default_prompt = default_prompt
        self._session = None

    def _get_session(self, ctx: RequestContext):
        if ctx.session is not None:
            return ctx.session
        if self._session is None:
            self._session = build_session()
        return self._session

    def translate_text(self, request: TextRequest, ctx: RequestContext) -> str:
        base_url = ctx.base_url or self.spec.default_base_url
        if not base_url:
            raise ProviderError("ollama 需要 Base URL")
        if not (request.model or self.spec.default_model):
            raise ProviderError("ollama 需要模型名称（填本地已拉取的模型）")
        url = join_url(base_url, "chat")
        payload = {
            "model": request.model or self.spec.default_model,
            "messages": request.messages(self.default_prompt),
            "stream": False,
        }
        response = http_request(self._get_session(ctx), "POST", url, json=payload, policy=ctx.policy)
        response.raise_for_status()
        result = response.json()
        message = result.get("message") if isinstance(result, dict) else None
        if not isinstance(message, dict) or "content" not in message:
            raise ProviderError(f"Ollama返回格式错误: {str(result)[:120]}")
        return str(message["content"]).strip()

    def list_models(self, ctx: RequestContext) -> list:
        from .openai_compat import list_models_via_http
        return list_models_via_http(ctx.base_url or self.spec.default_base_url, ctx.api_key)

    def healthcheck(self, ctx: RequestContext) -> HealthResult:
        try:
            sample = self.translate_text(TextRequest(text="こんにちは", model=self.spec.default_model,
                                                     timeout=15.0), ctx)
        except Exception as error:      # noqa: BLE001
            return HealthResult(ok=False, message=f"{type(error).__name__}: {error}")
        return HealthResult(ok=True, message="连接成功！", sample=sample)
