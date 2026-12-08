import os
import json
import shutil
import time
import subprocess
import re
import datetime
from pathlib import Path

from PySide6.QtWidgets import (QDialog, QVBoxLayout, QWidget, QFormLayout, 
                               QLineEdit, QPushButton, QHBoxLayout, QCheckBox, QFileDialog, 
                               QFrame, QLabel, QGroupBox, QListWidget, QListWidgetItem, 
                               QTextEdit, QMessageBox, QComboBox, QToolBox, QSpinBox, QApplication)
from PySide6.QtCore import Qt, QTimer, QUrl, QEvent
from PySide6.QtGui import QPixmap, QDesktopServices

from core.database import db
from core.workers import WorkerThread
from core.task_guard import core_task_guard
from core.tasks import (download_lock_keys, is_alive, resource_locks, task_center,
                        translate_lock_keys)
from app.services.tasks import (ChapterTask, FilterCriteria, Scope, TaskContext, TaskKind,
                                build_tasks, download_watermark, to_chapter_task, to_translate_payloads)
from ui.i18n import tr
from core.utils import (generate_white_cover, resolve_cover_path, find_local_cover,
                        manga_folder_path)
from reader import MangaReader
from fast_scrapers import clean_filename

# 翻译链路（saber_api_client → pipeline → torch/transformers/manga_ocr）不在启动时 import，
# 否则启动要多等约 9 秒；真正点“翻译”时再在函数内 import（见 run_translator / execute_translation）。

# 三个对话框拆成了独立模块；这里保留同名导出，旧的 `from ui.dialogs import SettingsDialog, AddMangaDialog, DetailDialog` 继续可用。
from ui.add_manga_dialog import AddMangaDialog      # noqa: F401
from ui.settings_dialog import SettingsDialog       # noqa: F401


