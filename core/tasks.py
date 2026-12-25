"""统一任务中心：Job / JobSpec / JobResult / TaskCenter。

旧实现的四个问题（本次重构解决）：
1. 4 个 QThread 子类各写一套生命周期，取消语义各不同；
2. 关窗/停止只 disconnect 一部分信号、从不 wait()，线程会继续跑并回调已销毁控件；
3. 全局"核心任务"令牌只在所有分片完成后释放，存在多条永不释放的路径（守卫失效后
   所有"检查更新/追更"都被拦住，只能重启）；
4. 进度事件不带上下文，UI 只能整屏重建。

现在的形状：
- `JobSpec` 描述"做什么"（key/kind/payload/互斥组），`JobContext` 提供 cancel / progress /
  logger / 源站注册表 / HTTP；
- `TaskCenter` 统一登记所有在跑的 job：提交时按 exclusive_group 互斥、取消、关窗时
  cancel → 断信号 → wait → 回收；
- 任何 job 的结果都是结构化的 `JobResult`（ok/summary/details），UI 只负责显示。
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional, Sequence

from PySide6.QtCore import QObject, QThread, Signal

logger = logging.getLogger("manga.tasks")


class JobKind(str, Enum):
    SEARCH = "search"
    DOWNLOAD = "download"
    TRANSLATE = "translate"
    UPDATE_CHECK = "update_check"
    COVER = "cover"
    MISC = "misc"


@dataclass(frozen=True)
class JobSpec:
    key: str                              # "download:manga63" / "update_check" / ...
    kind: JobKind = JobKind.MISC
    payload: dict = field(default_factory=dict)
    exclusive_group: Optional[str] = None  # 同组互斥（None 表示不限）
    label: str = ""                        # 给日志/状态栏用的人话描述


@dataclass
class JobResult:
    ok: bool = True
    summary: str = ""
    details: dict = field(default_factory=dict)
    logs: List[str] = field(default_factory=list)
    error: str = ""

    @staticmethod
    def failed(error: str, summary: str = "") -> "JobResult":
        return JobResult(ok=False, summary=summary or error, error=error)


class JobContext:
    """job 运行时能用的一切：取消检查、进度上报、日志、共享服务。"""

    def __init__(self, spec: JobSpec, cancel_event: threading.Event,
                 progress: Callable[[int, int, str], None]):
        self.spec = spec
        self._cancel_event = cancel_event
        self._progress = progress
        self.logger = logging.getLogger(f"manga.job.{spec.kind.value}")

    # ---- 取消 ----
    def cancel_check(self) -> bool:
        return self._cancel_event.is_set()

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def sleep(self, seconds: float) -> bool:
        """可被取消打断的 sleep；返回 True 表示被取消。"""
        return self._cancel_event.wait(seconds)

    # ---- 进度 ----
    def report(self, current: int, total: int, message: str = "") -> None:
        try:
            self._progress(int(current), int(total), message)
        except Exception:      # noqa: BLE001  进度回调不该影响任务本身
            logger.debug("进度回调异常", exc_info=True)

    def log(self, message: str) -> None:
        self.logger.info("%s", message)
        try:
            self._progress(0, 0, message)
        except Exception:      # noqa: BLE001
            pass


class JobThread(QThread):
    """把可调用对象跑在线程里，并把取消/进度/结果接进 TaskCenter。

    兼容旧的 `WorkerThread(task_type, kwargs)` 用法（见 core/workers.py）。
    """

    # 信号用 job_* 前缀：旧的 WorkerThread / TranslationWorker 仍然对外保持它们
    # 原来的 progress_signal / finished_signal（1 参 / 1 参），互不冲突
    job_progress = Signal(str, int, int, str)    # job key, current, total, message
    job_finished = Signal(str, object)           # job key, JobResult
    job_download_bytes = Signal(str, object)

    def __init__(self, spec: JobSpec, runner: Optional[Callable[[JobContext], JobResult]] = None):
        super().__init__()
        self.spec = spec
        self._runner = runner
        self._cancel_event = threading.Event()
        self.result: Optional[JobResult] = None

    # 旧代码沿用的别名（WorkerThread 会把它设成 "download"/"search" 这类字符串）
    @property
    def task_type(self) -> str:
        return getattr(self, "_legacy_task_type", self.spec.kind.value)

    @task_type.setter
    def task_type(self, value: str) -> None:
        self._legacy_task_type = value

    def cancel(self) -> None:
        self._cancel_event.set()

    @property
    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @is_cancelled.setter
    def is_cancelled(self, value: bool) -> None:
        # 兼容旧代码直接赋值 worker.is_cancelled = True
        if value:
            self._cancel_event.set()
        else:
            self._cancel_event.clear()

    def _emit_progress(self, key: str, current: int, total: int, message: str) -> None:
        """子类可扩展（旧类在这里同时发自己的 progress_signal）。"""
        self.job_progress.emit(key, current, total, message)

    # 由 WorkerThread 等子类覆盖：真正干活的地方
    def execute(self, ctx: JobContext) -> JobResult:
        if self._runner is None:
            return JobResult(ok=True)
        return self._runner(ctx)

    def run(self) -> None:      # noqa: D102  (QThread 入口)
        ctx = JobContext(self.spec, self._cancel_event,
                         lambda current, total, message: self._emit_progress(
                             self.spec.key, current, total, message))
        try:
            result = self.execute(ctx)
        except Exception as error:      # noqa: BLE001  顶层兜底：任何异常都变成结构化结果
            logger.error("任务 %s 异常", self.spec.key, exc_info=True)
            result = JobResult.failed(f"{type(error).__name__}: {error}")
        finally:
            from core.database import release_worker_db
            release_worker_db()
        if result is None:
            result = JobResult(ok=True)
        if self._cancel_event.is_set() and result.ok:
            result = JobResult(ok=False, summary="已取消", details=result.details)
        self.result = result
        self.job_finished.emit(self.spec.key, result)


class TaskCenter(QObject):
    """登记所有在跑的任务，负责互斥、取消、关窗清理。"""

    progress = Signal(str, int, int, str)    # key, current, total, message
    job_finished = Signal(str, object)       # key, JobResult
    job_added = Signal(object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._jobs: Dict[str, JobThread] = {}
        self._groups: Dict[str, str] = {}     # exclusive_group -> key
        self._lock = threading.RLock()
        self._closing = False

    # ---------- 查询 ----------

    def running_keys(self) -> List[str]:
        with self._lock:
            return [key for key, job in self._jobs.items() if job.isRunning()]

    def group_busy(self, group: str) -> Optional[str]:
        with self._lock:
            return self._groups.get(group)

    def is_running(self, key: str) -> bool:
        job = self._jobs.get(key)
        return bool(job and job.isRunning())

    # ---------- 提交 ----------

    def submit(self, spec: JobSpec, runner: Callable[[JobContext], JobResult]) -> Optional[JobThread]:
        """提交任务；同 exclusive_group 已有任务在跑时返回 None（由调用方提示）。"""
        if self._closing:
            return None
        with self._lock:
            if spec.exclusive_group:
                busy = self._groups.get(spec.exclusive_group)
                if busy and busy in self._jobs:
                    return None
            if spec.key in self._jobs:
                return None
            job = JobThread(spec, runner)
            job.job_progress.connect(self.progress)
            job.job_finished.connect(lambda key, result: self._on_finished(key, result))
            job.finished.connect(lambda key=spec.key: self._cleanup(key))
            self._jobs[spec.key] = job
            if spec.exclusive_group:
                self._groups[spec.exclusive_group] = spec.key
        self.job_added.emit(job)
        job.start()
        return job

    def register(self, job: JobThread) -> bool:
        """登记一个已经构造好的 JobThread（兼容旧 WorkerThread 用法）。"""
        with self._lock:
            if self._closing or job.spec.key in self._jobs:
                return False
            if job.spec.exclusive_group:
                busy = self._groups.get(job.spec.exclusive_group)
                if busy and busy in self._jobs:
                    return False
                self._groups[job.spec.exclusive_group] = job.spec.key
            self._jobs[job.spec.key] = job
        job.job_progress.connect(self.progress)
        job.job_finished.connect(lambda key, result: self._on_finished(key, result))
        job.finished.connect(lambda key=job.spec.key: self._cleanup(key))
        self.job_added.emit(job)
        return True

    def _on_finished(self, key: str, result: JobResult) -> None:
        self.job_finished.emit(key, result)

    def _cleanup(self, key: str) -> None:
        with self._lock:
            job = self._jobs.pop(key, None)
            if job is not None and job.spec.exclusive_group:
                if self._groups.get(job.spec.exclusive_group) == key:
                    self._groups.pop(job.spec.exclusive_group, None)
            # 注意：这里**不能** deleteLater()。UI 还持有这些线程对象的引用
            # （self.catchup_dl_worker / self.trans_thread …），把底层 C++ 对象提前销毁会让
            # 界面上任何 .isRunning() 变成 "RuntimeError: Internal C++ object already deleted"。
            # 去掉这一句后，对象由 Python 引用计数管理：没人引用时自然回收，UI 还引用时继续可用。

    # ---------- 取消与关闭 ----------

    def cancel(self, key: str) -> None:
        with self._lock:
            job = self._jobs.get(key)
        if job is not None:
            job.cancel()

    def cancel_all(self) -> None:
        with self._lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            job.cancel()

    def cancel_matching(self, prefix: str, wait_ms: int = 0) -> int:
        """取消 key 以 prefix 开头的任务（对话框关闭时用）。返回取消数量。"""
        with self._lock:
            matched = [(key, job) for key, job in self._jobs.items() if key.startswith(prefix)]
        for _key, job in matched:
            job.cancel()
        if wait_ms:
            for _key, job in matched:
                try:
                    if job.isRunning():
                        job.wait(wait_ms)
                except Exception:      # noqa: BLE001
                    pass
        return len(matched)

    def shutdown(self, timeout_ms: int = 3000) -> None:
        """关窗/退出：取消 → 断开所有信号 → 等线程结束 → 回收。

        这样就不会再出现"窗口已析构，线程还在回调 QLabel"的崩溃与半写数据库。
        """
        with self._lock:
            self._closing = True
            jobs = list(self._jobs.items())
        for _key, job in jobs:
            try:
                job.cancel()
            except Exception:      # noqa: BLE001
                pass
        for _key, job in jobs:
            for signal in (job.job_progress, job.job_finished):
                try:
                    signal.disconnect()
                except Exception:      # noqa: BLE001
                    pass
        deadline = time.monotonic() + timeout_ms / 1000
        for key, job in jobs:
            if is_alive(job):
                remaining = max(0, int((deadline - time.monotonic()) * 1000))
                job.wait(remaining)
            if not is_alive(job):
                self._cleanup(key)


class ResourceLocks:
    """按资源名互斥，用来挡住"同一个目标被两处同时处理"。

    旧实现只有一个全局"核心任务"令牌，挡不住这些情况：
      - 同一张卡片上连点两次下载（第二次的线程仍在跑，两个线程写同一个目录）；
      - 同一个漫画开两个卡片页，各下一份；
      - 卡片页在下载、主界面的一键追更又轮到同一本。
    这里用两级键：全局（"download" / "translate"）+ 每本漫画（"manga:63:download"），
    冲突时能说清楚"是谁在占用"，UI 直接把这句提示给用户看。
    """

    def __init__(self):
        self._owners: Dict[str, str] = {}
        self._lock = threading.RLock()

    def owner(self, key: str) -> str:
        with self._lock:
            return self._owners.get(key, "")

    def conflict_for(self, keys: Sequence[str]) -> str:
        """返回第一个被占用的 key 与占用者的描述；没有冲突返回 ""。"""
        with self._lock:
            for key in keys:
                entry = self._owners.get(key)
                if entry:
                    return f"{describe_scope(key)}（{entry}）"
        return ""

    def acquire(self, keys: Sequence[str], owner: str) -> bool:
        """全有或全无地占用这些资源。"""
        with self._lock:
            if any(key in self._owners for key in keys):
                return False
            for key in keys:
                self._owners[key] = owner
            return True

    def release(self, keys: Sequence[str], owner: str = "") -> None:
        with self._lock:
            for key in keys:
                entry = self._owners.get(key)
                if entry is not None and (not owner or entry == owner):
                    self._owners.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._owners.clear()


def is_alive(job) -> bool:
    """这个 QThread 还活着吗（底层 C++ 对象已析构时返回 False，不抛异常）。

    UI 会长期持有线程对象的引用，而 task_center/GC 可能已经把底层对象回收掉，
    直接调 `job.isRunning()` 会得到 RuntimeError。所有"线程还活着吗"的判断都走这里。
    """
    if job is None:
        return False
    try:
        return bool(job.isRunning())
    except RuntimeError:
        return False
    except Exception:      # noqa: BLE001
        return False


def describe_scope(key: str) -> str:
    """把内部 key 说成人话，用于冲突提示（文案走 i18n 目录，方便翻译/复用）。"""
    from core.i18n import tr
    if key == "download":
        return tr("scope.download")
    if key == "translate":
        return tr("scope.translate")
    parts = str(key).split(":")
    if len(parts) >= 3 and parts[0] == "manga":
        action = tr("action.download") if parts[2] == "download" else tr("action.translate")
        return tr("scope.manga", action=action)
    return tr("scope.generic", resource=key)


def download_lock_keys(manga_id: int | None = None) -> List[str]:
    keys = ["download"]
    if manga_id:
        keys.append(f"manga:{int(manga_id)}:download")
    return keys


def translate_lock_keys(manga_id: int | None = None) -> List[str]:
    keys = ["translate"]
    if manga_id:
        keys.append(f"manga:{int(manga_id)}:translate")
    return keys


# 进程级资源锁（UI 与 worker 共用）
resource_locks = ResourceLocks()


# 进程级任务中心（UI 与 worker 共用；测试可自行 new 一个）
task_center = TaskCenter()
