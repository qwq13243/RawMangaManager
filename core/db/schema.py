"""表结构与版本化迁移。

旧实现的问题（本次重构要解决的）：
- 只有 `CREATE TABLE IF NOT EXISTS` + 一堆共用一个 try/except 的 ALTER，
  第一条失败后面永久不执行，且 PRAGMA user_version 一直是 0（没有迁移概念）；
- `is_downloaded/is_translated` 与磁盘脱钩：实测 41 行"已下载但路径为空"、
  205 行有路径的里 196 行目录已不存在。

现在：每个版本一个迁移步骤，逐条判断列是否存在，失败即抛出（不再半迁移），
迁移前自动 VACUUM INTO 备份，并把媒体状态按磁盘真相回填。
"""
from __future__ import annotations

import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List

from .connection import Database

SCHEMA_VERSION = 5

_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif', '.tif', '.tiff')
_ILLEGAL = re.compile(r'[\\/:*?"<>|]')
_TRANS_PREFIX = "Trans_"


def safe_dir_name(name: str) -> str:
    """与 fast_scrapers.clean_filename 等价的目录名清洗（后续会统一到 core/fs）。"""
    text = str(name or "")
    text = re.sub(r'[\\/:*?"<>|]', '_', text).strip('. ')
    return text or "Unnamed_Folder"


def _count_images(directory: str) -> tuple:
    """返回 (生肉图数, 翻译图数)。Trans_ 开头的一级子目录整体算作翻译图。"""
    if not directory or not os.path.isdir(directory):
        return 0, 0
    actual = trans = 0
    for root, dirs, files in os.walk(directory):
        if os.path.basename(root).startswith(_TRANS_PREFIX):
            trans += sum(1 for f in files if f.lower().endswith(_IMAGE_EXTS))
            dirs[:] = []
            continue
        actual += sum(1 for f in files if f.lower().endswith(_IMAGE_EXTS))
    return actual, trans


@dataclass
class MigrationReport:
    from_version: int = 0
    to_version: int = 0
    applied: List[str] = field(default_factory=list)
    backup_path: str = ""
    repaired: Dict[str, int] = field(default_factory=dict)

    def summary(self) -> str:
        parts = [f"schema v{self.from_version} -> v{self.to_version}"]
        if self.backup_path:
            parts.append(f"备份: {os.path.basename(self.backup_path)}")
        if self.repaired:
            parts.append("修复: " + ", ".join(f"{k}={v}" for k, v in self.repaired.items()))
        return " | ".join(parts)


@dataclass(frozen=True)
class Migration:
    version: int
    description: str
    apply: Callable[[Database, MigrationReport], None]


# ---------------------------------------------------------------- 工具

def column_names(db: Database, table: str) -> set:
    try:
        return {row["name"] for row in db.query(f"PRAGMA table_info({table})")}
    except sqlite3.DatabaseError:
        return set()


