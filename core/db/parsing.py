"""章节号/章节标签解析（唯一实现）。

历史上有两处解析（database.save_chapters 的四段正则、workers 里对标题取第一个数字），
行为不一致。这里收成一份，并保留原有优先级，方便后续统一。
"""
from __future__ import annotations

import re
from typing import Optional, Tuple
from urllib.parse import urlsplit

# 视频/漫画标题里的常见噪声（避免把卷号/年份/ISBN 当作章节号）
_JP_CN = re.compile(r"[【\[(]?第\s*(\d+(?:\.\d+)?)\s*[話话][\])】]?")
_EN = re.compile(r"(?:Chapter|Ch\.?)\s*(\d+(?:\.\d+)?)", re.IGNORECASE)
_TAIL = re.compile(r"(\d+(?:\.\d+)?)\s*(?:$|\[|\(|Raw|Free)")
_ANY = re.compile(r"(\d+(?:\.\d+)?)")
_NICO_CHAPTER_PATH = re.compile(r"/manga\d+/[^/]+/chapter-c(\d+(?:\.\d+)?)i\d+\.html", re.I)


def nicomanga_chapter_number(url: str) -> Optional[str]:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return None
    if not re.fullmatch(r"(?:www\.)?nicomanga\.[a-z0-9-]+", host, re.I):
        return None
    match = _NICO_CHAPTER_PATH.fullmatch(parsed.path)
    return match.group(1) if match else None


def parse_chapter_label(title: str) -> Tuple[float, str, str]:
    """由标题得到 (章号, 稳定标签 chapter_str, 干净标题)。

    优先级：第N話/话 → Chapter N / Ch.N → 末尾数字 → 标题里第一个数字。
    全部落空时返回 (0.0, "Ch.0", 原标题)（与历史行为一致）。
    """
    text = str(title or "")
    match = _JP_CN.search(text)
    if match:
        number = float(match.group(1))
        return number, f"Ch.{match.group(1)}", f"第{match.group(1)}話"

    match = _EN.search(text)
    if match:
        number = float(match.group(1))
        return number, f"Ch.{match.group(1)}", f"Chapter {match.group(1)}"

    match = _TAIL.search(text)
    if match:
        number = float(match.group(1))
        return number, f"Ch.{match.group(1)}", text

    match = _ANY.search(text)
    if match:
        number = float(match.group(1))
        return number, f"Ch.{match.group(1)}", text

    return 0.0, "Ch.0", text


def chapter_number_of(title: str) -> Optional[float]:
    """只取章号（给 UI 统计章节区间用）。"""
    match = _JP_CN.search(str(title or ""))
    if match:
        return float(match.group(1))
    match = _EN.search(str(title or ""))
    if match:
        return float(match.group(1))
    match = _TAIL.search(str(title or ""))
    if match:
        return float(match.group(1))
    match = _ANY.search(str(title or ""))
    return float(match.group(1)) if match else None
