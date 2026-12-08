"""翻译工作线程与章节队列共用的页状态清单。"""
import json
import logging
import os
import tempfile
from pathlib import Path

logger = logging.getLogger("manga.translation_state")
STATE_FILE_NAME = ".translate_state.json"
DIALOGUE_CACHE_FILE_NAME = ".dialogue_cache.json"
IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tiff", ".tif")


def iter_raw_images(directory):
    for root, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if not name.casefold().startswith("trans_")]
        for name in files:
            if name.lower().endswith(IMAGE_EXTENSIONS):
                yield os.path.join(root, name)


def load_page_states(path):
    """None 表示旧章节没有清单，空字典表示有清单但没有可确认的成功记录。"""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("翻译状态文件无法读取：%s", path, exc_info=True)
        return {}


def save_page_states(path, states):
    path = Path(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         delete=False) as handle:
            temporary = Path(handle.name)
            json.dump(states, handle, ensure_ascii=False, indent=1)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def load_dialogue_cache(path):
    """读取章节内已翻译页的台词对缓存（供断点续翻完成后完整汇总术语表）。"""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        logger.debug("台词缓存文件无法读取：%s", path, exc_info=True)
        return {}


def save_dialogue_cache(path, cache):
    save_page_states(path, cache)


def remove_dialogue_cache(path):
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass
