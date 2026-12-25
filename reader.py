import re
import os
import json
import logging
from collections import OrderedDict
from tempfile import TemporaryDirectory
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QGraphicsView, QGraphicsScene,
                               QGraphicsPixmapItem, QApplication, QComboBox, QHBoxLayout,
                               QLabel, QPushButton, QMessageBox, QGridLayout, QMenu, QToolButton,
                               QSizePolicy, QButtonGroup, QGraphicsOpacityEffect,
                               QGraphicsDropShadowEffect)
from PySide6.QtGui import (QColor, QCursor, QIcon, QImageReader, QPixmap, Qt, QWheelEvent, QMouseEvent,
                           QKeyEvent, QPainter, QShortcut)
from PySide6.QtCore import (QEasingCurve, Signal, QSize, QPoint, QTimer, QEvent, QRect, QRectF,
                            QPropertyAnimation, Slot, QVariantAnimation)

from core.database import db
from core.tasks import JobKind, JobResult, JobSpec, JobThread, resource_locks, task_center, translate_lock_keys
from core.task_guard import core_task_guard
from app.services.translation_state import STATE_FILE_NAME, iter_raw_images, load_page_states, save_page_states
from ui.theme import build_global_qss, current
from ui.visuals import ShimmerLabel, line_icon

logger = logging.getLogger("MangaReader")

_RETRANS_LOCK_OWNER = "阅读器单页重翻"
_VERTICAL_GAP = 8


class _SinglePageRetranslateThread(JobThread):
    """阅读器后台单页/拼页双页重翻线程：持有全局翻译互斥锁，复用单个管线逐页覆盖并刷新。"""

    progress_signal = Signal(int, int)     # done_index(1-based), total
    done_signal = Signal(bool, str, int, int)   # ok, last_dst_path, failed_bubbles, pages_ok

    def __init__(self, targets, glossary: str = "", lock_keys=None, parent=None, token=None, manga_id=0):
        super().__init__(JobSpec(key=f"reader:{id(parent)}:translate", kind=JobKind.TRANSLATE,
                                 label="当前页重译", exclusive_group="translate",
                                 payload={"count": 1, "manga_ids": (manga_id,) if manga_id else ()}))
        self.setParent(parent)
        # 兼容单页 (src, dst) 元组或 [(src, dst), ...] 列表
        if isinstance(targets, tuple) and len(targets) == 2 and isinstance(targets[0], str):
            self.targets = [targets]
        else:
            self.targets = list(targets or [])
        self.glossary = glossary or ""
        self.lock_keys = list(lock_keys or [])
        self.token = token

    def cancel(self) -> None:
        self._cancel_event.set()

    def execute(self, ctx):
        last_dst = self.targets[-1][1] if self.targets else ""
        total_failed_bubbles = 0
        pages_ok = 0
        release_gpu = None
        try:
            from core.saber.pipeline import get_shared_pipeline, release_gpu_memory
            import time as _time

            release_gpu = release_gpu_memory
            pipeline = get_shared_pipeline()
            total = len(self.targets)
            for idx, (src_path, dst_path) in enumerate(self.targets, 1):
                if self._cancel_event.is_set():
                    break
                self.progress_signal.emit(idx, total)
                ctx.report(idx - 1, total, f"重译 {idx}/{total} 页")
                directory = os.path.dirname(dst_path)
                img_name = os.path.basename(dst_path)
                os.makedirs(directory, exist_ok=True)
                stats = {}
                with TemporaryDirectory(dir=directory, prefix=".retranslate-") as staging:
                    rendered = os.path.join(staging, img_name)
                    ok = pipeline.process_image(src_path, rendered, glossary=self.glossary, stats=stats,
                                                cancel_check=self._cancel_event.is_set)
                    if self._cancel_event.is_set():
                        break
                    failed_bubbles = int(stats.get("failed_bubbles") or 0)
                    total_failed_bubbles += failed_bubbles
                    file_ok = bool(ok and os.path.isfile(rendered)
                                   and (not failed_bubbles or stats.get("translated_ok", 0) > 0))
                    if (not file_ok or failed_bubbles) and os.path.isfile(dst_path):
                        continue
                    if file_ok:
                        os.replace(rendered, dst_path)
                state_path = os.path.join(directory, STATE_FILE_NAME)
                states = load_page_states(state_path) or {}
                status = ("partial" if failed_bubbles else "ok") if file_ok else "failed"
                states[img_name] = {
                    "status": status, "attempts": 1,
                    "failed_bubbles": failed_bubbles, "updated": _time.time(),
                }
                save_page_states(state_path, states)
                if file_ok:
                    pages_ok += 1
                    last_dst = dst_path
                    ctx.report(pages_ok, total, f"重译已生成 {pages_ok}/{total} 页")
            if not self._cancel_event.is_set():
                self.done_signal.emit(pages_ok > 0, last_dst, total_failed_bubbles, pages_ok)
            return JobResult(ok=not ctx.cancelled and pages_ok == total and total_failed_bubbles == 0,
                             summary=f"重译完成 {pages_ok}/{total} 页",
                             details={"cancelled": ctx.cancelled})
        except Exception as err:      # noqa: BLE001
            if not self._cancel_event.is_set():
                logger.error("单页/双页重翻失败: %s", err, exc_info=True)
                self.done_signal.emit(False, last_dst, -1, pages_ok)
            return JobResult(ok=False, error=str(err), details={"cancelled": ctx.cancelled})
        finally:
            try:
                if release_gpu is not None:
                    release_gpu()
            except Exception:      # noqa: BLE001
                logger.warning("释放重译显存失败", exc_info=True)
            finally:
                resource_locks.release(self.lock_keys, owner=_RETRANS_LOCK_OWNER)
                core_task_guard.release(self.token)


class PageCache:
    """按 (路径, mtime) 缓存 QPixmap：翻页/拼页/来回翻不再重复解码大图。"""

    def __init__(self, capacity: int = 8):
        self.capacity = capacity
        self._items = OrderedDict()
        self._quit_hooked = False

    def _ensure_quit_hook(self) -> None:
        if self._quit_hooked:
            return
        app = QApplication.instance()
        if app is not None:
            app.aboutToQuit.connect(self.clear)
            self._quit_hooked = True

    def get(self, path: str):
        self._ensure_quit_hook()
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            mtime = 0
        key = (path, mtime)
        cached = self._items.get(key)
        if cached is not None:
            self._items.move_to_end(key)
            return cached
        pixmap = QPixmap(path)
        if not pixmap.isNull():
            self._items[key] = pixmap
            while len(self._items) > self.capacity:
                self._items.popitem(last=False)
        return pixmap

    def clear(self) -> None:
        self._items.clear()


