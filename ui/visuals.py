from PySide6.QtCore import (QByteArray, Property, QEasingCurve, QPropertyAnimation, QRect, QRectF,
                            QSize, Qt, QVariantAnimation)
from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter, QPainterPath, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QCheckBox, QFrame, QGraphicsDropShadowEffect, QLabel, QSizePolicy


_ICON_PATHS = {
    "library": "M3 5h4v14H3zM8 5h4v14H8zM14 5l3-1 5 14-4 1z",
    "book": "M12 6c-3-2-6-2-9-1v13c3-1 6-1 9 1 3-2 6-2 9-1V5c-3-1-6-1-9 1zm0 0v13",
    "queue": "M12 3v12m-5-5 5 5 5-5M4 20h16",
    "sources": "M22 12a10 10 0 1 0-20 0 10 10 0 0 0 20 0zM2 12h20m-10-10c-5 5-5 15 0 20m0-20c5 5 5 15 0 20",
    "settings": "M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zm0-6 2 3 3 1 4 1-1 4v2l1 4-4 1-3 1-2 3-2-3-3-1-4-1 1-4v-2L3 7l4-1 3-1z",
    "search": "M16 10a6 6 0 1 0-12 0 6 6 0 0 0 12 0zm-1.5 4.5L21 21",
    "bookmark": "M6 3h12v18l-6-4-6 4z",
    "play": "M7 4l13 8-13 8z",
    "refresh": "M20 10a8 8 0 1 0 0 5m0-10v5h-5",
    "add": "M12 5v14M5 12h14",
    "delete": "M4 6h16M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7m4-7v7",
    "save": "M4 3h13l4 4v14H3V3zm3 0v6h10V3M7 21v-8h10v8",
    "stop": "M6 6h12v12H6z",
}


def line_icon(name, color="#345D78", size=17):
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24">'
           f'<path d="{_ICON_PATHS[name]}" fill="none" stroke="{color}" stroke-width="1.65"'
           f' stroke-linecap="round" stroke-linejoin="round"/></svg>')
    renderer = QSvgRenderer(QByteArray(svg.encode("ascii")))
    pixmap = QPixmap(size * 2, size * 2)
    pixmap.fill(Qt.transparent)
    painter = QPainter(pixmap)
    renderer.render(painter)
    painter.end()
    pixmap.setDevicePixelRatio(2)
    return QIcon(pixmap)


class ToggleSwitch(QCheckBox):
    track_width = 38
    track_height = 20
    label_offset = 48

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._position = 0.0
        self._animation = QVariantAnimation(self, duration=140, easingCurve=QEasingCurve.OutCubic)
        self._animation.valueChanged.connect(self._move_thumb)
        self.toggled.connect(self._animate)
        policy = QSizePolicy(QSizePolicy.Preferred, QSizePolicy.Minimum)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setCursor(Qt.PointingHandCursor)

    def _animate(self, checked):
        self._animation.stop()
        target = float(checked)
        if not self.isVisible():
            self._move_thumb(target)
            return
        self._animation.setStartValue(self._position)
        self._animation.setEndValue(target)
        self._animation.start()

    def _move_thumb(self, position):
        self._position = position
        self.update()

    def heightForWidth(self, width):
        bounds = self.fontMetrics().boundingRect(
            QRect(0, 0, max(1, width - self.label_offset), 1000), Qt.TextWordWrap, self.text())
        return max(self.track_height, bounds.height()) + 4

    def sizeHint(self):
        width = self.label_offset + self.fontMetrics().horizontalAdvance(self.text()) if self.text() else 40
        return QSize(width, self.heightForWidth(width))

    def minimumSizeHint(self):
        return QSize(min(140, self.sizeHint().width()), self.track_height + 4)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        top = (self.height() - self.track_height) / 2
        track = QRectF(1, top, self.track_width, self.track_height)
        painter.setPen(Qt.NoPen)
        painter.setOpacity(1 if self.isEnabled() else 0.55)
        painter.setBrush(QColor("#0EA5E9" if self.isChecked() else "#CBD5E1"))
        painter.drawRoundedRect(track, 10, 10)
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawEllipse(QRectF(3 + self._position * 18, top + 2, 16, 16))
        if self.hasFocus():
            painter.setPen(QColor("#0369A1"))
            painter.setBrush(Qt.NoBrush)
            painter.drawRoundedRect(track.adjusted(-0.5, -1, 1, 1), 11, 11)
        painter.setPen(QColor("#0F172A" if self.isEnabled() else "#475569"))
        painter.drawText(QRect(self.label_offset, 0, max(0, self.width() - self.label_offset), self.height()),
                         Qt.AlignVCenter | Qt.TextWordWrap | Qt.TextShowMnemonic, self.text())


