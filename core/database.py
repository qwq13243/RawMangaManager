"""数据层兼容门面。

旧版本的 DBHelper 把所有事情（建表、半迁移、连接、CRUD）揉在一个 387 行的类里，
并且：
- 数据库路径是相对路径（换个工作目录启动会新建空库）；
- 一个连接被多线程无锁读写（读方法完全没加锁）；
- 迁移靠"多条 ALTER 共用一个 try/except"；
- is_downloaded/is_translated 与磁盘真相脱钩。

现在这些职责搬到 `core.db` 包里（连接/迁移/模型/仓储），本文件只保留**同名同签名**
的兼容 API，供 UI 与 worker 继续使用，逐个方法转发到仓储层。新代码请直接用
`db.repos.chapters` / `db.repos.manga` / `db.repos.settings` 或 `core.db`。
"""
from __future__ import annotations

import logging
import re
import sqlite3
import urllib.parse

from core.db import (DB_NAME, Database, MigrationReport, Repositories, default_settings,
                     migrate)
from core.sources.domain import host_of

logger = logging.getLogger("manga.database")

__all__ = ["DB_NAME", "DBHelper", "db"]


class DBHelper:
    def __init__(self, db_name=None):
        # 兼容旧签名 DBHelper(db_name=DB_NAME)：传默认名等价于"使用默认路径"
        explicit = None if (db_name is None or str(db_name) == DB_NAME) else db_name
        self._database = Database(explicit)
        self.db_path = self._database.db_path
        self.repos = Repositories(self._database)
        self._nicomanga_urls_normalized = False
        self.last_save_report = None

        self.migration_report: MigrationReport = migrate(self._database)
        if self.migration_report.applied:
            logger.info("数据库迁移: %s", self.migration_report.summary())

        self.init_db()

    # ---------------- 兼容属性 ----------------

    @property
    def conn(self):
        """兼容旧代码里直接 `db.conn.cursor()`：拿到的是**当前线程**的连接。"""
        return self._database.conn

    @property
    def lock(self):
        return self._database.lock

    # ---------------- 初始化 ----------------

    def init_db(self):
        """旧方法名保留：写默认设置 + 一次性 nicomanga URL 归一化。"""
        self.repos.settings.set_defaults(default_settings())
        self._ensure_nicomanga_url_migration()

    # ---------------- 设置 ----------------

    def get_setting(self, key, default=""):
        return self.repos.settings.get(key, default)

    def set_setting(self, key, value):
        self.repos.settings.set(key, value)

    def set_settings(self, values: dict):
        """批量写设置（单事务），供设置页一次提交。"""
        self.repos.settings.set_many(values)

    # ---------------- nicomanga URL 归一化（历史逻辑原样保留） ----------------

    def _normalize_nicomanga_keyword(self, keyword):
        text = urllib.parse.unquote_plus(str(keyword or "")).strip()
        text = re.sub(r"[-_]+", " ", text)
        text = re.sub(r"^manga\s+", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s+", " ", text).strip()
        return text.upper()

    def _extract_nicomanga_keyword(self, url, fallback_title=""):
        raw = str(url or "").strip()
        fallback = str(fallback_title or "").strip()
        parsed = urllib.parse.urlparse(raw)
        if parsed.path.lower() == "/manga-list.html":
            keyword = urllib.parse.parse_qs(parsed.query).get("n", [""])[0]
            normalized = self._normalize_nicomanga_keyword(keyword)
            if re.fullmatch(r"MANGA\d+", normalized):
                return fallback
            return keyword or fallback

        path = parsed.path.strip("/")
        if not path:
            return fallback
        last_part = path.split("/")[-1]
        last_part = re.sub(r"\.html$", "", last_part, flags=re.IGNORECASE)
        if re.fullmatch(r"[0-9a-f]{6,}", last_part, re.IGNORECASE):
            parts = path.split("/")
            if len(parts) >= 2:
                last_part = parts[-2]
        last_part = re.sub(r"^manga[-_]?", "", last_part, flags=re.IGNORECASE)
        last_part = re.sub(r"^chapter[-_].*$", "", last_part, flags=re.IGNORECASE).strip("-_ ")
        normalized = self._normalize_nicomanga_keyword(last_part)
        if not last_part or re.fullmatch(r"\d+", last_part) or re.fullmatch(r"MANGA\d+", normalized):
            return fallback
        return last_part

    def normalize_manga_source_url(self, url, fallback_title=""):
        raw = str(url or "").strip()
        host = host_of(raw)
        if not re.fullmatch(r"nicomanga\.[a-z0-9-]+", host):
            return raw
        if re.fullmatch(r"/manga\d+/[^/]+\.html", urllib.parse.urlsplit(raw).path, re.I):
            return raw
        keyword = self._extract_nicomanga_keyword(raw, fallback_title=fallback_title)
        normalized = self._normalize_nicomanga_keyword(keyword)
        if not normalized:
            return raw
        return f"https://{host}/manga-list.html?n={urllib.parse.quote_plus(normalized)}"

    def normalize_chapter_source_url(self, url):
        raw = str(url or "").strip()
        if not re.fullmatch(r"nicomanga\.[a-z0-9-]+", host_of(raw)):
            return raw
        parsed = urllib.parse.urlparse(raw)
        if parsed.path.lower() != "/manga-list.html":
            return raw
        return self.normalize_manga_source_url(raw)

    def normalize_nicomanga_urls(self):
        """把历史遗留的 nicomanga URL 归一化（一次事务，不再逐条 commit）。"""
        manga_updates = []
        for row in self._database.query("SELECT id, title_romaji, title_jp, title_zh, source_url FROM manga"):
            fallback_title = row["title_romaji"] or row["title_jp"] or row["title_zh"] or ""
            normalized = self.normalize_manga_source_url(row["source_url"], fallback_title=fallback_title)
            if normalized and normalized != row["source_url"]:
                manga_updates.append((normalized, row["id"]))

        chapter_updates = []
        for row in self._database.query("SELECT id, url, dl_url, source_site FROM chapters"):
            if str(row["source_site"] or "").lower() != "nicomanga":
                continue
            normalized_url = self.normalize_chapter_source_url(row["url"])
            normalized_dl_url = self.normalize_chapter_source_url(row["dl_url"])
            if normalized_url != row["url"] or normalized_dl_url != row["dl_url"]:
                chapter_updates.append((normalized_url, normalized_dl_url, row["id"]))

        if manga_updates:
            self._database.execute_many("UPDATE manga SET source_url=? WHERE id=?", manga_updates)
        if chapter_updates:
            self._database.execute_many("UPDATE chapters SET url=?, dl_url=? WHERE id=?", chapter_updates)
        self._nicomanga_urls_normalized = True
        if manga_updates or chapter_updates:
            logger.info("nicomanga URL 归一化: 漫画 %d 条 / 章节 %d 条", len(manga_updates), len(chapter_updates))

    def _ensure_nicomanga_url_migration(self):
        if self._nicomanga_urls_normalized:
            return
        self.normalize_nicomanga_urls()

    # ---------------- 漫画 ----------------

    def get_all_manga(self):
        self._ensure_nicomanga_url_migration()
        try:
            return self.repos.manga.list_all()
        except sqlite3.OperationalError:
            # 极端情况（列缺失）下的兜底，行为与旧实现一致
            logger.warning("get_all_manga 查询失败，使用兼容查询", exc_info=True)
            rows = self._database.query(
                "SELECT id, title_zh, title_jp, title_romaji, cover_path FROM manga ORDER BY id DESC")
            return [(r[0], r[1], r[2], r[3], r[4], 1, 0, "") for r in rows]

    def get_manga_detail(self, manga_id):
        self._ensure_nicomanga_url_migration()
        detail = self.repos.manga.detail(manga_id)
        if detail is None:
            return None
        return detail

    def add_manga(self, data):
        fallback_title = data.get('romaji', '') or data.get('jp', '') or data.get('zh', '')
        source_url = self.normalize_manga_source_url(data.get('url', ''), fallback_title=fallback_title)
        return self.repos.manga.add(
            title_zh=data.get('zh', ''), title_jp=data.get('jp', ''), title_romaji=data.get('romaji', ''),
            cover_path=data.get('cover', ''), folder_name=data.get('folder', ''), source_url=source_url)

    def update_manga_info(self, manga_id, data):
        self.repos.manga.update_info(
            manga_id, title_zh=data.get('zh'), title_jp=data.get('jp'),
            title_romaji=data.get('romaji'), cover_path=data.get('cover'))

    def update_manga_cover(self, manga_id, cover_path):
        self.repos.manga.update_cover(manga_id, cover_path)

    def update_manga_following(self, manga_id, is_following):
        self.repos.manga.set_following(manga_id, is_following)

    def update_manga_order(self, manga_id, sort_order):
        self.repos.manga.set_order(manga_id, sort_order)

    def update_manga_order_bulk(self, ordered_ids):
        """批量写排序（单事务），供拖拽重排使用。"""
        self.repos.manga.reorder(ordered_ids)

    def update_manga_glossary(self, manga_id, glossary):
        self.repos.manga.set_glossary(manga_id, glossary)

    def update_manga_source_url(self, manga_id, source_url):
        row = self._database.query_one(
            "SELECT title_romaji, title_jp, title_zh FROM manga WHERE id=?", (manga_id,))
        fallback_title = ""
        if row is not None:
            fallback_title = row["title_romaji"] or row["title_jp"] or row["title_zh"] or ""
        normalized = self.normalize_manga_source_url(source_url, fallback_title=fallback_title)
        self.repos.manga.update_source_url(manga_id, normalized)

    def delete_manga(self, manga_id):
        self.repos.manga.delete(manga_id)

    # ---------------- 章节 ----------------

    def get_chapters(self, manga_id):
        return self.repos.chapters.list_legacy(manga_id)

    def get_chapter_by_id(self, chapter_id):
        return self.repos.chapters.get_view(chapter_id)

    def get_chapter_models(self, manga_id):
        """新接口：返回 Chapter 数据类（含页数与派生状态）。"""
        return self.repos.chapters.list_models(manga_id)

    def latest_chapter_url(self, manga_id):
        return self.repos.chapters.latest_url(manga_id)

    def save_chapters(self, manga_id, chapters_data, source_name):
        from core.sources.registry import needs_url_normalization
        normalizer = self.normalize_chapter_source_url if needs_url_normalization(source_name or "") else None
        report = self.repos.chapters.upsert_many(manga_id, chapters_data, source_name,
                                                 url_normalizer=normalizer)
        self.last_save_report = report
        if report.inserted or report.updated or report.errors:
            logger.info("保存章节 manga=%s %s", manga_id, report.summary())
        return report

    def mark_chapter_downloaded(self, chapter_id, local_path):
        self.repos.chapters.mark_downloaded(chapter_id, local_path)

    def mark_chapter_translated(self, chapter_id):
        self.repos.chapters.mark_translated(chapter_id)

    def update_chapter_read_status(self, chapter_id, status):
        self.repos.chapters.set_read_status(chapter_id, status)

    def get_chapter_last_read_page(self, chapter_id):
        return self.repos.chapters.get_last_read_page(chapter_id)

    def update_chapter_last_read_page(self, chapter_id, page):
        self.repos.chapters.set_last_read_page(chapter_id, page)

    def touch_updated(self, manga_id, ts=None):
        self.repos.manga.touch_updated(manga_id, ts)

    def update_reading_progress(self, manga_id, chapter_id, page_idx):
        return self.repos.manga.update_reading_progress(manga_id, chapter_id, page_idx)

    def list_recent_reading(self, limit=2):
        return self.repos.manga.list_recent_reading(limit)

    def add_local_chapter(self, manga_id, chapter_str, title_original, local_path, source_site="local"):
        return self.repos.chapters.add_local(manga_id, chapter_str, title_original, local_path, source_site)

    def delete_chapter(self, chapter_id):
        self.repos.chapters.delete(chapter_id)

    def ignore_and_delete_chapter(self, manga_id, chapter_id):
        return self.repos.chapters.ignore_and_delete(manga_id, chapter_id)

    def sync_chapter_media_state(self, state_by_chapter):
        """批量回写"扫描磁盘得到的状态"（单事务）：{chapter_id: (is_dl, is_tr, local_path)}。"""
        return self.repos.chapters.sync_media_state(0, state_by_chapter)

    def duplicate_chapter_numbers(self):
        """诊断用：同一本漫画里章号重复（历史解析误判）的列表。"""
        return self.repos.chapters.find_duplicate_numbers()


# ---------------------------------------------------------------- 单例（惰性）
# 旧实现是模块级 db = DBHelper()，import 这个模块就会连库并跑迁移（有副作用：
# 测试、工具脚本、甚至只是 import 一下都会碰真实数据库）。这里改成 PEP 562 惰性单例：
# 第一次真正用到 db 时才连接/迁移。

_db_instance = None


def get_db() -> DBHelper:
    """返回进程级单例（首次调用时连接数据库并执行迁移）。"""
    global _db_instance
    if _db_instance is None:
        _db_instance = DBHelper()
    return _db_instance


def set_db(instance) -> None:
    """替换单例（测试/工具用：指向临时库）。"""
    global _db_instance
    _db_instance = instance


def release_worker_db():
    database = getattr(_db_instance, "_database", None)
    if database is not None:
        database.close_thread_connection()


def reset_db() -> None:
    """丢弃单例（下次访问重新连接）。"""
    global _db_instance
    if _db_instance is not None:
        try:
            _db_instance._database.close_all()
        except Exception:      # noqa: BLE001
            pass
    _db_instance = None


def __getattr__(name):
    # 让 `from core.database import db` 仍然可用，但不会在 import 时建库
    if name == "db":
        return get_db()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
