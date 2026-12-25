import os
import time
import logging
from PySide6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QLabel, 
                               QPushButton, QScrollArea, QGridLayout, QDialog, QMessageBox,
                               QButtonGroup, QLineEdit, QStackedWidget)
from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Slot
from PySide6.QtGui import QCursor, QKeySequence, QPixmap, QShortcut

from core.database import db
from core.db.models import MangaChapterSummary
from core.tasks import (JobKind, download_lock_keys, is_alive, resource_locks, task_center,
                        translate_lock_keys)
from core.workers import WorkerThread, BatchUpdateWorker
from core.task_guard import core_task_guard
from app.services.covers import CoverService
from app.services.queue_service import QueueService
from app.services.source_jobs import STARTUP_SYNC_KEY, start_initial_domain_sync
from app.services.source_service import SourceService
from app.services.tasks import (ChapterTask, Scope, TaskContext, TaskKind,
                                build_tasks, download_watermark, stale_downloaded,
                                to_translate_payloads)
from ui.i18n import tr
from core.utils import resolve_cover_path, guess_source_from_url, manga_folder_path
from ui.theme import Palette, card_style, current as current_theme
from ui.widgets import DraggableCard, MangaGridWidget
from ui.dialogs import AddMangaDialog
from ui.views.library_view import LibraryView
from ui.views.transitions import fade_in
from ui.visuals import add_shadow, line_icon, rounded_cover

# 注意：不要在这里 import 翻译链路（saber_api_client → pipeline → torch/transformers/manga_ocr），
# 它会让启动慢 9 秒左右；改成真正要翻译时再在函数内 import（见 start_next_trans_batch）。

_THEME = current_theme()
_METRICS = _THEME.metrics
_PALETTE: Palette = _THEME.palette

