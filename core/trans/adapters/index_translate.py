"""B站开源 Index-Translate（https://index-translate.bilibili.com/v1）适配器。

严格遵循官方 `bilibili/Index-Translate/inference/llm/call_api.py` 协议：
- 官方客户端头：`User-Agent: Index-Translate-Client/1.0`（避免 OpenAI Python SDK 默认 UA 触发 412）；
- 关闭思考模式：`chat_template_kwargs: {"enable_thinking": False}`，防止 CoT 替代译文；
- 单轮 `instTrans` 规范提示词（支持批量 `[[n]]` 与术语表硬约束，也支持流式 SSE 边收边出图）；
- 无需 API Key，内置模型清单：`Index-Translate-35B-A3B` / `Index-Translate-9B` / `Index-Translate-2B`。
"""
from __future__ import annotations

import json
import re
from typing import List, Optional

import requests

from core.ratelimit import CancelWatcher
from ..base import (
    HealthResult,
    ProviderError,
    ProviderSpec,
    RequestContext,
    TextRequest,
    join_url,
    strip_base_url,
)

INDEX_TRANSLATE_MODELS = [
    "Index-Translate-35B-A3B",
    "Index-Translate-9B",
    "Index-Translate-2B",
]
INDEX_TRANSLATE_UA = "Index-Translate-Client/1.0"

_LANG_NAMES = {
    "zh": "中文",
    "ja": "日语",
    "en": "英语",
    "ko": "韩语",
}
_BATCH_MARKER_RE = re.compile(r"(?:\[\[\s*0\s*\]\]|<\|0\|>)")


def _strip_think(text: str) -> str:
    if "</think>" in text:
        text = text.split("</think>", 1)[1]
    return text.strip().removeprefix("<think>").strip()


_TRAILING_NOTE_RE = re.compile(r"[（(]([^（）()]{1,40})[）)]\s*$")


def _extract_glossary_constraints(system_prompt: str) -> List[str]:
    """从 system_prompt 提取术语表条目，转成 Index-Translate 原生【硬性要求】格式。

    注意：Index-Translate 会把 `A→B` 右侧原样替换进译文，因此必须把括号内的性别/口吻备注
    从右侧剥离，避免把 `（男）` 直接翻进台词。
    """
    if not system_prompt:
        return []
    terms = []
    notes = []
    for line in system_prompt.splitlines():
        s = line.strip()
        if s.startswith("- ") and ("→" in s or "->" in s):
            body = s[2:].strip()
            note = ""
            m = _TRAILING_NOTE_RE.search(body)
            if m:
                note = m.group(1).strip()
                body = body[:m.start()].strip()
            parts = re.split(r"\s*(?:→|->)\s*", body, maxsplit=1)
            if len(parts) == 2 and parts[0].strip() and parts[1].strip():
                src, dst = parts[0].strip(), parts[1].strip()
                terms.append(f"{src}→{dst}")
                if note:
                    notes.append(f"{dst}:{note}")
    out = []
    if terms:
        out.append(f"【硬性要求】专名/术语对照: {'、'.join(terms[:60])}")
    if notes:
        out.append(f"【注意】角色性别与称呼参考（切勿将说明文字写进译文）: {'；'.join(notes[:30])}")
    return out


def build_index_translate_prompt(request: TextRequest) -> str:
    """将 TextRequest 构造成 Index-Translate 官方 instTrans 单轮翻译指令。"""
    tgt = _LANG_NAMES.get((request.target_language or "zh").lower(), "中文")
    raw_text = str(request.text or "").strip()
    sys_prompt = str(request.system_prompt or "").strip()

    is_batch = bool(_BATCH_MARKER_RE.search(raw_text))
    # 如果是 _assemble_batch_prompt 拼出来的带说明前缀文本，抽出“待翻译文本：”之后的纯源文
    if is_batch and "待翻译文本：" in raw_text:
        source_body = raw_text.split("待翻译文本：", 1)[1].strip()
    else:
        source_body = raw_text

    constraints = _extract_glossary_constraints(sys_prompt)
    if is_batch:
        constraints.append("【硬性要求】每行必须严格保留对应的 [[n]] 编号前缀，不要增删、合并或改写编号。")
    constraints.append("【注意】翻译自然流畅，忠实保留漫画原句口语、情感与语气。")

    req_lines = [f"{i + 1}. {c}" for i, c in enumerate(constraints)]
    return (
        f"请将以下日语漫画台词翻译成{tgt}，并且严格遵循所有约束要求。\n\n"
        f"【源文】\n{source_body}\n\n"
        f"【约束要求】\n" + "\n".join(req_lines) + "\n\n"
        "只输出译文，不要有任何额外说明。"
    )


