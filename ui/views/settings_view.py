from PySide6.QtWidgets import QVBoxLayout, QWidget

from ui.settings_dialog import SettingsDialog


class SettingsView(QWidget):
    def __init__(self, on_saved, parent=None):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.form = SettingsDialog(self, embedded=True)
        self.form.saved.connect(on_saved)
        layout.addWidget(self.form, 1)
