"""Read-only, bounded queue snapshots derived from registered workers."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
from pathlib import Path
from shutil import disk_usage
from time import monotonic

from PySide6.QtCore import QObject, Signal, Slot

from core.tasks import JobKind, task_center


@dataclass(frozen=True)
class QueueItem:
    key: str
    kind: JobKind
    label: str
    manga_ids: tuple[int, ...] = ()
    chapter_ids: tuple[int, ...] = ()
    state: str = "waiting"
    current: int = 0
    total: int = 0
    message: str = ""
    download_bps: float = 0.0


class QueueService(QObject):
    changed = Signal()

    def __init__(self, center=task_center, parent=None):
        super().__init__(parent)
        self._center = center
        self._items: dict[str, QueueItem] = {}
        self._transfers: dict[str, deque] = {}
        center.job_added.connect(self._added)
        center.progress.connect(self._progress)
        center.job_finished.connect(self._finished)

    @Slot(object)
    def _added(self, job):
        spec = job.spec
        if spec.kind not in (JobKind.DOWNLOAD, JobKind.TRANSLATE):
            return
        ids = tuple(spec.payload.get("manga_ids", ()))
        chapter_tasks = spec.payload.get("chapters", ())
        if not ids:
            ids = tuple(sorted({task.manga_id for task in chapter_tasks if getattr(task, "manga_id", 0)}))
        chapter_ids = tuple(spec.payload.get("chapter_ids", ()))
        if not chapter_ids:
            chapter_ids = tuple(task.chapter_id for task in chapter_tasks if getattr(task, "chapter_id", 0))
        self._items[spec.key] = QueueItem(spec.key, spec.kind, spec.label, ids,
                                          chapter_ids=chapter_ids,
                                          total=spec.payload.get("count", len(chapter_tasks)))
        job.started.connect(self._started)
        if spec.kind == JobKind.DOWNLOAD:
            job.job_download_bytes.connect(self._transferred)
        self.changed.emit()

    @Slot()
    def _started(self):
        job = self.sender()
        if job is not None:
            self._progress(job.spec.key, 0, 0, "")

    @Slot(str, int, int, str)
    def _progress(self, key, current, total, message):
        item = self._items.get(key)
        if item is None or item.state not in ("waiting", "running"):
            return
        self._items[key] = replace(item, state="running", current=max(item.current, current),
                                   total=total or item.total, message=message or item.message)
        self.changed.emit()

    @Slot(str, object)
    def _finished(self, key, result):
        self._transfers.pop(key, None)
        item = self._items.get(key)
        if item is None:
            return
        state = "completed" if result.ok else "cancelled" if result.details.get("cancelled") else "failed"
        self._items[key] = replace(item, state=state, current=item.total if result.ok else item.current,
                                   message=result.summary or result.error)
        archived = [archived_key for archived_key, entry in self._items.items()
                    if entry.state not in ("waiting", "running")]
        for old in archived[:-100]:
            self._items.pop(old, None)
        self.changed.emit()

    @Slot(str, object)
    def _transferred(self, key, count):
        item = self._items.get(key)
        if item and item.state in ("running", "waiting") and count > 0:
            self._transfers.setdefault(key, deque()).append((monotonic(), count))
            self.changed.emit()

    def _speed(self, key, now):
        samples = self._transfers.get(key)
        if not samples:
            return 0.0
        while samples and now - samples[0][0] >= 3:
            samples.popleft()
        return sum(count for _, count in samples) / 3

    def snapshot(self, manga_id=None) -> tuple[QueueItem, ...]:
        now = monotonic()
        return tuple(replace(item, download_bps=self._speed(item.key, now))
                     if item.kind == JobKind.DOWNLOAD else item
                     for item in reversed(tuple(self._items.values()))
                     if manga_id is None or manga_id in item.manga_ids)

    def cancel(self, key):
        self._center.cancel(key)

    def clear_completed(self):
        for key, item in list(self._items.items()):
            if item.state == "completed":
                self._items.pop(key)
        self.changed.emit()

    @staticmethod
    def storage_free():
        from core.database import db
        from core.db import APP_ROOT

        root = (APP_ROOT / Path(db.get_setting("base_dir", ""))).resolve()
        for candidate in (root, *root.parents):
            try:
                return disk_usage(candidate).free
            except OSError:
                continue
        return None
