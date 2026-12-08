"""封面服务：把散在三处的封面逻辑收成一处（主界面队列 / 详情页按钮 / 目录重命名修正）。

解析顺序（与现有语义一致）：
    数据库里记录的路径 → 漫画目录里的 cover.* → 源站下载

- `resolve()` 只做"本地能找到吗"，不发网络请求（打开界面时可以放心调用）；
- `request()` 负责排队去源站补封面：一次只跑一个，跑完自动下一个；
- `set_cover()` 处理用户手动指定/上传的封面；
- `candidates()` 给将来的"封面选择器"用（列出所有可选项）。

界面只连 `coverReady(manga_id, path)`，不再自己管线程与队列。
"""
from __future__ import annotations

import logging
import os
import shutil
from dataclasses import dataclass
from typing import Dict, List, Optional

from PySide6.QtCore import QObject, Signal

from core.database import db
from core.utils import find_local_cover, manga_folder_path, resolve_cover_path

logger = logging.getLogger("manga.services.covers")

_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp')


@dataclass(frozen=True)
class CoverCandidate:
    """一个可选的封面来源。"""

    kind: str          # "database" | "local" | "source"
    value: str         # 路径或 URL
    label: str = ""


class CoverService(QObject):
    """封面获取服务（QObject，方便直接接信号）。"""

    coverReady = Signal(int, str)       # manga_id, path
    coverFailed = Signal(int, str)      # manga_id, reason

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._queue: List[int] = []
        self._queued: set = set()
        self._worker = None
        self._closing = False

    # ---------------- 解析（不发网络请求） ----------------

    @staticmethod
    def resolve(manga_id: int) -> str:
        """按"数据库 → 漫画目录"的顺序找一个本地封面；没有返回空串。"""
        return resolve_cover_path(manga_id) or ""

    @staticmethod
    def candidates(manga_id: int) -> List[CoverCandidate]:
        """列出所有可能用到的封面（将来的封面选择器直接用它）。"""
        items: List[CoverCandidate] = []
        try:
            detail = db.get_manga_detail(manga_id)
        except Exception:      # noqa: BLE001
            detail = None
        recorded = ""
        try:
            recorded = (detail["cover_path"] or "") if detail is not None else ""
        except Exception:      # noqa: BLE001
            recorded = ""
        if recorded and os.path.exists(recorded):
            items.append(CoverCandidate("database", recorded, "数据库记录"))

        folder = manga_folder_path(detail) if detail is not None else ""
        if folder and os.path.isdir(folder):
            for name in sorted(os.listdir(folder)):
                path = os.path.join(folder, name)
                if os.path.isfile(path) and name.lower().startswith("cover") \
                        and name.lower().endswith(_IMAGE_EXTS):
                    items.append(CoverCandidate("local", path, "漫画目录"))
        if detail is not None:
            try:
                url = detail["source_url"] or ""
            except Exception:      # noqa: BLE001
                url = ""
            if url:
                items.append(CoverCandidate("source", url, "源站"))
        return items

    # ---------------- 手动指定 ----------------

    @staticmethod
    def set_cover(manga_id: int, src) -> str:
        """把指定文件设为封面（复制进漫画目录并写库），返回最终路径。"""
        source = str(src or "")
        if not source or not os.path.exists(source):
            return ""
        detail = db.get_manga_detail(manga_id)
        folder = manga_folder_path(detail) if detail is not None else ""
        if not folder:
            return ""
        os.makedirs(folder, exist_ok=True)
        ext = os.path.splitext(source)[1].lower()
        if ext not in _IMAGE_EXTS:
            ext = ".jpg"
        target = os.path.join(folder, f"cover{ext}")
        if os.path.abspath(source) != os.path.abspath(target):
            shutil.copy2(source, target)
        db.update_manga_cover(manga_id, target)
        return target

    @staticmethod
    def refresh_folder_cover(manga_id: int) -> str:
        """目录被重命名后，用新目录里的封面刷新数据库记录。"""
        detail = db.get_manga_detail(manga_id)
        if detail is None:
            return ""
        folder = manga_folder_path(detail)
        found = find_local_cover(folder) if folder else ""
        if found:
            db.update_manga_cover(manga_id, found)
        return found or ""

    # ---------------- 排队去源站补 ----------------

    def request(self, manga_id: int, *, allow_network: bool = True, force: bool = False) -> Optional[str]:
        """要一张封面：本地有就直接给，没有就排队去源站（返回已就绪的路径或 None）。"""
        if not manga_id:
            return None
        if not force:
            path = self.resolve(manga_id)
            if path:
                self.coverReady.emit(manga_id, path)
                return path
        if not allow_network or self._closing:
            self.coverFailed.emit(manga_id, "本地没有封面且不允许联网")
            return None
        if manga_id in self._queued:
            return None
        self._queued.add(manga_id)
        self._queue.append(manga_id)
        self._start_next()
        return None

    def request_many(self, manga_ids) -> None:
        for manga_id in manga_ids or []:
            self.request(manga_id)

    @property
    def pending(self) -> int:
        return len(self._queue) + (1 if self._worker is not None else 0)

    def _start_next(self) -> None:
        if self._closing or self._worker is not None or not self._queue:
            return
        manga_id = self._queue.pop(0)
        self._queued.discard(manga_id)

        path = self.resolve(manga_id)
        if path:
            self.coverReady.emit(manga_id, path)
            self._start_next()
            return

        detail = db.get_manga_detail(manga_id)
        if detail is None:
            self.coverFailed.emit(manga_id, "漫画记录不存在")
            self._start_next()
            return

        from core.utils import guess_source_from_url
        from core.workers import WorkerThread

        folder = manga_folder_path(detail)
        source = guess_source_from_url(detail["source_url"] or "")
        if not folder or not source:
            self.coverFailed.emit(manga_id, "无法识别来源或目录")
            self._start_next()
            return

        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            pass
        latest_chapter_url = ""
        try:
            chapters = db.get_chapters(manga_id)
            if chapters:
                latest_chapter_url = chapters[0][3] or ""
        except Exception:      # noqa: BLE001
            latest_chapter_url = ""

        worker = WorkerThread("download_cover", {
            "source": source,
            "url": detail["source_url"],
            "save_dir": folder,
            "manga_id": manga_id,
            "chapter_url": latest_chapter_url,
        }, key=f"cover:{manga_id}")
        worker.finished_signal.connect(lambda data, mid=manga_id: self._on_done(mid, data))
        worker.finished.connect(self._on_finished)
        self._worker = worker
        worker.start()

    def _on_done(self, manga_id: int, data) -> None:
        if data and data.get("type") == "cover_downloaded":
            path = self.resolve(manga_id)
            if path:
                self.coverReady.emit(manga_id, path)
                return
        self.coverFailed.emit(manga_id, "源站没有给出封面")

    def _on_finished(self) -> None:
        self._worker = None
        if self._closing:
            return
        # 一张一张来：等界面先画完再取下一张，避免启动时一堆并发请求
        from PySide6.QtCore import QTimer
        QTimer.singleShot(200, self._start_next)

    def shutdown(self) -> None:
        """关窗：停掉队列与当前任务（真正的等待交给 task_center.shutdown）。"""
        self._closing = True
        self._queue = []
        self._queued.clear()
        self._worker = None
