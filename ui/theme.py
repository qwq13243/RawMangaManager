"""界面常量与配色：集中一处，方便以后做主题/缩放/DPI 适配。

旧实现把 130/184/1.414/150/245/15/8/4 这些数字散落在 main_window.py、widgets.py、
fast_scrapers.py、workers.py 四个文件里，改一次要全线追。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict

from PySide6.QtGui import QFont


FONT_FAMILIES = ("Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", "sans-serif")


@dataclass(frozen=True)
class CardMetrics:
    card_h: int = 300
    cover_w: int = 156
    cover_padding: int = 12
    cover_ratio: float = 1.414          # 封面高 = 宽 × 1.414
    spacing: int = 18
    radius: int = 10

    @property
    def card_w(self) -> int:
        return self.cover_w + 2 * self.cover_padding

    @property
    def cover_h(self) -> int:
        return int(self.cover_w * self.cover_ratio)

    @property
    def row_height(self) -> int:
        return self.card_h + self.spacing


@dataclass(frozen=True)
class Palette:
    bg_canvas: str = "#F8FAFC"
    bg_sidebar: str = "#F1F5F9"
    bg_reader: str = "#EEF2F7"
    surface_card: str = "#FFFFFF"
    border_subtle: str = "#E2E8F0"
    accent_primary: str = "#0EA5E9"
    accent_hover: str = "#0284C7"
    accent_soft: str = "#E0F2FE"
    badge_unread: str = "#FB7185"
    status_ok: str = "#10B981"
    status_warn: str = "#F59E0B"
    status_err: str = "#E11D48"
    text_primary: str = "#0F172A"
    text_secondary: str = "#475569"
    card_bg: str = "transparent"
    border_pending: str = "#F59E0B"     # 最新话未下载或未翻译（暖琥珀黄）
    border_reading: str = "#0EA5E9"     # 最新话已翻译待阅读（清澈天蓝）
    border_done: str = "transparent"    # 最新话已读完或无章节
    dot_unread: str = "#FB7185"
    dot_done: str = "#10B981"
    dot_none: str = "#94A3B8"
    text: str = "#0F172A"
    text_muted: str = "#94A3B8"
    accent_check: str = "#E8F5E9"
    accent_catchup: str = "#FFF3E0"
    accent_stop: str = "#FFEBEE"


@dataclass(frozen=True)
class Theme:
    metrics: CardMetrics = field(default_factory=CardMetrics)
    palette: Palette = field(default_factory=Palette)
    sidebar_width: int = 200
    topbar_height: int = 54
    reader_topbar_height: int = 46


_current = Theme()


def current() -> Theme:
    return _current


def card_style(theme: Theme, border_color: str) -> str:
    m = theme.metrics
    p = theme.palette
    radius = m.radius + 2
    if border_color == p.border_pending:
        bg = "rgba(255, 251, 235, 224)"
        hover_bg = "rgba(254, 243, 199, 242)"
        hover_border = "#D97706"
    elif border_color == p.border_reading:
        bg = "rgba(240, 249, 255, 230)"
        hover_bg = "rgba(224, 242, 254, 245)"
        hover_border = p.accent_hover
    else:
        bg = p.card_bg
        hover_bg = "rgba(255, 255, 255, 175)"
        hover_border = "#CBD5E1"
    return f"""
                DraggableCard {{
                    background: {bg};
                    border: 2px solid {border_color};
                    border-radius: {radius}px;
                    padding: 0;
                    text-align: center;
                }}
                DraggableCard:hover {{
                    background: {hover_bg};
                    border: 2px solid {hover_border};
                }}
            """


def apply_application_theme(app):
    app.setStyle("Fusion")
    font = QFont(FONT_FAMILIES[0], 10)
    font.setFamilies(list(FONT_FAMILIES))
    font.setStyleStrategy(QFont.PreferAntialias)
    app.setFont(font)
    app.setStyleSheet(build_global_qss())


def build_global_qss(theme=None) -> str:
    palette = (theme or current()).palette
    families = ", ".join(f'"{family}"' for family in FONT_FAMILIES)
    assets = Path(__file__).resolve().with_name("assets").as_posix()
    return f"""
        * {{ font-family: {families}; }}
        QLabel, QAbstractButton, QLineEdit, QComboBox, QAbstractSpinBox, QAbstractItemView, QTextEdit, QMenu {{ font-size: 13px; }}
        QMainWindow, QWidget#workspace {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #F8FAFC, stop:0.58 #F3F8FD, stop:1 #EAF2FA); color: {palette.text_primary}; }}
        QDialog, QMessageBox, QInputDialog {{ background: {palette.bg_canvas}; color: {palette.text_primary}; }}
        QDialog#embeddedSettings {{ background: transparent; }}
        QMenu {{ background: white; color: {palette.text_primary}; padding: 5px; border: 1px solid #DCE6F0; border-radius: 10px; }}
        QMenu::item {{ padding: 6px 24px 6px 12px; border-radius: 6px; }}
        QMenu::item:selected {{ color: #075985; background: {palette.accent_soft}; }}
        QMenu::item:disabled {{ color: #64748B; }}
        QMenu::separator {{ height: 1px; background: #DCE6F0; margin: 4px 6px; }}
        QWidget#sidebar {{ background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #F7F9FB, stop:1 #EAF1F7); border-right: 1px solid #DCE6F0; }}
        QWidget#topbar {{ background: rgba(255,255,255,200); border-bottom: 1px solid #DCE6F0; }}
        QLabel#brand {{ color: {palette.text_primary}; font-size: 13px; font-weight: 700; }}
        QLabel#brandMark {{ color: white; font-weight: 800; font-size: 13px; background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #38BDF8, stop:1 #0677B0); border-radius: 7px; }}
        QLineEdit#librarySearch {{ background: #F3F7FA; padding: 6px 14px; border: 1px solid #DCE6F0; border-radius: 15px; }}
        QLineEdit#librarySearch:focus {{ background: #FFFFFF; border-color: #38BDF8; }}
        QWidget#surface, QGroupBox {{ background: {palette.surface_card}; border: 1px solid {palette.border_subtle}; border-radius: 12px; }}
        QGroupBox {{ margin-top: 14px; padding-top: 8px; }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 12px; padding: 0 4px; }}
        QLabel {{ color: {palette.text_primary}; background: transparent; }}
        QLabel#pageTitle {{ font-size: 22px; font-weight: 700; }}
        QLabel#heroTitle {{ font-size: 24px; font-weight: 700; }}
        QLabel#sectionTitle {{ font-size: 15px; font-weight: 600; }}
        QLabel#notice {{ color: #35516A; background: rgba(255,255,255,170); border: 1px solid #DCE6F0; border-radius: 9px; padding: 10px 13px; }}
        QLabel#domainText {{ color: #25445C; background: #F3F7FA; border: 1px solid #E2E8F0; border-radius: 7px; padding: 4px 8px; }}
        ShimmerLabel {{ color: #075985; background: transparent; font-size: 15px; font-weight: 700; }}
        QLabel#secondary {{ color: {palette.text_secondary}; font-size: 12px; }}
        QLabel#unread {{ background: {palette.badge_unread}; color: #0F172A; padding: 0 5px; border-radius: 9px; font-size: 11px; font-weight: 700; }}
        QLabel#coverTitle {{ color: #0F172A; font-size: 13.5px; font-weight: 700; }}
        QLabel#coverMetadata {{ color: #64748B; font-size: 11.5px; }}
        QWidget#continueCard {{ background: rgba(255,255,255,210); border: 1px solid rgba(226,232,240,180); border-radius: 10px; }}
        QPushButton, QToolButton {{ background: {palette.surface_card}; color: {palette.text_primary}; border: 1px solid {palette.border_subtle}; border-radius: 8px; padding: 6px 10px; }}
        QPushButton:hover, QToolButton:hover, QPushButton:checked {{ background: {palette.accent_soft}; border-color: {palette.accent_primary}; }}
        QPushButton:disabled {{ color: {palette.text_muted}; background: {palette.bg_sidebar}; }}
        QPushButton[primary="true"] {{ color: white; background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #118CC9, stop:1 #0675AC); border-color: #168CC3; font-weight: 700; }}
        QPushButton[primary="true"]:hover {{ background: #066C9F; }}
        QPushButton[primary="true"]:disabled {{ background: #DCE6F0; border-color: #DCE6F0; color: #64748B; }}
        QPushButton[primary="true"][busy="true"] {{ background: #FFE4E6; border-color: #FECDD3; color: #9F1239; }}
        QPushButton[primary="true"][busy="true"]:hover {{ background: #FECDD3; }}
        QWidget#settingsSegments {{ background: #E8EEF4; border-radius: 16px; }}
        QPushButton[settingsTab="true"] {{ background: transparent; color: #475569; border: 1px solid transparent; border-radius: 13px; padding: 5px 9px; }}
        QPushButton[settingsTab="true"]:hover {{ background: #F7FBFE; color: #075985; }}
        QPushButton[settingsTab="true"]:checked {{ color: white; background: #087EBA; border-color: #087EBA; font-weight: 600; }}
        QPushButton[settingsTab="true"]:focus {{ border-color: #38BDF8; }}
        QPushButton[nav="true"] {{ text-align: left; color: #334559; background: transparent; border: 1px solid transparent; border-left: 3px solid transparent; padding: 10px 9px; }}
        QPushButton[nav="true"]:hover {{ background: #EDF5FA; }}
        QPushButton[nav="true"]:checked {{ color: #075581; font-weight: 700; background: #E2EDF5; border-left-color: #0EA5E9; }}
        QPushButton[flatTab="true"] {{ background: transparent; border: 0; border-bottom: 3px solid transparent; border-radius: 0; padding: 7px 10px; }}
        QPushButton[flatTab="true"]:hover {{ color: #075985; background: #EFF7FC; }}
        QPushButton[flatTab="true"]:checked {{ color: #075985; border-bottom-color: #259BD3; font-weight: 700; }}
        QPushButton[danger="true"] {{ color: #AD2847; }}
        QWidget#readerFooter {{ background: #EEF2F7; }}
        QWidget#readerPill {{ background: #FAFCFE; border: 1px solid #DAE4ED; border-radius: 12px; }}
        QWidget#readerModes {{ background: #E8EEF4; border-radius: 9px; }}
        QPushButton[readerMode="true"] {{ background: transparent; border: 1px solid transparent; padding: 3px 9px; }}
        QPushButton[readerMode="true"]:checked {{ color: white; background: #096FAD; border-radius: 6px; font-weight: 700; }}
        QPushButton[readerMode="true"]:disabled {{ color: #8290A1; }}
        QPushButton[pageThumb="true"] {{ padding: 1px; border-radius: 5px; }}
        QPushButton[pageThumb="true"]:checked {{ border: 2px solid #168BCA; }}
        QListWidget#chapterTiles {{ border: 0; padding: 0; background: transparent; }}
        QLineEdit, QComboBox, QAbstractSpinBox, QTextEdit, QListWidget, QTableWidget {{ background: white; color: {palette.text_primary}; border: 1px solid #DCE6F0; border-radius: 8px; padding: 5px; selection-background-color: {palette.accent_soft}; selection-color: {palette.text_primary}; }}
        QLineEdit, QComboBox, QAbstractSpinBox {{ min-height: 24px; padding: 4px 9px; }}
        QComboBox, QAbstractSpinBox {{ padding-right: 24px; }}
        QComboBox::drop-down {{ subcontrol-origin: padding; subcontrol-position: top right; width: 23px; border: 0; background: transparent; }}
        QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{ subcontrol-origin: border; width: 22px; height: 15px; border: 0; background: transparent; }}
        QAbstractSpinBox::up-button {{ subcontrol-position: top right; margin-top: 2px; }}
        QAbstractSpinBox::down-button {{ subcontrol-position: bottom right; margin-bottom: 2px; }}
        QComboBox::drop-down:hover, QAbstractSpinBox::up-button:hover, QAbstractSpinBox::down-button:hover {{ background: #F1F7FC; border-radius: 5px; }}
        QComboBox::down-arrow, QAbstractSpinBox::down-arrow {{ image: url("{assets}/chevron-down.svg"); width: 12px; height: 12px; }}
        QAbstractSpinBox::up-arrow {{ image: url("{assets}/chevron-up.svg"); width: 12px; height: 12px; }}
        QAbstractSpinBox QLineEdit, QComboBox QLineEdit {{ border: 0; padding: 0; min-height: 0; background: transparent; }}
        QLineEdit:focus, QComboBox:focus, QAbstractSpinBox:focus {{ border-color: #38BDF8; }}
        QLineEdit:read-only, QLineEdit:disabled, QComboBox:disabled, QAbstractSpinBox:disabled {{ background: #F1F5F9; color: #64748B; }}
        QTextEdit#detailLog {{ border-radius: 10px; background: #F8FAFC; padding: 9px; }}
        QFrame#editSurface {{ background: #F1F5F9; border: 1px solid #DCE6F0; border-radius: 10px; }}
        QTableWidget {{ padding: 0; alternate-background-color: #F3F7FB; gridline-color: #E8EFF6; }}
        QTableWidget#glossaryTable::item {{ padding-left: 10px; }}
        QHeaderView {{ background: #F1F5F9; }}
        QHeaderView::section {{ background: #F1F5F9; color: #334155; font-size: 13px; font-weight: 600; padding: 7px 10px; border: 0; border-bottom: 1px solid #DCE6F0; }}
        QComboBox QAbstractItemView {{ border: 1px solid #DCE6F0; background: white; selection-background-color: {palette.accent_soft}; selection-color: #075985; }}
        QTreeWidget#subscriptionResults {{ border: 0; padding: 0; }}
        QTreeWidget#subscriptionResults::item {{ padding: 7px 8px; border-radius: 5px; }}
        QTreeWidget#subscriptionResults::item:hover {{ background: {palette.accent_soft}; }}
        QScrollArea {{ border: 0; background: transparent; }}
        QScrollArea > QWidget, QWidget#scrollBody, MangaGridWidget {{ background: #F3F8FC; }}
        QScrollArea#settingsScroll > QWidget, QWidget#settingsScrollBody {{ background: transparent; }}
        QScrollBar:vertical {{ background: transparent; width: 9px; margin: 4px 0; }}
        QScrollBar::handle:vertical {{ background: #C5D3E1; border-radius: 3px; min-height: 28px; margin: 0 2px 0 1px; }}
        QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
        QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
        QProgressBar {{ border: 0; background: {palette.bg_sidebar}; border-radius: 5px; text-align: center; }}
        QProgressBar::chunk {{ background: {palette.accent_primary}; border-radius: 5px; }}
        QTabBar::tab {{ color: #43586C; background: #E9F0F6; padding: 7px 12px; margin: 1px; border-radius: 10px; }}
        QTabBar::tab:selected {{ color: #075985; background: white; border: 1px solid #CADDEA; font-weight: 700; }}
    """
