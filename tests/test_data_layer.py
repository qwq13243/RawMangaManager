"""数据层回归测试：迁移、仓储、兼容 API、并发。

运行方式（两种都支持）：
    python tests\test_data_layer.py        # 独立运行
    python -m pytest tests -q             # 有 pytest 时
"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
import time
from contextlib import closing

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.db import (Database, ChapterRepo, MangaRepo, SettingsRepo, current_version,
                     migrate, parse_chapter_label, pending_migrations)


# ---------------------------------------------------------------- 工具

def _fresh_db() -> Database:
    tmpdir = tempfile.mkdtemp(prefix="rmm_test_")
    return Database(os.path.join(tmpdir, "test.db"))


def _seed(db: Database, chapters=3, with_files=False):
    settings = SettingsRepo(db)
    settings.set_defaults({"base_dir": tempfile.mkdtemp(prefix="rmm_lib_")})
    manga = MangaRepo(db)
    manga_id = manga.add(title_zh="测试漫画", title_jp="", title_romaji="Test Manga",
                         cover_path="", folder_name="Test Manga", source_url="https://klmanga.work/x")
    repo = ChapterRepo(db)
    repo.upsert_many(manga_id, [
        {"title": f"Test Manga 【第{i}話】", "url": f"https://example.com/chapter-{i}/"}
        for i in range(1, chapters + 1)
    ], "klmanga")
    return manga_id


# ---------------------------------------------------------------- 解析

def test_parse_chapter_label():
    assert parse_chapter_label("Webtoon 【第175話】")[:2] == (175.0, "Ch.175")
    assert parse_chapter_label("Manga Chapter 12.5")[:2] == (12.5, "Ch.12.5")
    assert parse_chapter_label("Ch.7 - raw free")[:2] == (7.0, "Ch.7")
    assert parse_chapter_label("番外")[:2] == (0.0, "Ch.0")
    assert parse_chapter_label("")[:2] == (0.0, "Ch.0")


# ---------------------------------------------------------------- 迁移

def test_migration_fresh_and_idempotent():
    from core.db.schema import SCHEMA_VERSION
    db = _fresh_db()
    assert current_version(db) == 0
    report = migrate(db)
    assert report.to_version == SCHEMA_VERSION
    assert db.query_one("PRAGMA user_version")[0] == SCHEMA_VERSION
    columns = {row["name"] for row in db.query("PRAGMA table_info(chapters)")}
    assert {"page_total", "page_downloaded", "page_translated", "last_read_page"} <= columns
    indexes = {row["name"] for row in db.query("SELECT name FROM sqlite_master WHERE type='index'")}
    assert {"idx_chapters_manga_num", "idx_manga_sort"} <= indexes
    # 幂等：第二次没有待执行迁移，也不会再备份
    assert pending_migrations(db) == []
    second = migrate(db)
    assert second.applied == [] and second.backup_path == ""
    db.close_all()


def test_migration_repairs_media_state():
    db = _fresh_db()
    migrate(db)
    library = tempfile.mkdtemp(prefix="rmm_lib_")
    SettingsRepo(db).set("base_dir", library)
    manga_id = _seed(db, chapters=2)
    repo = ChapterRepo(db)

    # 造一个真实章节目录（生肉 5 页 + 翻译 5 页）
    chapter_dir = os.path.join(library, "Test Manga", "第1話", "第1話")
    os.makedirs(os.path.join(chapter_dir, "Trans_第1話"), exist_ok=True)
    for i in range(5):
        open(os.path.join(chapter_dir, f"{i:03d}.jpg"), "wb").write(b"x")
        open(os.path.join(chapter_dir, "Trans_第1話", f"{i:03d}.jpg"), "wb").write(b"x")

    rows = {c["chapter_str"]: c["id"] for c in db.query("SELECT id, chapter_str FROM chapters")}
    # 第1話：库里什么都没有，靠磁盘应被识别为已下载+已翻译
    db.execute("UPDATE chapters SET is_downloaded=0, is_translated=0, local_path=NULL WHERE id=?",
               (rows["Ch.1"],))
    # 第2話：库里谎称已下载且路径失效
    db.execute("UPDATE chapters SET is_downloaded=1, is_translated=1, local_path=? WHERE id=?",
               (os.path.join(library, "不存在", "不存在"), rows["Ch.2"]))

    db.connection().execute("PRAGMA user_version = 0")     # 让迁移重跑一次
    report = migrate(db, backup=False)
    first = ChapterRepo(db).get_model(rows["Ch.1"])
    second = ChapterRepo(db).get_model(rows["Ch.2"])
    assert first is not None and second is not None
    assert first.is_downloaded and first.is_translated
    assert first.page_downloaded == 5 and first.page_translated == 5
    assert second.local_path == "" and not second.is_downloaded and not second.is_translated
    assert report.repaired.get("path_cleared", 0) >= 1
    db.close_all()


# ---------------------------------------------------------------- 仓储

def test_upsert_keeps_download_state_and_reports():
    db = _fresh_db()
    migrate(db)
    manga_id = _seed(db, chapters=2)
    repo = ChapterRepo(db)
    chapter = next(c for c in repo.list_models(manga_id) if c.chapter_str == "Ch.1")
    repo.set_media_state(chapter.id, local_path="/tmp/x", downloaded=1, translated=0)

    report = repo.upsert_many(manga_id, [
        {"title": "Test Manga 【第1話】", "url": "https://example.com/new-url/"},
        {"title": "Test Manga 【第2話】", "url": "https://example.com/chapter-2/"},
        {"title": "Test Manga 【第3話】", "url": "https://example.com/chapter-3/"},
    ], "klmanga")
    assert (report.inserted, report.updated, report.unchanged) == (1, 1, 1)
    after = repo.get_model(chapter.id)
    assert after.url == "https://example.com/new-url/"
    assert after.is_downloaded, "更新章节列表不能覆盖已下载状态"
    db.close_all()


def test_media_state_and_batch_reorder():
    db = _fresh_db()
    migrate(db)
    manga_id = _seed(db, chapters=3)
    manga = MangaRepo(db)
    ids = [int(r["id"]) for r in db.query("SELECT id FROM manga")]
    for extra in range(2):
        ids.append(manga.add(title_zh=f"m{extra}", title_jp="", title_romaji="", cover_path="",
                             folder_name=f"m{extra}", source_url=""))
    manga.reorder(ids)
    orders = [int(r["sort_order"]) for r in db.query("SELECT sort_order FROM manga ORDER BY sort_order")]
    assert orders == list(range(len(ids)))
    db.close_all()


# ---------------------------------------------------------------- 兼容门面

def test_legacy_facade_api():
    """旧 API 仍要能用：位置解包、索引、['name']、len()、db.conn。"""
    from core.database import DBHelper

    db_file = os.path.join(tempfile.mkdtemp(prefix="rmm_facade_"), "legacy.db")
    helper = DBHelper(db_file)
    library = tempfile.mkdtemp(prefix="rmm_lib_")
    helper.set_setting("base_dir", library)
    helper.set_settings({"retry_count": "5"})
    assert helper.get_setting("retry_count") == "5"

    manga_id = helper.add_manga({"zh": "漫画A", "jp": "", "romaji": "Manga A",
                                 "cover": "", "folder": "Manga A",
                                 "url": "https://klmanga.work/manga-a/"})
    helper.save_chapters(manga_id, [
        {"title": "Manga A 【第1話】", "url": "https://example.com/1/"},
        {"title": "Manga A 【第2話】", "url": "https://example.com/2/"},
    ], "klmanga")

    # get_all_manga：8 个位置字段，index 5 是 is_following
    mangas = helper.get_all_manga()
    assert len(mangas[0]) == 8 and int(mangas[0][5]) in (0, 1)

    # get_manga_detail：11 个字段（index 8 是 is_following），支持 ['name'] 与 len() > 8
    detail = helper.get_manga_detail(manga_id)
    assert detail["title_zh"] == "漫画A" and detail[8] is not None and len(detail) > 8

    # 新模型：属性访问 + 派生字段（不再是裸 Row）
    assert mangas[0].id == manga_id and mangas[0].display_title == "漫画A"
    assert detail.folder == "Manga A" and detail.display_title == "漫画A"
    assert list(detail)[0] == manga_id and {name: None for name in detail.keys()}
    assert helper.get_manga_detail(999999) is None, "不存在的漫画要返回 None（旧行为）"

    # get_chapters：可以按旧的 10 元组解包，也能用属性取新字段
    chapters = helper.get_chapters(manga_id)
    cap_id, ch_str, orig_title, url, is_dl, local_path, source_site, is_trans, read_status, chapter_num = chapters[0]
    assert ch_str == "Ch.2" and chapter_num == 2.0
    assert chapters[0][4] == is_dl and chapters[0][9] == chapter_num
    assert chapters[0].page_downloaded == 0          # 新字段（属性）

    # 下载 / 翻译 / 阅读状态
    chapter_dir = os.path.join(library, "Manga A", "第2話", "第2話")
    os.makedirs(chapter_dir, exist_ok=True)
    for i in range(4):
        open(os.path.join(chapter_dir, f"{i:03d}.jpg"), "wb").write(b"x")
    helper.mark_chapter_downloaded(cap_id, chapter_dir)
    assert helper.get_chapter_by_id(cap_id)["is_downloaded"] == 1
    assert helper.get_chapter_by_id(cap_id)["page_downloaded"] == 4
    helper.mark_chapter_translated(cap_id)
    assert helper.get_chapter_by_id(cap_id)["is_translated"] == 1
    assert helper.get_chapter_by_id(cap_id)["is_downloaded"] == 1, "翻译不应清掉下载状态"
    helper.update_chapter_read_status(cap_id, 2)
    assert helper.get_chapter_models(manga_id)[0].is_read

    # 旧代码直接碰连接的方式也要能用（UI 里就是这么写的）
    cursor = helper.conn.cursor()
    cursor.execute("UPDATE chapters SET title_original='手动改' WHERE id=?", (cap_id,))
    helper.conn.commit()
    assert helper.get_chapter_by_id(cap_id)["title_original"] == "手动改"

    # 其它写接口
    helper.update_manga_following(manga_id, 0)
    helper.update_manga_order(manga_id, 7)
    helper.update_manga_order_bulk([manga_id])
    helper.update_manga_glossary(manga_id, "术语A=名词")
    helper.update_manga_cover(manga_id, "cover.jpg")
    helper.update_manga_info(manga_id, {"zh": "漫画A改", "jp": "", "romaji": "Manga A", "cover": "cover.jpg"})
    assert helper.get_manga_detail(manga_id)["title_zh"] == "漫画A改"
    local_id = helper.add_local_chapter(manga_id, "Local 20260101", "本地导入", "/tmp/local")
    assert helper.get_chapter_models(manga_id)  # 本地章节也能读到
    helper.delete_chapter(local_id)

    # URL 归一化
    assert helper.normalize_manga_source_url("https://nicomanga.com/manga-x/chapter-1.html",
                                             fallback_title="Manga X").startswith("https://nicomanga.com/manga-list.html?n=")

    helper.delete_manga(manga_id)
    assert helper.get_all_manga() == []
    helper._database.close_all()


# ---------------------------------------------------------------- 并发

def test_concurrent_read_write():
    """多线程读写同一个 Database（旧实现是单连接 + 读无锁）。"""
    db = _fresh_db()
    migrate(db)
    manga_id = _seed(db, chapters=40)
    repo = ChapterRepo(db)
    errors = []
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                repo.list_models(manga_id)
                SettingsRepo(db).get("base_dir", "")
        except Exception as error:      # noqa: BLE001
            errors.append(f"reader: {error}")

    def writer(index):
        try:
            for i in range(60):
                repo.set_media_state(repo.list_models(manga_id)[i % 40].id, downloaded=1)
                SettingsRepo(db).set(f"k{index}", str(i))
        except Exception as error:      # noqa: BLE001
            errors.append(f"writer{index}: {error}")

    readers = [threading.Thread(target=reader) for _ in range(3)]
    writers = [threading.Thread(target=writer, args=(i,)) for i in range(2)]
    for thread in readers + writers:
        thread.start()
    for thread in writers:
        thread.join()
    stop.set()
    for thread in readers:
        thread.join()
    assert not errors, errors
    assert db.query_one("PRAGMA journal_mode")[0].lower() == "wal"
    assert db.integrity_ok()
    db.close_all()


def test_manga_model_positions_and_derived_fields():
    """Manga 数据类：两种投影的位置含义不同，派生字段不依赖 SQL。"""
    from core.db.models import (MANGA_DETAIL_FIELDS, MANGA_LIST_FIELDS, Manga, MangaView,
                                manga_detail_view, manga_list_view)

    row = {"id": 5, "title_zh": "", "title_jp": "日本語", "title_romaji": "Romaji",
           "cover_path": "c.jpg", "folder_name": "", "source_url": "https://klmanga.work/x/",
           "created_at": "2026-01-01", "is_following": 0, "sort_order": 3, "glossary": "术语"}
    list_view = manga_list_view(row)
    detail_view = manga_detail_view(row)

    assert len(list_view) == 8 and len(detail_view) == len(MANGA_DETAIL_FIELDS) == 11
    assert list_view[5] == 0, "列表投影 index 5 必须是 is_following"
    assert detail_view[5] == "", "详情投影 index 5 是 folder_name"
    assert detail_view[8] == 0, "详情投影 index 8 才是 is_following"
    assert list_view["title_jp"] == "日本語" and detail_view["glossary"] == "术语"
    assert list_view.display_title == "日本語", "中文缺省时回落到日文"
    assert detail_view.folder == "Romaji", "没填目录名时回落到罗马音"
    assert detail_view.following is False and list_view[5] in (0, 1)

    manga = Manga(id=1, title_romaji="Only")
    assert manga.display_title == "Only"
    view = MangaView(manga, MANGA_LIST_FIELDS)
    assert view.get("不存在的列") is None and view[0] == 1
    assert list(view)[0] == 1 and "title_zh" in view
    try:
        view[99]
    except IndexError:
        pass
    else:
        raise AssertionError("越界位置索引要报 IndexError")


def test_save_chapters_on_old_schema_preserves_existing_rows():
    from core.database import DBHelper

    with tempfile.TemporaryDirectory() as folder:
        path = os.path.join(folder, "legacy.db")
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("""CREATE TABLE chapters (
                id INTEGER PRIMARY KEY, manga_id INTEGER, chapter_num REAL,
                chapter_str TEXT, title_original TEXT, url TEXT, dl_url TEXT,
                source_site TEXT, is_downloaded INTEGER DEFAULT 0, local_path TEXT)""")
        first = DBHelper(path)
        second = DBHelper(path)
        first.conn.execute("INSERT INTO chapters (id,manga_id,chapter_str,url,read_status) "
                           "VALUES (21,1,'Ch.1','https://example.com/old',2)")
        first.conn.commit()
        chapter_data = [{"title": "Chapter 1", "url": "https://example.com/new"},
                        {"title": "Chapter 2", "url": "https://example.com/2"}]
        start = threading.Barrier(2)
        reports = []

        def save(helper):
            try:
                start.wait(3)
                reports.append(helper.save_chapters(1, iter(chapter_data), "mock_source"))
            finally:
                helper._database.close_thread_connection()

        workers = [threading.Thread(target=save, args=(helper,)) for helper in (first, second)]
        try:
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join(8)
            assert len(reports) == 2 and sum(report.inserted for report in reports) == 1
            rows = first.conn.execute("SELECT id,chapter_str,url,read_status FROM chapters ORDER BY id").fetchall()
            assert len(rows) == 2
            assert tuple(rows[0]) == (21, "Ch.1", "https://example.com/new", 2)
        finally:
            first._database.close_all()
            second._database.close_all()


def test_v2_to_v3_preserves_library_and_tracks_updates_and_reading():
    from pathlib import Path
    from unittest.mock import patch
    from core.database import DBHelper
    from core.db import Database, migrate
    from core.db import schema

    with tempfile.TemporaryDirectory() as folder:
        path = str(Path(folder) / "v2.db")
        legacy = Database(path)
        with patch.object(schema, "SCHEMA_VERSION", 2):
            assert migrate(legacy).to_version == 2
        legacy.execute("INSERT INTO manga (id,title_jp) VALUES (1,'旧作品'),(2,'新作品')")
        legacy.execute("INSERT INTO chapters (id,manga_id,chapter_str,title_original,source_site,last_read_page,"
                       "local_path,is_downloaded,page_downloaded) VALUES (7,1,'Ch.1','第1話','rawkuma',4,'saved',1,10)")
        legacy.close_all()
        facade = DBHelper(path)
        try:
            backup = facade.migration_report.backup_path
            assert facade.migration_report.to_version == schema.SCHEMA_VERSION and Path(backup).is_file()
            with closing(sqlite3.connect(backup)) as conn:
                assert conn.execute("PRAGMA user_version").fetchone() == (2,)
            assert tuple(facade.conn.execute("SELECT source_site,local_path,last_read_page,page_downloaded "
                                              "FROM chapters WHERE id=7").fetchone()) == ("rawkuma", "saved", 4, 10)
            assert not facade.update_reading_progress(2, 7, 9)
            assert facade.get_chapter_last_read_page(7) == 4
            assert facade.update_reading_progress(1, 7, 6)
            recent = facade.list_recent_reading()[0]
            assert (recent.manga_id, recent.chapter_id, recent.page_index, recent.page_total) == (1, 7, 6, 10)
            chapter = {"title": "Chapter 2", "url": "https://fixture.test/2", "published_at": "2026-08-01T04:00:00Z"}
            assert facade.save_chapters(1, [chapter], "fixture").inserted == 1
            updated = facade.get_manga_detail(1).last_updated_at
            assert updated == "2026-08-01T04:00:00+00:00"
            assert facade.save_chapters(1, [chapter], "fixture").unchanged == 1
            assert facade.get_manga_detail(1).last_updated_at == updated
            assert facade.get_chapter_models(1)[0].published_at == updated
            assert not migrate(facade._database).applied
            assert facade._database.integrity_ok()
        finally:
            facade._database.close_all()


def test_chapter_hygiene_url_calibration_outlier_and_ignore():
    """验证三层异常章节防护：NicoManga URL 校对、孤立跳空异常标记与恢复、删除并屏蔽不回弹。"""
    from core.database import DBHelper
    from core.db.parsing import detect_outlier_chapter_ids

    with tempfile.TemporaryDirectory() as tmp:
        helper = DBHelper(os.path.join(tmp, "hygiene.db"))
        try:
            # 1. NicoManga 标题漏小数点（Chapter 131 vs URL c13.1）应按 URL 校准为 Ch.13.1 并去重
            m_nico = helper.add_manga({"romaji": "nico_test", "url": "https://nicomanga.com/manga2085/8512e72a"})
            helper.save_chapters(m_nico, [
                {"title": "Chapter 13.1", "url": "https://nicomanga.com/manga2085/8512e72a/chapter-c13.1i77409.html"},
                {"title": "Chapter 13.2", "url": "https://nicomanga.com/manga2085/8512e72a/chapter-c13.2i77906.html"},
            ], "nicomanga")
            helper.save_chapters(m_nico, [
                {"title": "Chapter 131", "url": "https://nicomanga.com/manga2085/8512e72a/chapter-c13.1i77409.html"},
            ], "nicomanga")
            nico_nums = [c.number for c in helper.get_chapter_models(m_nico)]
            assert nico_nums == [13.2, 13.1], f"NicoManga URL 校准失败: {nico_nums}"

            # 2. 孤立跳空异常话号（160..164 + 211）自动标记 is_outlier=1 且不污染书架摘要
            m_kl = helper.add_manga({"romaji": "kl_test", "url": "https://klmanga.bond/manga-raw/sample/"})
            base_caps = [
                {"title": f"第{n}話", "url": f"https://klmanga.bond/manga-raw/sample/chapter-{n}/"}
                for n in range(160, 165)
            ]
            helper.save_chapters(m_kl, base_caps, "klmanga")
            helper.save_chapters(m_kl, base_caps + [
                {"title": "第211話", "url": "https://klmanga.bond/manga-raw/sample/chapter-211/"},
            ], "klmanga")
            models = helper.get_chapter_models(m_kl)
            by_num = {c.number: c for c in models}
            assert by_num[211.0].is_outlier == 1
            assert by_num[164.0].is_outlier == 0
            summary = helper.repos.chapters.summarize_manga(m_kl)
            assert summary.latest_number == 164.0, f"异常话号不应污染书架最新话: {summary}"

            # 3. 删除并屏蔽后，即使源站域名漂移（klmanga.net）也不再重新爬回
            assert helper.ignore_and_delete_chapter(m_kl, by_num[211.0].id) is True
            report = helper.save_chapters(m_kl, base_caps + [
                {"title": "第211話", "url": "https://klmanga.net/manga-raw/sample/chapter-211/"},
            ], "klmanga")
            assert report.skipped >= 1
            assert 211.0 not in {c.number for c in helper.get_chapter_models(m_kl)}

            # 4. 边界不误杀：章节数不足 5、稀疏跳号、或顶部已形成 >=3 话连续集群均不判异常
            assert detect_outlier_chapter_ids([(1, 1.0, "klmanga"), (2, 2.0, "klmanga"), (3, 3.0, "klmanga"), (4, 200.0, "klmanga")]) == set()
            assert detect_outlier_chapter_ids([(i, float(n), "klmanga") for i, n in enumerate((10, 30, 50, 70, 95), 1)]) == set()
            assert detect_outlier_chapter_ids([(i, float(n), "klmanga") for i, n in enumerate((160, 161, 162, 163, 164, 211, 212, 213), 1)]) == set()
            # 正常连载追近到 20 话内自动解除异常
            assert detect_outlier_chapter_ids([(i, float(n), "klmanga") for i, n in enumerate((192, 193, 194, 195, 211), 1)]) == set()
        finally:
            helper._database.close_all()


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    for test in tests:
        started = time.perf_counter()
        try:
            test()
            print(f"  [PASS] {test.__name__}  ({(time.perf_counter() - started) * 1000:.0f} ms)")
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
