"""Safely remove one chapter's cache without deleting its database record."""
from pathlib import Path
import json
from uuid import uuid4

from core.database import get_db
from core.db import APP_ROOT
from core.tasks import download_lock_keys, resource_locks, translate_lock_keys


def remove_chapter_cache(manga_id, chapter_id):
    keys = download_lock_keys(manga_id) + translate_lock_keys(manga_id)
    token = "cache:" + uuid4().hex
    if not resource_locks.acquire(keys, token):
        raise ValueError("请先结束下载与翻译任务")
    try:
        _move_cache(manga_id, chapter_id)
    finally:
        resource_locks.release(keys, token)


def _move_cache(manga_id, chapter_id):
    db = get_db()
    manga = db.get_manga_detail(manga_id)
    chapter = db.get_chapter_by_id(chapter_id)
    if manga is None or chapter is None or chapter.manga_id != manga_id or not chapter.local_path:
        raise ValueError("章节没有可删除的缓存目录")
    if not db.get_setting("base_dir") or not manga.folder:
        raise ValueError("请先设置书库目录")
    library = (APP_ROOT / Path(db.get_setting("base_dir"))).resolve()
    configured = library / manga.folder
    book = configured.resolve()
    raw = (APP_ROOT / Path(chapter.local_path)).absolute()
    resolved = raw.resolve()
    if book.parent != library or configured.is_symlink() or resolved != raw or book not in resolved.parents:
        raise ValueError("该章节的缓存不在当前作品目录内；请检查目录配置")
    if resolved.name == resolved.parent.name and resolved.parent != book:
        parent = resolved.parent
    else:
        parent = resolved
    translated = parent / f"Trans_{resolved.name}"
    if translated.is_symlink() or translated.resolve().parent != parent:
        raise ValueError("译图目录不在当前章节目录内")
    for row in db._database.query("SELECT id,folder_name,title_romaji FROM manga WHERE id<>?", (manga_id,)):
        other = library / (row["folder_name"] or row["title_romaji"] or "")
        if str(other.resolve()).casefold() == str(book).casefold():
            raise ValueError("多部作品共用目录，保留所有缓存")
    targets = [resolved]
    if translated.is_dir() and translated.parent != resolved:
        targets.append(translated)
    sibling = resolved.parent / ("Trans_" + resolved.name)
    if sibling.is_dir() and sibling not in targets:
        targets.append(sibling)
    if not resolved.is_dir() or any(p.is_symlink() or p.resolve() != p for p in targets):
        raise ValueError("章节目录已变更")
    for row in db._database.query("SELECT local_path FROM chapters WHERE id<>? AND local_path!=''", (chapter_id,)):
        path = (APP_ROOT / row["local_path"]).resolve()
        if any(path == p or p in path.parents or path in p.parents for p in targets):
            raise ValueError("该目录和其他章节重叠，已保留")
    trash = library / ".rmm-trash"
    if trash.is_symlink() or trash.resolve().parent != library or trash == book:
        raise ValueError("回收目录不可用")
    folder = trash / f"{manga_id}-{chapter_id}-{uuid4().hex}"
    folder.mkdir(parents=True)
    info = dict(manga_id=manga_id, chapter_id=chapter_id,
                paths=[str(p.relative_to(library)) for p in targets])
    (folder / "origin.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    moved = []
    try:
        with db._database.transaction(immediate=True):
            for i, p in enumerate(targets):
                target = folder / str(i)
                p.rename(target)
                moved.append((target, p))
            db.repos.chapters.set_media_state(chapter_id, local_path="", downloaded=0, translated=0,
                                              downloaded_pages=0, translated_pages=0)
    except Exception:
        for target, p in reversed(moved):
            target.rename(p)
        raise
