"""界面层不变量测试：卡片身份配对、追更任务收集口径、翻译选中口径。

用临时数据库 + 离屏 Qt，**不碰真实库、不发任何网络请求**（封面抓取被显式屏蔽）。
"""
from __future__ import annotations

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, Qt
from PySide6.QtWidgets import QApplication, QMessageBox

# 测试里禁止任何模态弹窗（否则 offscreen 下会一直等用户点确定而挂住）
QMessageBox.information = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.warning = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.critical = staticmethod(lambda *a, **k: QMessageBox.Ok)
QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.Yes)

from core.database import DBHelper, get_db, set_db
from core.db import ChapterRepo, MangaRepo, SettingsRepo
from core.tasks import download_lock_keys, resource_locks, task_center, translate_lock_keys
from app.services.tasks import ChapterTask

_app = QApplication.instance() or QApplication(sys.argv)

# 必须在 import ui.* 之前把单例指向临时库：ui 模块用的是
# `from core.database import db`（只在 import 时绑定一次实例）
_TMPDIR = tempfile.mkdtemp(prefix="rmm_ui_")
_LIBRARY = os.path.join(_TMPDIR, "library")
os.makedirs(_LIBRARY, exist_ok=True)
_HELPER = DBHelper(os.path.join(_TMPDIR, "ui.db"))
SettingsRepo(_HELPER._database).set("base_dir", _LIBRARY)
set_db(_HELPER)


class _Signal:
    def connect(self, *args, **kwargs):
        pass

    def disconnect(self, *args, **kwargs):
        pass

    def emit(self, *args, **kwargs):
        pass


def _clear_data():
    _HELPER._database.execute("DELETE FROM chapters")
    _HELPER._database.execute("DELETE FROM manga")


def _clear_library():
    """清掉上个用例留下的漫画目录（否则残留图片会串到下一个用例）。"""
    import shutil
    for name in os.listdir(_LIBRARY):
        path = os.path.join(_LIBRARY, name)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
        else:
            try:
                os.remove(path)
            except OSError:
                pass


def _prepare_db(manga_count: int = 4, chapters: int = 6):
    _clear_data()
    _clear_library()
    manga = MangaRepo(_HELPER._database)
    repo = ChapterRepo(_HELPER._database)
    ids = []
    for index in range(manga_count):
        manga_id = manga.add(title_zh=f"漫画{index}", title_jp="", title_romaji=f"Manga {index}",
                             cover_path="", folder_name=f"Manga {index}",
                             source_url=f"https://klmanga.work/manga-{index}/")
        repo.upsert_many(manga_id, [
            {"title": f"Manga {index} 【第{i}話】", "url": f"https://example.com/{manga_id}/{i}/"}
            for i in range(1, chapters + 1)
        ], "klmanga")
        ids.append(manga_id)
    return ids, _LIBRARY


def _isolate_window(window):
    """屏蔽封面抓取队列（否则会真的去源站下封面，测试会挂在网络上）。"""
    window._schedule_cover_fetch = lambda tasks=None: None
    window._pending_cover_tasks = []
    return window


def _isolate_dialog(dialog):
    dialog._cover_fetching = True          # 让 fetch_cover_from_source 直接返回
    dialog.fetch_cover_from_source = lambda manual=False: None
    return dialog


def _cleanup():
    task_center.cancel_all()
    task_center.shutdown(500)
    from core.task_guard import core_task_guard
    core_task_guard.force_release()      # 用例之间不要残留核心任务令牌
    resource_locks.clear()               # 也不要残留资源锁（否则下一个用例被"已有任务在执行"挡住）


def _mismatches(window):
    db = get_db()
    count = 0
    for card in window.current_cards:
        detail = db.get_manga_detail(card.manga_id)
        real = detail["title_zh"] or detail["title_jp"] or detail["title_romaji"] or ""
        if (card._state.get("title") or "") != real:
            count += 1
    return count


def test_card_pairs_by_id_after_aborted_drag():
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    ids, _ = _prepare_db()
    try:
        from ui.main_window import MainWindow
        window = _isolate_window(MainWindow())
        assert len(window.current_cards) == len(ids)
        assert _mismatches(window) == 0

        window.on_drag_move_preview(ids[0], QPoint(300, 60))
        window.refresh_grid()
        _app.processEvents()
        assert _mismatches(window) == 0, "拖拽中断后卡片必须仍与自己的漫画配对"

        window._refresh_card(ids[1])
        assert _mismatches(window) == 0
    finally:
        _cleanup()


def test_catchup_only_takes_chapters_newer_than_newest_downloaded():
    """一键追更：从上往下遇到的最新一个已下载章节就是水位线，只下它之后的章节。

    例：376/375/374/373/372(已下载) → 只下 373~376；372 及更早的一律不碰。
    """
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    ids, library = _prepare_db(manga_count=1, chapters=5)
    try:
        db = get_db()
        import ui.main_window as mw

        chapters = db.get_chapters(ids[0])
        # 注意：get_chapters 是 chapter_num 倒序，别用下标猜话数
        target = next(c for c in chapters if c[1] == "Ch.3")
        chapter_dir = os.path.join(library, "Manga 0", target[2], target[2])
        os.makedirs(chapter_dir, exist_ok=True)
        open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"x")
        db.mark_chapter_downloaded(target[0], chapter_dir)

        captured = {}

        class _StubWorker:
            def __init__(self, task_type, kwargs, **extra):
                captured.setdefault(task_type, []).extend(kwargs.get("chapters") or [])
                self.progress_signal = _Signal()
                self.finished_signal = _Signal()
                self.finished = _Signal()

            def start(self):
                pass

            def isRunning(self):      # noqa: N802
                return False

            def cancel(self):
                pass

        mw.WorkerThread = _StubWorker
        mw.BatchUpdateWorker = lambda *a, **k: _StubWorker("batch", {})
        mw.core_task_guard.force_release()
        window = _isolate_window(mw.MainWindow())
        window.start_next_trans_batch = lambda: None    # 不触发翻译链路
        window.run_catch_up()

        titles = [task.chapter_str for task in captured.get("download", [])]
        assert titles == ["Ch.4", "Ch.5"], \
            f"只应下载最新已下载章节（Ch.3）之后的，且旧章节优先，实际 {titles}"
        assert all(getattr(task, "base_dir", "") for task in captured["download"]), \
            "任务里必须带保存目录（ChapterTask 自带上下文）"
    finally:
        _cleanup()


def test_catchup_downloads_everything_when_nothing_downloaded_yet():
    """一章都没下载过（新加的漫画）：没有水位线，全部都要下。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    _prepare_db(manga_count=1, chapters=4)
    try:
        import ui.main_window as mw
        captured = {}

        class _StubWorker:
            def __init__(self, task_type, kwargs, **extra):
                captured.setdefault(task_type, []).extend(kwargs.get("chapters") or [])
                self.progress_signal = _Signal()
                self.finished_signal = _Signal()
                self.finished = _Signal()

            def start(self):
                pass

            def isRunning(self):      # noqa: N802
                return False

            def cancel(self):
                pass

        mw.WorkerThread = _StubWorker
        mw.BatchUpdateWorker = lambda *a, **k: _StubWorker("batch", {})
        mw.core_task_guard.force_release()
        window = _isolate_window(mw.MainWindow())
        window.start_next_trans_batch = lambda: None
        window.run_catch_up()

        titles = [task.chapter_str for task in captured.get("download", [])]
        assert titles == ["Ch.1", "Ch.2", "Ch.3", "Ch.4"], f"没下过就全下，实际 {titles}"
    finally:
        _cleanup()


def test_catchup_is_noop_when_newest_chapter_already_downloaded():
    """最新一章已下载 → 已经追到最新，一键追更不产生任何下载任务。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    ids, library = _prepare_db(manga_count=1, chapters=4)
    try:
        db = get_db()
        import ui.main_window as mw

        chapters = db.get_chapters(ids[0])
        newest = chapters[0]                     # 倒序：第一个就是最新章
        chapter_dir = os.path.join(library, "Manga 0", newest[2], newest[2])
        os.makedirs(chapter_dir, exist_ok=True)
        open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"x")
        db.mark_chapter_downloaded(newest[0], chapter_dir)

        captured = {}

        class _StubWorker:
            def __init__(self, task_type, kwargs, **extra):
                captured.setdefault(task_type, []).extend(kwargs.get("chapters") or [])
                self.progress_signal = _Signal()
                self.finished_signal = _Signal()
                self.finished = _Signal()

            def start(self):
                pass

            def isRunning(self):      # noqa: N802
                return False

            def cancel(self):
                pass

        mw.WorkerThread = _StubWorker
        mw.BatchUpdateWorker = lambda *a, **k: _StubWorker("batch", {})
        mw.core_task_guard.force_release()
        window = _isolate_window(mw.MainWindow())
        window.start_next_trans_batch = lambda: None
        window.run_catch_up()

        assert not captured.get("download"), \
            f"已经追到最新时不该有下载任务，实际 {[t.chapter_str for t in captured.get('download', [])]}"
    finally:
        _cleanup()


