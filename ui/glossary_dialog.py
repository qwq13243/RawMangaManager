"""漫画术语表与角色备忘编辑器（表格编辑 + 联网精确查译名/校准新增条目）。"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List, Optional

from PySide6.QtCore import QRectF, QSize, Qt, QThread, Signal
from PySide6.QtGui import QColor, QPainter
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.database import db
from core.saber.glossary import (
    SOURCE_LABELS,
    GlossaryEntry,
    GlossaryStore,
    lookup_web_glossary,
    parse_glossary,
    serialize_glossary,
)
from ui.theme import build_global_qss
from ui.visuals import ToggleSwitch, line_icon

logger = logging.getLogger("GlossaryDialog")

_SOURCE_COLORS = {
    "manual": ("#E0F2FE", "#075985"),
    "web": ("#DCFCE7", "#166534"),
    "auto": ("#FFEDD5", "#9A3412"),
}


class SourceBadgeDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        hint = super().sizeHint(option, index)
        return QSize(max(76, hint.width() + 24), hint.height())

    def paint(self, painter, option, index):
        row = QStyleOptionViewItem(option)
        self.initStyleOption(row, index)
        text, row.text = row.text, ""
        style = row.widget.style() if row.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, row, painter, row.widget)
        background, ink = _SOURCE_COLORS.get(index.data(Qt.UserRole), _SOURCE_COLORS["manual"])
        width = row.fontMetrics.horizontalAdvance(text) + 20
        height = min(row.rect.height() - 4, row.fontMetrics.height() + 7)
        bounds = QRectF(0, 0, width, height)
        bounds.moveCenter(QRectF(row.rect).center())
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(bounds, height / 2, height / 2)
        painter.setPen(QColor(ink))
        painter.setFont(row.font)
        painter.drawText(bounds, Qt.AlignCenter, text)
        painter.restore()


class _WebGlossaryLookupThread(QThread):
    """后台联网查询 Bangumi / 维基译名并校准新增术语，不阻塞界面。"""

    done_signal = Signal(dict)
    error_signal = Signal(str)

    def __init__(
        self,
        *,
        title_jp: str,
        title_zh: str,
        title_romaji: str,
        store: GlossaryStore,
        skip_updated: bool,
        subject_id: Optional[int] = None,
        parent=None,
    ):
        super().__init__(parent)
        self.title_jp = title_jp
        self.title_zh = title_zh
        self.title_romaji = title_romaji
        self.store = store
        self.skip_updated = skip_updated
        self.subject_id = subject_id
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def run(self):
        try:
            from core.saber.translator import (
                is_dedicated_glossary_search_enabled,
                run_glossary_llm_call,
            )

            result = lookup_web_glossary(
                title_jp=self.title_jp,
                title_zh=self.title_zh,
                title_romaji=self.title_romaji,
                existing=self.store,
                subject_id=self.subject_id,
                skip_updated=self.skip_updated,
                llm_call=lambda sp, up: run_glossary_llm_call(
                    sp, up, cancel_check=self._cancel_event.is_set
                ),
                dedicated_search_llm=is_dedicated_glossary_search_enabled(),
                cancel_check=self._cancel_event.is_set,
            )
            if not self._cancel_event.is_set():
                self.done_signal.emit(result)
        except Exception as err:      # noqa: BLE001
            if not self._cancel_event.is_set():
                logger.error("联网查询术语表失败: %s", err, exc_info=True)
                self.error_signal.emit(str(err))


class GlossaryDialog(QDialog):
    """漫画术语与角色备忘表格编辑器。"""

    def __init__(self, manga_id: int, manga_info: Any, parent=None):
        super().__init__(parent)
        self.manga_id = int(manga_id)
        self.manga_info = manga_info
        self._loading_table = False
        self._lookup_thread: Optional[_WebGlossaryLookupThread] = None

        raw_glossary = ""
        if manga_info is not None and "glossary" in manga_info.keys():
            raw_glossary = manga_info["glossary"] or ""
        self.store = parse_glossary(raw_glossary)

        self._title = (
            (manga_info["title_zh"] or manga_info["title_jp"] or manga_info["title_romaji"])
            if manga_info is not None else ""
        )
        self.setWindowTitle(f"术语表与角色备忘 - {self._title}" if self._title else "术语表与角色备忘")
        self.resize(920, 640)
        self.setStyleSheet(build_global_qss())
        self._init_ui()
        self._reload_table()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # 顶部：联网补全与增量选项
        top_row = QHBoxLayout()
        self.btn_web_lookup = QPushButton(line_icon("sources", "#FFFFFF"), "联网查译名 / 校准术语")
        self.btn_web_lookup.setProperty("primary", True)
        self.btn_web_lookup.clicked.connect(self.start_web_lookup)

        self.chk_skip_updated = ToggleSwitch("仅更新/校准新增条目（跳过已联网与手改项）")
        self.chk_skip_updated.setChecked(True)
        self.chk_skip_updated.setToolTip(
            "勾选后，之前已通过联网更新过或手动修改过的词条保持不动，"
            "仅校准后续翻译自动追加的新术语并补充联网新发现的角色。"
        )

        self.btn_pick_subject = QPushButton(line_icon("refresh"), "换一部作品")
        self.btn_pick_subject.setToolTip("若自动匹配到的 Bangumi 作品不对，可手动搜索并切换")
        self.btn_pick_subject.clicked.connect(self.pick_bangumi_subject)

        top_row.addWidget(self.btn_web_lookup)
        top_row.addWidget(self.chk_skip_updated, 1)
        top_row.addWidget(self.btn_pick_subject)
        layout.addLayout(top_row)

        self.lbl_status = QLabel("", objectName="secondary", textFormat=Qt.PlainText)
        self.lbl_status.setWordWrap(True)
        layout.addWidget(self.lbl_status)

        # 中部：术语表格
        surface = QFrame(objectName="surface")
        surface_layout = QVBoxLayout(surface)
        surface_layout.setContentsMargins(14, 14, 14, 12)
        surface_layout.setSpacing(12)
        self.table = QTableWidget(0, 4, objectName="glossaryTable")
        self.table.setHorizontalHeaderLabels(["日文原文", "中文译名", "备注", "来源"])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        vertical = self.table.verticalHeader()
        vertical.hide()
        vertical.setSectionResizeMode(QHeaderView.Fixed)
        vertical.setDefaultSectionSize(38)
        self.table.setItemDelegateForColumn(3, SourceBadgeDelegate(self.table))
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Interactive)
        header.setSectionResizeMode(1, QHeaderView.Interactive)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        header.setSectionResizeMode(3, QHeaderView.Fixed)
        self.table.setColumnWidth(0, 202)
        self.table.setColumnWidth(1, 182)
        self.table.setColumnWidth(3, 86)
        for column in range(3):
            self.table.horizontalHeaderItem(column).setTextAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self.table.horizontalHeaderItem(3).setTextAlignment(Qt.AlignCenter)
        self.table.itemChanged.connect(self._on_item_changed)
        surface_layout.addWidget(self.table, 1)

        hint = QLabel(
            "提示：双击单元格可直接修改（修改后自动标记为「手动」锁定，后续自动/联网更新永不覆盖）；"
            "悬停中文译名可查看台港别名参考。", objectName="secondary"
        )
        hint.setWordWrap(True)
        surface_layout.addWidget(hint)
        layout.addWidget(surface, 1)

        # 底部按钮
        bottom_row = QHBoxLayout()
        self.btn_add = QPushButton(line_icon("add"), "新增条目")
        self.btn_add.clicked.connect(self.add_empty_row)
        self.btn_del = QPushButton(line_icon("delete"), "删除选中")
        self.btn_del.clicked.connect(self.delete_selected_rows)
        btn_cancel = QPushButton("取消")
        btn_cancel.clicked.connect(self.reject)
        self.btn_save = QPushButton(line_icon("save", "#FFFFFF"), "保存术语表")
        self.btn_save.setProperty("primary", True)
        self.btn_save.clicked.connect(self.save_and_close)

        bottom_row.addWidget(self.btn_add)
        bottom_row.addWidget(self.btn_del)
        bottom_row.addStretch()
        bottom_row.addWidget(btn_cancel)
        bottom_row.addWidget(self.btn_save)
        layout.addLayout(bottom_row)

    def _refresh_status_label(self, extra: str = ""):
        parts = [f"当前共 {self.table.rowCount()} 条术语"]
        if self._title:
            parts.append(f"当前作品：{self._title}")
        sub = self.store.web_subject
        if isinstance(sub, dict) and sub.get("id"):
            name_cn = sub.get("name_cn") or ""
            name_jp = sub.get("name") or ""
            display = f"{name_cn}（{name_jp}）" if name_cn and name_jp and name_cn != name_jp else (name_cn or name_jp)
            parts.append(f"已关联 Bangumi 作品：{display}")
        if extra:
            parts.append(extra)
        self.lbl_status.setText(" | ".join(parts))

    def _set_source_cell(self, row: int, source: str):
        label = SOURCE_LABELS.get(source, "手动")
        item = QTableWidgetItem(label)
        item.setData(Qt.UserRole, source)
        item.setFlags(item.flags() & ~Qt.ItemIsEditable)
        item.setTextAlignment(Qt.AlignCenter)
        self.table.setItem(row, 3, item)

    def _reload_table(self):
        self._loading_table = True
        try:
            self.table.setRowCount(0)
            for entry in self.store.entries:
                self._append_entry_row(entry)
        finally:
            self._loading_table = False
        self._refresh_status_label()

    def _append_entry_row(self, entry: GlossaryEntry) -> int:
        row = self.table.rowCount()
        self.table.insertRow(row)
        src_item = QTableWidgetItem(entry.src)
        dst_item = QTableWidgetItem(entry.dst)
        note_item = QTableWidgetItem(entry.note)
        if entry.aliases:
            tip = "其他译名/别名参考：" + " / ".join(entry.aliases)
            dst_item.setToolTip(tip)
            dst_item.setData(Qt.UserRole, list(entry.aliases))
        self.table.setItem(row, 0, src_item)
        self.table.setItem(row, 1, dst_item)
        self.table.setItem(row, 2, note_item)
        self._set_source_cell(row, entry.source)
        return row

    def _on_item_changed(self, item: QTableWidgetItem):
        if self._loading_table or item.column() == 3:
            return
        # 用户手动编辑过任意字段 → 自动升为 manual 锁定
        self._loading_table = True
        try:
            self._set_source_cell(item.row(), "manual")
        finally:
            self._loading_table = False

    def collect_store_from_table(self) -> GlossaryStore:
        entries: List[GlossaryEntry] = []
        for row in range(self.table.rowCount()):
            src = (self.table.item(row, 0).text() if self.table.item(row, 0) else "").strip()
            dst_cell = self.table.item(row, 1)
            dst = (dst_cell.text() if dst_cell else "").strip()
            note = (self.table.item(row, 2).text() if self.table.item(row, 2) else "").strip()
            src_cell = self.table.item(row, 3)
            source = str(src_cell.data(Qt.UserRole) or "manual") if src_cell else "manual"
            aliases = list(dst_cell.data(Qt.UserRole) or []) if dst_cell else []
            if not src and not dst:
                continue
            entries.append(GlossaryEntry(src=src, dst=dst, note=note, source=source, aliases=aliases))
        return GlossaryStore(entries=entries, web_subject=self.store.web_subject)

    def add_empty_row(self):
        self._loading_table = True
        try:
            row = self._append_entry_row(GlossaryEntry(src="", dst="", note="", source="manual"))
        finally:
            self._loading_table = False
        self.table.setCurrentCell(row, 0)
        self.table.editItem(self.table.item(row, 0))
        self._refresh_status_label()

    def delete_selected_rows(self):
        rows = sorted({idx.row() for idx in self.table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.table.removeRow(row)
        self._refresh_status_label()

    def _set_busy(self, busy: bool, msg: str = ""):
        self.btn_web_lookup.setText("停止查询" if busy else "联网查译名 / 校准术语")
        self.btn_web_lookup.setIcon(line_icon("stop", "#9F1239") if busy else line_icon("sources", "#FFFFFF"))
        self.btn_web_lookup.setProperty("busy", busy)
        style = self.btn_web_lookup.style()
        style.unpolish(self.btn_web_lookup)
        style.polish(self.btn_web_lookup)
        self.btn_pick_subject.setEnabled(not busy)
        self.btn_save.setEnabled(not busy)
        if msg:
            self.lbl_status.setText(msg)

    def _manga_titles(self):
        if self.manga_info is None:
            return "", "", ""
        return (
            str(self.manga_info["title_jp"] or "").strip(),
            str(self.manga_info["title_zh"] or "").strip(),
            str(self.manga_info["title_romaji"] or "").strip(),
        )

    def start_web_lookup(self, checked: bool = False, *, subject_id: Optional[int] = None):
        if self._lookup_thread is not None and self._lookup_thread.isRunning():
            if not self._lookup_thread.is_cancelled:
                self._lookup_thread.cancel()
                self._set_busy(False, "已取消联网查询")
                return
            self._lookup_thread.wait(500)
            if self._lookup_thread.isRunning():
                self.lbl_status.setText("上一次查询正在收尾，请稍后再试…")
                return
        self.store = self.collect_store_from_table()
        title_jp, title_zh, title_romaji = self._manga_titles()
        if not any((title_jp, title_zh, title_romaji)) and not subject_id:
            QMessageBox.warning(self, "提示", "该漫画尚未填写日文名或中文名，无法联网搜索。")
            return

        use_subject_id = subject_id
        if use_subject_id is None and isinstance(self.store.web_subject, dict) and self.store.web_subject.get("id"):
            use_subject_id = int(self.store.web_subject["id"])

        from core.saber.translator import is_dedicated_glossary_search_enabled
        busy_msg = (
            "正在联网查询（Bangumi + 专用联网术语 API），请稍候..."
            if is_dedicated_glossary_search_enabled()
            else "正在联网查询 Bangumi / 维基角色译名，请稍候..."
        )
        self._set_busy(True, busy_msg)
        self._lookup_thread = _WebGlossaryLookupThread(
            title_jp=title_jp,
            title_zh=title_zh,
            title_romaji=title_romaji,
            store=self.store,
            skip_updated=self.chk_skip_updated.isChecked(),
            subject_id=use_subject_id,
            parent=self,
        )
        self._lookup_thread.done_signal.connect(self._on_web_lookup_done)
        self._lookup_thread.error_signal.connect(self._on_web_lookup_error)
        self._lookup_thread.start()

    def pick_bangumi_subject(self):
        title_jp, title_zh, title_romaji = self._manga_titles()
        default_kw = title_jp or title_zh or title_romaji
        kw, ok = QInputDialog.getText(self, "搜索 Bangumi 漫画条目", "输入漫画日文名或中文名：", text=default_kw)
        if not ok or not kw.strip():
            return
        self._set_busy(True, f"正在 Bangumi 搜索「{kw.strip()}」...")
        from core.saber.glossary import search_bangumi_subjects

        errors: List[str] = []
        try:
            cands = search_bangumi_subjects([kw.strip()], limit=8, errors=errors)
        finally:
            self._set_busy(False)
        if not cands:
            detail = f"\n\n错误详情：{errors[0]}" if errors else ""
            QMessageBox.information(self, "未找到", f"Bangumi 未找到与「{kw.strip()}」相关的漫画条目。{detail}")
            return
        labels = [
            f"{c['name_cn'] or c['name']}  |  {c['name']}  (ID:{c['id']})"
            for c in cands
        ]
        chosen_label, ok2 = QInputDialog.getItem(self, "选择对应作品", "请选择要关联的漫画条目：", labels, 0, False)
        if not ok2:
            return
        idx = labels.index(chosen_label)
        self.start_web_lookup(subject_id=int(cands[idx]["id"]))

    def _on_web_lookup_done(self, result: Dict[str, Any]):
        self._set_busy(False)
        chosen = result.get("chosen")
        candidates = result.get("candidates") or []
        sources_used = result.get("sources_used") or []
        errors = result.get("errors") or []
        if chosen is None and candidates and not sources_used:
            # 没达到高置信度自动匹配，弹出候选列表让用户确认，绝不误匹配
            labels = [
                f"{c['name_cn'] or c['name']}  |  {c['name']}  (ID:{c['id']})"
                for c in candidates
            ]
            chosen_label, ok = QInputDialog.getItem(
                self, "确认匹配作品",
                "未找到完全同名的条目，请手动确认是否为以下作品：",
                labels, 0, False,
            )
            if ok:
                idx = labels.index(chosen_label)
                self.start_web_lookup(subject_id=int(candidates[idx]["id"]))
            else:
                self._refresh_status_label("已取消匹配")
            return

        new_store: GlossaryStore = result["store"]
        stats = result.get("stats") or {}
        added = stats.get("added") or []
        calibrated = stats.get("calibrated") or []
        skipped = stats.get("skipped") or []

        self.store = new_store
        self._reload_table()
        summary = f"新增 {len(added)} 条 · 校准 {len(calibrated)} 条 · 跳过已更新 {len(skipped)} 条"
        if sources_used:
            summary = f"来源：{' + '.join(sources_used)} | {summary}"
        elif errors:
            summary = f"查询受阻：{errors[0]}（请检查代理/网络，或在「设置 → 术语表专用 API」配置专用搜索模型）"
        elif not added and not calibrated:
            summary = "未查到更多可补全的角色译名（可点击右上角「换一部作品」手动搜索，或在设置中配置专用术语搜索 API）"
        self._refresh_status_label(summary)

    def _on_web_lookup_error(self, message: str):
        self._set_busy(False)
        self._refresh_status_label(f"联网查询失败：{message}")
        QMessageBox.warning(self, "联网查询失败", f"未能完成联网查询：\n{message}")

    def save_and_close(self):
        self.store = self.collect_store_from_table()
        serialized = serialize_glossary(self.store)
        db.update_manga_glossary(self.manga_id, serialized)
        self.accept()

    def closeEvent(self, event):
        if self._lookup_thread is not None and self._lookup_thread.isRunning():
            self._lookup_thread.cancel()
            self._lookup_thread.wait(2000)
        super().closeEvent(event)
