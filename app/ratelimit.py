"""进程内滑动窗口限流。

挡的是最常见的事故：某个 source 配置错了，或者第三方重推风暴，
把接收端打爆。

**局限要说清楚**：这个限流器状态在进程内存里，多副本部署时每个副本各算各的，
整体允许的速率 = 单副本限额 × 副本数。真要精确限流得上 Redis（INCR + EXPIRE）。
先用它是因为零依赖、够用，而且能挡住大部分事故。
"""

import threading
import time
from collections import defaultdict


class SlidingWindowLimiter:
    def __init__(self, limit_per_minute: int, window_seconds: float = 60.0) -> None:
        self.limit = limit_per_minute
        self.window = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, list[float]] = defaultdict(list)
        self._last_cleanup = time.monotonic()

    @property
    def enabled(self) -> bool:
        return self.limit > 0

    def allow(self, key: str) -> bool:
        if not self.enabled:
            return True

        now = time.monotonic()
        cutoff = now - self.window

        with self._lock:
            self._cleanup_if_needed(now)

            hits = self._hits[key]
            # 丢掉窗口外的记录
            while hits and hits[0] < cutoff:
                hits.pop(0)

            if len(hits) >= self.limit:
                return False

            hits.append(now)
            return True

    def _cleanup_if_needed(self, now: float) -> None:
        """防止 key 无限增长（每个来源一个 list）。每分钟扫一次。"""
        if now - self._last_cleanup < 60:
            return
        self._last_cleanup = now
        cutoff = now - self.window
        for key in [k for k, v in self._hits.items() if not v or v[-1] < cutoff]:
            self._hits.pop(key, None)
