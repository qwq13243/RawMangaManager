"""Chapter spans for search and source health, without guessing from book titles."""
import re
import unicodedata
from decimal import Decimal
from core.db.parsing import nicomanga_chapter_number

EPISODE = re.compile(r"(?:(?<![a-z])ch(?:apter)?[.\s:#-]*)(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*[話话화]", re.I)
VOLUME = re.compile(r"第\s*(\d+)(?:\s*[-~〜～]\s*(\d+))?\s*[巻卷]")


def limits(rows, volume=False):
    values = []
    for row in rows:
        text = unicodedata.normalize("NFKC", row.get("title") or "")
        if volume:
            match = VOLUME.search(text)
            if match:
                values.extend(Decimal(v) for v in match.groups() if v)
            continue
        number = nicomanga_chapter_number(row.get("url", ""))
        if not number:
            # NAVER Ch.N is the record ID. Prefer the published episode in the subtitle.
            if " · " in text and text.startswith("Ch."):
                text = text.split(" · ", 1)[1]
            match = EPISODE.search(text) or re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*", text)
            if match:
                number = next(v for v in match.groups() if v)
        if number:
            values.append(Decimal(number))
    return (min(values), max(values)) if values else None


def span(rows, volume=False):
    pair = limits(rows, volume)
    if not pair:
        return f"{len(rows)} 条 · 编号未知" if rows else "无公开目录"
    low, high = pair
    return (str(high) if low == high else f"{low}–{high}") + (" 卷" if volume else " 话")
