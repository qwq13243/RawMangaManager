import os
import logging
import json
import shutil
import time
import subprocess
import re
import datetime

from PySide6.QtWidgets import (QDialog, QVBoxLayout, QWidget, QFormLayout, 
                               QLineEdit, QPushButton, QHBoxLayout, QCheckBox, QFileDialog, 
                               QFrame, QLabel, QGroupBox, QListWidget, QListWidgetItem, 
                               QTextEdit, QMessageBox, QComboBox, QToolBox, QSpinBox, QApplication)
from PySide6.QtWidgets import QTreeWidget, QTreeWidgetItem, QHeaderView
from core.sources.ranges import span
from PySide6.QtCore import Qt, QTimer, QUrl, QEvent
from PySide6.QtGui import QPixmap, QDesktopServices

from core.database import db
from core.workers import WorkerThread
from core.task_guard import core_task_guard
from core.tasks import download_lock_keys, resource_locks, task_center, translate_lock_keys
from app.services.tasks import (ChapterTask, FilterCriteria, Scope, TaskContext, TaskKind,
                                build_tasks, to_translate_payloads)
from core.utils import (generate_white_cover, resolve_cover_path, find_local_cover,
                        manga_folder_path, scan_chapter_images)
from reader import MangaReader
from fast_scrapers import clean_filename
from ui.theme import build_global_qss
from ui.visuals import line_icon

logger = logging.getLogger(__name__)

# 翻译链路（saber_api_client → pipeline → torch/transformers/manga_ocr）不在启动时 import，
# 否则启动要多等约 9 秒；真正点“翻译”时再在函数内 import（见 run_translator / execute_translation）。


class SearchResults(QTreeWidget):
    def setCurrentRow(self, index):
        self.setCurrentItem(self.topLevelItem(index))


class AddMangaDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("新建漫画")
        self.setModal(True)
        self.resize(880, 680)
        self.setStyleSheet(build_global_qss())
        self.results_data = [] # 存储所有源的搜索结果
        self.search_threads = [] # 存储当前的搜索线程列表
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        layout.addWidget(QLabel("添加订阅", objectName="pageTitle"))
        
        from core.sources import registry
        self.source_box = QComboBox()
        self.source_box.addItem("全部来源", "")
        for adapter in registry.searchable():
            self.source_box.addItem(adapter.label, adapter.key)
            if adapter.key == "naverko":
                self.source_box.addItem("NAVER · 今日连载", "naverko:weekday")
                self.source_box.addItem("NAVER · 精选投稿", "naverko:bestChallenge")
                self.source_box.addItem("NAVER · 自由投稿", "naverko:challenge")
        self.source_box.currentIndexChanged.connect(self._update_hint)
        self.source_box.setMinimumWidth(185)
        self._labels = {a.key: a.label.split(" · ")[0] for a in registry.searchable()}
        self._generation = 0
        input_layout = QHBoxLayout()
        self.input_keyword = QLineEdit()
        self.input_keyword.setPlaceholderText("日文、韩文、罗马音或作品链接")
        self.input_keyword.returnPressed.connect(self.do_search) # 支持回车搜索
        
        btn_search = QPushButton(line_icon("search"), "搜索")
        btn_search.clicked.connect(self.do_search)
        
        input_layout.addWidget(self.source_box)
        input_layout.addWidget(self.input_keyword, 1)
        input_layout.addWidget(btn_search)
        
        results_frame = QFrame(objectName="surface")
        results_layout = QVBoxLayout(results_frame)
        results_layout.setContentsMargins(12, 10, 12, 10)
        results_layout.addWidget(QLabel("搜索结果    ·    范围取自公开目录，可能缺话。卷号与话号分开比较。", objectName="secondary"))
        self.list_results = SearchResults(objectName="subscriptionResults")
        self.list_results.setRootIsDecorated(False)
        self.list_results.setHeaderLabels(["作品", "来源", "话数 / 卷数"])
        self.list_results.header().setStretchLastSection(False)
        self.list_results.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.list_results.setColumnWidth(1, 145)
        self.list_results.setColumnWidth(2, 175)
        self.list_results.setMinimumHeight(160)
        self.list_results.setAlternatingRowColors(True)
        self._range_timer = QTimer(self, singleShot=True)
        self._range_timer.timeout.connect(self._load_ranges)
        self.list_results.verticalScrollBar().valueChanged.connect(self._queue_ranges)
        self.list_results.verticalScrollBar().rangeChanged.connect(self._queue_ranges)
        self._ready = set()
        self._counts = {}
        self._keyword = ""
        self._ranges = {}
        self.list_results.currentItemChanged.connect(self.on_result_click)
        results_layout.addWidget(self.list_results)
        # 增加提示标签
        self.lbl_status = QLabel("输入关键词后选择搜索结果。", objectName="secondary")
        
        self.preview_frame = QFrame(objectName="surface")
        self.preview_frame.setEnabled(False)
        preview_layout = QFormLayout(self.preview_frame)
        preview_layout.setContentsMargins(14, 12, 14, 12)
        preview_layout.setSpacing(8)
        preview_layout.addRow(QLabel("作品预览", objectName="sectionTitle"))
        self.preview_title = QLabel("尚未选择作品", textFormat=Qt.PlainText)
        self.preview_title.setWordWrap(True)
        self.edit_zh = QLineEdit()
        self.edit_jp = QLineEdit()
        self.edit_romaji = QLineEdit()
        
        preview_layout.addRow("标题", self.preview_title)
        preview_layout.addRow("中文名", self.edit_zh)
        preview_layout.addRow("原文名", self.edit_jp)
        preview_layout.addRow("罗马音", self.edit_romaji)
        
        btn_confirm = QPushButton("确认添加并获取章节")
        btn_confirm.setProperty("primary", True)
        btn_confirm.clicked.connect(self.confirm_add)
        btn_confirm.setEnabled(False)
        self.btn_confirm = btn_confirm

        layout.addLayout(input_layout)
        layout.addWidget(self.lbl_status)
        layout.addWidget(results_frame, 1)
        layout.addWidget(self.preview_frame)
        layout.addWidget(btn_confirm, 0, Qt.AlignRight)

    def _update_hint(self):
        today = self.source_box.currentData() == "naverko:weekday"
        self.input_keyword.setPlaceholderText("直接搜索今日连载，按韩国时间排列" if today else "日文、韩文、罗马音或作品链接")
        self.input_keyword.setEnabled(not today)

    def do_search(self):
        if getattr(self, "_saving", False):
            return
        kw = self.input_keyword.text().strip()
        if self.source_box.currentData() == "naverko:weekday":
            kw = ""
        elif not kw:
            QMessageBox.warning(self, "提示", "请输入搜索关键词")
            return
        
        self._generation += 1
        self._failures = []
        for t in getattr(self, 'search_threads',[]):
            if t.isRunning():
                t.cancel()
                # The task center owns the thread until finished.
        self.search_threads =[]
        
        self._stop_ranges()
        self._ready.clear()
        self._counts.clear()
        self._keyword = kw.casefold()
        self.list_results.clear()
        self.results_data =[]
        self.preview_title.setText("尚未选择作品")
        self.preview_frame.setEnabled(False)
        self.btn_confirm.setEnabled(False)
        self.lbl_status.setText("正在搜索，话数将自动显示…")
        
        from core.sources import registry
        if kw.startswith("https://"):
            adapter, key = registry.resolve_url(kw)
            if not adapter:
                self.lbl_status.setText("没有可识别此地址的来源")
                return
            from urllib.parse import unquote, urlsplit
            title = unquote(urlsplit(kw).path.rstrip("/").split("/")[-1]) or adapter.label
            self.on_single_search_done(dict(type="search_item", source=key, item=dict(title=title, url=kw)))
            self._ready.add(key)
            self._queue_ranges()
            self.list_results.setCurrentRow(0)
            self.lbl_status.setText("已识别来源，请核对作品名和地址后添加。")
            return
        selected = self.source_box.currentData()
        sources = [selected] if selected else [a.key for a in registry.searchable()]
        for source in sources:
            key, _, section = source.partition(":") if source.startswith("naverko:") else (source, "", "")
            thread = WorkerThread("search", {"keyword": kw, "source": key, "section": section})
            thread.generation = self._generation
            thread.finished_signal.connect(self.on_single_search_done)
            thread.error_signal.connect(self._search_error)
            thread.start()
            self.search_threads.append(thread)

    def _search_error(self, reason):
        worker = self.sender()
        if getattr(worker, "generation", None) == self._generation:
            self._failures.append(worker.kwargs["source"])
            self.lbl_status.setText(f"搜索失败 {', '.join(self._failures)} · {reason[:100]}")

    def log_error(self, source, error_msg):
        # 简单的错误记录，不弹窗打断，只在状态栏或日志体现，因为是多线程
        logger.warning("[%s] 搜索错误: %s", source, error_msg)

    def closeEvent(self, event):
        is_searching = any(t.isRunning() for t in getattr(self, 'search_threads',[]))
        if is_searching:
            reply = QMessageBox.question(self, '确认退出', '后台正在进行全网搜索操作，是否中止任务并退出？',
                                         QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if reply == QMessageBox.Yes:
                for t in getattr(self, 'search_threads',[]):
                    if t.isRunning():
                        try:
                            t.finished_signal.disconnect()
                        except (RuntimeError, TypeError):
                            logger.debug("搜索信号已断开", exc_info=True)
                        t.cancel()
                super().closeEvent(event)
            else:
                event.ignore()
        else:
            super().closeEvent(event)

    def on_single_search_done(self, result):
        if getattr(self.sender(), "generation", self._generation) != self._generation:
            return
        if result.get('type') == 'search_item':
            item = result.get('item')
            src = result.get('source')
            item['source_key'] = src
            # Interleave sources by rank, keeping the selected item and running jobs attached.
            rank = self._counts.get(src, 0)
            self._counts[src] = rank + 1
            title = item["title"].casefold()
            exact = bool(self._keyword and (title == self._keyword or title.endswith("の" + self._keyword)))
            priority = -1 if exact else rank
            item["_rank"] = priority
            index = next((i for i, book in enumerate(self.results_data) if book["_rank"] > priority),
                         len(self.results_data))
            self.results_data.insert(index, item)
            
            from core.sources import registry
            adapter = registry.get(src)
            volume = bool(adapter and adapter.capabilities.acquisition == "volume")
            item["volume"] = volume
            hint = item.get("chapter_range", "").strip()
            label = self._labels.get(src, src) + ("  UP" if hint == "UP" else "")
            value = span([item], True) if volume else ""
            if "未知" in value:
                value = ""
            if not value and hint != "UP":
                value = hint
            row = QTreeWidgetItem([item["title"], label, value or "待查询"])
            row.setToolTip(0, item["title"])
            row.setTextAlignment(2, Qt.AlignCenter)
            self.list_results.insertTopLevelItem(index, row)
            
        elif result.get('type') == 'search_done':
            src = result.get('source')
            self._ready.add(src)
            self._queue_ranges()
            failed = " · 失败 " + ", ".join(self._failures) if self._failures else ""
            self.lbl_status.setText(f"找到 {len(self.results_data)} 部作品{failed}")

    def _queue_ranges(self):
        self._range_timer.start(150)

    def _stop_ranges(self):
        self._range_timer.stop()
        for worker in self._ranges.values():
            worker.cancel()
        self._ranges.clear()

    def _load_ranges(self):
        if not self.isVisible() or getattr(self, "_saving", False):
            return
        view = self.list_results
        for index, data in enumerate(self.results_data):
            if len(self._ranges) >= 3:
                break
            row = view.topLevelItem(index)
            key = data["source_key"]
            if key not in self._ready or key in self._ranges or row.text(2) != "待查询":
                continue
            if not view.visualItemRect(row).intersects(view.viewport().rect()):
                continue
            worker = WorkerThread("get_chapters", {"source": key, "url": data["url"]})
            worker.result_row = row
            self._ranges[key] = worker
            row.setText(2, "查询中…")
            worker.finished_signal.connect(self._range_done)
            worker.error_signal.connect(self._range_done)
            worker.start()

    def _range_done(self, result):
        worker = self.sender()
        key = worker.kwargs["source"]
        if self._ranges.get(key) is not worker:
            return
        del self._ranges[key]
        row = worker.result_row
        index = self.list_results.indexOfTopLevelItem(row)
        if index < 0:
            return
        if isinstance(result, dict):
            data = self.results_data[index]
            chapters = result["data"]
            row.setText(2, span(chapters, data["volume"]))
            row.setToolTip(2, f"公开目录共 {len(chapters)} 条，范围不代表各话齐全")
        else:
            row.setText(2, "目录不可用")
            row.setToolTip(2, str(result)[:200])
        self._range_timer.start(350)

    def on_result_click(self, item):
        if item is None:
            return
        row = self.list_results.indexOfTopLevelItem(item)
        if 0 <= row < len(self.results_data):
            data = self.results_data[row]
            self.show_preview(data)


    def show_preview(self, data):
        """填充预览区域"""
        self.preview_title.setTextFormat(Qt.PlainText)
        label = self._labels.get(data["source_key"], data["source_key"])
        self.preview_title.setText(f"{data['title']}  ·  {label}")
        self.preview_title.setToolTip(data['url'])
        self.edit_zh.setText("")
        self.edit_romaji.setText("")
        self.edit_jp.setText(data['title'])
        
        # 保存当前选中的 URL 和源到实例变量供 confirm_add 使用
        self.selected_url = data['url']
        self.selected_source = data['source_key']
        self.selected_chapters = data.get('chapters_raw') # 如果上面加载了，可以直接用
        
        # 启用确认按钮
        self.btn_confirm.setEnabled(True)
        # 启用预览框控件
        self.preview_frame.setEnabled(True)

    def confirm_add(self):
        if not getattr(self, "selected_url", "") or not self.btn_confirm.isEnabled():
            return
        self._generation += 1
        self._stop_ranges()
        for worker in self.search_threads:
            worker.cancel()
        self.btn_confirm.setEnabled(False)
        self.input_keyword.setEnabled(False)
        self.list_results.setEnabled(False)
        self.source_box.setEnabled(False)
        self._saving = True
        self.lbl_status.setText("正在获取目录，确认完整后写入书库…")
        if self.selected_chapters:
            self._save(dict(data=self.selected_chapters))
            return
        job = WorkerThread("get_chapters", {"url": self.selected_url, "source": self.selected_source})
        self.directory_worker = job
        job.finished_signal.connect(self._save)
        job.error_signal.connect(self._failed)
        job.start()

    def reject(self):
        self._generation += 1
        self._stop_ranges()
        self._saving = False
        for job in self.search_threads + [getattr(self, "directory_worker", None)]:
            if job:
                job.cancel()
        super().reject()

    def _failed(self, error):
        self._saving = False
        for i in range(self.list_results.topLevelItemCount()):
            row = self.list_results.topLevelItem(i)
            if row.text(2) == "查询中…":
                row.setText(2, "待查询")
        self._queue_ranges()
        self.lbl_status.setText("未添加 · " + str(error)[:145])
        self.lbl_status.setToolTip(str(error))
        for widget in (self.input_keyword, self.list_results, self.source_box, self.btn_confirm):
            widget.setEnabled(True)

    def _save(self, result):
        if not getattr(self, "_saving", False):
            return
        import uuid
        rows = result.get("data")
        name = self.edit_romaji.text().strip() or self.edit_jp.text().strip() or self.edit_zh.text().strip()
        if not name or not rows:
            self._failed("作品名称或目录为空")
            return
        folder = clean_filename(name)[:100] + "-" + uuid.uuid4().hex[:10]
        try:
            with db._database.transaction(immediate=True) as cur:
                if cur.execute("SELECT 1 FROM manga WHERE source_url=?", (self.selected_url,)).fetchone():
                    raise ValueError("已经订阅相同地址")
                mid = db.add_manga(dict(zh=self.edit_zh.text().strip(), jp=self.edit_jp.text().strip(),
                                        romaji=name, folder=folder, url=self.selected_url))
                report = db.save_chapters(mid, rows, self.selected_source)
                if report.errors or not report.inserted:
                    raise ValueError(report.summary())
                if self.selected_source == "naverko":
                    db.set_setting(f"direction_{mid}", "vertical")
        except Exception as exc:
            self._failed(exc)
            return
        self._saving = False
        self.new_manga_id, self.new_folder = mid, folder
        self.accept()
