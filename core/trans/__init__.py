"""翻译层：服务商契约 + 注册表 + adapter + 限流重试。

- `core/trans/base.py`：ProviderSpec / ProviderCapabilities / ProviderAdapter / TextRequest
- `core/trans/registry.py`：注册表（spec + factory），新增服务商只改这里一行
- `core/trans/adapters/`：各协议族的请求实现
- `core/saber/translator.py`：限流、重试、批量解析（真正的"编排"）
"""
from core.ratelimit import RateLimiter, RetryPolicy, parse_retry_after

from .base import (ProviderAdapter, ProviderCapabilities, ProviderError, ProviderNotImplemented,
                   ProviderSpec, RequestContext, TextRequest)
from .registry import ProviderRegistry, registry

__all__ = ["ProviderAdapter", "ProviderCapabilities", "ProviderError", "ProviderNotImplemented",
           "ProviderRegistry", "ProviderSpec", "RequestContext", "TextRequest", "registry",
           "RateLimiter", "RetryPolicy", "parse_retry_after"]