def test_download_selected_ignores_watermark():
    """「下载选中」不做水位线过滤：勾了旧章节 / 已下载章节，照样进队列（补全缺图用）。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    ids, library = _prepare_db(manga_count=1, chapters=4)
    try:
        db = get_db()
        from ui.dialogs import DetailDialog
        import ui.dialogs as dialogs_mod

        chapters = db.get_chapters(ids[0])
        # 全部标记为已下载（水位线 = 最新章），这样"下载选中"若走水位线就会一章都不下
        for cap in chapters:
            chapter_dir = os.path.join(library, "Manga 0", cap[2], cap[2])
            os.makedirs(chapter_dir, exist_ok=True)
            open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"x")
            db.mark_chapter_downloaded(cap[0], chapter_dir)

        dialog = _isolate_dialog(DetailDialog(ids[0]))
        _app.processEvents()

        # 只勾最旧的那一章
        target = next(c for c in chapters if c[1] == "Ch.1")
        for index in range(dialog.list_widget.count()):
            item = dialog.list_widget.item(index)
            cap = item.data(Qt.UserRole)
            item.setCheckState(Qt.Checked if cap and cap[0] == target[0] else Qt.Unchecked)

        captured = {}

        class _StubDownload:
            def __init__(self, task_type, kwargs, **extra):
                captured["chapters"] = kwargs.get("chapters") or []
                self.progress_signal = _Signal()
                self.error_signal = _Signal()
                self.finished_signal = _Signal()
                self.finished = _Signal()

            def start(self):
                pass

            def isRunning(self):      # noqa: N802
                return False

            def cancel(self):
                pass

        original = dialogs_mod.WorkerThread
        dialogs_mod.WorkerThread = _StubDownload
        try:
            dialog.download_selected()
        finally:
            dialogs_mod.WorkerThread = original

        titles = [task.chapter_str for task in captured.get("chapters", [])]
        assert titles == ["Ch.1"], f"下载选中要原样执行选中项（水位线之前的也要下），实际 {titles}"
    finally:
        _cleanup()


def test_download_pending_still_respects_watermark():
    """「一键下载未下载」保持水位线口径：只下追到哪儿之后的。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    ids, library = _prepare_db(manga_count=1, chapters=5)
    try:
        db = get_db()
        from ui.dialogs import DetailDialog
        import ui.dialogs as dialogs_mod

        chapters = db.get_chapters(ids[0])
        target = next(c for c in chapters if c[1] == "Ch.3")
        chapter_dir = os.path.join(library, "Manga 0", target[2], target[2])
        os.makedirs(chapter_dir, exist_ok=True)
        open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"x")
        db.mark_chapter_downloaded(target[0], chapter_dir)

        dialog = _isolate_dialog(DetailDialog(ids[0]))
        _app.processEvents()

        captured = {}

        class _StubDownload:
            def __init__(self, task_type, kwargs, **extra):
                captured["chapters"] = kwargs.get("chapters") or []
                self.progress_signal = _Signal()
                self.error_signal = _Signal()
                self.finished_signal = _Signal()
                self.finished = _Signal()

            def start(self):
                pass

            def isRunning(self):      # noqa: N802
                return False

            def cancel(self):
                pass

        original = dialogs_mod.WorkerThread
        dialogs_mod.WorkerThread = _StubDownload
        try:
            dialog.download_pending()
        finally:
            dialogs_mod.WorkerThread = original

        titles = [task.chapter_str for task in captured.get("chapters", [])]
        assert titles == ["Ch.4", "Ch.5"], f"一键下载未下载只下水位线之后的，实际 {titles}"
    finally:
        _cleanup()


class _DanglingWorker:
    """模拟"底层 C++ 对象已被回收"的线程（isRunning() 会抛 RuntimeError）。"""

    def isRunning(self):      # noqa: N802
        raise RuntimeError("Internal C++ object (TranslationWorker) already deleted.")


def test_catchup_translate_queue_holds_worker_payloads():
    """一键追更填进翻译队列的必须是 TranslationWorker 认识的 dict。

    回归：曾经塞的是 ChapterTask 对象，worker 里 `task['cap_id']` 直接
    TypeError: 'ChapterTask' object is not subscriptable，翻译永远起不来。
    """
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    ids, library = _prepare_db(manga_count=1, chapters=3)
    try:
        db = get_db()
        import ui.main_window as mw

        chapters = db.get_chapters(ids[0])
        target = chapters[0]
        chapter_dir = os.path.join(library, "Manga 0", target[2], target[2])
        os.makedirs(chapter_dir, exist_ok=True)
        open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"x")
        db.mark_chapter_downloaded(target[0], chapter_dir)

        mw.WorkerThread = lambda task_type, kwargs, **extra: _StubWorker(task_type, kwargs, **extra)
        mw.BatchUpdateWorker = lambda *a, **k: _StubWorker("batch", {})

        # 必须先把真的 TranslationWorker 换掉：真家伙会去加载 torch，而且会把队列取走
        import saber_api_client
        captured = {}

        class _StubTranslation:
            def __init__(self, tasks, **kwargs):
                captured["tasks"] = list(tasks or [])
                self.log_signal = _Signal()
                self.chapter_finished = _Signal()
                self.finished_all = _Signal()
                self.finished = _Signal()

            def start(self):
                pass

            def isRunning(self):      # noqa: N802
                return False

            def cancel(self):
                pass

        original = saber_api_client.TranslationWorker
        saber_api_client.TranslationWorker = _StubTranslation
        try:
            mw.core_task_guard.force_release()
            window = _isolate_window(mw.MainWindow())
            window.run_catch_up()
        finally:
            saber_api_client.TranslationWorker = original

        tasks = captured.get("tasks")
        assert tasks, "已下载未翻译的章节应该进翻译队列并启动一批"
        for item in tasks:
            assert isinstance(item, dict), \
                f"TranslationWorker 收到的必须是 dict，实际 {type(item).__name__}"
            assert item.get("cap_id") and item.get("base_dir") and item.get("ch_title")
        for item in window.pending_trans_tasks:
            assert isinstance(item, dict), "队列里残留的也必须是 dict"
    finally:
        _cleanup()


