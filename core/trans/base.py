"""翻译服务商适配器的契约层（"新增服务商 = 一个 adapter 文件 + 一行注册"）。

旧实现把 8 家服务商的请求构造写成 `core/saber/translator.py` 里的一条
`if model_provider == 'xxx': ... elif ...` 长链（约 180 行），新增一家要动翻译主流程。
这里把"怎么发请求"抽成 `ProviderAdapter`，主流程只负责限流/重试/结果解析。

约定：
- adapter 只做"一次文本请求"，不做重试、不做限流（那是 `translate_single_text` 的事）；
- adapter 失败一律抛异常，由调用方的重试策略决定怎么退避；
- adapter 的构造只依赖 `ProviderSpec`，所以注册表能用 `factory(spec)` 延迟创建。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable

from core.http import HttpPolicy


@dataclass(frozen=True)
class ProviderCapabilities:
    """服务商能力声明：UI 靠它决定显示哪些字段，主流程靠它决定怎么组织请求。"""

    needs_api_key: bool = True
    needs_prompt: bool = False            # 自带提示词模板（sakura）
    supports_temperature: bool = False
    supports_batch: bool = True
    base_url_from_settings: bool = False  # custom / azure / llama.cpp 这类自填地址
    openai_compatible: bool = True
    supports_system_prompt: bool = True
    supports_model_list: bool = True      # 能不能列模型（custom/ollama 可以，caiyun 不行）
    translation_pairs: Tuple[Tuple[str, str], ...] = (("ja", "zh"),)
    note: str = ""                        # 设置页里的一行说明（可为空）


@dataclass(frozen=True)
class ProviderSpec:
    key: str
    label: str
    default_base_url: str = ""
    default_model: str = ""
    capabilities: ProviderCapabilities = field(default_factory=ProviderCapabilities)

    @property
    def needs_api_key(self) -> bool:
        return self.capabilities.needs_api_key

    @property
    def editable_base_url(self) -> bool:
        return self.capabilities.base_url_from_settings


@dataclass(frozen=True)
class TextRequest:
    """一次文本翻译请求（批量翻译时整批文本就是一条 request）。"""

    text: str
    system_prompt: str = ""
    model: str = ""
    target_language: str = "zh"
    temperature: Optional[float] = None
    timeout: float = 60.0

    def messages(self, default_prompt: str = "") -> List[Dict[str, str]]:
        prompt = self.system_prompt or default_prompt
        items: List[Dict[str, str]] = []
        if prompt:
            items.append({"role": "system", "content": prompt})
        items.append({"role": "user", "content": self.text})
        return items


@dataclass(frozen=True)
class RequestContext:
    """出网所需的一切：地址、密钥、会话、超时策略。"""

    api_key: str = ""
    base_url: str = ""
    policy: HttpPolicy = field(default_factory=lambda: HttpPolicy(timeout=(10.0, 60.0), max_attempts=2))
    session: Any = None
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class HealthResult:
    ok: bool
    message: str = ""
    sample: str = ""


@runtime_checkable
class ProviderAdapter(Protocol):
    spec: ProviderSpec

    def translate_text(self, request: TextRequest, ctx: RequestContext) -> str: ...

    def list_models(self, ctx: RequestContext) -> List[str]: ...

    def healthcheck(self, ctx: RequestContext) -> HealthResult: ...


class ProviderError(RuntimeError):
    """服务商返回了不可用的结果（缺 key、缺地址、返回格式不对……）。"""


class ProviderNotImplemented(ProviderError):
    """声明了但还没实现的服务商（baidu / youdao）。"""


DEFAULT_SYSTEM_PROMPT = ("你是一个专业的漫画翻译助手。请将外语漫画文本翻译成流畅、自然的中文。"
                         "保留原文的情感和语调。")


def strip_base_url(base_url: str) -> str:
    return str(base_url or "").strip().rstrip("/")


def join_url(base_url: str, path: str) -> str:
    return f"{strip_base_url(base_url)}/{str(path).lstrip('/')}"


def default_ctx(spec: ProviderSpec, *, api_key: str = "", base_url: str = "",
                timeout: float = 60.0, session: Any = None) -> RequestContext:
    policy = HttpPolicy(timeout=(min(10.0, timeout), timeout), max_attempts=2)
    return RequestContext(api_key=api_key or "", base_url=base_url or spec.default_base_url,
                          policy=policy, session=session)
