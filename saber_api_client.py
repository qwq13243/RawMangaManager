from PySide6.QtCore import Signal
import os
import tempfile
import shutil
import logging
import re
import time

from app.services.translation_state import (
    DIALOGUE_CACHE_FILE_NAME,
    STATE_FILE_NAME,
    iter_raw_images,
    load_dialogue_cache,
    load_page_states,
    remove_dialogue_cache,
    save_dialogue_cache,
    save_page_states,
)
from core.tasks import JobKind, JobResult, JobSpec, JobThread, task_center

# 注意：core.saber.pipeline 会连带加载 torch / transformers / manga_ocr（约 9 秒），
# 所以放到线程真正开始跑的时候再 import，避免拖慢程序启动。

logger = logging.getLogger("TranslationWorker")

class TranslationWorker(JobThread):
    """翻译任务：走统一任务中心（可取消、关窗会被等待回收）。"""

    log_signal = Signal(str)
    chapter_finished = Signal(int) # cap_id
    finished_all = Signal()

    def __init__(self, tasks, *, exclusive_group="translate", key=None):
        tasks = list(tasks or ())
        manga_ids = tuple(sorted({int(task["manga_id"]) for task in tasks if task.get("manga_id")}))
        chapter_ids = tuple(int(task["cap_id"]) for task in tasks if task.get("cap_id"))
        super().__init__(JobSpec(key=key or f"translate:{int(__import__('time').time() * 1000) % 10_000_000}",
                                 kind=JobKind.TRANSLATE, payload={"count": len(tasks), "manga_ids": manga_ids,
                                                                  "chapter_ids": chapter_ids},
                                 exclusive_group=exclusive_group, label="翻译"))
        self.tasks = tasks
        self.pipeline = None
        task_center.register(self)

    def _emit_progress(self, key, current, total, message):
        if message:
            self.log_signal.emit(message)
        super()._emit_progress(key, current, total, message)

    def cancel(self) -> None:
        super().cancel()

    def execute(self, ctx) -> JobResult:
        completed = self._run_tasks(ctx)
        total = len(self.tasks)
        status = "翻译已取消" if ctx.cancelled else "翻译结束"
        return JobResult(ok=not ctx.cancelled and completed == total,
                         summary=f"{status}（完成 {completed}/{total} 章）",
                         details={"completed": completed, "total": total, "cancelled": ctx.cancelled})

    def _run_tasks(self, ctx):
        # 复用进程级共享管线，避免每次新建任务重复把 DBNet/RT-DETR/MangaOCR 副本堆进显存导致爆显存卡机
        from core.saber.pipeline import get_shared_pipeline, release_gpu_memory
        if self.pipeline is None:
            self.pipeline = get_shared_pipeline()

        total = len(self.tasks)
        from core.saber.config import config as saber_config
        page_retries = saber_config.translate_page_retries

        try:
            return self._run_tasks_body(ctx, total, saber_config, page_retries, release_gpu_memory)
        finally:
            release_gpu_memory()
            self.finished_all.emit()

    def _run_tasks_body(self, ctx, total, saber_config, page_retries, release_gpu_memory):
        completed_chapters = 0
        for i, task in enumerate(self.tasks):
            if ctx.cancelled:
                self.log_signal.emit("翻译任务已取消")
                break
                
            cap_id = task['cap_id']
            base_dir = task['base_dir']
            ch_title = task['ch_title']
            ctx.report(i, total, f"正在翻译：{ch_title}")
            manga_id = int(task.get('manga_id') or 0)
            force_retranslate = bool(task.get('force_retranslate', False))
            glossary = task.get('glossary', '') # 获取术语表
            # 若能定位漫画 ID，每章开始前读取数据库最新术语表，确保上一话自动追加的术语立刻生效
            try:
                from core.database import db as _db
                if not manga_id and cap_id:
                    row = _db.query_one("SELECT manga_id FROM chapters WHERE id=?", (cap_id,))
                    if row is not None:
                        manga_id = int(row["manga_id"])
                if manga_id:
                    detail = _db.get_manga_detail(manga_id)
                    if detail is not None and 'glossary' in detail.keys():
                        latest = detail['glossary'] or ''
                        if latest:
                            glossary = latest
            except Exception:      # noqa: BLE001
                logger.debug("读取最新术语表失败，沿用任务内术语表", exc_info=True)
            
            chapter_dir = task.get("chapter_dir") or os.path.join(base_dir, ch_title)
            if not os.path.isdir(chapter_dir):
                self.log_signal.emit(f"错误：章节目录不存在 {chapter_dir}")
                continue
            parent = os.path.dirname(chapter_dir)
            output_root = parent if os.path.basename(parent) == os.path.basename(chapter_dir) else chapter_dir
            trans_dir = os.path.join(output_root, f"Trans_{ch_title}")
            os.makedirs(trans_dir, exist_ok=True)
            state_path = os.path.join(trans_dir, STATE_FILE_NAME)
            dialogue_cache_path = os.path.join(trans_dir, DIALOGUE_CACHE_FILE_NAME)
            if force_retranslate:
                for old in (state_path, dialogue_cache_path):
                    if os.path.isfile(old):
                        shutil.copy2(old, old + ".previous")
            previous_states = None if force_retranslate else load_page_states(state_path)
            state_exists = previous_states is not None
            _page_states = dict(previous_states or {})
            _dialogue_cache = {} if force_retranslate else load_dialogue_cache(dialogue_cache_path)
            failed_before = sum(
                1 for item in _page_states.values()
                if isinstance(item, dict) and item.get("status") in ("partial", "failed")
            )
            if force_retranslate:
                self.log_signal.emit(f"强制重新翻译模式：{ch_title} 将覆盖已有译图并全部重翻")
                # 立刻清空磁盘页状态与数据库已翻译标记，确保即使中途停止（哪怕 0 页或 30 页），
                # 下次继续翻译时也会从断点页续翻，绝不会再次误触发“全部重翻”回到第 1 页。
                save_page_states(state_path, _page_states)
                remove_dialogue_cache(dialogue_cache_path)
                try:
                    from core.database import db as _db
                    _db.repos.chapters.set_media_state(cap_id, translated=0, translated_pages=0)
                except Exception:      # noqa: BLE001
                    logger.debug("重置重翻章节数据库状态失败", exc_info=True)
            elif failed_before:
                self.log_signal.emit(f"检测到 {failed_before} 页上次未成功，将自动重试")

            try:
                staging = tempfile.TemporaryDirectory(prefix=".translation-", dir=trans_dir)
                # Find images recursively to handle potential subdirectories (like double-nested chapters)
                def sort_key(path):
                    return [int(t) if t.isdigit() else t.casefold()
                            for t in re.split(r"(\d+)", os.path.basename(path))]

                images = sorted(iter_raw_images(chapter_dir), key=sort_key)
                if len({os.path.basename(path).casefold() for path in images}) != len(images):
                    raise ValueError("章节内有同名图片，无法安全写入翻译结果")

                total_imgs = len(images)
                self.log_signal.emit(f"正在翻译: {ch_title} ({i+1}/{total}) - 共 {total_imgs} 页")

                if not state_exists and not force_retranslate:
                    for src_path in images:
                        filename = os.path.basename(src_path)
                        if os.path.isfile(os.path.join(trans_dir, filename)):
                            _page_states[filename] = {"status": "ok", "legacy": True}
                    if _page_states:
                        save_page_states(state_path, _page_states)

                # 本章结果统计：ok=完全成功 / partial=有气泡没翻出来 / failed=整页失败
                ok_pages = partial_pages = hard_failed = 0
                low_rpm_mode = bool(getattr(saber_config, "low_rpm_mode", False))
                chapter_dialogue_pairs = []

                def _retry_single_page(img_idx_display, src_path, dst_path, img_name, page_state, start_attempt=1):
                    final_path = os.path.join(trans_dir, img_name)
                    dst_path = os.path.join(staging.name, img_name)
                    attempts = max(1, int(page_retries) + 1)
                    page_status = "failed"
                    last_error = ""
                    attempt = start_attempt
                    for attempt in range(start_attempt, attempts + 1):
                        if ctx.cancelled:
                            break
                        try:
                            if os.path.isfile(dst_path):
                                os.remove(dst_path)
                            stats = {}
                            if attempt == 1:
                                self.log_signal.emit(f"  - [{img_idx_display}/{total_imgs}] 处理中: {img_name}")
                            else:
                                self.log_signal.emit(f"  - [{img_idx_display}/{total_imgs}] 第 {attempt}/{attempts} 次重试: {img_name}")
                            try:
                                success = self.pipeline.process_image(
                                    src_path, dst_path,
                                    glossary=glossary, stats=stats,
                                    cancel_check=lambda: ctx.cancelled,
                                )
                            except TypeError:
                                # 兼容测试桩/自定义 pipeline 未接收 cancel_check 参数的情况
                                success = self.pipeline.process_image(
                                    src_path, dst_path,
                                    glossary=glossary, stats=stats,
                                )
                        except Exception as error:      # noqa: BLE001
                            success = False
                            stats = {}
                            last_error = f"{type(error).__name__}: {error}"
                            logger.error("Translation error for %s: %s", img_name, error, exc_info=True)

                        if ctx.cancelled:
                            break

                        failed_bubbles = int(stats.get("failed_bubbles") or 0)
                        if success and failed_bubbles == 0 and os.path.isfile(dst_path):
                            os.replace(dst_path, final_path)
                            page_status = "ok"
                            page_state.update({"status": "ok", "attempts": attempt,
                                               "failed_bubbles": 0, "updated": time.time()})
                            _page_states[img_name] = page_state
                            if stats.get("dialogue_pairs"):
                                pairs_list = [[str(jp), str(zh)] for jp, zh in stats["dialogue_pairs"]]
                                chapter_dialogue_pairs.extend(stats["dialogue_pairs"])
                                _dialogue_cache[img_name] = pairs_list
                                save_dialogue_cache(dialogue_cache_path, _dialogue_cache)
                            self.log_signal.emit(f"  - 完成: {img_name}")
                            break
                        page_status = "partial" if success else "failed"
                        page_state.update({"status": page_status, "attempts": attempt,
                                           "failed_bubbles": failed_bubbles, "updated": time.time()})
                        _page_states[img_name] = page_state
                        if failed_bubbles:
                            last_error = f"{failed_bubbles} 个气泡未翻译成功"
                        if attempt < attempts:
                            self.log_signal.emit(f"  - 未通过（{last_error or '处理失败'}），准备重试...")
                            if ctx.sleep(min(1.5 * attempt, 4.0)):
                                break
                    return page_status, attempt, last_error

                pending_pages = []
                for img_idx, src_path in enumerate(images):
                    if ctx.cancelled:
                        break
                    img_name = os.path.basename(src_path)
                    dst_path = os.path.join(trans_dir, img_name)
                    page_state = _page_states.get(img_name)
                    if not isinstance(page_state, dict):
                        page_state = {}
                    status = page_state.get("status")
                    if not force_retranslate and os.path.exists(dst_path) and status == "ok":
                        ok_pages += 1
                        continue
                    if not force_retranslate and os.path.exists(dst_path) and status in ("partial", "failed"):
                        self.log_signal.emit(f"  - [{img_idx+1}/{total_imgs}] 上次未成功，重试: {img_name}")
                    pending_pages.append((img_idx + 1, src_path, dst_path, img_name, page_state))

                if not force_retranslate and ok_pages > 0 and pending_pages and not ctx.cancelled:
                    self.log_signal.emit(
                        f"  - 断点续翻：跳过已完成 {ok_pages}/{total_imgs} 页，"
                        f"从第 {pending_pages[0][0]} 页 ({pending_pages[0][3]}) 继续..."
                    )

                if low_rpm_mode and len(pending_pages) > 1 and hasattr(self.pipeline, "process_chapter_batch"):
                    index_map = {src: (disp, dst, name, state)
                                 for disp, src, dst, name, state in pending_pages}
                    pairs = [(src, os.path.join(staging.name, name)) for _disp, src, dst, name, _state in pending_pages]
                    self.log_signal.emit(f"  - 已启用低 RPM 限流适配：准备跨页合并处理 {len(pairs)} 页...")
                    batch_gen = self.pipeline.process_chapter_batch(
                        pairs, glossary=glossary,
                        progress_cb=self.log_signal.emit,
                        cancel_check=lambda: ctx.cancelled,
                    )
                    try:
                        for src_path, dst_path, success, stats in batch_gen:
                            if ctx.cancelled:
                                break
                            disp, _dst, img_name, page_state = index_map[src_path]
                            failed_bubbles = int((stats or {}).get("failed_bubbles") or 0)
                            if success and failed_bubbles == 0 and os.path.isfile(dst_path):
                                os.replace(dst_path, _dst)
                                page_status = "ok"
                                attempt = 1
                                last_error = ""
                                page_state.update({"status": "ok", "attempts": 1,
                                                   "failed_bubbles": 0, "updated": time.time()})
                                _page_states[img_name] = page_state
                                if (stats or {}).get("dialogue_pairs"):
                                    pairs_list = [[str(jp), str(zh)] for jp, zh in stats["dialogue_pairs"]]
                                    chapter_dialogue_pairs.extend(stats["dialogue_pairs"])
                                    _dialogue_cache[img_name] = pairs_list
                                    save_dialogue_cache(dialogue_cache_path, _dialogue_cache)
                                self.log_signal.emit(f"  - [{disp}/{total_imgs}] 完成: {img_name}")
                            else:
                                page_status = "partial" if success else "failed"
                                last_error = f"{failed_bubbles} 个气泡未翻译成功" if failed_bubbles else "处理失败"
                                page_state.update({"status": page_status, "attempts": 1,
                                                   "failed_bubbles": failed_bubbles, "updated": time.time()})
                                _page_states[img_name] = page_state
                                if int(page_retries) > 0 and not ctx.cancelled:
                                    self.log_signal.emit(f"  - [{disp}/{total_imgs}] {img_name} 未通过（{last_error}），单页重试...")
                                    page_status, attempt, last_error = _retry_single_page(
                                        disp, src_path, dst_path, img_name, page_state, start_attempt=2)
                                else:
                                    attempt = 1
                            if not ctx.cancelled:
                                save_page_states(state_path, _page_states)
                            if ctx.cancelled:
                                break
                            if page_status == "ok":
                                ok_pages += 1
                            elif page_status == "partial":
                                partial_pages += 1
                                self.log_signal.emit(
                                    f"  - 部分完成: {img_name}（试了 {attempt} 次，{last_error}；"
                                    f"下次运行会自动重试这一页）")
                            else:
                                hard_failed += 1
                                self.log_signal.emit(
                                    f"  - 失败: {img_name}（已重试 {attempt} 次，{last_error or '未知原因'}）")
                            ctx.report(i, total, f"{ch_title}：{disp}/{total_imgs} 页")
                    finally:
                        close_gen = getattr(batch_gen, "close", None)
                        if callable(close_gen):
                            close_gen()
                else:
                    for page_idx, (disp, src_path, dst_path, img_name, page_state) in enumerate(pending_pages, 1):
                        if ctx.cancelled:
                            break
                        page_status, attempt, last_error = _retry_single_page(
                            disp, src_path, dst_path, img_name, page_state, start_attempt=1)
                        if not ctx.cancelled:
                            save_page_states(state_path, _page_states)
                        if page_idx % 6 == 0:
                            release_gpu_memory()
                        if ctx.cancelled:
                            break
                        ctx.report(i, total, f"{ch_title}：{disp}/{total_imgs} 页")
                        if page_status == "ok":
                            ok_pages += 1
                        elif page_status == "partial":
                            partial_pages += 1
                            self.log_signal.emit(
                                f"  - 部分完成: {img_name}（试了 {attempt} 次，{last_error}；"
                                f"下次运行会自动重试这一页）")
                        else:
                            hard_failed += 1
                            self.log_signal.emit(
                                f"  - 失败: {img_name}（已重试 {attempt} 次，{last_error or '未知原因'}）")

                # 无论完成还是中途取消，都把当前真实进度（磁盘状态 + 数据库页数/已翻译标志）保持一致，
                # 避免取消后数据库仍残留旧的 is_translated=1 导致下次继续翻译又误重头开始。
                if total_imgs > 0:
                    if _page_states or force_retranslate:
                        save_page_states(state_path, _page_states)
                    from core.database import db
                    completed = (not ctx.cancelled) and (ok_pages == total_imgs)
                    record = db.get_chapter_by_id(cap_id)
                    media_patch = {}
                    if total_imgs > 0:
                        if record is None or not record.downloaded_flag or not (record.local_path or "").strip():
                            media_patch["local_path"] = chapter_dir
                            media_patch["downloaded"] = 1
                        if record is None or not record.page_total:
                            media_patch["total"] = total_imgs
                            media_patch["downloaded_pages"] = total_imgs
                        elif record.page_downloaded < total_imgs:
                            media_patch["downloaded_pages"] = total_imgs
                    db.repos.chapters.set_media_state(
                        cap_id, **media_patch,
                        translated=int(completed),
                        translated_pages=ok_pages,
                    )

                if not ctx.cancelled:
                    if total_imgs == 0:
                        self.log_signal.emit(f"跳过：{ch_title} 目录里没有找到图片")
                    else:
                        if ok_pages == total_imgs:
                            completed_chapters += 1
                            self.chapter_finished.emit(cap_id)
                        else:
                            self.log_signal.emit(
                                f"本章未完成：成功 {ok_pages}/{total_imgs} 页，"
                                f"部分成功 {partial_pages} 页，失败 {hard_failed} 页，后续会重试")

                        # 合并本话（含之前断点续翻累积）的全部有效台词对，确保跨中断续翻也不丢术语
                        merged_dialogue_pairs = []
                        if _dialogue_cache:
                            for src_path in images:
                                items = _dialogue_cache.get(os.path.basename(src_path))
                                if isinstance(items, list):
                                    for pair in items:
                                        if isinstance(pair, (list, tuple)) and len(pair) == 2:
                                            merged_dialogue_pairs.append((str(pair[0]), str(pair[1])))
                        if not merged_dialogue_pairs:
                            merged_dialogue_pairs = list(chapter_dialogue_pairs)

                        # 每话翻完静默增量提取新专名（仅基于本话真实 OCR 原文，不联网、不覆盖已有条目）
                        if (manga_id and merged_dialogue_pairs
                                and bool(getattr(saber_config, "auto_glossary", True))
                                and not ctx.cancelled):
                            try:
                                from core.saber.glossary import (
                                    extract_chapter_glossary_incremental, serialize_glossary,
                                )
                                from core.saber.translator import run_glossary_llm_call
                                self.log_signal.emit(
                                    f"  - 正在提取本话术语表（共 {len(merged_dialogue_pairs)} 条台词）..."
                                )
                                merged_store, g_stats = extract_chapter_glossary_incremental(
                                    merged_dialogue_pairs,
                                    glossary,
                                    llm_call=lambda sp, up: run_glossary_llm_call(
                                        sp, up, cancel_check=lambda: ctx.cancelled
                                    ),
                                    cancel_check=lambda: ctx.cancelled,
                                )
                                added = g_stats.get("added") or []
                                if added:
                                    with db._database.transaction(immediate=True):
                                        latest = db.get_manga_detail(manga_id)["glossary"] or ""
                                        if latest == glossary:
                                            db.update_manga_glossary(manga_id, serialize_glossary(merged_store))
                                        else:
                                            self.log_signal.emit("术语表已被手动修改，跳过本次自动写入")
                                    preview = "、".join(added[:5]) + ("..." if len(added) > 5 else "")
                                    self.log_signal.emit(f"  - 术语表静默追加 {len(added)} 条新词: {preview}")
                            except Exception as g_err:      # noqa: BLE001
                                logger.warning("章节术语自动追加失败（不影响成图）: %s", g_err)

                        if ok_pages == total_imgs:
                            remove_dialogue_cache(dialogue_cache_path)
                elif total_imgs > 0:
                    self.log_signal.emit(
                        f"已停止：{ch_title} 已保存进度 {ok_pages}/{total_imgs} 页，下次将继续从断点处翻译"
                    )
                    
            except Exception as e:
                logger.error(f"Chapter failed {ch_title}: {e}", exc_info=True)
                if not ctx.cancelled:
                    self.log_signal.emit(f"章节处理错误: {e}")
            finally:
                if "staging" in locals():
                    staging.cleanup()
                    del staging
            if not ctx.cancelled:
                ctx.report(i + 1, total)
        return completed_chapters


