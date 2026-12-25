"""Background source operations with independent locking (never blocks catch-up/download/translate)."""
from core.tasks import JobResult, JobSpec, resource_locks, task_center

STARTUP_SYNC_ACTION = "startup-sync"
STARTUP_SYNC_KEY = f"source:{STARTUP_SYNC_ACTION}"


def submit_source_job(action, label, operation):
    """源站同步/探测使用独立 source 锁，不抢占全局 core_task_guard，绝不阻塞追更、下载与机翻。"""
    spec = JobSpec(key=f"source:{action}", label=label, exclusive_group="source")

    def run(ctx):
        keys = ("source",)
        if not resource_locks.acquire(keys, spec.key):
            return JobResult.failed(resource_locks.conflict_for(keys))
        try:
            if ctx.cancelled:
                return JobResult.failed("已取消")
            return operation(ctx)
        finally:
            resource_locks.release(keys, spec.key)

    return task_center.submit(spec, run)


def start_initial_domain_sync():
    from core.sources.domain_sync import domain_sync
    if not domain_sync.auto_enabled():
        return None

    def sync(ctx):
        result = domain_sync.sync_remote(cancelled=ctx.cancel_check)
        return JobResult(ok=result.ok, error=result.error, details={"updated": result.updated})

    return submit_source_job(STARTUP_SYNC_ACTION, "同步源站配置", sync)
