import logging
import math
import os
import tempfile
from pathlib import Path
from PySide6.QtGui import QColor, QImage, QPainter

# 封面识别用到的常量
IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif')
IMAGE_EXTS_SET = frozenset(IMAGE_EXTS)
COVER_BASENAMES = ('cover', '封面', 'folder', 'poster', 'thumb', 'thumbnail', 'front', 'main')
TRANS_DIR_PREFIX = 'Trans_'


def _count_images(names):
    return sum(1 for name in names if os.path.splitext(name)[1].lower() in IMAGE_EXTS_SET)


def scan_chapter_images(level_1_dir):
    """统计章节目录里的图片数量，返回 (生肉图数量, 翻译图数量)。

    目录结构一般是 <漫画>/<第x話>/<第x話>/*.jpg，翻译图放在同级的 Trans_第x話/ 里。
    只走一次 os.walk，比原来「os.walk 数一遍 + listdir 数一遍」快，
    并且和 Trans_ 目录的判断保持一致（翻译目录整体计入翻译数）。
    """
    actual = 0
    trans = 0
    if not level_1_dir or not os.path.isdir(level_1_dir):
        return 0, 0
    for root, dirs, files in os.walk(level_1_dir):
        if os.path.basename(root).startswith(TRANS_DIR_PREFIX):
            trans += _count_images(files)
            dirs[:] = []          # 翻译目录不再往里递归
            continue
        actual += _count_images(files)
    return actual, trans


def find_local_cover(manga_folder):
    """在漫画目录里找封面文件。

    顺序：文件名就叫 cover/封面/folder… → 文件名里含 cover/封面 → 目录根部只有一张图时用它。
    找不到返回 ""（不做任何网络请求）。
    """
    if not manga_folder or not os.path.isdir(manga_folder):
        return ""
    try:
        images = [name for name in os.listdir(manga_folder)
                  if os.path.splitext(name)[1].lower() in IMAGE_EXTS
                  and os.path.isfile(os.path.join(manga_folder, name))]
    except Exception:
        return ""
    if not images:
        return ""
    images.sort()
    for name in images:
        if os.path.splitext(name)[0].strip().lower() in COVER_BASENAMES:
            return os.path.join(manga_folder, name)
    for name in images:
        low = name.lower()
        if 'cover' in low or '封面' in low:
            return os.path.join(manga_folder, name)
    if len(images) == 1:
        return os.path.join(manga_folder, images[0])
    return ""


def guess_source_from_url(url):
    """根据漫画链接猜来源标识。

    唯一真源是 core/sources 的注册表（新增源站只改那里），这里只是薄封装；
    注册表加载失败时回落到旧的字串匹配，保证不会因为一个 import 失败就识别不出。
    """
    try:
        from core.sources import registry
        adapter, key = registry.resolve_url(url)
        if adapter is not None:
            return key
    except Exception:      # noqa: BLE001
        pass
    low = str(url or "").lower()
    for token in ("nicomanga", "klmanga", "rawkuma"):
        if token in low:
            return token
    return ""


def _row_field(row, name, index=None):
    """从 sqlite3.Row / dict / tuple 里取字段（兼容几种数据形态）。"""
    if row is None:
        return None
    try:
        return row[name]
    except Exception:
        pass
    if isinstance(row, (tuple, list)) and index is not None and len(row) > index:
        return row[index]
    return None


def manga_folder_path(detail_or_id, folder_name=None):
    """返回漫画在下载根目录下的文件夹（不存在也返回路径）。"""
    from core.database import db          # 延迟导入，避免和 core.database 相互引用
    if detail_or_id is None:
        return ""
    if isinstance(detail_or_id, int):
        detail = db.get_manga_detail(detail_or_id)
    else:
        detail = detail_or_id
    folder = folder_name or _row_field(detail, 'folder_name') or _row_field(detail, 'title_romaji', 3) or ""
    if not folder:
        return ""
    return os.path.join(db.get_setting("base_dir"), folder)


def resolve_cover_path(manga_id, detail=None, folder_name=None, write_back=True):
    """封面获取顺序：数据库记录 → 漫画目录里的封面文件（找到就写回数据库）。

    两步都找不到时返回 ""，由调用方决定是否去源站下载。
    """
    from core.database import db
    if detail is None or isinstance(detail, (tuple, list)):
        detail = db.get_manga_detail(manga_id)
    recorded = _row_field(detail, 'cover_path', 4) or ""
    if recorded and os.path.exists(recorded):
        return recorded

    local = find_local_cover(manga_folder_path(detail, folder_name))
    if local:
        if write_back and local != recorded:
            try:
                db.update_manga_cover(manga_id, local)
            except Exception:
                pass
        return local
    return ""


def split_image_in_place(image_path, ratio=None, min_ratio=1.5):
    """就地分割长条图并删除原图（长图分割的唯一实现）。

    - `ratio`：目标"高/宽"比例，默认 1600/1115（≈1.4354）；klmanga 的拼条用 1.414；
    - `min_ratio`：高度不超过 `宽度 × min_ratio` 的图片视为正常单页，**原样不动**
      （旧版本没有这个判断，会把正常单页也重命名成 `xxx_000.jpg`）；
    - 分割失败只记日志，不影响已经下载好的图片。
    """
    from PIL import Image

    source = Path(image_path)
    created = []
    try:
        with tempfile.TemporaryDirectory(prefix=".manga-split-", dir=source.parent) as folder:
            outputs = []
            with Image.open(source) as image:
                width, height = image.size
                if width <= 0 or height <= width * float(min_ratio):
                    return False
                target_ratio = float(ratio) if ratio else 1600 / 1115.0
                if not math.isfinite(target_ratio) or target_ratio <= 0:
                    raise ValueError("切图比例必须是有限正数")
                segments = min(height, max(1, round(height / (width * target_ratio))))
                if segments <= 1:
                    return False
                if segments > 1000:
                    raise ValueError("切图数量超过上限")
                extension = source.suffix.lower()
                if extension not in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
                    extension = ".jpg"
                for index in range(segments):
                    name = f"{source.stem}_{index:03d}{extension}"
                    top = height * index // segments
                    bottom = height * (index + 1) // segments
                    with image.crop((0, top, width, bottom)) as crop:
                        if extension in (".jpg", ".jpeg") and crop.mode in ("RGBA", "P"):
                            crop.convert("RGB").save(Path(folder) / name, quality=95)
                        else:
                            crop.save(Path(folder) / name, quality=95)
                    outputs.append(name)
            for name in outputs:
                target = source.parent / name
                with target.open("xb") as handle:
                    created.append(target)
                    with (Path(folder) / name).open("rb") as chunk:
                        while data := chunk.read(64 << 10):
                            handle.write(data)
            source.unlink()
        return True
    except Exception as error:      # noqa: BLE001
        if source.exists():
            for target in created:
                try:
                    target.unlink(missing_ok=True)
                except OSError:
                    logging.getLogger("manga.utils").warning("无法清理切图 %s", target, exc_info=True)
        logging.getLogger("manga.utils").warning("分割图片失败 %s: %s", image_path, error)
        return False


def generate_white_cover(path, size=(200, 300)):
    img = QImage(size[0], size[1], QImage.Format_RGB32)
    img.fill(QColor("#FFFFFF"))
    painter = QPainter(img)
    painter.setPen(QColor("#EEEEEE"))
    painter.drawRect(0, 0, size[0]-1, size[1]-1)
    painter.end()
    img.save(path, "PNG")
    return path
