"""Local-only regressions for search, daily policy and failed promotion."""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from core.sources.ranges import span
from tools.patrol_cases import CASES, select
from tools.patrol_all import ZONE, eligible, evaluate, warnings, read, write
from tools import source_repair as repair


class Tests(unittest.TestCase):
    def test_numbers(self):
        rows = [{"title": t} for t in ("第70.5話", "第1話", "番外2026", "Chapter 42")]
        self.assertEqual(span(rows), "1–70.5 话")
        self.assertEqual(span([{"title": "Ch.194 · 188화"}]), "188 话")
        self.assertEqual(span([{"title": "第01-81巻"}], True), "1–81 卷")
        self.assertIn("未知", span([{"title": "2026年休刊公告"}]))

    def test_rank(self):
        target = CASES["thirteendl"][0][1]
        bad = [{"url": "https://example.com/dl/novel/"}]
        with self.assertRaises(ValueError):
            select(bad, target)
        self.assertEqual(select(bad * 4 + [{"url": "https://example.com" + target}], target)[0], 5)

    def test_policy(self):
        start = datetime(2026, 12, 25, 10, tzinfo=ZONE)
        days = [dict(day=(start + timedelta(days=i)).date().isoformat()) for i in range(7)]
        self.assertFalse(eligible(days, start + timedelta(days=6)))
        self.assertFalse(eligible(days[:6] * 3, start + timedelta(days=12)))
        self.assertTrue(eligible(days, start + timedelta(days=7)))
        self.assertEqual(evaluate("klmanga", lambda i: dict(ok=i == 1), [], start)["state"], "watch")
        self.assertEqual(evaluate("rawdevart", lambda i: dict(ok=False), [], start)["state"], "failed")
        last = {"cases": {"rawdevart": {"attempts": [dict(ok=True, highest=90, rows=90)]}}}
        self.assertIn("最大编号倒退", warnings("rawdevart", dict(highest=70, rows=70), [last], start))

    def test_scope(self):
        original = b"class Naver:\n def pages(self):return 1"
        changed = original.replace(b"1", b"2")
        repair.validate("naverko", "core/sources/originals.py", original, changed)
        with self.assertRaises(ValueError):
            repair.validate("rawdevart", "core/sources/originals.py", original, changed)
        with self.assertRaises(ValueError):
            repair.validate("naverko", "core/sources/originals.py", original, changed + b"\nx=2")

    def test_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            log = root / "repairs"
            record = dict(id="1234", file="domains.json", base="abc")
            folder = log / "1234"
            folder.mkdir(parents=True)
            (folder / "before").write_bytes(b"old")
            (folder / "after").write_bytes(b"new")
            path = root / "domains.json"
            path.write_bytes(b"user")
            write(log / "pending.json", record)
            with patch.multiple(repair, ROOT=root, LOG=log), patch.object(repair, "git", return_value=b"abc"):
                with self.assertRaises(ValueError):
                    repair.rollback(record)
                self.assertEqual(path.read_bytes(), b"user")
                path.write_bytes(b"new")
                repair.rollback(record)
                self.assertEqual(path.read_bytes(), b"old")
                self.assertEqual(read(log / "last.json")["status"], "已回滚")
                self.assertFalse((log / "pending.json").exists())

    def test_failed_live_recheck_restores_file(self):
        import subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            path = root / "core/sources/originals.py"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"class Naver:\n def pages(self):return 1\n")
            before = path.read_bytes()
            candidate = root / "candidate" / "core/sources/originals.py"
            candidate.parent.mkdir(parents=True)
            candidate.write_bytes(before.replace(b"1", b"2"))
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            with patch.multiple(repair, ROOT=root, LOG=root / "log", CANDIDATE=root / "candidate"):
                repair.git("add", "core")
                repair.git("-c", "user.name=Test", "-c", "user.email=test@localhost", "commit", "-qm", "fixture")
                with patch.object(repair, "confirmed"), patch.object(repair, "gate", return_value={}), \
                        patch.object(repair, "run"), patch.object(repair, "live",
                            side_effect=[None, ValueError("post-check"), None, None]):
                    with self.assertRaisesRegex(ValueError, "post-check"):
                        repair.promote("naverko", "core/sources/originals.py", {})
                    self.assertEqual(path.read_bytes(), before)
                    repair.promote("naverko", "core/sources/originals.py", {})
                    self.assertEqual(path.read_bytes(), candidate.read_bytes())
                    repair.rollback(read(root / "log/last.json"))
                    self.assertEqual(path.read_bytes(), before)
                    repair.clean()

    def test_search_view(self):
        from core.database import DBHelper, set_db, reset_db
        from PySide6.QtWidgets import QApplication
        from PySide6.QtTest import QTest
        app = QApplication.instance() or QApplication([])
        with tempfile.TemporaryDirectory() as tmp:
            set_db(DBHelper(str(Path(tmp) / "db")))
            from ui.add_manga_dialog import AddMangaDialog
            from core.sources import registry
            dialog = AddMangaDialog()
            dialog.show()
            dialog._failures = []
            with patch.object(registry.get("rawdevart").scraper, "get_chapters",
                              lambda url: [{"title": "第1話"}, {"title": "第70話"}]):
                for key, title in (("rawdevart", "Book"), ("mangazip", "Book 第01-08巻")):
                    dialog.on_single_search_done(dict(type="search_item", source=key,
                                                      item=dict(title=title, url="https://example.org/")))
                    dialog.on_single_search_done(dict(type="search_done", source=key))
                for _ in range(80):
                    QTest.qWait(30)
                    if dialog.list_results.topLevelItem(0).text(2) == "1–70 话":
                        break
                self.assertEqual(dialog.list_results.topLevelItem(0).text(2), "1–70 话")
                self.assertEqual(dialog.list_results.topLevelItem(1).text(2), "1–8 卷")
            dialog.reject()
            app.processEvents()
            reset_db()


if __name__ == "__main__":
    unittest.main(verbosity=2)
