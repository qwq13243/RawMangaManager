"""源站注册表：来源识别与能力声明的唯一真源。

来源识别和搜索源清单都使用同一个注册表，未知源始终返回空结果。
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .domain import host_of

logger = logging.getLogger("manga.sources")


@dataclass(frozen=True)
class SourceCapabilities:
    search: bool = True
    language: str = "ja"
    acquisition: str = "pages"
    canonical_url: bool = False          # 是否需要 URL 规范化（nicomanga 的搜索式 URL）
    cover: bool = True
    direct_download: bool = False        # 是否有网盘/直链下载
    mirror_hosts: Tuple[str, ...] = ()   # 域名漂移种子（klmanga 的后缀列表）
    host_pattern: Optional[str] = None   # 匹配域名的正则


@dataclass(frozen=True)
class SourceSpec:
    key: str                             # "klmanga"（入库、日志用）
    label: str                           # "KlManga"（展示）
    aliases: Tuple[str, ...] = ()        # 历史写法
    substring: Tuple[str, ...] = ()      # URL 里出现即认为属于该源
    capabilities: SourceCapabilities = field(default_factory=SourceCapabilities)


class SourceAdapter:
    """把现有的 scraper 包一层：统一入口 + 能力声明 + 来源匹配。"""

    def __init__(self, spec: SourceSpec, scraper, origin="builtin", plugin_path=""):
        self.spec = spec
        self.scraper = scraper
        self.origin = origin
        self.plugin_path = plugin_path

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
    def __init__(self, plugins_dir=None, *, use_cache=True):
        self.use_cache = use_cache
        self._adapters: Dict[str, SourceAdapter] = {}
        self._aliases: Dict[str, str] = {}
        self._loaded = False
        self._plugins_loaded = False
        self._lock = threading.RLock()
        self.plugins_dir = plugins_dir
        self.plugin_errors: dict[str, str] = {}

    # ---- 注册 ----
    def _register_adapter(self, adapter):
        spec = adapter.spec
        aliases = {value.strip().casefold() for value in (spec.key, spec.label, *spec.aliases)}
        if spec.key in self._adapters or aliases.intersection(self._aliases):
            raise ValueError(f"源站 key 或别名已存在：{spec.key}")
        self._adapters[spec.key] = adapter
        self._aliases.update(dict.fromkeys(aliases, spec.key))
        return adapter

    def register(self, spec: SourceSpec, scraper, origin="builtin", plugin_path="") -> SourceAdapter:
        with self._lock:
            return self._register_adapter(SourceAdapter(spec, scraper, origin, plugin_path))

    def load_builtin(self) -> None:
        """惰性注册内置源站（避免 import 时就拉起整个爬虫栈）。"""
        with self._lock:
            self._load_builtin()

    def _load_builtin(self):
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

        from .originals import add_originals
        add_originals(self)
        from .domain_sync import domain_sync
        if self.use_cache:
            domain_sync.apply_cache(tuple(self._adapters.values()))

    def _plugins_path(self):
        from pathlib import Path
        from core.db import APP_ROOT
        path = Path(self.plugins_dir or "sources_plugins")
        return (APP_ROOT / path).resolve()

    def load_plugins(self, plugins_dir=None):
        from .plugin_loader import discover_plugins, dispose_plugin, load_plugin
        with self._lock:
            self.load_builtin()
            if plugins_dir is not None:
                self.plugins_dir = plugins_dir
            self._plugins_loaded = True
            folder = self._plugins_path()
            for path in discover_plugins(folder):
                if any(adapter.plugin_path == str(path) for adapter in self._adapters.values()):
                    continue
                adapter = None
                try:
                    adapter = load_plugin(path)
                    self._register_adapter(adapter)
                    self.plugin_errors.pop(path.name, None)
                except (Exception, SystemExit) as error:
                    if adapter is not None:
                        dispose_plugin(adapter)
                    self.plugin_errors[path.name] = str(error) or type(error).__name__
                    logger.warning("忽略无法加载的源站插件 %s", path.name, exc_info=True)

    def _forget_plugin(self, key):
        from .plugin_loader import dispose_plugin
        dispose_plugin(self._adapters.pop(key))
        self._aliases = {alias: owner for alias, owner in self._aliases.items() if owner != key}

    def reload_plugins(self):
        with self._lock:
            for adapter in list(self._adapters.values()):
                if adapter.origin != "builtin":
                    self._forget_plugin(adapter.key)
            self.plugin_errors.clear()
            self.load_plugins()

    def import_plugin_file(self, src_path: str) -> SourceAdapter:
        from pathlib import Path
        from .plugin_loader import install_plugin
        with self._lock:
            if not self._plugins_loaded:
                self.load_plugins()
            return install_plugin(self, Path(src_path), self._plugins_path())

    def remove_plugin(self, key: str) -> bool:
        from pathlib import Path
        with self._lock:
            adapter = self.get(key)
            if adapter is None or adapter.origin == "builtin":
                return False
            path = Path(adapter.plugin_path)
            if path.parent != self._plugins_path():
                raise ValueError("插件文件不在插件目录")
            path.unlink(missing_ok=True)
            self._forget_plugin(adapter.key)
            self.plugin_errors.pop(path.name, None)
            return True

    def _ensure_loaded(self):
        if not self._plugins_loaded:
            self.load_plugins()

    # ---- 查询 ----
    def get(self, key_or_alias: str) -> Optional[SourceAdapter]:
        if not key_or_alias:
            return None
        with self._lock:
            self._ensure_loaded()
            resolved = self._aliases.get(str(key_or_alias).strip().casefold())
            return self._adapters.get(resolved) if resolved else None

    def all(self) -> List[SourceAdapter]:
        with self._lock:
            self._ensure_loaded()
            return list(self._adapters.values())

    def searchable(self) -> List[SourceAdapter]:
        return [a for a in self.all() if a.capabilities.search]

    def resolve_url(self, url: str, hint: str = "") -> Tuple[Optional[SourceAdapter], str]:
        """按 URL 识别来源；识别不出时尝试用 hint（历史 source_site 字段）。"""
        for adapter in self.all():
            if adapter.matches_url(url):
                return adapter, adapter.key
        if hint:
            adapter = self.get(hint)
            if adapter is not None:
                return adapter, adapter.key
        return None, ""


def mutable_number_links(source):
    return source.lower() in ("klmanga", "nicomanga")


def needs_url_normalization(key: str) -> bool:
    """该源站是否需要 URL 规范化（例如 nicomanga 的搜索式 URL）。

    调用方不要自己写 `if source == "nicomanga"`，改成问注册表的能力声明。
    """
    adapter = registry.get(key)
    return bool(adapter and adapter.capabilities.canonical_url)


registry = SourceRegistry()
