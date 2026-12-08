"""下载结果契约：把"成功/部分成功/失败/取消"从布尔里区分出来。

旧实现 `download_chapter` 返回 (bool, path)，且布尔是"succeeded > 0"——
50 页只下到 3 页也算成功，worker 随即写 is_downloaded=1，之后再也不会补全。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional


@dataclass
class ChapterResult:
    status: str = "failed"          # ok | partial | failed | cancelled
    saved: int = 0                  # 实际落盘页数
    expected: int = 0               # 站点声明的页数（0=未知）
    dir: Optional[Path] = None
    errors: List[str] = field(default_factory=list)
    diagnostics: Dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def complete(self) -> bool:
        return self.status == "ok" and (self.expected == 0 or self.saved >= self.expected)

    def summary(self) -> str:
        if self.status == "ok":
            pages = f"{self.saved} 页" if not self.expected else f"{self.saved}/{self.expected} 页"
            return f"成功（{pages}）"
        if self.status == "partial":
            return f"不完整（{self.saved}/{self.expected} 页）"
        if self.status == "cancelled":
            return "已取消"
        reason = self.diagnostics.get("reason") or (self.errors[0] if self.errors else "未知原因")
        return f"失败（{reason}）"

    def to_dict(self) -> dict:
        return {"status": self.status, "saved": self.saved, "expected": self.expected,
                "dir": str(self.dir) if self.dir else "", "errors": self.errors[:5],
                "diagnostics": {k: v for k, v in self.diagnostics.items() if k != "images"}}# ---------------------------------------------------------------- 页数统计

_IMAGE_EXTS = ('.jpg', '.jpeg', '.png', '.webp', '.bmp', '.gif', '.tif', '.tiff')
_TRANS_PREFIX = "Trans_"


def count_pages(directory) -> tuple:
    """统计章节目录里的 (生肉页数, 翻译页数)。Trans_ 开头的一级子目录算翻译。"""
    import os
    if not directory or not os.path.isdir(str(directory)):
        return 0, 0
    actual = trans = 0
    for root, dirs, files in os.walk(str(directory)):
        if os.path.basename(root).startswith(_TRANS_PREFIX):
            trans += sum(1 for f in files if f.lower().endswith(_IMAGE_EXTS))
            dirs[:] = []
            continue
        actual += sum(1 for f in files if f.lower().endswith(_IMAGE_EXTS))
    return actual, trans
