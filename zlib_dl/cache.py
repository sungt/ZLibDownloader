# -*- coding: utf-8 -*-
"""缓存：搜索结果短时缓存（SQLite）、封面本地缓存。

- 搜索结果：默认 5 分钟（设置可调），强制刷新绕过；
- 今日新书：缓存键是本地日期，当天有效；
- 封面：按 URL 的 sha1 存 cache/covers/，避免重复下载。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import requests

from .logs import log

_SEARCH_SCHEMA = 1


class SearchCache:
    """SQLite 键值缓存：value 为 JSON。"""

    def __init__(self, path: str, *, ttl_seconds: int = 300, max_entries: int = 500) -> None:
        self.path = path
        self.default_ttl = max(0, int(ttl_seconds))
        self.max_entries = max(10, int(max_entries))
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=15)
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, created_at REAL)")
            self._conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
            self._conn.execute("INSERT OR REPLACE INTO meta(key,value) VALUES('schema_version',?)",
                               (str(_SEARCH_SCHEMA),))
            self._conn.commit()

    def get(self, key: str, *, ttl_seconds: Optional[int] = None) -> Optional[Dict[str, Any]]:
        ttl = self.default_ttl if ttl_seconds is None else ttl_seconds
        if ttl <= 0:
            return None
        with self._lock:
            row = self._conn.execute("SELECT value, created_at FROM cache WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        if time.time() - float(row[1]) > ttl:
            return None
        try:
            payload = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None

    def put(self, key: str, payload: Dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO cache(key,value,created_at) VALUES(?,?,?)",
                               (key, json.dumps(payload, ensure_ascii=False), time.time()))
            self._conn.commit()
            count = int(self._conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0])
            if count > self.max_entries:
                self._conn.execute(
                    "DELETE FROM cache WHERE key IN (SELECT key FROM cache ORDER BY created_at ASC LIMIT ?)",
                    (count - self.max_entries,))
                self._conn.commit()

    def iter_books(self):
        """遍历缓存中所有书目字典（用于回补年份等元数据）；损坏条目跳过。"""
        with self._lock:
            values = [row[0] for row in self._conn.execute("SELECT value FROM cache")]
        for value in values:
            try:
                payload = json.loads(value)
            except (TypeError, ValueError):
                continue
            for book in (payload.get("books") or []) if isinstance(payload, dict) else []:
                if isinstance(book, dict):
                    yield book

    def entries(self, kind_prefix: str = ""):
        """遍历缓存条目：(键字典, 写入时间, 内容字典)，按写入时间先后；损坏条目跳过。"""
        with self._lock:
            rows = self._conn.execute("SELECT key, created_at, value FROM cache ORDER BY created_at").fetchall()
        for key, created_at, value in rows:
            try:
                parts, payload = json.loads(key), json.loads(value)
            except (TypeError, ValueError):
                continue
            if not isinstance(parts, dict) or not isinstance(payload, dict):
                continue
            if kind_prefix and not str(parts.get("kind", "")).startswith(kind_prefix):
                continue
            yield parts, float(created_at or 0), payload

    def clear(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM cache")
            self._conn.commit()

    def stats(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM cache").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass


def search_cache_key(**parts) -> str:
    clean = {k: v for k, v in sorted(parts.items()) if v not in (None, "", [], (), 0, False)}
    return json.dumps(clean, ensure_ascii=False, sort_keys=True)


class CoverCache:
    """封面磁盘缓存：返回可直接给 Tk PhotoImage 的本地文件路径。"""

    def __init__(self, directory: str, *, session=None, user_agent: str = "") -> None:
        self.directory = directory
        os.makedirs(directory, exist_ok=True)
        self._session = session
        self.user_agent = user_agent
        self._memory: Dict[str, str] = {}
        self._failed: Dict[str, float] = {}
        self._guard = threading.RLock()
        self.max_bytes = 100 * 1024 * 1024
        self.max_age = 30 * 86400
        self.proxy = ''
        self.douban_fetcher = None
        self._last_trim = 0.0
        self._direct_until = 0.0      # 代理连不上时，在此时刻前封面直接直连，不再每张都先试一次代理
        self._direct_session = None

    # 代理本身连不上（端口没人监听、代理软件换了端口等）后，改为直连的持续时间
    DIRECT_FALLBACK_SECONDS = 600.0

    def _direct(self):
        """不走任何代理（含环境变量与 Windows 系统代理）的独立会话，按需创建并复用连接。"""
        if self._direct_session is None:
            session = requests.Session()
            session.trust_env = False
            self._direct_session = session
        return self._direct_session

    def _fetch(self, url, kwargs):
        """下载封面：优先按设置走代理；代理本身连不上时改为直连重试。

        以前封面与网站接口各自建连：接口能用，封面却因为过期的代理端口（如系统代理残留的
        127.0.0.1:10815）每张都报“无法连接代理”，列表里只剩占位图。
        """
        if time.time() < self._direct_until:
            return self._direct().get(url, **kwargs)
        session = self._session or requests
        request = dict(kwargs)
        if self.proxy:
            request['proxies'] = {'http': self.proxy, 'https': self.proxy}
        try:
            return session.get(url, **request)
        except requests.exceptions.ProxyError as exc:
            if time.time() >= self._direct_until:
                log.info("封面下载：代理连不上（%s），%d 分钟内改为直连", str(exc)[:160],
                         int(self.DIRECT_FALLBACK_SECONDS // 60))
            self._direct_until = time.time() + self.DIRECT_FALLBACK_SECONDS
            return self._direct().get(url, **kwargs)

    # 未完成下载的 .part 最长保留时间；封面下载失败后不应永久占位。
    PART_TTL = 3600.0
    # 两次全目录清理之间的最小间隔：避免每下载一张封面就扫描整个缓存目录。
    TRIM_INTERVAL = 120.0

    def configure_limits(self, megabytes, days):
        self.max_bytes = max(20, int(megabytes)) * 1024 * 1024
        self.max_age = max(1, int(days)) * 86400
        self.trim()

    def _trim_if_due(self):
        """按间隔限制全目录清理频率；容量/过期仍会由定期 trim 处理。"""
        now = time.time()
        if now - self._last_trim < self.TRIM_INTERVAL:
            return
        self._last_trim = now
        self.trim()

    def trim(self):
        files, now = [], time.time()
        self._last_trim = now
        for name in os.listdir(self.directory):
            path = os.path.join(self.directory, name)
            if not os.path.isfile(path):
                continue
            try:
                stat = os.stat(path)
                if name.endswith('.part'):
                    if now - stat.st_mtime > self.PART_TTL:
                        os.remove(path)
                    continue
                if now - stat.st_mtime > self.max_age:
                    os.remove(path)
                else:
                    files.append((stat.st_mtime, stat.st_size, path))
            except OSError:
                pass
        total = sum(size for _, size, _ in files)
        for _, size, path in sorted(files):
            if total <= self.max_bytes:
                break
            try:
                os.remove(path)
                total -= size
            except OSError:
                pass
        with self._guard:
            self._memory = dict(list(self._memory.items())[-512:])
            self._failed = {url: stamp for url, stamp in list(self._failed.items())[-512:] if now - stamp < 300}
        return total

    def _path_for(self, url: str, extension: str) -> str:
        digest = hashlib.sha1(url.encode("utf-8")).hexdigest()
        return os.path.join(self.directory, "%s%s" % (digest, extension))

    def get(self, url: str, *, allow_download: bool = True) -> Optional[str]:
        from .client import _transfer_lock
        with _transfer_lock(self._path_for(url or '', '.lock'), None):
            return self._get(url, allow_download=allow_download)

    def _get(self, url: str, *, allow_download: bool = True) -> Optional[str]:
        url = (url or "").strip()
        if not url:
            return None
        cached = self._memory.get(url)
        if cached and os.path.exists(cached):
            os.utime(cached, None)
            return cached
        # 失败冷却，避免每行都重试
        failed_at = self._failed.get(url)
        if failed_at and time.time() - failed_at < 300:
            return None
        extension = os.path.splitext(urlparse(url).path)[1].lower()
        if extension not in (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp"):
            extension = ".jpg"
        path = self._path_for(url, extension)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            with self._guard:
                self._memory[url] = path
                self._memory = dict(list(self._memory.items())[-512:])
            os.utime(path, None)
            return path
        if not allow_download:
            return None
        if self._download(url, path):
            self._memory[url] = path
            self._trim_if_due()
            return path
        with self._guard:
            self._failed[url] = time.time()
            self._failed = dict(list(self._failed.items())[-512:])
        return None

    def _download(self, url: str, path: str) -> bool:
        from .services.douban import DoubanError
        from .services.douban_browser import is_douban_image
        headers = {"User-Agent": self.user_agent} if self.user_agent else None
        tmp = path + ".part"
        response = None
        try:
            try:
                kwargs = dict(headers=headers, timeout=(5, 20), stream=True)
                response = (self.douban_fetcher(url) if self.douban_fetcher is not None and is_douban_image(url)
                            else self._fetch(url, kwargs))
            except (requests.RequestException, DoubanError) as exc:
                log.debug("封面下载失败（%s）：%s", url, exc)
                return False
            if response.status_code != 200:
                return False
            content_type = (response.headers.get("Content-Type") or "").lower()
            if content_type and not content_type.startswith("image/"):
                return False
            total = 0
            with open(tmp, "wb") as handle:
                for chunk in response.iter_content(16 * 1024):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > 8 * 1024 * 1024:  # 封面不可能这么大
                        return False
                    handle.write(chunk)
            if total < 64:
                return False
            os.replace(tmp, path)
            return True
        except (OSError, requests.RequestException) as exc:
            log.debug("封面保存失败（%s）：%s", url, exc)
            return False
        finally:
            if response is not None:
                response.close()
            # 成功时 os.replace 已移走临时文件；失败路径一律清理，不留 .part 垃圾。
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass

    def clear(self) -> int:
        removed = 0
        try:
            for name in os.listdir(self.directory):
                path = os.path.join(self.directory, name)
                if os.path.isfile(path):
                    try:
                        os.remove(path)
                        removed += 1
                    except OSError:
                        pass
        except OSError:
            pass
        self._memory.clear()
        return removed
