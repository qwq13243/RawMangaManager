import os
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

# 翻译链路（saber_api_client → pipeline → torch/transformers/manga_ocr）不在启动时 import，
# 否则启动要多等约 9 秒；真正点“翻译”时再在函数内 import（见 run_translator / execute_translation）。


class AddMangaDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("新建漫画")
        self.setModal(True)
        self.resize(700, 500)
        self.results_data = [] # 存储所有源的搜索结果
        self.search_threads = [] # 存储当前的搜索线程列表
        self.init_ui()

    def init_ui(self):
        layout = QVBoxLayout(self)
        
        # 【修改】移除源站选择下拉框，只保留搜索框
        input_layout = QHBoxLayout()
        self.input_keyword = QLineEdit()
        self.input_keyword.setPlaceholderText("输入日文名或罗马音搜索 (将同时搜索所有源站)...")
        self.input_keyword.returnPressed.connect(self.do_search) # 支持回车搜索
        
        btn_search = QPushButton("🔍 全站搜索")
        btn_search.setStyleSheet("background: #E3F2FD; font-weight: bold;")
        btn_search.clicked.connect(self.do_search)
        
        input_layout.addWidget(self.input_keyword, 1)
        input_layout.addWidget(btn_search)
        
        self.list_results = QListWidget()
        self.list_results.itemClicked.connect(self.on_result_click)
        # 增加提示标签
        self.lbl_status = QLabel("就绪")
        self.lbl_status.setStyleSheet("color: #666; font-style: italic;")
        
        preview_frame = QFrame()
        preview_frame.setEnabled(False) # 初始禁用，直到选择结果
        preview_layout = QFormLayout(preview_frame)
        self.preview_title = QLabel("-")
        self.preview_title.setWordWrap(True)
        self.edit_zh = QLineEdit()
        self.edit_jp = QLineEdit()
        self.edit_romaji = QLineEdit()
        
        preview_layout.addRow("标题", self.preview_title)
        preview_layout.addRow("中文名", self.edit_zh)
        preview_layout.addRow("日文名", self.edit_jp)
        preview_layout.addRow("罗马音", self.edit_romaji)
        
        btn_confirm = QPushButton("确认添加并获取章节")
        btn_confirm.clicked.connect(self.confirm_add)
        btn_confirm.setEnabled(False)
        self.btn_confirm = btn_confirm

        layout.addLayout(input_layout)
        layout.addWidget(self.lbl_status)
        layout.addWidget(self.list_results, 1)
        layout.addWidget(preview_frame)
        layout.addWidget(btn_confirm)

    def do_search(self):
        kw = self.input_keyword.text().strip()
        if not kw: 
            QMessageBox.warning(self, "提示", "请输入搜索关键词")
            return
        
        # 中止之前未完成的搜索线程
        for t in getattr(self, 'search_threads',[]):
            if t.isRunning():
                t.cancel()
                t.wait(1000)
        self.search_threads =[]
        
        self.list_results.clear()
        self.results_data =[]
        self.preview_title.setText("-")
        self.btn_confirm.setEnabled(False)
        self.lbl_status.setText("正在并发搜索并获取章节统计，请稍候...")
        
        from core.sources import registry
        sources = [a.key for a in registry.searchable()]
        for source in sources:
            thread = WorkerThread("search", {"keyword": kw, "source": source})
            thread.finished_signal.connect(self.on_single_search_done)
            thread.error_signal.connect(lambda e, s=source: self.log_error(s, e))
            thread.start()
            self.search_threads.append(thread)

    def log_error(self, source, error_msg):
        # 简单的错误记录，不弹窗打断，只在状态栏或日志体现，因为是多线程
        print(f"[{source}] 搜索错误: {error_msg}")

    def closeEvent(self, event):
        is_searching = any(t.isRunning() for t in getattr(self, 'search_threads',[]))
        if is_searching:
            reply = QMessageBox.question(self, '确认退出', '后台正在进行全网搜索操作，是否中止任务并退出？',
                                         QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if reply == QMessageBox.Yes:
                for t in getattr(self, 'search_threads',[]):
                    if t.isRunning():
                        try: t.finished_signal.disconnect()
                        except: pass
                        t.cancel()
                super().closeEvent(event)
            else:
                event.ignore()
        else:
            super().closeEvent(event)

    def on_single_search_done(self, result):
        if result.get('type') == 'search_item':
            item = result.get('item')
            src = result.get('source')
            item['source_key'] = src
            self.results_data.append(item)
            
            # 显示格式: Title[source]1-56
            display_text = f"{item['title']}[{src}]{item.get('chapter_range', '')}"
            self.list_results.addItem(display_text)
            
        elif result.get('type') == 'search_done':
            src = result.get('source')
            self.lbl_status.setText(f"{src} 节点数据处理完成。")

    def on_result_click(self, item):
        row = self.list_results.row(item)
        if 0 <= row < len(self.results_data):
            data = self.results_data[row]
            self.show_preview(data)


    def show_preview(self, data):
        """填充预览区域"""
        self.preview_title.setText(f"{data['title']} ({data['source_key']})")
        self.edit_romaji.setText(data['title']) # 默认填入
        self.edit_zh.setText("")
        self.edit_jp.setText("")
        
        # 保存当前选中的 URL 和源到实例变量供 confirm_add 使用
        self.selected_url = data['url']
        self.selected_source = data['source_key']
        self.selected_chapters = data.get('chapters_raw') # 如果上面加载了，可以直接用
        
        # 启用确认按钮
        self.btn_confirm.setEnabled(True)
        # 启用预览框控件
        for child in self.findChildren(QWidget):
            if child.parent() == self.findChild(QFrame): # 粗略判断在 preview_frame 内
                child.setEnabled(True)

    def confirm_add(self):
        # 新增：强制中止后台搜索线程，释放资源
        for t in getattr(self, 'search_threads',[]):
            if t.isRunning():
                t.cancel()
                t.terminate()

        if not hasattr(self, 'selected_url'):
            return
            
        romaji = self.edit_romaji.text() or self.preview_title.text().split(' [')[0]
        folder_name = clean_filename(romaji)
        
        # 1. 先写入 manga 表
        manga_id = db.add_manga({
            "zh": self.edit_zh.text(),
            "jp": self.edit_jp.text(),
            "romaji": romaji,
            "cover": "",
            "folder": folder_name,
            "url": self.selected_url
        })
        
        self.new_manga_id = manga_id
        self.new_folder = folder_name

        self.btn_confirm.setEnabled(False)
        self.lbl_status.setText("正在保存章节数据到数据库...")
        
        # 2. 保存章节
        if hasattr(self, 'selected_chapters') and self.selected_chapters:
            db.save_chapters(manga_id, self.selected_chapters, self.selected_source)
            QMessageBox.information(self, "成功", f"漫画已添加！\n来源：{self.selected_source}\n章节数：{len(self.selected_chapters)}")
            self.accept()
        else:
            thread = WorkerThread("get_chapters", {"url": self.selected_url, "source": self.selected_source})
            thread.finished_signal.connect(lambda r: self.on_final_save_done(manga_id, r))
            thread.start()

    def on_final_save_done(self, manga_id, result):
        if result['type'] == 'chapters':
            db.save_chapters(manga_id, result['data'], result['source'])
            QMessageBox.information(self, "成功", "漫画已添加！")
            self.accept()
        else:
            QMessageBox.warning(self, "失败", "获取章节失败，添加取消。")
            # 这里可能需要回滚 manga 记录，简单起见暂不回滚，用户可手动删除
            self.reject()
