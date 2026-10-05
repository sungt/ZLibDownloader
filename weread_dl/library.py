# -*- coding: utf-8 -*-
"""已下载书库（v4.22）：每本下载成功的书都记入本机数据库，再次下载时提示。

数据库是用户配置目录里的 SQLite 文件 downloaded_books.db（和 settings.json 同目录），
不随“清空历史 / 清空队列”删除，也不设条数上限。GUI 与命令行共用。

  books  每本书一行：bookId（主键）、书名、作者、首次/最近下载时间、下载次数、
         最近一次的输出格式、全部成品路径（JSON）、输出目录、来源
  meta   键值表（记录是否已从旧版下载历史导入等）

每次操作单独开连接，可以在下载线程里直接调用。数据库损坏或无法写入时只记日志、不影响下载。
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, List, Optional

DB_FILENAME = "downloaded_books.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    book_id     TEXT PRIMARY KEY,
    title       TEXT NOT NULL DEFAULT '',
    author      TEXT NOT NULL DEFAULT '',
    first_time  INTEGER NOT NULL DEFAULT 0,
    last_time   INTEGER NOT NULL DEFAULT 0,
    count       INTEGER NOT NULL DEFAULT 0,
    presets     TEXT NOT NULL DEFAULT '',
    epub_paths  TEXT NOT NULL DEFAULT '[]',
    out_dir     TEXT NOT NULL DEFAULT '',
    source      TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""

_FIELDS = ("book_id", "title", "author", "first_time", "last_time", "count",
           "presets", "epub_paths", "out_dir", "source")


def default_library_path() -> str:
    from .storage import _settings_file_path
    return os.path.join(os.path.dirname(_settings_file_path()), DB_FILENAME)


def format_time(ts: Any) -> str:
    try:
        ts = int(ts or 0)
    except (TypeError, ValueError):
        ts = 0
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts > 0 else "—"


class DownloadedLibrary:
    """已下载书库。所有方法线程安全；出错时抛 sqlite3.Error，调用方自行决定是否忽略。"""

    def __init__(self, path: Optional[str] = None) -> None:
        self.path = path or default_library_path()
        self._lock = threading.RLock()
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self._connect() as con:
            con.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        return con

    @staticmethod
    def _row(row: sqlite3.Row) -> Dict[str, Any]:
        out = {k: row[k] for k in _FIELDS}
        try:
            paths = json.loads(out.get("epub_paths") or "[]")
        except ValueError:
            paths = []
        out["epub_paths"] = [str(p) for p in paths if p] if isinstance(paths, list) else []
        return out

    # ── 写入 ──
    def record(self, book_id: str, title: str = "", author: str = "", presets: str = "",
               epub_paths: Iterable[str] = (), out_dir: str = "", source: str = "",
               when: Optional[int] = None) -> Dict[str, Any]:
        """记一次成功下载：新书插入，旧书次数 +1 并更新书名/格式/路径（空值不覆盖旧值）。"""
        bid = str(book_id or "").strip()
        if not bid:
            raise ValueError("book_id 为空")
        now = int(when if when is not None else time.time())
        paths = [str(p) for p in (epub_paths or []) if p]
        with self._lock, self._connect() as con:
            old = con.execute("SELECT * FROM books WHERE book_id=?", (bid,)).fetchone()
            if old is None:
                con.execute(
                    "INSERT INTO books (book_id,title,author,first_time,last_time,count,presets,"
                    "epub_paths,out_dir,source) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (bid, title or "", author or "", now, now, 1, presets or "",
                     json.dumps(paths, ensure_ascii=False), out_dir or "", source or ""))
            else:
                prev = self._row(old)
                con.execute(
                    "UPDATE books SET title=?,author=?,last_time=?,count=count+1,presets=?,"
                    "epub_paths=?,out_dir=?,source=? WHERE book_id=?",
                    (title or prev["title"], author or prev["author"], max(now, int(prev["last_time"] or 0)),
                     presets or prev["presets"],
                     json.dumps(paths or prev["epub_paths"], ensure_ascii=False),
                     out_dir or prev["out_dir"], source or prev["source"], bid))
            row = con.execute("SELECT * FROM books WHERE book_id=?", (bid,)).fetchone()
        return self._row(row)

    def remove(self, book_ids: Iterable[str]) -> int:
        ids = [str(x) for x in book_ids if str(x or "").strip()]
        if not ids:
            return 0
        with self._lock, self._connect() as con:
            cur = con.executemany("DELETE FROM books WHERE book_id=?", [(x,) for x in ids])
            return cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0

    # ── 查询 ──
    def get(self, book_id: str) -> Optional[Dict[str, Any]]:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT * FROM books WHERE book_id=?", (str(book_id),)).fetchone()
        return self._row(row) if row else None

    def lookup(self, book_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """批量查询：返回其中已下载过的 {bookId: 记录}。"""
        ids = list(dict.fromkeys(str(x) for x in book_ids if str(x or "").strip()))
        out: Dict[str, Dict[str, Any]] = {}
        with self._lock, self._connect() as con:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                q = "SELECT * FROM books WHERE book_id IN (%s)" % ",".join("?" * len(chunk))
                for row in con.execute(q, chunk):
                    out[row["book_id"]] = self._row(row)
        return out

    def ids(self) -> set:
        with self._lock, self._connect() as con:
            return {r[0] for r in con.execute("SELECT book_id FROM books")}

    def count(self) -> int:
        with self._lock, self._connect() as con:
            return int(con.execute("SELECT COUNT(*) FROM books").fetchone()[0])

    def search(self, text: str = "", limit: int = 0) -> List[Dict[str, Any]]:
        """按书名/作者/bookId 模糊搜索，最近下载的在前。"""
        sql = "SELECT * FROM books"
        args: List[Any] = []
        text = str(text or "").strip()
        if text:
            like = "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            sql += " WHERE title LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' OR book_id LIKE ? ESCAPE '\\'"
            args = [like, like, like]
        sql += " ORDER BY last_time DESC, book_id"
        if limit and limit > 0:
            sql += " LIMIT %d" % int(limit)
        with self._lock, self._connect() as con:
            return [self._row(r) for r in con.execute(sql, args)]

    # ── 元数据 / 迁移 ──
    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock, self._connect() as con:
            row = con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return str(row[0]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock, self._connect() as con:
            con.execute("INSERT OR REPLACE INTO meta (key,value) VALUES (?,?)", (key, str(value)))

    def import_legacy(self, history_items: Iterable[Dict[str, Any]],
                      queue_items: Iterable[Dict[str, Any]] = ()) -> int:
        """首次启用时，把旧版“下载历史”里成功的记录和队列里“已完成”的书导入书库（只做一次）。"""
        if self.get_meta("legacy_imported"):
            return 0
        found: Dict[str, Dict[str, Any]] = {}
        for h in history_items or []:
            if not isinstance(h, dict):
                continue
            ok = str(h.get("status") or "") in ("completed", "成功", "success") or h.get("code") in (0, "0")
            bid = str(h.get("book_id") or "").strip()
            if not ok or not bid.isdigit():
                continue
            cur = found.setdefault(bid, {"title": "", "times": []})
            cur["title"] = str(h.get("title") or "") or cur["title"]
            cur["times"].append(int(h.get("time") or 0))
        for q in queue_items or []:
            if not isinstance(q, dict) or q.get("status") != "completed":
                continue
            bid = str(q.get("book_id") or "").strip()
            if not bid.isdigit():
                continue
            cur = found.setdefault(bid, {"title": "", "times": []})
            cur["title"] = cur["title"] or str(q.get("title") or "")
            t = int(q.get("finished_at") or q.get("updated_at") or 0)
            if t and not cur["times"]:
                cur["times"].append(t)
        added = 0
        existing = self.lookup(found.keys())
        with self._lock, self._connect() as con:
            for bid, info in found.items():
                if bid in existing:
                    continue
                times = sorted(t for t in info["times"] if t > 0) or [0]
                con.execute(
                    "INSERT INTO books (book_id,title,author,first_time,last_time,count,presets,"
                    "epub_paths,out_dir,source) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (bid, info["title"], "", times[0], times[-1], max(1, len(info["times"])),
                     "", "[]", "", "旧版下载历史"))
                added += 1
            con.execute("INSERT OR REPLACE INTO meta (key,value) VALUES ('legacy_imported',?)",
                        (str(int(time.time())),))
        return added


def describe(rec: Dict[str, Any]) -> str:
    """提示用的一行：《书名》 · 已下载 2 次，最近 2026-10-04 21:30（多看+Kindle）"""
    from .presets import presets_label
    title = rec.get("title") or rec.get("book_id") or ""
    fmt = presets_label(rec.get("presets") or "") if rec.get("presets") else ""
    return "《%s》 · 已下载 %d 次，最近 %s%s" % (
        title, int(rec.get("count") or 1), format_time(rec.get("last_time")),
        "（%s）" % fmt if fmt else "")
