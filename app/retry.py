"""重试策略 —— 这个文件是整个项目最值得聊的部分，纯函数，好测。

两个决定：
1. 哪些错该重试：网络异常 / 超时 / 5xx / 408 / 429 该重试；
   其余 4xx 是对方明确拒绝（payload 格式错、地址不存在），重试一万次也没用。
2. 隔多久重试：指数退避 + 抖动（equal jitter）。
   不加抖动的话，一次故障恢复后所有任务会在同一秒同时冲击下游。
"""

import random
from datetime import datetime, timedelta


def is_retryable(status_code: int | None = None, error: BaseException | None = None) -> bool:
    if error is not None:
        return True  # 连接失败、超时、TLS 错误都属于「再试试可能就好」
    if status_code is None:
        return True
    if 200 <= status_code < 300:
        return False
    if status_code in (408, 429):
        return True
    if 400 <= status_code < 500:
        return False  # 客户端错误，重试无意义
    return True  # 5xx


def backoff_seconds(
    attempt: int,
    base: float = 2.0,
    cap: float = 3600.0,
    rng=random.random,
) -> float:
    """第 attempt 次失败后，等多久再试。attempt 从 1 开始。"""
    raw = min(cap, base ** attempt)
    # equal jitter：一半固定、一半随机，既避免同时重试又不会退化成 0 等待
    return raw / 2 + rng() * raw / 2


def next_attempt_at(
    attempt: int,
    now: datetime,
    base: float = 2.0,
    cap: float = 3600.0,
    rng=random.random,
) -> datetime:
    return now + timedelta(seconds=backoff_seconds(attempt, base, cap, rng))
