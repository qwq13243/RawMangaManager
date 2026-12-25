import os
import json
import shutil
import time
import subprocess
import re
import datetime

from PySide6.QtWidgets import (QDialog, QVBoxLayout, QWidget, QFormLayout, 
                               QLineEdit, QPushButton, QHBoxLayout, QFileDialog,
                               QFrame, QLabel, QListWidget, QListWidgetItem, QButtonGroup,
                               QTextEdit, QMessageBox, QComboBox, QSpinBox, QApplication, QScrollArea,
                               QStackedWidget)
from PySide6.QtCore import Qt, QTimer, QUrl, QEvent, Signal
from PySide6.QtGui import QPixmap, QDesktopServices

from core.database import db
from core.db.settings import REMOTE_DOMAINS_DEFAULT_URL, coerce_value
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
from ui.visuals import ToggleSwitch, line_icon

# 翻译链路（saber_api_client → pipeline → torch/transformers/manga_ocr）不在启动时 import，
# 否则启动要多等约 9 秒；真正点“翻译”时再在函数内 import（见 run_translator / execute_translation）。


class SettingsDialog(QDialog):
    saved = Signal()

    def __init__(self, parent=None, *, embedded=False):
        super().__init__(parent)
        self.embedded = embedded
        self.setWindowTitle("系统设置")
        if embedded:
            self.setWindowFlags(Qt.Widget)
            self.setObjectName("embeddedSettings")
        else:
            self.resize(820, 690)
            self.setStyleSheet(build_global_qss())
        self.init_ui()

    @staticmethod
    def _hint(text):
        return QLabel(text, objectName="secondary", wordWrap=True)

    @staticmethod
    def _align_button(form, button):
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(button)
        form.addRow(row)

    def _group(self, page, name, tab_name=None):
        page.setObjectName("surface")
        form = page.layout()
        form.setContentsMargins(18, 16, 18, 16)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(10)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        form.insertRow(0, QLabel(name, objectName="sectionTitle"))
        for control in page.findChildren(QWidget):
            if (not isinstance(control, (QLineEdit, QComboBox, QSpinBox))
                    or isinstance(control.parentWidget(), (QComboBox, QSpinBox))):
                continue
            control.setFixedHeight(34)
            if isinstance(control, QSpinBox):
                control.setFixedWidth(90)
        for row_index in range(form.rowCount()):
            item = form.itemAt(row_index, QFormLayout.FieldRole)
            if item is not None and isinstance(item.layout(), QHBoxLayout):
                item.layout().setSpacing(8)
        scroll = QScrollArea(widgetResizable=True, objectName="settingsScroll")
        holder = QWidget(objectName="settingsScrollBody")
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 2, 4, 10)
        holder_layout.addWidget(page)
        holder_layout.addStretch()
        scroll.setWidget(holder)
        index = self._pages.addWidget(scroll)
        button = QPushButton(tab_name or name, checkable=True)
        button.setToolTip(name)
        button.setProperty("settingsTab", True)
        self._segments.addButton(button, index)
        self._segment_layout.addWidget(button)
        if index == 0:
            button.setChecked(True)

    def init_ui(self):
        outer = QHBoxLayout(self)
        if self.embedded:
            outer.setContentsMargins(0, 4, 0, 0)
        self._content = QWidget()
        self._content.setMaximumWidth(820)
        outer.addStretch()
        outer.addWidget(self._content, 1)
        outer.addStretch()
        layout = QVBoxLayout(self._content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        if self.embedded:
            layout.addWidget(QLabel("设置", objectName="pageTitle"))
            layout.addWidget(self._hint("全局配置 · AI 机翻、网络与阅读偏好"))
        segments = QFrame(objectName="settingsSegments")
        self._segment_layout = QHBoxLayout(segments)
        self._segment_layout.setContentsMargins(4, 4, 4, 4)
        self._segment_layout.setSpacing(2)
        layout.addWidget(segments, 0, Qt.AlignLeft)
        self._segments = QButtonGroup(self)
        self._pages = QStackedWidget()
        self._segments.idClicked.connect(self._pages.setCurrentIndex)
        layout.addWidget(self._pages, 1)
        
        # --- Page 1: 常规设置 ---
        page_general = QWidget()
        form_general = QFormLayout(page_general)
        
        self.dir_input = QLineEdit(db.get_setting("base_dir"))
        btn_browse = QPushButton("浏览...")
        btn_browse.clicked.connect(lambda: self.browse_dir(self.dir_input))
        h1 = QHBoxLayout(); h1.addWidget(self.dir_input); h1.addWidget(btn_browse)
        form_general.addRow("默认下载根目录", h1)

        self.retry = QLineEdit(db.get_setting("retry_count"))
        form_general.addRow("失败重试次数 (部分爬虫内置)", self.retry)

        self.spin_download_concurrency = QSpinBox()
        self.spin_download_concurrency.setRange(1, 16)
        try:
            dl_conc = int(db.get_setting("download_concurrency", "5") or 5)
        except (TypeError, ValueError):
            dl_conc = 5
        self.spin_download_concurrency.setValue(max(1, min(16, dl_conc)))
        self.spin_download_concurrency.setToolTip("单章内同时下载的图片数量（默认 5）")
        form_general.addRow("图片下载并发数", self.spin_download_concurrency)

        self.cb_confirm_retranslate = ToggleSwitch("重新翻译已翻译章节前弹出确认提示")
        self.cb_confirm_retranslate.setChecked(db.get_setting("confirm_retranslate_chapter", "1") == "1")
        self.cb_confirm_retranslate.setToolTip(
            "当「翻译选中」或「启动机翻」包含已翻译章节时，弹窗确认是否覆盖重翻；取消勾选则直接覆盖重翻。"
        )
        self.http_proxy = QLineEdit(db.get_setting("http_proxy", ""))
        self.http_proxy.setPlaceholderText("http://127.0.0.1:7897（留空使用默认网络）")
        form_general.addRow("源站 HTTP 代理", self.http_proxy)
        self.remote_domains_url = QLineEdit(db.get_setting("remote_domains_url", REMOTE_DOMAINS_DEFAULT_URL))
        form_general.addRow("远端域名表 HTTPS 地址", self.remote_domains_url)
        self.remote_domains_auto = ToggleSwitch("启动后和请求失败时自动同步")
        self.remote_domains_auto.setChecked(coerce_value("remote_domains_auto_sync", db.get_setting("remote_domains_auto_sync", "1")))
        form_general.addRow(self.remote_domains_auto)
        self.source_timeout = QSpinBox()
        self.source_timeout.setRange(1, 300)
        self.source_timeout.setValue(coerce_value("timeout", db.get_setting("timeout", "60")))
        form_general.addRow("请求超时（秒）", self.source_timeout)
        self.split_long = ToggleSwitch("拆分超长图片（源站可覆盖）")
        self.split_long.setChecked(db.get_setting("download_split_long_images", "1") == "1")
        form_general.addRow(self.split_long)
        self.reader_direction = QComboBox()
        for label, value in (("从右向左", "rtl"), ("从左向右", "ltr"), ("下滑条漫", "vertical")):
            self.reader_direction.addItem(label, value)
        self.reader_direction.setCurrentIndex(max(0, self.reader_direction.findData(db.get_setting("reader_direction", "rtl"))))
        form_general.addRow("阅读方向", self.reader_direction)
        from core.i18n import available_locales
        self.ui_language = QComboBox()
        for language in available_locales():
            self.ui_language.addItem({"zh": "简体中文", "en": "English", "ja": "日本語"}.get(language, language), language)
        self.ui_language.setCurrentIndex(max(0, self.ui_language.findData(db.get_setting("ui_language", "zh"))))
        form_general.addRow("界面语言（已翻译的文案）", self.ui_language)
        
        # --- Page 2: 翻译设置 ---
        page_trans = QWidget()
        form_trans = QFormLayout(page_trans)
        
        # 服务商清单来自注册表（新增服务商只改 core/trans/providers.py）
        from core.trans import registry as provider_registry
        self.provider_combo = QComboBox()
        self.provider_combo.addItems(provider_registry.keys())
        current_provider = db.get_setting('saber_model_provider', 'siliconflow')
        self.provider_combo.setCurrentText(current_provider)
        self.provider_combo.currentTextChanged.connect(self.on_provider_changed)
        form_trans.addRow("服务提供商", self.provider_combo)
        
        self.api_key_input = QLineEdit(db.get_setting('saber_api_key', ''))
        self.api_key_input.setEchoMode(QLineEdit.Password)
        self.api_key_input.setPlaceholderText("请输入 API Key")
        form_trans.addRow("API Key", self.api_key_input)
        
        # 自定义服务的 Base URL（选其它服务商时自动填内置地址并禁用）
        self.base_url_input = QLineEdit(db.get_setting('saber_base_url', ''))
        self.base_url_input.setPlaceholderText("例如 https://api.example.com/v1")
        form_trans.addRow("服务地址 Base URL", self.base_url_input)
        self.lbl_base_url_hint = self._hint("")
        form_trans.addRow(self.lbl_base_url_hint)
        
        # 模型：可下拉选择（获取模型列表后填充），也可以直接手输
        model_row = QHBoxLayout()
        self.model_combo = QComboBox()
        self.model_combo.setEditable(True)
        self.model_combo.setMinimumContentsLength(10)
        self.model_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        saved_model = db.get_setting('saber_model_name', '')
        saved_models = []
        try:
            saved_models = json.loads(db.get_setting('saber_model_list', '[]') or '[]')
        except Exception:
            saved_models = []
        for name in saved_models:
            self.model_combo.addItem(str(name))
        if saved_model:
            if self.model_combo.findText(saved_model) < 0:
                self.model_combo.addItem(saved_model)
            self.model_combo.setCurrentText(saved_model)
        else:
            self.model_combo.setEditText("Qwen/Qwen2.5-7B-Instruct")
        btn_models = QPushButton(line_icon("refresh"), "获取模型列表")
        btn_models.clicked.connect(self.on_fetch_models)
        model_row.addWidget(self.model_combo, 1)
        model_row.addWidget(btn_models)
        form_trans.addRow("模型名称", model_row)

        self.cb_use_lama = ToggleSwitch("启用 LAMA 修复")
        self.cb_use_lama.setChecked(db.get_setting('saber_use_lama', '1') == '1')

        # 低 RPM 限流适配（整章/跨页合并翻译 + 严格 RPM 上限控制）
        rpm_row = QHBoxLayout()
        self.cb_low_rpm_mode = ToggleSwitch("低 RPM 限流适配（跨页合并翻译）")
        self.cb_low_rpm_mode.setChecked(db.get_setting('saber_low_rpm_mode', '0') == '1')
        self.cb_low_rpm_mode.setToolTip(
            "适用于每分钟请求次数较低但 token 额度充足的 API（如 10 RPM / 300k TPM）：\n"
            "自动将多页气泡合并为极少次请求发送，并按右侧 RPM 上限严格平滑限流。"
        )
        self.spin_rpm_limit = QSpinBox()
        self.spin_rpm_limit.setRange(0, 600)
        self.spin_rpm_limit.setSpecialValueText("不限")
        try:
            rpm_val = int(db.get_setting('saber_rpm_limit', '60') or 60)
        except (TypeError, ValueError):
            rpm_val = 60
        self.spin_rpm_limit.setValue(max(0, min(600, rpm_val)))
        self.spin_rpm_limit.setToolTip("每分钟最大翻译 API 请求次数（0 表示不限）")
        self.cb_low_rpm_mode.toggled.connect(self._on_low_rpm_toggled)
        rpm_row.addWidget(self.cb_low_rpm_mode)
        rpm_row.addWidget(QLabel("RPM上限:"))
        rpm_row.addWidget(self.spin_rpm_limit)
        rpm_row.addStretch()
        form_trans.addRow("API 限流适配", rpm_row)

        self.cb_auto_glossary = ToggleSwitch("允许模型提取新术语（可能发送本话台词并计费）")
        self.cb_auto_glossary.setChecked(db.get_setting('saber_auto_glossary', '0') == '1')
        self.cb_auto_glossary.setToolTip(
            "开启后，每翻译完一话会自动从本话真实 OCR 对话中增量提取新人名/专名并写入术语表，"
            "下一话自动生效；联网查标准译名请在漫画详情页「术语表」中手动触发。"
        )

        # 翻译失败自动重试：批量里个别条目失败会逐条重试，整页有问题会整页重试
        retry_row = QHBoxLayout()
        self.spin_item_retries = QSpinBox(); self.spin_item_retries.setRange(0, 5)
        self.spin_item_retries.setValue(int(db.get_setting('saber_translate_item_retries', '2')))
        self.spin_page_retries = QSpinBox(); self.spin_page_retries.setRange(0, 5)
        self.spin_page_retries.setValue(int(db.get_setting('saber_translate_page_retries', '2')))
        retry_row.addWidget(QLabel("失败条目:")); retry_row.addWidget(self.spin_item_retries)
        retry_row.addWidget(QLabel("整页:")); retry_row.addWidget(self.spin_page_retries)
        retry_row.addStretch()
        form_trans.addRow("翻译失败自动重试", retry_row)
        form_trans.addRow("重翻确认提示", self.cb_confirm_retranslate)
        self.max_retries = QSpinBox()
        self.max_retries.setRange(0, 20)
        self.max_retries.setValue(coerce_value("saber_max_retries", db.get_setting("saber_max_retries", "3")))
        form_trans.addRow("API 请求重试次数", self.max_retries)
        form_trans.addRow(self._hint("批量翻译里个别气泡失败会逐条重试；整页仍有失败会整页重试，仍不行则保留原文。"))
        
        btn_test = QPushButton("测试连接")
        btn_test.clicked.connect(self.on_test_connection)
        self._align_button(form_trans, btn_test)
        
        self._group(page_trans, "AI 机翻与模型")
        self.on_provider_changed(self.provider_combo.currentText())
        
        # --- Page 3: 检测设置 ---
        page_detect = QWidget()
        form_detect = QFormLayout(page_detect)

        # 检测模型 & 分辨率
        self.detector_combo = QComboBox()
        self.detector_combo.addItem("DBNet（默认 · 精确文字掩膜）", "default")
        self.detector_combo.addItem("RT-DETR（极速漫画气泡 · 推荐）", "rtdetr")
        cur_det = db.get_setting('saber_detector_model', 'default')
        det_idx = self.detector_combo.findData(cur_det)
        self.detector_combo.setCurrentIndex(det_idx if det_idx >= 0 else 0)
        form_detect.addRow("气泡检测模型", self.detector_combo)

        self.detect_size_combo = QComboBox()
        self.detect_size_combo.addItem("1024 px（极速）", 1024)
        self.detect_size_combo.addItem("1536 px（均衡 · 默认）", 1536)
        self.detect_size_combo.addItem("2048 px（高精 · 小字更准）", 2048)
        cur_size = int(db.get_setting('saber_detect_size', '1536'))
        size_idx = self.detect_size_combo.findData(cur_size)
        self.detect_size_combo.setCurrentIndex(size_idx if size_idx >= 0 else 1)
        form_detect.addRow("DBNet 检测分辨率", self.detect_size_combo)
        form_detect.addRow(self._hint("RT-DETR 速度约快 2 倍且直接识别气泡/无框文字；DBNet 支持像素级文字掩膜并可调分辨率"))
        self.detector_combo.currentIndexChanged.connect(self._on_detector_changed)
        self._on_detector_changed()

        # Global Expand
        self.spin_expand_global = QSpinBox()
        self.spin_expand_global.setRange(0, 50)
        self.spin_expand_global.setSuffix("%")
        self.spin_expand_global.setValue(int(db.get_setting('saber_detect_expand_global', '0')))
        form_detect.addRow("整体扩展 (%)", self.spin_expand_global)
        form_detect.addRow(self._hint("向四周均匀扩展的百分比 (0-50%)"))
        
        # Directional Expand
        hbox_top_bottom = QHBoxLayout()
        self.spin_expand_top = QSpinBox(); self.spin_expand_top.setRange(0, 50); self.spin_expand_top.setSuffix("%")
        self.spin_expand_top.setValue(int(db.get_setting('saber_detect_expand_top', '0')))
        self.spin_expand_bottom = QSpinBox(); self.spin_expand_bottom.setRange(0, 50); self.spin_expand_bottom.setSuffix("%")
        self.spin_expand_bottom.setValue(int(db.get_setting('saber_detect_expand_bottom', '0')))
        hbox_top_bottom.addWidget(QLabel("上:")); hbox_top_bottom.addWidget(self.spin_expand_top)
        hbox_top_bottom.addWidget(QLabel("下:")); hbox_top_bottom.addWidget(self.spin_expand_bottom)
        form_detect.addRow("上下扩展 (%)", hbox_top_bottom)
        
        hbox_left_right = QHBoxLayout()
        self.spin_expand_left = QSpinBox(); self.spin_expand_left.setRange(0, 50); self.spin_expand_left.setSuffix("%")
        self.spin_expand_left.setValue(int(db.get_setting('saber_detect_expand_left', '0')))
        self.spin_expand_right = QSpinBox(); self.spin_expand_right.setRange(0, 50); self.spin_expand_right.setSuffix("%")
        self.spin_expand_right.setValue(int(db.get_setting('saber_detect_expand_right', '0')))
        hbox_left_right.addWidget(QLabel("左:")); hbox_left_right.addWidget(self.spin_expand_left)
        hbox_left_right.addWidget(QLabel("右:")); hbox_left_right.addWidget(self.spin_expand_right)
        form_detect.addRow("左右扩展 (%)", hbox_left_right)
        
        # Precise Mask
        form_detect.addRow(QLabel("<b>精确文字掩膜</b>"))
        
        self.spin_mask_dilate = QSpinBox()
        self.spin_mask_dilate.setRange(0, 50)
        self.spin_mask_dilate.setValue(int(db.get_setting('saber_mask_dilate_size', '10')))
        form_detect.addRow("膨胀大小 (px)", self.spin_mask_dilate)
        form_detect.addRow(self._hint("掩膜膨胀像素数"))
        
        self.spin_box_expand = QSpinBox()
        self.spin_box_expand.setRange(0, 100)
        self.spin_box_expand.setSuffix("%")
        self.spin_box_expand.setValue(int(db.get_setting('saber_mask_box_expand_ratio', '20')))
        form_detect.addRow("标注框扩大比例 (%)", self.spin_box_expand)
        form_detect.addRow(self._hint("标注框区域扩大百分比"))
        
        form_detect.addRow(QLabel("<b>渲染</b>"))
        self.cb_auto_font = ToggleSwitch("按气泡大小自动调整字号")
        self.cb_auto_font.setChecked(db.get_setting('saber_render_auto_font', '1') == '1')
        form_detect.addRow(self.cb_auto_font)

        font_row = QHBoxLayout()
        self.spin_font_min = QSpinBox(); self.spin_font_min.setRange(6, 72)
        self.spin_font_min.setValue(int(db.get_setting('saber_render_font_min', '14')))
        self.spin_font_max = QSpinBox(); self.spin_font_max.setRange(8, 200)
        self.spin_font_max.setValue(int(db.get_setting('saber_render_font_max', '42')))
        font_row.addWidget(QLabel("最小:")); font_row.addWidget(self.spin_font_min)
        font_row.addWidget(QLabel("最大:")); font_row.addWidget(self.spin_font_max)
        form_detect.addRow("字号范围 (px)", font_row)

        form_detect.addRow(self.cb_use_lama)
        self._group(page_detect, "检测、消字与渲染")

        # --- Page 4: 术语表专用 API ---
        page_glossary = QWidget()
        form_glossary = QFormLayout(page_glossary)

        proxy_row = QHBoxLayout()
        self.glossary_proxy_input = QLineEdit(db.get_setting('saber_glossary_proxy', ''))
        self.glossary_proxy_input.setPlaceholderText("留空使用系统代理；可填 http://127.0.0.1:7890")
        btn_detect_proxy = QPushButton(line_icon("search"), "读取系统代理")
        btn_detect_proxy.clicked.connect(self.on_detect_glossary_proxy)
        proxy_row.addWidget(self.glossary_proxy_input, 1)
        proxy_row.addWidget(btn_detect_proxy)
        form_glossary.addRow("联网代理地址", proxy_row)
        form_glossary.addRow(self._hint("用于 Bangumi / 维基查译名及下方术语专用 API（不受是否勾选独立 API 限制）"))

        self.cb_glossary_api_enabled = ToggleSwitch("启用独立的术语表 / 联网查译名 API（不占用主翻译 RPM）")
        self.cb_glossary_api_enabled.setChecked(db.get_setting('saber_glossary_api_enabled', '0') == '1')
        self.cb_glossary_api_enabled.setToolTip(
            "开启后，术语表联网搜索/校准与每话自动追加术语将使用下方独立 API；\n"
            "可接入支持联网搜索的 OpenAI 兼容模型（如 Perplexity / Gemini Search / 联网版模型等）。"
        )
        form_glossary.addRow(self.cb_glossary_api_enabled)

        self.glossary_provider_combo = QComboBox()
        self.glossary_provider_combo.addItems(provider_registry.keys())
        cur_g_provider = db.get_setting('saber_glossary_provider', 'custom') or 'custom'
        self.glossary_provider_combo.setCurrentText(cur_g_provider)
        self.glossary_provider_combo.currentTextChanged.connect(self.on_glossary_provider_changed)
        form_glossary.addRow("术语服务提供商", self.glossary_provider_combo)

        self.glossary_api_key_input = QLineEdit(db.get_setting('saber_glossary_api_key', ''))
        self.glossary_api_key_input.setEchoMode(QLineEdit.Password)
        self.glossary_api_key_input.setPlaceholderText("请输入术语专用 API Key")
        form_glossary.addRow("API Key", self.glossary_api_key_input)

        self.glossary_base_url_input = QLineEdit(db.get_setting('saber_glossary_base_url', ''))
        self.glossary_base_url_input.setPlaceholderText("例如 https://api.perplexity.ai 或 OpenAI 兼容 /v1 地址")
        form_glossary.addRow("服务地址 Base URL", self.glossary_base_url_input)
        self.lbl_glossary_base_url_hint = self._hint("")
        form_glossary.addRow(self.lbl_glossary_base_url_hint)

        g_model_row = QHBoxLayout()
        self.glossary_model_combo = QComboBox()
        self.glossary_model_combo.setEditable(True)
        self.glossary_model_combo.setMinimumContentsLength(10)
        self.glossary_model_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        saved_g_model = db.get_setting('saber_glossary_model_name', '')
        saved_g_models = []
        try:
            saved_g_models = json.loads(db.get_setting('saber_glossary_model_list', '[]') or '[]')
        except Exception:
            saved_g_models = []
        for name in saved_g_models:
            self.glossary_model_combo.addItem(str(name))
        if saved_g_model:
            if self.glossary_model_combo.findText(saved_g_model) < 0:
                self.glossary_model_combo.addItem(saved_g_model)
            self.glossary_model_combo.setCurrentText(saved_g_model)
        self.btn_glossary_models = QPushButton(line_icon("refresh"), "获取模型列表")
        self.btn_glossary_models.clicked.connect(self.on_fetch_glossary_models)
        g_model_row.addWidget(self.glossary_model_combo, 1)
        g_model_row.addWidget(self.btn_glossary_models)
        form_glossary.addRow("术语模型名称", g_model_row)

        self.cb_glossary_web_search = ToggleSwitch("该模型自带联网搜索能力（详情页查译名时直接联网检索台版/标准译名）")
        self.cb_glossary_web_search.setChecked(db.get_setting('saber_glossary_web_search', '1') == '1')
        form_glossary.addRow(self.cb_glossary_web_search)

        self.btn_glossary_test = QPushButton("测试术语 API 连接")
        self.btn_glossary_test.clicked.connect(self.on_test_glossary_connection)
        self._align_button(form_glossary, self.btn_glossary_test)

        self.cb_glossary_api_enabled.toggled.connect(self._on_glossary_api_toggled)
        self.on_glossary_provider_changed(self.glossary_provider_combo.currentText())
        self._on_glossary_api_toggled(self.cb_glossary_api_enabled.isChecked())

        form_glossary.insertRow(0, "自动术语表", self.cb_auto_glossary)
        self._group(page_glossary, "术语表与联网查词")
        self._group(page_general, "网络、源站同步与阅读缓存", "网络与阅读")
        
        btn_save = QPushButton("保存设置" if self.embedded else "保存并关闭")
        btn_save.setProperty("primary", True)
        self.save_notice = QLabel("修改后点击保存设置。" if self.embedded else "", objectName="secondary")
        footer = QHBoxLayout()
        footer.addWidget(self.save_notice)
        footer.addStretch()
        btn_save.clicked.connect(self.save_settings)
        footer.addWidget(btn_save)
        layout.addLayout(footer)

    def browse_dir(self, line_edit):
        d = QFileDialog.getExistingDirectory(self, "选择文件夹")
        if d: line_edit.setText(d)
    def browse_file(self, line_edit, filter_str):
        f, _ = QFileDialog.getOpenFileName(self, "选择文件", filter=filter_str)
        if f: line_edit.setText(f)

    def on_provider_changed(self, provider):
        if hasattr(self, "_selected_provider") and self._selected_provider != provider:
            self.api_key_input.clear()
        self._selected_provider = provider
        """切换服务商时更新 Base URL：内置服务显示固定地址，自定义服务才允许编辑。"""
        from core.trans import registry as provider_registry
        spec = provider_registry.get(provider)
        builtin = spec.default_base_url if spec else ""
        editable = bool(spec and spec.capabilities.base_url_from_settings)
        if editable:
            saved = db.get_setting('saber_base_url', '')
            self.base_url_input.setText(saved)
            self.base_url_input.setReadOnly(False)
            self.lbl_base_url_hint.setText("自定义服务：填 OpenAI 兼容地址，一般以 /v1 结尾；"
                                           "点「获取模型列表」可自动读取可用模型")
        else:
            self.base_url_input.setText(builtin)
            self.base_url_input.setReadOnly(True)
            note = (spec.capabilities.note if spec and spec.capabilities.note else "内置服务地址（自动使用，不可编辑）")
            self.lbl_base_url_hint.setText(note)
            if provider == "index_translate":
                from core.trans.adapters.index_translate import INDEX_TRANSLATE_MODELS
                cur_m = self.model_combo.currentText().strip()
                if cur_m not in INDEX_TRANSLATE_MODELS:
                    self.model_combo.clear()
                    self.model_combo.addItems(INDEX_TRANSLATE_MODELS)
                    self.model_combo.setCurrentText(INDEX_TRANSLATE_MODELS[0])
                    self._fetched_models = list(INDEX_TRANSLATE_MODELS)

    def _current_base_url(self):
        from core.trans import registry as provider_registry
        provider = self.provider_combo.currentText()
        spec = provider_registry.get(provider)
        if spec is not None and spec.capabilities.base_url_from_settings:
            return self.base_url_input.text().strip()
        return provider_registry.base_url_for(provider, self.base_url_input.text().strip())

    def _on_low_rpm_toggled(self, checked):
        """首次勾选低 RPM 适配且当前上限仍是默认值（60/0）时，自动预填 10 RPM。"""
        if checked and self.spin_rpm_limit.value() in (0, 60):
            self.spin_rpm_limit.setValue(10)

    def _on_detector_changed(self):
        is_dbnet = (self.detector_combo.currentData() == "default")
        self.detect_size_combo.setEnabled(is_dbnet)

    def _on_glossary_api_toggled(self, checked):
        for w in (
            self.glossary_provider_combo,
            self.glossary_api_key_input,
            self.glossary_base_url_input,
            self.glossary_model_combo,
            self.btn_glossary_models,
            self.cb_glossary_web_search,
            self.btn_glossary_test,
        ):
            w.setEnabled(bool(checked))

    def on_glossary_provider_changed(self, provider):
        if hasattr(self, "_selected_glossary_provider") and self._selected_glossary_provider != provider:
            self.glossary_api_key_input.clear()
        self._selected_glossary_provider = provider
        from core.trans import registry as provider_registry
        spec = provider_registry.get(provider)
        builtin = spec.default_base_url if spec else ""
        editable = bool(spec and spec.capabilities.base_url_from_settings)
        if editable:
            saved = db.get_setting('saber_glossary_base_url', '')
            self.glossary_base_url_input.setText(saved)
            self.glossary_base_url_input.setReadOnly(False)
            self.lbl_glossary_base_url_hint.setText("自定义服务：填 OpenAI 兼容地址，一般以 /v1 结尾")
        else:
            self.glossary_base_url_input.setText(builtin)
            self.glossary_base_url_input.setReadOnly(True)
            self.lbl_glossary_base_url_hint.setText("内置服务地址（自动使用，不可编辑）")

    def _current_glossary_base_url(self):
        from core.trans import registry as provider_registry
        provider = self.glossary_provider_combo.currentText()
        spec = provider_registry.get(provider)
        if spec is not None and spec.capabilities.base_url_from_settings:
            return self.glossary_base_url_input.text().strip()
        return provider_registry.base_url_for(provider, self.glossary_base_url_input.text().strip())

    def on_detect_glossary_proxy(self):
        from core.saber.glossary import detect_system_proxy
        detected = detect_system_proxy()
        if detected:
            self.glossary_proxy_input.setText(detected)
            QMessageBox.information(self, "读取成功", f"已读取到系统代理地址：\n{detected}")
        else:
            QMessageBox.information(self, "未检测到", "当前系统未启用代理或未设置环境变量，请手动填写。")

    def on_fetch_glossary_models(self):
        from core.saber.translator import list_models
        provider = self.glossary_provider_combo.currentText()
        base_url = self._current_glossary_base_url()
        api_key = self.glossary_api_key_input.text().strip()
        proxy = self.glossary_proxy_input.text().strip()
        if provider == 'custom' and not base_url:
            QMessageBox.warning(self, "提示", "请先填写术语专用服务的 Base URL")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            models, error = list_models(base_url, api_key, proxy=proxy)
        finally:
            QApplication.restoreOverrideCursor()
        if not models:
            QMessageBox.warning(self, "获取失败", f"未能获取模型列表：\n{error}\n\n地址：{base_url}")
            return
        current = self.glossary_model_combo.currentText().strip()
        self.glossary_model_combo.clear()
        self.glossary_model_combo.addItems(models)
        if current and current in models:
            self.glossary_model_combo.setCurrentText(current)
        elif current:
            self.glossary_model_combo.addItem(current)
            self.glossary_model_combo.setCurrentText(current)
        self._fetched_glossary_models = models
        QMessageBox.information(self, "获取成功", f"共获取到 {len(models)} 个模型，请在“术语模型名称”里选择。")

    def on_test_glossary_connection(self):
        provider = self.glossary_provider_combo.currentText()
        api_key = self.glossary_api_key_input.text().strip()
        model_name = self.glossary_model_combo.currentText().strip()
        base_url = self._current_glossary_base_url()
        proxy = self.glossary_proxy_input.text().strip()
        if provider == 'custom' and not base_url:
            QMessageBox.warning(self, "提示", "自定义服务需要填写 Base URL")
            return
        if not model_name:
            QMessageBox.warning(self, "提示", "请填写或选择术语模型名称")
            return
        from core.saber.translator import test_connection
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            success, msg = test_connection(provider, api_key, model_name, base_url, proxy=proxy)
        finally:
            QApplication.restoreOverrideCursor()
        if success:
            QMessageBox.information(self, "连接成功", f"术语专用 API 测试通过！\n{msg}\n\n模型：{model_name}")
        else:
            QMessageBox.critical(self, "连接失败", f"术语专用 API 测试未通过：\n{msg}")

    def on_fetch_models(self):
        """拉取服务商支持的模型列表，填进下拉框。"""
        from core.saber.translator import list_models
        provider = self.provider_combo.currentText()
        base_url = self._current_base_url()
        api_key = self.api_key_input.text().strip()
        if provider == 'custom' and not base_url:
            QMessageBox.warning(self, "提示", "请先填写自定义服务的 Base URL")
            return
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            models, error = list_models(base_url, api_key)
        finally:
            QApplication.restoreOverrideCursor()
        if not models:
            QMessageBox.warning(self, "获取失败", f"未能获取模型列表：\n{error}\n\n地址：{base_url}")
            return
        current = self.model_combo.currentText().strip()
        self.model_combo.clear()
        self.model_combo.addItems(models)
        if current and current in models:
            self.model_combo.setCurrentText(current)
        elif current:
            self.model_combo.addItem(current)
            self.model_combo.setCurrentText(current)
        self._fetched_models = models
        QMessageBox.information(self, "获取成功", f"共获取到 {len(models)} 个模型，请在“模型名称”里选择。")

    def on_test_connection(self):
        provider = self.provider_combo.currentText()
        api_key = self.api_key_input.text().strip()
        model_name = self.model_combo.currentText().strip()
        base_url = self._current_base_url()

        if provider == 'custom' and not base_url:
            QMessageBox.warning(self, "提示", "自定义服务需要填写 Base URL")
            return
        if not model_name:
            QMessageBox.warning(self, "提示", "请填写或选择模型名称")
            return

        from core.saber.translator import test_connection

        # 显示等待光标
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            success, msg = test_connection(provider, api_key, model_name, base_url)
        finally:
            QApplication.restoreOverrideCursor()
            
        if success:
            QMessageBox.information(self, "连接成功", f"测试通过！\n{msg}\n\n模型：{model_name}")
        else:
            QMessageBox.critical(self, "连接失败", f"测试未通过：\n{msg}")

    def save_settings(self):
        values = {}
        if not self.retry.text().strip().isdigit() or not 0 <= int(self.retry.text()) <= 12:
            QMessageBox.warning(self, "无法保存", "重试次数应为 0 到 12 的整数")
            return
        if self.spin_font_min.value() > self.spin_font_max.value():
            QMessageBox.warning(self, "无法保存", "最小字号不能大于最大字号")
            return
        # General（结尾统一一次事务写库）
        values["base_dir"] = self.dir_input.text()
        values["retry_count"] = self.retry.text()
        values["download_concurrency"] = str(self.spin_download_concurrency.value())
        values["confirm_retranslate_chapter"] = "1" if self.cb_confirm_retranslate.isChecked() else "0"
        values.update({"http_proxy": self.http_proxy.text().strip(),
                         "remote_domains_url": self.remote_domains_url.text().strip(),
                         "remote_domains_auto_sync": "1" if self.remote_domains_auto.isChecked() else "0",
                         "timeout": self.source_timeout.value(),
                         "download_split_long_images": "1" if self.split_long.isChecked() else "0",
                         "reader_direction": self.reader_direction.currentData(),
                         "ui_language": self.ui_language.currentData(),
                         "saber_max_retries": self.max_retries.value()})
        
        # Translation
        provider = self.provider_combo.currentText()
        model_name = self.model_combo.currentText().strip()
        values["saber_model_provider"] = provider
        values["saber_api_key"] = self.api_key_input.text()
        values["saber_model_name"] = model_name
        if provider == 'custom':
            values["saber_base_url"] = self.base_url_input.text().strip()
        # 记住拉取到的模型列表，下次打开设置时直接可选
        models = getattr(self, '_fetched_models', None)
        if models is None:
            models = [self.model_combo.itemText(i) for i in range(self.model_combo.count())]
        values["saber_model_list"] = json.dumps(models, ensure_ascii=False)
        values["saber_use_lama"] = "1" if self.cb_use_lama.isChecked() else "0"
        values["saber_low_rpm_mode"] = "1" if self.cb_low_rpm_mode.isChecked() else "0"
        values["saber_rpm_limit"] = str(self.spin_rpm_limit.value())
        values["saber_auto_glossary"] = "1" if self.cb_auto_glossary.isChecked() else "0"
        values["saber_translate_item_retries"] = str(self.spin_item_retries.value())
        values["saber_translate_page_retries"] = str(self.spin_page_retries.value())
        # Base URL, RPM, Retry, Mode are no longer in UI, but keep existing values or defaults in DB
        # We don't overwrite them here since input fields are gone.
        
        # 渲染
        values["saber_render_auto_font"] = "1" if self.cb_auto_font.isChecked() else "0"
        values["saber_render_font_min"] = str(self.spin_font_min.value())
        values["saber_render_font_max"] = str(self.spin_font_max.value())

        # Detection
        values["saber_detector_model"] = str(self.detector_combo.currentData() or "default")
        values["saber_detect_size"] = str(self.detect_size_combo.currentData() or 1536)
        values["saber_detect_expand_global"] = str(self.spin_expand_global.value())
        values["saber_detect_expand_top"] = str(self.spin_expand_top.value())
        values["saber_detect_expand_bottom"] = str(self.spin_expand_bottom.value())
        values["saber_detect_expand_left"] = str(self.spin_expand_left.value())
        values["saber_detect_expand_right"] = str(self.spin_expand_right.value())
        values["saber_mask_dilate_size"] = str(self.spin_mask_dilate.value())
        values["saber_mask_box_expand_ratio"] = str(self.spin_box_expand.value())

        # 术语表专用 API
        g_provider = self.glossary_provider_combo.currentText()
        g_model = self.glossary_model_combo.currentText().strip()
        values["saber_glossary_api_enabled"] = "1" if self.cb_glossary_api_enabled.isChecked() else "0"
        values["saber_glossary_provider"] = g_provider
        values["saber_glossary_api_key"] = self.glossary_api_key_input.text().strip()
        values["saber_glossary_model_name"] = g_model
        if g_provider == 'custom':
            values["saber_glossary_base_url"] = self.glossary_base_url_input.text().strip()
        g_models = getattr(self, '_fetched_glossary_models', None)
        if g_models is None:
            g_models = [self.glossary_model_combo.itemText(i) for i in range(self.glossary_model_combo.count())]
        values["saber_glossary_model_list"] = json.dumps(g_models, ensure_ascii=False)
        values["saber_glossary_web_search"] = "1" if self.cb_glossary_web_search.isChecked() else "0"
        from core.saber.glossary import normalize_proxy_url
        values["saber_glossary_proxy"] = normalize_proxy_url(self.glossary_proxy_input.text())

        changed = {k: v for k, v in values.items() if str(v) != db.get_setting(k, None)}
        try:
            if changed:
                db.set_settings(changed)
        except Exception as exc:
            QMessageBox.warning(self, "未保存", f"设置写入失败，已保留修改。{type(exc).__name__}")
            return

        if self.embedded:
            self.save_notice.setText("设置已保存。")
            self.saved.emit()
        else:
            self.accept()