def rounded_cover(pixmap, width, height, radius=10):
    dpr = 2
    image = QPixmap(width * dpr, height * dpr)
    image.fill(Qt.transparent)
    painter = QPainter(image)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setRenderHint(QPainter.SmoothPixmapTransform)
    painter.scale(dpr, dpr)
    bounds = QRectF(0, 0, width, height)
    shape = QPainterPath()
    shape.addRoundedRect(bounds, radius, radius)
    painter.setClipPath(shape)
    if pixmap.isNull():
        gradient = QLinearGradient(0, 0, width, height)
        gradient.setColorAt(0, QColor("#BAE6FD"))
        gradient.setColorAt(1, QColor("#E0E7FF"))
        painter.fillRect(bounds, gradient)
    else:
        scale = max(width / pixmap.width(), height / pixmap.height())
        drawn_width, drawn_height = pixmap.width() * scale, pixmap.height() * scale
        target = QRectF((width - drawn_width) / 2, (height - drawn_height) / 2, drawn_width, drawn_height)
        painter.drawPixmap(target, pixmap, QRectF(pixmap.rect()))
    painter.setClipping(False)
    painter.setPen(QColor(15, 23, 42, 18))
    painter.drawRoundedRect(bounds.adjusted(0.5, 0.5, -0.5, -0.5), radius - 0.5, radius - 0.5)
    painter.end()
    image.setDevicePixelRatio(dpr)
    return image


def add_shadow(widget, blur=18, offset=4, opacity=24):
    effect = QGraphicsDropShadowEffect(widget, blurRadius=blur)
    effect.setOffset(0, offset)
    effect.setColor(QColor(15, 23, 42, opacity))
    widget.setGraphicsEffect(effect)
    return effect


class EditorialPanel(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._artwork = ()

    def set_artwork(self, covers):
        self._artwork = tuple(self._soften(cover) for cover in covers if not cover.isNull())
        self.update()

    @staticmethod
    def _soften(cover):
        pixmap = QPixmap(50, 32)
        pixmap.fill(Qt.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        sample = cover.scaled(10, 10, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        painter.drawPixmap(pixmap.rect(), sample)
        mask = QLinearGradient(0, 0, pixmap.width(), 0)
        for stop, alpha in ((0, 0), (.25, 230), (.60, 255), (1, 0)):
            mask.setColorAt(stop, QColor(255, 255, 255, alpha))
        painter.setCompositionMode(QPainter.CompositionMode_DestinationIn)
        painter.fillRect(pixmap.rect(), mask)
        painter.end()
        return pixmap

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        bounds = QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75)
        clipping = QPainterPath()
        clipping.addRoundedRect(bounds, 14, 14)
        painter.setClipPath(clipping)
        tint = QLinearGradient(bounds.topLeft(), bounds.bottomRight())
        tint.setColorAt(0, QColor("#E1EFF6"))
        tint.setColorAt(0.5, QColor("#F7FAFE"))
        tint.setColorAt(1, QColor("#F2E8EE"))
        painter.fillRect(bounds, tint)
        if self._artwork:
            painter.setOpacity(0.32)
            width = bounds.width()
            for index, cover in enumerate(self._artwork):
                target = QRectF(bounds.left() + index * width / len(self._artwork) - width * 0.20,
                                bounds.top(), width, bounds.height())
                painter.drawPixmap(target, cover, QRectF(cover.rect()))
            painter.setOpacity(1)
        painter.setClipping(False)
        painter.setPen(QColor(255, 255, 255, 230))
        painter.drawPath(clipping)


class ShimmerLabel(QLabel):
    def __init__(self, text):
        super().__init__(text, alignment=Qt.AlignCenter)
        self._position = 0.0
        self._animation = QPropertyAnimation(self, b"position", self)
        self._animation.setDuration(900)
        self._animation.setLoopCount(-1)
        self._animation.setStartValue(0.0)
        self._animation.setEndValue(1.0)
        self._animation.setEasingCurve(QEasingCurve.InOutSine)
        self.setMinimumSize(235, 54)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)

    def _set_position(self, position):
        self._position = position
        self.update()

    position = Property(float, lambda self: self._position, _set_position)

    def showEvent(self, event):
        self._animation.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self._animation.stop()
        super().hideEvent(event)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        bounds = QRectF(self.rect()).adjusted(1, 1, -1, -1)
        track = self.width() * (self._position * 1.5 - .25)
        wash = QLinearGradient(track - 55, 0, track + 55, self.height() / 2)
        wash.setColorAt(0, QColor(248, 252, 255, 242))
        wash.setColorAt(.5, QColor(203, 236, 251, 249))
        wash.setColorAt(1, QColor(248, 252, 255, 242))
        painter.setBrush(wash)
        painter.setPen(QColor("#CAE4F2"))
        painter.drawRoundedRect(bounds, 14, 14)
        painter.end()
        super().paintEvent(event)
