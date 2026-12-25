from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (QButtonGroup, QComboBox, QHBoxLayout, QLabel,
                               QProgressBar, QPushButton, QVBoxLayout, QWidget)

from core.database import db
from core.utils import resolve_cover_path
from ui.visuals import EditorialPanel, add_shadow, line_icon, rounded_cover


class LibraryView(QWidget):
    changed = Signal()
    resume = Signal(int, int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(14)
        self.actions = QHBoxLayout()
        self.filters = QButtonGroup(self)
        for index, label in enumerate(("全部书库", "追更中", "未读")):
            button = QPushButton(label)
            button.setProperty("flatTab", True)
            button.setCheckable(True)
            button.setChecked(index == 0)
            self.filters.addButton(button, index)
            self.actions.addWidget(button)
        self.filters.idClicked.connect(self.changed)
        self.actions.addStretch()
        self.sort = QComboBox()
        self.sort.addItems(("自定义排序", "更新时间 ↓", "标题"))
        self.sort.currentIndexChanged.connect(self.changed)
        self.body.addLayout(self.actions)

        self.recent = EditorialPanel()
        add_shadow(self.recent, 18, 4, 28)
        recent_layout = QVBoxLayout(self.recent)
        recent_layout.setContentsMargins(17, 12, 17, 15)
        recent_layout.addWidget(QLabel("继续阅读", objectName="sectionTitle"))
        self.recent_cards = QHBoxLayout()
        self.recent_cards.setSpacing(24)
        recent_layout.addLayout(self.recent_cards)
        self.body.addWidget(self.recent)
        self.recent.hide()

    @property
    def allow_reorder(self):
        return self.sort.currentIndex() == 0 and self.filters.checkedId() == 0

    def refresh_recent(self):
        while self.recent_cards.count():
            item = self.recent_cards.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        records = db.list_recent_reading()
        covers = []
        for entry in records:
            tile = QWidget(objectName="continueCard")
            tile.setAttribute(Qt.WA_StyledBackground)
            layout = QHBoxLayout(tile)
            layout.setContentsMargins(12, 10, 12, 10)
            layout.setSpacing(12)
            art = QLabel(alignment=Qt.AlignCenter)
            art.setFixedSize(56, 78)
            path = entry.cover_path or resolve_cover_path(entry.manga_id)
            pixmap = QPixmap(path) if path else QPixmap()
            covers.append(pixmap)
            art.setPixmap(rounded_cover(pixmap, 56, 78, 7))
            add_shadow(art, 12, 3, 34)
            layout.addWidget(art)
            details = QVBoxLayout()
            details.setSpacing(4)
            details.addStretch()
            label = QLabel(objectName="sectionTitle")
            label.setTextFormat(Qt.PlainText)
            label.setText(entry.title)
            label.setWordWrap(True)
            details.addWidget(label)
            progress = QProgressBar()
            progress.setRange(0, max(entry.page_total, entry.page_index + 1, 1))
            progress.setValue(entry.page_index + 1)
            progress.setTextVisible(False)
            progress.setFixedHeight(6)
            details.addWidget(QLabel(f"{entry.chapter_title} · 读至 {progress.value()}/{progress.maximum()} 页",
                                     objectName="secondary", textFormat=Qt.PlainText))
            details.addWidget(progress)
            details.addStretch()
            layout.addLayout(details, 1)
            resume = QPushButton(line_icon("play"), "继续阅读")
            resume.clicked.connect(lambda _=False, book=entry.manga_id, chapter=entry.chapter_id: self.resume.emit(book, chapter))
            layout.addWidget(resume)
            self.recent_cards.addWidget(tile, 1)
        self.recent.set_artwork(covers)
        self.recent.setVisible(bool(records))
