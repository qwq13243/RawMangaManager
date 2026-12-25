"""Local-only integration checks. Run with python tests/test_originals_v23.py."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bs4 import BeautifulSoup
from PIL import Image
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox
from PySide6.QtTest import QTest

from core.database import DBHelper, set_db, reset_db
from core.sources import registry
from core.sources.integrity import repair_split, resume_ok, split_paths, scan_library
from core.sources.originals import volume_rows
from core.utils import split_image_in_place
from app.services.media import import_volume, overlay
from app.services.tasks import build_tasks, TaskKind
from ui.release_review import pending_releases

APP = QApplication.instance() or QApplication([])
BASE = "https://comic.naver.com"
POST = "https://manga-zip.is/post/123/"
HTML = '<a href="https://a.example/F_v1-4.rar">A</a><a href="https://b.example/F_vol01-04.zip">B</a>'


def jpg(w=30, h=40):
    out = BytesIO()
    Image.new("RGB", (w, h), "beige").save(out, "JPEG")
    return out.getvalue()


def volumes():
    return volume_rows(BeautifulSoup(HTML, "html.parser"), POST, "mangazip")


class V23(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.lib = Path(self.tmp.name)
        self.db = DBHelper(str(self.lib / "fixture.db"))
        set_db(self.db)
        self.db.set_setting("base_dir", str(self.lib))
        self.db.set_setting("remote_domains_auto_sync", "0")
        # These historical fixtures use the original response format, independent of live rules.
        from core.sources.online_rules import DEFAULTS
        for key in ("naverko", "rawdevart"):
            saved = patch.object(registry.get(key).scraper, "rules", DEFAULTS[key])
            saved.start()
            self.addCleanup(saved.stop)

    def tearDown(self):
        QTest.qWait(10)
        reset_db()
        self.tmp.cleanup()

    def test_identity_and_review(self):
        m = self.db.add_manga(dict(zh="Fixture", folder="Fixture"))
        rows = [dict(title=t, url=f"https://example.org/{i}") for i, t in enumerate(
            ["第1話 前編", "第1話 後編", "番外", "序章", "第1巻"])]
        self.assertEqual(self.db.save_chapters(m, rows, "fixture").inserted, 5)
        self.assertFalse(pending_releases(self.db))
        self.assertEqual(self.db.save_chapters(m, rows[::-1], "fixture").unchanged, 5)
        late = dict(title="番外", url="https://example.org/late")
        self.db.save_chapters(m, [late], "fixture")
        self.db.save_chapters(m, [late] + rows, "fixture")
        self.assertEqual(len(pending_releases(self.db)), 1)
        self.assertEqual(len(self.db.get_chapter_models(m)), 6)

        # 已有下载水位线的老库追更漫画：即使 new_release=0，高于水位线的未下载章节与已下载待翻章节也应出现在追更清单中
        m2 = self.db.add_manga(dict(zh="LegacyBook", folder="LegacyBook"))
        self.db.save_chapters(m2, [
            dict(title="第1話", url="https://example.org/l1"),
            dict(title="第2話", url="https://example.org/l2"),
        ], "klmanga")
        ch_dir = self.lib / "LegacyBook" / "第1話" / "第1話"
        ch_dir.mkdir(parents=True)
        (ch_dir / "001.jpg").write_bytes(jpg())
        tr_dir = self.lib / "LegacyBook" / "第1話" / "Trans_第1話"
        tr_dir.mkdir(parents=True)
        (tr_dir / "001.jpg").write_bytes(jpg())
        caps = sorted(self.db.get_chapter_models(m2), key=lambda c: c.number)
        self.db.repos.chapters.set_media_state(
            caps[0].id, local_path=str(ch_dir), downloaded=1, total=1,
            downloaded_pages=1, translated=1, translated_pages=1,
        )
        items = [r for r in pending_releases(self.db) if r["mid"] == m2]
        self.assertEqual([(r["id"], r["stage"]) for r in items], [(caps[1].id, "download")])

        # 下载第 2 话但尚未机翻时，追更清单应将其列为待机翻
        ch2_dir = self.lib / "LegacyBook" / "第2話" / "第2話"
        ch2_dir.mkdir(parents=True)
        (ch2_dir / "001.jpg").write_bytes(jpg())
        self.db.repos.chapters.set_media_state(
            caps[1].id, local_path=str(ch2_dir), downloaded=1, total=1,
            downloaded_pages=1, translated=0, translated_pages=0,
        )
        items2 = [r for r in pending_releases(self.db) if r["mid"] == m2]
        self.assertEqual([(r["id"], r["stage"]) for r in items2], [(caps[1].id, "translate")])

        mid = self.db.add_manga(dict(zh="Fixture", folder="Fixture"))
        self.assertNotEqual(self.db.get_manga_detail(mid).folder, "Fixture")

    def test_paging(self):
        n = registry.get("naverko").scraper
        data = [dict(titleId=42, pageInfo=dict(page=i, totalPages=2), articleList=[
            dict(no=i, subtitle="中", charge=False), dict(no=9, charge=True), dict(no=8, thumbnailLock=True)])
                for i in (1, 2)]
        url = BASE + "/bestChallenge/list?titleId=42"
        with patch.object(n, "get", side_effect=data):
            rows = n.directory(url)
            self.assertEqual(len(rows), 2)
            self.assertIn("/bestChallenge/detail?", rows[1]["url"])
        with patch.object(n, "get", side_effect=data):
            self.assertEqual(len(n.directory(url, recent=True)), 1)
        with self.assertRaises(InterruptedError):
            n.directory(url, cancelled=lambda: True)
        with patch.object(n, "get", return_value=data[1]), self.assertRaises(ValueError):
            n.directory(url)

    def test_weekday(self):
        n = registry.get("naverko").scraper
        with patch.object(n, "get", return_value=dict(titleList=[
                dict(titleName="B", titleId=1), dict(titleName="A", titleId=2, up=True),
                dict(titleName="hidden", titleId=3, adult=True)])):
            self.assertEqual([x["title"] for x in n.search("", "weekday")], ["A", "B"])

    def test_serial_images(self):
        a = registry.get("naverko")
        with patch.object(a.scraper, "pages", return_value=["https://image-comic.pstatic.net/a"]), \
                patch("core.sources.download.fetch_bytes", return_value=(jpg(90, 1080), "")) as fetch:
            args = dict(manga_save_path=str(self.lib), chapter_title="Sample",
                        chapter_url=BASE + "/webtoon/detail?titleId=1&no=2")
            result = a.download_chapter_result(**args)
            self.assertTrue(result.ok, result)
            self.assertTrue(resume_ok(result.dir / "001.jpg"))
            self.assertTrue(a.download_chapter_result(**args).ok)
            self.assertEqual(fetch.call_count, 1)
            (result.dir / "001.jpg").write_bytes(b"bad")
            self.assertTrue(a.download_chapter_result(**args).ok)
            self.assertEqual(fetch.call_count, 2)

    def test_japanese(self):
        a = registry.get("rawdevart").scraper
        data = dict(detail={}, chapters=[dict(chapter_number=i) for i in ("2.0", "2", "1.5")])
        with patch.object(a, "get", return_value=data):
            rows = a.get_chapters(a.base_url + "/g/ne42")
            self.assertEqual([r["title"] for r in rows], ["第2話", "第1.5話"])
        with patch.object(a, "get", return_value={"chapter_detail": {
                "server": "https://img.rawuwu.net", "chapter_content": '<img data-src="/x.jpg">'} }):
            self.assertEqual(a.pages(rows[0]["url"]), ["https://img.rawuwu.net/x.jpg"])

    def test_volume_and_mirrors(self):
        rows = volumes()
        self.assertEqual(len(rows), 1)
        self.assertEqual(len(json.loads(rows[0]["dl_url"])), 2)
        m = self.db.add_manga(dict(zh="Fixture", folder="Fixture", url=POST))
        self.db.save_chapters(m, rows, "mangazip")
        self.assertFalse(build_tasks(self.db.get_chapter_models(m), TaskKind.DOWNLOAD))

    def test_atomic_import(self):
        path = self.lib / "Book.cbz"
        with ZipFile(path, "w") as z:
            z.writestr("10.jpg", jpg(10))
            z.writestr("2.jpg", jpg(2))
            z.writestr("text.txt", b"x")
        root, count = import_volume(path, self.lib, "F", 1)
        self.assertEqual(count, 2)
        with Image.open(Path(root) / "00001.jpg") as im:
            self.assertEqual(im.width, 2)
        with self.assertRaises(FileExistsError):
            import_volume(path, self.lib, "F", 1)
        with self.assertRaises(InterruptedError):
            import_volume(path, self.lib, "F", 2, lambda: True)
        with ZipFile(path, "w") as z:
            z.writestr("01.jpg", b"bad")
        with self.assertRaises(OSError):
            import_volume(path, self.lib, "F", 2)
        self.assertFalse((self.lib / "F/volume-2").exists())

    def test_split_recovery(self):
        p = self.lib / "001.jpg"
        p.write_bytes(jpg(100, 600))
        self.assertTrue(split_image_in_place(p, ratio=1.5))
        parts = split_paths(p)
        self.assertEqual(len(parts), 4)
        parts[0].unlink()
        parts[3].write_bytes(b"bad")
        self.assertFalse(resume_ok(p))
        repair_split(p, 1)
        self.assertTrue(resume_ok(p))

    def test_bulk_matching(self):
        from ui.volume_dialog import match_volumes
        from types import SimpleNamespace
        chapters = [SimpleNamespace(id=i, title=t, local_path="", downloaded_flag=0)
                    for i, t in enumerate(("第1-4巻", "第5巻", "第6巻"), 1)]
        paths = ["Book_v01-04.zip", "Book_v05.zip", "Other_v05.cbz", "Book_v06.rar", "Other.zip"]
        self.assertEqual(match_volumes(chapters, paths), [(1, paths[0]), (3, paths[3])])

    def test_cache_ownership(self):
        from app.services.chapter_cache import remove_chapter_cache
        m = self.db.add_manga(dict(zh="Fixture", folder="Fixture"))
        self.db.save_chapters(m, [dict(title="Ch.1", url="https://example.org/1"),
                                  dict(title="Ch.2", url="https://example.org/2")], "fixture")
        d = self.lib / "Fixture/Vol"
        d.mkdir(parents=True)
        (d / "001.jpg").write_bytes(jpg())
        a, b = self.db.get_chapter_models(m)
        for x in (a, b):
            self.db.repos.chapters.set_media_state(x.id, local_path=str(d), downloaded=1)
        with self.assertRaises(ValueError):
            remove_chapter_cache(m, a.id)
        self.db.repos.chapters.set_media_state(b.id, local_path="", downloaded=0)
        remove_chapter_cache(m, a.id)
        self.assertFalse(d.exists())
        self.assertEqual(len(list((self.lib / ".rmm-trash").glob("*/0/001.jpg"))), 1)

    def test_overlay(self):
        raw = [f"R/{i}.jpg" for i in range(6)]
        self.assertEqual(overlay(raw, ["T/0.jpg", "T/2.jpg"], self.lib),
                         ["T/0.jpg", raw[1], "T/2.jpg", *raw[3:]])

    def test_add_import_and_read(self):
        from ui.add_manga_dialog import AddMangaDialog
        from ui.dialogs import DetailDialog
        add = AddMangaDialog()
        add.input_keyword.setText(POST)
        add.do_search()
        add.edit_romaji.setText("Fixture")
        add.selected_chapters = volumes()
        add.confirm_add()
        self.assertTrue(add.result(), add.lbl_status.text())
        mid = add.new_manga_id
        cap = self.db.get_chapter_models(mid)[0]
        path = self.lib / "fixture.zip"
        with ZipFile(path, "w") as z:
            z.writestr("1.jpg", jpg())
            z.writestr("2.jpg", jpg())
        # PySide6 on Windows can crash when a MagicMock replaces a QObject method.
        with patch.object(DetailDialog, "fetch_cover_from_source", lambda *a, **kw: None), \
                patch.object(QFileDialog, "getOpenFileName", return_value=(str(path), "")), \
                patch.object(QMessageBox, "warning") as warning:
            d = DetailDialog(mid)
            d.show()
            QTest.qWait(50)
            self.assertTrue(d.volume_mode)
            d._import_for(cap.id)
            for _ in range(180):
                QTest.qWait(20)
                if d.btn_import.isEnabled():
                    break
            self.assertFalse(warning.called, warning.call_args)
            self.assertEqual(self.db.get_chapter_by_id(cap.id).page_downloaded, 2)
            d.resume_reading(cap.id)
            QTest.qWait(90)
            self.assertEqual(len(d.reader.images), 2)
            self.assertFalse(scan_library(self.db, lambda: False))
            d.reader.close()
            d.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
