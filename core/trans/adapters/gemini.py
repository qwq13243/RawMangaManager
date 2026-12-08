"""Google Gemini：走官方 OpenAI 兼容端点，请求体与 OpenAI 一致。

单独一个文件是为了把"必须填模型名"和错误提示收在这里，
将来 Google 换端点/加参数只改这一处。
"""
from __future__ import annotations

from typing import Optional

from ..base import DEFAULT_SYSTEM_PROMPT, ProviderError, ProviderSpec
from .openai_compat import OpenAiCompatAdapter


class GeminiAdapter(OpenAiCompatAdapter):
    def __init__(self, spec: ProviderSpec, *, default_prompt: str = DEFAULT_SYSTEM_PROMPT,
                 temperature: Optional[float] = None) -> None:
        super().__init__(spec,
                         api_key_error="Gemini 需要 API Key",
                         require_base_url_error="Gemini 需要 Base URL",
                         default_prompt=default_prompt,
                         temperature=temperature)

    def _client(self, request, ctx):
        if not (request.model or self.spec.default_model):
            raise ProviderError("Gemini 需要模型名称 (例如 gemini-1.5-flash-latest)")
        return super()._client(request, ctx)
