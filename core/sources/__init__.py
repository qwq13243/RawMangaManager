"""源站层：来源注册表 + 域名解析 + 下载后端 + 统一 HTTP。

- `registry.py`：来源识别与能力声明（唯一真源）
- `domain.py`：域名漂移自愈（短路 + 冷却 + 统计）
- `download.py`：下载方式插件（图片序列 / 网盘直链 / …）
- `context.py`：共享值对象（MangaRef/ChapterRef/AssetResult/Completion/FetchContext）
- `result.py`：ChapterResult（ok / partial / failed / cancelled）
- `fetch.py`：统一 HTTP 传输的转发别名（实现在 core/http.py）
"""
from .context import AssetResult, ChapterRef, Completion, FetchContext, MangaRef, chapter_completion
from .domain import DomainProbe, DomainResolution, DomainResolver, host_of, normalize_domain
from .download import (CloudFileBackend, DownloadBackend, DownloadBackends, DownloadPlan,
                       DownloadPolicy, DownloadRunResult, DownloadTarget, ImageSequenceBackend,
                       backends, build_image_targets, run_download_plan)
from .fetch import HttpPolicy, build_session, describe_error, fetch_bytes, request
from .registry import (SourceAdapter, SourceCapabilities, SourceRegistry, SourceSpec, registry)
from .result import ChapterResult, count_pages

__all__ = [
    "AssetResult", "ChapterRef", "ChapterResult", "Completion", "FetchContext", "MangaRef",
    "chapter_completion", "count_pages",
    "CloudFileBackend", "DownloadBackend", "DownloadBackends", "DownloadPlan", "DownloadPolicy",
    "DownloadRunResult", "DownloadTarget", "ImageSequenceBackend", "backends",
    "build_image_targets", "run_download_plan",
    "DomainProbe", "DomainResolution", "DomainResolver", "host_of", "normalize_domain",
    "HttpPolicy", "build_session", "describe_error", "fetch_bytes", "request",
    "SourceAdapter", "SourceCapabilities", "SourceRegistry", "SourceSpec", "registry",
]
