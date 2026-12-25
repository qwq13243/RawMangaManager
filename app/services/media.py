"""Shared reading order, media paths and safe volume import."""
import os
from pathlib import Path
import re
import tempfile
from zipfile import ZipFile
from PIL import Image
from .translation_state import IMAGE_EXTENSIONS, STATE_FILE_NAME, load_page_states


def translation_folder(raw, fallback, title):
    if not raw:
        return fallback
    root = Path(raw)
    options = [Path(fallback), root / ("Trans_" + title), root / ("Trans_" + root.name)]
    return str(next((p for p in options if p.is_dir() and any(
        x.suffix.lower() in IMAGE_EXTENSIONS for x in p.iterdir())), options[0]))


def overlay(raw, translated, directory):
    if not raw:
        return translated
    states = load_page_states(Path(directory) / STATE_FILE_NAME)
    candidates = {Path(p).name.casefold(): p for p in translated
                  if states is None or states.get(Path(p).name, {}).get("status") == "ok"}
    return [candidates.get(Path(p).name.casefold(), p) for p in raw]


def natural(name):
    return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", name)]


def import_volume(archive, library, folder, chapter_id, cancelled=lambda: False):
    root = Path(library).resolve()
    dest = root / folder
    if not folder or dest.resolve().parent != root or dest.is_symlink() or dest.resolve() != dest.absolute():
        raise ValueError("请检查书库目录")
    dest.mkdir(parents=True, exist_ok=True)
    final = dest / f"volume-{int(chapter_id)}"
    if final.exists():
        raise FileExistsError("已有本地卷，保留原件。")
    if Path(archive).suffix.lower() in (".rar", ".cbr"):
        try:
            import rarfile
        except ImportError as exc:
            raise ValueError("请安装 rarfile 及 UnRAR，或将文件解压后重新打包为 ZIP") from exc
        opener = rarfile.RarFile
    else:
        opener = ZipFile
    with opener(archive) as src, tempfile.TemporaryDirectory(dir=dest) as tmp:
        rows = [x for x in src.infolist() if not x.is_dir()
                and Path(x.filename).suffix.lower() in IMAGE_EXTENSIONS
                and "__MACOSX" not in x.filename and not Path(x.filename).name.startswith(".")]
        if not 0 < len(rows) <= 6000 or sum(x.file_size for x in rows) > 4 << 30:
            raise ValueError("无可用图片或卷包过大，嵌套压缩包请先手工解包")
        staging = Path(tmp) / final.name
        staging.mkdir()
        for i, row in enumerate(sorted(rows, key=lambda x: natural(x.filename)), 1):
            if cancelled():
                raise InterruptedError("已取消")
            if not 0 < row.file_size <= 64 << 20:
                raise ValueError("图片大小不符合要求")
            ext = Path(row.filename).suffix.lower()
            page = staging / f"{i:05}{ext}"
            with src.open(row) as f:
                payload = f.read(row.file_size + 1)
            if len(payload) != row.file_size:
                raise ValueError("文件不完整")
            page.write_bytes(payload)
            with Image.open(page) as im:
                if im.width * im.height > 65000000:
                    raise ValueError("图片像素过大")
                im.load()
        if cancelled():
            raise InterruptedError("已取消")
        staging.rename(final)
    return str(final), len(rows)
