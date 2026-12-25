from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QListView, QListWidget, QStyle, QStyledItemDelegate


class ChapterTileDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        grid = self.parent().gridSize()
        if grid.isValid():
            return QSize(grid.width() - 2, grid.height() - 1)
        return super().sizeHint(option, index)

    def paint(self, painter, option, index):
        chapter = index.data(Qt.UserRole)
        if not chapter:
            super().paint(painter, option, index)
            return
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        rect = QRectF(option.rect).adjusted(2, 3, -7, -5)
        selected = bool(option.state & QStyle.State_Selected)
        focused = bool(option.state & QStyle.State_HasFocus)
        is_outlier = bool(index.data(Qt.UserRole + 1))
        bg_color = "#E5F4FD" if selected else ("#FFFDF5" if is_outlier else "#FFFFFF")
        border_color = "#258DCA" if selected or focused else ("#F59E0B" if is_outlier else "#DBE5EF")
        painter.setBrush(QColor(bg_color))
        painter.setPen(QColor(border_color))
        painter.drawRoundedRect(rect, 9, 9)
        right = rect.right() - 9
        font = painter.font()
        font.setPixelSize(11)
        painter.setFont(font)
        badges = [
            (chapter[4], "已下", "#E0F5E9", "#176449", 32),
            (chapter[7], "已译", "#E0F2FE", "#075985", 32),
            (chapter[8] != 2 and not is_outlier, "未读", "#FCE9EE", "#9F3450", 32),
            (is_outlier, "疑似错号", "#FEF3C7", "#B45309", 54),
        ]
        for show, label, background, ink, width in badges:
            if not show:
                continue
            badge = QRectF(right - width, rect.center().y() - 9, width, 18)
            painter.setBrush(QColor(background))
            painter.setPen(Qt.NoPen)
            painter.drawRoundedRect(badge, 9, 9)
            painter.setPen(QColor(ink))
            painter.drawText(badge, Qt.AlignCenter, label)
            right = badge.left() - 4
        font.setPixelSize(13)
        font.setBold(True)
        painter.setFont(font)
        painter.setPen(QColor("#64748B" if is_outlier else "#172B3D"))
        text_rect = QRectF(rect.left() + 12, rect.top(), max(1, right - rect.left() - 18), rect.height())
        label = chapter[1] or chapter[2]
        text = painter.fontMetrics().elidedText(label, Qt.ElideRight, int(text_rect.width()))
        painter.drawText(text_rect, Qt.AlignVCenter | Qt.AlignLeft, text)
        painter.restore()


class ChapterTiles(QListWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("chapterTiles")
        self.setViewMode(QListView.IconMode)
        self.setMovement(QListView.Static)
        self.setResizeMode(QListView.Adjust)
        self.setEditTriggers(QListView.NoEditTriggers)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.setUniformItemSizes(True)
        self.setItemDelegate(ChapterTileDelegate(self))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        width = max(1, self.viewport().width())
        columns = max(1, min(4, width // 200))
        self.setGridSize(QSize(max(1, width // columns - 5), 51))