class DetailDialog(QDialog):
    def __init__(self, manga_id, parent=None):
        super().__init__(parent)
        self.manga_id = manga_id
        self._core_task_token = None
        self._cover_fetching = False
        self.manga_info = db.get_manga_detail(manga_id)
        self.setWindowTitle(f"详情: {self.manga_info['title_romaji']}")
        self.resize(900, 650)
        self.init_ui()
        # 章节列表的磁盘扫描（几百章）放到窗口画出来之后再做，点击漫画时不再先卡一下
        self.list_widget.addItem("正在加载章节列表...")
        QTimer.singleShot(0, self.load_chapters)
        # 本地（数据库记录 + 漫画目录）都没有封面时，等界面显示出来再去源站补一张
        QTimer.singleShot(600, lambda: self.fetch_cover_from_source(manual=False))

    def init_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        # --- 顶部区域 ---
        top_frame = QFrame()
        top_layout = QHBoxLayout(top_frame)
        
        self.lbl_cover = QLabel()
        self.lbl_cover.setFixedSize(150, 220)
        self.lbl_cover.setStyleSheet("background: #EEE; border: 1px solid #DDD;")
        self.update_cover_display()
        
        info_group = QGroupBox("元数据编辑")
        info_layout = QFormLayout()
        
        # 【修改】调整输入框定义顺序，虽然后面 addRow 顺序才是关键，但保持一致更好
        self.edit_zh = QLineEdit(self.manga_info['title_zh'] or "")
        self.edit_jp = QLineEdit(self.manga_info['title_jp'] or "")
        self.edit_romaji = QLineEdit(self.manga_info['title_romaji'] or "")
        
        btn_upload = QPushButton("上传封面")
        btn_upload.clicked.connect(self.upload_cover)
        
        btn_fetch_cover = QPushButton("⬇️ 从源站获取封面")
        btn_fetch_cover.clicked.connect(lambda: self.fetch_cover_from_source(manual=True))
        
        btn_save_info = QPushButton("💾 保存修改")
        btn_save_info.setStyleSheet("background: #E8F5E9; font-weight: bold; color: #2E7D32;")
        btn_save_info.clicked.connect(self.save_manga_info)
        
        btn_hbox = QHBoxLayout()
        btn_hbox.addWidget(btn_upload)
        btn_hbox.addWidget(btn_fetch_cover)
        btn_hbox.addWidget(btn_save_info)
        
        # 【修改】严格按照 中文 > 日文 > 罗马音 的顺序添加行
        info_layout.addRow("中文名", self.edit_zh)
        info_layout.addRow("日文名", self.edit_jp)
        info_layout.addRow("罗马音", self.edit_romaji)
        info_layout.addRow(btn_hbox)
        
        btn_layout = QVBoxLayout()
        btn_refresh = QPushButton("🔄 更新章节")
        btn_refresh.clicked.connect(self.refresh_chapters)
        
        # 将原有的按钮修改为类属性并默认禁用
        self.btn_trans = QPushButton("🤖 启动机翻")
        self.btn_trans.setEnabled(False)
        self.btn_trans.clicked.connect(self.run_translator)
        
        btn_folder = QPushButton("📂 打开目录")
        btn_folder.clicked.connect(self.open_folder)
        
        # 新增：术语表按钮
        btn_glossary = QPushButton("📖 术语表")
        btn_glossary.setStyleSheet("background: #FFF9C4; color: #F57F17; font-weight: bold;")
        btn_glossary.clicked.connect(self.open_glossary_editor)

        btn_import = QPushButton("📥 导入漫画")
        btn_import.setStyleSheet("background: #E3F2FD; color: #1565C0; font-weight: bold;")
        btn_import.clicked.connect(self.import_local_chapter)
        
        btn_delete = QPushButton("❌ 删除记录")
        btn_delete.setStyleSheet("color: red;")
        btn_delete.clicked.connect(self.delete_manga_confirm)
        
        # 修改循环
        for btn in[btn_refresh, self.btn_trans, btn_folder, btn_glossary, btn_import, btn_delete]:
            btn_layout.addWidget(btn)
        btn_layout.addStretch()

        info_group.setLayout(info_layout)
        top_layout.addWidget(self.lbl_cover)
        top_layout.addWidget(info_group, 1)
        top_layout.addLayout(btn_layout) 
        

        # --- 中部：章节列表 ---
        list_group = QGroupBox("章节列表")
        list_layout = QVBoxLayout(list_group)
        
        self.list_widget = QListWidget()
        self.list_widget.setAlternatingRowColors(True)
        self.list_widget.itemDoubleClicked.connect(self.on_chapter_double_click)
        self.list_widget.setContextMenuPolicy(Qt.CustomContextMenu)
        self.list_widget.customContextMenuRequested.connect(self.on_chapter_context_menu)
        
        # 启用多选模式与框选功能
        from PySide6.QtWidgets import QAbstractItemView
        self.list_widget.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.list_widget.setDragEnabled(False) # 我们不需要拖拽移动，只需要框选
        
        # 监听选择变化，同步勾选框
        self.list_widget.itemSelectionChanged.connect(self.on_selection_changed)
        
        # [新增] 安装事件过滤器以拦截空格键
        self.list_widget.installEventFilter(self)
        
        ctrl_layout = QHBoxLayout()
        # [修改] 替换为是否追更
        self.chk_follow = QCheckBox("是否追更")
        is_following = 1
        # 此时 self.manga_info 是 Row 对象，可以通过索引访问
        # 原始字段8个，新增2个，is_following 是第8个(下标从0开始)
        if len(self.manga_info) > 8:
            is_following = self.manga_info[8]
        self.chk_follow.setChecked(is_following == 1)
        self.chk_follow.stateChanged.connect(self.toggle_follow)

        btn_dl_sel = QPushButton("下载选中")
        btn_dl_sel.clicked.connect(self.download_selected)
        
        self.btn_trans_sel = QPushButton("翻译选中")
        self.btn_trans_sel.setEnabled(False)
        self.btn_trans_sel.clicked.connect(self.translate_selected)
        
        btn_dl_all = QPushButton("一键下载未下载")
        btn_dl_all.clicked.connect(self.download_pending)

        self.btn_cancel = QPushButton("⏹ 取消下载")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setStyleSheet("color: red;")
        self.btn_cancel.clicked.connect(self.cancel_download)
        
        # 新增取消翻译按钮
        self.btn_cancel_trans = QPushButton("⏹ 取消翻译")
        self.btn_cancel_trans.setEnabled(False)
        self.btn_cancel_trans.setStyleSheet("color: red;")
        self.btn_cancel_trans.clicked.connect(self.cancel_translation)
        
        btn_scroll_top = QPushButton("⏫ 顶部")
        btn_scroll_top.clicked.connect(lambda: self.list_widget.verticalScrollBar().setValue(self.list_widget.verticalScrollBar().minimum()))

        btn_scroll_bottom = QPushButton("⏬ 底部")
        btn_scroll_bottom.clicked.connect(lambda: self.list_widget.verticalScrollBar().setValue(self.list_widget.verticalScrollBar().maximum()))
        
        ctrl_layout.addWidget(self.chk_follow)
        ctrl_layout.addStretch()
        ctrl_layout.addWidget(self.btn_cancel)
        ctrl_layout.addWidget(self.btn_cancel_trans)
        ctrl_layout.addWidget(btn_dl_sel)
        ctrl_layout.addWidget(self.btn_trans_sel) 
        ctrl_layout.addWidget(btn_dl_all)
        ctrl_layout.addWidget(btn_scroll_top)
        ctrl_layout.addWidget(btn_scroll_bottom)

        list_layout.addWidget(self.list_widget)
        list_layout.addLayout(ctrl_layout)

        # --- 底部：日志 ---
        self.log_output = QTextEdit()
        self.log_output.setReadOnly(True)
        self.log_output.setMaximumHeight(120)
        self.log_output.document().setMaximumBlockCount(1000)
        self.log_output.setStyleSheet("background: #F5F5F5; font-family: Consolas; font-size: 11px;")

        layout.addWidget(top_frame)
        layout.addWidget(list_group, 1)
        layout.addWidget(self.log_output)

        # 翻译链路是本地模块，始终可用；不再起定时器反复探测
        self.update_server_status_ui(True)

    def update_cover_display(self):
        """显示封面：优先数据库记录，其次漫画目录里的封面文件，最后白占位。"""
        self.manga_info = db.get_manga_detail(self.manga_id)
        path = resolve_cover_path(self.manga_id, self.manga_info)
        if path and os.path.exists(path):
            pixmap = QPixmap(path).scaled(150, 220, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.lbl_cover.setPixmap(pixmap)
        else:
            temp_path = os.path.join(os.getcwd(), "temp_cover.png")
            generate_white_cover(temp_path)
            self.lbl_cover.setPixmap(QPixmap(temp_path))

    def fetch_cover_from_source(self, manual=False):
        """本目录里没有封面时，去源站抓一张（后台线程，不卡界面）。"""
        if getattr(self, '_cover_fetching', False):
            return
        local = resolve_cover_path(self.manga_id, self.manga_info)
        if local:
            self.update_cover_display()
            if manual:
                self.log(f"本地已有封面：{os.path.basename(local)}")
            return
        url = self.manga_info['source_url']
        if not url:
            if manual:
                self.log("该漫画没有源站链接，无法获取封面")
            return
        from core.utils import guess_source_from_url, manga_folder_path
        source = guess_source_from_url(url)
        if not source:
            if manual:
                self.log("无法识别源站类型，无法获取封面")
            return
        folder_path = manga_folder_path(self.manga_info)
        os.makedirs(folder_path, exist_ok=True)
        latest_chapter_url = db.latest_chapter_url(self.manga_id)
        self._cover_fetching = True
        self.log("正在从源站获取封面..." if manual else "本地没有封面，正在后台获取...")
        self._cover_worker = WorkerThread("download_cover", {
            "source": source,
            "url": url,
            "save_dir": folder_path,
            "manga_id": self.manga_id,
            "chapter_url": latest_chapter_url,
        }, key=f"dialog:{self.manga_id}:cover")
        self._cover_worker.finished_signal.connect(self._on_cover_fetch_done)
        self._cover_worker.start()

    def _on_cover_fetch_done(self, data):
        self._cover_fetching = False
        if data and data.get("type") == "cover_downloaded":
            self.update_cover_display()
            self.log("封面已更新")
            if self.parent() and hasattr(self.parent(), 'refresh_grid'):
                self.parent().refresh_grid()
        else:
            self.log("未能获取到封面")

    def upload_cover(self):
        f, _ = QFileDialog.getOpenFileName(self, "选择封面", filter="Images (*.png *.jpg *.jpeg)")
        if f:
            dest_dir = os.path.join(os.getcwd(), "covers")
            os.makedirs(dest_dir, exist_ok=True)
            ext = os.path.splitext(f)[1]
            dest_path = os.path.join(dest_dir, f"manga_{self.manga_id}{ext}")
            shutil.copy(f, dest_path)
            db.update_manga_cover(self.manga_id, dest_path)
            self.manga_info = db.get_manga_detail(self.manga_id)
            self.update_cover_display()
            self.log("封面已更新")

    def open_reader(self, cap, *, start_page=None, revert_to_reading=False):
        # [Fix] 解包 10 个参数
        cap_id, ch_str, orig_title, url, is_dl, local_path, source_site, is_trans, read_status, chapter_num = cap
        
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        safe_title = clean_filename(orig_title)
        
        # 1. 优先尝试使用 local_path
        raw_dir = ""
        if local_path and os.path.exists(local_path):
            raw_dir = local_path
        
        # 2. 如果 local_path 无效，尝试根据标题推断
        if not raw_dir or not os.path.exists(raw_dir):
            # 构造生肉目录 (新的两层结构)
            raw_dir = os.path.join(base_dir, folder, safe_title, safe_title)
            # 如果新结构不存在，尝试旧结构 (兼容性)
            if not os.path.exists(raw_dir):
                raw_dir = os.path.join(base_dir, folder, safe_title)

        # 构造熟肉目录 (推断)
        # 如果是 local_path，我们假设熟肉目录在同级或符合命名规范
        if local_path and os.path.exists(local_path):
            # 假设 local_path 是 .../safe_title/safe_title
            parent = os.path.dirname(local_path)
            trans_dir = os.path.join(parent, f"Trans_{os.path.basename(local_path)}")
        else:
            trans_dir = os.path.join(base_dir, folder, safe_title, f"Trans_{safe_title}")
        
        # 确定优先显示的目录：如果有翻译且有文件，优先显示翻译；否则显示生肉
        target_dir = raw_dir
        is_showing_trans = False
        
        import glob
        valid_exts = ('*.png', '*.jpg', '*.jpeg', '*.webp', '*.bmp', '*.gif', '*.tif', '*.tiff')
        
        def collect_images(dir_path):
            if not dir_path or not os.path.exists(dir_path):
                return []
            out = []
            try:
                # 避免使用 glob.glob，因为路径中的 [local] 等方括号会被误认为是通配符
                files = os.listdir(dir_path)
                for f in files:
                    full = os.path.join(dir_path, f)
                    if os.path.isfile(full):
                        # 检查扩展名
                        ext = os.path.splitext(f)[1].lower()
                        if ext in ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif', '.tif', '.tiff'):
                            if "Trans_" not in f:
                                out.append(full)
            except Exception as e:
                self.log(f"读取目录失败: {e}")
            return out

        # 检查翻译目录是否有图片
        trans_images = collect_images(trans_dir)
        
        if trans_images:
            target_dir = trans_dir
            is_showing_trans = True
        else:
            # 如果没有翻译，检查生肉
            if not os.path.exists(raw_dir):
                self.log(f"找不到章节目录: {raw_dir}")
                return
            
            raw_images = collect_images(raw_dir)
            
            # 如果两层目录没找到，尝试退回上一层找 (针对某些旧数据或手动移动的情况)
            if not raw_images:
                parent_dir = os.path.dirname(raw_dir)
                if os.path.exists(parent_dir) and os.path.normpath(parent_dir) != os.path.normpath(base_dir): # 防止回退过头
                     # 再次检查上一层
                     raw_images = collect_images(parent_dir)
                     if raw_images:
                         raw_dir = parent_dir
            
            if not raw_images:
                self.log(f"章节目录下没有找到图片: {raw_dir}")
                # 尝试列出目录下文件，辅助调试
                try:
                    files = os.listdir(raw_dir)
                    self.log(f"目录内容: {files[:5]}...")
                except: pass
                return
            
            # 修复：即使数据库里 is_downloaded 为 0，只要目录有图片也允许阅读
            if not is_dl:
                db.mark_chapter_downloaded(cap_id, raw_dir)
                is_dl = 1
                
        # 读取数据库最新阅读状态与上次退出页码
        latest_view = db.get_chapter_by_id(cap_id)
        latest_read_status = int(latest_view[8]) if latest_view is not None else int(read_status or 0)

        if start_page is None:
            if latest_read_status != 2:
                start_page = db.get_chapter_last_read_page(cap_id)
            else:
                start_page = 0

        # 状态同步：
        # - 从下一话第一页回退到上一话最后一页（revert_to_reading=True）或未读（0）时，置为在读（1）
        # - 已经标为已读（2）且是普通点开重温时，保留已读状态（不覆盖进度）
        if revert_to_reading or latest_read_status == 0:
            db.update_chapter_read_status(cap_id, 1)
            latest_read_status = 1
        self.load_chapters()
        
        glossary = ""
        try:
            if 'glossary' in self.manga_info.keys():
                glossary = self.manga_info['glossary'] or ""
        except Exception:      # noqa: BLE001
            glossary = ""
        self.reader = MangaReader(target_dir, parent=None, raw_path=raw_dir, trans_path=trans_dir,
                                  chapter_title=f"{ch_str} - {orig_title}", glossary=glossary,
                                  start_page=start_page)
        self.reader.page_changed.connect(lambda idx, cid=cap_id: self._on_reader_page_changed(cid, idx))
        self.reader.finished_reading.connect(lambda cid=cap_id: self.on_reading_finished(cid))
        self.reader.prev_chapter_requested.connect(lambda cid=cap_id: self.on_prev_chapter_requested(cid))
        if latest_read_status != 2:
            db.update_chapter_last_read_page(cap_id, self.reader.current_index)
        self.reader.show()
        
        self.reader.raise_()
        self.reader.activateWindow()

    def _on_reader_page_changed(self, cap_id, page_index):
        """非已读状态时实时记录当前阅读页码（含最后一页），退出再进可无缝接续。"""
        view = db.get_chapter_by_id(cap_id)
        if view is not None and int(view[8]) == 2:
            return
        db.update_chapter_last_read_page(cap_id, page_index)

    def on_chapter_double_click(self, item):
        cap = item.data(Qt.UserRole)
        self.open_reader(cap)

    def on_chapter_context_menu(self, pos):
        item = self.list_widget.itemAt(pos)
        if not item:
            return
        cap = item.data(Qt.UserRole)
        if not cap:
            return
        source_site = cap[6]
        if source_site != "local":
            return
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        cap_id = cap[0]
        act_del = menu.addAction("删除本地导入章节记录")
        chosen = menu.exec(self.list_widget.viewport().mapToGlobal(pos))
        if chosen != act_del:
            return
        if QMessageBox.question(self, "确认", "确定删除该本地导入章节记录？", QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        db.delete_chapter(cap_id)
        self.load_chapters()

    def on_reading_finished(self, cap_id):
        # 标绿，状态2，并清空断点页码
        db.update_chapter_read_status(cap_id, 2)
        db.update_chapter_last_read_page(cap_id, 0)
        self.load_chapters()
        self.log("章节阅读完成。")
        
        # 自动跳转逻辑
        chapters = db.get_chapters(self.manga_id)
        curr_idx = -1
        for i, cap in enumerate(chapters):
            if cap[0] == cap_id:
                curr_idx = i
                break
                
        # chapters 列表已经是 DESC(降序) 排列的 (例如：102话, 101话, 100话)
        # 如果当前在 100话 (索引2)，下一话 101话 的索引就是 curr_idx - 1 (即1)
        if curr_idx > 0:
            next_cap = chapters[curr_idx - 1]
            self.log(f"自动跳转到下一话: {next_cap[1]}")
            self.open_reader(next_cap, start_page=0)
        else:
            self.log("已经是最新一话，没有下一话可阅读。")

    def on_prev_chapter_requested(self, cap_id):
        """在当前话第一页继续向前翻 → 回到上一话的最后一页，并同步更新两话的阅读状态。"""
        chapters = db.get_chapters(self.manga_id)
        curr_idx = -1
        for i, cap in enumerate(chapters):
            if cap[0] == cap_id:
                curr_idx = i
                break

        # chapters 是 DESC 降序：上一话（更早一话）的索引是 curr_idx + 1
        if curr_idx < 0 or curr_idx + 1 >= len(chapters):
            self.log("已经是第一话，没有上一话可返回。")
            return

        # 当前话若是刚进来还停在第一页的“在读(1)”，退回上一话时同步恢复为“未读(0)”
        curr_view = db.get_chapter_by_id(cap_id)
        if curr_view is not None and int(curr_view[8]) == 1:
            db.update_chapter_read_status(cap_id, 0)
            db.update_chapter_last_read_page(cap_id, 0)

        prev_cap = chapters[curr_idx + 1]
        self.log(f"返回上一话最后一页: {prev_cap[1]}")
        self.open_reader(prev_cap, start_page="last", revert_to_reading=True)
    
    def save_manga_info(self):
        new_zh = self.edit_zh.text().strip()
        old_folder = self.manga_info['folder_name']
        data = {
            'zh': new_zh,
            'jp': self.edit_jp.text().strip(),
            'romaji': self.edit_romaji.text().strip(),
            'cover': self.manga_info['cover_path']
        }
        
        # 文件夹重命名支持
        if new_zh and new_zh != self.manga_info['title_zh']:
            busy = resource_locks.conflict_for(download_lock_keys(self.manga_id) + translate_lock_keys(self.manga_id))
            if busy:
                self.log(f"任务正在使用漫画目录，暂时不能重命名：{busy}")
                return
            new_folder = clean_filename(new_zh)
            base_dir = db.get_setting("base_dir")
            old_path = os.path.join(base_dir, old_folder)
            new_path = os.path.join(base_dir, new_folder)
            
            if os.path.exists(old_path) and not os.path.exists(new_path):
                try:
                    os.rename(old_path, new_path)
                    db.conn.cursor().execute("UPDATE manga SET folder_name=? WHERE id=?", (new_folder, self.manga_id))
                    db.conn.commit()
                    
                    # [修改] 自动修正封面路径或重新检测
                    old_cover = self.manga_info['cover_path']
                    if old_cover:
                        # 尝试简单路径替换
                        new_cover_path = old_cover.replace(old_folder, new_folder)
                        if os.path.exists(new_cover_path):
                            data['cover'] = new_cover_path
                            db.update_manga_cover(self.manga_id, new_cover_path)
                            self.log(f"封面路径已自动修正")
                        else:
                            # 如果路径替换失败，就在新目录里重新找一次封面文件
                            found = find_local_cover(new_path)
                            if found:
                                data['cover'] = found
                                db.update_manga_cover(self.manga_id, found)
                                self.log(f"已重新检测并设置封面: {os.path.basename(found)}")

                except Exception as e:
                    self.log(f"重命名文件夹失败: {e}")

        db.update_manga_info(self.manga_id, data)
        self.manga_info = db.get_manga_detail(self.manga_id)
        
        self.log("✅ 漫画元数据已保存！")
        
        if self.parent():
            self.parent().refresh_grid()

    def toggle_follow(self, state):
        db.update_manga_following(self.manga_id, 1 if state else 0)
        self.log(f"追更状态已更新: {'是' if state else '否'}")

    def load_chapters(self):
        # 列表内容量大（几百章）时，先把界面上的旧内容清掉并只做一次批量写库：
        # 以前是「每章一条 UPDATE + 一次 commit」，几百章就是几百次落盘，打开详情页会卡。
        self.list_widget.setUpdatesEnabled(False)
        try:
            self.list_widget.clear()
            chapters = db.get_chapters(self.manga_id)
            
            context = self._task_context()
            for cap in chapters:
                cap_id, ch_str, orig_title, url, is_dl, local_path, source_site, is_trans, read_status, chapter_num = cap
                task = to_chapter_task(cap, TaskKind.TRANSLATE, context)
                actual_images, trans_images = task.raw_images, task.trans_images
                is_dl = int(actual_images > 0 and not task.is_partial())
                is_trans = int(task.really_translated())
                local_path = task.chapter_dir or local_path

                dl_icon = "✅" if is_dl else "⬜"
                tr_icon = "✅" if is_trans else "⬜"
                status_text = f"[下:{dl_icon}|翻:{tr_icon}]"
                
                progress_text = ""
                if is_dl and not is_trans and trans_images > 0 and actual_images > 0:
                    progress_text = f" ({trans_images}/{actual_images})"
                
                # 阅读状态标色逻辑
                status_val = int(read_status) if read_status else 0
                read_mark = ""
                if status_val == 1:
                    read_mark = " 🔵[阅读中]"
                elif status_val == 2:
                    read_mark = " 🟢[已读]"
                
                source_tag = "" if source_site == "local" else (f"[{source_site}]" if source_site else "")
                text = f"{status_text} {ch_str} - {orig_title} {source_tag}{progress_text}{read_mark}"
                
                item = QListWidgetItem(text)
                item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
                item.setCheckState(Qt.Unchecked) 
                # 存入 item 的 UserRole 数据同样是 10 元组，保持一致性
                new_cap = (cap_id, ch_str, orig_title, url, is_dl, local_path, source_site, is_trans, read_status, chapter_num)
                item.setData(Qt.UserRole, new_cap)
                self.list_widget.addItem(item)
            
        finally:
            self.list_widget.setUpdatesEnabled(True)

    def log(self, msg):
        timestamp = time.strftime("%H:%M:%S")
        self.log_output.append(f"[{timestamp}] {msg}")
        self.log_output.verticalScrollBar().setValue(self.log_output.verticalScrollBar().maximum())

    def _try_acquire_core_task(self, task_name):
        token, busy = core_task_guard.try_acquire(task_name)
        if token is None:
            QMessageBox.information(self, "提示", f"当前有任务正在执行：{busy}")
            self.log(f"拦截：当前有任务正在执行：{busy}")
            return None
        self._core_task_token = token
        return token

    def _release_core_task(self):
        """释放本对话框持有的核心任务令牌（可重复调用）。"""
        core_task_guard.release(getattr(self, "_core_task_token", None))
        self._core_task_token = None

    def refresh_chapters(self):
        url = self.manga_info['source_url']
        if not url:
            self.log("错误：该漫画没有关联源 URL。")
            return
        
        # 来源识别统一走注册表（core/sources/registry.py），不再各处硬编码
        from core.sources import registry
        adapter, source = registry.resolve_url(url)
        if adapter is None:
            self.log(f"无法识别来源: {url[:60]}")
            return
        
        title_zh = ""
        title_jp = ""
        title_romaji = ""
        try:
            title_zh = self.manga_info["title_zh"] or ""
        except Exception:
            pass
        try:
            title_jp = self.manga_info["title_jp"] or ""
        except Exception:
            pass
        try:
            title_romaji = self.manga_info["title_romaji"] or ""
        except Exception:
            pass
        title = title_zh or title_jp or title_romaji or ""
        self.log(f"正在检查: {title} ({source})")
        # 需要 URL 规范化的源站由能力声明决定，不在 UI 里写死站点名
        from core.sources import registry as source_registry
        adapter = source_registry.get(source)
        if adapter is not None and adapter.capabilities.canonical_url:
            try:
                scraper = adapter.scraper
                if hasattr(scraper, "canonical_manga_url"):
                    canonical_url = scraper.canonical_manga_url(url, fallback_title=title)
                    if canonical_url and canonical_url != url:
                        db.update_manga_source_url(self.manga_id, canonical_url)
                        url = canonical_url
                        self.manga_info["source_url"] = canonical_url
            except Exception:
                pass
        token = self._try_acquire_core_task("更新章节")
        if token is None:
            return
        self.workthread = WorkerThread("get_chapters", {"url": url, "source": source, "title": title},
                                       key=f"dialog:{self.manga_id}:chapters")
        self.workthread.finished_signal.connect(self.on_refresh_done)
        self.workthread.error_signal.connect(lambda e: self.log(f"错误：{e}"))
        self.workthread.progress_signal.connect(lambda msg: self.log(msg))
        self.workthread.finished.connect(self._release_core_task)
        self.workthread.start()

    def on_refresh_done(self, result):
        if result['type'] == 'chapters':
            db.save_chapters(self.manga_id, result['data'], result['source'])
            latest_text = None
            try:
                rows = db.get_chapters(self.manga_id)
                if rows:
                    latest = rows[0]
                    latest_text = latest[1]
                    if latest[2] and latest[2] != latest[1]:
                        latest_text = f"{latest[1]} - {latest[2]}"
            except Exception:
                latest_text = None

            if latest_text:
                self.log(f"检查完成，目前最新章节为 {latest_text}")
            else:
                self.log("检查完成，但未获取到最新章节信息")
            self.load_chapters()

    def _confirm_retranslate(self, already_translated_count: int, total_count: int) -> bool:
        """选中的章节包含已翻译话数时，弹窗确认是否覆盖重翻（支持勾选“不再提示”）。"""
        if already_translated_count <= 0:
            return True
        if db.get_setting("confirm_retranslate_chapter", "1") != "1":
            return True
        box = QMessageBox(self)
        box.setWindowTitle("确认重新翻译")
        box.setIcon(QMessageBox.Question)
        box.setText(
            f"本次待处理的 {total_count} 个章节中，有 {already_translated_count} 章已经翻译过。\n"
            "继续操作将覆盖并重新翻译这些章节，是否继续？"
        )
        btn_yes = box.addButton("重新翻译", QMessageBox.YesRole)
        box.addButton("取消", QMessageBox.NoRole)
        chk = QCheckBox("以后不再提示（可在「设置 → 常规设置」中重新开启）")
        box.setCheckBox(chk)
        box.exec()
        if box.clickedButton() != btn_yes:
            return False
        if chk.isChecked():
            db.set_setting("confirm_retranslate_chapter", "0")
        return True

    def run_translator(self):
        """启动机翻：若有选中/勾选章节则按选中处理（支持重翻确认）；否则从最新已翻之后续翻。"""
        selected = self._selected_items()
        if selected:
            self.translate_selected()
            return

        all_models = db.get_chapter_models(self.manga_id)
        tasks = build_tasks(all_models, TaskKind.TRANSLATE,
                            Scope.CATCHUP, context=self._task_context())
        if tasks:
            self.execute_translation(tasks)
            return

        # 若所有已下载章节都未在追更水位线之后：先续翻被中断的半翻章节（如重翻中途停止），再询问是否全部重翻
        all_dl_tasks = build_tasks(all_models, TaskKind.TRANSLATE, Scope.SELECTED,
                                   criteria=FilterCriteria(only_downloaded=True, only_untranslated=None),
                                   context=self._task_context())
        partial_tasks = [t for t in all_dl_tasks if t.translation_attempted and not t.really_translated()]
        if partial_tasks:
            self.execute_translation(partial_tasks)
            return

        already_translated = sum(1 for t in all_dl_tasks if t.really_translated())
        if already_translated > 0:
            if not self._confirm_retranslate(already_translated, len(all_dl_tasks)):
                self.log("已取消重新翻译。")
                return
            self.execute_translation(
                all_dl_tasks,
                force_retranslate_ids={t.chapter_id for t in all_dl_tasks if t.really_translated()},
            )
            return
        self.execute_translation([])

    def eventFilter(self, source, event):
        # 拦截 list_widget 的 KeyPress 事件
        if source == self.list_widget and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Space:
                items = self.list_widget.selectedItems()
                if items:
                    # 只要有一个是未勾选的，就全勾；全是已勾选的，才全不勾
                    has_unchecked = any(i.checkState() == Qt.Unchecked for i in items)
                    new_state = Qt.Checked if has_unchecked else Qt.Unchecked
                    
                    for item in items:
                        item.setCheckState(new_state)
                # 阻止事件继续传播，防止默认行为（只切换 focusItem）
                return True
        return super().eventFilter(source, event)

    def on_selection_changed(self):
        # 当用户使用鼠标框选或 Shift/Ctrl 多选时，自动同步 CheckBox 状态
        # 策略：不自动修改 CheckBox，而是让“下载选中”/“翻译选中”按钮同时识别 Selection 和 CheckBox。
        pass

    def keyPressEvent(self, event):
        # 监听空格键，切换当前选中项的 Check 状态
        if event.key() == Qt.Key_Space:
            # 必须使用 list_widget.selectedItems() 获取所有被框选的项目
            # 注意：默认的 keyPressEvent 处理可能会被 QListWidget 内部的键盘导航抢占
            # 所以如果焦点在 list_widget 上，可能需要安装事件过滤器或者在这里强制处理
            items = self.list_widget.selectedItems()
            if items:
                # 统计当前状态，决定是全勾还是全不勾
                # 只要有一个是未勾选的，就全勾；全是已勾选的，才全不勾
                has_unchecked = any(i.checkState() == Qt.Unchecked for i in items)
                new_state = Qt.Checked if has_unchecked else Qt.Unchecked
                
                for item in items:
                    item.setCheckState(new_state)
            
            # 阻止默认的空格行为（防止只触发当前 focusItem 的切换）
            event.accept()
            return
            
        super().keyPressEvent(event)

    def translate_selected(self):
        """翻译打勾或框选的项目：若包含已翻译章节，弹窗确认后覆盖重翻。"""
        models = [db.get_chapter_by_id(item.data(Qt.UserRole)[0])
                  for item in self._selected_items()
                  if item.data(Qt.UserRole) is not None]
        tasks = build_tasks(models, TaskKind.TRANSLATE, Scope.SELECTED,
                            criteria=FilterCriteria(only_downloaded=True, only_untranslated=None),
                            context=self._task_context())
        if not tasks:
            self.execute_translation([])
            return
        retrans_ids = {t.chapter_id for t in tasks if t.really_translated()}
        if retrans_ids:
            if not self._confirm_retranslate(len(retrans_ids), len(tasks)):
                self.log("已取消重新翻译。")
                return
        self.execute_translation(tasks, force_retranslate_ids=retrans_ids)

    def on_chapter_translated(self, cap_id):
        self.load_chapters()

    def open_folder(self):
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        path = os.path.join(base_dir, folder)
        os.makedirs(path, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def import_local_chapter(self):
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        full_path = os.path.join(base_dir, folder)
        os.makedirs(full_path, exist_ok=True)

        chosen_dir = QFileDialog.getExistingDirectory(self, "选择要导入的图片目录", full_path)
        if not chosen_dir:
            return

        valid_exts = ('.png', '.jpg', '.jpeg', '.webp', '.bmp', '.gif', '.tif', '.tiff')
        images = []
        chosen_dir_abs = os.path.abspath(chosen_dir)
        for root, _, files in os.walk(chosen_dir_abs):
            for f in files:
                full = os.path.join(root, f)
                if f.lower().endswith(valid_exts):
                    images.append(full)

        if not images:
            QMessageBox.information(self, "提示", "该目录下没有找到图片文件。")
            return

        def sort_key(p):
            rel = os.path.relpath(p, chosen_dir_abs)
            parts = re.split(r'(\d+)', rel)
            out = []
            for t in parts:
                if t.isdigit():
                    out.append(int(t))
                else:
                    out.append(t.lower())
            return out

        images.sort(key=sort_key)

        base_name = os.path.basename(os.path.normpath(chosen_dir_abs)) or "Imported"
        stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        title_original = f"{base_name} {stamp} [local]"
        chapter_str = f"Local {stamp}"

        safe_title = clean_filename(title_original)
        level_1_dir = os.path.join(full_path, safe_title)
        raw_dir = os.path.join(level_1_dir, safe_title)
        os.makedirs(raw_dir, exist_ok=True)

        for idx, src in enumerate(images):
            ext = os.path.splitext(src)[1].lower()
            dst_name = f"{idx + 1:04d}{ext}"
            dst = os.path.join(raw_dir, dst_name)
            shutil.copy2(src, dst)

        cap_id = db.add_local_chapter(
            self.manga_id,
            chapter_str=chapter_str,
            title_original=title_original,
            local_path=os.path.abspath(raw_dir),
            source_site="local",
        )

        self.load_chapters()
        for i in range(self.list_widget.count()):
            item = self.list_widget.item(i)
            cap = item.data(Qt.UserRole)
            if cap and cap[0] == cap_id:
                item.setCheckState(Qt.Checked)
                break

        self.log(f"✅ 已导入本地章节: {title_original} ({len(images)} 页)")

    def open_glossary_editor(self):
        """打开结构化术语表与联网校准对话框"""
        from ui.glossary_dialog import GlossaryDialog

        self.manga_info = db.get_manga_detail(self.manga_id)
        dlg = GlossaryDialog(self.manga_id, self.manga_info, parent=self)
        if dlg.exec() == QDialog.Accepted:
            self.manga_info = db.get_manga_detail(self.manga_id)
            self.log(f"术语表已更新（共 {len(dlg.store.entries)} 条）")

    def delete_manga_confirm(self):
        busy = resource_locks.conflict_for(download_lock_keys(self.manga_id) + translate_lock_keys(self.manga_id))
        if busy:
            self.log(f"任务正在使用漫画目录，暂时不能删除：{busy}")
            return
        msg_box = QMessageBox(self)
        msg_box.setWindowTitle("确认")
        msg_box.setText("确定要删除该漫画的记录吗？")
        cb = QCheckBox("同时删除本地文件")
        msg_box.setCheckBox(cb)
        msg_box.setStandardButtons(QMessageBox.Yes | QMessageBox.No)
        
        if msg_box.exec() == QMessageBox.Yes:
            if cb.isChecked():
                base_dir = db.get_setting("base_dir")
                folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
                try:
                    if not base_dir or not folder:
                        raise ValueError("漫画目录未配置")
                    library = Path(base_dir).resolve()
                    candidate = library / folder
                    path = candidate.resolve()
                    if path.parent != library or candidate.is_symlink() or path != candidate.absolute():
                        raise ValueError("漫画目录须为漫画库下的直接子目录")
                    if path.is_dir():
                        shutil.rmtree(path)
                    elif path.exists():
                        raise ValueError("漫画目录指向文件")
                except (OSError, ValueError) as error:
                    self.log(f"删除文件失败：{error}")
                    return
            
            db.delete_manga(self.manga_id)
            self.accept()
            if self.parent(): self.parent().refresh_grid()

    def _manga_label(self):
        info = self.manga_info
        try:
            return info['title_zh'] or info['title_jp'] or info['title_romaji'] or f"#{self.manga_id}"
        except Exception:      # noqa: BLE001
            return f"#{self.manga_id}"

    def _release_download_lock(self):
        keys = getattr(self, "_download_lock_keys", None)
        if keys:
            resource_locks.release(keys)
            self._download_lock_keys = None

    def _release_translate_lock(self):
        keys = getattr(self, "_translate_lock_keys", None)
        if keys:
            resource_locks.release(keys)
            self._translate_lock_keys = None

    def _release_job_locks(self):
        """释放本对话框占用的下载/翻译资源锁（关窗/停止时用）。"""
        self._release_download_lock()
        self._release_translate_lock()

    def _acquire_job_locks(self, kind, token):
        """占用资源；失败时回滚核心任务令牌并给出明确提示。

        kind: "download" | "translate"
        """
        keys = download_lock_keys(self.manga_id) if kind == "download" else translate_lock_keys(self.manga_id)
        action = tr("action.download") if kind == "download" else tr("action.translate")
        conflict = resource_locks.conflict_for(keys)
        if conflict:
            core_task_guard.release(token)
            self._core_task_token = None
            self.log(f"拦截：{conflict}")
            QMessageBox.information(self, "提示", tr("task.conflict", action=action, scope=conflict))
            return None
        owner = f"{self._manga_label()} 卡片页{action}"
        if not resource_locks.acquire(keys, owner):
            core_task_guard.release(token)
            self._core_task_token = None
            self.log(f"拦截：{tr('task.target_busy')}")
            QMessageBox.information(self, "提示", tr("task.target_busy"))
            return None
        if kind == "download":
            self._download_lock_keys = keys
        else:
            self._translate_lock_keys = keys
        return keys

    def execute_download(self, tasks):
        if not tasks:
            self.log("没有需要下载的章节。")
            return

        token = self._try_acquire_core_task("批量下载")
        if token is None:
            return
        if self._acquire_job_locks("download", token) is None:
            return
        
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        full_path = os.path.join(base_dir, folder)
        
        # 1. 创建线程
        self.workthread = WorkerThread("download", {"chapters": tasks, "base_dir": full_path},
                                       key=f"dialog:{self.manga_id}:download")        # 2. 连接信号
        self.workthread.finished_signal.connect(self.on_download_event)
        self.workthread.error_signal.connect(lambda e: self.log(e))
        self.workthread.progress_signal.connect(self.log)
        self.workthread.finished.connect(self._release_core_task)
        self.workthread.finished.connect(self._release_download_lock)
        
        # 3. [新增] 启动前启用取消按钮
        self.btn_cancel.setEnabled(True) 
        
        # 4. 启动线程
        self.workthread.start()
        self.log("下载任务已启动...")

    def on_download_event(self, data):
        if data.get("type") == "progress":
            self.load_chapters()
        elif data.get("type") == "done":
            # [新增] 完成后禁用取消按钮
            self.btn_cancel.setEnabled(False) 
            self.log(data.get("summary", "下载任务已结束。"))
            self.load_chapters()

    def download_selected(self):
        """下载打勾或框选的项目：**不动水位线**——选了什么就下什么（含已下载的，用来补全缺图）"""
        tasks, skipped_no_url, _skipped_old = self._collect_tasks(
            TaskKind.DOWNLOAD, Scope.SELECTED, use_watermark=False)
        if skipped_no_url:
            self.log(f"已跳过 {skipped_no_url} 个本地章节（无在线链接）")
        already_done = sum(1 for task in tasks if task.is_downloaded)
        if already_done:
            self.log(f"选中的章节中有 {already_done} 章标记为已下载，将重新核对并补全缺失图片")
        self.execute_download(tasks)

    def _selected_items(self):
        """合并 CheckBox 选中的和 HighLight 选中的（QListWidgetItem 不可哈希，用 id 去重）。"""
        selected_items = self.list_widget.selectedItems()
        checked_items = [self.list_widget.item(i) for i in range(self.list_widget.count())
                         if self.list_widget.item(i).checkState() == Qt.Checked]
        seen = set()
        items = []
        for item in selected_items + checked_items:
            if id(item) not in seen:
                items.append(item)
                seen.add(id(item))
        return items

    def _task_context(self):
        """构建任务用的上下文：保存目录 + 漫画标题 + 术语表。"""
        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        glossary = ""
        try:
            if 'glossary' in self.manga_info.keys():
                glossary = self.manga_info['glossary'] or ""
        except Exception:      # noqa: BLE001
            glossary = ""
        return TaskContext(base_dir=os.path.join(base_dir, folder),
                           manga_title=(self.manga_info['title_zh'] or self.manga_info['title_jp']
                                        or self.manga_info['title_romaji'] or ""),
                           manga_id=self.manga_id, glossary=glossary)

    def _all_chapters(self):
        """列表里的全部章节（从上到下 = 从新到旧），用来算追更水位线。"""
        return [self.list_widget.item(i).data(Qt.UserRole)
                for i in range(self.list_widget.count())]

    def _collect_tasks(self, kind, scope, items=None, criteria=None, use_watermark=True):
        """界面里的"要下哪些"统一走 app.services.tasks.build_tasks。

        默认按**追更水位线**过滤：从上往下遇到的最新一个"已下载"章节就是水位线，
        水位线本身和更早的章节都不再下载（旧的中间缺口不补）。
        `use_watermark=False` 用于"下载选中"——用户明确勾了哪几章就下哪几章。

        返回 (tasks, 被跳过的无链接章节数, 被水位线挡下的章节数)。
        """
        source = items if items is not None else [item.data(Qt.UserRole)
                                                 for item in self._selected_items()]
        chapters = [chapter for chapter in source if chapter is not None]
        context = self._task_context()
        stored = {chapter.id: chapter for chapter in db.get_chapter_models(self.manga_id)}
        models = [stored[chapter[0]] for chapter in chapters if chapter[0] in stored]
        watermark = None
        if kind is TaskKind.DOWNLOAD and use_watermark:
            # 水位线：库里的"已下载" + 漫画目录里真实存在的章节目录（磁盘兜底，
            # 否则库里没标记的漫画会从第一话重下整本）。
            watermark = download_watermark(stored.values(), base_dir=context.base_dir,
                                           manga_title=context.manga_title)
        tasks = build_tasks(models, kind, scope, criteria=criteria,
                            context=context, watermark=watermark)
        skipped_no_url = sum(1 for chapter in chapters
                             if not str(chapter[3] or "") or str(chapter[6] or "") == "local")
        skipped_old = 0
        if watermark is not None:
            skipped_old = sum(1 for chapter in chapters
                              if str(chapter[3] or "") and str(chapter[6] or "") != "local"
                              and float(chapter[9] or 0) <= float(watermark))
        return tasks, skipped_no_url, skipped_old

    def download_pending(self):
        tasks, skipped_no_url, skipped_old = self._collect_tasks(
            TaskKind.DOWNLOAD, Scope.PENDING, items=self._all_chapters())
        if skipped_no_url:
            self.log(f"已跳过 {skipped_no_url} 个本地章节（无在线链接）")
        if skipped_old:
            self.log(f"已跳过 {skipped_old} 章（在最新已下载章节及其之前，不再回补旧缺口）")
        if tasks:
            self.log(f"共 {len(tasks)} 章未下载，按从旧到新顺序开始下载（中途可点“取消下载”停止）")
        elif not skipped_old:
            self.log("没有需要下载的章节。")
        self.execute_download(tasks)

    def cancel_download(self):
        """发出取消请求，线程退出时释放资源。"""
        if is_alive(getattr(self, "workthread", None)):
            self.workthread.cancel()
            self.log("正在停止下载任务…")
        if is_alive(getattr(self, "trans_thread", None)):
            self.cancel_translation()
        self.btn_cancel.setEnabled(False)

    def reject(self):
        # Esc 和拒绝按钮也应等待后台退出，保留 finished 回调和任务锁。
        prefix = f"dialog:{self.manga_id}:"
        if any(key.startswith(prefix) for key in task_center.running_keys()):
            self.close()
            return
        super().reject()

    def closeEvent(self, event):
        prefix = f"dialog:{self.manga_id}:"
        running = [key for key in task_center.running_keys() if key.startswith(prefix)]
        if running:
            kinds = [tr(f"action.{kind}") for kind in ("download", "translate", "chapters")
                     if any(key.endswith(f":{kind}") for key in running)]
            what = "/".join(kinds) or "任务"
            if not getattr(self, "_waiting_to_close", False):
                reply = QMessageBox.question(
                    self, "确认退出", tr("dialog.close_running", title=self._manga_label(), what=what),
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if reply != QMessageBox.Yes:
                    event.ignore()
                    return
                self.log(tr("dialog.closing", what=what))
                self._waiting_to_close = True
                task_center.cancel_matching(prefix)
            event.ignore()
            QTimer.singleShot(100, self.close)
            return
        self._waiting_to_close = False
        self.trans_thread = None
        self.workthread = None
        self._release_job_locks()
        self._release_core_task()
        super().closeEvent(event)

    def start_translator_server(self):
        exe = db.get_setting("translator_path")
        if exe and os.path.exists(exe):
            self.log("正在启动翻译器...")
            subprocess.Popen(f'"{exe}"', shell=True)
        else:
            self.log("未配置机翻程序路径或路径无效")

    def check_server_status(self):
        # 翻译走本地链路，永远可用：不再每 2 秒新建一个探测线程
        self.update_server_status_ui(True)

    def update_server_status_ui(self, is_alive):
        self.btn_trans.setEnabled(is_alive)
        self.btn_trans_sel.setEnabled(is_alive)


    def execute_translation(self, tasks, *, force_retranslate_ids=None):
        if not tasks:
            self.log("没有找到已下载且待翻译的章节。")
            return

        token = self._try_acquire_core_task("漫画页面翻译")
        if token is None:
            return
        if self._acquire_job_locks("translate", token) is None:
            return

        base_dir = db.get_setting("base_dir")
        folder = self.manga_info['folder_name'] or self.manga_info['title_romaji']
        full_path = os.path.join(base_dir, folder)

        self.manga_info = db.get_manga_detail(self.manga_id)
        glossary = ""
        if 'glossary' in self.manga_info.keys():
            glossary = self.manga_info['glossary'] or ""
        
        worker_tasks = to_translate_payloads(tasks, base_dir=full_path, glossary=glossary)
        retrans_set = set(force_retranslate_ids or ())
        if retrans_set:
            for payload in worker_tasks:
                if payload.get("cap_id") in retrans_set:
                    payload["force_retranslate"] = True

        self.log(f"开始翻译任务，共计 {len(worker_tasks)} 个章节。")
        self.btn_cancel_trans.setEnabled(True)
        
        # 翻译链路在这里才加载（含 torch / transformers / manga_ocr）
        from saber_api_client import TranslationWorker
        self.trans_thread = TranslationWorker(worker_tasks, key=f"dialog:{self.manga_id}:translate")
        self.trans_thread.log_signal.connect(self.log)
        self.trans_thread.chapter_finished.connect(self.on_chapter_translated)
        self.trans_thread.finished.connect(self.on_translation_done)
        self.trans_thread.finished.connect(self._release_translate_lock)
        self.trans_thread.finished.connect(self._release_core_task)
        self.trans_thread.start()

    def on_translation_done(self):
        self.btn_cancel_trans.setEnabled(False)
        self.trans_thread = None
        self.log("所有翻译任务已结束。")
        self.load_chapters()

    def cancel_translation(self):
        if is_alive(getattr(self, 'trans_thread', None)):
            self.trans_thread.cancel()
            self.log("正在立即停止翻译任务…")
        self.btn_cancel_trans.setEnabled(False)
