"""任务构建测试：六个按钮背后的"哪些章节要进队列"只有一份实现（app.services.tasks）。

纯逻辑，不需要 Qt、不联网、不碰真库。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.tasks import (ChapterTask, FilterCriteria, Scope, TaskContext, TaskKind,
                                build_tasks, chapter_dir_on_disk, download_watermark,
                                lower_names, stale_downloaded, summarize,
                                to_chapter_task, to_translate_payloads, translate_watermark)


class _RowLike:
    """只支持按列名取值的行（模拟 sqlite3.Row / ChapterView 的映射访问）。"""

    def __init__(self, **data):
        self._data = data

    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self._data.values())[key]
        if key in self._data:
            return self._data[key]
        raise KeyError(key)

    def keys(self):
        return self._data.keys()


_LIB = tempfile.mkdtemp(prefix="rmm_tasks_")


def _chapter_dir(index, create=True):
    path = os.path.join(_LIB, f"ch{index}")
    if create:
        os.makedirs(path, exist_ok=True)
    return path


def _row(index, number=None, downloaded=False, translated=False, url=None, source="klmanga",
         local_path=None):
    """造一行章节；downloaded=True 时默认给一个**真实存在**的目录（水位线要求磁盘上有东西）。"""
    number = index if number is None else number
    if local_path is None:
        local_path = _chapter_dir(index) if downloaded else ""
    return _RowLike(id=index, chapter_str=f"Ch.{number}", title_original=f"Manga 【第{number}話】",
                    url=url if url is not None else f"https://klmanga.work/chapter-{number}/",
                    is_downloaded=1 if downloaded else 0, local_path=local_path,
                    source_site=source, is_translated=1 if translated else 0,
                    chapter_num=number, dl_url="", page_total=0, page_downloaded=0, manga_id=7)


CONTEXT = TaskContext(base_dir="D:/library/Manga", manga_title="Manga", manga_id=7, glossary="人名表")


def test_selected_scope_keeps_order_and_downloaded_ones():
    rows = [_row(5), _row(4, downloaded=True), _row(3)]
    tasks = build_tasks(rows, TaskKind.DOWNLOAD, Scope.SELECTED, context=CONTEXT)
    assert [t.chapter_str for t in tasks] == ["Ch.5", "Ch.4", "Ch.3"], "选中口径要保持用户选择顺序"
    assert tasks[1].is_downloaded, "选中的已下载章节也要进队列（用来补全缺图）"
    assert all(t.base_dir == CONTEXT.base_dir and t.manga_title == "Manga" for t in tasks), \
        "任务必须自带保存目录与漫画标题（worker 不再回查数据库）"


def test_pending_scope_filters_and_reverses():
    rows = [_row(5), _row(4, downloaded=True), _row(3), _row(2), _row(1)]
    tasks = build_tasks(rows, TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT)
    assert [t.chapter_str for t in tasks] == ["Ch.1", "Ch.2", "Ch.3", "Ch.5"], \
        "不给水位线时（新漫画）只过滤已下载的，且旧章节优先"
    # 追更与"一键下载未下载"同口径
    catchup = build_tasks(rows, TaskKind.DOWNLOAD, Scope.CATCHUP, context=CONTEXT)
    assert [t.chapter_str for t in catchup] == [t.chapter_str for t in tasks]


def test_download_watermark_rule():
    """用户口径：从上往下遇到的最新一个已下载章节就是水位线，只下它之后的。

    适用范围：一键追更 + 一键下载未下载（自动批量）。
    **不适用**于「下载选中」——用户明确勾选时原样执行（见本用例后半段）。
    """
    rows = [_row(376), _row(375), _row(374), _row(373), _row(372, downloaded=True),
            _row(371), _row(370)]
    watermark = download_watermark(rows)
    assert watermark == 372.0, f"水位线应是最新已下载章节，实际 {watermark}"

    catchup = build_tasks(rows, TaskKind.DOWNLOAD, Scope.CATCHUP, context=CONTEXT,
                          watermark=watermark)
    assert [t.chapter_str for t in catchup] == ["Ch.373", "Ch.374", "Ch.375", "Ch.376"], \
        f"只下载水位线之后的章节（旧章节优先），实际 {[t.chapter_str for t in catchup]}"

    pending = build_tasks(rows, TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT,
                          watermark=watermark)
    assert [t.chapter_str for t in pending] == ["Ch.373", "Ch.374", "Ch.375", "Ch.376"]

    # 下载选中**不使用**水位线（界面不上传这个参数）：用户勾了哪几章就下哪几章
    selected = build_tasks(rows, TaskKind.DOWNLOAD, Scope.SELECTED, context=CONTEXT)
    assert [t.chapter_str for t in selected] == ["Ch.376", "Ch.375", "Ch.374", "Ch.373",
                                                 "Ch.372", "Ch.371", "Ch.370"], \
        "下载选中要原样保留选中项（含已下载的，用来补全缺图）"
    only_old = build_tasks([_row(371), _row(370)], TaskKind.DOWNLOAD, Scope.SELECTED,
                           context=CONTEXT)
    assert [t.chapter_str for t in only_old] == ["Ch.371", "Ch.370"], \
        "下载选中允许补旧章节"
    # 参数本身仍然有效（万一以后别的入口要用它约束选中项）
    forced = build_tasks(rows, TaskKind.DOWNLOAD, Scope.SELECTED, context=CONTEXT,
                         watermark=watermark)
    assert [t.chapter_str for t in forced] == ["Ch.376", "Ch.375", "Ch.374", "Ch.373"]

    # 一章都没下载过 → 没有水位线 → 全都要下
    fresh = [_row(3), _row(2), _row(1)]
    assert download_watermark(fresh) is None
    assert len(build_tasks(fresh, TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT)) == 3

    # 中间缺口不补：水位线以下即使没下载也不进队列
    gaps = [_row(10, downloaded=True), _row(9), _row(8), _row(7)]
    assert [t.chapter_str for t in build_tasks(gaps, TaskKind.DOWNLOAD, Scope.PENDING,
                                               context=CONTEXT,
                                               watermark=download_watermark(gaps))] == []

    # 翻译不受水位线影响（水位线只约束"下载"）
    translate_rows = [_row(5, downloaded=True, translated=True), _row(4, downloaded=True)]
    translate = build_tasks(translate_rows, TaskKind.TRANSLATE, Scope.PENDING, context=CONTEXT,
                            watermark=download_watermark(translate_rows))
    assert [t.chapter_str for t in translate] == ["Ch.4"]


def test_translate_scope_requires_downloaded_and_untranslated():
    rows = [_row(3, downloaded=True), _row(2, downloaded=True, translated=True),
            _row(1), _row(0, downloaded=True, translated=False)]
    tasks = build_tasks(rows, TaskKind.TRANSLATE, Scope.PENDING, context=CONTEXT)
    assert [t.chapter_str for t in tasks] == ["Ch.0", "Ch.3"], \
        "只有已下载且未翻译的才进翻译队列，且旧章节优先"

    selected = build_tasks(rows, TaskKind.TRANSLATE, Scope.SELECTED, context=CONTEXT,
                           criteria=FilterCriteria(only_downloaded=True, only_untranslated=True))
    assert [t.chapter_str for t in selected] == ["Ch.3", "Ch.0"], "选中口径不反转顺序"


def test_local_chapters_without_url_are_skipped():
    rows = [_row(2, url="", source="local"), _row(1)]
    tasks = build_tasks(rows, TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT)
    assert [t.chapter_str for t in tasks] == ["Ch.1"], "本地导入章节没有在线链接，不该进下载队列"
    # 翻译不受影响（本地章节可以翻译）
    local_translated = build_tasks([_row(2, url="", source="local", downloaded=True)],
                                   TaskKind.TRANSLATE, Scope.PENDING, context=CONTEXT)
    assert len(local_translated) == 1


def test_criteria_filtering():
    # 注意：真实调用里 get_chapters 返回的是"话数降序"，这里保持一致
    rows = [_row(11), _row(9), _row(5), _row(1)]
    ranged = build_tasks(rows, TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT,
                         criteria=FilterCriteria(number_range=(4, 10)))
    assert [t.chapter_str for t in ranged] == ["Ch.5", "Ch.9"]

    keyword = build_tasks(rows, TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT,
                          criteria=FilterCriteria(keywords="第9話"))
    assert [t.chapter_str for t in keyword] == ["Ch.9"]

    by_source = build_tasks([_row(2, source="mock_source"), _row(1)], TaskKind.DOWNLOAD,
                            Scope.PENDING, context=CONTEXT,
                            criteria=FilterCriteria(sources=frozenset({"mock_source"})))
    assert [t.chapter_str for t in by_source] == ["Ch.2"]


def test_chapter_task_shapes_for_workers():
    task = to_chapter_task(_row(3, downloaded=True), TaskKind.DOWNLOAD, CONTEXT)
    legacy = task.as_legacy_tuple()
    assert legacy[0] == 3 and legacy[1] == "Ch.3" and legacy[4] == 1 and legacy[6] == "klmanga"
    item = task.as_download_item()
    assert item[1] == CONTEXT.base_dir and item[2] == "Manga"
    payload = task.as_translate_payload()
    assert payload["cap_id"] == 3 and payload["base_dir"] == CONTEXT.base_dir
    assert payload["ch_title"] and "/" not in payload["ch_title"], "章节名要能被当作目录名"

    # 混合新旧两种形状也能转成翻译 payload
    payloads = to_translate_payloads([task, ("id", "Ch.2", "标题/带斜杠", "u", 1, "", "klmanga", 0, 0, 2.0)],
                                     base_dir="D:/x", glossary="g")
    assert len(payloads) == 2
    assert payloads[1]["cap_id"] == "id" and payloads[1]["ch_title"] == "标题_带斜杠"
    assert payloads[1]["base_dir"] == "D:/x" and payloads[1]["glossary"] == "g"


def test_positional_tuple_fallback():
    row = (11, "Ch.11", "标题", "https://x/11", 1, "D:/p", "mock_source", 0, 0, 11.0)
    task = to_chapter_task(row, TaskKind.DOWNLOAD, CONTEXT)
    assert task.chapter_id == 11 and task.chapter_str == "Ch.11" and task.is_downloaded
    assert task.source == "mock_source" and task.chapter_num == 11.0


def test_summarize_and_empty_inputs():
    assert summarize([])["title"] == "无需处理"
    assert build_tasks([], TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT) == []
    assert summarize([to_chapter_task(_row(1), TaskKind.DOWNLOAD, CONTEXT)])["count"] == 1


def test_watermark_ignores_stale_downloaded_flag():
    """脏数据防线：标记已下载、但目录早没了的章节不能参与水位线（实测库里就有这种行）。"""
    rows = [_row(47), _row(46, downloaded=True, local_path=""),
            _row(45, downloaded=True), _row(44)]
    stale = stale_downloaded(rows)
    assert [t.chapter_str for t in stale] == ["Ch.46"], "空路径的假已下载要能被认出来"
    assert download_watermark(rows) == 45.0, \
        "水位线要落在真实存在的 Ch.45 上，不能被假的 Ch.46 顶到 46"

    context = CONTEXT
    tasks = build_tasks(rows, TaskKind.DOWNLOAD, Scope.CATCHUP, context=context,
                        watermark=download_watermark(rows))
    assert [t.chapter_str for t in tasks] == ["Ch.46", "Ch.47"], \
        "假已下载的那章要重新下（它其实没文件）"

    # 目录被删掉的情况同样不算已下载
    gone = _row(10, downloaded=True, local_path=os.path.join(_LIB, "已经被删掉的目录"))
    assert download_watermark([gone, _row(9, downloaded=True)]) == 9.0
    assert stale_downloaded([gone])[0].chapter_str == "Ch.10"


def test_page_count_mismatch_is_not_downloaded():
    """页数不齐（下了一半）不算已下载：既不进水位线，也还要继续补。"""
    half = _row(8, downloaded=True)
    half._data["page_total"] = 10
    half._data["page_downloaded"] = 4
    assert download_watermark([half]) is None, "不完整的章节不能当水位线"
    assert build_tasks([half], TaskKind.DOWNLOAD, Scope.PENDING, context=CONTEXT)


def test_watermark_falls_back_to_disk_directories():
    """库里一条"已下载"都没有，但漫画目录里明明有章节文件夹时，不能从第一话重下整本。

    现场：加了漫画却没走过下载流程 / 状态没写回库，`download_watermark` 返回 None →
    「一键追更 / 一键下载未下载」把整本从 Ch.1 重下一遍。
    """
    library = os.path.join(_LIB, "disk_library")
    os.makedirs(library, exist_ok=True)
    rows = [_row(60), _row(59), _row(58), _row(57), _row(56), _row(55)]

    # 磁盘上只有 Ch.55 的目录（标题规则与界面 load_chapters 一致）
    title = rows[5]._data["title_original"]
    os.makedirs(os.path.join(library, title), exist_ok=True)
    open(os.path.join(library, title, "001.jpg"), "wb").write(b"x")

    assert download_watermark(rows) is None, "不给目录时保持旧语义：没有库标记就没有水位线"
    watermark = download_watermark(rows, base_dir=library, manga_title="Manga")
    assert watermark == 55.0, f"水位线要取磁盘上最新的已下载话，实际 {watermark}"

    tasks = build_tasks(rows, TaskKind.DOWNLOAD, Scope.CATCHUP,
                        context=TaskContext(base_dir=library, manga_title="Manga", manga_id=7),
                        watermark=watermark)
    assert [t.chapter_str for t in tasks] == ["Ch.56", "Ch.57", "Ch.58", "Ch.59", "Ch.60"], \
        f"只下磁盘水位线之后的，实际 {[t.chapter_str for t in tasks]}"

    # 目录不存在 → 回到旧语义（整本都要下）
    assert download_watermark(rows, base_dir=os.path.join(_LIB, "并不存在的目录")) is None
    # 有库标记时取两者更大的那个（不会因为磁盘少就退回去）
    marked = rows + [_row(10, downloaded=True)]
    assert download_watermark(marked, base_dir=library) == 55.0


def test_translate_watermark_uses_latest_translated_chapter():
    """一键追更的翻译：只翻"已经翻到哪儿"之后的章节。

    下载了 45~60、其中只有 55 翻过 → 翻译水位线 55 → 只翻 56~60；
    45~60 一章都没翻过 → 没有水位线 → 45~60 都要翻。
    """
    library = os.path.join(_LIB, "trans_library")
    shutil.rmtree(library, ignore_errors=True)      # 别受上一次运行残留的章节目录影响
    os.makedirs(library, exist_ok=True)

    def _downloaded_row(index, translated=False, pages=10):
        """造一章：`translated` 表示库里标了已翻译且页数齐，磁盘上有对应目录与 `pages` 张图。"""
        row = _row(index, downloaded=True, translated=translated)
        row._data["page_total"] = pages
        row._data["page_downloaded"] = pages
        row._data["page_translated"] = pages if translated else 0
        if not translated:
            for page in range(pages):
                with open(os.path.join(row._data["local_path"], f"{page:03d}.jpg"), "wb") as f:
                    f.write(b"x")
        if translated:
            title = row._data["title_original"]
            raw_dir = os.path.join(library, title, title)
            trans_dir = os.path.join(library, title, "Trans_" + title)
            os.makedirs(raw_dir, exist_ok=True)
            os.makedirs(trans_dir, exist_ok=True)
            for page in range(pages):
                open(os.path.join(raw_dir, f"{page:03d}.jpg"), "wb").write(b"x")
                open(os.path.join(trans_dir, f"{page:03d}.jpg"), "wb").write(b"x")
        return row

    rows = [_downloaded_row(i, translated=(i == 55)) for i in range(60, 44, -1)]
    context = TaskContext(base_dir=library, manga_title="Manga", manga_id=7)

    watermark = translate_watermark(rows, base_dir=library, manga_title="Manga")
    assert watermark == 55.0, f"翻译水位线应是已翻的最新一章，实际 {watermark}"
    tasks = build_tasks(rows, TaskKind.TRANSLATE, Scope.CATCHUP, context=context)
    assert [t.chapter_str for t in tasks] == [f"Ch.{i}" for i in range(56, 61)], \
        f"只翻水位线之后的，实际 {[t.chapter_str for t in tasks]}"

    # 通用待翻译范围仍可用于处理旧章节。
    without = build_tasks(rows, TaskKind.TRANSLATE, Scope.PENDING, context=context)
    assert [t.chapter_str for t in without] == [f"Ch.{i}" for i in range(45, 61) if i != 55], \
        "不给翻译水位线时，只有已翻译的不进队列"

    # 一章都没翻过 → 没有水位线 → 全都要翻
    fresh = [_downloaded_row(i) for i in range(60, 44, -1)]
    with tempfile.TemporaryDirectory() as fresh_library:
        assert translate_watermark(fresh, base_dir=fresh_library) is None
        assert len(build_tasks(fresh, TaskKind.TRANSLATE, Scope.CATCHUP,
                               context=TaskContext(base_dir=fresh_library))) == 16


def test_translate_watermark_falls_back_to_trans_directories():
    """库里没有已翻译标记，但磁盘上有 `Trans_xxx/`（翻好的图）时，同样要认。"""
    library = os.path.join(_LIB, "trans_disk_library")
    os.makedirs(library, exist_ok=True)
    rows = [_row(60, downloaded=True), _row(59, downloaded=True), _row(58, downloaded=True)]
    title = rows[1]._data["title_original"]      # Ch.59
    trans_dir = os.path.join(library, title, "Trans_" + title)
    os.makedirs(trans_dir, exist_ok=True)
    open(os.path.join(trans_dir, "001.jpg"), "wb").write(b"x")

    assert translate_watermark(rows) is None, "不给目录时保持旧语义"
    watermark = translate_watermark(rows, base_dir=library, manga_title="Manga")
    assert watermark == 59.0, f"磁盘上有 Trans_ 目录的章节要算已翻译，实际 {watermark}"

    tasks = build_tasks(rows, TaskKind.TRANSLATE, Scope.CATCHUP,
                        context=TaskContext(base_dir=library, manga_title="Manga", manga_id=7),
                        translate_watermark=watermark)
    assert [t.chapter_str for t in tasks] == ["Ch.60"], \
        f"只翻 Trans_ 水位线之后的，实际 {[t.chapter_str for t in tasks]}"


def test_partial_translation_is_not_done_and_continues():
    """半翻的章节不算翻完：水位线不停在它上面，它自己也要留在队列里继续翻。

    两个来源都要认：
    - 磁盘上 `Trans_xxx/` 的图比生肉图少（374 话 2/12 页）；
    - 库里 `page_translated < page_total`。
    """
    library = os.path.join(_LIB, "partial_trans_library")
    shutil.rmtree(library, ignore_errors=True)      # 别受上一次运行残留的章节目录影响
    os.makedirs(library, exist_ok=True)

    def _disk_chapter(index, raw=0, trans=0, done=False):
        """造一章：`done` 表示库里标记已翻译且页数齐；`trans` 是磁盘上翻好的页数。"""
        row = _row(index, downloaded=True, translated=done)
        row._data["page_total"] = raw
        row._data["page_downloaded"] = raw
        row._data["page_translated"] = raw if done else 0
        title = row._data["title_original"]
        base = os.path.join(library, title)
        if raw:
            raw_dir = os.path.join(base, title)
            os.makedirs(raw_dir, exist_ok=True)
            for page in range(raw):
                open(os.path.join(raw_dir, f"{page:03d}.jpg"), "wb").write(b"x")
        if trans:
            trans_dir = os.path.join(base, "Trans_" + title)
            os.makedirs(trans_dir, exist_ok=True)
            for page in range(trans):
                open(os.path.join(trans_dir, f"{page:03d}.jpg"), "wb").write(b"x")
        return row

    # Ch.55 翻完了（4/4）；Ch.56 只翻了 2/4 页；Ch.57、Ch.58 完全没翻
    rows = [_disk_chapter(58, raw=4, trans=0),
            _disk_chapter(57, raw=4, trans=0),
            _disk_chapter(56, raw=4, trans=2),
            _disk_chapter(55, raw=4, trans=4, done=True)]
    context = TaskContext(base_dir=library, manga_title="Manga", manga_id=7)

    watermark = translate_watermark(rows, base_dir=library, manga_title="Manga")
    assert watermark == 55.0, f"半翻的 Ch.56 不能把水位线顶到 57/58，实际 {watermark}"
    tasks = build_tasks(rows, TaskKind.TRANSLATE, Scope.CATCHUP, context=context,
                        translate_watermark=watermark)
    assert [t.chapter_str for t in tasks] == ["Ch.56", "Ch.57", "Ch.58"], \
        f"半翻的 Ch.56 要继续翻、之后的也要翻，实际 {[t.chapter_str for t in tasks]}"
    partial = next(t for t in tasks if t.chapter_str == "Ch.56")
    assert (partial.raw_images, partial.trans_images) == (4, 2), \
        "半翻的章节要带着磁盘上的页数进队列（翻译链路据此接着翻）"

    # 库里页数说没翻完的（磁盘上连这一话的目录都没有）同样不算翻完
    empty_library = os.path.join(_LIB, "partial_trans_empty_library")
    os.makedirs(empty_library, exist_ok=True)
    db_partial = _row(55, downloaded=True, translated=True)
    db_partial._data["page_total"] = 20
    db_partial._data["page_downloaded"] = 20
    db_partial._data["page_translated"] = 10
    assert translate_watermark([db_partial], base_dir=empty_library) is None, \
        "库里 10/20 页不算翻完"
    empty_context = TaskContext(base_dir=empty_library, manga_title="Manga", manga_id=7)
    assert not build_tasks([db_partial], TaskKind.TRANSLATE, Scope.PENDING,
                           context=empty_context), "缺失原图时不能机翻"
    for page in range(20):
        with open(os.path.join(db_partial._data["local_path"], f"{page:03d}.jpg"), "wb") as f:
            f.write(b"x")
    assert build_tasks([db_partial], TaskKind.TRANSLATE, Scope.PENDING,
                       context=empty_context), "恢复原图后允许继续机翻"


def test_nicomanga_legacy_number_does_not_hide_new_chapters():
    old = {
        "id": 1, "chapter_num": 131, "chapter_str": "Ch.131", "title_original": "Chapter 131",
        "url": "https://nicomanga.net/manga42/book/chapter-c13.1i99.html",
        "is_downloaded": 1,
    }
    new = {
        "id": 2, "chapter_num": 94.1, "chapter_str": "Ch.94.1", "title_original": "Chapter 94.1",
        "url": "https://nicomanga.net/manga42/book/chapter-c94.1i100.html",
    }
    with tempfile.TemporaryDirectory() as folder:
        old["local_path"] = folder
        mark = download_watermark([old, new])
        assert mark == 13.1
        tasks = build_tasks([old, new], TaskKind.DOWNLOAD, Scope.CATCHUP, watermark=mark)
        assert [task.chapter_id for task in tasks] == [2]


def test_download_catchup_keeps_a_failed_chapter_below_the_watermark():
    failed = _row(371)
    failed._data["page_total"] = 1
    failed._data["page_downloaded"] = 0
    tasks = build_tasks([_row(372), failed, _row(370)], TaskKind.DOWNLOAD,
                       Scope.CATCHUP, context=CONTEXT, watermark=372)
    assert [task.chapter_str for task in tasks] == ["Ch.371"]


def test_catchup_skips_partial_manifest_before_newest_completed_chapter():
    from pathlib import Path
    from app.services.translation_state import STATE_FILE_NAME, save_page_states

    with tempfile.TemporaryDirectory() as folder:
        context = TaskContext(base_dir=folder)
        rows = [_row(i, downloaded=True, translated=True, local_path="") for i in (10, 4, 7, 8)]
        for chapter, status in zip(rows, ("partial", "partial", "ok", "partial")):
            title = chapter["title_original"]
            raw = Path(folder) / title
            translated = raw / f"Trans_{title}"
            translated.mkdir(parents=True)
            (raw / "001.jpg").write_bytes(b"raw")
            (translated / "001.jpg").write_bytes(b"rendered")
            save_page_states(translated / STATE_FILE_NAME, {"001.jpg": {"status": status}})
        watermark = translate_watermark(rows, base_dir=folder)
        assert watermark == 7
        tasks = build_tasks(rows, TaskKind.TRANSLATE, Scope.CATCHUP, context=context)
        assert [task.chapter_id for task in tasks] == [8, 10]
        selected = build_tasks([rows[1]], TaskKind.TRANSLATE, Scope.SELECTED, context=context,
                               criteria=FilterCriteria(only_downloaded=True, only_untranslated=True))
        assert [task.chapter_id for task in selected] == [4]


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  [PASS] {test.__name__}")
        except AssertionError as error:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {error}")
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f"  [ERROR] {test.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(tests) - failed}/{len(tests)} 项通过")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
