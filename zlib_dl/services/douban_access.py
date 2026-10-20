"""豆瓣通行 Cookie 的内存缓存、并发恢复与重试冷却。"""
from __future__ import annotations

import re
import threading
import time
from urllib.parse import urlsplit

from .douban_browser import BrowserPassError, ChromePasser, checked_url, is_douban_image

COOKIE_TTL = 90.0
_COOKIE_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _clean_cookies(cookies, now):
    result = []
    for entry in cookies:
        if not isinstance(entry, dict):
            continue
        name, value = str(entry.get('name') or ''), str(entry.get('value') or '')
        domain = str(entry.get('domain') or '').lstrip('.').lower()
        if (not _COOKIE_NAME.fullmatch(name) or not value or not value.isascii()
                or any(ord(c) < 32 or ord(c) == 127 or c in ';\r\n' for c in value)
                or not (domain == 'douban.com' or domain.endswith('.douban.com'))):
            continue
        try:
            expiry = float(entry.get('expires') or -1)
        except (TypeError, ValueError):
            continue
        if 0 < expiry <= now:
            continue
        result.append({'name':name, 'value':value, 'domain':domain,
                       'path':str(entry.get('path') or '/'), 'expires':expiry})
    if not any(row['name'] == 'dbsawcv1' for row in result):
        raise BrowserPassError('浏览器未返回有效的豆瓣通行 Cookie')
    return tuple(result)


class _ActiveCancel:
    def __init__(self,event,enabled):
        self.event,self.enabled = event,enabled

    def is_set(self):
        return self.event.is_set() or not self.enabled()

    def wait(self,seconds):
        deadline=time.monotonic()+max(0,seconds)
        while not self.is_set():
            remaining=deadline-time.monotonic()
            if remaining<=0:return False
            self.event.wait(min(.1,remaining))
        return True


class DoubanRecovery:
    """同一应用共用一个恢复器；Cookie 不落盘，不进入日志、导出或备份。"""
    def __init__(self, *, passer=None, ttl=COOKIE_TTL, clock=time.monotonic, wall_clock=time.time, enabled=None):
        self.passer = passer or ChromePasser()
        self.ttl = max(1.0, min(COOKIE_TTL, float(ttl)))
        self.clock, self.wall_clock = clock, wall_clock
        self.cancel = threading.Event()
        self._active = _ActiveCancel(self.cancel,enabled or (lambda:True))
        self._state = threading.RLock()
        self._single = threading.Lock()
        self._cookies = ()
        self._expires_at = 0.0
        self._proxy = ''
        self._attempt_proxy = None
        self._retry_at = 0.0

    def _header(self, url, proxy):
        if self.cancel.is_set() or self.clock() >= self._expires_at or proxy != self._proxy:
            self._cookies = ()
            self._expires_at = 0.0
            return ''
        parsed = urlsplit(url)
        host, path = parsed.hostname or '', parsed.path or '/'
        image = is_douban_image(url)
        values = []
        for row in self._cookies:
            if row['expires'] > 0 and row['expires'] <= self.wall_clock():
                continue
            if image:
                # 图床只共享通行所需的两个匿名 Cookie。
                applicable = row['name'] in ('bid', 'dbsawcv1')
            else:
                domain, cookie_path = row['domain'], row['path']
                applicable = ((host == domain or host.endswith('.'+domain)) and
                    (path == cookie_path or path.startswith(cookie_path.rstrip('/')+'/')))
            if applicable:
                values.append(row['name']+'='+row['value'])
        return '; '.join(values) if any(value.startswith('dbsawcv1=') for value in values) else ''

    def header(self, url, proxy=''):
        checked_url(url, images=is_douban_image(url))
        with self._state:
            return self._header(url, str(proxy or ''))

    def recover(self, url, *, referer, user_agent, proxy='', rejected_cookie=''):
        checked_url(url, images=is_douban_image(url))
        checked_url(referer)
        proxy = str(proxy or '')
        with self._single:
            if self._active.is_set():
                raise BrowserPassError('豆瓣浏览器恢复已取消')
            with self._state:
                latest = self._header(url, proxy)
                if latest and latest != rejected_cookie:
                    return latest
                if self._attempt_proxy == proxy and self.clock() < self._retry_at:
                    raise BrowserPassError('豆瓣浏览器恢复正在冷却，稍后按原退避策略重试')
                self._cookies = ()
                self._attempt_proxy = proxy
                self._retry_at = self.clock()+self.ttl
            cookies = self.passer(url, referer=referer, user_agent=user_agent, proxy=proxy, cancel=self._active)
            clean = _clean_cookies(cookies, self.wall_clock())
            with self._state:
                if self._active.is_set():
                    raise BrowserPassError('豆瓣浏览器恢复已取消')
                self._cookies, self._proxy = clean, proxy
                pass_expiry = min((row['expires']-self.wall_clock() for row in clean
                                   if row['name']=='dbsawcv1' and row['expires']>0),default=self.ttl)
                self._expires_at = self.clock()+min(self.ttl,max(0,pass_expiry))
                self._retry_at = self._expires_at
                header = self._header(url, proxy)
                if not header or not any(part.startswith('dbsawcv1=') for part in header.split('; ')):
                    self._cookies = ()
                    raise BrowserPassError('通行 Cookie 不适用于当前豆瓣资源')
                return header

    def close(self):
        self.cancel.set()
        with self._state:
            self._cookies = ()
            self._expires_at = 0.0
        close = getattr(self.passer, 'close', None)
        if close:
            close()
