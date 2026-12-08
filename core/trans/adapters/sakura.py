"""本地 Sakura（轻小说翻译模型）：`/chat/completions`，固定系统提示词，不需要 API Key。"""
from __future__ import annotations

from core.http import build_session
from core.http import request as http_request
from ..base import (HealthResult, ProviderError, ProviderSpec, RequestContext, TextRequest,
                    join_url)

SAKURA_SYSTEM_PROMPT = ("你是一个轻小说翻译模型，可以流畅通顺地以日本轻小说的风格将日文翻译成简体中文，"
                        "并联系上下文正确使用人称代词，不擅自添加原文中没有的代词。")


class SakuraAdapter:
    def __init__(self, spec: ProviderSpec, *, system_prompt: str = SAKURA_SYSTEM_PROMPT) -> None:
        self.spec = spec
        self.system_prompt = system_prompt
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
            raise ProviderError("Sakura 需要 Base URL")
        url = join_url(base_url, "chat/completions")
        payload = {
            "model": request.model or self.spec.default_model,
            "messages": [
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": f"将下面的日文文本翻译成中文：{request.text}"},
            ],
        }
        response = http_request(self._get_session(ctx), "POST", url,
                                headers={"Content-Type": "application/json"},
                                json=payload, policy=ctx.policy)
        response.raise_for_status()
        result = response.json()
        choices = result.get("choices") or []
        if not choices:
            raise ProviderError("Sakura 返回空 choices")
        return str(choices[0]["message"]["content"]).strip()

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
