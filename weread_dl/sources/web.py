# -*- coding: utf-8 -*-
"""外部公开页面（豆瓣等）请求与 HTML 文本提取。"""

from __future__ import annotations

import html
import re
import socket
import urllib.parse
import urllib.request
from typing import Optional

from ..config import NETWORK_MAX_ATTEMPTS, RETRYABLE_HTTP_CODES, UA
from ..control import _check_gui_cancel, interruptible_sleep
from ..errors import NetworkError
from ..netutil import _retry_delay, throttle

class DoubanBlockedError(NetworkError):
    category = "豆瓣要求验证"


_BLOCK_HOSTS = ("sec.douban.com", "accounts.douban.com")
_BLOCK_MARKERS = ("检测到有异常请求", "sec.douban.com", "异常请求", "请输入验证码")


def _check_douban_block(url: str, final_url: str, data: bytes) -> None:
    """豆瓣反爬：跳转到 sec/accounts 页面或返回“异常请求”页时，明确报错（以前会被当成“这一页没有书”而悄悄停止）。"""
    host = (urllib.parse.urlsplit(final_url or "").hostname or "").lower()
    if host in _BLOCK_HOSTS:
        raise DoubanBlockedError("豆瓣要求登录或人机验证（跳转到 %s）。请在浏览器打开豆瓣完成验证，稍等几分钟后再试。" % host)
    if "douban.com" in (urllib.parse.urlsplit(url).hostname or "") and len(data) < 60000:
        head = data[:60000].decode("utf-8", "ignore")
        if any(m in head for m in _BLOCK_MARKERS) and "subject" not in head[:2000]:
            raise DoubanBlockedError("豆瓣返回“异常请求”验证页，可能访问过快。请在浏览器打开豆瓣完成验证，稍等几分钟后再试。")


def _strip_html_text(fragment: str) -> str:
    fragment = re.sub(r"(?is)<script\b.*?</script>|<style\b.*?</style>", " ", str(fragment or ""))
    fragment = re.sub(r"(?s)<[^>]+>", " ", fragment)
    fragment = html.unescape(fragment)
    fragment = re.sub(r"[\t\r\n\xa0]+", " ", fragment)
    return re.sub(r"\s+", " ", fragment).strip()


def _external_request(url: str, *, referer: str = "", accept: str = "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8", max_bytes: int = 20 * 1024 * 1024) -> bytes:
    """豆瓣等外部公开页面的 GET 请求，不携带微信读书 Cookie/Origin。"""
    headers = {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Cache-Control": "no-cache",
    }
    if referer:
        headers["Referer"] = referer
    last_exc: Optional[BaseException] = None
    for attempt in range(1, NETWORK_MAX_ATTEMPTS + 1):
        _check_gui_cancel()
        throttle(url)
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise NetworkError("外部页面响应超过大小上限：%s" % url)
                _check_douban_block(url, resp.geturl(), data)
                return data
        except urllib.error.HTTPError as exc:
            last_exc = exc
            retryable = exc.code in RETRYABLE_HTTP_CODES or 500 <= int(exc.code) <= 599
            if exc.code in (403, 418):
                # v4.20：被拒绝时不再重试（重试只会让限制更久）
                raise DoubanBlockedError("豆瓣拒绝访问（HTTP %d），可能触发了访问频率限制。"
                                         "请稍等几分钟，或在浏览器打开豆瓣完成验证后再试：%s" % (exc.code, url)) from exc
            if not retryable or attempt >= NETWORK_MAX_ATTEMPTS:
                raise NetworkError("外部页面 HTTP %d：%s" % (exc.code, url)) from exc
            wait_s = _retry_delay(attempt, exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None)
            interruptible_sleep(wait_s)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            last_exc = exc
            if attempt >= NETWORK_MAX_ATTEMPTS:
                raise NetworkError("外部页面网络请求连续失败：%s" % getattr(exc, "reason", exc)) from exc
            wait_s = _retry_delay(attempt)
            interruptible_sleep(wait_s)
    raise NetworkError("外部页面请求失败：%s" % (last_exc or url))