class IndexTranslateAdapter:
    """B站 Index-Translate 官方协议适配器（同步 + 流式 SSE）。"""

    def __init__(self, spec: ProviderSpec) -> None:
        self.spec = spec

    def _endpoint(self, ctx: RequestContext) -> str:
        base = strip_base_url(ctx.base_url or self.spec.default_base_url)
        if not base:
            raise ProviderError("Index-Translate 缺少 Base URL")
        if base.endswith("/chat/completions"):
            return base
        return join_url(base, "chat/completions")

    def _headers(self, ctx: RequestContext) -> dict:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": INDEX_TRANSLATE_UA,
        }
        api_key = (ctx.api_key or "").strip()
        if api_key and api_key.lower() != "not-needed":
            headers["Authorization"] = f"Bearer {api_key}"
        return headers

    def _proxies(self, ctx: RequestContext) -> Optional[dict]:
        proxy = str((ctx.extra or {}).get("proxy") or "").strip()
        if not proxy:
            return None
        if "://" not in proxy:
            proxy = f"http://{proxy}"
        return {"http": proxy, "https": proxy}

    def _payload(self, request: TextRequest, *, stream: bool) -> dict:
        return {
            "model": request.model or self.spec.default_model or INDEX_TRANSLATE_MODELS[0],
            "messages": [{"role": "user", "content": build_index_translate_prompt(request)}],
            "temperature": 0.0 if request.temperature is None else float(request.temperature),
            "max_tokens": 4096,
            "stream": stream,
            "chat_template_kwargs": {"enable_thinking": False},
        }

    def translate_text(self, request: TextRequest, ctx: RequestContext) -> str:
        cancel_check = (ctx.extra or {}).get("cancel_check")
        if cancel_check and cancel_check():
            return ""
        url = self._endpoint(ctx)
        timeout = float(request.timeout or 60.0)
        session = requests.Session()
        resp = None

        def _abort():
            if resp is not None:
                try:
                    resp.close()
                except Exception:      # noqa: BLE001
                    pass
            try:
                session.close()
            except Exception:      # noqa: BLE001
                pass

        try:
            with CancelWatcher(cancel_check, _abort):
                resp = session.post(
                    url,
                    headers=self._headers(ctx),
                    json=self._payload(request, stream=False),
                    timeout=(min(15.0, timeout), timeout),
                    proxies=self._proxies(ctx),
                )
        except Exception:
            if cancel_check and cancel_check():
                return ""
            raise
        finally:
            _abort()

        if cancel_check and cancel_check():
            return ""
        if resp.status_code != 200:
            raise ProviderError(f"Index-Translate 返回 HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
        choices = data.get("choices") or []
        if not choices:
            raise ProviderError("Index-Translate 返回空结果")
        content = (choices[0].get("message") or {}).get("content")
        if content is None:
            raise ProviderError("Index-Translate 返回格式错误")
        return _strip_think(str(content))

    def translate_text_stream(
        self,
        request: TextRequest,
        ctx: RequestContext,
        *,
        on_delta=None,
        on_thinking=None,
        cancel_check=None,
    ) -> str:
        cancel_check = cancel_check or (ctx.extra or {}).get("cancel_check")
        if cancel_check and cancel_check():
            return ""
        url = self._endpoint(ctx)
        timeout = float(request.timeout or 90.0)
        session = requests.Session()
        resp = None

        def _abort():
            if resp is not None:
                try:
                    resp.close()
                except Exception:      # noqa: BLE001
                    pass
            try:
                session.close()
            except Exception:      # noqa: BLE001
                pass

        chunks: List[str] = []
        notified_thinking = False
        try:
            with CancelWatcher(cancel_check, _abort):
                resp = session.post(
                    url,
                    headers=self._headers(ctx),
                    json=self._payload(request, stream=True),
                    timeout=(min(15.0, timeout), timeout),
                    proxies=self._proxies(ctx),
                    stream=True,
                )
                if resp.status_code != 200:
                    body = ""
                    try:
                        body = resp.text[:200]
                    except Exception:      # noqa: BLE001
                        pass
                    raise ProviderError(f"Index-Translate 流式返回 HTTP {resp.status_code}: {body}")

                for raw_line in resp.iter_lines(decode_unicode=True):
                    if cancel_check and cancel_check():
                        break
                    if not raw_line:
                        continue
                    line = raw_line.strip()
                    if not line.startswith("data:"):
                        continue
                    body = line[5:].strip()
                    if body == "[DONE]":
                        break
                    try:
                        chunk = json.loads(body)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    delta = choices[0].get("delta") or {}
                    reasoning = delta.get("reasoning_content") or ""
                    if reasoning and not notified_thinking and on_thinking is not None:
                        notified_thinking = True
                        on_thinking()
                    piece = delta.get("content") or ""
                    if piece:
                        chunks.append(piece)
                        if on_delta is not None:
                            on_delta(piece)
        except Exception:
            if not (cancel_check and cancel_check()):
                raise
        finally:
            _abort()

        result = _strip_think("".join(chunks))
        if not result and not (cancel_check and cancel_check()):
            raise ProviderError("Index-Translate 流式返回空结果")
        return result

    def list_models(self, ctx: RequestContext) -> List[str]:
        return list(INDEX_TRANSLATE_MODELS)

    def healthcheck(self, ctx: RequestContext) -> HealthResult:
        req = TextRequest(text="こんにちは", model=self.spec.default_model, timeout=20.0)
        try:
            text = self.translate_text(req, ctx)
        except Exception as err:      # noqa: BLE001
            return HealthResult(ok=False, message=f"{type(err).__name__}: {err}")
        return HealthResult(ok=True, message="连接成功！", sample=text)
