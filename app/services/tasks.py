"""应用服务层：把"用户点了哪个按钮"翻译成"要跑哪些任务"。

原来这件事写在界面里，而且写了五套口径（详情页的"下载选中/一键下载未下载/翻译选中"、
主界面的"一键追更/检查更新"），每套各有一遍"哪些章节该进队列"的判断，条件还不完全一致。

现在统一成：

    tasks = build_tasks(chapters, TaskKind.DOWNLOAD, Scope.PENDING, context=...)
    worker = WorkerThread("download", {"chapters": tasks})

新增一个"批量操作"（导出、校验页数、删除本地文件）只需要扩 `TaskKind` 与这里的规则，
不用再改界面。
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Iterable, List, Optional, Sequence, Tuple

from app.services.translation_state import IMAGE_EXTENSIONS, STATE_FILE_NAME, iter_raw_images, load_page_states
from core.db.parsing import detect_outlier_chapter_ids, nicomanga_chapter_number
from fast_scrapers import clean_filename

logger = logging.getLogger("manga.services.tasks")


class TaskKind(str, Enum):
    DOWNLOAD = "download"
    TRANSLATE = "translate"
    DELETE_LOCAL = "delete_local"
    EXPORT = "export"
    VERIFY_PAGES = "verify_pages"


class Scope(str, Enum):
    SELECTED = "selected"      # 用户勾选/框选的
    PENDING = "pending"        # 所有"还没做"的
    CATCHUP = "catchup"        # 追更：还没做的，旧章节优先
    ALL = "all"
    RANGE = "range"            # 预留：按话数区间


@dataclass(frozen=True)
class FilterCriteria:
    """章节筛选条（预留）：现在只用于表达调用方的过滤意图。"""

    only_downloaded: Optional[bool] = None
    only_untranslated: Optional[bool] = None
    number_range: Optional[Tuple[float, float]] = None
    sources: Optional[frozenset] = None
    keywords: Optional[str] = None

    def accepts(self, task: "ChapterTask") -> bool:
        if self.only_downloaded is not None:
            downloaded = task.ready_to_translate() if task.kind is TaskKind.TRANSLATE else task.is_downloaded
            if downloaded != self.only_downloaded:
                return False
        if self.only_untranslated is not None and task.really_translated() == self.only_untranslated:
            return False
        if self.number_range is not None:
            low, high = self.number_range
            if not (low <= float(task.chapter_num or 0) <= high):
                return False
        if self.sources is not None and task.source not in self.sources:
            return False
        if self.keywords:
            keyword = str(self.keywords).lower()
            if keyword not in (task.chapter_str or "").lower() \
                    and keyword not in (task.title or "").lower():
                return False
        return True


@dataclass(frozen=True)
class ChapterTask:
    """一个章节上的一个动作（下载/翻译/……），带齐执行所需的上下文。"""

    kind: TaskKind
    chapter_id: int
    chapter_str: str = ""
    chapter_num: float = 0.0
    title: str = ""
    url: str = ""
    dl_url: str = ""
    source: str = ""
    manga_id: int = 0
    manga_title: str = ""
    base_dir: str = ""
    glossary: str = ""
    is_downloaded: bool = False
    is_translated: bool = False
    translated_flag: bool = False    # 库里原始的 is_translated 标记列
    local_path: str = ""
    page_total: int = 0
    page_downloaded: int = 0
    page_translated: int = 0
    raw_images: int = 0             # 磁盘上这一话的生肉图数（verify_disk 且找得到目录时）
    trans_images: int = 0           # 磁盘上这一话的翻译图数
    translation_attempted: bool = False
    chapter_dir: str = ""
    has_trans_dir: bool = False      # 磁盘上存在 Trans_xxx/ 目录（哪怕里面页数不齐）
    has_files: bool = False          # local_path 指向的目录真实存在（由 verify_disk 填）
    has_chapter_dir: bool = False    # 漫画目录下标准章节目录存在（label 与磁盘不一致时的兜底）

    # ---- "磁盘上到底有没有东西" ----
    def on_disk(self) -> bool:
        """这一话的文件在不在磁盘上（不看数据库标记）。

        两种认定：
        - `local_path` 指向的目录存在，且确实在这本漫画的目录下（旧数据里的历史路径可能
          指向已被移动/清理的别处，不能当数）；
        - 漫画目录下标准章节目录（`clean_filename(标题)`）存在——现场大量章节就是这种形态
          （下载把图放在 `漫画/第345話/` 这种顶层目录里，而库里 `local_path` 早已失效），
          如果不认，它们会被当成没下过再下一遍。
        """
        return bool(self.has_files or self.has_chapter_dir)

    def is_partial(self) -> bool:
        """知道总页数、但只下了一部分：还要继续补（磁盘实际生肉图数也计入，兼容本地导入章节旧库 page_downloaded=0）。"""
        downloaded = self.raw_images if self.chapter_dir else max(self.page_downloaded, self.raw_images)
        return bool(self.page_total) and downloaded < self.page_total

    def ready_to_translate(self) -> bool:
        return self.on_disk() and not self.is_partial() and (self.is_downloaded or self.raw_images > 0)

    # ---- "真的下过没有"（翻译队列以此为准）----
    def really_downloaded(self) -> bool:
        """真的下过：磁盘上有文件 + 标记为已下载 + 页数齐（知道页数时）。

        只看 `is_downloaded` 标记会踩到脏数据（实测库里就有"标记已下载但 local_path 是空的"
        的行），所以还要求磁盘上真有目录。

        「下载」相关的判断（水位线、要不要再下一次）用更宽的 `on_disk()`：只要文件在磁盘上
        就不该重下，哪怕数据库状态没写回。
        """
        if not self.is_downloaded or not self.on_disk():
            return False
        if self.is_partial():
            return False
        return True

    # ---- "真的翻完了没有"（翻译水位线以此为准）----
    def really_translated(self) -> bool:
        """优先使用磁盘证据，兼容旧章节的布尔状态及只有译图的目录。"""
        if not self.on_disk():
            return False
        if self.translation_attempted:
            expected = self.raw_images or self.page_total
            return self.trans_images > 0 and self.trans_images >= expected
        if self.raw_images:
            return self.trans_images >= self.raw_images
        if self.page_total:
            return max(self.page_translated, self.trans_images) >= self.page_total
        if self.has_trans_dir:
            return self.trans_images > 0
        return self.translated_flag

    # ---- 给旧 worker 用的形状 ----
    def as_legacy_tuple(self) -> tuple:
        """旧接口的 10 元组形状（[0]=id [1]=章节号 [2]=标题 [3]=url [4]=已下载 [5]=路径 [6]=来源 [7]=已翻译 [8]=已读 [9]=话数）。"""
        return (self.chapter_id, self.chapter_str, self.title, self.url,
                1 if self.is_downloaded else 0, self.local_path, self.source,
                1 if self.is_translated else 0, 0, self.chapter_num)

    def as_download_item(self) -> tuple:
        """worker 的下载项：(10 元组, 保存目录, 漫画标题)。"""
        return (self.as_legacy_tuple(), self.base_dir, self.manga_title)

    def as_translate_payload(self) -> dict:
        return {"cap_id": self.chapter_id, "manga_id": self.manga_id,
                "base_dir": self.base_dir,
                "ch_title": clean_filename(self.title or self.chapter_str),
                "manga_title": self.manga_title, "glossary": self.glossary,
                "chapter_dir": self.chapter_dir}


@dataclass(frozen=True)
class TaskContext:
    """构建任务时的公共上下文（一本漫画的目录、标题、术语表）。"""

    base_dir: str = ""
    manga_title: str = ""
    manga_id: int = 0
    glossary: str = ""


_FIELD_ALIASES = {
    "chapter_id": ("id", "chapter_id"),
    "chapter_str": ("chapter_str", "chapter"),
    "title": ("title_original", "title"),
    "url": ("url", "chapter_url"),
    "dl_url": ("dl_url",),
    "source": ("source_site", "source"),
    "local_path": ("local_path",),
    "chapter_num": ("chapter_num", "number"),
    "is_downloaded": ("is_downloaded",),
    "is_translated": ("is_translated",),
    "translated_flag": ("translated_flag", "is_translated"),
    "page_total": ("page_total",),
    "page_downloaded": ("page_downloaded",),
    "page_translated": ("page_translated",),
    "manga_id": ("manga_id",),
}

_POSITIONAL_FALLBACK = {"chapter_id": 0, "chapter_str": 1, "title": 2, "url": 3,
                        "is_downloaded": 4, "local_path": 5, "source": 6,
                        "is_translated": 7, "chapter_num": 9}


def _read_field(chapter: Any, name: str, default: Any = None) -> Any:
    """按列名读章节字段，兼容 sqlite3.Row / ChapterView / Chapter / dict / 元组。"""
    for key in _FIELD_ALIASES.get(name, (name,)):
        try:
            value = chapter[key]      # Row / ChapterView / dict
        except Exception:      # noqa: BLE001
            value = getattr(chapter, key, None)
        if value is not None:
            return value
    position = _POSITIONAL_FALLBACK.get(name)
    if position is not None:
        try:
            return chapter[position]
        except Exception:      # noqa: BLE001
            pass
    return default


def chapter_dir_in(base_dir: str, title: str) -> str:
    """漫画目录下这一话的目录（旧版/历史数据可能就落在漫画目录里，命名规则同界面）。"""
    if not base_dir or not title:
        return ""
    candidate = os.path.join(base_dir, clean_filename(title))
    return candidate if os.path.isdir(candidate) else ""


def _inside(path: str, base_dir: str) -> bool:
    """path 是否就在 base_dir 之下（同级或更深）。

    历史 `local_path` 可能指向别的漫画目录甚至别的盘，不能拿来当"这一话已经下好"的证据。
    """
    if not path or not base_dir:
        return False
    try:
        path_abs = os.path.abspath(path)
        base_abs = os.path.abspath(base_dir)
        inside = os.path.commonpath([path_abs, base_abs])
    except ValueError:      # 不同盘符
        return False
    return os.path.normcase(inside) == os.path.normcase(base_abs)


def _chapter_dir_candidates(title: str, chapter_str: str) -> List[str]:
    """这一话在磁盘上可能用的目录名（历史落盘命名不统一：干净标题 / 章节标签）。

    实测两种都有：`漫画/第345話`（标题=干净标题）与 `漫画/Chapter 58`（标题=章节标签）。
    只认这两种，不去猜"纯数字目录名"——那会和别的目录撞名（漫画根目录、临时目录）。
    """
    names: List[str] = []
    for value in (clean_filename(title or ""), clean_filename(str(chapter_str or ""))):
        if value and value not in names:
            names.append(value)
    return names


def chapter_dir_on_disk(chapter: Any, local_path: str, base_dir: str,
                        disk_names: Optional[Iterable[str]] = None) -> str:
    """这一话落盘的目录（`漫画/第58話/第58話` 这种），找不到返回 ""。

    先看库里记的 `local_path`（必须在 `base_dir` 之下），再按标题/章节号去漫画目录里找
    （兼容直接落盘及同名双层目录）。`disk_names` 可以传入预先列好的
    目录名集合（多章一起扫时只列一次目录）。
    """
    if local_path and os.path.isdir(local_path) and _inside(local_path, base_dir):
        return local_path
    title = str(_read_field(chapter, "title", "") or "")
    if not title or not base_dir:
        return ""
    chapter_str = str(_read_field(chapter, "chapter_str", "") or "")
    names = None if disk_names is None else {entry.lower() for entry in disk_names}
    for name in _chapter_dir_candidates(title, chapter_str):
        if names is not None and name.lower() not in names:
            continue
        directory = chapter_dir_in(base_dir, name)
        if directory:
            inner = os.path.join(directory, os.path.basename(directory))
            return inner if os.path.isdir(inner) else directory
    return ""


def list_disk_dirs(base_dir: str) -> List[str]:
    """列出这本漫画的子目录。"""
    try:
        return [entry.name for entry in os.scandir(base_dir) if entry.is_dir()]
    except OSError:
        return []


def lower_names(names: Iterable[str]) -> set:
    """`chapter_dir_on_disk` 要的是小写名集合（Windows 上目录名大小写不敏感）。"""
    return {str(name).lower() for name in names or []}


def _is_trans_dir(name: str) -> bool:
    return os.path.basename(name).startswith("Trans_")


def _trans_dir_labels(chapter: Any, chapter_dir: str) -> List[str]:
    """翻译目录可能用的名字（`Trans_Chapter 58` / `Trans_第58話` …）。"""
    labels: List[str] = []
    for value in (str(_read_field(chapter, "chapter_str", "") or ""),
                  os.path.basename(chapter_dir.rstrip("\\/"))):
        if value and value not in labels:
            labels.append(value)
    return labels


def _count_images(directory: str) -> int:
    try:
        return sum(1 for entry in os.scandir(directory)
                   if entry.name.lower().endswith(IMAGE_EXTENSIONS) and entry.is_file())
    except OSError:
        return 0


def _find_trans_dir(directory: str, labels: Sequence[str], *, fallback=True) -> str:
    """`directory` 下的翻译目录（先按已知命名直接 stat，再兜底列一次目录）。"""
    for label in labels:
        candidate = os.path.join(directory, "Trans_" + label)
        if os.path.isdir(candidate):
            return candidate
    if not fallback:
        return ""
    try:
        names = os.listdir(directory)
    except OSError:
        return ""
    for name in names:
        if _is_trans_dir(name) and os.path.isdir(os.path.join(directory, name)):
            return os.path.join(directory, name)
    return ""


def _translated_pages(chapter, chapter_dir):
    if not chapter_dir:
        return 0, 0, False, False
    labels = _trans_dir_labels(chapter, chapter_dir)
    raw_names = [os.path.basename(path) for path in iter_raw_images(chapter_dir)]
    raw = len(raw_names)
    trans_dir = _find_trans_dir(chapter_dir, labels)
    if not trans_dir:
        parent = os.path.dirname(chapter_dir.rstrip("\\/"))
        if parent:
            trans_dir = _find_trans_dir(parent, labels, fallback=False)
    if not trans_dir:
        return raw, 0, False, False
    states = load_page_states(os.path.join(trans_dir, STATE_FILE_NAME))
    if states is None:
        return raw, _count_images(trans_dir), True, False
    expected_names = set(raw_names)
    count = sum(
        1 for filename, state in states.items()
        if isinstance(state, dict) and state.get("status") == "ok"
        and (not expected_names or filename in expected_names)
        and filename == os.path.basename(filename)
        and os.path.isfile(os.path.join(trans_dir, filename))
    )
    return raw, count, True, True


def translated_pages_on_disk(chapter: Any, local_path: str = "", base_dir: str = "",
                             chapter_dir: str = "") -> Tuple[int, int, bool]:
    """磁盘上的 (生肉图数, 成功翻译图数, 有没有翻译目录)。"""
    directory = chapter_dir or chapter_dir_on_disk(chapter, local_path, base_dir)
    return _translated_pages(chapter, directory)[:3]


def translated_on_disk(chapter: Any, local_path: str = "", base_dir: str = "",
                       chapter_dir: str = "") -> bool:
    """这一话磁盘上有没有翻好的图（`Trans_xxx/` 目录里有图片）。"""
    _raw, trans, _has_dir = translated_pages_on_disk(chapter, local_path, base_dir, chapter_dir)
    return trans > 0


def translated_complete_on_disk(chapter: Any, local_path: str = "", base_dir: str = "",
                                chapter_dir: str = "") -> bool:
    """用已有图和页状态清单核对整章翻译。"""
    raw, trans, has_dir = translated_pages_on_disk(chapter, local_path, base_dir, chapter_dir)
    expected = raw or int(_read_field(chapter, "page_total", 0) or 0)
    return has_dir and trans > 0 and trans >= expected


def _chapter_number(chapter: Any) -> float:
    source_number = nicomanga_chapter_number(str(_read_field(chapter, "url", "") or ""))
    return float(source_number or _read_field(chapter, "chapter_num", 0) or 0)


def to_chapter_task(chapter: Any, kind: TaskKind,
                    context: Optional[TaskContext] = None,
                    verify_disk: bool = True) -> Optional[ChapterTask]:
    """把一行章节变成 ChapterTask（读不出来的返回 None）。

    `verify_disk=True` 会 stat 两处目录：
    - `local_path`（识别"标记说已下载、磁盘上其实没有"的脏行），且必须位于 `context.base_dir`
      之下才算数；
    - 漫画目录（`context.base_dir`）下的章节名目录——历史数据里下载把图放在
      `漫画/第345話/` 这种顶层目录里、而 `local_path` 早已失效，它也必须能被认出来。
    """
    context = context or TaskContext()
    chapter_id = _read_field(chapter, "chapter_id")
    if chapter_id is None:
        return None
    try:
        number = _chapter_number(chapter)
    except (TypeError, ValueError):
        number = 0.0
    title = str(_read_field(chapter, "title", "") or "")
    local_path = str(_read_field(chapter, "local_path", "") or "")
    is_downloaded = bool(_read_field(chapter, "is_downloaded", 0))
    has_files = bool(local_path) and (os.path.isdir(local_path) if verify_disk else True)
    # 历史脏数据里 local_path 可能指向别的漫画目录甚至别的盘：位置对不上、标记也没说下过时
    # 不能采信（否则会把别处的目录当成这一话已经下好）。标记说下过、目录又真的在，就认。
    if has_files and context.base_dir and not is_downloaded:
        has_files = _inside(local_path, context.base_dir)
    chapter_dir = ""
    if verify_disk:
        chapter_dir = chapter_dir_on_disk(chapter, local_path, context.base_dir)
        if not chapter_dir and has_files:
            chapter_dir = local_path
    raw_images, trans_images, has_trans_dir, attempted = _translated_pages(chapter, chapter_dir)
    return ChapterTask(
        kind=kind,
        chapter_id=int(chapter_id),
        chapter_str=str(_read_field(chapter, "chapter_str", "") or ""),
        chapter_num=number,
        title=title,
        url=str(_read_field(chapter, "url", "") or ""),
        dl_url=str(_read_field(chapter, "dl_url", "") or ""),
        source=str(_read_field(chapter, "source", "") or ""),
        manga_id=int(_read_field(chapter, "manga_id", 0) or context.manga_id or 0),
        manga_title=context.manga_title,
        base_dir=context.base_dir,
        glossary=context.glossary,
        is_downloaded=is_downloaded,
        is_translated=bool(_read_field(chapter, "is_translated", 0)),
        translated_flag=bool(_read_field(chapter, "translated_flag", 0)),
        local_path=local_path,
        page_total=int(_read_field(chapter, "page_total", 0) or 0),
        page_downloaded=int(_read_field(chapter, "page_downloaded", 0) or 0),
        page_translated=int(_read_field(chapter, "page_translated", 0) or 0),
        raw_images=raw_images,
        trans_images=trans_images,
        has_trans_dir=has_trans_dir,
        has_files=has_files,
        has_chapter_dir=bool(chapter_dir),
        chapter_dir=chapter_dir,
        translation_attempted=attempted,
    )


def _needs_work(task: ChapterTask) -> bool:
    """这个任务在 PENDING/CATCHUP 口径下还算不算"没做"。

    下载类会补已知的缺页，也会识别书库里仍有图片的历史章节。

    翻译类要求：已下载 + 磁盘上有 + **没翻完**（`really_translated`）。翻了一半的章节也要
    继续翻——翻译链路按页记录状态，会从没翻的那几页接着来。
    """
    if task.kind is TaskKind.DOWNLOAD:
        return task.is_partial() or not (task.really_downloaded() or task.raw_images)
    if task.kind is TaskKind.TRANSLATE:
        return task.ready_to_translate() and not task.really_translated()
    if task.kind is TaskKind.DELETE_LOCAL:
        return task.really_downloaded()
    if task.kind is TaskKind.VERIFY_PAGES:
        return task.really_downloaded()
    return True


def _needs_url(task: ChapterTask) -> bool:
    """下载类动作必须有在线链接（本地导入的章节没有，只能跳过）。"""
    return task.kind is TaskKind.DOWNLOAD and (not task.url or task.source in ("mangazip", "thirteendl", "local"))


def download_watermark(chapters: Iterable[Any], verify_disk: bool = True, *,
                       base_dir: str = "", manga_title: str = "") -> Optional[float]:
    """取最新完整章节的话数，兼容书库中尚未写入数据库的已下载图片。"""
    chapter_list = list(chapters or ())
    outliers = detect_outlier_chapter_ids(chapter_list)
    context = TaskContext(base_dir=base_dir, manga_title=manga_title)
    watermark = None
    for chapter in chapter_list:
        task = to_chapter_task(chapter, TaskKind.DOWNLOAD, context, verify_disk=verify_disk)
        if not task or task.is_partial() or task.chapter_id in outliers:
            continue
        if (task.really_downloaded() or (base_dir and task.raw_images)) and (
                watermark is None or task.chapter_num > watermark):
            watermark = task.chapter_num
    return watermark


def translate_watermark(chapters: Iterable[Any], verify_disk: bool = True, *,
                        base_dir: str = "", manga_title: str = "") -> Optional[float]:
    """翻译水位线：**已经翻到哪儿了**的话数（翻译队列只翻它之后的章节）。

    与下载水位线（`download_watermark`）同一套口径，只是把"已下载"换成"**翻完了**"：
    - 库里标记为已翻译、且页数齐（`page_translated >= page_total`，知道页数时）；
    - 或磁盘上的翻译图数 >= 生肉图数（`Trans_xxx/` 里翻全了）——数据库状态没写回时靠它兜底。

    半翻章节不会抬高水位线。位于水位线之后的半翻章节可以继续翻剩下的页。

    例：下载了 45~60、45~60 都没翻 → 水位线 None → 翻 45~60；
    其中 55 已经翻完 → 水位线 55 → 只翻 56~60；
    其中 55 只翻了一半 → 水位线 None（或 54）→ 55 和它之后都要翻。

    一章都没翻完过时返回 None，表示"能翻的都要翻"。
    """
    chapter_list = list(chapters or ())
    outliers = detect_outlier_chapter_ids(chapter_list)
    context = TaskContext(base_dir=base_dir or "", manga_title=manga_title or "")
    watermark: Optional[float] = None
    for chapter in chapter_list:
        task = to_chapter_task(chapter, TaskKind.TRANSLATE, context, verify_disk=verify_disk)
        if task is None or task.chapter_id in outliers or not task.really_translated():
            continue
        if watermark is None or task.chapter_num > watermark:
            watermark = task.chapter_num

    return watermark


def stale_downloaded(chapters: Iterable[Any], verify_disk: bool = True) -> List[ChapterTask]:
    """标记为已下载、但磁盘上找不到的章节（脏数据体检用，UI 可以据此提示用户）。"""
    stale: List[ChapterTask] = []
    for chapter in chapters or []:
        task = to_chapter_task(chapter, TaskKind.DOWNLOAD, verify_disk=verify_disk)
        if task is not None and task.is_downloaded and not task.really_downloaded():
            stale.append(task)
    return stale


def build_tasks(chapters: Iterable[Any], kind: TaskKind, scope: Scope = Scope.PENDING, *,
                criteria: Optional[FilterCriteria] = None,
                context: Optional[TaskContext] = None,
                watermark: Optional[float] = None,
                translate_watermark: Optional[float] = None,
                verify_disk: bool = True) -> List[ChapterTask]:
    """唯一的"哪些章节要进队列"实现。

    - `Scope.SELECTED`：就用传进来的这些（仍会去掉没链接的下载项）；
    - `Scope.PENDING` / `CATCHUP`：只留待处理的章节，按旧章节优先执行；
    - `Scope.CATCHUP` 的翻译需要传入一本漫画的全部章节，只翻最新一话已完成翻译之后的章节；
    - `watermark`：下载水位线（见 `download_watermark`），已知缺页的章节仍可补全；
    - `criteria`：额外的过滤（下载过的 / 没翻译的 / 话数区间 / 关键词）。
    - `translate_watermark`：调用方可额外指定翻译的话数下限，任务话数必须大于此值。
    """
    criteria = criteria or FilterCriteria()
    chapter_list = list(chapters or ())
    outliers = detect_outlier_chapter_ids(chapter_list) if scope is Scope.CATCHUP else set()
    catchup_translation = kind is TaskKind.TRANSLATE and scope is Scope.CATCHUP
    translation_limit = translate_watermark
    tasks: List[ChapterTask] = []
    for chapter in chapter_list:
        task = to_chapter_task(chapter, kind, context, verify_disk=verify_disk)
        if task is None or task.chapter_id in outliers:
            continue
        if catchup_translation and task.really_translated():
            if translation_limit is None or task.chapter_num > translation_limit:
                translation_limit = task.chapter_num
            continue
        if _needs_url(task) or not criteria.accepts(task):
            continue
        if scope in (Scope.PENDING, Scope.CATCHUP, Scope.RANGE) and not _needs_work(task):
            continue
        if (kind is TaskKind.DOWNLOAD and watermark is not None
                and task.chapter_num <= watermark and not task.is_partial()):
            continue
        tasks.append(task)

    if kind is TaskKind.TRANSLATE and translation_limit is not None:
        tasks = [task for task in tasks if task.chapter_num > translation_limit]
    if catchup_translation:
        tasks.sort(key=lambda task: task.chapter_num)
    elif scope in (Scope.PENDING, Scope.CATCHUP):
        tasks.reverse()      # 列表是"新的在前"，下载/翻译都从旧的开始
    return tasks


def summarize(tasks: Sequence[ChapterTask]) -> dict:
    """给状态栏/日志用的一句话统计。"""
    return {"count": len(tasks),
            "title": f"{len(tasks)} 章" if tasks else "无需处理"}


def to_translate_payloads(tasks: Iterable[Any], *, base_dir: str = "",
                          glossary: str = "") -> List[dict]:
    """把任务列表变成 TranslationWorker 需要的 payload（兼容旧的 10 元组章节）。"""
    payloads: List[dict] = []
    for task in tasks or []:
        if isinstance(task, ChapterTask):
            payload = task.as_translate_payload()
            if base_dir:
                payload["base_dir"] = payload["base_dir"] or base_dir
            if glossary:
                payload["glossary"] = payload["glossary"] or glossary
            payloads.append(payload)
        else:      # 兼容旧调用：10 元组 / ChapterView
            payloads.append({"cap_id": task[0], "base_dir": base_dir,
                             "ch_title": clean_filename(task[2]), "glossary": glossary})
    return payloads


def with_base_dir(task: ChapterTask, base_dir: str, manga_title: str = "") -> ChapterTask:
    return replace(task, base_dir=base_dir or task.base_dir,
                   manga_title=manga_title or task.manga_title)
