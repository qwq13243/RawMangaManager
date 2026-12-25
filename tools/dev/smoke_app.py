# -*- coding: utf-8 -*-
"""Exercise the Qt shell and schema on an isolated SQLite snapshot or fixture."""
from __future__ import annotations

import argparse
import json
import logging
import os
import sqlite3
import sys
import tempfile
import time
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, QPointF, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QEnterEvent, QFontDatabase
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (QApplication, QComboBox, QFrame, QInputDialog, QMenu, QMessageBox,
                               QPushButton, QToolButton)
from preview_fixtures import cover_image, manga_page

logger = logging.getLogger(__name__)
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}


def wait_until(predicate, seconds=2):
    deadline = time.monotonic() + seconds
    while not predicate() and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    return predicate()


def seed(db, root):
    from core.db import MangaRepo
    repo = MangaRepo(db._database)
    db.set_setting("base_dir", root)
    titles = ("海岸线书店", "夜航列车", "白昼庭院", "山间电台", "无声群岛", "月落桥",
              "玻璃港口", "飞鸟工房", "冬日旅馆", "第七座灯塔", "云上邮局", "风起之城")
    for index, title in enumerate(titles):
        book = repo.add(title_zh=title, title_jp="", title_romaji="", folder_name=title,
                        source_url="", cover_path="")
        last_chapter = 24 + index
        db.save_chapters(book, [{"title": f"第{chapter}話", "url": f"https://fixture.test/{book}/{chapter}"}
                                for chapter in range(last_chapter - 15, last_chapter + 1)], "fixture")
        media = root / title / "chapter"
        media.mkdir(parents=True)
        assert cover_image(index, title).save(str(root / title / "cover.png"))
        for page in range(6) if index in (0, 1, len(titles) - 1) else range(1):
            assert manga_page(page).save(str(media / f"{page + 1:03}.png"))
        chapter_id = db.get_chapters(book)[0][0]
        db.mark_chapter_downloaded(chapter_id, str(media))
        if index < 2:
            db.update_reading_progress(book, chapter_id, index)


def exercise_queue(window, books, screenshot):
    from core.tasks import JobKind, JobResult, JobSpec, task_center

    def run(ctx):
        ctx.report(2, 3, "测试任务：第 2 章处理中")
        return JobResult.failed("已停止") if ctx.sleep(2.5) else JobResult(summary="验证完成")

    for kind, manga in ((JobKind.DOWNLOAD, books[0]), (JobKind.TRANSLATE, books[0]), (JobKind.DOWNLOAD, books[1])):
        spec = JobSpec(f"smoke:{kind.value}:{manga.id}", kind, {"manga_ids": (manga.id,), "count": 3}, label="验证任务")
        assert task_center.submit(spec, run) is not None
    QTest.qWait(500)
    queue_view = window._pages["queue"]
    assert queue_view.tabs.tabText(0).endswith("(3)") and queue_view.cards.count() == 2
    if screenshot:
        assert window.grab().save(str(screenshot))
    task_center.cancel_matching("smoke:", wait_ms=3000)


def find_real_chapter(db, books):
    def has_pages(directory):
        return directory.is_dir() and sum(path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
                                          for path in directory.iterdir()) >= 2

    fallback = (None, None)
    for book in books:
        for chapter in db.get_chapters(book.id):
            if not chapter[4] or not chapter[5]:
                continue
            raw = Path(chapter[5])
            if has_pages(raw):
                if has_pages(raw.with_name(f"Trans_{raw.name}")):
                    return book, chapter
                if fallback[0] is None:
                    fallback = book, chapter
    return fallback