def table_exists(db: Database, table: str) -> bool:
    row = db.query_one("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,))
    return row is not None


def _add_column_if_missing(db: Database, table: str, column: str, ddl: str) -> bool:
    """加列；已存在返回 False（取代过去"一个 try 包住多条 ALTER"的写法）。"""
    if column in column_names(db, table):
        return False
    db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
    return True


# ---------------------------------------------------------------- v0 基础结构

def _migrate_0_create_tables(db: Database, report: MigrationReport) -> None:
    with db.transaction() as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS settings (
                            key TEXT PRIMARY KEY, value TEXT)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS manga (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            title_zh TEXT, title_jp TEXT, title_romaji TEXT,
                            cover_path TEXT, folder_name TEXT, source_url TEXT,
                            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)''')
        cursor.execute('''CREATE TABLE IF NOT EXISTS chapters (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            manga_id INTEGER,
                            chapter_num REAL,
                            chapter_str TEXT,
                            title_original TEXT,
                            url TEXT,
                            dl_url TEXT,
                            source_site TEXT,
                            is_downloaded INTEGER DEFAULT 0,
                            local_path TEXT,
                            UNIQUE(manga_id, chapter_str))''')
    # 历史增量列（逐列判断，不再共用 try/except）
    for table, column, ddl in (
        ("chapters", "is_translated", "INTEGER DEFAULT 0"),
        ("chapters", "read_status", "INTEGER DEFAULT 0"),
        ("chapters", "last_read_page", "INTEGER DEFAULT 0"),
        ("manga", "is_following", "INTEGER DEFAULT 1"),
        ("manga", "sort_order", "INTEGER DEFAULT 0"),
        ("manga", "glossary", "TEXT DEFAULT ''"),
    ):
        if _add_column_if_missing(db, table, column, ddl):
            report.repaired[f"added_column.{table}.{column}"] = 1


# ---------------------------------------------------------------- v1 页数 + 索引 + 数据修复

def _migrate_1_page_counts(db: Database, report: MigrationReport) -> None:
    for column in ("page_total", "page_downloaded", "page_translated"):
        if _add_column_if_missing(db, "chapters", column, "INTEGER DEFAULT 0"):
            report.repaired[f"added_column.chapters.{column}"] = 1

    with db.transaction() as cursor:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_chapters_manga_num "
                       "ON chapters(manga_id, chapter_num DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_manga_sort "
                       "ON manga(sort_order, id DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_manga_source_url "
                       "ON manga(source_url)")

    _repair_media_state(db, report)


def _repair_media_state(db: Database, report: MigrationReport) -> None:
    """按磁盘真相回填媒体状态。

    规则与界面 load_chapters 保持一致：
    - 章节目录不存在 → 清空 local_path，is_downloaded/is_translated/页数归零；
    - 目录存在 → 页数按实际图片数回填，local_path 指向真实目录，
      is_translated 仅在"翻译图数 >= 生肉图数"时为 1。
    """
    base_dir = ""
    row = db.query_one("SELECT value FROM settings WHERE key='base_dir'")
    if row is not None:
        base_dir = str(row["value"] or "")

    folders: Dict[int, str] = {}
    for manga in db.query("SELECT id, folder_name, title_romaji FROM manga"):
        folders[int(manga["id"])] = str(manga["folder_name"] or manga["title_romaji"] or "")

    stats = {
        "checked": 0,
        "path_cleared": 0,
        "downloaded_fixed": 0,
        "translated_fixed": 0,
        "pages_filled": 0,
        "path_filled": 0,
    }
    updates = []
    chapters = db.query(
        "SELECT id, manga_id, title_original, local_path, is_downloaded, is_translated, "
        "page_total, page_downloaded, page_translated FROM chapters")
    for chapter in chapters:
        stats["checked"] += 1
        stored_path = str(chapter["local_path"] or "")
        stored_exists = bool(stored_path) and os.path.isdir(stored_path)

        if stored_exists:
            chapter_dir = stored_path
        else:
            folder = folders.get(int(chapter["manga_id"]), "")
            name = safe_dir_name(chapter["title_original"])
            candidate = os.path.join(base_dir, folder, name, name) if (base_dir and folder) else ""
            legacy_candidate = os.path.join(base_dir, folder, name) if (base_dir and folder) else ""
            if candidate and os.path.isdir(candidate):
                chapter_dir = candidate
            elif legacy_candidate and os.path.isdir(legacy_candidate):
                chapter_dir = legacy_candidate
            else:
                chapter_dir = ""

        if not chapter_dir:
            new = (0, 0, "", 0, 0, 0)
            if stored_path:
                stats["path_cleared"] += 1
            if int(chapter["is_downloaded"] or 0) or int(chapter["is_translated"] or 0):
                stats["downloaded_fixed"] += 1
            if int(chapter["page_downloaded"] or 0):
                stats["pages_filled"] += 1
        else:
            actual, trans = _count_images(chapter_dir)
            new_downloaded = 1 if actual > 0 else 0
            new_translated = 1 if (trans > 0 and trans >= actual) else 0
            if int(chapter["is_downloaded"] or 0) != new_downloaded:
                stats["downloaded_fixed"] += 1
            if int(chapter["is_translated"] or 0) != new_translated:
                stats["translated_fixed"] += 1
            if int(chapter["page_downloaded"] or 0) != actual or int(chapter["page_translated"] or 0) != trans:
                stats["pages_filled"] += 1
            if stored_path != chapter_dir and not stored_exists:
                stats["path_filled"] += 1
            new = (new_downloaded, new_translated, chapter_dir, actual, trans, int(chapter["page_total"] or 0))

        if new[0] != int(chapter["is_downloaded"] or 0) or \
           new[1] != int(chapter["is_translated"] or 0) or \
           new[2] != (chapter["local_path"] or "") or \
           new[3] != int(chapter["page_downloaded"] or 0) or \
           new[4] != int(chapter["page_translated"] or 0) or \
           new[5] != int(chapter["page_total"] or 0):
            updates.append((new[0], new[1], new[2] or None, new[3], new[4], new[5], int(chapter["id"])))

    if updates:
        with db.transaction() as cursor:
            cursor.executemany(
                "UPDATE chapters SET is_downloaded=?, is_translated=?, local_path=?, "
                "page_downloaded=?, page_translated=?, page_total=? WHERE id=?", updates)

    report.repaired.update(stats)


def _migrate_2_last_read_page(db: Database, report: MigrationReport) -> None:
    if _add_column_if_missing(db, "chapters", "last_read_page", "INTEGER DEFAULT 0"):
        report.repaired["added_column.chapters.last_read_page"] = 1


def _migrate_3_ux_and_timestamps(db: Database, report: MigrationReport) -> None:
    for table, column, ddl in (
        ("manga", "last_updated_at", "TEXT DEFAULT ''"),
        ("manga", "last_read_chapter_id", "INTEGER DEFAULT 0"),
        ("manga", "last_read_at", "TEXT DEFAULT ''"),
        ("chapters", "published_at", "TEXT DEFAULT ''"),
        ("chapters", "updated_at", "TEXT DEFAULT ''"),
    ):
        if _add_column_if_missing(db, table, column, ddl):
            report.repaired[f"added_column.{table}.{column}"] = 1
    with db.transaction() as cursor:
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_manga_last_read ON manga(last_read_at DESC)")
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_manga_last_updated ON manga(last_updated_at DESC)")


def _migrate_4_identity(db, report):
    _add_column_if_missing(db, "chapters", "release_key", "TEXT DEFAULT NULL")
    _add_column_if_missing(db, "chapters", "raw_title", "TEXT DEFAULT ''")
    _add_column_if_missing(db, "chapters", "new_release", "INTEGER DEFAULT 0")
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS rmm_release ON chapters(manga_id, release_key) WHERE release_key IS NOT NULL")
    db.execute("UPDATE settings SET value='0' WHERE key='saber_auto_glossary'")


def _migrate_5_chapter_hygiene(db: Database, report: MigrationReport) -> None:
    """异常跳空话号标记 + 用户主动屏蔽的异常章节表。"""
    from .parsing import detect_outlier_chapter_ids

    if _add_column_if_missing(db, "chapters", "is_outlier", "INTEGER DEFAULT 0"):
        report.repaired["added_column.chapters.is_outlier"] = 1
    with db.transaction() as cursor:
        cursor.execute(
            """CREATE TABLE IF NOT EXISTS ignored_chapters (
                   manga_id INTEGER NOT NULL,
                   release_key TEXT NOT NULL,
                   url TEXT DEFAULT '',
                   chapter_str TEXT DEFAULT '',
                   title_original TEXT DEFAULT '',
                   ignored_at TEXT DEFAULT CURRENT_TIMESTAMP,
                   PRIMARY KEY (manga_id, release_key)
               )"""
        )
        by_manga: Dict[int, list] = {}
        for row in cursor.execute("SELECT id, manga_id, chapter_num, source_site FROM chapters"):
            by_manga.setdefault(int(row["manga_id"]), []).append(
                (int(row["id"]), row["chapter_num"], row["source_site"] or "")
            )
        outlier_ids = []
        for rows in by_manga.values():
            outlier_ids.extend(detect_outlier_chapter_ids(rows))
        cursor.execute("UPDATE chapters SET is_outlier=0 WHERE COALESCE(is_outlier, 0) <> 0")
        if outlier_ids:
            cursor.executemany("UPDATE chapters SET is_outlier=1 WHERE id=?", [(cid,) for cid in outlier_ids])
            report.repaired["marked_outlier_chapters"] = len(outlier_ids)


MIGRATIONS: List[Migration] = [
    Migration(0, "基础表结构（settings / manga / chapters 及历史增量列）", _migrate_0_create_tables),
    Migration(1, "章节页数字段 + 查询索引 + 按磁盘真相修复媒体状态", _migrate_1_page_counts),
    Migration(2, "章节断点阅读页码字段 last_read_page", _migrate_2_last_read_page),
    Migration(3, "章节更新时间与作品最近阅读记录", _migrate_3_ux_and_timestamps),
    Migration(4, "稳定发布标识与订阅基线", _migrate_4_identity),
    Migration(5, "异常话号标记与章节屏蔽表", _migrate_5_chapter_hygiene),
]


# ---------------------------------------------------------------- 迁移执行

def _ensure_bookkeeping(db: Database) -> None:
    with db.transaction() as cursor:
        cursor.execute('''CREATE TABLE IF NOT EXISTS schema_migrations (
                            version INTEGER PRIMARY KEY,
                            description TEXT,
                            applied_at TEXT DEFAULT CURRENT_TIMESTAMP)''')


def current_version(db: Database) -> int:
    row = db.query_one("PRAGMA user_version")
    return int(row[0]) if row else 0


def pending_migrations(db: Database) -> List[Migration]:
    """当前库还需要跑哪些迁移。

    - user_version=0：全新库与"有表但没有版本号"的老库都要从 v0 开始（v0 自身幂等）；
    - user_version>0：只跑更高版本；
    - 版本比程序支持的还新：直接拒绝，避免旧程序写坏新库。
    """
    current = current_version(db)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"数据库 schema 版本 v{current} 高于本程序支持的 v{SCHEMA_VERSION}，"
            f"请使用更新的程序版本（数据库：{db.db_path}）")
    if current == 0:
        return [m for m in MIGRATIONS if m.version <= SCHEMA_VERSION]
    return [m for m in MIGRATIONS if current < m.version <= SCHEMA_VERSION]


def migrate(db: Database, *, backup: bool = True) -> MigrationReport:
    """按 user_version 递进执行迁移；每步独立事务，失败即抛出。"""
    report = MigrationReport(from_version=current_version(db))
    pending = pending_migrations(db)

    has_data = table_exists(db, "settings") and bool(db.query_one("SELECT 1 FROM settings LIMIT 1"))
    if table_exists(db, "manga"):
        has_data = has_data or bool(db.query_one("SELECT 1 FROM manga LIMIT 1"))
    if table_exists(db, "chapters"):
        has_data = has_data or bool(db.query_one("SELECT 1 FROM chapters LIMIT 1"))
    if pending and backup and has_data:
        try:
            report.backup_path = db.backup("pre-migrate-v%d" % (pending[0].version,))
        except sqlite3.Error as error:
            raise RuntimeError("无法备份现有书库，已停止数据库迁移") from error

    _ensure_bookkeeping(db)
    for migration in sorted(pending, key=lambda m: m.version):
        with db.transaction(immediate=True):
            migration.apply(db, report)
            db.execute("INSERT OR REPLACE INTO schema_migrations (version, description, applied_at) "
                       "VALUES (?, ?, ?)", (migration.version, migration.description, time.strftime("%Y-%m-%d %H:%M:%S")))
            report.applied.append(f"v{migration.version}: {migration.description}")
            db.connection().execute("PRAGMA user_version = %d" % int(max(migration.version, 0)))
    row = db.query_one("PRAGMA user_version")
    report.to_version = int(row[0]) if row else 0
    return report
