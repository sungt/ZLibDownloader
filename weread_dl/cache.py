# -*- coding: utf-8 -*-
"""本地查询缓存（sqlite3，标准库）。

目前缓存微信读书搜索结果：豆瓣书单匹配时同一关键词常被重复搜索（重新匹配、换策略、
更新已保存结果），缓存后既快又减少请求量。只缓存非空结果；默认 3 天过期。
任何缓存故障都只降级为“不缓存”，不影响主流程。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, List, Optional

SEARCH_CACHE_TTL = 3 * 24 * 3600
_SCHEMA_VERSION = "v2"   # v4.20：候选增加 translator 字段


class SearchCache:
    def __init__(self, path: str, ttl: float = SEARCH_CACHE_TTL) -> None:
        self.path = path
        self.ttl = float(ttl)
        self._lock = threading.Lock()
        self._ready = False

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=5)
        if not self._ready:
            os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
            conn.execute("CREATE TABLE IF NOT EXISTS search ("
                         "key TEXT PRIMARY KEY, lim INTEGER NOT NULL, ts REAL NOT NULL, rows TEXT NOT NULL)")
            self._ready = True
        return conn

    @staticmethod
    def _key(keyword: str) -> str:
        return "%s|%s" % (_SCHEMA_VERSION, str(keyword or "").strip())

    def get(self, keyword: str, limit: int) -> Optional[List[Any]]:
        """命中且未过期、且当时请求的条数不少于 limit 时返回结果，否则 None。"""
        try:
            with self._lock:
                os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                conn = self._connect()
                try:
                    row = conn.execute("SELECT lim, ts, rows FROM search WHERE key=?",
                                       (self._key(keyword),)).fetchone()
                finally:
                    conn.close()
            if not row:
                return None
            lim, ts, rows = row
            if time.time() - float(ts) > self.ttl or int(lim) < int(limit):
                return None
            data = json.loads(rows)
            return data[:max(1, int(limit))] if isinstance(data, list) else None
        except sqlite3.DatabaseError:
            self._recover()
            return None
        except Exception:
            return None

    def put(self, keyword: str, limit: int, rows: List[Any]) -> None:
        if not rows:
            return
        try:
            with self._lock:
                os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                conn = self._connect()
                try:
                    conn.execute("INSERT OR REPLACE INTO search(key, lim, ts, rows) VALUES (?,?,?,?)",
                                 (self._key(keyword), int(limit), time.time(),
                                  json.dumps(rows, ensure_ascii=False)))
                    conn.execute("DELETE FROM search WHERE ts < ?", (time.time() - self.ttl,))
                    conn.commit()
                finally:
                    conn.close()
        except sqlite3.DatabaseError:
            self._recover()
        except Exception:
            pass

    def _recover(self) -> None:
        """缓存库损坏或被删时：重建（只是缓存，丢了无妨），以前会整个会话都静默失效。"""
        with self._lock:
            self._ready = False
            try:
                conn = sqlite3.connect(self.path, timeout=5)
                try:
                    conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
                    return                      # 库本身没坏（多半是表被删），下次 _connect 会重建表
                finally:
                    conn.close()
            except sqlite3.DatabaseError:
                pass
            try:
                os.replace(self.path, self.path + ".corrupt")
            except OSError:
                try:
                    os.remove(self.path)
                except OSError:
                    pass

    def clear(self) -> None:
        try:
            with self._lock:
                conn = self._connect()
                try:
                    conn.execute("DELETE FROM search")
                    conn.commit()
                finally:
                    conn.close()
        except Exception:
            pass


_DEFAULT: Optional[SearchCache] = None
_DEFAULT_LOCK = threading.Lock()


def search_cache() -> SearchCache:
    """默认缓存，位于用户配置目录（与 settings.json 同目录）的 cache.sqlite3。"""
    global _DEFAULT
    from .storage import _settings_file_path
    path = os.path.join(os.path.dirname(_settings_file_path()), "cache.sqlite3")
    with _DEFAULT_LOCK:
        if _DEFAULT is None or _DEFAULT.path != path:
            _DEFAULT = SearchCache(path)
        return _DEFAULT