def test_catchup_and_detail_translate_only_after_latest_translated():
    from pathlib import Path
    from unittest.mock import patch

    from app.services.translation_state import STATE_FILE_NAME, save_page_states
    from ui import main_window as mw
    from ui.dialogs import DetailDialog
    import saber_api_client

    ids, library = _prepare_db(manga_count=1, chapters=10)
    db = get_db()
    manga_id = ids[0]
    chapters = {int(cap[9]): cap for cap in db.get_chapters(manga_id)}

    def save_chapter(number, translation_status=None):
        cap = chapters[number]
        title = cap[2]
        raw = Path(library) / "Manga 0" / title / title
        raw.mkdir(parents=True, exist_ok=True)
        (raw / "001.jpg").write_bytes(b"raw")
        db.mark_chapter_downloaded(cap[0], str(raw))
        if translation_status:
            translated = raw.parent / f"Trans_{title}"
            translated.mkdir()
            (translated / "001.jpg").write_bytes(b"rendered")
            save_page_states(translated / STATE_FILE_NAME, {"001.jpg": {"status": translation_status}})

    class DownloadFinished(_Signal):
        def connect(self, callback):
            self.callback = callback

        def emit(self):
            self.callback()

    class DownloadWorker(_StubWorker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.finished = DownloadFinished()

    captured = []

    class SimpleTranslationWorker:
        def __init__(self):
            self.log_signal = _Signal()
            self.chapter_finished = _Signal()
            self.finished = DownloadFinished()
            self._running = True

        def isRunning(self):      # noqa: N802
            return self._running

        def start(self):
            pass

        def finish(self):
            self._running = False
            self.finished.emit()

    workers = []

    def translation_worker(tasks, **kwargs):
        captured.append([task["cap_id"] for task in tasks])
        w = SimpleTranslationWorker()
        workers.append(w)
        return w

    try:
        for number in (2, 3, 5, 7):
            save_chapter(number, "ok")
        save_chapter(4, "partial")
        for number in (6, 8, 10):
            save_chapter(number)

        # 两个缺页的章节都会补下载，旧的第 1 话应继续留在自动翻译队列外。
        for number in (1, 9):
            db.repos.chapters.set_media_state(chapters[number][0], total=1, downloaded_pages=0)

        window = _isolate_window(mw.MainWindow())
        with patch.object(mw, "WorkerThread", DownloadWorker), \
                patch.object(saber_api_client, "TranslationWorker", translation_worker):
            window.run_catch_up()
            download = window.catchup_dl_worker
            assert [task.chapter_num for task in download.kwargs["chapters"]] == [1, 9]
            # 边下边翻流水线：已在磁盘上且在水位线之后（8、10）的章节立刻开翻
            assert captured == [[chapters[8][0], chapters[10][0]]]
            # 第 1 话在翻译水位线（第 7 话）之前，下完不应进入翻译队列
            save_chapter(1)
            window.on_catchup_dl_event({"type": "progress", "id": chapters[1][0],
                                        "manga_id": manga_id})
            assert not window.pending_trans_tasks, "水位线之前的旧章节不应入队"
            # 第 9 话下完后立即进入待翻译队列；上一批翻完自动续跑第 9 话
            save_chapter(9)
            window.on_catchup_dl_event({"type": "progress", "id": chapters[9][0],
                                        "manga_id": manga_id})
            assert [t["cap_id"] for t in window.pending_trans_tasks] == [chapters[9][0]]
            workers[0].finish()
            assert captured == [[chapters[8][0], chapters[10][0]], [chapters[9][0]]]
            download.finished.emit()
            workers[1].finish()

        expected = [chapters[number][0] for number in (8, 9, 10)]
        assert sorted(cid for batch in captured for cid in batch) == sorted(expected)
        dialog = _isolate_dialog(DetailDialog(manga_id))
        detail_tasks = []
        dialog.execute_translation = detail_tasks.extend
        dialog.run_translator()
        assert [task.chapter_id for task in detail_tasks] == expected
    finally:
        _cleanup()


def test_catchup_pipeline_starts_translating_on_first_downloaded_chapter():
    """边下边翻流水线：新书第 1 话下载完立刻启动翻译，无需等全部下完，且双边结束后才释放锁。"""
    from pathlib import Path
    from unittest.mock import patch

    from core.task_guard import core_task_guard
    from ui import main_window as mw
    import saber_api_client

    core_task_guard.force_release()
    resource_locks.clear()
    ids, library = _prepare_db(manga_count=1, chapters=3)
    db = get_db()
    manga_id = ids[0]
    chapters = {int(cap[9]): cap for cap in db.get_chapters(manga_id)}

    def save_chapter(number):
        cap = chapters[number]
        title = cap[2]
        raw = Path(library) / "Manga 0" / title / title
        raw.mkdir(parents=True, exist_ok=True)
        (raw / "001.jpg").write_bytes(b"raw")
        db.mark_chapter_downloaded(cap[0], str(raw))

    class ManualSignal(_Signal):
        def connect(self, callback):
            self.callback = callback

        def emit(self):
            self.callback()

    class PipelineDownloadWorker(_StubWorker):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.finished = ManualSignal()
            self._running = True

        def isRunning(self):      # noqa: N802
            return self._running

        def finish(self):
            self._running = False
            self.finished.emit()

    class PipelineTransWorker:
        def __init__(self):
            self.log_signal = _Signal()
            self.chapter_finished = _Signal()
            self.finished = ManualSignal()
            self._running = True

        def isRunning(self):      # noqa: N802
            return self._running

        def start(self):
            pass

        def finish(self):
            self._running = False
            self.finished.emit()

    captured = []
    trans_workers = []

    def make_trans(tasks, **kwargs):
        captured.append([t["cap_id"] for t in tasks])
        w = PipelineTransWorker()
        trans_workers.append(w)
        return w

    try:
        window = _isolate_window(mw.MainWindow())
        with patch.object(mw, "WorkerThread", PipelineDownloadWorker), \
                patch.object(saber_api_client, "TranslationWorker", make_trans):
            window.run_catch_up()
            dl = window.catchup_dl_worker
            assert not captured, "一话都还没下完时不应启动翻译"

            # 第 1 话下载完 → 立刻启动翻译，此时下载线程仍在运行
            save_chapter(1)
            window.on_catchup_dl_event({"type": "progress", "id": chapters[1][0], "manga_id": manga_id})
            assert captured == [[chapters[1][0]]], "第 1 话下完应立即开翻"
            assert "trans" in window._core_task_parts

            # 第 2 话下载完 → 排入待翻译队列（第 1 话还在翻）
            save_chapter(2)
            window.on_catchup_dl_event({"type": "progress", "id": chapters[2][0], "manga_id": manga_id})
            assert [t["cap_id"] for t in window.pending_trans_tasks] == [chapters[2][0]]

            # 下载全部结束时翻译还在跑，锁不能提前释放
            dl.finish()
            assert core_task_guard.current_task_name() == "一键追更"

            # 第 1 话翻完 → 自动续跑第 2 话
            trans_workers[0].finish()
            assert captured == [[chapters[1][0]], [chapters[2][0]]]
            assert core_task_guard.current_task_name() == "一键追更"

            # 第 2 话翻完 → 全部结束，释放核心令牌和资源锁
            trans_workers[1].finish()
            assert core_task_guard.current_task_name() is None
            assert not resource_locks.conflict_for(download_lock_keys())
            assert not resource_locks.conflict_for(translate_lock_keys())
    finally:
        _cleanup()


def test_settings_dialog_persists_download_concurrency():
    """设置页提供图片下载并发数（默认 5）与低 RPM 限流适配开关，保存后立即生效。"""
    from core.sources.download import DownloadPolicy
    from ui.settings_dialog import SettingsDialog

    _prepare_db(manga_count=1, chapters=1)
    try:
        db = get_db()
        dlg = SettingsDialog()
        assert dlg.spin_download_concurrency.value() == 5
        assert dlg.cb_low_rpm_mode.isChecked() is False
        dlg.spin_download_concurrency.setValue(8)
        dlg.cb_low_rpm_mode.setChecked(True)
        assert dlg.spin_rpm_limit.value() == 10, "勾选低 RPM 模式应自动将默认 60 RPM 调整为 10"
        dlg.save_settings()
        assert db.get_setting("download_concurrency") == "8"
        assert db.get_setting("saber_low_rpm_mode") == "1"
        assert db.get_setting("saber_rpm_limit") == "10"
        assert DownloadPolicy.from_settings().concurrency == 8
    finally:
        _cleanup()


def test_start_trans_batch_survives_deleted_worker_object():
    """线程对象被回收后，start_next_trans_batch 不能抛 RuntimeError。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    _prepare_db(manga_count=1, chapters=2)
    try:
        import ui.main_window as mw
        mw.WorkerThread = lambda task_type, kwargs, **extra: _StubWorker(task_type, kwargs, **extra)
        mw.BatchUpdateWorker = lambda *a, **k: _StubWorker("batch", {})
        window = _isolate_window(mw.MainWindow())
        window.catchup_trans_worker = _DanglingWorker()
        window.catchup_dl_worker = _DanglingWorker()
        window.pending_trans_tasks = []
        window.start_next_trans_batch()          # 不该抛异常
        assert window.catchup_trans_worker is None, "失效引用要被清掉"
    finally:
        _cleanup()


def test_stop_all_tasks_is_fast_and_does_not_break_next_task():
    """停止按钮立即返回，持有资源直到工作线程退出。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    _prepare_db(manga_count=1, chapters=2)
    try:
        import time as _time
        import ui.main_window as mw
        mw.WorkerThread = lambda task_type, kwargs, **extra: _StubWorker(task_type, kwargs, **extra)
        mw.BatchUpdateWorker = lambda *a, **k: _StubWorker("batch", {})
        window = _isolate_window(mw.MainWindow())

        cancelled = []

        class _SlowWorker(_StubWorker):
            def isRunning(self):      # noqa: N802
                return True           # 假装还在跑

            def cancel(self):
                cancelled.append(True)

        window.catchup_dl_worker = _SlowWorker("download", {})
        window.pending_trans_tasks = [{"cap_id": 1}]
        window._core_task_name = "一键追更"
        token = window._acquire_core_task("一键追更")
        assert token is not None
        window._core_task_parts = {"dl"}
        old_seq = window._new_catchup_generation()
        collected = []
        window._collect_catchup_translations = collected.append
        resource_locks.acquire(download_lock_keys(), owner="主界面一键追更")
        window._catchup_lock_keys = [download_lock_keys()]

        started = _time.time()
        window.stop_all_tasks()
        elapsed = _time.time() - started
        assert elapsed < 0.5, f"停止不能阻塞界面，实际用了 {elapsed:.2f}s"
        assert cancelled, "要真的给线程发取消信号"
        assert not window.pending_trans_tasks, "翻译队列要清空"
        assert resource_locks.conflict_for(download_lock_keys()), "线程尚未退出时仍须持锁"
        assert core_task_guard.try_acquire("探针")[0] is None
        window._on_catchup_download_finished(old_seq, ())
        assert not collected, "停止后收到下载完成事件也不能重建翻译队列"
        assert not resource_locks.conflict_for(download_lock_keys())
        assert core_task_guard.current_task_name() is None

        # 迟到的旧回调无法释放新任务的令牌。
        window._core_task_name = "一键追更"
        new_token = window._acquire_core_task("一键追更")
        assert new_token is not None
        window._new_catchup_generation()
        window._mark_core_task_part_done("dl", old_seq)
        assert core_task_guard.current_task_name() == "一键追更", \
            "旧一代线程的收尾不该释放新任务的令牌"
        core_task_guard.force_release()
    finally:
        _cleanup()


def test_translate_selected_supports_force_retranslate_with_confirm():
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    ids, library = _prepare_db(manga_count=1, chapters=3)
    try:
        db = get_db()
        from ui.dialogs import DetailDialog

        chapters = db.get_chapters(ids[0])
        for cap in chapters:
            chapter_dir = os.path.join(library, "Manga 0", cap[2], cap[2])
            os.makedirs(chapter_dir, exist_ok=True)
            open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"x")
            db.mark_chapter_downloaded(cap[0], chapter_dir)

        translated = next(c for c in chapters if c[1] == "Ch.1")
        trans_dir = os.path.join(library, "Manga 0", translated[2], f"Trans_{translated[2]}")
        os.makedirs(trans_dir, exist_ok=True)
        open(os.path.join(trans_dir, "001.jpg"), "wb").write(b"x")
        db.mark_chapter_translated(translated[0])

        dialog = _isolate_dialog(DetailDialog(ids[0]))
        _app.processEvents()
        for index in range(dialog.list_widget.count()):
            item = dialog.list_widget.item(index)
            if item.data(Qt.UserRole):
                item.setCheckState(Qt.Checked)

        captured = {}
        import saber_api_client
        _real_translation_worker = saber_api_client.TranslationWorker

        class _StubTranslation:
            def __init__(self, tasks, **kwargs):
                captured["tasks"] = tasks
                self.log_signal = _Signal()
                self.chapter_finished = _Signal()
                self.finished_all = _Signal()
                self.finished = _Signal()
                self.job_progress = _Signal()
                self.job_finished = _Signal()

            def start(self):
                pass

            def isRunning(self):      # noqa: N802
                return False

            def cancel(self):
                pass

        saber_api_client.TranslationWorker = _StubTranslation
        try:
            # 1) 用户取消重翻确认 → 不应启动翻译
            dialog._confirm_retranslate = lambda already, total: False
            dialog.translate_selected()
            assert not captured, "取消重翻确认后不应启动翻译"

            # 2) 用户确认重翻 → 全部 3 章入队，且仅已翻译的 Ch.1 带 force_retranslate=True
            dialog._confirm_retranslate = lambda already, total: True
            dialog.translate_selected()
        finally:
            saber_api_client.TranslationWorker = _real_translation_worker
        tasks = captured.get("tasks", [])
        titles = [task["ch_title"] for task in tasks]
        assert len(titles) == 3 and "第1話" in titles, f"确认重翻后应包含全部 3 章，实际 {titles}"
        ch1_task = next(t for t in tasks if t["ch_title"] == "第1話")
        ch2_task = next(t for t in tasks if t["ch_title"] == "第2話")
        assert ch1_task.get("force_retranslate") is True
        assert not ch2_task.get("force_retranslate")
    finally:
        _cleanup()


