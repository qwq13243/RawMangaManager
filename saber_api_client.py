from PySide6.QtCore import Signal
import os
import logging
import re
import time

from app.services.translation_state import STATE_FILE_NAME, iter_raw_images, load_page_states, save_page_states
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
        super().__init__(JobSpec(key=key or f"translate:{int(__import__('time').time() * 1000) % 10_000_000}",
                                 kind=JobKind.TRANSLATE, payload={"count": len(tasks or [])},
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
        self._run_tasks(ctx)
        return JobResult(ok=True, summary=f"翻译结束（{len(self.tasks or [])} 章）")

    def _run_tasks(self, ctx):
        # Initialize pipeline in the thread to ensure thread safety with Qt/CUDA if applicable
        if self.pipeline is None:
            from core.saber.pipeline import SaberPipeline
            self.pipeline = SaberPipeline()
            
        total = len(self.tasks)
        from core.saber.config import config as saber_config
        page_retries = saber_config.translate_page_retries

        for i, task in enumerate(self.tasks):
            if ctx.cancelled:
                self.log_signal.emit("翻译任务已取消")
                break
                
            cap_id = task['cap_id']
            base_dir = task['base_dir']
            ch_title = task['ch_title']
            glossary = task.get('glossary', '') # 获取术语表
            
            chapter_dir = task.get("chapter_dir") or os.path.join(base_dir, ch_title)
            if not os.path.isdir(chapter_dir):
                self.log_signal.emit(f"错误：章节目录不存在 {chapter_dir}")
                continue
            parent = os.path.dirname(chapter_dir)
            output_root = parent if os.path.basename(parent) == os.path.basename(chapter_dir) else chapter_dir
            trans_dir = os.path.join(output_root, f"Trans_{ch_title}")
            os.makedirs(trans_dir, exist_ok=True)
            state_path = os.path.join(trans_dir, STATE_FILE_NAME)
            previous_states = load_page_states(state_path)
            state_exists = previous_states is not None
            _page_states = previous_states or {}
            failed_before = sum(1 for item in _page_states.values()
                                if isinstance(item, dict) and item.get("status") != "ok")
            if failed_before:
                self.log_signal.emit(f"检测到 {failed_before} 页上次未成功，将自动重试")

            try:
                # Find images recursively to handle potential subdirectories (like double-nested chapters)
                def sort_key(path):
                    numbers = re.findall(r"\d+", os.path.basename(path))
                    return (not numbers, int(numbers[-1]) if numbers else 0, path.casefold())

                images = sorted(iter_raw_images(chapter_dir), key=sort_key)
                if len({os.path.basename(path).casefold() for path in images}) != len(images):
                    raise ValueError("章节内有同名图片，无法安全写入翻译结果")

                total_imgs = len(images)
                self.log_signal.emit(f"正在翻译: {ch_title} ({i+1}/{total}) - 共 {total_imgs} 页")

                if not state_exists:
                    for src_path in images:
                        filename = os.path.basename(src_path)
                        if os.path.isfile(os.path.join(trans_dir, filename)):
                            _page_states[filename] = {"status": "ok", "legacy": True}
                    if _page_states:
                        save_page_states(state_path, _page_states)

                # 本章结果统计：ok=完全成功 / partial=有气泡没翻出来 / failed=整页失败
                ok_pages = partial_pages = hard_failed = 0

                for img_idx, src_path in enumerate(images):
                    if ctx.cancelled:
                        break
                    
                    img_name = os.path.basename(src_path)
                    dst_path = os.path.join(trans_dir, img_name)

                    # 续跑规则：清单里"上次确实成功"才跳过；失败/部分成功的页会重新翻译。
                    # 旧实现只看文件是否存在——上次失败也会留下残缺文件，于是永远不再重试。
                    # 老版本（没有清单文件）留下的成品按已完成接受，避免升级后整库重翻。
                    page_state = _page_states.get(img_name)
                    if not isinstance(page_state, dict):
                        page_state = {}
                    status = page_state.get("status")
                    if os.path.exists(dst_path):
                        if status == "ok":
                            ok_pages += 1
                            continue
                        self.log_signal.emit(f"  - [{img_idx+1}/{total_imgs}] 上次未成功，重试: {img_name}")
                    _page_states[img_name] = page_state

                    attempts = max(1, int(page_retries) + 1)
                    page_status = "failed"
                    last_error = ""
                    for attempt in range(1, attempts + 1):
                        if ctx.cancelled:
                            break
                        try:
                            stats = {}
                            if attempt == 1:
                                self.log_signal.emit(f"  - [{img_idx+1}/{total_imgs}] 处理中: {img_name}")
                            else:
                                self.log_signal.emit(f"  - [{img_idx+1}/{total_imgs}] 第 {attempt}/{attempts} 次重试: {img_name}")
                            success = self.pipeline.process_image(src_path, dst_path,
                                                                  glossary=glossary, stats=stats)
                        except Exception as error:      # noqa: BLE001
                            success = False
                            stats = {}
                            last_error = f"{type(error).__name__}: {error}"
                            logger.error("Translation error for %s: %s", img_name, error, exc_info=True)

                        failed_bubbles = int(stats.get("failed_bubbles") or 0)
                        if success and failed_bubbles == 0 and os.path.isfile(dst_path):
                            page_status = "ok"
                            page_state.update({"status": "ok", "attempts": attempt,
                                               "failed_bubbles": 0, "updated": time.time()})
                            self.log_signal.emit(f"  - 完成: {img_name}")
                            break
                        # 整页失败，或"有气泡没翻出来"，都算没通过，要重试
                        page_status = "partial" if success else "failed"
                        page_state.update({"status": page_status, "attempts": attempt,
                                           "failed_bubbles": failed_bubbles, "updated": time.time()})
                        if failed_bubbles:
                            last_error = f"{failed_bubbles} 个气泡未翻译成功"
                        if attempt < attempts:
                            self.log_signal.emit(f"  - 未通过（{last_error or '处理失败'}），准备重试...")
                            if ctx.sleep(min(1.5 * attempt, 4.0)):
                                break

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

                if not ctx.cancelled:
                    if total_imgs == 0:
                        self.log_signal.emit(f"跳过：{ch_title} 目录里没有找到图片")
                    else:
                        if _page_states:
                            save_page_states(state_path, _page_states)
                        from core.database import db
                        db.repos.chapters.set_media_state(
                            cap_id, translated=int(ok_pages == total_imgs), translated_pages=ok_pages)
                        if ok_pages == total_imgs:
                            self.chapter_finished.emit(cap_id)
                        else:
                            self.log_signal.emit(
                                f"本章未完成：成功 {ok_pages}/{total_imgs} 页，"
                                f"部分成功 {partial_pages} 页，失败 {hard_failed} 页，后续会重试")
                    
            except Exception as e:
                logger.error(f"Chapter failed {ch_title}: {e}", exc_info=True)
                if not ctx.cancelled:
                    self.log_signal.emit(f"章节处理错误: {e}")
                
        self.finished_all.emit()


