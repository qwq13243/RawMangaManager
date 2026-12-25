from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QFrame, QHBoxLayout, QLabel, QProgressBar, QPushButton,
                               QScrollArea, QSizePolicy, QTabBar, QVBoxLayout, QWidget)

from core.database import db
from core.tasks import JobKind
from core.utils import guess_source_from_url, resolve_cover_path
from ui.visuals import add_shadow, rounded_cover


class DownloadView(QWidget):
    def __init__(self, queue, stop_all, open_book, resume_book, retry_book, parent=None):
        super().__init__(parent)
        self.queue = queue
        self.stop_all = stop_all
        self.open_book = open_book
        self.resume_book = resume_book
        self.retry_book = retry_book
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(14)
        header = QHBoxLayout()
        header.addWidget(QLabel("下载与机翻管理", objectName="pageTitle"))
        header.addStretch()
        self.tabs = QTabBar()
        self._tab_names = ("进行中", "等待中", "已完成", "失败 / 已停止")
        for name in self._tab_names:
            self.tabs.addTab(name)
        self.tabs.currentChanged.connect(self.refresh)
        header.addWidget(self.tabs)
        header.addStretch()
        pause = QPushButton("Ⅱ  停止全部")
        pause.setToolTip("请求停止，保留已下载和已翻译的进度。")
        pause.clicked.connect(self._pause)
        header.addWidget(pause)
        clear = QPushButton("清理已完成")
        clear.clicked.connect(queue.clear_completed)
        header.addWidget(clear)
        layout.addLayout(header)
        self.section = QLabel(objectName="sectionTitle")
        layout.addWidget(self.section)
        self.scroll = QScrollArea(widgetResizable=True)
        holder = QWidget(objectName="scrollBody")
        self.cards = QVBoxLayout(holder)
        self.cards.setContentsMargins(3, 2, 6, 10)
        self.cards.setSpacing(12)
        self.cards.setAlignment(Qt.AlignTop)
        self.scroll.setWidget(holder)
        layout.addWidget(self.scroll, 1)
        self.status = QLabel(objectName="secondary")
        layout.addWidget(self.status)
        self._timer = QTimer(self, singleShot=True, interval=160)
        self._timer.timeout.connect(self.refresh)
        self._speed_timer = QTimer(self, interval=1000)
        self._speed_timer.timeout.connect(self._schedule)
        queue.changed.connect(self._schedule)

    def _schedule(self):
        if self.isVisible() and not self._timer.isActive():
            self._timer.start()

    def _pause(self):
        self.stop_all()
        for item in self.queue.snapshot():
            if item.state in ("waiting", "running"):
                self.queue.cancel(item.key)

    def refresh(self):
        while self.cards.count():
            previous = self.cards.takeAt(0)
            if previous.widget():
                previous.widget().deleteLater()
        items = self.queue.snapshot()
        filters = (("running",), ("waiting",), ("completed",), ("failed", "cancelled"))
        for index, states in enumerate(filters):
            count = sum(item.state in states for item in items)
            self.tabs.setTabText(index, f"{self._tab_names[index]} ({count})")
        active_tab = self.tabs.currentIndex()
        states = filters[active_tab]
        self.section.setText(("正在运行", "等待队列", "已完成的任务", "失败或已停止的任务")[active_tab])
        groups = {}
        for item in items:
            if item.state not in states:
                continue
            group = groups.setdefault(item.manga_ids or (item.key,), {})
            if item.kind in group:
                group = groups.setdefault(item.key, {})
            group.setdefault(item.kind, item)
        for group in groups.values():
            if not any(item.state in states for item in group.values()):
                continue
            self._card(group)
        if not self.cards.count():
            self.cards.addWidget(QLabel("该状态下没有任务。你可以在作品详情页启动下载或机翻。", objectName="notice", wordWrap=True))
        count = sum(item.state in ("running", "waiting") for item in items)
        tracking_speed = any(item.state == "running" and item.kind == JobKind.DOWNLOAD for item in items)
        if tracking_speed and not self._speed_timer.isActive():
            self._speed_timer.start()
        elif not tracking_speed:
            self._speed_timer.stop()
        total_speed = sum(item.download_bps for item in items)
        free = self.queue.storage_free()
        storage = f"{free / (1024 ** 3):.1f} GiB" if free is not None else "不可用"
        self.status.setText(f"●  活跃任务 {count}   ·   总下载 {self._speed_text(total_speed)}   ·   下载盘剩余 {storage}")

    @staticmethod
    def _speed_text(speed):
        if speed >= 1024 ** 2:
            return f"{speed / (1024 ** 2):.1f} MiB/s"
        return f"{speed / 1024:.1f} KiB/s"

    def _card(self, group):
        first = next(iter(group.values()))
        manga_ids = first.manga_ids
        manga = db.get_manga_detail(manga_ids[0]) if manga_ids else None
        card = QFrame(objectName="surface")
        card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        add_shadow(card, 14, 3, 20)
        layout = QHBoxLayout(card)
        layout.setContentsMargins(14, 12, 14, 12)
        layout.setSpacing(12)
        if manga is not None:
            cover = QLabel(alignment=Qt.AlignCenter)
            cover.setFixedSize(60, 84)
            path = resolve_cover_path(manga.id, manga)
            cover.setPixmap(rounded_cover(QPixmap(path) if path else QPixmap(), 60, 84, 7))
            layout.addWidget(cover)
        info = QVBoxLayout()
        title = manga.display_title if manga is not None else first.label or "批量任务"
        extra = f" 等 {len(manga_ids)} 部" if len(manga_ids) > 1 else ""
        source = guess_source_from_url(manga.source_url) if manga is not None else ""
        title_row = QHBoxLayout()
        title_row.addWidget(QLabel(f"{title}{extra}", objectName="sectionTitle", textFormat=Qt.PlainText))
        if source:
            title_row.addWidget(QLabel(source, objectName="domainText", textFormat=Qt.PlainText))
        title_row.addStretch()
        info.addLayout(title_row)
        phases = QHBoxLayout()
        info.addLayout(phases)
        controls = QVBoxLayout()
        for phase, label in ((JobKind.DOWNLOAD, "生肉下载"), (JobKind.TRANSLATE, "AI 机翻")):
            if phase == JobKind.TRANSLATE:
                phases.addWidget(QLabel("→", objectName="secondary"), 0, Qt.AlignTop)
            block = QVBoxLayout()
            block.setContentsMargins(0, 3, 0, 0)
            block.setSpacing(4)
            phases.addLayout(block, 1)
            item = group.get(phase)
            if item is None:
                block.addWidget(QLabel(f"{label} · 未排队", objectName="secondary"))
                progress = QProgressBar(textVisible=False)
                progress.setRange(0, 1)
                progress.setValue(0)
                progress.setFixedHeight(6)
                block.addWidget(progress)
                block.addStretch()
                continue
            state = {"waiting": "等待中", "running": "进行中", "completed": "已完成",
                     "failed": "失败", "cancelled": "已停止"}[item.state]
            progress_text = f"  {item.current}/{item.total} 章" if item.total else ""
            if phase == JobKind.DOWNLOAD and item.state == "running":
                progress_text += f"  · {self._speed_text(item.download_bps)}"
            block.addWidget(QLabel(f"{label} · {state}{progress_text}", textFormat=Qt.PlainText))
            progress = QProgressBar(textVisible=False)
            progress.setRange(0, max(1, item.total))
            progress.setValue(item.current if item.total else int(item.state == "completed"))
            progress.setFixedHeight(6)
            block.addWidget(progress)
            message = QLabel(item.message, objectName="secondary", textFormat=Qt.PlainText)
            message.setWordWrap(True)
            block.addWidget(message)
            block.addStretch()
            if item.state in ("waiting", "running"):
                stop = QPushButton(f"停止{label}")
                stop.clicked.connect(lambda _=False, key=item.key: self.queue.cancel(key))
                controls.addWidget(stop)
            elif item.state in ("failed", "cancelled") and item.chapter_ids and len(item.manga_ids) == 1:
                retry = QPushButton(f"重试{label}")
                retry.clicked.connect(lambda _=False, failed=item: self.retry_book(failed))
                controls.addWidget(retry)
        if manga is not None:
            details = QPushButton("作品详情")
            details.clicked.connect(lambda: self.open_book(manga.id))
            controls.addWidget(details)
            read = QPushButton("继续阅读")
            read.clicked.connect(lambda: self.resume_book(manga.id))
            controls.addWidget(read)
        controls.addStretch()
        layout.addLayout(info, 1)
        layout.addLayout(controls)
        self.cards.addWidget(card)