def exercise_real_shelf(window, db, books, artifacts):
    from core.db.models import MangaChapterSummary
    from ui.theme import current

    from core.db.parsing import detect_outlier_chapter_ids

    summaries = db.repos.chapters.summarize_all_manga()
    for book in books:
        all_chapters = db.get_chapters(book.id)
        outliers = detect_outlier_chapter_ids(all_chapters)
        chapters = [ch for ch in all_chapters if ch[0] not in outliers]
        latest = chapters[0] if chapters else None
        expected = MangaChapterSummary(
            latest[9] if latest else None,
            next((chapter[9] for chapter in chapters if chapter[8] == 2), None),
            sum(chapter[8] != 2 and (chapter[4] or chapter[7]) for chapter in chapters),
            summaries.get(book.id, MangaChapterSummary()).latest_label,
            bool(latest[4]) if latest else False,
            bool(latest[7]) if latest else False,
            int(latest[8]) if latest else 0,
        )
        assert summaries.get(book.id, MangaChapterSummary()) == expected
    statements = []
    connection = db._database.connection()
    connection.set_trace_callback(statements.append)
    try:
        window.refresh_grid()
    finally:
        connection.set_trace_callback(None)
    chapter_reads = [query for query in statements if "FROM chapters" in query]
    assert len(chapter_reads) == 1 and "GROUP BY manga_id" in chapter_reads[0], chapter_reads
    card = next(card for card in window.current_cards if card._state['cover'])
    QTest.mouseMove(window.library_search)
    QTest.qWait(180)
    cover, badge = card._cover_label, card._unread
    shadow, metrics = cover.graphicsEffect(), current().metrics
    assert cover.parentWidget().width() == metrics.cover_w + 24 and card.height() == 300
    assert cover.pos() == QPoint(12, 10) and shadow.blurRadius() == 14
    artwork = window._get_scaled_cover(card._state['cover'], *card._cover_size)
    assert artwork.devicePixelRatio() == 2 and artwork.width() == metrics.cover_w * 2
    assert not cover.pixmap().isNull()
    assert not hasattr(card, "_status_label") and (" / " in card._state['progress'] or card._state['progress'] == "暂无章节")
    assert not badge.isVisible()
    center = card.rect().center()
    QApplication.sendEvent(card, QEnterEvent(QPointF(center), QPointF(card.mapTo(window, center)),
                                             QPointF(card.mapToGlobal(center))))
    assert card._cover_animation.duration() == 160
    card._cover_animation.setCurrentTime(160)
    assert cover.pos() == QPoint(12, 6) and shadow.blurRadius() == 24 and shadow.yOffset() == 8
    assert shadow.color() == QColor(14, 165, 233, 52)
    assert badge.y() == cover.y() + 8
    if artifacts:
        assert window.grab().save(str(artifacts / "library-hover.png"))
    QApplication.sendEvent(card, QEvent(QEvent.Leave))
    card._cover_animation.setCurrentTime(160)
    assert cover.pos() == QPoint(12, 10) and shadow.color() == QColor(15, 23, 42, 26)
    logger.info("[OK] 实库书架：%d 本摘要逐本等价，刷新仅 1 条章节 SQL，2x 封面及悬停投影", len(books))


def exercise_settings(form, db):
    from ui.theme import FONT_FAMILIES
    from ui.visuals import ToggleSwitch

    assert QApplication.font().families()[0] == FONT_FAMILIES[0]
    assert form._content.width() == 820 and form._segments.checkedId() == 0
    assert form.base_url_input.height() == form.provider_combo.height() == form.max_retries.height() == 34
    center = form._content.mapTo(form, form._content.rect().center())
    assert abs(center.x() - form.rect().center().x()) <= 1
    test_connection = next(button for button in form.findChildren(QPushButton) if button.text() == "测试连接")
    assert test_connection.width() < 120
    spin = form.max_retries
    previous = spin.value()
    spin.setValue(3)
    QTest.mouseClick(spin, Qt.LeftButton, pos=QPoint(spin.width() - 10, 8))
    assert spin.value() == 4
    spin.setValue(previous)
    for index in (1, 2, 3, 0):
        QTest.mouseClick(form._segments.button(index), Qt.LeftButton)
        assert form._pages.currentIndex() == form._segments.checkedId() == index
    toggle = form.cb_confirm_retranslate
    original = toggle.isChecked()
    assert isinstance(toggle, ToggleSwitch)
    toggle.setFocus()
    QTest.keyClick(toggle, Qt.Key_Space)
    assert toggle.isChecked() != original
    assert wait_until(lambda: toggle._position == float(not original))
    form.save_settings()
    assert db.get_setting("confirm_retranslate_chapter") == str(int(not original))
    toggle.setChecked(original)
    form.save_settings()
    logger.info("[OK] 中文应用字体、820px 居中设置、四分段、34px 输入与键盘开关保存")


