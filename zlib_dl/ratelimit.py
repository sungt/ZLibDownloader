# -*- coding: utf-8 -*-
"""下载限速：令牌桶式节流，多任务共享同一个全局上限。

背景（评审 §4.6）：并发数只能间接影响速度，用户想“别把整条带宽占满”时没有开关。
这里做全局限速（KB/s），多个 worker 共用一个 limiter，按实际写入字节数扣令牌，
不会因为某个任务慢而让其它任务“攒”出突发流量。

线程规则：limiter 只在下载线程里调用；sleep 用 cancel_event 唤醒，取消时不拖延。
"""
from __future__ import annotations

import threading
import time
from typing import Optional


class SpeedLimiter:
    """全局下载限速。limit_kbps <= 0 表示不限速。"""

    def __init__(self, limit_kbps: int = 0) -> None:
        self._lock = threading.Lock()
        self._limit = 0.0        # 字节/秒
        self._tokens = 0.0       # 当前可用令牌（字节）
        self._updated = time.monotonic()
        self._burst = 0.0        # 允许的突发额度：约 0.5 秒的量，避免每个 chunk 都精确等待
        self.set_limit(limit_kbps)

    def set_limit(self, limit_kbps: int) -> None:
        """更新上限；0 或负数 = 不限速。运行中改设置也能立刻生效。"""
        kbps = max(0, int(limit_kbps or 0))
        with self._lock:
            self._limit = kbps * 1024.0
            self._burst = max(self._limit * 0.5, 256 * 1024.0) if self._limit else 0.0
            self._tokens = min(self._tokens, self._burst) if self._limit else 0.0
            self._updated = time.monotonic()

    @property
    def limit_kbps(self) -> int:
        with self._lock:
            return int(self._limit / 1024)

    def enabled(self) -> bool:
        with self._lock:
            return self._limit > 0

    def consume(self, amount: int, *, cancel_event=None) -> None:
        """按写入字节数扣令牌；不足时睡到够为止。amount <= 0 时直接返回。"""
        amount = int(amount or 0)
        if amount <= 0:
            return
        while True:
            with self._lock:
                if self._limit <= 0:
                    return
                now = time.monotonic()
                elapsed = now - self._updated
                self._updated = now
                self._tokens = min(self._burst, self._tokens + elapsed * self._limit)
                if self._tokens >= amount:
                    self._tokens -= amount
                    return
                missing = amount - self._tokens
                wait = missing / self._limit
            # 睡在锁外：其它线程可以继续扣自己的令牌
            if cancel_event is not None:
                if cancel_event.wait(min(wait, 0.25)):
                    raise SpeedLimitCancelled()
            else:
                time.sleep(min(wait, 0.25))


class SpeedLimitCancelled(Exception):
    """限速等待期间被取消：由调用方转成下载取消。"""


def apply_limiter(limiter: Optional[SpeedLimiter], amount: int, cancel_event=None) -> None:
    """给下载循环用的薄封装：没有 limiter 或未启用时零开销。"""
    if limiter is None:
        return
    try:
        limiter.consume(amount, cancel_event=cancel_event)
    except SpeedLimitCancelled as exc:
        from .errors import DownloadCancelledError
        raise DownloadCancelledError("下载取消") from exc