def _ask_recorder(answer):
    """把 QMessageBox.question 换成一个只记录调用、不做模态等待的假实现。"""
    asked = []
    original = QMessageBox.question

    def fake(parent, title, text, *args, **kwargs):
        asked.append(text)
        return answer

    QMessageBox.question = staticmethod(fake)
    return asked, original


class _FakeJob:
    """只用来让 task_center.running_keys() 认为"有个任务在跑"。"""

    def __init__(self, key):
        self.key = key
        self.cancelled = False

    def isRunning(self):      # noqa: N802
        return not self.cancelled

    def cancel(self):
        self.cancelled = True


class _StubWorker:
    """记录构造参数的假 worker（不会真的开线程/联网）。"""

    def __init__(self, task_type, kwargs, **extra):
        self.task_type = task_type
        self.kwargs = kwargs
        self.key = extra.get("key")
        self.progress_signal = _Signal()
        self.finished_signal = _Signal()
        self.finished = _Signal()

    def start(self):
        pass

    def isRunning(self):      # noqa: N802
        return False

    def cancel(self):
        pass


def test_conflict_prompt_when_download_lock_held():
    """卡片页在下载时，主界面一键追更必须被挡住并说明原因，不能静默并行。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    _prepare_db(manga_count=1, chapters=3)
    try:
        import ui.main_window as mw
        started = []
        mw.WorkerThread = lambda task_type, kwargs, **extra: (
            started.append(task_type) or _StubWorker(task_type, kwargs, **extra))
        mw.BatchUpdateWorker = lambda *a, **k: _StubWorker("batch", {})
        window = _isolate_window(mw.MainWindow())
        window.start_next_trans_batch = lambda: None

        resource_locks.acquire(download_lock_keys(), owner="漫画0 卡片页下载")
        info = []
        original_info = QMessageBox.information
        QMessageBox.information = staticmethod(lambda *a, **k: info.append(a[2] if len(a) > 2 else ""))

        try:
            window.run_catch_up()
        finally:
            QMessageBox.information = original_info

        assert info, "已占用下载资源时必须弹出冲突提示"
        assert "下载" in info[0], f"提示要说明冲突原因，实际: {info[0]}"
        assert not started, "冲突时不该真的启动下载线程"
        assert core_task_guard.try_acquire("探针")[0], "被拦下后必须把核心任务令牌放掉，否则后续全被挡住"
        core_task_guard.force_release()
        assert getattr(window, "_catchup_lock_keys", []) == [], "没有启动任务就不该持有资源锁"
    finally:
        _cleanup()


def test_dialog_translate_blocked_by_existing_lock_and_token_rolled_back():
    """卡片页翻译提交时遇到冲突：要提示 + 回滚核心令牌 + 不启动线程。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    ids, _library = _prepare_db(manga_count=1, chapters=3)
    try:
        db = get_db()
        from ui.dialogs import DetailDialog
        import ui.dialogs as dialogs_mod

        chapters = db.get_chapters(ids[0])
        dialog = _isolate_dialog(DetailDialog(ids[0]))
        _app.processEvents()

        resource_locks.acquire(translate_lock_keys(), owner="主界面一键追更")

        info = []
        original_info = QMessageBox.information
        QMessageBox.information = staticmethod(lambda *a, **k: info.append(a[2] if len(a) > 2 else ""))
        started = []
        original_worker = dialogs_mod.WorkerThread
        dialogs_mod.WorkerThread = lambda *a, **k: started.append(a)
        try:
            dialog.execute_translation(chapters)
        finally:
            QMessageBox.information = original_info
            dialogs_mod.WorkerThread = original_worker

        assert info, "资源被占用时必须提示"
        assert "翻译" in info[0], f"提示要说明冲突原因，实际: {info[0]}"
        assert not started, "冲突时不该启动翻译线程"
        assert not getattr(dialog, "_core_task_token", None), "冲突后核心令牌要回滚"
        token, _busy = core_task_guard.try_acquire("探针")
        assert token, "冲突后核心令牌必须已释放"
        core_task_guard.force_release()
    finally:
        _cleanup()


def test_close_dialog_asks_before_cancelling_running_job():
    """关卡片页时：先问再取消；选「否」任务继续跑，选「是」才真取消。"""
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    resource_locks.clear()
    ids, _library = _prepare_db(manga_count=1, chapters=2)
    try:
        from ui.dialogs import DetailDialog
        dialog = _isolate_dialog(DetailDialog(ids[0]))
        _app.processEvents()

        job = _FakeJob(f"dialog:{ids[0]}:translate")
        task_center._jobs[job.key] = job          # 登记成"正在翻译"
        try:
            asked, original_question = _ask_recorder(QMessageBox.No)
            try:
                closed = dialog.close()
            finally:
                QMessageBox.question = original_question
            assert asked, "有关任务在跑时关窗必须先询问"
            assert "翻译" in asked[0], f"提示要写清在翻译中，实际: {asked[0]}"
            assert closed is False, "选「否」时窗口不该关闭"
            assert not job.cancelled, "选「否」时任务必须继续跑"

            asked, original_question = _ask_recorder(QMessageBox.Yes)
            try:
                dialog.close()
            finally:
                QMessageBox.question = original_question
            assert asked, "第二次关窗仍要询问"
            assert job.cancelled, "选「是」后任务必须被取消"
        finally:
            task_center._jobs.pop(job.key, None)
    finally:
        _cleanup()


class _StubPipeline:
    """可控的假翻译管线：按计划返回成功/失败，并记录每页被处理了几次。"""

    def __init__(self, outcomes):
        self.outcomes = dict(outcomes)      # name -> [True/False, ...]（按调用次序弹出）
        self.calls = []

    def process_image(self, src_path, dst_path, glossary="", stats=None):
        name = os.path.basename(src_path)
        self.calls.append(name)
        plan = self.outcomes.get(name) or [True]
        ok = plan.pop(0) if len(plan) > 1 else plan[0]
        if stats is not None:
            stats["bubbles"] = 1
            stats["failed_bubbles"] = 0 if ok else 1
        if ok:
            os.makedirs(os.path.dirname(dst_path), exist_ok=True)
            open(dst_path, "wb").write(b"translated")
        return ok


def _translation_worker_for(chapter_dir, ch_title, base_dir):
    from saber_api_client import TranslationWorker
    return TranslationWorker([{"cap_id": 1, "base_dir": base_dir, "ch_title": ch_title,
                               "manga_title": "Manga 0", "glossary": ""}])


def test_translation_page_is_retried_then_accepted():
    """整页第一次失败、第二次成功：要自动重试，并且不保留失败状态。"""
    _ids, library = _prepare_db(manga_count=1, chapters=2)
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    try:
        db = get_db()
        db.set_setting("saber_translate_page_retries", "1")      # 共 2 次尝试
        ch_title = "Manga 0 【第2話】"
        base = os.path.join(library, "Manga 0")
        chapter_dir = os.path.join(base, ch_title, ch_title)
        os.makedirs(chapter_dir, exist_ok=True)
        open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"raw")

        worker = _translation_worker_for(chapter_dir, ch_title, base)
        worker.pipeline = _StubPipeline({"001.jpg": [False, True]})

        finished = []
        worker.chapter_finished.connect(lambda cid: finished.append(cid))
        worker._run_tasks(_job_context())

        assert worker.pipeline.calls.count("001.jpg") == 2, \
            f"第一页应该被试两次，实际 {worker.pipeline.calls}"
        assert finished, "重试成功后这一章要标记完成"
        state = _read_state(os.path.join(base, ch_title, "Trans_" + ch_title,
                                         ".translate_state.json"))
        assert state["001.jpg"]["status"] == "ok"

        # 再跑一遍：已经 ok 的页不该再翻译
        again = _translation_worker_for(chapter_dir, ch_title, base)
        again.pipeline = _StubPipeline({"001.jpg": [True]})
        again._run_tasks(_job_context())
        assert again.pipeline.calls == [], f"成功的页不该重复翻译，实际 {again.pipeline.calls}"
    finally:
        _cleanup()


