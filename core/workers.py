"""后台任务：统一走 core.tasks 的任务中心。

历史上这里有 4 个各写一套的 QThread 子类（WorkerThread / BatchUpdateWorker /
ServerCheckWorker / TranslationWorker），取消语义、信号、生命周期都不一致，
关窗时只清理了一部分，令牌还可能永不释放。

现在：
- 所有任务都是 `JobThread`（core.tasks）：取消走同一个事件、进度走同一个通道、
  异常一律转成结构化 `JobResult`、关窗由 `task_center.shutdown()` 统一收尾；
- 对 UI 保持向后兼容：`WorkerThread("download", {...})` 照旧可用，旧信号
  （progress_signal / finished_signal / error_signal）都还在；
- 下载进度事件额外带 `manga_id`，主界面只需刷新受影响的那一张卡片。
"""
from __future__ import annotations

import glob
import logging
import os
import re
import time

from PySide6.QtCore import Signal

from core.database import db
from core.db.parsing import parse_chapter_label
from core.scrapers_registry import SCRAPERS
from core.sources.result import count_pages
from core.tasks import JobKind, JobResult, JobSpec, JobThread, task_center
from core.utils import split_image_in_place
from app.services.tasks import ChapterTask
from fast_scrapers import clean_filename

logger = logging.getLogger("manga.workers")

_KIND_BY_TASK = {
    "search": JobKind.SEARCH,
    "download": JobKind.DOWNLOAD,
    "download_cover": JobKind.COVER,
    "get_chapters": JobKind.UPDATE_CHECK,
}


