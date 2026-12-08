import re
import os
import json
import logging
import threading
from collections import OrderedDict
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QGraphicsView, QGraphicsScene,
                               QGraphicsPixmapItem, QApplication, QComboBox, QHBoxLayout,
                               QLabel, QPushButton, QMessageBox)
from PySide6.QtGui import QPixmap, Qt, QWheelEvent, QMouseEvent, QKeyEvent, QPainter
from PySide6.QtCore import Signal, QPoint, QTimer, QEvent, QRectF, QThread

from core.database import db
from core.tasks import resource_locks, task_center
from app.services.translation_state import STATE_FILE_NAME, iter_raw_images, load_page_states, save_page_states

logger = logging.getLogger("MangaReader")

_RETRANS_LOCK_OWNER = "阅读器单页重翻"
_VERTICAL_GAP = 8


class _SinglePageRetranslateThread(QThread):
    """阅读器后台单页/拼页双页重翻线程：持有全局翻译互斥锁，复用单个管线逐页覆盖并刷新。"""

    progress_signal = Signal(int, int)     # done_index(1-based), total
    done_signal = Signal(bool, str, int, int)   # ok, last_dst_path, failed_bubbles, pages_ok

    def __init__(self, targets, glossary: str = "",
                 lock_keys=None, parent=None):
        super().__init__(parent)
        # 兼容单页 (src, dst) 元组或 [(src, dst), ...] 列表
        if isinstance(targets, tuple) and len(targets) == 2 and isinstance(targets[0], str):
            self.targets = [targets]
        else:
            self.targets = list(targets or [])
        self.glossary = glossary or ""
        self.lock_keys = list(lock_keys or [])
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def run(self):
        last_dst = self.targets[-1][1] if self.targets else ""
        total_failed_bubbles = 0
        pages_ok = 0
        try:
            from core.saber.pipeline import get_shared_pipeline, release_gpu_memory
            import time as _time

            pipeline = get_shared_pipeline()
            total = len(self.targets)
            for idx, (src_path, dst_path) in enumerate(self.targets, 1):
                if self._cancel_event.is_set():
                    break
                self.progress_signal.emit(idx, total)
                os.makedirs(os.path.dirname(dst_path), exist_ok=True)
                stats = {}
                try:
                    ok = pipeline.process_image(
                        src_path, dst_path,
                        glossary=self.glossary, stats=stats,
                        cancel_check=self._cancel_event.is_set,
                    )
                except TypeError:
                    ok = pipeline.process_image(
                        src_path, dst_path,
                        glossary=self.glossary, stats=stats,
                    )
                if self._cancel_event.is_set():
                    break
                failed_bubbles = int(stats.get("failed_bubbles") or 0)
                total_failed_bubbles += failed_bubbles
                state_path = os.path.join(os.path.dirname(dst_path), STATE_FILE_NAME)
                states = load_page_states(state_path) or {}
                img_name = os.path.basename(dst_path)
                file_ok = bool(ok and os.path.isfile(dst_path))
                status = "ok" if (file_ok and failed_bubbles == 0) else ("partial" if ok else "failed")
                states[img_name] = {
                    "status": status, "attempts": 1,
                    "failed_bubbles": failed_bubbles, "updated": _time.time(),
                }
                save_page_states(state_path, states)
                if file_ok:
                    pages_ok += 1
                    last_dst = dst_path
            if not self._cancel_event.is_set():
                self.done_signal.emit(pages_ok > 0, last_dst, total_failed_bubbles, pages_ok)
        except Exception as err:      # noqa: BLE001
            if not self._cancel_event.is_set():
                logger.error("单页/双页重翻失败: %s", err, exc_info=True)
                self.done_signal.emit(False, last_dst, -1, pages_ok)
        finally:
            if self.lock_keys:
                resource_locks.release(self.lock_keys, owner=_RETRANS_LOCK_OWNER)
            try:
                from core.saber.pipeline import release_gpu_memory
                release_gpu_memory()
            except Exception:      # noqa: BLE001
                pass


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

    def __init__(self, scene, parent=None):
        super().__init__(scene, parent)
        self.setDragMode(QGraphicsView.ScrollHandDrag)
        self.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        self.click_pos = QPoint()
        self.vertical_scroll_mode = False

    def wheelEvent(self, event: QWheelEvent):
        if self.vertical_scroll_mode and not (event.modifiers() & Qt.ControlModifier):
            super().wheelEvent(event)
            return
        if event.angleDelta().y() > 0:
            self.scale(1.15, 1.15)
        else:
            self.scale(1 / 1.15, 1 / 1.15)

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
                 chapter_title=None, glossary="", start_page=0):
        super().__init__(parent)
        self.setWindowFlag(Qt.Window)

        self._window_state_restored = False
        self._save_geometry_timer = QTimer(self)
        self._save_geometry_timer.setSingleShot(True)
        self._save_geometry_timer.timeout.connect(self._save_window_state)

        self.raw_path = raw_path
        self.trans_path = trans_path
        self.chapter_title = chapter_title or ""
        self.glossary = glossary or ""
        self._retrans_thread = None
        self._closed_by_navigation = False
        self._vertical_items = []        # list of (QGraphicsPixmapItem, y_top, y_bottom)
        self._syncing_scroll = False

        saved_dir = str(db.get_setting("reader_direction", "rtl") or "rtl").strip().lower()
        self.read_direction = saved_dir if saved_dir in ("rtl", "ltr", "vertical") else "rtl"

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
        self.merge_gap = 0
        self.merge_offset = 1
        self._update_window_title()

        # UI 初始化
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)

        self.top_bar = QWidget()
        self.top_bar.setStyleSheet("background-color: #f0f0f0; border-bottom: 1px solid #ccc;")
        self.top_bar.setFixedHeight(40)
        top_layout = QHBoxLayout(self.top_bar)
        top_layout.setContentsMargins(10, 5, 10, 5)

        self.lbl_page = QLabel("页码:")
        self.combo_page = QComboBox()
        self.combo_page.setFocusPolicy(Qt.NoFocus)
        self.combo_page.currentIndexChanged.connect(self.on_page_selected)

        self.combo_direction = QComboBox()
        self.combo_direction.setFocusPolicy(Qt.NoFocus)
        self.combo_direction.addItem("从右向左 (日漫)", "rtl")
        self.combo_direction.addItem("从左向右 (常规)", "ltr")
        self.combo_direction.addItem("向下翻阅 (条漫)", "vertical")
        dir_idx = self.combo_direction.findData(self.read_direction)
        self.combo_direction.setCurrentIndex(dir_idx if dir_idx >= 0 else 0)
        self.combo_direction.setToolTip(
            "翻页方向设置：\n"
            "• 从右向左：左键 / ← 下一页，右键 / → 上一页\n"
            "• 从左向右：右键 / → 下一页，左键 / ← 上一页\n"
            "• 向下翻阅：滚轮连续滚动（Ctrl+滚轮缩放），左键 / ↓ 向下，右键 / ↑ 向上"
        )
        self.combo_direction.currentIndexChanged.connect(self.on_direction_changed)

        self.btn_merge_prev = QPushButton("与上一页拼页")
        self.btn_merge_prev.setFocusPolicy(Qt.NoFocus)
        self.btn_merge_prev.clicked.connect(self.merge_with_prev)

        self.btn_merge_next = QPushButton("与下一页拼页")
        self.btn_merge_next.setFocusPolicy(Qt.NoFocus)
        self.btn_merge_next.clicked.connect(self.merge_with_next)

        self.btn_merge_cancel = QPushButton("取消拼页")
        self.btn_merge_cancel.setFocusPolicy(Qt.NoFocus)
        self.btn_merge_cancel.clicked.connect(self.cancel_merge)

        self.btn_retranslate = QPushButton("🔄 重翻当前页")
        self.btn_retranslate.setFocusPolicy(Qt.NoFocus)
        self.btn_retranslate.setToolTip("仅重新翻译当前这一页并立即刷新（快捷键 R）")
        self.btn_retranslate.clicked.connect(self.retranslate_current_page)
        if not self.raw_path:
            self.btn_retranslate.setEnabled(False)

        self.lbl_mode = QLabel(f"当前: {'熟肉' if self.current_mode == 'trans' else '生肉'}")
        self.lbl_mode.setStyleSheet("font-weight: bold; color: #333;")

        top_layout.addWidget(self.lbl_page)
        top_layout.addWidget(self.combo_page)
        top_layout.addWidget(self.combo_direction)
        top_layout.addWidget(self.btn_merge_prev)
        top_layout.addWidget(self.btn_merge_next)
        top_layout.addWidget(self.btn_merge_cancel)
        top_layout.addWidget(self.btn_retranslate)
        top_layout.addStretch()
        top_layout.addWidget(self.lbl_mode)

        layout.addWidget(self.top_bar)

        self.scene = QGraphicsScene(self)
        self.view = ReaderView(self.scene, self)
        self.view.click_left.connect(self._on_view_left_click)
        self.view.click_right.connect(self._on_view_right_click)
        self.view.click_middle.connect(self.toggle_mode)
        self.view.verticalScrollBar().valueChanged.connect(self._on_vertical_scrolled)
        self.view.installEventFilter(self)

        layout.addWidget(self.view)

        self.pixmap_item_left = QGraphicsPixmapItem()
        self.pixmap_item_left.setTransformationMode(Qt.SmoothTransformation)
        self.scene.addItem(self.pixmap_item_left)

        self.pixmap_item_right = QGraphicsPixmapItem()
        self.pixmap_item_right.setTransformationMode(Qt.SmoothTransformation)
        self.pixmap_item_right.setVisible(False)
        self.scene.addItem(self.pixmap_item_right)

        self._restore_window_state()
        self._apply_direction_ui()

        self.update_page_combo()
        self.load_image()

    def eventFilter(self, obj, event):
        if obj is self.view and event.type() == QEvent.KeyPress:
            self.keyPressEvent(event)
            return True
        return super().eventFilter(obj, event)

    def _apply_direction_ui(self):
        is_vertical = (self.read_direction == "vertical")
        self.view.vertical_scroll_mode = is_vertical
        for btn in (self.btn_merge_prev, self.btn_merge_next, self.btn_merge_cancel):
            btn.setVisible(not is_vertical)
        if is_vertical:
            self.merge_mode = None

    def on_direction_changed(self):
        new_dir = str(self.combo_direction.currentData() or "rtl")
        if new_dir == self.read_direction:
            return
        self.read_direction = new_dir
        db.set_setting("reader_direction", new_dir)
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
            rect = QRectF()
            for item, _y1, _y2 in self._vertical_items:
                r = item.sceneBoundingRect()
                rect = rect.united(r) if rect.isValid() else r
            return rect
        rect = QRectF()
        if self.pixmap_item_left.isVisible() and not self.pixmap_item_left.pixmap().isNull():
            rect = self.pixmap_item_left.sceneBoundingRect()
        if self.pixmap_item_right.isVisible() and not self.pixmap_item_right.pixmap().isNull():
            right_rect = self.pixmap_item_right.sceneBoundingRect()
            rect = rect.united(right_rect) if rect.isValid() else right_rect
        return rect

    def _restore_window_state(self):
        raw = db.get_setting("reader_window_geometry", "")
        if not raw:
            return
        try:
            data = json.loads(raw)
            x = int(data.get("x"))
            y = int(data.get("y"))
            w = int(data.get("w"))
            h = int(data.get("h"))
        except Exception:
            return

        screen = QApplication.primaryScreen().availableGeometry()
        min_w, min_h = 200, 200
        w = max(min_w, min(w, screen.width()))
        h = max(min_h, min(h, screen.height()))

        x_min = screen.left()
        y_min = screen.top()
        x_max = max(x_min, screen.right() - w + 1)
        y_max = max(y_min, screen.bottom() - h + 1)
        x = max(x_min, min(x, x_max))
        y = max(y_min, min(y, y_max))

        self.setGeometry(x, y, w, h)
        self._window_state_restored = True

    def _schedule_save_window_state(self):
        self._save_geometry_timer.start(200)

    def _save_window_state(self):
        geo = self.geometry()
        data = {"x": int(geo.x()), "y": int(geo.y()), "w": int(geo.width()), "h": int(geo.height())}
        db.set_setting("reader_window_geometry", json.dumps(data, ensure_ascii=False))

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
        items = [f"第 {i+1} 页" for i in range(total)]
        self.combo_page.addItems(items)
        if 0 <= self.current_index < total:
            self.combo_page.setCurrentIndex(self.current_index)
        self.combo_page.blockSignals(False)

    def _emit_page_progress(self):
        if 0 <= self.current_index < len(self.images):
            self.page_changed.emit(self.current_index)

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

    def toggle_mode(self):
        if not self.raw_path or not self.trans_path:
            return

        target_mode = "trans" if self.current_mode == "raw" else "raw"
        target_path = self.trans_path if target_mode == "trans" else self.raw_path

        if not os.path.exists(target_path):
            logger.warning("切换失败，目录不存在: %s", target_path)
            return

        new_images = self._load_images_from_dir(target_path)
        if not new_images:
            logger.warning("切换失败，目录无图片: %s", target_path)
            return

        if self.current_index >= len(new_images):
            self.current_index = len(new_images) - 1

        self.images = new_images
        self.current_mode = target_mode
        self.lbl_mode.setText(f"当前: {'熟肉' if self.current_mode == 'trans' else '生肉'}")

        self.update_page_combo()
        self.load_image()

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

        lock_keys = ["translate"]
        if not resource_locks.acquire(lock_keys, owner=_RETRANS_LOCK_OWNER):
            conflict = resource_locks.conflict_for(lock_keys) or "翻译任务"
            QMessageBox.information(
                self, "翻译任务占用中",
                f"当前后台正在执行翻译任务（{conflict}），请稍后再试。",
            )
            return

        self.btn_retranslate.setEnabled(False)
        self.btn_retranslate.setText(f"⏳ 重翻中 (1/{len(targets)})..." if len(targets) > 1 else "⏳ 重翻中...")
        thread = _SinglePageRetranslateThread(
            targets, glossary=self.glossary, lock_keys=lock_keys, parent=self
        )
        thread.progress_signal.connect(self._on_retranslate_progress)
        thread.done_signal.connect(self._on_retranslate_done)
        self._retrans_thread = thread
        thread.start()

    def _on_retranslate_progress(self, current: int, total: int):
        if total > 1:
            self.btn_retranslate.setText(f"⏳ 重翻中 ({current}/{total})...")

    def _on_retranslate_done(self, ok: bool, dst_path: str, failed_bubbles: int, pages_ok: int = 1):
        self.btn_retranslate.setEnabled(True)
        self.btn_retranslate.setText("🔄 重翻当前页")
        if not ok:
            QMessageBox.warning(self, "重翻失败", "当前页重新翻译失败，请检查翻译 API 配置或网络状态。")
            return
        _page_cache.clear()
        if self.current_mode == "raw" and self.trans_path and os.path.isdir(self.trans_path):
            new_images = self._load_images_from_dir(self.trans_path)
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

        pixmaps = [QPixmap(p) for p in self.images]
        max_w = max((pm.width() for pm in pixmaps if not pm.isNull()), default=800)
        y = 0.0
        for pm in pixmaps:
            item = QGraphicsPixmapItem(pm)
            item.setTransformationMode(Qt.SmoothTransformation)
            x = (max_w - pm.width()) / 2.0 if not pm.isNull() else 0.0
            item.setPos(x, y)
            self.scene.addItem(item)
            h = float(pm.height()) if not pm.isNull() else 0.0
            self._vertical_items.append((item, y, y + h))
            y += h + _VERTICAL_GAP

        rect = self._current_content_rect()
        if rect.isValid():
            self.scene.setSceneRect(rect)
        self._update_window_title()
        self.combo_page.blockSignals(True)
        if 0 <= self.current_index < self.combo_page.count():
            self.combo_page.setCurrentIndex(self.current_index)
        self.combo_page.blockSignals(False)
        self._emit_page_progress()
        QTimer.singleShot(10, self._fit_vertical_and_scroll)

    def _fit_vertical_and_scroll(self):
        if self.read_direction != "vertical" or not self._vertical_items:
            return
        rect = self._current_content_rect()
        if not rect.isValid() or rect.width() <= 0:
            return
        vw = max(100, self.view.viewport().width() - 24)
        scale = vw / rect.width()
        self.view.resetTransform()
        self.view.scale(scale, scale)
        self._scroll_to_vertical_page(self.current_index)

    def _scroll_to_vertical_page(self, index: int):
        if not (0 <= index < len(self._vertical_items)):
            return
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
                self.pixmap_item_left.setPixmap(left_pm)
                self.pixmap_item_left.setPos(0, 0)
                self.pixmap_item_left.setVisible(True)

                self.pixmap_item_right.setPixmap(right_pm)
                self.pixmap_item_right.setPos(left_pm.width() + self.merge_gap, 0)
                self.pixmap_item_right.setVisible(True)
            else:
                self.pixmap_item_left.setPixmap(QPixmap())
                self.pixmap_item_left.setPos(0, 0)
                self.pixmap_item_left.setVisible(False)

                self.pixmap_item_right.setPixmap(pixmap)
                self.pixmap_item_right.setPos(0, 0)
                self.pixmap_item_right.setVisible(True)
        else:
            self.pixmap_item_left.setPixmap(pixmap)
            self.pixmap_item_left.setPos(0, 0)
            self.pixmap_item_left.setVisible(True)

            self.pixmap_item_right.setPixmap(QPixmap())
            self.pixmap_item_right.setPos(0, 0)
            self.pixmap_item_right.setVisible(False)

        rect = self._current_content_rect()
        if rect.isValid():
            self.scene.setSceneRect(rect)
        self._update_window_title()

        self.combo_page.blockSignals(True)
        self.combo_page.setCurrentIndex(self.current_index)
        self.combo_page.blockSignals(False)
        self._emit_page_progress()

        screen = QApplication.primaryScreen().availableGeometry()
        rect = self.scene.sceneRect()
        target_w = min(int(rect.width()) + 40, screen.width() - 100)
        target_h = min(int(rect.height()) + 80, screen.height() - 100)

        if not self._window_state_restored and (self.width() < 200 or self.height() < 200):
            self.resize(target_w, target_h)

        QTimer.singleShot(10, self.fit_image)
        QTimer.singleShot(60, self._prefetch_neighbors)

    def _prefetch_neighbors(self):
        for offset in (1, 2, -1, -2):
            index = self.current_index + offset
            if 0 <= index < len(self.images):
                try:
                    _page_cache.get(self.images[index])
                except Exception:      # noqa: BLE001
                    pass

    def fit_image(self):
        if self.read_direction == "vertical":
            self._fit_vertical_and_scroll()
            return
        rect = self._current_content_rect()
        if rect.isValid():
            self.view.fitInView(rect, Qt.KeepAspectRatio)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_image()
        self._schedule_save_window_state()

    def moveEvent(self, event):
        super().moveEvent(event)
        self._schedule_save_window_state()

    def closeEvent(self, event):
        try:
            if self._retrans_thread is not None and self._retrans_thread.isRunning():
                self._retrans_thread.cancel()
                self._retrans_thread.wait(3000)
            if not self._closed_by_navigation:
                self._emit_page_progress()
            self._save_window_state()
        finally:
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