def test_translation_failed_page_retried_on_next_run_and_chapter_not_marked():
    """一直失败的页：本章不标记已翻译，下次运行要自动重试这一页。"""
    ids, library = _prepare_db(manga_count=1, chapters=2)
    from core.task_guard import core_task_guard
    core_task_guard.force_release()
    try:
        db = get_db()
        db.set_setting("saber_translate_page_retries", "0")      # 只试 1 次，测试跑得快
        ch_title = "Manga 0 【第1話】"
        base = os.path.join(library, "Manga 0")
        chapter_dir = os.path.join(base, ch_title, ch_title)
        os.makedirs(chapter_dir, exist_ok=True)
        open(os.path.join(chapter_dir, "001.jpg"), "wb").write(b"raw")
        open(os.path.join(chapter_dir, "002.jpg"), "wb").write(b"raw")

        worker = _translation_worker_for(chapter_dir, ch_title, base)
        worker.pipeline = _StubPipeline({"001.jpg": [True], "002.jpg": [False]})
        finished = []
        worker.chapter_finished.connect(lambda cid: finished.append(cid))
        worker._run_tasks(_job_context())

        assert not finished, "有整页失败时不该把这一章标记为已翻译"
        state = _read_state(os.path.join(base, ch_title, "Trans_" + ch_title,
                                         ".translate_state.json"))
        assert state["001.jpg"]["status"] == "ok"
        assert state["002.jpg"]["status"] == "failed"

        nxt = _translation_worker_for(chapter_dir, ch_title, base)
        nxt.pipeline = _StubPipeline({"001.jpg": [True], "002.jpg": [True]})
        finished2 = []
        nxt.chapter_finished.connect(lambda cid: finished2.append(cid))
        nxt._run_tasks(_job_context())

        assert nxt.pipeline.calls == ["002.jpg"], \
            f"只有上次失败的页要重试，实际 {nxt.pipeline.calls}"
        assert finished2, "重试全部成功后这一章应标记完成"
    finally:
        _cleanup()


def _job_context():
    import threading
    from core.tasks import JobContext, JobSpec
    return JobContext(JobSpec(key="test:translate"), threading.Event(), lambda *a, **k: None)


def _read_state(path):
    import json
    with open(path, "r", encoding="utf-8") as handle:
        return json.load(handle)


def test_cover_service_resolves_local_and_respects_no_network():
    """封面服务：本地有就用（不发请求），没有且不允许联网时明确失败。"""
    ids, library = _prepare_db(manga_count=2, chapters=2)
    try:
        from app.services.covers import CoverService
        service = CoverService()
        ready, failed = [], []
        service.coverReady.connect(lambda mid, path: ready.append((mid, path)))
        service.coverFailed.connect(lambda mid, reason: failed.append((mid, reason)))

        assert CoverService.resolve(ids[0]) == "", "一开始没有封面"

        folder = os.path.join(library, "Manga 0")
        os.makedirs(folder, exist_ok=True)
        cover = os.path.join(folder, "cover.jpg")
        with open(cover, "wb") as handle:
            handle.write(b"\xff\xd8\xff")      # 内容不重要，存在即可

        assert CoverService.resolve(ids[0]) == cover, "目录里的封面要被认出来"
        kinds = [c.kind for c in CoverService.candidates(ids[0])]
        assert "local" in kinds and "source" in kinds, f"候选来源要能列出，实际 {kinds}"

        requested = service.request(ids[0], allow_network=False)
        assert requested == cover and ready == [(ids[0], cover)], "本地有封面要立刻 ready"

        missing = service.request(ids[1], allow_network=False)
        assert missing is None and failed and failed[0][0] == ids[1], "没有封面又不许联网要失败"
        assert service.pending == 0, "不允许联网时不该留在队列里"
    finally:
        _cleanup()


def test_cover_service_set_cover_writes_db():
    ids, library = _prepare_db(manga_count=1, chapters=1)
    try:
        from app.services.covers import CoverService
        source = os.path.join(library, "incoming.jpg")
        with open(source, "wb") as handle:
            handle.write(b"\xff\xd8\xff")
        target = CoverService.set_cover(ids[0], source)
        assert target and os.path.exists(target), "上传的封面要复制进漫画目录"
        assert CoverService.resolve(ids[0]) == target, "写库之后要被 resolve 认出来"
        assert CoverService.set_cover(ids[0], os.path.join(library, "不存在.jpg")) == ""
    finally:
        _cleanup()


def test_settings_dialog_persists_detector_and_detect_size():
    _prepare_db(manga_count=0, chapters=0)
    # Other tests explicitly opt in to remote glossary extraction in this shared test DB.
    get_db().set_setting("saber_auto_glossary", "0")
    try:
        from ui.settings_dialog import SettingsDialog
        db = get_db()
        dlg = SettingsDialog()
        rtdetr_idx = dlg.detector_combo.findData("rtdetr")
        assert rtdetr_idx >= 0
        dlg.detector_combo.setCurrentIndex(rtdetr_idx)
        assert dlg.detect_size_combo.isEnabled() is False, "选 RT-DETR 时 DBNet 分辨率下拉应置灰"
        size_idx = dlg.detect_size_combo.findData(2048)
        assert size_idx >= 0
        dlg.detect_size_combo.setCurrentIndex(size_idx)
        dlg.save_settings()
        dlg.close()

        assert db.get_setting("saber_detector_model") == "rtdetr"
        assert db.get_setting("saber_detect_size") == "2048"

        dlg2 = SettingsDialog()
        assert dlg2.detector_combo.currentData() == "rtdetr"
        assert dlg2.detect_size_combo.currentData() == 2048
        assert dlg2.cb_auto_glossary.isChecked() is False
        assert dlg2.cb_glossary_api_enabled.isChecked() is False
        assert dlg2.glossary_model_combo.isEnabled() is False
        assert dlg2.glossary_proxy_input.isEnabled() is True, "代理输入框在未启用独立 API 时也应可用（供 Bangumi 使用）"

        dlg2.glossary_proxy_input.setText("127.0.0.1:7890")
        dlg2.cb_auto_glossary.setChecked(False)
        dlg2.cb_glossary_api_enabled.setChecked(True)
        assert dlg2.glossary_model_combo.isEnabled() is True
        dlg2.glossary_provider_combo.setCurrentText("custom")
        dlg2.glossary_base_url_input.setText("https://api.example.com/v1")
        dlg2.glossary_api_key_input.setText("test-glossary-key")
        dlg2.glossary_model_combo.setEditText("sonar-pro")
        dlg2.cb_glossary_web_search.setChecked(True)
        dlg2.save_settings()
        dlg2.close()

        assert db.get_setting("saber_auto_glossary") == "0"
        assert db.get_setting("saber_glossary_api_enabled") == "1"
        assert db.get_setting("saber_glossary_base_url") == "https://api.example.com/v1"
        assert db.get_setting("saber_glossary_model_name") == "sonar-pro"
        assert db.get_setting("saber_glossary_web_search") == "1"
        assert db.get_setting("saber_glossary_proxy") == "http://127.0.0.1:7890"
        assert db.get_setting("confirm_retranslate_chapter") == "1"
        dlg3 = SettingsDialog()
        assert dlg3.cb_confirm_retranslate.isChecked() is True
        dlg3.cb_confirm_retranslate.setChecked(False)
        dlg3.save_settings()
        dlg3.close()
        assert db.get_setting("confirm_retranslate_chapter") == "0"

        from core.saber.translator import is_dedicated_glossary_search_enabled
        assert is_dedicated_glossary_search_enabled() is True
    finally:
        _cleanup()


def test_reader_directions_and_external_translate_guard():
    _prepare_db(manga_count=0, chapters=0)
    try:
        from PIL import Image
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtCore import QEvent
        from reader import MangaReader, _page_cache

        tmp = tempfile.mkdtemp(prefix="rmm_reader_dir_")
        raw_dir = os.path.join(tmp, "raw")
        os.makedirs(raw_dir, exist_ok=True)
        for name in ("001.jpg", "002.jpg", "003.jpg"):
            Image.new("RGB", (60, 80), (255, 255, 255)).save(os.path.join(raw_dir, name))

        reader = MangaReader(raw_dir, raw_path=raw_dir, chapter_title="T")
        try:
            # 默认 RTL（从右向左）：左键/← 下一页，右键/→ 上一页
            assert reader.read_direction == "rtl" and reader.current_index == 0
            reader._on_view_left_click()
            assert reader.current_index == 1
            reader.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Left, Qt.NoModifier))
            assert reader.current_index == 2
            reader.keyPressEvent(QKeyEvent(QEvent.KeyPress, Qt.Key_Right, Qt.NoModifier))
            assert reader.current_index == 1

            # 切换 LTR（从左向右）：右键/→ 下一页，左键/← 上一页
            ltr_idx = reader.combo_direction.findData("ltr")
            reader.combo_direction.setCurrentIndex(ltr_idx)
            assert reader.read_direction == "ltr"
            reader._on_view_right_click()
            assert reader.current_index == 2
            reader._on_view_left_click()
            assert reader.current_index == 1

            # 切换 vertical（向下翻阅）
            v_idx = reader.combo_direction.findData("vertical")
            reader.combo_direction.setCurrentIndex(v_idx)
            assert reader.read_direction == "vertical"
            assert len(reader._vertical_items) == 3

            # 外部翻译占用时，阅读器单页重翻应被安全拦截
            assert resource_locks.acquire(["translate"], owner="外部批量翻译")
            try:
                reader.retranslate_current_page()
                assert reader._retrans_thread is None, "外部翻译占用时不得启动竞争 GPU 的重翻线程"
            finally:
                resource_locks.release(["translate"], owner="外部批量翻译")
        finally:
            reader.close()
            _page_cache.clear()
    finally:
        _cleanup()


