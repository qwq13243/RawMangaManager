"""源站注册表：来源识别与能力声明的唯一真源。

旧实现里"这是哪个源"的判断写了三份（core/utils.guess_source_from_url、
core/workers.BatchUpdateWorker、ui/dialogs.refresh_chapters），对未知 URL 的结论还不一致
（空串 / rawkuma / rawkuma）；UI 的搜索源清单也是硬编码的三个字符串。
现在统一走这里：新增一个源站 = 新增一个 SourceSpec + 注册，UI 自动出现。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .domain import host_of

logger = logging.getLogger("manga.sources")


@dataclass(frozen=True)
class SourceCapabilities:
    search: bool = True
    canonical_url: bool = False          # 是否需要 URL 规范化（nicomanga 的搜索式 URL）
    cover: bool = True
    direct_download: bool = False        # 是否有网盘/直链下载
    mirror_hosts: Tuple[str, ...] = ()   # 域名漂移种子（klmanga 的后缀列表）
    host_pattern: Optional[str] = None   # 匹配域名的正则


@dataclass(frozen=True)
class SourceSpec:
    key: str                             # "klmanga"（入库、日志用）
    label: str                           # "KlManga"（展示）
    aliases: Tuple[str, ...] = ()        # 历史写法（"KlManga" / "Rawkuma"）
    substring: Tuple[str, ...] = ()      # URL 里出现即认为属于该源
    capabilities: SourceCapabilities = field(default_factory=SourceCapabilities)


class SourceAdapter:
    """把现有的 scraper 包一层：统一入口 + 能力声明 + 来源匹配。"""

    def __init__(self, spec: SourceSpec, scraper):
        self.spec = spec
        self.scraper = scraper

    # ---- 身份 ----
    @property
    def key(self) -> str:
        return self.spec.key

    @property
    def label(self) -> str:
        return self.spec.label

    @property
    def capabilities(self) -> SourceCapabilities:
        return self.spec.capabilities

    def matches_url(self, url: str) -> bool:
        text = str(url or "").lower()
        if not text:
            return False
        if self.spec.capabilities.host_pattern:
            return bool(re.fullmatch(self.spec.capabilities.host_pattern, host_of(text)))
        return any(token in text for token in self.spec.substring)

    # ---- 转发到 scraper（保持旧调用点可用）----
    def __getattr__(self, name):
        return getattr(self.scraper, name)

    # ---- 统一入口（新代码用这些）----
    def search(self, keyword: str):
        return self.scraper.search(keyword)

    def list_chapters(self, manga_url: str):
        return self.scraper.get_chapters(manga_url)

    def cover(self, manga_url: str, chapter_url: str = ""):
        return self.scraper.download_manga_cover(manga_url, "", chapter_url=chapter_url) \
            if False else None      # 封面需要 save_dir，仍由调用方走 download_manga_cover

    def download_chapter(self, **kwargs):
        return self.scraper.download_chapter(**kwargs)

    def download_chapter_result(self, **kwargs):
        """返回 ChapterResult（区分 ok / partial / failed / cancelled）。"""
        return self.scraper.download_chapter_result(**kwargs)


class SourceRegistry:
    def __init__(self):
        self._adapters: Dict[str, SourceAdapter] = {}
        self._aliases: Dict[str, str] = {}
        self._loaded = False

    # ---- 注册 ----
    def register(self, spec: SourceSpec, scraper) -> SourceAdapter:
        adapter = SourceAdapter(spec, scraper)
        self._adapters[spec.key] = adapter
        self._aliases[spec.key.lower()] = spec.key
        self._aliases[spec.label.lower()] = spec.key
        for alias in spec.aliases:
            self._aliases[alias.lower()] = spec.key
        return adapter

    def load_builtin(self) -> None:
        """惰性注册内置源站（避免 import 时就拉起整个爬虫栈）。"""
        if self._loaded:
            return
        self._loaded = True
        try:
            from fast_scrapers import FAST_SCRAPERS, KlMangaFastScraper, NicoMangaFastScraper
        except Exception:      # noqa: BLE001
            logger.error("加载内置源站失败", exc_info=True)
            return

        self.register(SourceSpec(
            key="klmanga", label="KlManga", aliases=("KlManga",),
            substring=("klmanga.",),
            capabilities=SourceCapabilities(
                canonical_url=False, direct_download=False,
                mirror_hosts=KlMangaFastScraper._SEED_DOMAINS,
                host_pattern=KlMangaFastScraper._HOST_PATTERN),
        ), FAST_SCRAPERS["klmanga"])

        self.register(SourceSpec(
            key="nicomanga", label="NicoManga", aliases=("NicoManga",),
            substring=("nicomanga.",),
            capabilities=SourceCapabilities(canonical_url=True, direct_download=True,
                                            mirror_hosts=NicoMangaFastScraper._SEED_DOMAINS,
                                            host_pattern=NicoMangaFastScraper._HOST_PATTERN),
        ), FAST_SCRAPERS["nicomanga"])

        self.register(SourceSpec(
            key="rawkuma", label="Rawkuma", aliases=("Rawkuma",),
            substring=("rawkuma.",),
            capabilities=SourceCapabilities(search=False, direct_download=True,
                                            host_pattern=r"rawkuma\.[a-z]+"),
        ), FAST_SCRAPERS["rawkuma"])

    # ---- 查询 ----
    def get(self, key_or_alias: str) -> Optional[SourceAdapter]:
        if not key_or_alias:
            return None
        self.load_builtin()
        resolved = self._aliases.get(str(key_or_alias).strip().lower())
        return self._adapters.get(resolved) if resolved else None

    def all(self) -> List[SourceAdapter]:
        self.load_builtin()
        return list(self._adapters.values())

    def searchable(self) -> List[SourceAdapter]:
        return [a for a in self.all() if a.capabilities.search]

    def resolve_url(self, url: str, hint: str = "") -> Tuple[Optional[SourceAdapter], str]:
        """按 URL 识别来源；识别不出时尝试用 hint（历史 source_site 字段）。"""
        self.load_builtin()
        for adapter in self._adapters.values():
            if adapter.matches_url(url):
                return adapter, adapter.key
        if hint:
            adapter = self.get(hint)
            if adapter is not None:
                return adapter, adapter.key
        return None, ""


def needs_url_normalization(key: str) -> bool:
    """该源站是否需要 URL 规范化（例如 nicomanga 的搜索式 URL）。

    调用方不要自己写 `if source == "nicomanga"`，改成问注册表的能力声明。
    """
    adapter = registry.get(key)
    return bool(adapter and adapter.capabilities.canonical_url)


registry = SourceRegistry()