class WorkerThread(JobThread):
    """兼容旧接口的任务线程（task_type 分派），内部是统一任务。"""

    progress_signal = Signal(str)      # 旧：一条人类可读的进度文本
    finished_signal = Signal(object)   # 旧：dict 事件（{"type": ...}）
    error_signal = Signal(str)         # 旧：致命错误文本

    def __init__(self, task_type, kwargs, *, exclusive_group=None, key=None, label=""):
        kind = _KIND_BY_TASK.get(task_type, JobKind.MISC)
        spec = JobSpec(
            key=key or f"{task_type}:{int(time.time() * 1000) % 10_000_000}",
            kind=kind,
            payload=dict(kwargs or {}),
            exclusive_group=exclusive_group,
            label=label or task_type,
        )
        super().__init__(spec)
        self.task_type = task_type          # 旧属性（UI 里有 isRunning() + task_type 判断）
        self.kwargs = kwargs or {}
        task_center.register(self)

    # ---- 进度：旧的 1 参信号 + 任务中心的 4 参信号 ----
    def _emit_progress(self, key, current, total, message):
        if message:
            self.progress_signal.emit(message)
        super()._emit_progress(key, current, total, message)

    def execute(self, ctx):
        handlers = {
            "search": self._task_search,
            "download": self._task_download,
            "download_cover": self._task_download_cover,
            "get_chapters": self._task_get_chapters,
        }
        handler = handlers.get(self.task_type)
        if handler is None:
            return JobResult.failed(f"未知的任务类型: {self.task_type}")
        self.result = handler(ctx)
        return self.result

    # ---------------- 搜索 ----------------

    def _task_search(self, ctx):
        source_key = self.kwargs.get("source", "rawkuma")
        scraper = SCRAPERS.get(source_key)
        if not scraper:
            message = f"未知的源: {source_key}"
            self.error_signal.emit(message)
            return JobResult.failed(message)

        self.progress_signal.emit(f"正在 {source_key} 搜索: {self.kwargs['keyword']}...")
        found = 0
        try:
            results = scraper.search(self.kwargs["keyword"])
        except Exception as error:      # noqa: BLE001
            logger.warning("搜索失败 source=%s", source_key, exc_info=True)
            self.error_signal.emit(str(error))
            return JobResult.failed(str(error))

        for item in results:
            if ctx.cancelled:
                break
            try:
                chapters = scraper.get_chapters(item["url"])
                item["chapters_raw"] = chapters
                item["chapter_count"] = len(chapters)
                nums = []
                for cap in chapters:
                    match = re.search(r'(\d+(?:\.\d+)?)', cap.get("title", ""))
                    if match:
                        nums.append(float(match.group(1)))
                if nums:
                    low, high = min(nums), max(nums)
                    item["chapter_range"] = f"{int(low) if low.is_integer() else low}-{int(high) if high.is_integer() else high}"
                else:
                    item["chapter_range"] = f"共{len(chapters)}章"
            except Exception:      # noqa: BLE001
                logger.warning("获取章节数失败: %s", item.get("url"), exc_info=True)
                item["chapters_raw"] = []
                item["chapter_count"] = 0
                item["chapter_range"] = "无章节"
            found += 1
            self.finished_signal.emit({"type": "search_item", "item": item, "source": source_key})

        self.finished_signal.emit({"type": "search_done", "source": source_key})
        return JobResult(ok=True, summary=f"{source_key} 搜索到 {found} 条", details={"count": found})

    # ---------------- 章节列表 ----------------

    def _task_get_chapters(self, ctx):
        source_key = self.kwargs.get("source", "rawkuma")
        url = self.kwargs.get("url", "")
        title = self.kwargs.get("title", "")
        if title:
            self.progress_signal.emit(f"正在检查: {title}")
        scraper = SCRAPERS.get(source_key)
        if not scraper:
            message = f"未知的源: {source_key}"
            self.error_signal.emit(message)
            return JobResult.failed(message)
        if not url:
            message = "缺少漫画链接，无法更新章节"
            self.error_signal.emit(message)
            return JobResult.failed(message)
        chapters = scraper.get_chapters(url)
        if ctx.cancelled:
            return JobResult(ok=False, summary="已取消")
        self.finished_signal.emit({"type": "chapters", "data": chapters, "source": source_key})
        return JobResult(ok=True, summary=f"{title or url} 共 {len(chapters)} 章",
                         details={"count": len(chapters)})

    # ---------------- 封面 ----------------

    def _task_download_cover(self, ctx):
        source_key = self.kwargs.get("source")
        manga_url = self.kwargs.get("url")
        save_dir = self.kwargs.get("save_dir")
        manga_id = self.kwargs.get("manga_id")
        chapter_url = self.kwargs.get("chapter_url", "")
        os.makedirs(save_dir, exist_ok=True)
        scraper = SCRAPERS.get(source_key)
        if not scraper:
            return JobResult.failed(f"未知的源: {source_key}")
        cover_path = scraper.download_manga_cover(manga_url, save_dir, chapter_url=chapter_url)
        if not cover_path or not os.path.exists(cover_path):
            return JobResult(ok=False, summary="未能获取到封面")
        db.update_manga_cover(manga_id, cover_path)
        self.finished_signal.emit({"type": "cover_downloaded", "manga_id": manga_id})
        return JobResult(ok=True, summary="封面已更新", details={"path": cover_path})

    # ---------------- 下载 ----------------

    def _task_download(self, ctx):
        chapter_list = self.kwargs["chapters"]
        total = len(chapter_list)
        done = failed = skipped = 0
        failures = []

        for index, cap_item in enumerate(chapter_list, 1):
            if ctx.cancelled:
                self.progress_signal.emit("[中断] 下载任务已被用户取消")
                break

            if isinstance(cap_item, ChapterTask):
                # 新口径：app.services.tasks 构建的任务对象（自带上下文，不用再查库）
                cap_id = cap_item.chapter_id
                ch_str = cap_item.chapter_str
                orig_title = cap_item.title
                chapter_url = cap_item.url
                is_dl = 1 if cap_item.is_downloaded else 0
                local_path = cap_item.local_path
                source_site = cap_item.source
                base_dir = cap_item.base_dir
                manga_title = cap_item.manga_title
                dl_url = cap_item.dl_url
                manga_id = cap_item.manga_id
                prefix = f"[{manga_title}] " if manga_title else ""
            elif isinstance(cap_item, tuple) and len(cap_item) == 3:
                cap, base_dir, manga_title = cap_item
                prefix = f"[{manga_title}] "
                cap_id, ch_str, orig_title, chapter_url = cap[0], cap[1], cap[2], cap[3]
                is_dl, local_path, source_site = cap[4], cap[5], cap[6]
                cap_record = db.get_chapter_by_id(cap_id)
                dl_url = cap_record["dl_url"] if cap_record else ""
                manga_id = cap_record["manga_id"] if cap_record else 0
            else:
                cap, base_dir, manga_title = cap_item, self.kwargs["base_dir"], ""
                prefix = ""
                cap_id, ch_str, orig_title, chapter_url = cap[0], cap[1], cap[2], cap[3]
                is_dl, local_path, source_site = cap[4], cap[5], cap[6]
                cap_record = db.get_chapter_by_id(cap_id)
                dl_url = cap_record["dl_url"] if cap_record else ""
                manga_id = cap_record["manga_id"] if cap_record else 0

            actual = count_pages(local_path)[0] if is_dl and local_path else 0
            expected = cap_item.page_total if isinstance(cap_item, ChapterTask) else (
                cap_record["page_total"] if cap_record else 0)
            if actual and actual >= expected:
                skipped += 1
                self.progress_signal.emit(f"{prefix}[跳过] {ch_str} 已存在")
                continue

            if not chapter_url:
                failed += 1
                failures.append(f"{ch_str}: 无有效链接")
                self.progress_signal.emit(f"{prefix}[错误] {ch_str} 无有效链接")
                continue

            # 来源解析统一走注册表（见 core/sources/registry.py）
            from core.sources import registry
            scraper, resolved_key = registry.resolve_url(chapter_url, hint=source_site)
            if scraper is None:
                failed += 1
                failures.append(f"{ch_str}: 无法识别来源 {source_site}")
                self.progress_signal.emit(f"{prefix}[错误] {ch_str} 无法识别来源（{source_site}）")
                continue

            safe_title = clean_filename(orig_title)
            self.progress_signal.emit(f"{prefix}[开始] {ch_str} - {resolved_key}")

            try:
                result = scraper.download_chapter_result(
                    manga_save_path=base_dir,
                    chapter_title=safe_title,
                    chapter_url=chapter_url,
                    progress_callback=lambda curr, tot, msg, ch=ch_str, p=prefix: self.progress_signal.emit(f"{p}[{ch}] {msg}"),
                    cancel_check=lambda: ctx.cancelled,
                    dl_url=dl_url,
                )
            except Exception as error:      # noqa: BLE001
                logger.warning("章节下载异常 %s", ch_str, exc_info=True)
                self.progress_signal.emit(f"{prefix}[错误] {ch_str} 下载发生异常: {error}")
                result = None

            if result is not None and result.status == "cancelled":
                self.progress_signal.emit(f"{prefix}[中断] {ch_str} 已取消")
                break

            if result is not None and result.status == "ok" and result.dir:
                self._finalize_chapter(cap_id, ch_str, prefix, manga_id, result)
                done += 1
            elif result is not None and result.status == "partial" and result.dir:
                # 残缺章节：保留已下载的页，但不标记完成，下次可继续补全
                db.repos.chapters.set_media_state(
                    cap_id, local_path=str(result.dir), downloaded=0,
                    downloaded_pages=result.saved, total=max(result.expected, result.saved + 1))
                failed += 1
                failures.append(f"{ch_str}: 只下到 {result.saved}/{result.expected} 页")
                self.progress_signal.emit(
                    f"{prefix}[不完整] {ch_str} 只下到 {result.saved}/{result.expected} 页，"
                    f"已保留，可再次点击下载补全")
            elif ctx.cancelled:
                self.progress_signal.emit(f"{prefix}[中断] {ch_str} 已取消")
                break
            else:
                failed += 1
                if result is not None and result.expected and not is_dl:
                    db.repos.chapters.set_media_state(cap_id, downloaded=0,
                                                      downloaded_pages=0, total=result.expected)
                reason = (result.diagnostics.get("reason") if result else "") or "链接失效或获取不到图片"
                failures.append(f"{ch_str}: {reason}")
                self.progress_signal.emit(f"{prefix}[失败] {ch_str} 下载未成功（{reason}）")

            self.finished_signal.emit({"type": "progress", "id": cap_id, "manga_id": manga_id,
                                       "index": index, "total": total})

        details = {"total": total, "ok": done, "failed": failed, "skipped": skipped,
                   "failures": failures[:20]}
        summary = f"完成 {done} / 失败 {failed} / 跳过 {skipped}（共 {total}）"
        if ctx.cancelled:
            summary = f"已取消（{summary}）"
        self.finished_signal.emit({"type": "done", "summary": summary})
        return JobResult(ok=not failed and not ctx.cancelled, summary=summary, details=details)

    def _finalize_chapter(self, cap_id, ch_str, prefix, manga_id, result):
        """成功后的收尾：单张长图切分 + 写库（含页数）。"""
        saved_path = str(result.dir)
        images = glob.glob(os.path.join(saved_path, "*.*"))
        valid = [f for f in images if f.lower().endswith(('.png', '.jpg', '.jpeg', '.webp'))]
        if len(valid) == 1:
            self.progress_signal.emit(f"[{ch_str}] 检测到单张图，正在进行分割...")
            split_image_in_place(valid[0])
        raw_pages, translated_pages = count_pages(saved_path)
        db.repos.chapters.set_media_state(
            cap_id, local_path=saved_path, downloaded=1,
            total=raw_pages, downloaded_pages=raw_pages,
            translated=int(translated_pages > 0 and translated_pages >= raw_pages),
            translated_pages=translated_pages)
        self.progress_signal.emit(f"[成功] {ch_str} 保存至: {saved_path}")


