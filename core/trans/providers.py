"""服务商注册表的兼容门面。

历史上这里放着 `ProviderSpec` / `ProviderCapabilities` / `ProviderRegistry` 和内置清单，
现在它们分别搬到了 `core/trans/base.py`（契约）与 `core/trans/registry.py`（注册表 + 工厂）。
本文件保留同名导出，旧 import（`from core.trans.providers import registry`）继续可用。
"""
from __future__ import annotations

from .base import (ProviderAdapter, ProviderCapabilities, ProviderError, ProviderNotImplemented,
                   ProviderSpec, RequestContext, TextRequest)
from .registry import ProviderRegistry, registry

__all__ = [
    "ProviderAdapter", "ProviderCapabilities", "ProviderError", "ProviderNotImplemented",
    "ProviderSpec", "ProviderRegistry", "RequestContext", "TextRequest", "registry",
]
