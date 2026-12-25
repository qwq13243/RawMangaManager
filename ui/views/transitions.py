from PySide6.QtCore import QEasingCurve, QEvent, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import QWidget


class _CanvasFade(QWidget):
    def __init__(self, page):
        super().__init__(page)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.NoFocus)
        self._opacity = 0.0
        self._animation = QVariantAnimation(self)
        self._animation.setStartValue(0.45)
        self._animation.setEndValue(0.0)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)
        self._animation.valueChanged.connect(self._set_opacity)
        self._animation.finished.connect(self.hide)
        page.installEventFilter(self)

    def play(self, milliseconds):
        self._animation.stop()
        self.setGeometry(self.parentWidget().rect())
        self._set_opacity(0.45)
        self.raise_()
        self.show()
        self._animation.setDuration(milliseconds)
        self._animation.start()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Resize:
            self.setGeometry(watched.rect())
        return False

    def _set_opacity(self, value):
        self._opacity = value
        self.update()

    def paintEvent(self, event):
        color = QColor("#F8FAFC")
        color.setAlphaF(self._opacity)
        painter = QPainter(self)
        painter.fillRect(event.rect(), color)
        painter.end()


def fade_in(widget, milliseconds=120):
    if not hasattr(widget, "_fade_overlay"):
        widget._fade_overlay = _CanvasFade(widget)
    widget._fade_overlay.play(milliseconds)
