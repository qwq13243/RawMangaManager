"""兼容转发：HTTP 传输层已移动到 core/http.py（爬虫与翻译共用同一份实现）。"""
from core.http import (DEFAULT_UA, HttpPolicy, build_session, describe_error, fetch_bytes,
                       request)

__all__ = ["DEFAULT_UA", "HttpPolicy", "build_session", "describe_error", "fetch_bytes", "request"]