def test_reader_persists_unread_last_page_and_prev_chapter_syncs_status():
    _prepare_db(manga_count=1, chapters=2)
    try:
        from PIL import Image
        from ui.dialogs import DetailDialog
        from reader import _page_cache

        db = get_db()
        db.set_setting("reader_direction", "rtl")
        manga_id = db.get_all_manga()[0][0]
        chapters = db.get_chapters(manga_id)  # DESC: [Ch.2, Ch.1]
        ch2, ch1 = chapters[0], chapters[1]
        base = db.get_setting("base_dir")
        for cap in (ch1, ch2):
            cdir = os.path.join(base, "Manga 0", cap[2], cap[2])
            os.makedirs(cdir, exist_ok=True)
            for name in ("001.jpg", "002.jpg", "003.jpg"):
                Image.new("RGB", (60, 80), (255, 255, 255)).save(os.path.join(cdir, name))
            db.mark_chapter_downloaded(cap[0], cdir)

        dialog = _isolate_dialog(DetailDialog(manga_id))
        _app.processEvents()
        try:
            # 1) 打开第 1 话，翻到最后一页（索引 2）后直接关闭（未点下一话）
            dialog.open_reader(db.get_chapter_by_id(ch1[0]))
            assert dialog.reader.current_index == 0
            dialog.reader.next_page()
            dialog.reader.next_page()
            assert dialog.reader.current_index == 2
            dialog.reader.close()
            assert int(db.get_chapter_by_id(ch1[0])[8]) == 1, "未点击进入下一话时应保持在读(1)，非已读(2)"
            assert db.get_chapter_last_read_page(ch1[0]) == 2, "应记住最后一页位置"

            # 2) 重新打开第 1 话，应回到上次退出的最后一页（索引 2）
            dialog.open_reader(db.get_chapter_by_id(ch1[0]))
            assert dialog.reader.current_index == 2, "退出再进应停留在上次退出的最后一页"

            # 3) 从第 1 话最后一页点击下一页 → 第 1 话标为已读(2)，自动跳到第 2 话第 1 页
            dialog.reader.next_page()
            assert int(db.get_chapter_by_id(ch1[0])[8]) == 2
            assert int(db.get_chapter_by_id(ch2[0])[8]) == 1
            assert dialog.reader.current_index == 0

            # 4) 在第 2 话第 1 页点击上一页 → 回到第 1 话最后一页，且状态同步回滚
            dialog.reader.prev_page()
            assert dialog.reader.current_index == 2, "退回上一话应停在上一话最后一页"
            assert int(db.get_chapter_by_id(ch2[0])[8]) == 0, "刚进入即退回的第 2 话应恢复未读(0)"
            assert int(db.get_chapter_by_id(ch1[0])[8]) == 1, "退回的上一话应同步恢复为在读(1)"
        finally:
            if getattr(dialog, "reader", None):
                dialog.reader.close()
            dialog.close()
            _page_cache.clear()
    finally:
        _cleanup()


def test_glossary_dialog_table_edit_locks_manual_and_persists():
    ids, _library = _prepare_db(manga_count=1, chapters=0)
    try:
        from core.saber.glossary import GlossaryEntry, GlossaryStore, parse_glossary, serialize_glossary
        from ui.glossary_dialog import GlossaryDialog

        db = get_db()
        seed = GlossaryStore(entries=[
            GlossaryEntry(src="フェルン", dst="菲伦", note="女", source="web"),
            GlossaryEntry(src="黒戸", dst="黑户", note="", source="auto"),
        ])
        db.update_manga_glossary(ids[0], serialize_glossary(seed))
        info = db.get_manga_detail(ids[0])

        dlg = GlossaryDialog(ids[0], info)
        assert dlg.chk_skip_updated.isChecked() is True, "默认应勾选跳过已更新项"
        assert dlg.table.rowCount() == 2
        # 修改第 0 行的中文译名，应自动锁定为 manual
        dlg.table.item(0, 1).setText("费伦（自定义）")
        assert dlg.table.item(0, 3).data(0x0100) == "manual"  # Qt.UserRole
        dlg.save_and_close()
        dlg.close()
        dlg.deleteLater()
        _app.processEvents()

        reloaded = parse_glossary(db.get_manga_detail(ids[0])["glossary"])
        assert reloaded.entries[0].dst == "费伦（自定义）"
        assert reloaded.entries[0].source == "manual"
        assert reloaded.entries[1].source == "auto"
    finally:
        _cleanup()


def test_reader_resolves_retranslate_paths_for_raw_and_trans():
    _prepare_db(manga_count=0, chapters=0)
    try:
        from PIL import Image
        from reader import MangaReader

        tmp = tempfile.mkdtemp(prefix="rmm_reader_retrans_")
        raw_dir = os.path.join(tmp, "raw")
        trans_dir = os.path.join(tmp, "trans")
        os.makedirs(raw_dir, exist_ok=True)
        os.makedirs(trans_dir, exist_ok=True)
        raw_p = os.path.join(raw_dir, "001.jpg")
        raw_p2 = os.path.join(raw_dir, "002.jpg")
        trans_p = os.path.join(trans_dir, "001.jpg")
        trans_p2 = os.path.join(trans_dir, "002.jpg")
        Image.new("RGB", (40, 40), (255, 255, 255)).save(raw_p)
        Image.new("RGB", (40, 40), (255, 255, 255)).save(raw_p2)
        Image.new("RGB", (40, 40), (240, 240, 240)).save(trans_p)
        Image.new("RGB", (40, 40), (240, 240, 240)).save(trans_p2)

        reader = MangaReader(trans_dir, raw_path=raw_dir, trans_path=trans_dir, chapter_title="T")
        try:
            src, dst = reader._resolve_current_retranslate_paths()
            assert os.path.normpath(src) == os.path.normpath(raw_p)
            assert os.path.normpath(dst) == os.path.normpath(trans_p)

            # 拼页模式：应同时解析出当前拼在一起的两页
            reader.merge_with_next()
            targets = reader._resolve_visible_retranslate_targets()
            assert [(os.path.normpath(s), os.path.normpath(d)) for s, d in targets] == [
                (os.path.normpath(raw_p), os.path.normpath(trans_p)),
                (os.path.normpath(raw_p2), os.path.normpath(trans_p2)),
            ], f"拼页重翻目标异常: {targets}"
            reader.cancel_merge()

            reader.toggle_mode()
            assert reader.current_mode == "raw"
            src2, dst2 = reader._resolve_current_retranslate_paths()
            assert os.path.normpath(src2) == os.path.normpath(raw_p)
            assert os.path.normpath(dst2) == os.path.normpath(trans_p)
        finally:
            reader.close()
            from reader import _page_cache
            _page_cache.clear()
    finally:
        _cleanup()


def test_reader_preserves_existing_translation_on_failed_regeneration():
    from pathlib import Path
    from threading import Event
    from types import SimpleNamespace
    from unittest.mock import patch
    from app.services.translation_state import STATE_FILE_NAME, load_page_states, save_page_states
    from core.tasks import JobContext
    from reader import _SinglePageRetranslateThread

    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        translated = root / "page.jpg"
        translated.write_bytes(b"previous translation")
        state_path = root / STATE_FILE_NAME
        original_state = {translated.name: {"status": "ok", "attempts": 1, "failed_bubbles": 0, "updated": 1.0}}
        save_page_states(state_path, original_state)

        def render(_source, output, *, stats, **_options):
            Path(output).write_bytes(b"result")
            stats.update(failed_bubbles=2, translated_ok=1)
            return True

        worker = _SinglePageRetranslateThread((str(root / "raw.jpg"), str(translated)))
        context = JobContext(worker.spec, Event(), lambda *_: None)
        pipeline = SimpleNamespace(process_image=render)
        with (patch("core.saber.pipeline.get_shared_pipeline", return_value=pipeline),
              patch("core.saber.pipeline.release_gpu_memory")):
            result = worker.execute(context)
        assert not result.ok
        assert translated.read_bytes() == b"previous translation"
        assert load_page_states(state_path) == original_state
        assert not list(root.glob(".retranslate-*"))

        state_path.unlink()

        def render_complete(_source, output, *, stats, **_options):
            Path(output).write_bytes(b"complete translation")
            stats.update(failed_bubbles=0, translated_ok=2)
            return True

        pipeline.process_image = render_complete
        with (patch("core.saber.pipeline.get_shared_pipeline", return_value=pipeline),
              patch("core.saber.pipeline.release_gpu_memory")):
            refreshed = worker.execute(context)
        assert refreshed.ok and translated.read_bytes() == b"complete translation"
        assert load_page_states(state_path)[translated.name]["status"] == "ok"