logger = logging.getLogger("manga.ui.main")


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("漫画管理器 v1.0.1")  # 添加窗口标题
        self.resize(1200, 800)  # 设置默认窗口大小
        self._core_task_token = None
        self._core_task_name = None
        self._core_task_parts = set()
        self._debug_ui = os.environ.get("MANGA_UI_DEBUG", "0") == "1"
        # 封面统一走应用服务（数据库 → 漫画目录 → 源站，一次一个）
        self._cover_service = CoverService(self)
        self._cover_service.coverReady.connect(self._on_cover_ready)
        self.init_ui()
        self.refresh_grid()  # 初始化时加载漫画网格
        self._startup_domains_synced = False
        task_center.job_finished.connect(self._on_startup_source_sync)
        # 不再在每次启动时自动查源站，需要时可在「源站管理」手动同步，避免干扰启动后的追更与下载
        self._startup_source_timer = QTimer(self, interval=2000, singleShot=True)
        self._startup_source_timer.timeout.connect(start_initial_domain_sync)
    
    def init_ui(self):
        self.is_user_dragging = False
        self.queue = QueueService(parent=self)
        self._pages = {}
        self._detail = None
        self._nav = {}

        central = QWidget(objectName="workspace")
        shell = QHBoxLayout(central)
        shell.setContentsMargins(0, 0, 0, 0)
        shell.setSpacing(0)
        self.setCentralWidget(central)
        sidebar = QWidget(objectName="sidebar")
        sidebar.setFixedWidth(_THEME.sidebar_width)
        navigation = QVBoxLayout(sidebar)
        navigation.setContentsMargins(10, 0, 10, 14)
        navigation.setSpacing(4)
        brand_bar = QWidget()
        brand_bar.setFixedHeight(_THEME.topbar_height)
        branding = QHBoxLayout(brand_bar)
        branding.setContentsMargins(4, 0, 0, 0)
        branding.setSpacing(5)
        mark = QLabel(objectName="brandMark", alignment=Qt.AlignCenter)
        mark.setPixmap(line_icon("book", "#FFFFFF").pixmap(QSize(17, 17), 2))
        mark.setFixedSize(25, 25)
        branding.addWidget(mark)
        branding.addWidget(QLabel("RawMangaManager", objectName="brand"), 1)
        navigation.addWidget(brand_bar)
        navigation.addSpacing(27)
        group = QButtonGroup(sidebar)
        for key, label in (("library", "书库总览"), ("queue", "下载管理"),
                           ("sources", "源站管理"), ("settings", "设置")):
            if key == "settings":
                navigation.addStretch()
            button = QPushButton(line_icon(key), label)
            button.setAccessibleName(label)
            button.setProperty("nav", True)
            button.setCheckable(True)
            button.clicked.connect(lambda _=False, name=key: self.navigate(name))
            group.addButton(button)
            navigation.addWidget(button)
            self._nav[key] = button
        shell.addWidget(sidebar)

        content = QVBoxLayout()
        content.setSpacing(0)
        topbar = QWidget(objectName="topbar")
        topbar.setFixedHeight(_THEME.topbar_height)
        top = QHBoxLayout(topbar)
        top.setContentsMargins(24, 0, 24, 0)
        self.library_search = QLineEdit(objectName="librarySearch")
        self.library_search.setPlaceholderText("搜索书库（Ctrl+K）")
        self.library_search.addAction(line_icon("search"), QLineEdit.LeadingPosition)
        self.library_search.setAccessibleName("搜索书库标题（中文 / 日文 / 罗马音）")
        self.library_search.setClearButtonEnabled(True)
        self.library_search.setMaximumWidth(420)
        self.library_search.textChanged.connect(self._search_library)
        top.addStretch()
        top.addWidget(self.library_search, 1)
        top.addStretch()
        self._search_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self._search_shortcut.activated.connect(self.library_search.setFocus)
        content.addWidget(topbar)
        body = QVBoxLayout()
        body.setContentsMargins(20, 12, 20, 8)
        self.stack = QStackedWidget()
        body.addWidget(self.stack, 1)
        content.addLayout(body, 1)
        shell.addLayout(content, 1)

        self.library = LibraryView()
        self.library.changed.connect(self.refresh_grid)
        self.library.resume.connect(self._resume_book)
        self._pages["library"] = self.library
        self.stack.addWidget(self.library)
        self._nav["library"].setChecked(True)

        header = self.library.actions
        self.source_health = QPushButton("○ 源站待检测")
        self.source_health.clicked.connect(lambda: self.navigate("sources"))
        header.addWidget(self.source_health)
        catch_up = QPushButton("检查并追更")
        catch_up.setProperty("primary", True)
        catch_up.clicked.connect(lambda: self.run_check_update(review=True))
        header.addWidget(catch_up)
        self.btn_check_update = QPushButton("检查更新")
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.addAction("一键追更（直接下载/翻译）", lambda: self.run_catch_up())
        menu.addAction("仅检查更新", lambda: self.run_check_update())
        menu.addAction("查看追更清单", self._review_releases)
        menu.addAction("书库体检", self._scan_library)
        self.btn_check_update.setText("更多")
        self.btn_check_update.setMenu(menu)
        header.addWidget(self.btn_check_update)
        self.btn_stop = QPushButton("停止任务")
        self.btn_stop.clicked.connect(self.stop_all_tasks)
        self.btn_stop.setEnabled(False)
        header.addWidget(self.btn_stop)
        subscribe = QPushButton("＋ 添加订阅")
        subscribe.clicked.connect(self.open_add)
        header.addWidget(subscribe)
        header.addWidget(self.library.sort)

        self.scroll = QScrollArea(widgetResizable=True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll.viewport().installEventFilter(self)
        self.container = MangaGridWidget()
        self.container.orderChanged.connect(self.on_drag_reorder)
        self.container.dragMovedSignal.connect(self.on_drag_move_preview)
        self.grid_layout = QGridLayout(self.container)
        self.grid_layout.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        self.grid_layout.setContentsMargins(0, 4, 0, 12)
        self.grid_layout.setSpacing(_METRICS.spacing)
        self.scroll.setWidget(self.container)
        self.library.body.addWidget(self.scroll, 1)
        self.lbl_dl_status = QLabel("下载：空闲", objectName="secondary")
        self.lbl_trans_status = QLabel("机翻：空闲", objectName="secondary")
        footer = QHBoxLayout()
        footer.addWidget(self.lbl_dl_status, 1)
        footer.addWidget(self.lbl_trans_status, 1)
        self.library.body.addLayout(footer)
        self.queue.changed.connect(self._queue_badge)
        self.library.refresh_recent()

    def _search_library(self):
        if self.stack.currentWidget() is not self.library:
            self.navigate("library")
        else:
            self.refresh_grid()

    def _queue_badge(self):
        count = sum(item.state in ("waiting", "running") for item in self.queue.snapshot())
        suffix = f"  ·  {count}" if count else ""
        self._nav["queue"].setText(f"下载管理{suffix}")

    def _source_health(self, statuses):
        unhealthy = any(item.status in ("error", "cooldown") for item in statuses)
        measured = any(item.status == "online" for item in statuses)
        label = "○ 域名已同步 · 待检测" if self._startup_domains_synced else "○ 源站待检测"
        if unhealthy:
            label = "● 部分源站异常"
        elif measured:
            label = "● 源站正常" if all(item.status in ("online", "unsupported") for item in statuses) else "● 部分源站正常"
        self.source_health.setText(label)
        color = _PALETTE.status_warn if unhealthy else _PALETTE.status_ok if measured else _PALETTE.text_muted
        self.source_health.setStyleSheet(f"border-color: {color};")

    @Slot(str, object)
    def _on_startup_source_sync(self, key, result):
        if key != STARTUP_SYNC_KEY or getattr(self, "_closing", False):
            return
        if not result.ok:
            logger.info("启动时未同步源站配置：%s", result.error or result.summary)
            return
        self._startup_domains_synced = True
        self._source_health(SourceService().list_sources())

    def _show_page(self, widget):
        if widget is self.stack.currentWidget():
            return
        self.stack.setCurrentWidget(widget)
        fade_in(widget)

    def navigate(self, key):
        if key not in self._pages:
            if key == "queue":
                from ui.views.download_view import DownloadView
                page = DownloadView(self.queue, self.stop_all_tasks, self.open_detail, self._resume_book,
                                    self._retry_book_job)
            elif key == "sources":
                from ui.views.source_view import SourceView
                page = SourceView()
                page.health_changed.connect(self._source_health)
                self._source_health(page.statuses)
            else:
                from ui.views.settings_view import SettingsView
                page = SettingsView(self.request_refresh)
            self._pages[key] = page
            self.stack.addWidget(page)
        self._nav[key].setChecked(True)
        self._show_page(self._pages[key])
        if key == "library":
            self.refresh_grid()
            self.library.refresh_recent()
        elif key == "queue":
            self._pages[key].refresh()
        elif key == "sources":
            self._pages[key].refresh()

    def _resume_book(self, manga_id, chapter_id=0):
        self.open_detail(manga_id)
        if self._detail is not None and self._detail.manga_id == manga_id:
            self._detail.resume_reading(chapter_id)

    def _retry_book_job(self, item):
        if len(item.manga_ids) != 1 or not item.chapter_ids:
            return
        manga_id = item.manga_ids[0]
        self.open_detail(manga_id)
        if self._detail is not None and self._detail.manga_id == manga_id:
            kind = TaskKind.DOWNLOAD if item.kind == JobKind.DOWNLOAD else TaskKind.TRANSLATE
            self._detail.retry_chapters(kind, item.chapter_ids)

    def run_server_check(self):
        # 移除服务器检测逻辑
        pass

    def update_server_status(self, is_alive):
        # 移除服务器状态更新逻辑
        pass

    def resizeEvent(self, event):
        # 窗口大小改变时重新排布网格
        self.reflow_grid()
        super().resizeEvent(event)

    def eventFilter(self, obj, event):
        if hasattr(self, "scroll") and obj is self.scroll.viewport() and event.type() == QEvent.Resize:
            QTimer.singleShot(0, self, self.reflow_grid)
        return super().eventFilter(obj, event)

    def showEvent(self, event):
        super().showEvent(event)
        # 确保窗口显示后立即重新排布，适配初始大小
        QTimer.singleShot(0, self, self.reflow_grid)

    def request_refresh(self):
        if not hasattr(self, '_refresh_timer'):
            self._refresh_timer = QTimer(self)
            self._refresh_timer.setSingleShot(True)
            self._refresh_timer.timeout.connect(self.refresh_grid)
        # 如果 500 毫秒内有新的刷新请求，计时器会重置，避免高频全量重绘
        self._refresh_timer.start(500)

    def _dbg(self, msg: str) -> None:
        if self._debug_ui:
            logger.info("%s", msg)

    def _on_card_drag_started(self, mid):
        self.is_user_dragging = True
        self._dbg(f"[UI][{time.strftime('%H:%M:%S')}] dragStarted mid={mid}")

    def _on_card_drag_finished(self, mid):
        self.is_user_dragging = False
        self._dbg(f"[UI][{time.strftime('%H:%M:%S')}] dragFinished mid={mid}")
        self.request_refresh()

    def _acquire_core_task(self, task_name):
        token, busy = core_task_guard.try_acquire(task_name)
        if token is None:
            QMessageBox.information(self, "提示", f"当前有任务正在执行：{busy}")
            return None
        self._core_task_token = token
        self._core_task_name = task_name
        return token

    def _release_core_task(self):
        if core_task_guard.release(getattr(self, "_core_task_token", None)):
            self._core_task_token = None
            self._core_task_name = None
            self._core_task_parts = set()

    def _release_catchup_locks(self):
        """释放一键追更占用的全局下载/翻译资源锁。"""
        for keys in getattr(self, "_catchup_lock_keys", []) or []:
            resource_locks.release(keys)
        self._catchup_lock_keys = []

    def _new_catchup_generation(self):
        """开一代新的追更任务；旧一代线程的 finished 回调会被忽略。

        没有这个代次判断时：点了"停止任务"之后停下来的老线程会触发
        `_mark_core_task_part_done`，进而把**新任务**的核心令牌给释放掉，
        于是新任务刚开就被别的任务当成"没在跑"，用户看起来就是"停止之后点什么都不对"。
        """
        self._catchup_seq = getattr(self, "_catchup_seq", 0) + 1
        return self._catchup_seq

    def _mark_core_task_part_done(self, part_name, seq=None):
        if getattr(self, "_core_task_name", None) != "一键追更":
            return
        if seq is not None and seq != getattr(self, "_catchup_seq", None):
            return                      # 上一代任务的收尾，忽略
        if part_name in self._core_task_parts:
            self._core_task_parts.remove(part_name)
        if not self._core_task_parts:
            self._release_catchup_locks()
            self._release_core_task()
            self.btn_stop.setEnabled(False)

    def stop_all_tasks(self):
        """在界面线程请求取消，由工作线程的 finished 信号释放锁。"""
        if self._core_task_name == "书库体检":
            self._scan_worker.cancel()
        elif self._core_task_name == "检查更新":
            if is_alive(getattr(self, "update_worker", None)):
                self.update_worker.cancel()
                self.lbl_dl_status.setText("更新情况: 正在停止…")
        elif self._core_task_name == "一键追更":
            self._catchup_stopping = True
            if hasattr(self, "pending_trans_tasks"):
                self.pending_trans_tasks.clear()
            if hasattr(self, "_catchup_queued_trans_ids"):
                self._catchup_queued_trans_ids.clear()
            if "trans" not in self._core_task_parts:
                self.lbl_trans_status.setText("翻译情况: 已清空待翻译队列")
            if self._core_task_parts:
                for name, part, label in (
                    ("catchup_dl_worker", "dl", self.lbl_dl_status),
                    ("catchup_trans_worker", "trans", self.lbl_trans_status),
                ):
                    if part not in self._core_task_parts:
                        continue
                    worker = getattr(self, name, None)
                    if is_alive(worker):
                        worker.cancel()
                        label.setText("正在停止…")
                    else:
                        self._mark_core_task_part_done(part, self._catchup_seq)
        self.btn_stop.setEnabled(False)

    def show_context_menu(self, pos, mid):
        from PySide6.QtWidgets import QMenu
        self._dbg(f"[UI][{time.strftime('%H:%M:%S')}] contextMenu mid={mid} pos={pos.x()},{pos.y()}")
        menu = QMenu(self)
        
        menu.addAction("置顶", lambda: self.move_manga(mid, 'first'))
        menu.addAction("前移", lambda: self.move_manga(mid, 'prev'))
        menu.addAction("后移", lambda: self.move_manga(mid, 'next'))
        menu.addAction("置底", lambda: self.move_manga(mid, 'last'))
        
        menu.exec(QCursor.pos())

    def on_drag_move_preview(self, source_id, pos):
        if not self.library.allow_reorder or self.library_search.text().strip():
            return
        if not hasattr(self, 'current_cards') or not self.current_cards:
            return
            
        # 计算目标索引
        width = self.scroll.viewport().width() - 30
        card_width = _METRICS.card_w
        spacing = _METRICS.spacing
        col_count = max(1, (width + spacing) // (card_width + spacing))
        
        row_height = _METRICS.row_height
        col_width = card_width + spacing
        
        target_row = max(0, pos.y() // row_height)
        target_col = max(0, pos.x() // col_width)
        
        if target_col >= col_count:
            target_col = col_count - 1
            
        target_index = target_row * col_count + target_col
        
        if target_index >= len(self.current_cards):
            target_index = len(self.current_cards) - 1
            
        # 找到当前拖拽的卡片在 current_cards 中的位置
        source_idx = -1
        for i, card in enumerate(self.current_cards):
            if card.manga_id == source_id:
                source_idx = i
                break
                
        if source_idx == -1 or source_idx == target_index:
            return
            
        # 在列表中移动
        card = self.current_cards.pop(source_idx)
        self.current_cards.insert(target_index, card)
        
        # 重新排布网格以实现让位效果
        self.reflow_grid()

    def on_drag_reorder(self, source_id, pos):
        if not self.library.allow_reorder or self.library_search.text().strip():
            return
        self._dbg(f"[UI][{time.strftime('%H:%M:%S')}] dragDrop source_id={source_id} pos={pos.x()},{pos.y()}")
        # 1. 获取当前列表
        mangas = [list(m) for m in db.get_all_manga()]
        
        # 2. 找到源的索引
        source_idx = -1
        for i, m in enumerate(mangas):
            if m[0] == source_id:
                source_idx = i
                break
        
        if source_idx == -1: return
        
        # 3. 计算目标索引 (基于坐标)
        # 注意：需要与 reflow_grid 的逻辑保持一致（尺寸统一来自 ui.theme）
        width = self.scroll.viewport().width() - 30
        card_width = _METRICS.card_w
        spacing = _METRICS.spacing
        col_count = max(1, (width + spacing) // (card_width + spacing))
        
        # 估算行高和列宽 (含间距)
        row_height = _METRICS.row_height
        col_width = card_width + spacing
        
        # 考虑 grid layout 的默认 margin (通常为9-11，这里忽略或粗略处理)
        # 如果 pos 在 margin 内，整除结果为 0，符合预期
        target_row = max(0, pos.y() // row_height)
        target_col = max(0, pos.x() // col_width)
        
        # 限制列索引不超过当前列数
        if target_col >= col_count:
            target_col = col_count - 1
            
        target_index = target_row * col_count + target_col
        
        # 限制最大索引
        if target_index >= len(mangas):
            target_index = len(mangas) - 1
        
        if source_idx == target_index: return
        
        # 4. 移动元素
        item = mangas.pop(source_idx)
        mangas.insert(target_index, item)
        self._dbg(f"reorder source_idx={source_idx} target_index={target_index} col_count={col_count}")
        
        # 5. 更新数据库排序
        db.update_manga_order_bulk([m[0] for m in mangas])
        self.refresh_grid()

    def move_manga(self, manga_id, direction):
        self._dbg(f"[UI][{time.strftime('%H:%M:%S')}] move_manga id={manga_id} dir={direction}")
        # 1. 获取当前列表（已排序）
        # 注意：fetchall返回的是 tuple list，转为 list of list 以便修改
        mangas = [list(m) for m in db.get_all_manga()]
        
        # 2. 找到当前漫画的索引
        idx = -1
        for i, m in enumerate(mangas):
            if m[0] == manga_id:
                idx = i
                break
        
        if idx == -1: return

        # 3. 计算目标索引并执行移动
        current_item = mangas.pop(idx)
        
        if direction == 'first':
            mangas.insert(0, current_item)
        elif direction == 'last':
            mangas.append(current_item)
        elif direction == 'prev':
            new_idx = max(0, idx - 1)
            mangas.insert(new_idx, current_item)
        elif direction == 'next':
            new_idx = min(len(mangas), idx + 1)
            mangas.insert(new_idx, current_item)

        # 4. 更新所有漫画的 sort_order（单事务，避免 N 次落盘）
        db.update_manga_order_bulk([m[0] for m in mangas])
        self.refresh_grid()

    def refresh_grid(self):
        # 如果用户正在拖拽，暂停刷新以防崩溃或冲突
        if getattr(self, 'is_user_dragging', False):
            self._dbg(f"[UI][{time.strftime('%H:%M:%S')}] refresh_grid skipped (is_user_dragging=True)")
            return

        mangas = db.get_all_manga()
        summaries = db.repos.chapters.summarize_all_manga()
        empty_summary = MangaChapterSummary()
        query = self.library_search.text().strip().casefold()
        if query:
            mangas = [row for row in mangas if any(query in str(value or "").casefold()
                      for value in (row.title_zh, row.title_jp, row.title_romaji))]
        selected_filter = self.library.filters.checkedId()
        if selected_filter == 1:
            mangas = [row for row in mangas if row.following]
        elif selected_filter == 2:
            mangas = [row for row in mangas if summaries.get(row.id, empty_summary).unread_count]
        sort = self.library.sort.currentIndex()
        if sort == 1:
            mangas.sort(key=lambda row: (row.last_updated_at, row.id), reverse=True)
        elif sort == 2:
            mangas.sort(key=lambda row: row.display_title.casefold())
        ids = [m[0] for m in mangas]
        self._dbg(f"[UI][{time.strftime('%H:%M:%S')}] refresh_grid manga_ids={ids}")

        target_width = _METRICS.cover_w
        target_height = _METRICS.cover_h
        missing_cover_tasks = []
        
        # 漫画集合没变时只更新已有卡片的内容，不再整批销毁重建（重建会重解码所有封面，很慢）
        # 注意：必须按 manga_id 配对，不能按位置配对 —— 拖拽预览会重排 current_cards，
        # 如果拖拽没有真正落下（松手在网格外），顺序就会和数据库不一致，按位置配对会把 A 的数据写到 B 卡片上。
        cards_by_id = {}
        for card in getattr(self, 'current_cards', []) or []:
            cards_by_id[getattr(card, 'manga_id', None)] = card
        reuse_cards = (len(cards_by_id) == len(ids)
                       and all(m_id in cards_by_id for m_id in ids))
        
        if reuse_cards:
            ordered_cards = []
            for m_data in mangas:
                card = cards_by_id[m_data[0]]
                state = self._compute_card_state(m_data, summaries.get(m_data.id, empty_summary))
                self._apply_card_state(card, state)
                if not state['cover']:
                    self._collect_missing_cover(m_data, missing_cover_tasks)
                ordered_cards.append(card)
            # 卡片顺序对齐数据库顺序（拖拽没落下的情况会回到正常顺序）
            self.current_cards = ordered_cards
            self._grid_manga_ids = ids
            self.reflow_grid()
            self._schedule_cover_fetch(missing_cover_tasks)
            return

        # 漫画增删过：需要重建卡片
        while self.grid_layout.count():
            item = self.grid_layout.takeAt(0)
            if item.widget(): 
                item.widget().deleteLater()
        
        # 重置卡片列表
        self.current_cards = []
        
        for m_data in mangas:
            m_id = m_data[0]
            state = self._compute_card_state(m_data, summaries.get(m_id, empty_summary))
            if not state['cover']:
                self._collect_missing_cover(m_data, missing_cover_tasks)

            card = DraggableCard(m_id, self.container)
            # 连接拖拽信号，管理刷新锁
            card.dragStarted.connect(lambda mid=m_id: self._on_card_drag_started(mid))
            card.dragFinished.connect(lambda mid=m_id: self._on_card_drag_finished(mid))
            
            # 【修复】使用 setFixedSize 强制锁死尺寸，防止按钮内部布局被压扁
            card.setFixedSize(_METRICS.card_w, _METRICS.card_h)
            # 添加右键菜单支持
            card.setContextMenuPolicy(Qt.CustomContextMenu)
            # 使用默认参数捕获循环变量
            card.customContextMenuRequested.connect(lambda pos, mid=m_id: self.show_context_menu(pos, mid))

            card.setStyleSheet(card_style(_THEME, _PALETTE.border_done))
            
            v_layout = QVBoxLayout(card)
            v_layout.setContentsMargins(0, 0, 0, 0)
            v_layout.setSpacing(3)
            v_layout.setAlignment(Qt.AlignTop)
            
            cover_slot = QWidget()
            cover_slot.setFixedSize(_METRICS.card_w, target_height + 2 * _METRICS.cover_padding)
            lbl_img = QLabel(cover_slot)
            lbl_img.setAlignment(Qt.AlignCenter)
            lbl_img.setFixedSize(target_width, target_height)
            lbl_img.move(_METRICS.cover_padding, 10)
            add_shadow(lbl_img, 14, 4, 26)
            
            card._cover_size = (target_width, target_height)
            self._apply_card_cover(lbl_img, state['cover'], target_width, target_height)
            badge = QLabel(cover_slot, objectName="unread", alignment=Qt.AlignCenter)
            badge.hide()
            add_shadow(badge, 6, 2, 36)
            card.set_cover_art(lbl_img, badge)

            v_layout.addWidget(cover_slot)
            card._title_label = QLabel(objectName="coverTitle", textFormat=Qt.PlainText)
            card._progress_label = QLabel(objectName="coverMetadata", textFormat=Qt.PlainText)
            for label in (card._title_label, card._progress_label):
                label.setFixedWidth(target_width)
                v_layout.addWidget(label, 0, Qt.AlignHCenter)
            self._apply_card_state(card, state, initialize=True)

            for w in card.findChildren(QWidget):
                if w is not card:
                    w.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            
            card.clicked.connect(lambda checked, mid=m_id: self.open_detail(mid))
            
            # 将卡片加入列表，而不是直接计算坐标加入布局
            self.current_cards.append(card)
        
        self._grid_manga_ids = ids
        # 初始排布
        self.reflow_grid()
        
        # 缺封面的漫画：等界面先画出来，再一张一张去源站补（不阻塞启动）
        self._schedule_cover_fetch(missing_cover_tasks)

    # ---------------- 卡片状态 ----------------

    def _compute_card_state(self, m_data, summary):
        """算出一张卡片要显示的内容。"""
        latest, latest_read = summary.latest_number, summary.latest_read_number

        def display(number):
            if number is None:
                return "-"
            return str(int(number)) if float(number).is_integer() else str(number)

        latest_label = getattr(summary, "latest_label", "") or ""
        if latest is None:
            progress_text = "暂无章节"
            border_color = _PALETTE.border_done
            status_tooltip = "暂无章节"
        else:
            read_display = display(latest_read)
            latest_display = display(latest)
            if latest_label and abs(float(latest)) < 0.001:
                progress_text = latest_label.partition(" · ")[2] or latest_label
            else:
                progress_text = f"已读 {read_display} / {latest_display} 话"

            if summary.latest_read_status == 2:
                border_color = _PALETTE.border_done
                status_prefix = "已读完最新话"
            elif not summary.latest_downloaded or not summary.latest_translated:
                border_color = _PALETTE.border_pending
                status_prefix = "最新话待下载" if not summary.latest_downloaded else "最新话待翻译"
            else:
                border_color = _PALETTE.border_reading
                status_prefix = "最新话已翻待看"
            status_tooltip = f"{status_prefix} · 已读 {read_display} / 最新 {latest_display} 话"
        return {
            'title': m_data.display_title,
            'progress': progress_text,
            'border': border_color,
            'status_tooltip': status_tooltip,
            'cover': resolve_cover_path(m_data.id, detail=m_data),
            'unread': 0,
        }

    @staticmethod
    def _relative_updated(stamp):
        from datetime import datetime, timezone
        if not stamp:
            return "尚无更新记录"
        try:
            seconds = max(0, int((datetime.now(timezone.utc) - datetime.fromisoformat(stamp)).total_seconds()))
        except (TypeError, ValueError):
            return "尚无更新记录"
        if seconds < 60:
            return "刚刚更新"
        if seconds < 3600:
            return f"{seconds // 60} 分钟前更新"
        if seconds < 86400:
            return f"{seconds // 3600} 小时前更新"
        return f"{seconds // 86400} 天前更新"

    @staticmethod
    def _refresh_unread_badge(card, count):
        badge = card._unread
        badge.setText("")
        card.place_unread_badge()
        badge.hide()

    def _apply_card_state(self, card, state, *, initialize=False):
        """增量刷新：只改变化的部分，不重建控件、不重解码封面。"""
        old = getattr(card, '_state', None) or {}
        for key, label in (('title', card._title_label), ('progress', card._progress_label)):
            if old.get(key) != state[key]:
                label.ensurePolished()
                label.setText(label.fontMetrics().elidedText(state[key], Qt.ElideRight, label.width()))
        if initialize or old.get('border') != state['border']:
            card.setStyleSheet(card_style(_THEME, state['border']))
        if old.get('status_tooltip') != state['status_tooltip'] or old.get('title') != state['title']:
            card.setToolTip(f"{state['title']}\n{state['status_tooltip']}")
        if not initialize and old.get('cover') != state['cover']:
            self._apply_card_cover(card._cover_label, state['cover'], *card._cover_size)
        if initialize or old.get('unread') != state['unread']:
            self._refresh_unread_badge(card, state['unread'])
        card._state = state

    def _collect_missing_cover(self, m_data, missing_cover_tasks):
        source = guess_source_from_url(m_data.source_url)
        folder_path = manga_folder_path(m_data) if source else ""
        if source and folder_path:
            missing_cover_tasks.append((m_data.id, folder_path, source, m_data.source_url))

    # ---------------- 封面处理 ----------------

    def _apply_card_cover(self, label, cover_path, width, height):
        """把封面画到卡片上；没有封面文件时用白占位图。

        缩放后的 QPixmap 会按（路径+修改时间+尺寸）缓存，刷新网格时不再重复解码/缩放。
        """
        pixmap = self._get_scaled_cover(cover_path, width, height)
        label.setPixmap(pixmap)

    def _get_scaled_cover(self, cover_path, width, height):
        cache = getattr(self, '_cover_pixmap_cache', None)
        if cache is None:
            cache = self._cover_pixmap_cache = {}
        
        key = None
        if cover_path and os.path.exists(cover_path):
            try:
                stat = os.stat(cover_path)
                key = (cover_path, int(stat.st_mtime), stat.st_size, width, height)
            except Exception:
                key = None
        if key is not None and key in cache:
            return cache[key]
        
        pixmap = rounded_cover(QPixmap(cover_path) if key is not None else QPixmap(), width, height)
        
        if key is not None:
            if len(cache) > 300:      # 简单限容，避免长期运行无限增长
                cache.clear()
            cache[key] = pixmap
        return pixmap

    def _schedule_cover_fetch(self, tasks):
        """把缺封面的漫画交给封面服务排队（先文件夹、后源站，一次只跑一个）。

        `tasks` 是历史形状的 (manga_id, folder, source, source_url)；封面服务只需要 manga_id
        （目录与来源它自己从库里取），这里做一次适配。
        """
        if getattr(self, '_closing', False):
            return
        if not tasks:
            return
        ids = [task[0] for task in tasks]
        if self._cover_service.pending:
            self._cover_service.request_many(ids)
        else:
            # 首张延后一点：让界面先画出来，启动时不要抢网络
            QTimer.singleShot(1200, lambda ids=ids: self._cover_service.request_many(ids))

    def _fetch_next_cover(self):
        """兼容旧调用：队列由封面服务管，这里什么都不用做。"""
        return

    def _on_cover_fetched(self, manga_id, data):
        """兼容旧调用：封面服务的 coverReady 信号已经负责更新卡片。"""
        if data and data.get("type") == "cover_downloaded":
            cover = resolve_cover_path(manga_id)
            if cover:
                self._update_card_cover(manga_id, cover)

    def _on_cover_ready(self, manga_id, cover_path):
        if cover_path:
            self._update_card_cover(manga_id, cover_path)

    def _update_card_cover(self, manga_id, cover_path):
        """只更新某一张卡片的封面（不重建整个网格）。"""
        for card in getattr(self, 'current_cards', []):
            if getattr(card, 'manga_id', None) == manga_id:
                label = getattr(card, '_cover_label', None)
                if label is not None:
                    width, height = getattr(card, '_cover_size', (_METRICS.cover_w, _METRICS.cover_h))
                    self._apply_card_cover(label, cover_path, width, height)
                break

    def reflow_grid(self):
        """
        根据当前窗口宽度，重新计算列数并排布卡片
        """
        if not hasattr(self, 'current_cards') or not self.current_cards:
            return
            
        # 获取容器可视宽度（减去滚动条可能的宽度和边距）
        # 注意：self.container 在 ScrollArea 中，其宽度可能会被拉伸
        # 我们应该使用 scroll area 的 viewport 宽度作为基准，或者 container 的当前宽度
        width = self.scroll.viewport().width() - 30 # 减去 layout margins
        
        card_width = _METRICS.card_w
        spacing = _METRICS.spacing
        
        # 计算每行能放多少个
        # width = cols * card_width + (cols - 1) * spacing
        # width + spacing = cols * (card_width + spacing)
        col_count = max(1, (width + spacing) // (card_width + spacing))
        
        # 重新添加到布局
        # 注意：QGridLayout addWidget 会自动移动已存在的 widget
        for idx, card in enumerate(self.current_cards):
            row = idx // col_count
            col = idx % col_count
            self.grid_layout.addWidget(card, row, col)

    def _on_check_update_progress(self, msg: str) -> None:
        if not hasattr(self, "_check_update_last_done"):
            self._check_update_last_done = ""
            self._check_update_current = ""
            self.lbl_dl_status.setWordWrap(True)

        if msg.startswith("正在检查:"):
            self._check_update_current = msg
        elif msg.startswith(("检查完成:", "检查失败:", "跳过：")):
            self._check_update_last_done = msg
        else:
            return

        lines = []
        if self._check_update_current:
            lines.append(self._check_update_current)
        if self._check_update_last_done:
            lines.append(self._check_update_last_done)

        self.lbl_dl_status.setText("更新情况: " + "\n".join(lines))

    def _review_releases(self):
        from ui.release_review import review
        review(self, db)

    def _scan_library(self):
        from core.tasks import JobSpec, JobThread, JobResult
        from core.sources.integrity import scan_library
        if not self._acquire_core_task("书库体检"):
            return

        def scan(ctx):
            rows = scan_library(db, ctx.cancel_check)
            return JobResult(summary=f"发现 {len(rows)} 项需要核对。未修改文件。",
                             details={"issues": rows})

        job = JobThread(JobSpec("library:scan", label="书库体检"), scan)
        if not task_center.register(job):
            self._release_core_task()
            return
        self._scan_worker = job
        self.lbl_dl_status.setText("书库体检中，正在逐页验证…")
        self.btn_stop.setEnabled(True)
        job.job_finished.connect(self._scan_finished)
        job.start()

    def _scan_finished(self, key, result):
        self._release_core_task()
        self.btn_stop.setEnabled(False)
        self.lbl_dl_status.setText(result.summary)
        if not getattr(self, "_closing", False):
            box = QMessageBox(self)
            box.setWindowTitle("书库体检")
            box.setText(result.summary)
            if result.details.get("issues"):
                box.setDetailedText("\n".join(result.details["issues"]))
            box.exec()

    def run_check_update(self, checked=False, *, review=False):
        if not self._acquire_core_task("检查更新"):
            return
        self.btn_check_update.setEnabled(False)
        self.btn_stop.setEnabled(True) 
        self._review_after_update = review
        self.update_worker = BatchUpdateWorker()
        if not getattr(self.update_worker, "registered", True):
            self._release_core_task()
            self.btn_stop.setEnabled(False)
            self.btn_check_update.setEnabled(True)
            self.lbl_dl_status.setText("已有更新任务")
            return
        self._check_update_last_done = ""
        self._check_update_current = ""
        self.lbl_dl_status.setWordWrap(True)
        self.update_worker.progress_signal.connect(self._on_check_update_progress)
        
        # 【修改这里】连接到带防抖的 request_refresh
        self.update_worker.refresh_signal.connect(self.request_refresh) 
        
        self.update_worker.finished.connect(self.on_check_update_done)
        self.update_worker.start()

    def on_check_update_done(self):
        self.btn_check_update.setEnabled(True)
        self.btn_stop.setEnabled(False) # 禁用停止按钮
        if getattr(self.update_worker, "is_cancelled", False):
            self.lbl_dl_status.setText("更新情况: 已停止")
        else:
            result = getattr(self.update_worker, "result", None)
            self.lbl_dl_status.setText("更新情况: " + (result.summary if result else "检查更新完成"))
        self.refresh_grid()
        self._release_core_task()

        if (getattr(self, "_review_after_update", False)
                and not self.update_worker.is_cancelled and not getattr(self, "_closing", False)):
            self._review_releases()

    def run_catch_up(self, plan=None, translate=True):
        if getattr(self, "_core_task_name", None):
            QMessageBox.information(self, "提示", "请等待当前任务结束")
            return
        self._plan_ids = plan
        self._plan_translate = translate
        mangas = db.get_all_manga()
        dl_tasks = []
        contexts = []
        base_dir = db.get_setting("base_dir")

        for m in mangas:
            # is_following check
            if len(m) > 5 and m[5] == 0:
                continue

            m_id = m[0]
            detail = db.get_manga_detail(m_id)
            folder = detail['folder_name'] or detail['title_romaji']
            full_path = os.path.join(base_dir, folder)
            chapters = db.get_chapter_models(m_id)
            manga_title = detail['title_zh'] or detail['title_jp'] or detail['title_romaji']
            glossary = ""
            try:
                if 'glossary' in detail.keys():
                    glossary = detail['glossary'] or ""
            except Exception:
                glossary = ""

            # "要下哪些 / 要翻哪些"统一走 app.services.tasks（旧的五套口径已删）
            context = TaskContext(base_dir=full_path, manga_title=manga_title,
                                  manga_id=m_id, glossary=glossary)
            if plan is not None:
                selected = [cap for cap in chapters if cap.id in plan]
                if selected:
                    contexts.append(context)
                    dl_tasks.extend(build_tasks(selected, TaskKind.DOWNLOAD, Scope.PENDING,
                                                context=context))
                continue
            contexts.append(context)
            # 追更水位线：从上往下第一个已下载的章节就是"追到哪儿了"，
            # 只下载它之后的章节；更早的（含中间缺口）一律不碰。
            # 库里没有已下载标记时按漫画目录兜底（磁盘上有哪一话就算追到哪一话），
            # 否则会从第一话开始把整本重下一遍。
            watermark = download_watermark(chapters, base_dir=full_path,
                                           manga_title=manga_title)
            stale = stale_downloaded(chapters)
            if stale:
                logger.warning("《%s》有 %d 章标记为已下载但目录不存在（不计入水位线）：%s",
                               manga_title, len(stale),
                               ", ".join(task.chapter_str for task in stale[:8]))
            dl_tasks.extend(build_tasks(chapters, TaskKind.DOWNLOAD, Scope.CATCHUP,
                                        context=context, watermark=watermark))

        pending_trans_tasks = self._collect_catchup_translations(contexts)

        if not dl_tasks and not pending_trans_tasks:
            self.lbl_dl_status.setText("下载情况: 无需追更")
            self.lbl_trans_status.setText("翻译情况: 无需追更")
            return

        if not self._acquire_core_task("一键追更"):
            return

        # 全局资源锁：卡片页里正在下载/翻译时，这里要明确拒绝并说清楚原因
        wanted = []
        if dl_tasks:
            wanted.append(download_lock_keys())
        if dl_tasks or pending_trans_tasks:
            wanted.append(translate_lock_keys())
        keys = [key for group in wanted for key in group]
        if not resource_locks.acquire(keys, owner="主界面一键追更"):
            conflict = resource_locks.conflict_for(keys)
            self._release_core_task()
            self.lbl_dl_status.setText(tr("status.download_busy", scope=conflict))
            QMessageBox.information(self, "提示", tr("catchup.conflict", scope=conflict))
            return
        self._catchup_lock_keys = [keys]
        self._catchup_contexts = {ctx.manga_id: ctx for ctx in contexts}
        self._catchup_queued_trans_ids = {task["cap_id"] for task in pending_trans_tasks if "cap_id" in task}
        self.pending_trans_tasks = pending_trans_tasks
        self._catchup_stopping = False

        self._core_task_parts = set()
        if dl_tasks:
            self._core_task_parts.add("dl")
        if self.pending_trans_tasks:
            self._core_task_parts.add("trans")

        self.btn_stop.setEnabled(True) # 启用停止按钮
        seq = self._new_catchup_generation()

        if dl_tasks:
            self.catchup_dl_worker = WorkerThread("download", {"chapters": dl_tasks},
                                                  key="catchup:download")
            self.catchup_dl_worker.progress_signal.connect(lambda msg: self.lbl_dl_status.setText(f"下载情况: {msg}"))
            self.catchup_dl_worker.finished_signal.connect(self.on_catchup_dl_event)
            self.catchup_dl_worker.finished.connect(
                lambda: self._on_catchup_download_finished(seq, contexts))
            self.catchup_dl_worker.start()
            if self.pending_trans_tasks:
                self.start_next_trans_batch()
            elif getattr(self, "_plan_translate", True):
                self.lbl_trans_status.setText("翻译情况: 等待下载完成一话后自动开始")
            else:
                self.lbl_trans_status.setText("翻译情况: 未勾选翻译")
        else:
            self.lbl_dl_status.setText("下载情况: 已是最新")
            self._mark_core_task_part_done("dl", seq)
            self.start_next_trans_batch()

    def _collect_catchup_translations(self, contexts):
        tasks = []
        plan = getattr(self, "_plan_ids", None)
        if not getattr(self, "_plan_translate", True):
            return []
        for context in contexts:
            chapters = [c for c in db.get_chapter_models(context.manga_id)
                        if c.source != "naverko" and (plan is None or c.id in plan)]
            tasks.extend(build_tasks(chapters, TaskKind.TRANSLATE,
                                     Scope.CATCHUP if plan is None else Scope.PENDING, context=context))
        return to_translate_payloads(tasks)

    def _enqueue_catchup_translations(self, contexts):
        """按翻译水位线收集尚未入队的已下载章节，追加到待翻译队列（边下边翻流水线）。"""
        if not contexts:
            return 0
        queued = getattr(self, "_catchup_queued_trans_ids", None)
        if queued is None:
            queued = set()
            self._catchup_queued_trans_ids = queued
        if not hasattr(self, "pending_trans_tasks") or self.pending_trans_tasks is None:
            self.pending_trans_tasks = []
        added = 0
        for task in self._collect_catchup_translations(contexts):
            cap_id = task.get("cap_id")
            if cap_id is not None and cap_id in queued:
                continue
            if cap_id is not None:
                queued.add(cap_id)
            self.pending_trans_tasks.append(task)
            added += 1
        return added

    def start_next_trans_batch(self):
        """启动（或续跑）追更翻译队列。每次被调用只处理"待翻译"里的一批。"""
        # 线程对象可能已被 Qt 回收（RuntimeError: Internal C++ object already deleted），
        # 统一用 is_alive 判断并清掉失效引用
        if getattr(self, "_closing", False) or getattr(self, "_catchup_stopping", False):
            return
        worker = getattr(self, "catchup_trans_worker", None)
        if worker is not None and not is_alive(worker):
            worker = None
            self.catchup_trans_worker = None
        if worker is not None and is_alive(worker):
            return          # 上一批还在跑，等它结束（finished）再续

        seq = getattr(self, "_catchup_seq", None)
        if not getattr(self, 'pending_trans_tasks', []):
            dl_running = is_alive(getattr(self, 'catchup_dl_worker', None))
            if not dl_running:
                self.lbl_trans_status.setText("翻译情况: 所有追更翻译完成")
                self.btn_stop.setEnabled(False) # 任务全空，禁用停止按钮
            self._mark_core_task_part_done("trans", seq)
            return

        # 队列里必须是 TranslationWorker 认识的 payload；万一混进了 ChapterTask 就地转换，
        # 否则 worker 会抛 "TypeError: 'ChapterTask' object is not subscriptable"
        tasks_to_run = [task.as_translate_payload() if isinstance(task, ChapterTask) else task
                        for task in self.pending_trans_tasks]
        self.pending_trans_tasks.clear()

        # 翻译链路（含 torch / transformers / manga_ocr）在这里才加载，避免拖慢启动
        from saber_api_client import TranslationWorker
        self._catchup_trans_seq = getattr(self, "_catchup_trans_seq", 0) + 1
        worker = TranslationWorker(tasks_to_run, key=f"catchup:translate:{self._catchup_trans_seq}")
        self.catchup_trans_worker = worker
        worker.log_signal.connect(lambda msg: self.lbl_trans_status.setText(f"翻译情况: {msg}"))
        worker.chapter_finished.connect(self.on_catchup_trans_progress)
        worker.finished.connect(lambda seq=seq: self._on_trans_batch_finished(seq))
        worker.start()

    def _on_catchup_download_finished(self, seq, contexts):
        if seq != self._catchup_seq:
            return
        self.catchup_dl_worker = None
        try:
            if self._catchup_stopping:
                self.lbl_dl_status.setText("下载情况: 已停止")
                self.lbl_trans_status.setText("翻译情况: 已停止")
                return

            # 下载全部结束后再做一次兜底扫库，补入任何尚未入队的章节。
            try:
                added = self._enqueue_catchup_translations(contexts)
            except Exception:
                self.lbl_trans_status.setText("翻译情况: 生成追更队列失败")
                logger.exception("生成追更翻译队列失败")
                return
            if added or getattr(self, "pending_trans_tasks", []):
                self._core_task_parts.add("trans")
                self.start_next_trans_batch()
            elif not is_alive(getattr(self, "catchup_trans_worker", None)):
                self.lbl_trans_status.setText("翻译情况: 所有追更翻译完成")
        finally:
            self._mark_core_task_part_done("dl", seq)

    def _on_trans_batch_finished(self, seq=None):
        if seq is not None and seq != getattr(self, "_catchup_seq", None):
            return
        self.catchup_trans_worker = None
        if getattr(self, "_closing", False) or getattr(self, "_catchup_stopping", False):
            self.lbl_trans_status.setText("翻译情况: 已停止")
        elif getattr(self, "pending_trans_tasks", []):
            self.start_next_trans_batch()
            return
        elif not is_alive(getattr(self, "catchup_dl_worker", None)):
            self.lbl_trans_status.setText("翻译情况: 所有追更翻译完成")
        self._mark_core_task_part_done("trans", seq)

    def _refresh_card(self, manga_id):
        """只更新一本书的卡片（下载/翻译/详情页状态变更时实时同步，避免整屏重建）。"""
        if self.library.filters.checkedId() != 0:
            self.request_refresh()
            return
        card = next((c for c in getattr(self, 'current_cards', [])
                     if getattr(c, 'manga_id', None) == manga_id), None)
        if card is None:
            self.request_refresh()
            return
        row = db.get_manga_detail(manga_id)
        if row is None:
            self.request_refresh()
            return
        try:
            summary = db.repos.chapters.summarize_manga(manga_id)
            self._apply_card_state(card, self._compute_card_state(row, summary))
        except Exception:      # noqa: BLE001
            self.request_refresh()

    def _refresh_active_detail(self, manga_id=None):
        """后台追更下载/翻译有进展时，若详情页正打开同一本漫画则实时刷新其章节状态。"""
        detail = getattr(self, "_detail", None)
        if detail is None:
            return
        if manga_id is not None and detail.manga_id != manga_id:
            return
        try:
            detail.load_chapters()
        except Exception:      # noqa: BLE001
            logger.debug("刷新详情页章节失败 manga=%s", manga_id, exc_info=True)

    def on_catchup_dl_event(self, data):
        if getattr(self, "_catchup_stopping", False) or getattr(self, "_closing", False):
            return
        if data.get("type") == "progress":
            manga_id = data.get("manga_id")
            if manga_id:
                self._refresh_card(manga_id)
                self._refresh_active_detail(manga_id)
            else:
                self.refresh_grid()
                self._refresh_active_detail()
            contexts_map = getattr(self, "_catchup_contexts", None) or {}
            target_contexts = ([contexts_map[manga_id]] if manga_id in contexts_map
                               else list(contexts_map.values()))
            if target_contexts:
                try:
                    added = self._enqueue_catchup_translations(target_contexts)
                except Exception:
                    logger.exception("下载完成后触发追更翻译入队失败")
                    added = 0
                if added:
                    self._core_task_parts.add("trans")
                    self.start_next_trans_batch()
        elif data.get("type") == "done":
            self.lbl_dl_status.setText("下载情况: " + data.get("summary", "追更下载已结束"))
            self.refresh_grid()
            self._refresh_active_detail()

    def on_catchup_trans_progress(self, cid):
        self.refresh_grid()
        self._refresh_active_detail()

    def open_add(self):
        dlg = AddMangaDialog(self)
        if dlg.exec() == QDialog.Accepted:
            self.refresh_grid()
            # 从外部触发完全独立的封面获取逻辑
            if hasattr(dlg, 'new_manga_id'):
                self.start_cover_download(dlg.new_manga_id, dlg.selected_url, dlg.selected_source, dlg.new_folder)

    def open_settings(self):
        self.navigate("settings")

    def open_detail(self, manga_id):
        if self._detail is None or self._detail.manga_id != manga_id:
            if db.get_manga_detail(manga_id) is None:
                return
            from ui.views.detail_view import DetailView
            page = DetailView(manga_id, self.queue, self.library.refresh_recent)
            page.status_changed.connect(self._refresh_card)
            page.back.connect(lambda: self.navigate("library"))
            page.finished.connect(lambda: self.navigate("library"))
            self.stack.addWidget(page)
            old = self._detail
            self._detail = page
            if old is not None:
                self.stack.removeWidget(old)
                old.dispose_when_idle()
            self._refresh_card(manga_id)
        else:
            self._detail.load_chapters()
        self._nav["library"].setChecked(True)
        self._show_page(self._detail)

    def start_cover_download(self, manga_id, url, source, folder_name):
        """新建漫画后补封面：交给封面服务（它自己从库里取目录与来源）。"""
        self._cover_service.request(manga_id, force=True)

    def on_cover_downloaded(self, result):
        if result.get("type") == "cover_downloaded":
            self.refresh_grid()

    def closeEvent(self, event):
        if not getattr(self, "_closing", False):
            self._closing = True
            self._startup_source_timer.stop()
            self.setEnabled(False)
            self.stop_all_tasks()
            if self._detail is not None and getattr(self._detail, "reader", None) is not None:
                self._detail.reader.close()
            self._cover_service.shutdown()
            task_center.cancel_all()
        if task_center.running_keys():
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        task_center.shutdown(0)
        self._release_catchup_locks()
        self._release_core_task()
        super().closeEvent(event)
