from random import Random

from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QColor, QFont, QImage, QLinearGradient, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QApplication


def landscape(painter, area, seed, paper, sky, ink):
    random = Random(seed)
    width, height = area.width(), area.height()
    painter.save()
    painter.setClipRect(area)
    painter.translate(area.topLeft())
    gradient = QLinearGradient(0, 0, width / 3, height)
    gradient.setColorAt(0, sky)
    gradient.setColorAt(1, paper)
    painter.fillRect(0, 0, width, height, gradient)
    painter.setPen(Qt.NoPen)
    painter.setBrush(paper)
    radius = width * 0.19
    painter.drawEllipse(QPointF(width * (0.27 + random.random() * 0.43), height * 0.33), radius, radius)
    for layer in range(4):
        mid = height * (0.5 + layer * 0.125)
        points = [QPointF(width * column / 10, mid - height * random.random() * 0.18) for column in range(11)]
        points.extend((QPointF(width, height), QPointF(0, height)))
        painter.setBrush(ink.lighter(165 - layer * 18))
        painter.drawPolygon(QPolygonF(points))
    for _ in range(48):
        x_pos = random.randrange(width)
        y_pos = random.randrange(max(1, height * 2 // 3), height)
        painter.setPen(QPen(ink.lighter(random.randrange(95, 170)), 1))
        painter.drawLine(x_pos, y_pos, min(width, x_pos + random.randrange(4, 30)), y_pos)
    painter.restore()


def cover_image(index, title):
    palettes = (("#F3DEA7", "#4A9B9E", "#214354"), ("#F5BC70", "#D75A45", "#3C2947"),
                ("#B8E4E8", "#5953A0", "#263752"), ("#F3EBD3", "#689B70", "#304B2C"),
                ("#F5CDD3", "#A25C86", "#302649"), ("#F1CEA3", "#728ABB", "#2E3D65"))
    paper, sky, ink = map(QColor, palettes[index % len(palettes)])
    image = QImage(312, 440, QImage.Format_RGB32)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    landscape(painter, image.rect(), index, paper, sky, ink)
    painter.setPen(ink)
    painter.setFont(QFont(QApplication.font().family(), 21, QFont.Bold))
    painter.fillRect(18, 20, 276, 66, paper)
    painter.drawText(QRect(28, 21, 256, 63), Qt.AlignVCenter | Qt.TextSingleLine, title)
    painter.setPen(paper)
    painter.setFont(QFont(QApplication.font().family(), 12, QFont.Bold))
    painter.drawText(QRect(20, 385, 272, 43), Qt.AlignVCenter, f"SKY PRESS   /   {index + 1:02}")
    painter.end()
    return image


def manga_page(page, translated=False):
    image = QImage(528, 730, QImage.Format_RGB32)
    image.fill(QColor("#FFFDF8"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    captions = ("沿着河流走，就会看见那座城。", "天亮以前，我们在这里等风。") if translated else (
        "川をたどれば、あの街が見える。", "夜明けまで、ここで風を待とう。")
    for index, panel in enumerate((QRect(23, 22, 482, 400), QRect(23, 433, 482, 242))):
        landscape(painter, panel, page * 3 + index, QColor("#F4F4F4"), QColor("#999C9D"), QColor("#464848"))
        painter.setPen(QPen(QColor("#252525"), 2))
        painter.setBrush(Qt.NoBrush)
        painter.drawRect(panel)
        bubble = QRect(panel.right() - 180 if (page + index) % 2 else panel.left() + 23,
                       panel.top() + 23, 156, 94)
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawEllipse(bubble)
        painter.setFont(QFont(QApplication.font().family(), 11))
        painter.drawText(bubble.adjusted(20, 12, -20, -12), Qt.AlignCenter | Qt.TextWrapAnywhere, captions[index])
    painter.setFont(QFont(QApplication.font().family(), 11, QFont.Bold))
    painter.drawText(QRect(23, 684, 482, 29), Qt.AlignCenter, str(page + 1))
    painter.end()
    return image
