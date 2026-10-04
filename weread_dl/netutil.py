# -*- coding: utf-8 -*-
"""网络辅助：重试退避与按域名的全局限速。"""

from __future__ import annotations

import random
import threading
import time
import urllib.parse
from typing import Dict, Optional

from .config import NETWORK_BACKOFF_BASE
from .control import check_cancel


def _retry_delay(attempt: int, retry_after: Optional[str] = None) -> float:
    """指数退避 + 少量抖动；Retry-After 合法时优先采用。"""
    if retry_after:
        try:
            value = float(str(retry_after).strip())
            if 0 <= value <= 120:
                return value
        except (TypeError, ValueError):
            pass
    return min(20.0, NETWORK_BACKOFF_BASE * (2 ** max(0, attempt - 1))) + random.uniform(0.05, 0.35)


class RateLimiter:
    """两次请求“开始时刻”之间至少间隔 min_interval 秒；跨线程共享。

    下载线程、豆瓣匹配、书名解析等同时访问同一站点时，合计频率也受控。
    等待期间可被停止/跳过打断。
    """

    def __init__(self, min_interval: float) -> None:
        self.min_interval = max(0.0, float(min_interval))
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> float:
        if self.min_interval <= 0:
            return 0.0
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next)
            self._next = start + self.min_interval
        delay = start - now
        while True:
            left = start - time.monotonic()
            if left <= 0:
                return delay
            check_cancel()
            time.sleep(min(0.1, left))


# 每个站点的最小请求间隔（秒）。正文分片之间另有 --sleep 间隔，这里只限制突发。
HOST_MIN_INTERVAL: Dict[str, float] = {
    "weread.qq.com": 0.15,
    "douban.com": 0.5,
    "doubanio.com": 0.2,
}
_LIMITERS: Dict[str, RateLimiter] = {}
_LIMITERS_LOCK = threading.Lock()


def limiter_for(url: str) -> Optional[RateLimiter]:
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    for suffix, interval in HOST_MIN_INTERVAL.items():
        if host == suffix or host.endswith("." + suffix):
            with _LIMITERS_LOCK:
                lim = _LIMITERS.get(suffix)
                if lim is None or lim.min_interval != interval:
                    lim = _LIMITERS[suffix] = RateLimiter(interval)
            return lim
    return None


def throttle(url: str) -> float:
    """按 URL 所属站点限速；返回实际等待秒数。"""
    lim = limiter_for(url)
    return lim.wait() if lim else 0.0