def test_force_retranslate_cancel_resumes_from_checkpoint_not_page_one():
    """整卷重翻中途停止后，再点翻译选中/启动机翻必须从断点页续翻，绝不回退第 1 页；
    并且续翻完成后跨中断累积的台词缓存完整保存并在结束后清理。"""
    import json
    from app.services.translation_state import DIALOGUE_CACHE_FILE_NAME, STATE_FILE_NAME
    from core.task_guard import core_task_guard
    from saber_api_client import TranslationWorker
    from ui.dialogs import DetailDialog

    core_task_guard.force_release()
    resource_locks.clear()
    ids, library = _prepare_db(manga_count=1, chapters=2)
    try:
        from unittest.mock import patch
        db = get_db()
        db.set_setting("saber_translate_page_retries", "0")
        db.set_setting("saber_auto_glossary", "1")
        db.set_setting("saber_low_rpm_mode", "0")

        chapters = db.get_chapters(ids[0])
        cap_id = chapters[-1][0]    # 第 1 话
        ch_title = chapters[-1][2]
        base = os.path.join(library, "Manga 0")
        chapter_dir = os.path.join(base, ch_title, ch_title)
        trans_dir = os.path.join(base, ch_title, f"Trans_{ch_title}")
        os.makedirs(chapter_dir, exist_ok=True)
        os.makedirs(trans_dir, exist_ok=True)

        # 准备 5 页原图 + 旧的 5 页译图（模拟曾经已全部翻译完成的单行本）
        for i in range(1, 6):
            name = f"{i:04d}.jpg"
            open(os.path.join(chapter_dir, name), "wb").write(b"raw")
            open(os.path.join(trans_dir, name), "wb").write(b"old-trans")
        # 模拟本地导入旧章节（page_total=0, page_downloaded=0, is_downloaded=1, is_translated=1）
        db.repos.chapters.set_media_state(
            cap_id, local_path=chapter_dir, downloaded=1,
            total=0, downloaded_pages=0, translated=1, translated_pages=5,
        )

        # 第 1 次：强制重翻，翻完 2 页后在第 3 页时点击取消
        worker1 = TranslationWorker([{
            "cap_id": cap_id, "manga_id": ids[0], "base_dir": base,
            "ch_title": ch_title, "manga_title": "Manga 0", "glossary": "",
            "chapter_dir": chapter_dir, "force_retranslate": True,
        }])
        seen_run1 = []

        class _CancelAt3Pipeline:
            def process_image(self, src_path, dst_path, glossary="", stats=None, cancel_check=None):
                name = os.path.basename(src_path)
                seen_run1.append(name)
                if name == "0003.jpg":
                    worker1.cancel()
                    return False
                if stats is not None:
                    stats["bubbles"] = 1
                    stats["failed_bubbles"] = 0
                    jp_line = "上原勇紀、おはよう" if name == "0001.jpg" else f"原文{name}"
                    stats["dialogue_pairs"] = [(jp_line, f"译文{name}")]
                open(dst_path, "wb").write(b"new-trans-v2")
                return True

        worker1.pipeline = _CancelAt3Pipeline()
        worker1.run()

        assert seen_run1 == ["0001.jpg", "0002.jpg", "0003.jpg"], f"应在 0003.jpg 立刻中止: {seen_run1}"

        # 检查数据库与磁盘状态：is_translated 必须已变为 0，页数为 2/5，且 is_downloaded/page_downloaded 不能丢！
        row = db.get_chapter_by_id(cap_id)
        assert int(row["is_downloaded"]) == 1, f"取消后 DB is_downloaded 应保持 1，实际 {row['is_downloaded']}"
        assert int(row["page_downloaded"]) == 5, f"取消后 DB page_downloaded 应同步为 5，实际 {row['page_downloaded']}"
        assert int(row["is_translated"]) == 0, f"取消后 DB is_translated 应为 0，实际 {row['is_translated']}"
        assert int(row["page_translated"]) == 2, f"取消后 DB page_translated 应为 2，实际 {row['page_translated']}"
        state_path = os.path.join(trans_dir, STATE_FILE_NAME)
        st = json.load(open(state_path, encoding="utf-8"))
        assert set(st.keys()) == {"0001.jpg", "0002.jpg"}, f"未处理页不应写入空壳状态: {st}"

        # 检查 DetailDialog 再次点击「翻译选中」：必须仍显示 [下:✅|翻:⬜] (2/5)，且可正常续翻
        dialog = _isolate_dialog(DetailDialog(ids[0]))
        _app.processEvents()
        dialog.load_chapters()
        target_item = None
        for idx in range(dialog.list_widget.count()):
            it = dialog.list_widget.item(idx)
            if it.data(Qt.UserRole)[0] == cap_id:
                target_item = it
                break
        assert target_item is not None
        assert "[下:✅|翻:⬜]" in target_item.text(), f"本地导入章节取消后不能丢失下载勾选: {target_item.text()}"
        assert "(2/5)" in target_item.text(), f"界面应显示断点进度 (2/5)，实际: {target_item.text()}"
        target_item.setCheckState(Qt.Checked)

        captured = {}
        confirm_called = []
        dialog._confirm_retranslate = lambda *a, **k: (confirm_called.append(a) or True)
        dialog.execute_translation = lambda tasks, *, force_retranslate_ids=None: captured.update(
            {"tasks": tasks, "retrans": set(force_retranslate_ids or ())}
        )
        dialog.translate_selected()
        assert len(captured.get("tasks") or []) == 1, f"取消后点击翻译选中必须仍能选中该章继续翻: {captured}"
        assert not confirm_called, "断点续翻绝不应再弹出重新翻译确认框"
        assert cap_id not in captured["retrans"], f"半翻章节绝不应再次标记 force_retranslate: {captured}"

        # 第 2 次：不带 force_retranslate 续翻，必须跳过 0001/0002，直接从 0003 翻到 0005
        worker2 = TranslationWorker([{
            "cap_id": cap_id, "manga_id": ids[0], "base_dir": base,
            "ch_title": ch_title, "manga_title": "Manga 0", "glossary": "",
            "chapter_dir": chapter_dir,
        }])
        seen_run2 = []

        class _ResumePipeline:
            def process_image(self, src_path, dst_path, glossary="", stats=None, cancel_check=None):
                name = os.path.basename(src_path)
                seen_run2.append(name)
                if stats is not None:
                    stats["bubbles"] = 1
                    stats["failed_bubbles"] = 0
                    jp_line = "上原勇紀、おはよう" if name == "0001.jpg" else f"原文{name}"
                    stats["dialogue_pairs"] = [(jp_line, f"译文{name}")]
                open(dst_path, "wb").write(b"new-trans-v2")
                return True

        worker2.pipeline = _ResumePipeline()
        db.set_setting("saber_auto_glossary", "1")
        glossary_seen = []

        def _fake_glossary_llm(system_prompt, user_prompt, **kwargs):
            glossary_seen.append(user_prompt)
            return '[{"src":"上原勇紀","dst":"上原勇纪","note":"男，主角"}]'

        with patch("core.saber.translator.run_glossary_llm_call", side_effect=_fake_glossary_llm):
            worker2.run()

        assert seen_run2 == ["0003.jpg", "0004.jpg", "0005.jpg"], f"续翻必须从第 3 页开始，实际: {seen_run2}"
        row2 = db.get_chapter_by_id(cap_id)
        assert int(row2["is_translated"]) == 1 and int(row2["page_translated"]) == 5
        assert not os.path.exists(os.path.join(trans_dir, DIALOGUE_CACHE_FILE_NAME)), "整话完成后应清理台词缓存"
        assert glossary_seen and "上原勇紀、おはよう" in glossary_seen[0] and "原文0005.jpg" in glossary_seen[0], \
            f"跨中断续翻完成后，术语提取必须拿到第 1~5 页全部对话: {glossary_seen}"
        detail_after = db.get_manga_detail(ids[0])
        assert "上原勇紀" in (detail_after["glossary"] or ""), "章末术语提取结果应写入漫画术语表"
    finally:
        _cleanup()


def test_reader_composes_unequal_pages_without_a_gap():
    from PySide6.QtCore import QSize
    from PySide6.QtGui import QColor, QPixmap
    from reader import MangaReader

    left, right = QPixmap(8, 13), QPixmap(7, 7)
    left.fill(QColor("#ffff99"))
    right.fill(QColor("#aa77ff"))
    spread = MangaReader._compose_spread(left, right).toImage()
    assert spread.size() == QSize(15, 13)
    assert [spread.pixelColor(column, 6).name() for column in (7, 8)] == ["#ffff99", "#aa77ff"]
    assert spread.pixelColor(8, 2).alpha() == spread.pixelColor(8, 10).alpha() == 0
    assert spread.pixelColor(8, 3).alpha() == spread.pixelColor(8, 9).alpha() == 255
    assert MangaReader._compose_spread(QPixmap(), right).cacheKey() == right.cacheKey()


