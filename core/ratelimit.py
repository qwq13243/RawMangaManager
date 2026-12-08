"""限流与重试策略（翻译等服务商调用共用）。

旧实现的问题：
- RPM 限制只在重试循环"外面"执行一次，重试完全绕开限流；
- 退避固定 `time.sleep(1)`，429 也没有指数退避；
- 计数用的是全局 list，没有锁（多线程会超发）。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional


def interruptible_sleep(
    seconds: float,
    cancel_check: Optional[Callable[[], bool]] = None,
    step: float = 0.1,
) -> bool:
    """可随时被 cancel_check 打断的睡眠；返回 True 表示被取消提前唤醒。"""
    remaining = max(0.0, float(seconds or 0.0))
    if cancel_check and cancel_check():
        return True
    if remaining <= 0.0:
        return False
    if cancel_check is None:
        time.sleep(remaining)
        return False
    deadline = time.monotonic() + remaining
    poll = max(0.01, min(float(step), 0.25))
    while True:
        if cancel_check():
            return True
        left = deadline - time.monotonic()
        if left <= 0.0:
            return False
        time.sleep(min(poll, left))


class CancelWatcher:
    """在阻塞 I/O（HTTP 请求 / SSE 流 / 图片下载）期间监听 cancel_check，一旦取消立即关闭底层连接。"""

    def __init__(
        self,
        cancel_check: Optional[Callable[[], bool]],
        on_cancel: Callable[[], None],
        interval: float = 0.08,
    ) -> None:
        self._cancel_check = cancel_check
        self._on_cancel = on_cancel
        self._interval = max(0.02, float(interval))
        self._stop = threading.Event()
        self._triggered = False
        self._thread: Optional[threading.Thread] = None

    @property
    def triggered(self) -> bool:
        return self._triggered

    def __enter__(self) -> "CancelWatcher":
        if self._cancel_check is None:
            return self
        if self._cancel_check():
            self._fire()
            return self
        self._thread = threading.Thread(target=self._watch, daemon=True)
        self._thread.start()
        return self

    def _fire(self) -> None:
        if self._triggered:
            return
        self._triggered = True
        try:
            self._on_cancel()
        except Exception:      # noqa: BLE001
            pass

    def _watch(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                if self._cancel_check and self._cancel_check():
                    self._fire()
                    return
            except Exception:      # noqa: BLE001
                return

    def __exit__(self, exc_type, exc, tb) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=0.3)


class RateLimiter:
    """滑动窗口限流（线程安全）。严格保证任意 60 秒内不超过 rate 次请求；rate<=0 表示不限流。"""

    def __init__(self, rate_per_minute: int = 0, burst: Optional[int] = None):
        self.rate = max(0, int(rate_per_minute or 0))
        self.burst = max(1, int(burst if burst is not None else max(1, self.rate)))
        self._window = 60.0
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(
        self,
        timeout: Optional[float] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> bool:
        if cancel_check and cancel_check():
            return False
        if self.rate <= 0:
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if cancel_check and cancel_check():
                return False
            with self._lock:
                now = time.monotonic()
                cutoff = now - self._window
                while self._timestamps and self._timestamps[0] <= cutoff:
                    self._timestamps.popleft()
                if len(self._timestamps) < self.rate:
                    self._timestamps.append(now)
                    return True
                wait = self._timestamps[0] + self._window - now
            if deadline is not None and time.monotonic() + wait > deadline:
                return False
            max_sleep = 0.1 if cancel_check is not None else 1.0
            time.sleep(min(max(0.01, wait), max_sleep))

    def reconfigure(self, rate_per_minute: int) -> None:
        new_rate = max(0, int(rate_per_minute or 0))
        with self._lock:
            if new_rate == self.rate:
                return
            self.rate = new_rate
            self.burst = max(1, self.rate or 1)
            if self.rate <= 0:
                self._timestamps.clear()


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0
    jitter: float = 0.2
    retry_statuses: tuple = (408, 429, 500, 502, 503, 504)

    def delay_for(self, attempt: int, retry_after: Optional[float] = None) -> float:
        if retry_after is not None:
            return min(max(0.0, retry_after), self.max_delay)
        import random
        raw = self.base_delay * (2 ** max(0, attempt - 1))
        delay = min(self.max_delay, raw)
        if self.jitter:
            delay *= 1.0 + random.uniform(-self.jitter, self.jitter)
        return max(0.0, delay)


def parse_retry_after(value: Optional[str]) -> Optional[float]:
    """解析 Retry-After（秒数或 HTTP 日期）。"""
    if not value:
        return None
    text = str(value).strip()
    try:
        return float(text)
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        target = parsedate_to_datetime(text)
        if target is None:
            return None
        import datetime
        now = datetime.datetime.now(target.tzinfo) if target.tzinfo else datetime.datetime.now()
        return max(0.0, (target - now).total_seconds())
    except Exception:      # noqa: BLE001
        return None