_page_cache = PageCache()


def natural_sort_key(s):
    return [int(text) if text.isdigit() else text.lower() for text in re.split(r'(\d+)', s)]


class ReaderView(QGraphicsView):
    click_left = Signal()
    click_right = Signal()
    click_middle = Signal()
    zoom_changed = Signal()

    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.click_pos = QPoint()
        self.vertical_scroll_mode = False
        self._rendering = False

    def set_rendering(self, rendering):
        self._rendering = rendering
        self.viewport().update()

    def drawForeground(self, painter, rect):
        super().drawForeground(painter, rect)
        if self._rendering:
            painter.save()
            painter.resetTransform()
            painter.fillRect(self.viewport().rect(), QColor(15, 23, 42, 26))
            painter.restore()

    def wheelEvent(self, event: QWheelEvent):
        if self.vertical_scroll_mode and not (event.modifiers() & Qt.ControlModifier):
            super().wheelEvent(event)
            return
        if event.angleDelta().y() > 0:
            self.scale(1.15, 1.15)
        else:
            self.scale(1 / 1.15, 1 / 1.15)
        self.zoom_changed.emit()

    def mousePressEvent(self, event: QMouseEvent):
        self.click_pos = event.pos()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent):
        super().mouseReleaseEvent(event)
        if (event.pos() - self.click_pos).manhattanLength() < 5:
            if event.button() == Qt.LeftButton:
                self.click_left.emit()
            elif event.button() == Qt.RightButton:
                self.click_right.emit()
            elif event.button() == Qt.MiddleButton:
                self.click_middle.emit()


