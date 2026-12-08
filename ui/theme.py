"""界面常量与配色：集中一处，方便以后做主题/缩放/DPI 适配。

旧实现把 130/184/1.414/150/245/15/8/4 这些数字散落在 main_window.py、widgets.py、
fast_scrapers.py、workers.py 四个文件里，改一次要全线追。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict


@dataclass(frozen=True)
class CardMetrics:
    card_w: int = 150
    card_h: int = 245
    cover_w: int = 130
    cover_ratio: float = 1.414          # 封面高 = 宽 × 1.414
    spacing: int = 15
    radius: int = 8
    dot: int = 8
    title_reserved: int = 50            # 标题两侧预留（进度 + 状态灯）

    @property
    def cover_h(self) -> int:
        return int(self.cover_w * self.cover_ratio)

    @property
    def row_height(self) -> int:
        return self.card_h + self.spacing


@dataclass(frozen=True)
class Palette:
    card_bg: str = "#FFF"
    border_pending: str = "#FFFF00"     # 最新章未下载/未翻译
    border_reading: str = "#2196F3"     # 有更新但没读完
    border_done: str = "transparent"    # 最新章已读完
    dot_unread: str = "#2196F3"
    dot_done: str = "#4CAF50"
    dot_none: str = "#9E9E9E"
    text: str = "#333"
    text_muted: str = "#666"
    accent_check: str = "#E8F5E9"
    accent_catchup: str = "#FFF3E0"
    accent_stop: str = "#FFEBEE"


@dataclass(frozen=True)
class Theme:
    metrics: CardMetrics = field(default_factory=CardMetrics)
    palette: Palette = field(default_factory=Palette)


_current = Theme()


def current() -> Theme:
    return _current


def card_style(theme: Theme, border_color: str) -> str:
    m = theme.metrics
    return f"""
                DraggableCard {{
                    background: {theme.palette.card_bg}; 
                    border: 2px solid {border_color}; 
                    border-radius: {m.radius}px; 
                    padding: 5px; 
                    text-align: center;
                }}
            """