def exercise_real_dialogs(window, db, books, book, artifacts):
    from core.saber.glossary import parse_glossary
    from core.sources import registry
    from ui.add_manga_dialog import AddMangaDialog
    from ui.glossary_dialog import GlossaryDialog, SourceBadgeDelegate

    detail = window._detail
    editor = detail.findChild(QFrame, "editSurface")
    edit_button = next(button for button in detail.findChildren(QToolButton) if button.text() == "编辑作品")
    assert editor.isHidden() and detail.log_output.isHidden()
    edit_button.click()
    detail.log_toggle.click()
    assert editor.isVisible() and detail.log_output.isVisible() and detail.log_output.isReadOnly()
    assert detail.edit_zh.text() == (db.get_manga_detail(book.id)["title_zh"] or "")
    if artifacts:
        assert detail.grab().save(str(artifacts / "detail-edit-log.png"))
    edit_button.click()
    detail.log_toggle.click()

    choices = [db.get_manga_detail(entry.id) for entry in books]
    info = max(choices, key=lambda entry: len(parse_glossary(entry["glossary"] or "").entries))
    glossary = GlossaryDialog(info.id, info, window)
    glossary.show()
    QApplication.processEvents()
    assert glossary.table.rowCount() == len(glossary.store.entries) > 0
    assert isinstance(glossary.table.itemDelegateForColumn(3), SourceBadgeDelegate)
    assert glossary.table.verticalHeader().isHidden() and not glossary.table.showGrid()
    assert glossary.table.rowHeight(0) == 38
    if artifacts:
        assert glossary.grab().save(str(artifacts / "glossary.png"))
    row = next((index for index, entry in enumerate(glossary.store.entries) if entry.source != "manual"), 0)
    cell = glossary.table.item(row, 2)
    cell.setText(cell.text() + " ")
    assert glossary.table.item(row, 3).data(Qt.UserRole) == "manual"
    glossary.btn_save.click()
    assert parse_glossary(db.get_manga_detail(info.id)["glossary"]).entries[row].source == "manual"

    add = AddMangaDialog(window)
    add.show()
    adapter, _ = registry.resolve_url(book.source_url)
    assert adapter is not None
    add.on_single_search_done({"type": "search_item", "source": adapter.key,
                               "item": {"title": book.display_title, "url": book.source_url}})
    assert not add.preview_frame.isEnabled() and not add.btn_confirm.isEnabled()
    add.list_results.setCurrentRow(0)
    assert add.preview_frame.isEnabled() and add.btn_confirm.isEnabled()
    assert add.edit_romaji.text() == book.display_title and add.selected_url == book.source_url
    if artifacts:
        QApplication.processEvents()
        assert add.grab().save(str(artifacts / "subscription.png"))
    add.reject()

    selection = QInputDialog(window)
    selection.setComboBoxItems([info.display_title])
    selection.show()
    assert selection.findChild(QComboBox).isVisible()
    selection.reject()
    message = QMessageBox(QMessageBox.Question, "确认", info.display_title, QMessageBox.Ok, window)
    message.show()
    assert message.button(QMessageBox.Ok).isVisible()
    message.reject()
    before = set(window.findChildren(QMenu))

    def close_context_menu():
        for menu in set(window.findChildren(QMenu)) - before:
            menu.close()

    closer = QTimer(window, singleShot=True)
    closer.timeout.connect(close_context_menu)
    closer.start(80)
    window.show_context_menu(QPoint(), book.id)
    closer.stop()
    menu, = set(window.findChildren(QMenu)) - before
    assert [action.text() for action in menu.actions()] == ["置顶", "前移", "后移", "置底"]
    logger.info("[OK] 实库术语表 %d 条、手动锁定保存、添加预览、作品编辑、日志、弹窗和右键菜单",
                glossary.table.rowCount())


def exercise_reader_window(reader, db):
    flags = Qt.WindowMinimizeButtonHint | Qt.WindowMaximizeButtonHint | Qt.WindowCloseButtonHint
    assert reader.windowFlags() & flags == flags
    area = reader.screen().availableGeometry()
    normal = reader.normalGeometry()
    assert normal.size() == QSize(max(reader.minimumWidth(), min(1280, round(area.width() * 0.85))),
                                  max(reader.minimumHeight(), min(860, round(area.height() * 0.85))))
    assert (normal.center() - area.center()).manhattanLength() <= 4
    reader.showMaximized()
    reader.activateWindow()
    reader.view.setFocus()
    assert wait_until(reader.isMaximized)
    QTest.keyClick(reader.view, Qt.Key_F11)
    assert wait_until(reader.isFullScreen)
    QTest.keyClick(reader.view, Qt.Key_Escape)
    assert wait_until(lambda: not reader.isFullScreen() and reader.isMaximized())
    assert wait_until(lambda: json.loads(db.get_setting("reader_window_geometry") or "{}").get("maximized") is True)
    saved = json.loads(db.get_setting("reader_window_geometry"))
    assert (saved["w"], saved["h"]) == (normal.width(), normal.height())
    from reader import MangaReader
    restored = MangaReader(reader.images)
    restored.show()
    assert wait_until(restored.isMaximized)
    assert restored.normalGeometry().size() == normal.size()
    restored.close()
    reader.showNormal()
    assert wait_until(lambda: not reader.isMaximized())
    logger.info("[OK] 阅读器首次居中、窗口按钮、F11/Esc、最大化和普通尺寸恢复")


