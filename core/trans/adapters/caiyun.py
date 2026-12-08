"""彩云小译：`POST {base}/translator`，用 `X-Authorization: token <key>`，按语言对直接翻译。"""
from __future__ import annotations

import time

from core.http import build_session
from core.http import request as http_request
from ..base import (HealthResult, ProviderError, ProviderSpec, RequestContext, TextRequest,
                    join_url)

# 语言对 → 彩云的方向参数
_TRANS_TYPE = {
    ("ja", "zh"): "ja2zh",
    ("en", "zh"): "en2zh",
    ("zh", "en"): "zh2en",
    ("zh", "ja"): "zh2ja",
}


class CaiyunAdapter:
    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec
        self._session = None

    def _get_session(self, ctx: RequestContext):
        if ctx.session is not None:
            return ctx.session
        if self._session is None:
            self._session = build_session()
        return self._session

    def _trans_type(self, request: TextRequest) -> str:
        """方向判断与旧实现一致：先按目标语言定，模型名带 ja/en 时再纠正源语言。"""
        target = str(request.target_language or "zh").lower()
        if target == "en":
            base = "zh2en"
        elif target == "ja":
            base = "zh2ja"
        else:
            base = "auto2zh"

        model = str(request.model or "").lower()
        if "japan" in model or "ja" in model:
            return _TRANS_TYPE.get(("ja", target), "ja2zh")
        if "en" in model:
            return _TRANS_TYPE.get(("en", target), "en2zh")
        return base

    def translate_text(self, request: TextRequest, ctx: RequestContext) -> str:
        if not (ctx.api_key or "").strip():
            raise ProviderError("彩云小译需要 API Key")
        base_url = ctx.base_url or self.spec.default_base_url
        if not base_url:
            raise ProviderError("彩云小译需要 Base URL")
        payload = {
            "source": [request.text],
            "trans_type": self._trans_type(request),
            "request_id": f"comic_translator_{int(time.time())}",
            "detect": True,
            "media": "text",
        }
        response = http_request(self._get_session(ctx), "POST", join_url(base_url, "translator"),
                                allow_redirects=False,
                                headers={"Content-Type": "application/json",
                                         "X-Authorization": f"token {ctx.api_key}"},
                                json=payload, policy=ctx.policy)
        response.raise_for_status()
        result = response.json()
        target = result.get("target") if isinstance(result, dict) else None
        if not target:
            raise ProviderError(f"彩云小译返回格式错误: {str(result)[:120]}")
        return str(target[0]).strip()

    def list_models(self, ctx: RequestContext) -> list:
        return []       # 彩云没有模型概念

    def healthcheck(self, ctx: RequestContext) -> HealthResult:
        try:
            sample = self.translate_text(TextRequest(text="こんにちは", timeout=15.0), ctx)
        except Exception as error:      # noqa: BLE001
            return HealthResult(ok=False, message=f"{type(error).__name__}: {error}")
        return HealthResult(ok=True, message="连接成功！", sample=sample)