class BatchUpdateWorker(JobThread):
    """批量检查更新（遍历所有追更中的漫画）。"""

    progress_signal = Signal(str)
    finished_signal = Signal()
    refresh_signal = Signal()

    def __init__(self, exclusive_group="update_check", key="update_check"):
        super().__init__(JobSpec(key=key, kind=JobKind.UPDATE_CHECK,
                                 exclusive_group=exclusive_group, label="检查更新"))
        task_center.register(self)

    def _emit_progress(self, key, current, total, message):
        if message:
            self.progress_signal.emit(message)
        super()._emit_progress(key, current, total, message)

    def execute(self, ctx):
        from core.sources import registry

        mangas = db.get_all_manga()
        checked = failed = 0
        for m in mangas:
            if ctx.cancelled:
                break
            if len(m) > 5 and m[5] == 0:      # is_following == 0
                continue

            manga_id = m[0]
            detail = db.get_manga_detail(manga_id)
            url = detail["source_url"]
            if not url:
                continue

            scraper, source = registry.resolve_url(url)
            if scraper is None:
                failed += 1
                self.progress_signal.emit(f"跳过：无法识别来源（{url[:60]}）")
                continue

            title = detail['title_zh'] or detail['title_jp'] or detail['title_romaji']
            self.progress_signal.emit(f"正在检查: {title}")

            try:
                if source == "nicomanga" and hasattr(scraper, "canonical_manga_url"):
                    canonical = scraper.canonical_manga_url(url, fallback_title=title)
                    if canonical and canonical != url:
                        url = canonical

                chapters = scraper.get_chapters(url)
                if ctx.cancelled:
                    break
                if chapters:
                    report = db.save_chapters(manga_id, chapters, source)
                    if report.errors:
                        failed += 1
                        self.progress_signal.emit(f"检查失败: {title}（章节写入失败：{report.errors[0]}）")
                        continue
                    if url != detail["source_url"]:
                        db.update_manga_source_url(manga_id, url)
                    _, latest_number, latest_title = max(
                        (parse_chapter_label(chapter.get("title")) for chapter in chapters),
                        key=lambda entry: entry[0])
                    self.progress_signal.emit(f"检查完成: {title}，目前最新章节为 {latest_number} - {latest_title}")
                    checked += 1
                    self.refresh_signal.emit()
                else:
                    failed += 1
                    self.progress_signal.emit(f"检查失败: {title}（未获取到章节列表）")
            except Exception as error:      # noqa: BLE001
                failed += 1
                logger.warning("检查更新失败: %s", title, exc_info=True)
                self.progress_signal.emit(f"检查失败: {title}（{type(error).__name__}: {error}）")

        self.finished_signal.emit()
        return JobResult(ok=failed == 0, summary=f"检查完成 {checked} 本，失败 {failed} 本",
                         details={"checked": checked, "failed": failed})
