from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QPushButton

from core.tasks import task_center
from ui.dialogs import DetailDialog
from ui.visuals import add_shadow


class DetailView(DetailDialog):
    back = Signal()

    def __init__(self, manga_id, queue, on_progress, parent=None):
        super().__init__(manga_id, parent, embedded=True)
        self.queue = queue
        self._resume_refresh = QTimer(self, singleShot=True, interval=150)
        self._resume_refresh.timeout.connect(on_progress)
        self.reading_progress_changed.connect(self._resume_refresh.start)
        back = QPushButton("←  返回书库")
        back.setProperty("flatTab", True)
        back.clicked.connect(self.back)
        self.layout().insertWidget(0, back, alignment=Qt.AlignLeft)
        add_shadow(self.active_progress, 18, 4, 34)
        self.queue.changed.connect(self._refresh_progress)
        self._refresh_progress()

    def _refresh_progress(self):
        active = [item for item in self.queue.snapshot(self.manga_id) if item.state == "running"]
        text = "   ·   ".join(f"{item.label} {int(100 * item.current / item.total)}%" if item.total else item.label
                             for item in active)
        self.active_progress.setText(text)
        self.active_progress.setVisible(bool(active))

    def dispose_when_idle(self):
        prefix = f"dialog:{self.manga_id}:"
        reader = getattr(self, "reader", None)
        if reader is not None and reader.isVisible():
            reader.close()
            if reader.isVisible():
                QTimer.singleShot(250, self, self.dispose_when_idle)
                return
        if any(key.startswith(prefix) for key in task_center.running_keys()):
            QTimer.singleShot(250, self, self.dispose_when_idle)
            return
        self.deleteLater()