def test_glossary_badges_paint_three_distinct_sources():
    from PySide6.QtWidgets import QTableWidget, QTableWidgetItem
    from ui.glossary_dialog import SourceBadgeDelegate
    from ui.theme import build_global_qss

    table = QTableWidget(3, 1)
    table.setStyleSheet(build_global_qss())
    table.setItemDelegateForColumn(0, SourceBadgeDelegate(table))
    expected = (("manual", "手动", "#e0f2fe"), ("web", "联网", "#dcfce7"), ("auto", "自动", "#ffedd5"))
    for row, (source, label, _) in enumerate(expected):
        item = QTableWidgetItem(label)
        item.setData(Qt.UserRole, source)
        table.setItem(row, 0, item)
    table.show()
    try:
        _app.processEvents()
        rendered = table.viewport().grab()
        image = rendered.toImage()
        dpr = rendered.devicePixelRatio()
        for row, (_, label, color) in enumerate(expected):
            point = table.visualItemRect(table.item(row, 0)).center()
            margin = table.fontMetrics().horizontalAdvance(label) // 2 + 5
            assert image.pixelColor(round((point.x() - margin) * dpr), round(point.y() * dpr)).name() == color
    finally:
        table.close()


def test_library_card_rings_hide_unread_badge_and_show_read_ratio():
    """书架卡片恢复黄/蓝状态外圈，隐藏右上角红点数字，并在副标题显示已读/全部话数。"""
    from ui.main_window import MainWindow
    from ui.theme import current

    ids, _ = _prepare_db(manga_count=3, chapters=5)
    try:
        db = get_db()
        # 书 0：最新话未翻译（但已有其他未读已翻章）→ 应显示黄色外圈，且不显示 +N 角标
        ch0 = db.get_chapters(ids[0])
        db.repos.chapters.set_media_state(ch0[1][0], downloaded=1, translated=1, total=5, downloaded_pages=5, translated_pages=5)
        db.repos.chapters.set_read_status(ch0[2][0], 2)   # 已读到第 3 话
        db.repos.chapters.set_media_state(ch0[0][0], downloaded=1, translated=0, total=5, downloaded_pages=5, translated_pages=0)

        # 书 1：最新话已下载且已翻译，尚未读完 → 应显示蓝色外圈
        ch1 = db.get_chapters(ids[1])
        db.repos.chapters.set_read_status(ch1[1][0], 2)   # 已读到第 4 话
        db.repos.chapters.set_media_state(ch1[0][0], downloaded=1, translated=1, total=5, downloaded_pages=5, translated_pages=5)

        # 书 2：最新话已读完（但历史旧章未读）→ 应为无彩色外圈，且绝不显示 +N 角标
        ch2 = db.get_chapters(ids[2])
        db.repos.chapters.set_media_state(ch2[1][0], downloaded=1, translated=1, total=5, downloaded_pages=5, translated_pages=5)
        db.repos.chapters.set_media_state(ch2[0][0], downloaded=1, translated=1, total=5, downloaded_pages=5, translated_pages=5)
        db.repos.chapters.set_read_status(ch2[0][0], 2)

        win = MainWindow()
        try:
            win.show()
            _app.processEvents()
            palette = current().palette
            by_id = {card.manga_id: card for card in win.current_cards}

            c0, c1, c2 = by_id[ids[0]], by_id[ids[1]], by_id[ids[2]]
            assert c0._state["border"] == palette.border_pending and palette.border_pending in c0.styleSheet()
            assert c1._state["border"] == palette.border_reading and palette.border_reading in c1.styleSheet()
            assert c2._state["border"] == palette.border_done and palette.border_pending not in c2.styleSheet() and palette.border_reading not in c2.styleSheet()

            for card in (c0, c1, c2):
                assert not card._unread.isVisible(), f"卡片 {card.manga_id} 右上角未读角标不应显示"

            assert c0._state["progress"] == "已读 3 / 5 话", c0._state["progress"]
            assert c1._state["progress"] == "已读 4 / 5 话", c1._state["progress"]
            assert c2._state["progress"] == "已读 5 / 5 话", c2._state["progress"]
            assert "尚无更新记录" not in c0._progress_label.text()
        finally:
            win.close()
    finally:
        _cleanup()


def test_outlier_chapter_excluded_from_catchup_and_marked_in_detail():
    """源站错号（如 160~164 跳到 211）不顶高水位线、不进追更队列，并在详情页标出疑似错号。"""
    from app.services.tasks import Scope, TaskContext, TaskKind, build_tasks, download_watermark
    from ui.dialogs import DetailDialog
    from ui.release_review import pending_releases

    ids, _ = _prepare_db(manga_count=1, chapters=0)
    try:
        db = get_db()
        mid = ids[0]
        caps = [
            {"title": f"第{n}話", "url": f"https://klmanga.bond/manga-raw/demo/chapter-{n}/"}
            for n in (160, 161, 162, 163, 164)
        ]
        db.save_chapters(mid, caps, "klmanga")
        db.save_chapters(mid, caps + [
            {"title": "第211話", "url": "https://klmanga.bond/manga-raw/demo/chapter-211/"},
        ], "klmanga")

        models = db.get_chapter_models(mid)
        by_num = {c.number: c for c in models}
        # 假设用户已下到 161，同时异常的 211 也曾被误下过
        db.repos.chapters.set_media_state(by_num[161.0].id, local_path="/fake/ch161", downloaded=1, total=10, downloaded_pages=10)
        db.repos.chapters.set_media_state(by_num[211.0].id, local_path="/fake/ch211", downloaded=1, total=10, downloaded_pages=10)

        models = db.get_chapter_models(mid)
        wm = download_watermark(models, verify_disk=False)
        assert wm == 161.0, f"异常话号不应顶高下载水位线，期望 161.0，实际 {wm}"

        tasks = build_tasks(models, TaskKind.DOWNLOAD, Scope.CATCHUP,
                            context=TaskContext(manga_id=mid), watermark=wm, verify_disk=False)
        assert [t.chapter_num for t in tasks] == [162.0, 163.0, 164.0], \
            f"追更任务应跳过 211 并正常拿到 162~164: {[t.chapter_num for t in tasks]}"

        # 追更清单也不应包含异常话号
        review_ids = {r["id"] for r in pending_releases(db)}
        assert by_num[211.0].id not in review_ids

        # 详情页列表应给 211 标出 UserRole+1=True（疑似错号），164 为 False
        dialog = _isolate_dialog(DetailDialog(mid))
        try:
            _app.processEvents()
            flags = {}
            for idx in range(dialog.list_widget.count()):
                it = dialog.list_widget.item(idx)
                cap = it.data(Qt.UserRole)
                flags[cap[9]] = bool(it.data(Qt.UserRole + 1))
            assert flags[211.0] is True and flags[164.0] is False, flags
        finally:
            dialog.close()
    finally:
        _cleanup()


def test_detail_syncs_disk_state_and_updates_library_card_realtime():
    """点进详情页时自动把磁盘已下/已译真相回写 DB 并实时更新卡片外圈，切换已读/未读也实时同步。"""
    from ui.main_window import MainWindow
    from ui.theme import current

    ids, library = _prepare_db(manga_count=1, chapters=2)
    try:
        db = get_db()
        mid = ids[0]
        chapters = db.get_chapters(mid)
        latest = chapters[0]
        # 磁盘上已有完整原图与译图，但数据库模拟“is_downloaded=0, local_path=''”（类似旧数据漂移）
        raw_dir = os.path.join(library, "Manga 0", latest[2], latest[2])
        trans_dir = os.path.join(library, "Manga 0", latest[2], f"Trans_{latest[2]}")
        os.makedirs(raw_dir, exist_ok=True)
        os.makedirs(trans_dir, exist_ok=True)
        for i in range(1, 4):
            open(os.path.join(raw_dir, f"{i:03d}.jpg"), "wb").write(b"raw")
            open(os.path.join(trans_dir, f"{i:03d}.jpg"), "wb").write(b"trans")
        db.repos.chapters.set_media_state(latest[0], local_path="", downloaded=0, translated=1,
                                          total=0, downloaded_pages=0, translated_pages=3)

        win = MainWindow()
        try:
            win.show()
            _app.processEvents()
            palette = current().palette
            card = next(c for c in win.current_cards if c.manga_id == mid)
            # 初始时库里 is_downloaded=0 → 卡片为黄色外圈
            assert card._state["border"] == palette.border_pending

            # 点进卡片后，load_chapters 发现磁盘上已下已译，自动回写库并实时翻成蓝色外圈
            win.open_detail(mid)
            _app.processEvents()
            row = db.get_chapter_by_id(latest[0])
            assert int(row["is_downloaded"]) == 1 and int(row["is_translated"]) == 1
            assert card._state["border"] == palette.border_reading, card._state

            # 在详情页标记最新话已读 → 实时变成无彩色外圈，且副标题更新为 已读 2 / 2 话
            win._detail.on_reading_finished(latest[0])
            _app.processEvents()
            assert card._state["border"] == palette.border_done, card._state
            assert card._state["progress"] == "已读 2 / 2 话", card._state["progress"]
        finally:
            win.close()
    finally:
        _cleanup()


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
    import gc
    for w in list(_app.topLevelWidgets()):
        w.close()
        w.deleteLater()
    _app.processEvents()
    gc.collect()
    _app.processEvents()
    return failed


if __name__ == "__main__":
    import faulthandler
    faulthandler.dump_traceback_later(120, exit=True)      # 挂住时打印栈并退出
    sys.exit(1 if _run_all() else 0)
