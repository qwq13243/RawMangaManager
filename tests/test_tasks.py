"""任务中心回归测试：登记、互斥、取消、关闭、结构化结果。"""
from __future__ import annotations

import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from PySide6.QtCore import QCoreApplication

from core.task_guard import core_task_guard
from core.tasks import JobKind, JobResult, JobSpec, JobThread, TaskCenter

_app = QCoreApplication.instance() or QCoreApplication(sys.argv)


def _drain(ms: int = 300) -> None:
    deadline = time.time() + ms / 1000.0
    while time.time() < deadline:
        _app.processEvents()
        time.sleep(0.01)


def test_queue_tracks_both_stages_and_failure():
    from app.services.queue_service import QueueService

    center = TaskCenter()
    queue = QueueService(center)

    def download(ctx):
        ctx.report(1, 2, "partial download")
        return JobResult(ok=True, summary="downloaded")

    spec = JobSpec(key="download", kind=JobKind.DOWNLOAD, payload={"count": 2, "manga_ids": (3,)})
    job = center.submit(spec, download)
    assert queue.snapshot(3)[0].state == "waiting"
    assert job.wait(3000)
    _drain()
    assert queue.snapshot(3)[0].state == "completed"
    assert queue.snapshot(3)[0].current == 2
    repeat = center.submit(JobSpec(key="translate", kind=JobKind.TRANSLATE, payload={"manga_ids": (3,)}),
                           lambda ctx: JobResult.failed("missing pages"))
    assert repeat.wait(3000)
    _drain()
    assert [item.state for item in queue.snapshot(3)] == ["failed", "completed"]
    assert queue.snapshot(4) == ()


def test_queue_measures_recent_download_bytes_and_clears_rate_on_exit():
    from unittest.mock import patch
    from app.services.queue_service import QueueService

    center = TaskCenter()
    queue = QueueService(center)
    job = JobThread(JobSpec(key="download", kind=JobKind.DOWNLOAD))
    assert center.register(job)
    with patch("app.services.queue_service.monotonic", return_value=10.0) as clock:
        job.job_download_bytes.emit(job.spec.key, 3072)
        assert queue.snapshot()[0].download_bps == 1024
        clock.return_value = 13.1
        assert queue.snapshot()[0].download_bps == 0
        job.job_download_bytes.emit(job.spec.key, 6144)
        assert queue.snapshot()[0].download_bps == 2048
        job.job_finished.emit(job.spec.key, JobResult())
        assert queue.snapshot()[0].download_bps == 0
        assert queue.snapshot()[0].state == "completed"


def test_submit_and_result():
    center = TaskCenter()

    def runner(ctx):
        ctx.report(1, 2, "half")
        return JobResult(ok=True, summary="done", details={"n": 1})

    results = []
    center.job_finished.connect(lambda key, result: results.append((key, result)))
    job = center.submit(JobSpec(key="a", kind=JobKind.MISC), runner)
    assert job is not None
    job.wait(3000)
    _drain()
    assert results and results[0][0] == "a" and results[0][1].ok
    assert center.running_keys() == []


def test_exception_becomes_failed_result():
    center = TaskCenter()

    def runner(ctx):
        raise ValueError("boom")

    results = []
    center.job_finished.connect(lambda key, result: results.append(result))
    job = center.submit(JobSpec(key="err"), runner)
    job.wait(3000)
    _drain()
    assert results and results[0].ok is False and "boom" in results[0].error


def test_exclusive_group():
    center = TaskCenter()
    started = JobThread(JobSpec(key="one", exclusive_group="dl"), lambda ctx: JobResult(ok=True))
    assert center.register(started) is True
    second = JobThread(JobSpec(key="two", exclusive_group="dl"), lambda ctx: JobResult(ok=True))
    assert center.register(second) is False, "同组第二个任务必须被拒绝"
    other = JobThread(JobSpec(key="three", exclusive_group="other"), lambda ctx: JobResult(ok=True))
    assert center.register(other) is True
    center.shutdown(1000)


def test_cancel_and_shutdown():
    center = TaskCenter()
    seen = []

    def runner(ctx):
        for _ in range(100):
            if ctx.cancelled:
                return JobResult(ok=False, summary="cancelled")
            ctx.sleep(0.01)
            seen.append(1)
        return JobResult(ok=True)

    job = center.submit(JobSpec(key="slow"), runner)
    _drain(50)
    center.cancel("slow")
    center.shutdown(2000)
    assert not job.isRunning(), "shutdown 必须等线程结束"
    assert center.running_keys() == []


def test_cancel_matching_prefix():
    center = TaskCenter()
    a = JobThread(JobSpec(key="dialog:63:download"), lambda ctx: JobResult(ok=True))
    b = JobThread(JobSpec(key="dialog:63:translate"), lambda ctx: JobResult(ok=True))
    c = JobThread(JobSpec(key="other:1"), lambda ctx: JobResult(ok=True))
    for job in (a, b, c):
        center.register(job)
    assert center.cancel_matching("dialog:63:", wait_ms=100) == 2
    assert c.is_cancelled is False
    center.shutdown(500)


def test_task_guard_keeps_token_until_owner_releases_it():
    core_task_guard.force_release()
    token, busy = core_task_guard.try_acquire("检查更新")
    assert token is not None and busy is None
    second, busy_name = core_task_guard.try_acquire("一键追更")
    assert second is None and busy_name == "检查更新", "有任务在跑时必须互斥"

    assert core_task_guard.release(token)
    recovered, _ = core_task_guard.try_acquire("一键追更")
    assert recovered is not None
    assert not core_task_guard.release(token)
    assert core_task_guard.release(recovered)

    # release 的幂等性（旧实现双释放也安全）
    token2, _ = core_task_guard.try_acquire("X")
    assert core_task_guard.release(token2) is True
    assert core_task_guard.release(token2) is False


def _run_all():
    tests = [value for name, value in sorted(globals().items())
             if name.startswith("test_") and callable(value)]
    failed = 0
    for test in tests:
        try:
            test()
            print(f"  [PASS] {test.__name__}")
        except AssertionError as error:
            failed += 1
            print(f"  [FAIL] {test.__name__}: {error}")
        except Exception as error:      # noqa: BLE001
            failed += 1
            print(f"  [ERROR] {test.__name__}: {type(error).__name__}: {error}")
    print(f"\n{len(tests) - failed}/{len(tests)} 项通过")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run_all() else 0)
