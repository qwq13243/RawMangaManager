"""数据模型：Chapter 带兼容旧代码的视图层。

旧代码大量使用 `a, b, c, ... = cap` 与 `cap[4]` 这种按位置访问（10 元组），
所以 ChapterView 同时支持：位置索引、名称索引、属性、迭代解包。
新代码请直接用 Chapter 的属性与派生状态（is_downloaded / is_translated）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterator, Optional

# 旧的按位置解包顺序（务必与历史上 get_chapters 的 SELECT 顺序一致）
CHAPTER_LEGACY_FIELDS = (
    "id", "chapter_str", "title_original", "url", "is_downloaded",
    "local_path", "source_site", "is_translated", "read_status", "chapter_num",
)

# 显式列清单：加字段只改这里 + 一个迁移，不再依赖 SELECT *
CHAPTER_COLUMNS = (
    "id", "manga_id", "chapter_num", "chapter_str", "title_original",
    "url", "dl_url", "source_site", "is_downloaded", "local_path",
    "is_translated", "read_status", "page_total", "page_downloaded", "page_translated",
    "last_read_page", "published_at", "updated_at", "is_outlier",
)
CHAPTER_SELECT = ", ".join(CHAPTER_COLUMNS)

# 历史列名 → Chapter 新字段名（ChapterView 名称访问用）
LEGACY_COLUMN_TO_FIELD = {
    "title_original": "title",
    "chapter_num": "number",
    "source_site": "source",
}

MANGA_COLUMNS = (
    "id", "title_zh", "title_jp", "title_romaji", "cover_path",
    "folder_name", "source_url", "created_at", "is_following", "sort_order", "glossary",
)
MANGA_TIMESTAMPS = ("last_updated_at", "last_read_chapter_id", "last_read_at")
MANGA_SELECT = ", ".join((*MANGA_COLUMNS, *MANGA_TIMESTAMPS))


@dataclass(frozen=True)
class Chapter:
    """一章的完整状态。页数是唯一真相，is_downloaded/is_translated 由它派生。"""

    id: int
    manga_id: int
    number: float
    chapter_str: str
    title: str
    url: str
    dl_url: str
    source: str
    local_path: str
    read_status: int
    downloaded_flag: int
    translated_flag: int
    page_total: int
    page_downloaded: int
    page_translated: int
    last_read_page: int = 0
    published_at: str = ""
    updated_at: str = ""
    is_outlier: int = 0

    # ---- 派生状态（页数已知时以页数为准，否则回落到历史布尔列）----
    @property
    def is_downloaded(self) -> bool:
        if self.page_total > 0:
            return self.page_downloaded >= self.page_total
        return bool(self.downloaded_flag)

    @property
    def is_translated(self) -> bool:
        if self.page_total > 0:
            return self.page_translated >= self.page_total
        return bool(self.translated_flag)

    @property
    def is_partial(self) -> bool:
        return 0 < self.page_downloaded and self.page_total > 0 and self.page_downloaded < self.page_total

    @property
    def is_read(self) -> bool:
        return self.read_status == 2

    @property
    def is_local(self) -> bool:
        return (self.source or "") == "local"

    def as_legacy_tuple(self) -> tuple:
        return tuple(legacy_value(self, name) for name in CHAPTER_LEGACY_FIELDS)


def legacy_value(chapter: Chapter, name: str):
    """按历史列名取值（is_downloaded/is_translated 返回 0/1，与旧 sqlite3.Row 一致）。"""
    if name == "is_downloaded":
        return 1 if chapter.is_downloaded else 0
    if name == "is_translated":
        return 1 if chapter.is_translated else 0
    if hasattr(chapter, name):
        return getattr(chapter, name)
    mapped = LEGACY_COLUMN_TO_FIELD.get(name)
    if mapped is not None:
        return getattr(chapter, mapped)
    raise AttributeError(name)


def chapter_from_row(row) -> Chapter:
    """由 sqlite3.Row 构造 Chapter；缺列（老库）时按类型给默认值。"""
    def field(name, default):
        try:
            value = row[name]
        except (IndexError, KeyError):
            return default
        return default if value is None else value

    return Chapter(
        id=int(field("id", 0)),
        manga_id=int(field("manga_id", 0)),
        number=float(field("chapter_num", 0.0)),
        chapter_str=str(field("chapter_str", "")),
        title=str(field("title_original", "")),
        url=str(field("url", "")),
        dl_url=str(field("dl_url", "")),
        source=str(field("source_site", "")),
        local_path=str(field("local_path", "")),
        read_status=int(field("read_status", 0)),
        downloaded_flag=int(field("is_downloaded", 0)),
        translated_flag=int(field("is_translated", 0)),
        page_total=int(field("page_total", 0)),
        page_downloaded=int(field("page_downloaded", 0)),
        page_translated=int(field("page_translated", 0)),
        last_read_page=int(field("last_read_page", 0)),
        published_at=str(field("published_at", "")),
        updated_at=str(field("updated_at", "")),
        is_outlier=int(field("is_outlier", 0)),
    )


class ChapterView:
    """Chapter 的兼容外壳：既能当旧 10 元组用，又能拿到新字段与派生状态。

    旧代码有三种访问方式，都要继续可用：
      a, b, c, ... = cap        # 按旧的 10 元组顺序解包
      cap[4]                    # 位置索引
      cap["title_original"]     # 旧列名（原先是 sqlite3.Row）
    """
    def __init__(self, chapter: Chapter):
        object.__setattr__(self, "_chapter", chapter)

    # ---- 位置/名称访问（旧代码路径）----
    def __getitem__(self, key):
        if isinstance(key, str):
            return self._by_name(key)
        try:
            name = CHAPTER_LEGACY_FIELDS[key]
        except IndexError:
            raise IndexError(f"章节记录只有 {len(CHAPTER_LEGACY_FIELDS)} 个位置字段: {key}")
        return self._by_name(name)

    def _by_name(self, name):
        return legacy_value(object.__getattribute__(self, "_chapter"), name)

    def __iter__(self) -> Iterator:
        chapter = object.__getattribute__(self, "_chapter")
        return iter(chapter.as_legacy_tuple())

    def __len__(self) -> int:
        return len(CHAPTER_LEGACY_FIELDS)

    def __contains__(self, key) -> bool:
        return key in self.keys()

    def keys(self) -> list:
        extra = ["manga_id", "dl_url", "page_total", "page_downloaded", "page_translated"]
        return list(CHAPTER_LEGACY_FIELDS) + extra

    def get(self, key, default=None):
        try:
            return self[key]
        except (AttributeError, IndexError, KeyError):
            return default

    def __repr__(self) -> str:
        return f"<ChapterView {object.__getattribute__(self, '_chapter')!r}>"

    # ---- 新代码路径：属性直通 Chapter（也支持历史列名）----
    def __getattr__(self, name):
        if name == "_chapter":
            raise AttributeError(name)
        chapter = object.__getattribute__(self, "_chapter")
        if hasattr(chapter, name):
            return getattr(chapter, name)
        legacy = LEGACY_COLUMN_TO_FIELD.get(name)
        if legacy is not None:
            return getattr(chapter, legacy)
        raise AttributeError(name)


# ============================ Manga ============================

# 列表投影（MangaRepo.list_all）的历史列顺序：main_window / workers 按位置读 index 5 = is_following
MANGA_LIST_FIELDS = ("id", "title_zh", "title_jp", "title_romaji", "cover_path",
                     "is_following", "sort_order", "glossary")
# 详情投影（MangaRepo.detail）= MANGA_COLUMNS，index 8 是 is_following
MANGA_DETAIL_FIELDS = MANGA_COLUMNS


@dataclass(frozen=True)
class Manga:
    """一本漫画的记录（取代 sqlite3.Row 的直接暴露）。"""

    id: int
    title_zh: str = ""
    title_jp: str = ""
    title_romaji: str = ""
    cover_path: str = ""
    folder_name: str = ""
    source_url: str = ""
    created_at: str = ""
    is_following: int = 1
    sort_order: int = 0
    glossary: str = ""
    last_updated_at: str = ""
    last_read_chapter_id: int = 0
    last_read_at: str = ""

    @property
    def display_title(self) -> str:
        """界面显示用标题：中文 → 日文 → 罗马音。"""
        return self.title_zh or self.title_jp or self.title_romaji or f"#{self.id}"

    @property
    def folder(self) -> str:
        """落盘文件夹名（没填就用罗马音）。"""
        return self.folder_name or self.title_romaji or ""

    @property
    def following(self) -> bool:
        return bool(self.is_following)

    def as_list_tuple(self) -> tuple:
        return tuple(getattr(self, name, None) for name in MANGA_LIST_FIELDS)

    def as_detail_tuple(self) -> tuple:
        return tuple(getattr(self, name, None) for name in MANGA_DETAIL_FIELDS)


def manga_from_row(row) -> Manga:
    """由 sqlite3.Row 构造 Manga；缺列（老库）时给默认值。"""
    def field(name, default):
        try:
            value = row[name]
        except (IndexError, KeyError):
            return default
        return default if value is None else value

    return Manga(
        id=int(field("id", 0)),
        title_zh=str(field("title_zh", "")),
        title_jp=str(field("title_jp", "")),
        title_romaji=str(field("title_romaji", "")),
        cover_path=str(field("cover_path", "")),
        folder_name=str(field("folder_name", "")),
        source_url=str(field("source_url", "")),
        created_at=str(field("created_at", "")),
        is_following=int(field("is_following", 1) or 0),
        sort_order=int(field("sort_order", 0) or 0),
        glossary=str(field("glossary", "")),
        last_updated_at=str(field("last_updated_at", "")),
        last_read_chapter_id=int(field("last_read_chapter_id", 0)),
        last_read_at=str(field("last_read_at", "")),
    )


@dataclass(frozen=True)
class MangaChapterSummary:
    latest_number: float | None = None
    latest_read_number: float | None = None
    unread_count: int = 0
    latest_label: str = ""
    latest_downloaded: bool = False
    latest_translated: bool = False
    latest_read_status: int = 0


@dataclass(frozen=True)
class RecentReading:
    manga_id: int
    title: str
    cover_path: str
    chapter_id: int
    chapter_title: str
    page_index: int
    page_total: int
    last_read_at: str


class MangaView:
    """Manga 的兼容外壳：位置索引 / 名称索引 / 属性 / 迭代解包都能用。

    两种投影的位置含义不同（列表 8 列 vs 详情 11 列），所以构造时要说明用的是哪一套，
    否则 `m[5]` 在旧代码里可能是 is_following 也可能是 folder_name。
    """

    def __init__(self, manga: Manga, fields=MANGA_DETAIL_FIELDS):
        object.__setattr__(self, "_manga", manga)
        object.__setattr__(self, "_fields", tuple(fields))

    # ---- 位置/名称访问 ----
    def __getitem__(self, key):
        if isinstance(key, str):
            return self._by_name(key)
        try:
            name = object.__getattribute__(self, "_fields")[key]
        except IndexError:
            raise IndexError(f"这条漫画记录只有 {len(self)} 个位置字段: {key}")
        return self._by_name(name)

    def _by_name(self, name):
        manga = object.__getattribute__(self, "_manga")
        if hasattr(manga, name):
            value = getattr(manga, name)
            return int(value) if isinstance(value, bool) else value
        raise KeyError(name)

    def __iter__(self) -> Iterator:
        manga = object.__getattribute__(self, "_manga")
        fields = object.__getattribute__(self, "_fields")
        return iter(tuple(getattr(manga, name, None) for name in fields))

    def __len__(self) -> int:
        return len(object.__getattribute__(self, "_fields"))

    def __contains__(self, key) -> bool:
        return key in self.keys()

    def keys(self) -> list:
        return list(object.__getattribute__(self, "_fields"))

    def get(self, key, default=None):
        try:
            return self[key]
        except (AttributeError, IndexError, KeyError):
            return default

    def __repr__(self) -> str:
        return f"<MangaView {object.__getattribute__(self, '_manga')!r}>"

    def __eq__(self, other) -> bool:
        if isinstance(other, MangaView):
            return object.__getattribute__(self, "_manga") == object.__getattribute__(other, "_manga")
        return NotImplemented

    def __hash__(self) -> int:
        return hash(object.__getattribute__(self, "_manga"))

    # ---- 新代码路径：属性直通 Manga ----
    def __getattr__(self, name):
        if name in ("_manga", "_fields"):
            raise AttributeError(name)
        manga = object.__getattribute__(self, "_manga")
        if hasattr(manga, name):
            return getattr(manga, name)
        raise AttributeError(name)


def manga_list_view(row) -> MangaView:
    """列表投影（8 列）的兼容视图。"""
    return MangaView(manga_from_row(row), MANGA_LIST_FIELDS)


def manga_detail_view(row) -> Optional[MangaView]:
    """详情投影（11 列）的兼容视图；行不存在时返回 None。"""
    if row is None:
        return None
    return MangaView(manga_from_row(row), MANGA_DETAIL_FIELDS)