def exercise_real_reader(window, db, book, chapter, artifacts):
    detail = window._detail
    detail.chapter_filter.setCurrentIndex(2)
    assert 0 < sum(not detail.list_widget.item(row).isHidden()
                   for row in range(detail.list_widget.count())) <= detail.list_widget.count()
    detail.chapter_filter.setCurrentIndex(0)
    if artifacts:
        QTest.qWait(240)
        assert window.grab().save(str(artifacts / "detail.png"))
    db.set_setting("reader_window_geometry", "")
    detail.resume_reading(chapter[0])
    reader = detail.reader
    assert reader is not None and reader.images, "the existing chapter did not open"
    exercise_reader_window(reader, db)
    reader.resize(1140, 720)
    QTest.qWait(180)
    reader.mode_buttons["raw"].click()
    assert reader.current_mode == "raw" and len(reader.images) >= 2
    assert not reader.pixmap_item_left.pixmap().isNull()
    reader.combo_direction.setCurrentIndex(reader.combo_direction.findData("rtl"))
    reader.combo_page.setCurrentIndex(0)
    reader._layout_buttons["spread"].click()
    first = next(button for button in reader._thumb_buttons
                 if button.isVisible() and button.property("pageIndex") == 0)
    QTest.mouseClick(first, Qt.LeftButton)
    assert reader.current_index == 0 and not reader.pixmap_item_right.isVisible()
    from reader import _page_cache
    current, following = (_page_cache.get(path) for path in reader.images[:2])
    spread = reader.pixmap_item_left.pixmap().toImage()
    assert spread.size() == QSize(current.width() + following.width(), max(current.height(), following.height()))
    midline = spread.height() // 2
    assert spread.pixelColor(following.width() - 1, midline) == following.toImage().pixelColor(
        following.width() - 1, midline - (spread.height() - following.height()) // 2)
    assert spread.pixelColor(following.width(), midline) == current.toImage().pixelColor(
        0, midline - (spread.height() - current.height()) // 2)
    if artifacts:
        QTest.qWait(180)
        assert reader.grab().save(str(artifacts / "reader-spread.png"))
    reader._layout_buttons["single"].click()
    reader.next_page()
    assert reader.current_index == 1 and db.get_chapter_last_read_page(chapter[0]) == 1
    recent = db.list_recent_reading()[0]
    assert recent.manga_id == book.id and recent.chapter_id == chapter[0] and recent.page_index == 1
    has_translation = reader.mode_buttons["trans"].isEnabled()
    if has_translation:
        reader._layout_buttons["spread"].click()
        reader.on_page_selected(0)
        reader.mode_buttons["trans"].click()
        assert reader.current_mode == "trans" and not reader.pixmap_item_left.pixmap().isNull()
        assert reader.pixmap_item_left.opacity() == 0.35 and not reader.pixmap_item_right.isVisible()
        assert reader._image_fade.duration() == 180
        assert wait_until(lambda: reader.pixmap_item_left.opacity() == 1.0)
        reader.mode_buttons["raw"].click()
        assert reader.pixmap_item_left.opacity() == 0.35
        reader._layout_buttons["single"].click()
        assert reader.pixmap_item_left.opacity() == 1.0
    if artifacts:
        assert reader.grab().save(str(artifacts / "reader.png"))
    reader.close()
    window._nav["library"].click()
    window.library.refresh_recent()
    QTest.qWait(160)
    assert window.library.recent_cards.itemAt(0).widget().objectName() == "continueCard"
    if artifacts:
        assert window.grab().save(str(artifacts / "continue-reading.png"))
    logger.info("[OK] 真实章节 id=%s：原图、双页、缩略图跳转、翻页及进度回写；真实译图切换=%s",
                chapter[0], has_translation)


def exercise_real_download(window, db, root, chapter_id):
    from app.services.tasks import Scope, TaskContext, TaskKind, build_tasks
    from core.tasks import JobKind

    record = db.get_chapter_by_id(chapter_id)
    assert record is not None and record["url"], f"No online chapter {chapter_id} in database"
    book = db.get_manga_detail(record["manga_id"])
    destination = root / "downloads"
    context = TaskContext(manga_id=book.id, manga_title=book.display_title, base_dir=str(destination))
    model = next(chapter for chapter in db.get_chapter_models(book.id) if chapter.id == chapter_id)
    task, = build_tasks([model], TaskKind.DOWNLOAD, Scope.SELECTED, context=context, verify_disk=False)
    task = replace(task, local_path="", is_downloaded=False)
    db.set_setting("base_dir", str(destination))
    db.set_setting("remote_domains_auto_sync", "0")
    window.open_detail(book.id)
    detail = window._detail
    detail.execute_download([task])
    worker = detail.workthread
    assert worker is not None, "No download worker started"
    window._nav["queue"].click()
    peak = 0.0
    deadline = time.monotonic() + 150
    while worker.isRunning() and time.monotonic() < deadline:
        QTest.qWait(30)
        peak = max((peak, *(item.download_bps for item in window.queue.snapshot(book.id))))
    if worker.isRunning():
        worker.cancel()
        worker.wait()
        raise AssertionError(f"Timed out downloading chapter {chapter_id}")
    QTest.qWait(200)
    assert worker.result and worker.result.ok and worker.result.details["ok"] == 1, worker.result
    report = next(item for item in window.queue.snapshot(book.id) if item.kind == JobKind.DOWNLOAD)
    assert report.state == "completed" and report.current == report.total == 1
    result = db.get_chapter_by_id(chapter_id)
    assert result["is_downloaded"] and result["page_downloaded"] > 0
    assert Path(result["local_path"]).resolve().is_relative_to(destination.resolve())
    assert peak > 0, "No real download throughput reached the queue"
    logger.info("[OK] 真实源站章节 id=%s：下载 %s 页、队列已完成、采样速度 %.1f KiB/s",
                chapter_id, result["page_downloaded"], peak / 1024)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, help="snapshot an existing database read-only")
    parser.add_argument("--artifacts", type=Path, help="save screenshots locally (private when using --database)")
    parser.add_argument("--download-chapter", action="append", type=int, default=[],
                        help="perform a live download of this database chapter into temporary storage")
    args = parser.parse_args(argv)
    if args.download_chapter and not args.database:
        parser.error("--download-chapter requires --database")
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    app = QApplication.instance() or QApplication([])
    from ui.theme import FONT_FAMILIES, apply_application_theme
    if os.name == "nt" and FONT_FAMILIES[0] not in QFontDatabase.families():
        family_name = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "msyh.ttc"
        QFontDatabase.addApplicationFont(str(family_name))
        QFontDatabase.addApplicationFont(str(family_name.with_name("msyhbd.ttc")))
    apply_application_theme(app)
    for name in ("information", "warning", "critical"):
        setattr(QMessageBox, name, staticmethod(lambda *unused, **options: QMessageBox.Ok))
    QMessageBox.question = staticmethod(lambda *unused, **options: QMessageBox.Yes)

    from core.database import DBHelper, reset_db, set_db
    with tempfile.TemporaryDirectory(prefix="rmm-smoke-") as scratch, ExitStack() as cleanup:
        root = Path(scratch)
        database = root / "smoke.db"
        if args.database:
            with closing(sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)) as source:
                with closing(sqlite3.connect(database)) as target:
                    source.backup(target)
        db = DBHelper(str(database))
        set_db(db)
        cleanup.callback(reset_db)
        db.set_setting("remote_domains_auto_sync", "0")
        from app.services.covers import CoverService
        if not args.database:
            seed(db, root / "library")
        cleanup.enter_context(patch.object(CoverService, "request_many", return_value=None))
        started = time.perf_counter()
        from ui.main_window import MainWindow
        from ui.dialogs import DetailDialog
        cleanup.enter_context(patch.object(DetailDialog, "fetch_cover_from_source", return_value=None))
        window = MainWindow()
        window.resize(1390, 830)
        window.show()
        app.processEvents()
        startup = time.perf_counter() - started
        mismatch = sum(card._state["title"] != db.get_manga_detail(card.manga_id).display_title
                       for card in window.current_cards)
        assert not mismatch and "torch" not in sys.modules, "startup invariants failed"
        logger.info("[OK] 主界面 %.3fs，卡片 %d 张，无卡片错配，未加载 torch", startup, len(window.current_cards))
        books = db.get_all_manga()
        book, real_chapter = find_real_chapter(db, books) if args.database else (None, None)
        if args.artifacts:
            args.artifacts.mkdir(parents=True, exist_ok=True)
            QTest.qWait(120)
            assert window.grab().save(str(args.artifacts / "library.png"))
        if args.database and books:
            exercise_real_shelf(window, db, books, args.artifacts)
        for name in ("queue", "sources", "settings", "library"):
            window._nav[name].click()
            page = window._pages[name]
            assert window.stack.currentWidget() is page
            assert page.graphicsEffect() is None and page._fade_overlay.isVisible()
            assert page._fade_overlay.testAttribute(Qt.WA_TransparentForMouseEvents)
            assert wait_until(page._fade_overlay.isHidden), name
            if name == "queue" and not args.database:
                exercise_queue(window, books, args.artifacts / "queue.png" if args.artifacts else None)
            else:
                if name == "settings":
                    exercise_settings(page.form, db)
                if args.artifacts and name != "library":
                    QTest.qWait(240)
                    assert window.grab().save(str(args.artifacts / f"{name}.png"))
        logger.info("[OK] 左栏导航：下载、源站、设置和书库")
        if books:
            book = book or books[0]
            started = time.perf_counter()
            window.open_detail(book.id)
            assert window.stack.currentWidget() is window._detail
            app.processEvents()
            count = window._detail.list_widget.count()
            logger.info("[OK] 内嵌详情 %.3fs，章节 %d 条", time.perf_counter() - started, count)
            from app.services.tasks import Scope, TaskContext, TaskKind, build_tasks, download_watermark
            chapters = db.get_chapters(book.id)
            watermark = download_watermark(chapters)
            tasks = build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP, context=TaskContext(), watermark=watermark)
            logger.info("[OK] 一键追更水位线 %s，候选任务 %s", watermark, len(tasks))
            if real_chapter is not None:
                exercise_real_dialogs(window, db, books, book, args.artifacts)
                exercise_real_reader(window, db, book, real_chapter, args.artifacts)
            elif args.database:
                logger.warning("[SKIP] 数据库没有至少两张本地原图的可读章节，未验证阅读器")
            else:
                detail = window._detail
                visible_row = detail.list_widget.visualItemRect(detail.list_widget.item(0))
                assert visible_row.height() >= 45 and count == 16
                detail.chapter_filter.setCurrentIndex(2)
                assert sum(not detail.list_widget.item(row).isHidden() for row in range(count)) == 1
                detail.chapter_filter.setCurrentIndex(0)
                if args.artifacts:
                    QTest.qWait(240)
                    assert window.grab().save(str(args.artifacts / "detail.png"))
                detail.resume_reading()
                reader = detail.reader
                reader.resize(1140, 720)
                app.processEvents()
                reader.next_page()
                assert db.list_recent_reading()[0].page_index == reader.current_index
                assert not reader.mode_buttons["trans"].isEnabled()
                chapter = db.get_chapters(books[0].id)[0]
                translations = Path(chapter[5]).with_name("Trans_chapter")
                translations.mkdir()
                for page in range(6):
                    assert manga_page(page, translated=True).save(str(translations / f"{page + 1:03}.png"))
                reader._refresh_mode_controls()
                assert reader.mode_buttons["trans"].isEnabled()
                reader.mode_buttons["trans"].click()
                assert reader.current_mode == "trans"
                reader._layout_buttons["spread"].click()
                assert not reader.pixmap_item_right.isVisible() and not reader.pixmap_item_left.pixmap().isNull()
                thumbnail = next(button for button in reader._thumb_buttons
                                 if button.isVisible() and button.property("pageIndex") == 2)
                QTest.mouseClick(thumbnail, Qt.LeftButton)
                assert reader.current_index == 2
                if args.artifacts:
                    QTest.qWait(120)
                    assert reader.grab().save(str(args.artifacts / "reader.png"))
                reader.close()
                logger.info("[OK] 验证章节筛选、原图与机翻切换、双页、缩略图跳转及进度回写")
        for chapter_id in args.download_chapter:
            exercise_real_download(window, db, root, chapter_id)
        assert db._database.integrity_ok()
        window.close()
        app.processEvents()
    return 0


if __name__ == "__main__":
    sys.exit(main())
