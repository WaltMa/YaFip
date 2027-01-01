"""共享限速器：滑动窗口限流（每窗口最多 n 次）。

tushare 与 akshare 等网络型数据源共用；线程安全。
"""
from __future__ import annotations

import threading
import time
from collections import deque


class RateLimiter:
    """滑动窗口限速：每个窗口最多 n 次。"""

    def __init__(self, limit: int, window_sec: float = 60.0):
        self.limit = max(1, int(limit))
        self.window_sec = float(window_sec)
        self._times: deque[float] = deque()
        self._lock = threading.Lock()

    def set_rate(self, limit: int, window_sec: float = 60.0) -> None:
        with self._lock:
            self.limit = max(1, int(limit))
            self.window_sec = float(window_sec)

    def wait_seconds(self) -> float:
        with self._lock:
            now = time.monotonic()
            while self._times and now - self._times[0] >= self.window_sec:
                self._times.popleft()
            if len(self._times) < self.limit:
                return 0.0
            return max(0.0, self.window_sec - (now - self._times[0]))

    def try_acquire(self) -> bool:
        with self._lock:
            now = time.monotonic()
            while self._times and now - self._times[0] >= self.window_sec:
                self._times.popleft()
            if len(self._times) >= self.limit:
                return False
            self._times.append(now)
            return True

    def acquire(self) -> None:
        while True:
            with self._lock:
                now = time.monotonic()
                while self._times and now - self._times[0] >= self.window_sec:
                    self._times.popleft()
                if len(self._times) < self.limit:
                    self._times.append(now)
                    return
                wait = self.window_sec - (now - self._times[0]) + 0.01
            time.sleep(min(max(wait, 0.05), 5.0))
