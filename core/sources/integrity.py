"""Target-level continuation checks for flat and split downloads."""
import json
import os
import re
from pathlib import Path
from PIL import Image


def decodes(path):
    try:
        with Image.open(path) as im:
            im.load()
        return True
    except (ValueError, OSError, Image.DecompressionBombError, SyntaxError):
        return False


def split_record(path):
    return path.parent / ".originals" / (path.name + ".json")


def split_paths(path):
    try:
        parts = json.loads(split_record(path).read_text(encoding="utf-8"))
        if type(parts) is not int or not 2 <= parts <= 1000:
            return []
        return [path.with_name(f"{path.stem}_{n:03}{path.suffix}") for n in range(parts)]
    except (OSError, ValueError):
        return []


def keep_original(path, count):
    root = split_record(path).parent
    root.mkdir(exist_ok=True)
    if root.is_symlink() or root.resolve().parent != path.parent.resolve():
        raise ValueError("原图目录已变更")
    record = split_record(path)
    tmp = record.with_suffix(".tmp")
    tmp.write_text(str(count), encoding="utf-8")
    os.replace(tmp, record)
    os.replace(path, root / (path.name + ".bin"))


def resume_ok(path):
    if path.is_file():
        return decodes(path)
    parts = split_paths(path)
    return bool(parts) and all(decodes(x) for x in parts)


def repair_split(path, ratio):
    from core.utils import split_image_in_place
    parts = split_paths(path)
    if not parts:
        return
    saved = split_record(path).parent / (path.name + ".bin")
    if saved.exists() and decodes(saved):
        import tempfile
        import shutil
        with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
            copy = Path(tmp) / path.name
            shutil.copyfile(saved, copy)
            with Image.open(copy) as im:
                ratio = im.height / im.width / len(parts)
            if split_image_in_place(copy, ratio=ratio):
                for target in parts:
                    new = Path(tmp) / target.name
                    if not decodes(target) and decodes(new):
                        os.replace(new, target)


def scan_library(database, cancelled):
    from app.services.translation_state import iter_raw_images
    from app.services.tasks import chapter_dir_on_disk
    library = database.get_setting("base_dir")
    root = Path(library or ".")
    if not library or not root.is_dir():
        return ["书库未挂载，未做任何更改"]
    results = []
    owners = {}
    for book in database.get_all_manga():
        if cancelled():
            break
        detail = database.get_manga_detail(book.id)
        folder = root / detail.folder
        key = str(folder.resolve()).casefold()
        if key in owners:
            results.append(f"目录共用 · {owners[key]} / {book.display_title}")
        owners[key] = book.display_title
        for cap in database.get_chapter_models(book.id):
            if cancelled():
                break
            if not cap.local_path and not cap.page_downloaded and not cap.downloaded_flag:
                continue
            title = f"{book.display_title} · {cap.chapter_str}"
            directory = chapter_dir_on_disk(cap, cap.local_path, str(folder))
            if not directory or not Path(directory).is_dir():
                results.append(title + " · 目录缺失或移动")
                continue
            files = list(iter_raw_images(directory))
            if cap.page_total and len(files) < cap.page_total:
                results.append(f"{title} · 仅有 {len(files)}/{cap.page_total} 页")
            for path in files:
                if cancelled():
                    break
                if not decodes(path):
                    results.append(title + " · 损坏 " + Path(path).name)
    return results