class MangaReader(QWidget):
    finished_reading = Signal()
    prev_chapter_requested = Signal()
    page_changed = Signal(int)

    def __init__(self, images_or_dir, parent=None, raw_path=None, trans_path=None,
                 chapter_title=None, glossary="", start_page=0, manga_id=0, chapter_id=0, korean=False):
        super().__init__(parent)
        self.setWindowFlags(Qt.Window | Qt.WindowTitleHint | Qt.WindowSystemMenuHint
                            | Qt.WindowMinimizeButtonHint | Qt.WindowMaximizeButtonHint | Qt.WindowCloseButtonHint)

        self._maximized_before_fullscreen = False
        self._save_geometry_timer = QTimer(self)
        self._save_geometry_timer.setSingleShot(True)
        self._save_geometry_timer.timeout.connect(self._save_window_state)

        self.raw_path = raw_path
        self.trans_path = trans_path
        self.chapter_title = chapter_title or ""
        self.glossary = glossary or ""
        self.manga_id = int(manga_id or 0)
        self._korean = korean
        self._offset_key = f"vertical_offset_{chapter_id}" if chapter_id else ""
        self._restore_offset = bool(chapter_id)
        self._retrans_thread = None
        self._closed_by_navigation = False
        self._vertical_items = []        # list of (QGraphicsPixmapItem, y_top, y_bottom)
        self._syncing_scroll = False

        saved_dir = str(db.get_setting("reader_direction", "rtl") or "rtl").strip().lower()
        self.read_direction = saved_dir if saved_dir in ("rtl", "ltr", "vertical") else "rtl"

        if self.manga_id:
            self.read_direction = db.get_setting(f"direction_{self.manga_id}", self.read_direction)
        # 确定当前模式和图片列表
        if isinstance(images_or_dir, list):
            self.images = sorted(images_or_dir, key=natural_sort_key)
            if self.images and "Trans_" in self.images[0]:
                self.current_mode = "trans"
            else:
                self.current_mode = "raw"
        else:
            self.images = self._load_images_from_dir(images_or_dir)
            if self.trans_path and os.path.normpath(images_or_dir) == os.path.normpath(self.trans_path):
                self.current_mode = "trans"
            else:
                self.current_mode = "raw"

        if self.current_mode == "trans" and self.raw_path and self.trans_path:
            self.images = self._mixed_images()
        # 解析初始页码（支持 int 或 "last"）
        if not self.images:
            self.current_index = 0
        elif start_page == "last":
            self.current_index = len(self.images) - 1
        else:
            try:
                self.current_index = max(0, min(int(start_page or 0), len(self.images) - 1))
            except (TypeError, ValueError):
                self.current_index = 0

        self.merge_mode = None
        self.merge_offset = 1
        self._update_window_title()

        self.setStyleSheet(build_global_qss())
        self.setMinimumSize(640, 360)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.top_bar = QWidget(objectName="topbar")
        self.top_bar.setFixedHeight(current().reader_topbar_height)
        top_layout = QGridLayout(self.top_bar)
        top_layout.setContentsMargins(10, 2, 10, 2)
        top_layout.setColumnStretch(0, 1)
        top_layout.setColumnStretch(2, 1)
        left = QHBoxLayout()
        back = QPushButton("←")
        back.setToolTip("返回作品详情")
        back.setAccessibleName("返回作品详情")
        back.clicked.connect(self.close)
        left.addWidget(back)
        title = QLabel(self.chapter_title or "阅读器", objectName="sectionTitle", textFormat=Qt.PlainText)
        title.setToolTip(self.chapter_title)
        title.setMaximumWidth(420)
        title.setMinimumWidth(0)
        title.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        left.addWidget(title, 1)
        top_layout.addLayout(left, 0, 0)

        modes = QWidget(objectName="readerModes")
        mode_layout = QHBoxLayout(modes)
        mode_layout.setContentsMargins(3, 3, 3, 3)
        mode_layout.setSpacing(2)
        self.mode_buttons = {}
        self.mode_group = QButtonGroup(self)
        for mode, label in (("raw", "原图"), ("trans", "机翻")):
            toggle = QPushButton(label, checkable=True)
            toggle.setProperty("readerMode", True)
            toggle.setFocusPolicy(Qt.NoFocus)
            toggle.clicked.connect(lambda _=False, target=mode: self._select_mode(target))
            self.mode_group.addButton(toggle)
            mode_layout.addWidget(toggle)
            self.mode_buttons[mode] = toggle
        top_layout.addWidget(modes, 0, 1, Qt.AlignHCenter)

        right = QHBoxLayout()
        right.addStretch()
        self.btn_retranslate = QPushButton(line_icon("refresh"), "重新生成本页")
        self.btn_retranslate.setFocusPolicy(Qt.NoFocus)
        self.btn_retranslate.setToolTip("重新翻译当前页，快捷键 R")
        self.btn_retranslate.clicked.connect(self.retranslate_current_page)
        right.addWidget(self.btn_retranslate)
        self.btn_retranslate.setVisible(not self._korean)
        self.zoom_label = QLabel("100%", objectName="secondary", alignment=Qt.AlignCenter)
        self.zoom_label.setMinimumWidth(43)
        for label, factor, hint in (("−", 1 / 1.15, "缩小"), ("＋", 1.15, "放大")):
            if factor > 1:
                right.addWidget(self.zoom_label)
            button = QPushButton(label)
            button.setToolTip(hint)
            button.setAccessibleName(hint)
            button.setFocusPolicy(Qt.NoFocus)
            button.clicked.connect(lambda _=False, scale=factor: self._zoom_by(scale))
            right.addWidget(button)
        display = QToolButton(text="版式")
        display.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(display)
        menu.addAction("适合窗口", self.fit_image)
        menu.addAction("切换全屏（F11）", self.toggle_fullscreen)
        self._fullscreen_shortcut = QShortcut(Qt.Key_F11, self, self.toggle_fullscreen)
        self._fullscreen_shortcut.setAutoRepeat(False)
        self._exit_fullscreen_shortcut = QShortcut(Qt.Key_Escape, self, self.toggle_fullscreen)
        self._exit_fullscreen_shortcut.setEnabled(False)
        self.btn_merge_prev = menu.addAction("与上一页拼页", self.merge_with_prev)
        self.btn_merge_next = menu.addAction("与下一页拼页", self.merge_with_next)
        self.btn_merge_cancel = menu.addAction("取消拼页", self.cancel_merge)
        menu.addSeparator()
        for direction, text in (("rtl", "从右向左"), ("ltr", "从左向右"), ("vertical", "向下条漫")):
            action = menu.addAction(text)
            action.triggered.connect(lambda _=False, value=direction: self.combo_direction.setCurrentIndex(self.combo_direction.findData(value)))
        display.setMenu(menu)
        right.addWidget(display)
        top_layout.addLayout(right, 0, 2)
        layout.addWidget(self.top_bar)

        canvas = QWidget()
        canvas_layout = QGridLayout(canvas)
        canvas_layout.setContentsMargins(0, 0, 0, 0)
        canvas_layout.setRowStretch(0, 1)
        self.scene = QGraphicsScene(self)
        self.view = ReaderView(self.scene, self)
        self.view.setStyleSheet("background: qradialgradient(cx:0.5, cy:0.46, radius:0.74, "
                                "stop:0 #F7FAFE, stop:1 #E6EDF6); border: 0;")
        self.view.zoom_changed.connect(self._update_zoom)
        self.view.click_left.connect(self._on_view_left_click)
        self.view.click_right.connect(self._on_view_right_click)
        self.view.click_middle.connect(self.toggle_mode)
        self.view.verticalScrollBar().valueChanged.connect(self._on_vertical_scrolled)
        self.view.installEventFilter(self)
        canvas_layout.addWidget(self.view, 0, 0)
        self.render_overlay = ShimmerLabel("正在重新生成本页…")
        self.render_overlay.hide()
        canvas_layout.addWidget(self.render_overlay, 0, 0, Qt.AlignCenter)
        footer = QWidget(objectName="readerFooter")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(0, 0, 0, 12)
        self.page_bar = QWidget(objectName="readerPill")
        bar = QHBoxLayout(self.page_bar)
        bar.setContentsMargins(8, 4, 8, 4)
        bar.setSpacing(4)

        def add_arrow(arrow, action):
            button = QPushButton(arrow)
            button.setFocusPolicy(Qt.NoFocus)
            button.clicked.connect(action)
            bar.addWidget(button)
        add_arrow("‹", self._on_view_left_click)
        self.combo_page = QComboBox()
        self.combo_page.setFocusPolicy(Qt.NoFocus)
        self.combo_page.currentIndexChanged.connect(self.on_page_selected)
        bar.addWidget(self.combo_page)
        add_arrow("›", self._on_view_right_click)
        self._thumbnails = OrderedDict()
        self._thumb_buttons = []
        bar.addSpacing(6)
        for _ in range(5):
            thumb = QPushButton(checkable=True)
            thumb.setProperty("pageThumb", True)
            thumb.setFocusPolicy(Qt.NoFocus)
            thumb.setFixedSize(33, 41)
            thumb.setIconSize(QSize(27, 35))
            thumb.clicked.connect(lambda _=False, button=thumb: self.on_page_selected(button.property("pageIndex")))
            bar.addWidget(thumb)
            self._thumb_buttons.append(thumb)
        bar.addSpacing(6)
        self._layout_buttons = {}
        for mode, label in (("spread", "双页"), ("single", "单页"), ("vertical", "条漫")):
            button = QPushButton(label, checkable=True)
            button.setProperty("readerMode", True)
            button.setFocusPolicy(Qt.NoFocus)
            button.clicked.connect(lambda _=False, target=mode: self._select_layout(target))
            bar.addWidget(button)
            self._layout_buttons[mode] = button
        self.combo_direction = QComboBox()
        self.combo_direction.setFocusPolicy(Qt.NoFocus)
        for label, direction in (("从右向左", "rtl"), ("从左向右", "ltr"), ("向下条漫", "vertical")):
            self.combo_direction.addItem(label, direction)
        self.combo_direction.setCurrentIndex(max(0, self.combo_direction.findData(self.read_direction)))
        self.combo_direction.currentIndexChanged.connect(self.on_direction_changed)
        bar.addWidget(self.combo_direction)
        self.lbl_mode = QLabel(objectName="secondary")
        self.lbl_mode.setMaximumWidth(125)
        self.lbl_mode.setWordWrap(True)
        bar.addWidget(self.lbl_mode)
        bar.setAlignment(Qt.AlignCenter)
        footer_layout.addWidget(self.page_bar, 0, Qt.AlignHCenter)
        canvas_layout.addWidget(footer, 1, 0)
        self.page_bar.setMouseTracking(True)
        self.page_bar.installEventFilter(self)
        self._bar_effect = QGraphicsOpacityEffect(self.page_bar, opacity=1.0)
        self.page_bar.setGraphicsEffect(self._bar_effect)
        self._bar_fade = QPropertyAnimation(self._bar_effect, b"opacity", self)
        self._bar_fade.setDuration(220)
        self._bar_fade.setEasingCurve(QEasingCurve.OutCubic)
        self._bar_idle = QTimer(self, interval=3000, singleShot=True)
        self._bar_idle.timeout.connect(lambda: self._animate_bar(0.25))
        self._bar_idle.start()
        layout.addWidget(canvas, 1)
        self._refresh_mode_controls()

        self.pixmap_item_left = QGraphicsPixmapItem()
        self.pixmap_item_left.setTransformationMode(Qt.SmoothTransformation)
        self.scene.addItem(self.pixmap_item_left)

        self.pixmap_item_right = QGraphicsPixmapItem()
        self.pixmap_item_right.setTransformationMode(Qt.SmoothTransformation)
        self.pixmap_item_right.setVisible(False)
        self.scene.addItem(self.pixmap_item_right)
        shade = QGraphicsDropShadowEffect(blurRadius=20, color=QColor(15, 23, 42, 50))
        shade.setOffset(0, 5)
        self.pixmap_item_left.setGraphicsEffect(shade)

        self._fading_items = ()
        self._image_fade = QVariantAnimation(self, duration=180, startValue=0.35, endValue=1.0)
        self._image_fade.setEasingCurve(QEasingCurve.InOutQuad)
        self._image_fade.valueChanged.connect(self._set_image_opacity)
        self._image_fade.finished.connect(self._reset_image_fade)

        self._restore_window_state()
        self._apply_direction_ui()

        self.update_page_combo()
        self.load_image()

    def eventFilter(self, obj, event):
        if obj is getattr(self, "page_bar", None) and event.type() in (QEvent.Enter, QEvent.Leave):
            if event.type() == QEvent.Enter:
                self._bar_idle.stop()
                self._animate_bar(1.0)
            else:
                self._bar_idle.start()
        if obj is self.view and event.type() == QEvent.KeyPress:
            self.keyPressEvent(event)
            return True
        return super().eventFilter(obj, event)

    def _animate_bar(self, opacity):
        self._bar_fade.stop()
        self._bar_fade.setStartValue(self._bar_effect.opacity())
        self._bar_fade.setEndValue(opacity)
        self._bar_fade.start()

    def _zoom_by(self, factor):
        self.view.scale(factor, factor)
        self._update_zoom()

    def _select_layout(self, mode):
        if mode == "vertical":
            self.combo_direction.setCurrentIndex(self.combo_direction.findData("vertical"))
        else:
            if self.read_direction == "vertical":
                self.combo_direction.setCurrentIndex(self.combo_direction.findData(self._last_horizontal_direction))
            if mode == "spread":
                self.merge_with_next()
            else:
                self.cancel_merge()
        self._refresh_thumbnails()

    def _apply_direction_ui(self):
        is_vertical = (self.read_direction == "vertical")
        self.view.vertical_scroll_mode = is_vertical
        for btn in (self.btn_merge_prev, self.btn_merge_next, self.btn_merge_cancel):
            btn.setVisible(not is_vertical)
        if is_vertical:
            self.merge_mode = None
        else:
            self._last_horizontal_direction = self.read_direction

    def on_direction_changed(self):
        new_dir = str(self.combo_direction.currentData() or "rtl")
        if new_dir == self.read_direction:
            return
        self._last_horizontal_direction = getattr(self, "_last_horizontal_direction", "rtl")
        self.read_direction = new_dir
        db.set_setting(f"direction_{self.manga_id}" if self.manga_id else "reader_direction", new_dir)
        self._apply_direction_ui()
        self.load_image()
        self.view.setFocus()

    def _on_view_left_click(self):
        if self.read_direction == "ltr":
            self.prev_page()
        elif self.read_direction == "vertical":
            self._vertical_step(1)
        else:
            # rtl
            self.next_page()

    def _on_view_right_click(self):
        if self.read_direction == "ltr":
            self.next_page()
        elif self.read_direction == "vertical":
            self._vertical_step(-1)
        else:
            # rtl
            self.prev_page()

    def _update_window_title(self):
        total = len(self.images)
        page_part = f"{self.current_index + 1} / {total}" if total else "-"
        mode_part = "熟肉" if self.current_mode == "trans" else "生肉"
        if self.chapter_title:
            title = f"{self.chapter_title} - {page_part} ({mode_part})"
        else:
            title = f"{page_part} ({mode_part})"
        self.setWindowTitle(title)

    def _current_content_rect(self) -> QRectF:
        if self.read_direction == "vertical" and self._vertical_items:
            return self._strip_rect
        return self.pixmap_item_left.sceneBoundingRect() if self.pixmap_item_left.isVisible() else QRectF()

    def _restore_window_state(self):
        raw = db.get_setting("reader_window_geometry", "")
        try:
            data = json.loads(raw) if raw else {}
            geometry = QRect(*(int(data[key]) for key in ("x", "y", "w", "h")))
        except (KeyError, TypeError, ValueError, OverflowError):
            data, geometry = {}, QRect()

        screen = QApplication.screenAt(geometry.center()) if geometry.isValid() else None
        saved_screen = screen is not None
        if screen is None:
            owner = self.parentWidget() or QApplication.activeWindow()
            screen = owner.screen() if owner is not None else QApplication.screenAt(QCursor.pos())
        area = (screen or QApplication.primaryScreen()).availableGeometry()
        if not geometry.isValid():
            geometry.setSize(QSize(min(1280, round(area.width() * 0.85)), min(860, round(area.height() * 0.85))))
        width = min(area.width(), max(self.minimumWidth(), geometry.width()))
        height = min(area.height(), max(self.minimumHeight(), geometry.height()))
        geometry.setSize(QSize(width, height))
        if saved_screen:
            geometry.moveLeft(max(area.left(), min(geometry.left(), area.right() - width + 1)))
            geometry.moveTop(max(area.top(), min(geometry.top(), area.bottom() - height + 1)))
        else:
            geometry.moveCenter(area.center())
        self.setGeometry(geometry)
        if data.get("maximized") is True:
            self.setWindowState(Qt.WindowMaximized)

    def _schedule_save_window_state(self):
        if self.isVisible():
            self._save_geometry_timer.start(200)

    def _save_window_state(self):
        geometry = self.normalGeometry()
        if not geometry.isValid():
            return
        maximized = self._maximized_before_fullscreen if self.isFullScreen() else self.isMaximized()
        data = {"x": geometry.x(), "y": geometry.y(), "w": geometry.width(), "h": geometry.height(),
                "maximized": maximized}
        db.set_setting("reader_window_geometry", json.dumps(data, ensure_ascii=False))

    def toggle_fullscreen(self):
        if self.isFullScreen():
            if self._maximized_before_fullscreen:
                self.showMaximized()
            else:
                self.showNormal()
        else:
            self._maximized_before_fullscreen = self.isMaximized()
            self.showFullScreen()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.WindowStateChange and hasattr(self, "_exit_fullscreen_shortcut"):
            self._exit_fullscreen_shortcut.setEnabled(self.isFullScreen())
            self._schedule_save_window_state()

    def _load_images_from_dir(self, directory):
        if not directory or not os.path.exists(directory):
            return []
        valid_exts = ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif', '.tif', '.tiff')
        images = []
        try:
            files = os.listdir(directory)
            for f in files:
                full = os.path.join(directory, f)
                if os.path.isfile(full):
                    ext = os.path.splitext(f)[1].lower()
                    if ext in valid_exts:
                        if "Trans_" not in os.path.basename(f) and "Trans_" not in f.replace(directory, ""):
                            images.append(full)
                        elif "Trans_" in directory:
                            images.append(full)
        except Exception as e:
            logger.warning("Error loading images: %s", e)
        return sorted(images, key=natural_sort_key)

    def update_page_combo(self):
        self.combo_page.blockSignals(True)
        self.combo_page.clear()
        total = len(self.images)
        items = [f"{index + 1} / {total}" for index in range(total)]
        self.combo_page.addItems(items)
        if 0 <= self.current_index < total:
            self.combo_page.setCurrentIndex(self.current_index)
        self.combo_page.blockSignals(False)

    def _emit_page_progress(self):
        self._refresh_thumbnails()
        if 0 <= self.current_index < len(self.images):
            self.page_changed.emit(self.current_index)

    def _refresh_thumbnails(self):
        mode = "vertical" if self.read_direction == "vertical" else self.merge_mode or "single"
        for key, button in self._layout_buttons.items():
            button.setChecked(key == mode)
        count = len(self._thumb_buttons) if self.width() >= 710 else 0
        start = max(0, min(self.current_index - count // 2, len(self.images) - count))
        indices = list(range(start, min(len(self.images), start + count)))
        if self.read_direction == "rtl":
            indices.reverse()
        for slot, button in enumerate(self._thumb_buttons):
            button.setVisible(slot < len(indices))
            if slot >= len(indices):
                continue
            index = indices[slot]
            path = self.images[index]
            try:
                stamp = os.stat(path).st_mtime_ns
            except OSError:
                stamp = 0
            key = path, stamp
            if key not in self._thumbnails:
                image = QImageReader(path)
                image.setScaledSize(image.size().scaled(QSize(27, 35), Qt.KeepAspectRatio))
                self._thumbnails[key] = QIcon(QPixmap.fromImage(image.read()))
                if len(self._thumbnails) > 36:
                    self._thumbnails.popitem(last=False)
            self._thumbnails.move_to_end(key)
            button.setProperty("pageIndex", index)
            button.setIcon(self._thumbnails[key])
            button.setChecked(index == self.current_index)
            button.setToolTip(f"跳到第 {index + 1} 页")
            button.setAccessibleName(button.toolTip())

    def on_page_selected(self, index):
        if 0 <= index < len(self.images):
            self.current_index = index
            if self.read_direction == "vertical" and self._vertical_items:
                self._scroll_to_vertical_page(index)
                self._update_window_title()
                self._emit_page_progress()
            else:
                self.load_image()
            self.view.setFocus()

    def _mixed_images(self):
        from app.services.media import overlay
        return overlay(self._load_images_from_dir(self.raw_path),
                       self._load_images_from_dir(self.trans_path), self.trans_path)

    def toggle_mode(self):
        if not self.raw_path or not self.trans_path:
            return

        target_mode = "trans" if self.current_mode == "raw" else "raw"
        target_path = self.trans_path if target_mode == "trans" else self.raw_path

        if not os.path.exists(target_path):
            logger.warning("切换失败，目录不存在: %s", target_path)
            return

        new_images = self._mixed_images() if target_mode == "trans" else self._load_images_from_dir(target_path)
        if not new_images:
            logger.warning("切换失败，目录无图片: %s", target_path)
            return

        current_name = os.path.basename(self.images[self.current_index]).casefold() if self.images else ""
        self.current_index = next((index for index, path in enumerate(new_images)
                                   if os.path.basename(path).casefold() == current_name),
                                  min(self.current_index, len(new_images) - 1))

        self.images = new_images
        self.current_mode = target_mode
        self.lbl_mode.clear()
        self._refresh_mode_controls()

        self.update_page_combo()
        self.load_image()
        self._fade_in_images()

    def _fade_in_images(self):
        self._reset_image_fade()
        if self.read_direction == "vertical":
            visible = self.view.mapToScene(self.view.viewport().rect()).boundingRect()
            self._fading_items = tuple(item for item, _, _ in self._vertical_items
                                       if item.sceneBoundingRect().intersects(visible))
        else:
            self._fading_items = tuple(item for item in (self.pixmap_item_left, self.pixmap_item_right)
                                       if item.isVisible() and not item.pixmap().isNull())
        if self._fading_items:
            self._set_image_opacity(0.35)
            self._image_fade.start()

    def _set_image_opacity(self, opacity):
        for item in self._fading_items:
            item.setOpacity(opacity)

    def _reset_image_fade(self):
        self._image_fade.stop()
        self._set_image_opacity(1.0)
        self._fading_items = ()

    def _select_mode(self, target):
        if target != self.current_mode:
            self.toggle_mode()
        self.mode_buttons[self.current_mode].setChecked(True)

    def _refresh_mode_controls(self):
        for mode, path in (("raw", self.raw_path), ("trans", self.trans_path)):
            self.mode_buttons[mode].setEnabled(bool(self.images) if mode == self.current_mode
                                               else bool(self._load_images_from_dir(path)))
            self.mode_buttons[mode].setChecked(mode == self.current_mode)
        self.btn_retranslate.setEnabled(self.mode_buttons["raw"].isEnabled() and bool(self.raw_path))

    def _update_zoom(self):
        self.zoom_label.setText(f"{self.view.transform().m11():.0%}")

    def _resolve_retranslate_paths_for_index(self, index: int):
        """解析指定页索引对应的 (生肉原图路径, 熟肉目标路径)。"""
        if not (0 <= index < len(self.images)) or not self.raw_path:
            return None, None
        current_file = self.images[index]
        img_name = os.path.basename(current_file)
        if self.current_mode == "raw":
            src_path = current_file
        else:
            candidate = os.path.join(self.raw_path, img_name)
            if os.path.isfile(candidate):
                src_path = candidate
            else:
                matches = [p for p in iter_raw_images(self.raw_path)
                           if os.path.basename(p).casefold() == img_name.casefold()]
                src_path = matches[0] if matches else None
        if not src_path or not os.path.isfile(src_path):
            return None, None

        trans_dir = self.trans_path
        if not trans_dir:
            parent = os.path.dirname(self.raw_path)
            base = os.path.basename(self.raw_path)
            out_root = parent if os.path.basename(parent) == base else self.raw_path
            trans_dir = os.path.join(out_root, f"Trans_{base}")
            self.trans_path = trans_dir
        return src_path, os.path.join(trans_dir, os.path.basename(src_path))

    def _resolve_current_retranslate_paths(self):
        """解析当前显示页对应的 (生肉原图路径, 熟肉目标路径)。"""
        return self._resolve_retranslate_paths_for_index(self.current_index)

    def _resolve_visible_retranslate_targets(self):
        """解析当前屏幕上可见页面列表：普通模式 1 页，拼页模式返回当前拼在一起的两页（按页码顺序）。"""
        indices = [self.current_index]
        if self.merge_mode == "spread" and self.read_direction != "vertical":
            other = self.current_index + self.merge_offset
            if 0 <= other < len(self.images) and other != self.current_index:
                indices = sorted([self.current_index, other])
        targets = []
        seen = set()
        for idx in indices:
            src, dst = self._resolve_retranslate_paths_for_index(idx)
            if src and dst and src not in seen:
                targets.append((src, dst))
                seen.add(src)
        return targets

    def _active_external_translate_owner(self) -> str:
        """检查外部是否有翻译任务正在运行（防止 GPU 并发冲突与文件互相覆盖）。"""
        owner = resource_locks.owner("translate")
        if owner:
            return owner
        for key in task_center.running_keys():
            if "translate" in str(key).lower():
                return str(key)
        return ""

    def retranslate_current_page(self):
        if self._korean:
            return
        """后台重新翻译当前页（拼页模式下逐页重翻当前两页）并在完成后立刻刷新显示。"""
        if self._retrans_thread is not None and self._retrans_thread.isRunning():
            return
        busy = self._active_external_translate_owner()
        if busy:
            QMessageBox.information(
                self, "翻译任务占用中",
                f"当前后台正在执行翻译任务（{busy}）。\n"
                "为避免显存冲突与图片/状态文件互相覆盖，请等待当前翻译结束或先取消后再重翻当前页。",
            )
            return

        targets = self._resolve_visible_retranslate_targets()
        if not targets:
            QMessageBox.warning(self, "提示", "找不到当前页对应的生肉原图，无法重翻。")
            return

        token, running = core_task_guard.try_acquire(_RETRANS_LOCK_OWNER)
        if token is None:
            QMessageBox.information(self, "后台任务占用中", f"正在执行：{running}")
            return
        lock_keys = translate_lock_keys(self.manga_id)
        if not resource_locks.acquire(lock_keys, owner=_RETRANS_LOCK_OWNER):
            core_task_guard.release(token)
            conflict = resource_locks.conflict_for(lock_keys) or "翻译任务"
            QMessageBox.information(
                self, "翻译任务占用中",
                f"当前后台正在执行翻译任务（{conflict}），请稍后再试。",
            )
            return

        thread = _SinglePageRetranslateThread(
            targets, glossary=self.glossary, lock_keys=lock_keys, parent=self, token=token, manga_id=self.manga_id,
        )
        if not task_center.register(thread):
            resource_locks.release(lock_keys, owner=_RETRANS_LOCK_OWNER)
            core_task_guard.release(token)
            thread.deleteLater()
            return
        self.btn_retranslate.setEnabled(False)
        self.btn_retranslate.setText("正在重译…")
        self.render_overlay.setText("正在重新生成本页…")
        self.render_overlay.show()
        self.view.set_rendering(True)
        thread.progress_signal.connect(self._on_retranslate_progress)
        thread.done_signal.connect(self._on_retranslate_done)
        thread.finished.connect(self._clear_retranslate_feedback)
        self._retrans_thread = thread
        thread.start()

    def _on_retranslate_progress(self, current: int, total: int):
        self.render_overlay.setText(f"正在重新生成 · {current}/{total} 页")

    @Slot()
    def _clear_retranslate_feedback(self):
        self.render_overlay.hide()
        self.view.set_rendering(False)
        self.btn_retranslate.setText("重新生成本页")
        self._refresh_mode_controls()

    def _on_retranslate_done(self, ok: bool, dst_path: str, failed_bubbles: int, pages_ok: int = 1):
        self._clear_retranslate_feedback()
        if not ok:
            QMessageBox.warning(self, "重翻失败", "当前页重新翻译失败，请检查翻译 API 配置或网络状态。")
            return
        _page_cache.clear()
        if self.trans_path and os.path.isdir(self.trans_path):
            new_images = self._mixed_images()
            if new_images:
                target_name = os.path.basename(dst_path).casefold()
                idx = next((i for i, p in enumerate(new_images)
                            if os.path.basename(p).casefold() == target_name),
                           min(self.current_index, len(new_images) - 1))
                self.images = new_images
                self.current_mode = "trans"
                self.current_index = idx
                self.lbl_mode.setText("当前: 熟肉")
                self.update_page_combo()
        self.load_image()
        self._refresh_mode_controls()
        self._fade_in_images()
        page_note = f"已重翻 {pages_ok} 页" if pages_ok > 1 else "已重翻"
        if failed_bubbles > 0:
            self.lbl_mode.setText(f"当前: 熟肉（{page_note}，有 {failed_bubbles} 个气泡未翻出）")
        else:
            self.lbl_mode.setText(f"当前: 熟肉（{page_note}）")

    def merge_with_prev(self):
        if len(self.images) <= 1 or self.read_direction == "vertical":
            self.merge_mode = None
            return
        self.merge_mode = "spread"
        self.merge_offset = -1
        self.load_image()

    def merge_with_next(self):
        if len(self.images) <= 1 or self.read_direction == "vertical":
            self.merge_mode = None
            return
        self.merge_mode = "spread"
        self.merge_offset = 1
        self.load_image()

    def cancel_merge(self):
        self.merge_mode = None
        self.merge_offset = 1
        self.load_image()

    def _clear_vertical_items(self):
        for item, _y1, _y2 in self._vertical_items:
            self.scene.removeItem(item)
        self._vertical_items.clear()

    def _load_vertical_strip(self):
        """向下翻阅模式：把全章竖直拼接进 QGraphicsScene，按视口宽度自适应并支持平滑滚动。"""
        self.pixmap_item_left.setVisible(False)
        self.pixmap_item_right.setVisible(False)
        self._clear_vertical_items()

        sizes = [QImageReader(p).size() for p in self.images]
        max_w = max((size.width() for size in sizes if size.isValid()), default=800)
        y = 0.0
        for size in sizes:
            h = max(1, size.height())
            item = QGraphicsPixmapItem()
            item.setTransformationMode(Qt.SmoothTransformation)
            item.setPos((max_w-max(1, size.width())) / 2.0, y)
            self.scene.addItem(item)
            self._vertical_items.append((item, y, y + h))
            y += h + _VERTICAL_GAP
        self._strip_fitted = False
        self._strip_rect = QRectF(0, 0, max_w, y)
        self._hydrate(self.current_index)
        rect = self._current_content_rect()
        if rect.isValid():
            self.scene.setSceneRect(rect)
        self._update_window_title()
        self.combo_page.blockSignals(True)
        if 0 <= self.current_index < self.combo_page.count():
            self.combo_page.setCurrentIndex(self.current_index)
        self.combo_page.blockSignals(False)
        self._emit_page_progress()
        QTimer.singleShot(30, self, self._restore_vertical_position)

    def _restore_vertical_position(self):
        if self.isVisible():
            self._fit_vertical_and_scroll(restore=True)

    def _fit_vertical_and_scroll(self, restore=False):
        if self.read_direction != "vertical" or not self._vertical_items:
            return
        rect = self._current_content_rect()
        if not rect.isValid() or rect.width() <= 0:
            return
        index = self.current_index
        _, top, end = self._vertical_items[index]
        target = self.view.mapToScene(0, 0).y() if self._strip_fitted else top
        if restore and self._restore_offset and self._offset_key:
            self._restore_offset = False
            try:
                page, fraction = json.loads(db.get_setting(self._offset_key, "[]"))
                if page == index and -1 <= fraction <= 1:
                    target = top + fraction * (end - top)
            except (TypeError, ValueError, IndexError):
                pass
        self._syncing_scroll = True
        try:
            scale = max(100, self.view.viewport().width() - 24) / rect.width()
            self.view.resetTransform()
            self.view.scale(scale, scale)
            self._hydrate(index)
            sb = self.view.verticalScrollBar()
            sb.setValue(sb.value() + self.view.mapFromScene(0, target).y())
            self._strip_fitted = True
        finally:
            self._syncing_scroll = False

    def _scroll_to_vertical_page(self, index: int):
        if not (0 <= index < len(self._vertical_items)):
            return
        self._hydrate(index)
        item, y_top, _y_bottom = self._vertical_items[index]
        self._syncing_scroll = True
        try:
            self.view.ensureVisible(item.sceneBoundingRect().left(), y_top, 10, 10, 0, 0)
            # 对齐到该页顶部
            top_pt = self.view.mapFromScene(0, y_top)
            sb = self.view.verticalScrollBar()
            sb.setValue(sb.value() + top_pt.y())
        finally:
            self._syncing_scroll = False

    def _hydrate(self, index):
        if not self._vertical_items:
            return
        radius = self.view.viewport().height() / max(.01, self.view.transform().m22()) * 1.5
        _, top, bottom = self._vertical_items[index]
        for n, (item, y, end) in enumerate(self._vertical_items):
            if end >= top-radius and y <= bottom+radius:
                if item.pixmap().isNull():
                    item.setPixmap(QPixmap(self.images[n]))
            elif not item.pixmap().isNull():
                item.setPixmap(QPixmap())

    def _on_vertical_scrolled(self, _value: int):
        if self.read_direction != "vertical" or not self._vertical_items or self._syncing_scroll:
            return
        center_scene_y = self.view.mapToScene(0, self.view.viewport().height() // 3).y()
        new_idx = self.current_index
        for idx, (_item, y_top, y_bottom) in enumerate(self._vertical_items):
            if y_top <= center_scene_y <= y_bottom + _VERTICAL_GAP:
                new_idx = idx
                break
        if new_idx != self.current_index:
            self._hydrate(new_idx)
            self.current_index = new_idx
            self._update_window_title()
            self.combo_page.blockSignals(True)
            if 0 <= new_idx < self.combo_page.count():
                self.combo_page.setCurrentIndex(new_idx)
            self.combo_page.blockSignals(False)
            self._emit_page_progress()

    def _vertical_step(self, direction: int):
        """向下翻阅模式按 ↑/↓ 或左/右键：按视口步进滚动，到顶回上一话、到底进下一话。"""
        sb = self.view.verticalScrollBar()
        step = max(120, int(self.view.viewport().height() * 0.82))
        if direction > 0:
            if sb.value() >= sb.maximum() - 4:
                self._trigger_next_chapter()
            else:
                sb.setValue(min(sb.maximum(), sb.value() + step))
        else:
            if sb.value() <= sb.minimum() + 4:
                self._trigger_prev_chapter()
            else:
                sb.setValue(max(sb.minimum(), sb.value() - step))

    def load_image(self):
        self._reset_image_fade()
        if not (0 <= self.current_index < len(self.images)):
            return
        if self.read_direction == "vertical":
            self._load_vertical_strip()
            return

        self._clear_vertical_items()
        pixmap = _page_cache.get(self.images[self.current_index])

        if self.merge_mode == "spread":
            other_index = self.current_index + self.merge_offset
            if 0 <= other_index < len(self.images):
                other_pixmap = _page_cache.get(self.images[other_index])
                # RTL（从右向左）：后页在左、当前页在右；LTR（从左向右）：当前页在左、后页在右
                if self.read_direction == "ltr":
                    left_pm, right_pm = (pixmap, other_pixmap) if self.merge_offset >= 0 else (other_pixmap, pixmap)
                else:
                    left_pm, right_pm = (other_pixmap, pixmap) if self.merge_offset >= 0 else (pixmap, other_pixmap)
                pixmap = self._compose_spread(left_pm, right_pm)
        self.pixmap_item_left.setPixmap(pixmap)
        self.pixmap_item_left.setPos(0, 0)
        self.pixmap_item_left.setVisible(True)
        self.pixmap_item_right.setVisible(False)

        rect = self._current_content_rect()
        if rect.isValid():
            self.scene.setSceneRect(rect)
        self._update_window_title()

        self.combo_page.blockSignals(True)
        self.combo_page.setCurrentIndex(self.current_index)
        self.combo_page.blockSignals(False)
        self._emit_page_progress()

        QTimer.singleShot(10, self.fit_image)
        QTimer.singleShot(60, self._prefetch_neighbors)

    @staticmethod
    def _compose_spread(left, right):
        if left.isNull() or right.isNull():
            return right if left.isNull() else left
        height = max(left.height(), right.height())
        spread = QPixmap(left.width() + right.width(), height)
        spread.fill(Qt.transparent)
        painter = QPainter(spread)
        for page, origin in ((left, 0), (right, left.width())):
            target = QRect(origin, (height - page.height()) // 2, page.width(), page.height())
            painter.drawPixmap(target, page, page.rect())
        painter.end()
        return spread

    def _prefetch_neighbors(self):
        for offset in (1, 2, -1, -2):
            index = self.current_index + offset
            if 0 <= index < len(self.images):
                try:
                    _page_cache.get(self.images[index])
                except OSError as error:
                    logger.debug("Cannot prefetch neighbor page: %s", error)

    def fit_image(self):
        if self.read_direction == "vertical":
            self._fit_vertical_and_scroll()
            self._update_zoom()
            return
        rect = self._current_content_rect()
        if rect.isValid():
            self.view.fitInView(rect.adjusted(-rect.width() * .035, -rect.height() * .035,
                                              rect.width() * .035, rect.height() * .035), Qt.KeepAspectRatio)
            self._update_zoom()

    def showEvent(self, event):
        super().showEvent(event)
        QTimer.singleShot(0, self, self.fit_image)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "_thumb_buttons"):
            self._refresh_thumbnails()
        self.fit_image()
        self._schedule_save_window_state()

    def moveEvent(self, event):
        super().moveEvent(event)
        self._schedule_save_window_state()

    def closeEvent(self, event):
        if self._retrans_thread is not None and self._retrans_thread.isRunning():
            self._retrans_thread.cancel()
            event.ignore()
            QTimer.singleShot(150, self, self.close)
            return
        if not self._closed_by_navigation:
            if (self._offset_key and self.read_direction == "vertical"
                    and 0 <= self.current_index < len(self._vertical_items)):
                _, top, end = self._vertical_items[self.current_index]
                ratio = (self.view.mapToScene(0, 0).y() - top) / max(1, end-top)
                db.set_setting(self._offset_key, json.dumps([self.current_index, ratio]))
            self._emit_page_progress()
        self._save_geometry_timer.stop()
        self._save_window_state()
        super().closeEvent(event)

    def _trigger_next_chapter(self):
        self._closed_by_navigation = True
        self.finished_reading.emit()
        self.close()

    def _trigger_prev_chapter(self):
        self._closed_by_navigation = True
        self.prev_chapter_requested.emit()
        self.close()

    def next_page(self):
        if self.read_direction == "vertical":
            self._vertical_step(1)
            return

        if self.merge_mode == "spread":
            if self.current_index + 2 >= len(self.images):
                self._trigger_next_chapter()
                return
            self.current_index += 2
            self.load_image()
            return

        if self.current_index < len(self.images) - 1:
            self.current_index += 1
            self.load_image()
            return

        self._trigger_next_chapter()

    def prev_page(self):
        if self.read_direction == "vertical":
            self._vertical_step(-1)
            return

        if self.merge_mode == "spread":
            if self.current_index <= 0:
                self._trigger_prev_chapter()
                return
            self.current_index = max(0, self.current_index - 2)
            self.load_image()
            return

        if self.current_index > 0:
            self.current_index -= 1
            self.load_image()
            return

        self._trigger_prev_chapter()

    def keyPressEvent(self, event: QKeyEvent):
        key = event.key()
        if key == Qt.Key_F11 or (key == Qt.Key_Escape and self.isFullScreen()):
            if not event.isAutoRepeat():
                self.toggle_fullscreen()
            event.accept()
            return
        if self.read_direction == "vertical":
            if key in (Qt.Key_Down, Qt.Key_PageDown):
                self._vertical_step(1)
                return
            if key in (Qt.Key_Up, Qt.Key_PageUp):
                self._vertical_step(-1)
                return
            if key == Qt.Key_Right:
                self.next_page()
                return
            if key == Qt.Key_Left:
                self.prev_page()
                return
        elif self.read_direction == "rtl":
            if key in (Qt.Key_Left, Qt.Key_Down, Qt.Key_PageDown):
                self.next_page()
                return
            if key in (Qt.Key_Right, Qt.Key_Up, Qt.Key_PageUp):
                self.prev_page()
                return
        else:
            # ltr
            if key in (Qt.Key_Right, Qt.Key_Down, Qt.Key_PageDown):
                self.next_page()
                return
            if key in (Qt.Key_Left, Qt.Key_Up, Qt.Key_PageUp):
                self.prev_page()
                return

        if key == Qt.Key_Space:
            self.toggle_mode()
        elif key == Qt.Key_1:
            self.merge_with_prev()
        elif key == Qt.Key_2:
            self.merge_with_next()
        elif key == Qt.Key_3:
            self.cancel_merge()
        elif key == Qt.Key_R:
            self.retranslate_current_page()
        else:
            super().keyPressEvent(event)
