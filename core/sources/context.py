"""源站层的共享值对象与上下文（源站适配器、下载后端、worker 共用一套语义）。

之前这些概念在三个爬虫类里各写一遍（"成功"的判据、页数统计、取消检查、日志），
结论还不一致。这里给出一份实现，别处只引用。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from core.http import HttpPolicy

from .result import ChapterResult, count_pages

logger = logging.getLogger("manga.sources.context")


@dataclass(frozen=True)
class MangaRef:
    """搜索/添加漫画时的轻量引用。"""

    source: str
    url: str
    title: str = ""
    cover_url: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ChapterRef:
    """章节引用（网页解析的产物）。"""

    source: str
    url: str
    title: str = ""
    manga_url: str = ""
    number: Optional[float] = None
    expect_pages: Optional[int] = None
    dl_url: str = ""

    def as_legacy_dict(self) -> dict:
        """兼容旧爬虫返回的 {"title","url","dl_url","source"} 形状。"""
        data = {"title": self.title, "url": self.url, "source": self.source}
        if self.dl_url:
            data["dl_url"] = self.dl_url
        return data


@dataclass(frozen=True)
class AssetResult:
    """单个资源的落盘结果（一张图片 / 一个压缩包 / 一份直链文件）。"""

    ok: bool = False
    path: Optional[Path] = None
    bytes_written: int = 0
    error: str = ""
    extracted: int = 0                  # 压缩包解出来的文件数
    diagnostics: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Completion:
    """章节完成度：只有"站点声明的页数都到位"才算 ok。

    `reported_ok` 是源站自己的结论（下载函数返回的 success、以及是否给出了章节目录）。
    "来源说没下成"或"根本没有目录"时，即使磁盘上有残留文件也只能算 partial。
    """

    saved: int = 0
    expected: int = 0
    reported_ok: bool = True

    @property
    def status(self) -> str:
        if self.saved <= 0:
            return "failed"
        if not self.reported_ok:
            return "partial"
        if self.expected and self.saved < self.expected:
            return "partial"
        return "ok"

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    def as_result(self, *, directory=None, errors=None, diagnostics=None) -> ChapterResult:
        details = dict(diagnostics or {})
        if self.status == "failed" and "reason" not in details:
            details["reason"] = "链接失效或获取不到图片"
        return ChapterResult(status=self.status, saved=self.saved,
                             expected=self.expected or self.saved,
                             dir=Path(directory) if directory else None,
                             errors=list(errors or []), diagnostics=details)


def chapter_completion(chapter_dir, expected: int = 0, reported_ok: bool = True) -> Completion:
    """唯一的"这一章下完了没有"实现（UI 与 worker 共用）。"""
    saved = 0
    if chapter_dir:
        try:
            saved = count_pages(str(chapter_dir))[0]
        except OSError:
            saved = 0
    return Completion(saved=saved, expected=int(expected or 0), reported_ok=bool(reported_ok))


@dataclass
class FetchContext:
    """一次抓取所需的全部环境：传输策略、会话、取消、日志、限速。"""

    policy: HttpPolicy = field(default_factory=HttpPolicy)
    session: Any = None
    cancel: Optional[Callable[[], bool]] = None
    progress: Optional[Callable[..., None]] = None
    limiter: Any = None
    logger: logging.Logger = logger

    def cancelled(self) -> bool:
        if self.cancel is None:
            return False
        try:
            return bool(self.cancel())
        except Exception:      # noqa: BLE001  取消检查不该把任务带崩
            return False

    def report(self, current: int, total: int, message: str = "") -> None:
        if self.progress is None:
            return
        try:
            self.progress(current, total, message)
        except TypeError:
            self.progress(message)
        except Exception:      # noqa: BLE001
            pass

    def acquire_slot(self) -> None:
        if self.limiter is not None:
            try:
                self.limiter.acquire()
            except Exception:      # noqa: BLE001
                pass
