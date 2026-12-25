"""章节号/章节标签解析（唯一实现）。

历史上有两处解析（database.save_chapters 的四段正则、workers 里对标题取第一个数字），
行为不一致。这里收成一份，并保留原有优先级，方便后续统一。
"""
from __future__ import annotations

import hashlib
import re
from typing import Iterable, Optional, Set, Tuple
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


def chapter_release_key(source_name: str, url: str, raw_title: str = "", release_id: str = "") -> str:
    """生成稳定的章节发布标识（域名漂移不影响匹配）。"""
    parsed = urlsplit(url or "")
    identity = release_id or (parsed.path, parsed.query, parsed.fragment)
    raw = str(raw_title or "").strip()
    return hashlib.sha256(repr(((source_name or "").lower(), identity if url else raw)).encode()).hexdigest()


_NON_NUMERIC_SOURCES = frozenset({"local", "naverko", "thirteendl", "mangazip"})
OUTLIER_GAP_THRESHOLD = 20.0
OUTLIER_TAIL_MAX_SPAN = 10.0


def _extract_outlier_tuple(item) -> Optional[Tuple[int, float, str]]:
    """兼容 Chapter / ChapterView / sqlite3.Row / dict / 历史 10 元组 / 3 元组。"""
    if isinstance(item, tuple):
        if len(item) == 3:
            cid, num, src = item
        elif len(item) >= 10:
            cid, src, num = item[0], item[6], item[9]
        else:
            return None
    elif isinstance(item, dict):
        cid = item.get("id", item.get("chapter_id"))
        num = item.get("chapter_num", item.get("number"))
        src = item.get("source_site", item.get("source", ""))
    else:
        cid = getattr(item, "id", None)
        if cid is None:
            try:
                cid = item["id"]
            except Exception:
                cid = None
        num = getattr(item, "number", None)
        if num is None:
            num = getattr(item, "chapter_num", None)
        if num is None:
            try:
                num = item["chapter_num"]
            except Exception:
                num = None
        src = getattr(item, "source", None)
        if src is None:
            src = getattr(item, "source_site", None)
        if src is None:
            try:
                src = item["source_site"]
            except Exception:
                src = ""
    if cid is None or num is None:
        return None
    try:
        return int(cid), float(num), str(src or "")
    except (TypeError, ValueError):
        return None


def detect_outlier_chapter_ids(chapters: Iterable) -> Set[int]:
    """识别同一本漫画顶部孤立跳空的疑似错号章节（返回 chapter_id 集合）。

    判定条件（保守防误杀）：
    - 仅检查数值连载源（排除 local / 卷包源 / 章号 <= 0）；
    - 至少有 5 个不同的话号，才能建立连续性基线；
    - 顶部 1~2 个孤立话号相对紧邻下一高话号跳空 >= 20 话，
      且紧邻下方 3 话本身连续（跨度 <= 10 话）；
    - 若顶部出现 >= 3 个连续话号的新区间，或后续正常连载追近到 20 话内，则自动不判为异常。
    """
    numeric = []
    for item in chapters or ():
        parsed = _extract_outlier_tuple(item)
        if parsed is None:
            continue
        cid, num, src = parsed
        if src.lower() in _NON_NUMERIC_SOURCES or num <= 0:
            continue
        numeric.append((cid, num))

    nums = sorted({num for _, num in numeric})
    if len(nums) < 5:
        return set()

    outlier_nums = set()
    for k in (2, 1):
        if len(nums) < k + 4:
            continue
        base_idx = len(nums) - k - 1
        gap = nums[base_idx + 1] - nums[base_idx]
        tail_span = nums[base_idx] - nums[base_idx - 2]
        if gap >= OUTLIER_GAP_THRESHOLD and tail_span <= OUTLIER_TAIL_MAX_SPAN:
            outlier_nums.update(nums[base_idx + 1:])
            break

    if not outlier_nums:
        return set()
    return {cid for cid, num in numeric if num in outlier_nums}
