"""数据层入口：连接、迁移、模型、仓储。

对外只暴露这一个包；`core/database.py` 保留为兼容门面（旧 API 不变）。
"""
from .connection import APP_ROOT, DB_NAME, Database, resolve_db_path
from .models import Chapter, ChapterView, chapter_from_row
from .parsing import chapter_number_of, parse_chapter_label
from .repositories import ChapterRepo, MangaRepo, SaveReport, SettingsRepo
from .schema import (SCHEMA_VERSION, MigrationReport, current_version, migrate,
                     pending_migrations, safe_dir_name)
from .settings import SETTINGS_SCHEMA, coerce_value, default_settings, register, spec_of

__all__ = [
    "APP_ROOT", "DB_NAME", "Database", "resolve_db_path",
    "Chapter", "ChapterView", "chapter_from_row",
    "ChapterRepo", "MangaRepo", "SettingsRepo", "SaveReport",
    "MigrationReport", "SCHEMA_VERSION", "current_version", "migrate",
    "pending_migrations", "safe_dir_name",
    "SETTINGS_SCHEMA", "coerce_value", "default_settings", "register", "spec_of",
    "parse_chapter_label", "chapter_number_of",
]


class Repositories:
    """仓储集合，方便新代码写成 db.repos.chapters.xxx()。"""

    def __init__(self, database: Database):
        self.database = database
        self.settings = SettingsRepo(database)
        self.manga = MangaRepo(database)
        self.chapters = ChapterRepo(database)