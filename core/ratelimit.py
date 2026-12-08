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
from typing import Optional


class RateLimiter:
    """滑动窗口限流（线程安全）。严格保证任意 60 秒内不超过 rate 次请求；rate<=0 表示不限流。"""

    def __init__(self, rate_per_minute: int = 0, burst: Optional[int] = None):
        self.rate = max(0, int(rate_per_minute or 0))
        self.burst = max(1, int(burst if burst is not None else max(1, self.rate)))
        self._window = 60.0
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def acquire(self, timeout: Optional[float] = None) -> bool:
        if self.rate <= 0:
            return True
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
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
            time.sleep(min(max(0.01, wait), 1.0))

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