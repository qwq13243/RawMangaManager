"""仓储层：显式列清单 + 事务化写入。

这一层把"表怎么读写"从 DBHelper 里抽出来，供 DBHelper（兼容门面）与新代码共用。
所有写操作都在事务里完成；批量写（保存章节、排序、设置）用单个事务，不再逐条 commit。
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence

from .connection import Database
from .models import (CHAPTER_COLUMNS, CHAPTER_SELECT, MANGA_COLUMNS, MANGA_SELECT,
                     Chapter, ChapterView, chapter_from_row, manga_detail_view,
                     manga_list_view)
from .parsing import parse_chapter_label

_UNSET = object()

# 章节列表/详情沿用历史上按位置解包的顺序（含 chapter_num 放在最后，保持 index 9）
CHAPTER_LEGACY_SELECT = (
    "id, chapter_str, title_original, url, is_downloaded, local_path, "
    "source_site, is_translated, read_status, chapter_num"
)


@dataclass
class SaveReport:
    inserted: int = 0
    updated: int = 0
    unchanged: int = 0
    skipped: int = 0
    errors: List[str] = field(default_factory=list)

    def summary(self) -> str:
        return (f"新增 {self.inserted} / 更新 {self.updated} / 未变 {self.unchanged}"
                f" / 跳过 {self.skipped}" + (f" / 错误 {len(self.errors)}" if self.errors else ""))


class SettingsRepo:
    def __init__(self, db: Database):
        self.db = db

    def get(self, key: str, default: str = "") -> str:
        row = self.db.query_one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row is not None else default

    def get_many(self, keys: Iterable[str]) -> Dict[str, str]:
        keys = list(keys)
        if not keys:
            return {}
        placeholders = ",".join("?" * len(keys))
        rows = self.db.query(f"SELECT key, value FROM settings WHERE key IN ({placeholders})", tuple(keys))
        return {row["key"]: row["value"] for row in rows}

    def all(self) -> Dict[str, str]:
        return {row["key"]: row["value"] for row in self.db.query("SELECT key, value FROM settings")}

    def set(self, key: str, value) -> None:
        self.db.execute("REPLACE INTO settings (key, value) VALUES (?, ?)", (key, str(value)))

    def set_many(self, values: Dict[str, object]) -> None:
        if not values:
            return
        self.db.execute_many("REPLACE INTO settings (key, value) VALUES (?, ?)",
                             [(k, str(v)) for k, v in values.items()])

    def set_defaults(self, defaults: Dict[str, str]) -> None:
        if not defaults:
            return
        self.db.execute_many("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)",
                             list(defaults.items()))


class MangaRepo:
    def __init__(self, db: Database):
        self.db = db

    def list_all(self):
        rows = self.db.query("SELECT id, title_zh, title_jp, title_romaji, cover_path, "
                             "is_following, sort_order, glossary FROM manga "
                             "ORDER BY sort_order ASC, id DESC")
        return [manga_list_view(row) for row in rows]

    def list_models(self) -> List[sqlite3.Row]:
        rows = self.db.query(f"SELECT {MANGA_SELECT} FROM manga ORDER BY sort_order ASC, id DESC")
        return [manga_detail_view(row) for row in rows]

    def detail(self, manga_id: int):
        row = self.db.query_one(f"SELECT {MANGA_SELECT} FROM manga WHERE id=?", (int(manga_id),))
        return manga_detail_view(row)

    def id_following(self, manga_id: int) -> Optional[int]:
        row = self.db.query_one("SELECT is_following FROM manga WHERE id=?", (int(manga_id),))
        return None if row is None else int(row["is_following"] or 0)

    def add(self, *, title_zh: str, title_jp: str, title_romaji: str,
            cover_path: str, folder_name: str, source_url: str) -> int:
        with self.db.transaction() as cursor:
            cursor.execute(
                "INSERT INTO manga (title_zh, title_jp, title_romaji, cover_path, folder_name, source_url) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (title_zh, title_jp, title_romaji, cover_path, folder_name, source_url))
            return int(cursor.lastrowid)

    def update_info(self, manga_id: int, *, title_zh, title_jp, title_romaji, cover_path) -> None:
        self.db.execute(
            "UPDATE manga SET title_zh=?, title_jp=?, title_romaji=?, cover_path=? WHERE id=?",
            (title_zh, title_jp, title_romaji, cover_path, int(manga_id)))

    def update_cover(self, manga_id: int, cover_path: str) -> None:
        self.db.execute("UPDATE manga SET cover_path=? WHERE id=?", (cover_path, int(manga_id)))

    def update_source_url(self, manga_id: int, source_url: str) -> None:
        self.db.execute("UPDATE manga SET source_url=? WHERE id=?", (source_url, int(manga_id)))

    def update_folder_name(self, manga_id: int, folder_name: str) -> None:
        self.db.execute("UPDATE manga SET folder_name=? WHERE id=?", (folder_name, int(manga_id)))

    def set_following(self, manga_id: int, is_following: int) -> None:
        self.db.execute("UPDATE manga SET is_following=? WHERE id=?",
                        (1 if int(is_following) else 0, int(manga_id)))

    def set_glossary(self, manga_id: int, glossary: str) -> None:
        self.db.execute("UPDATE manga SET glossary=? WHERE id=?", (glossary or "", int(manga_id)))

    def set_order(self, manga_id: int, sort_order: int) -> None:
        self.db.execute("UPDATE manga SET sort_order=? WHERE id=?", (int(sort_order), int(manga_id)))

    def reorder(self, ordered_ids: Sequence[int]) -> None:
        """一次事务写入整张顺序表（旧实现是循环里逐条 commit）。"""
        self.db.execute_many("UPDATE manga SET sort_order=? WHERE id=?",
                             [(index, int(manga_id)) for index, manga_id in enumerate(ordered_ids)])

    def delete(self, manga_id: int) -> None:
        with self.db.transaction() as cursor:
            cursor.execute("DELETE FROM chapters WHERE manga_id=?", (int(manga_id),))
            cursor.execute("DELETE FROM manga WHERE id=?", (int(manga_id),))


class ChapterRepo:
    def __init__(self, db: Database):
        self.db = db
        self.settings = SettingsRepo(db)

    # ---------- 读 ----------

    def list_legacy(self, manga_id: int):
        """兼容旧调用：返回 ChapterView（可解包成旧的 10 元组顺序）。"""
        rows = self.db.query(
            f"SELECT {CHAPTER_SELECT} FROM chapters WHERE manga_id=? ORDER BY chapter_num DESC",
            (int(manga_id),))
        return [ChapterView(chapter_from_row(row)) for row in rows]

    def list_models(self, manga_id: int) -> List[Chapter]:
        rows = self.db.query(
            f"SELECT {CHAPTER_SELECT} FROM chapters WHERE manga_id=? ORDER BY chapter_num DESC",
            (int(manga_id),))
        return [chapter_from_row(row) for row in rows]

    def get_view(self, chapter_id: int) -> Optional[ChapterView]:
        row = self.db.query_one(f"SELECT {CHAPTER_SELECT} FROM chapters WHERE id=?", (int(chapter_id),))
        return None if row is None else ChapterView(chapter_from_row(row))

    def get_model(self, chapter_id: int) -> Optional[Chapter]:
        row = self.db.query_one(f"SELECT {CHAPTER_SELECT} FROM chapters WHERE id=?", (int(chapter_id),))
        return None if row is None else chapter_from_row(row)

    def latest_url(self, manga_id: int) -> str:
        row = self.db.query_one("SELECT url FROM chapters WHERE manga_id=? "
                                "ORDER BY chapter_num DESC LIMIT 1", (int(manga_id),))
        return str(row["url"] or "") if row is not None else ""

    def find_duplicate_numbers(self) -> List[tuple]:
        """同一本漫画里 chapter_num 相同但 chapter_str 不同的行（历史解析误判）。"""
        return self.db.query(
            "SELECT manga_id, chapter_num, COUNT(*) AS n FROM chapters "
            "GROUP BY manga_id, chapter_num HAVING n > 1 ORDER BY n DESC")

    # ---------- 写 ----------

    def upsert_many(self, manga_id: int, chapters_data, source_name: str,
                    url_normalizer=None) -> SaveReport:
        """批量写入章节列表（单事务）。沿用历史 upsert 语义：不覆盖已下载/已翻译状态。"""
        report = SaveReport()
        rows = []
        for cap in chapters_data:
            title = (cap.get("title") if isinstance(cap, dict) else None) or ""
            if not title:
                report.skipped += 1
                continue
            number, chapter_str, clean_title = parse_chapter_label(title)
            url = (cap.get("url") or "") if isinstance(cap, dict) else ""
            dl_url = (cap.get("dl_url") or "") if isinstance(cap, dict) else ""
            if url_normalizer is not None:
                url = url_normalizer(url)
                dl_url = url_normalizer(dl_url)
            rows.append((int(manga_id), number, chapter_str, clean_title, url, dl_url, source_name))

        if not rows:
            return report

        # 在读取章节前取得 SQLite 写锁，兼容没有唯一约束的旧库和多个程序实例。
        with self.db.transaction(immediate=True) as cursor:
            existing = {}
            columns = ("chapter_num", "title_original", "url", "dl_url", "source_site")
            for row in cursor.execute(
                "SELECT id, chapter_str, chapter_num, title_original, url, dl_url, source_site "
                "FROM chapters WHERE manga_id=?", (int(manga_id),)
            ):
                existing.setdefault(row["chapter_str"], []).append(
                    (row["id"], tuple(row[column] for column in columns)))
            for mid, number, chapter_str, title, url, dl_url, source in rows:
                values = (number, title, url, dl_url, source)
                previous = existing.get(chapter_str)
                if previous is None:
                    cursor.execute(
                        "INSERT INTO chapters (manga_id, chapter_str, chapter_num, title_original, "
                        "url, dl_url, source_site) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (mid, chapter_str, *values))
                    existing[chapter_str] = [(cursor.lastrowid, values)]
                    report.inserted += 1
                elif any(old != values for _, old in previous):
                    cursor.executemany(
                        "UPDATE chapters SET chapter_num=?, title_original=?, url=?, dl_url=?, source_site=? "
                        "WHERE id=?", [(*values, chapter_id) for chapter_id, old in previous if old != values])
                    existing[chapter_str] = [(chapter_id, values) for chapter_id, _ in previous]
                    report.updated += 1
                else:
                    report.unchanged += 1
        return report

    def set_media_state(self, chapter_id: int, *, local_path=_UNSET, downloaded=_UNSET,
                        translated=_UNSET, total=_UNSET, downloaded_pages=_UNSET,
                        translated_pages=_UNSET, count_from_disk: bool = False,
                        derive_flags: bool = False) -> None:
        """一次写全媒体状态（旧实现里 is_downloaded 与 local_path 是分两次写的）。

        count_from_disk=True：按目录里的实际图片数回填页数；
        derive_flags=True：只在调用方没显式给标志时，才由页数推导 is_downloaded /
        is_translated（避免"翻译完成"被重新判定成未翻译）。
        """
        if count_from_disk:
            directory = str(local_path) if (local_path is not _UNSET and local_path) else ""
            if not directory:
                row = self.db.query_one("SELECT local_path FROM chapters WHERE id=?", (int(chapter_id),))
                directory = str(row["local_path"] or "") if row is not None else ""
            from .schema import _count_images
            actual, trans = _count_images(directory)
            downloaded_pages = actual
            translated_pages = trans
            if derive_flags:
                if downloaded is _UNSET:
                    downloaded = 1 if actual > 0 else 0
                if translated is _UNSET:
                    translated = 1 if (trans > 0 and trans >= actual) else 0

        sets, params = [], []

        for column, value in (("local_path", local_path), ("is_downloaded", downloaded),
                              ("is_translated", translated), ("page_total", total),
                              ("page_downloaded", downloaded_pages),
                              ("page_translated", translated_pages)):
            if value is not _UNSET:
                sets.append(f"{column}=?")
                params.append(value)
        if not sets:
            return
        params.append(int(chapter_id))
        self.db.execute(f"UPDATE chapters SET {', '.join(sets)} WHERE id=?", tuple(params))

    def mark_downloaded(self, chapter_id: int, local_path: str) -> None:
        """下载成功后写入媒体状态（页数按磁盘实际数量回填）。"""
        self.set_media_state(chapter_id, local_path=local_path, downloaded=1,
                             total=0, count_from_disk=True, derive_flags=True)

    def mark_translated(self, chapter_id: int) -> None:
        """翻译完成后置 is_translated=1，并刷新页数（不改动 is_downloaded）。"""
        self.set_media_state(chapter_id, translated=1, count_from_disk=True)

    def set_read_status(self, chapter_id: int, status: int) -> None:
        self.db.execute("UPDATE chapters SET read_status=? WHERE id=?", (int(status), int(chapter_id)))

    def get_last_read_page(self, chapter_id: int) -> int:
        row = self.db.query_one("SELECT last_read_page FROM chapters WHERE id=?", (int(chapter_id),))
        if row is None:
            return 0
        try:
            return max(0, int(row["last_read_page"] or 0))
        except (TypeError, ValueError):
            return 0

    def set_last_read_page(self, chapter_id: int, page: int) -> None:
        self.db.execute("UPDATE chapters SET last_read_page=? WHERE id=?", (max(0, int(page)), int(chapter_id)))

    def delete(self, chapter_id: int) -> None:
        self.db.execute("DELETE FROM chapters WHERE id=?", (int(chapter_id),))

    def add_local(self, manga_id: int, chapter_str: str, title_original: str, local_path: str,
                  source_site: str = "local") -> int:
        from .schema import _count_images
        raw_count, _trans_count = _count_images(local_path)
        with self.db.transaction() as cursor:
            row = cursor.execute("SELECT COUNT(*), COALESCE(MIN(chapter_num), 0) FROM chapters "
                                 "WHERE manga_id=?", (int(manga_id),)).fetchone()
            count = int(row[0] or 0)
            min_num = float(row[1] or 0)
            number = 1.0 if count == 0 else (min_num - 0.001)
            cursor.execute(
                """INSERT INTO chapters
                   (manga_id, chapter_num, chapter_str, title_original, url, dl_url,
                    source_site, is_downloaded, local_path, page_total, page_downloaded)
                   VALUES (?, ?, ?, ?, '', '', ?, 1, ?, ?, ?)""",
                (int(manga_id), number, chapter_str, title_original, source_site,
                 local_path, int(raw_count), int(raw_count)))
            return int(cursor.lastrowid)

    def sync_media_state(self, manga_id: int, state_by_chapter: Dict[int, tuple]) -> int:
        """批量回写媒体状态（供 UI 扫描后一次提交）：{chapter_id: (dl, tr, path)}。"""
        rows = []
        for chapter_id, (is_dl, is_tr, local_path) in state_by_chapter.items():
            rows.append((int(is_dl), int(is_tr), local_path or None, int(chapter_id)))
        if not rows:
            return 0
        self.db.execute_many(
            "UPDATE chapters SET is_downloaded=?, is_translated=?, local_path=? WHERE id=?", rows)
        return len(rows)
