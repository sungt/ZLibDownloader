# -*- coding: utf-8 -*-
"""SQLite 数据库：本地已下载书库、下载历史、任务队列持久化。

- downloads：每本书每个格式一条（重复下载检测的依据）
- history：每次成功下载一条（可重下，历史只增不改）
- tasks：队列任务的完整载荷（JSON）+ 关键列，用于重启恢复
- WAL + 版本号迁移；连接用 RLock 串行化（GUI 会从多个线程调用）
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from .logs import log
from .models import HistoryEntry

SCHEMA_VERSION = 3


def _like(text: str) -> str:
    """把用户输入当作字面文字参与 LIKE：转义 % _ 和转义符本身。"""
    text = str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + text + "%"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class DatabaseManager:
    def __init__(self, path: str) -> None:
        self.path = path
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        try:
            with self._lock:
                exists = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
                version = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if exists else None
                if version and int(version[0]) > SCHEMA_VERSION:
                    raise ValueError('数据库由较新版本创建，请使用新版程序；原数据未修改')
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA foreign_keys=ON")
            self._migrate()
        except Exception:
            self._conn.close()
            raise

    def _migrate(self) -> None:
        with self._lock:
            existing_meta = self._conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
            version_row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if existing_meta else None
            previous = int(version_row[0]) if version_row else 0
            if previous > SCHEMA_VERSION:
                self._conn.close()
                raise ValueError("数据库由较新版本创建，请使用新版程序；原数据未修改")
            if previous and previous < SCHEMA_VERSION:
                backup_path = self.path + ".before-schema-%d-%s.bak" % (previous, time.strftime("%Y%m%d-%H%M%S"))
                target = sqlite3.connect(backup_path)
                try:
                    self._conn.backup(target)
                finally:
                    target.close()
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE TABLE IF NOT EXISTS downloads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    book_id TEXT NOT NULL,
                    book_hash TEXT NOT NULL DEFAULT '',
                    extension TEXT NOT NULL DEFAULT '',
                    title TEXT DEFAULT '',
                    author TEXT DEFAULT '',
                    language TEXT DEFAULT '',
                    filesize INTEGER DEFAULT 0,
                    file_path TEXT DEFAULT '',
                    account_id TEXT DEFAULT '',
                    account_name TEXT DEFAULT '',
                    downloaded_at TEXT DEFAULT '',
                    UNIQUE(book_id, book_hash, extension)
                );
                CREATE TABLE IF NOT EXISTS history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    book_id TEXT DEFAULT '',
                    book_hash TEXT DEFAULT '',
                    extension TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    author TEXT DEFAULT '',
                    language TEXT DEFAULT '',
                    filesize INTEGER DEFAULT 0,
                    file_path TEXT DEFAULT '',
                    account_id TEXT DEFAULT '',
                    account_name TEXT DEFAULT '',
                    downloaded_at TEXT DEFAULT '',
                    event TEXT DEFAULT 'download'
                );
                CREATE INDEX IF NOT EXISTS idx_history_time ON history(downloaded_at);
                CREATE INDEX IF NOT EXISTS idx_history_title ON history(title);
                CREATE TABLE IF NOT EXISTS newbook_seen (
                    book_id TEXT PRIMARY KEY,
                    first_seen REAL NOT NULL,
                    not_before REAL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS newbook_observations (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    seen_at REAL NOT NULL,
                    languages TEXT DEFAULT '',
                    wanted TEXT DEFAULT '',
                    year_from INTEGER DEFAULT 0,
                    year_to INTEGER DEFAULT 0,
                    low_id INTEGER DEFAULT 0,
                    high_id INTEGER DEFAULT 0,
                    top INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_newbook_obs_range ON newbook_observations(low_id, high_id);
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    status TEXT DEFAULT '',
                    book_id TEXT DEFAULT '',
                    book_hash TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    payload TEXT NOT NULL,
                    updated_at TEXT DEFAULT ''
                );
                """
            )
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(history)")}
            if "task_id" not in columns:
                self._conn.execute("ALTER TABLE history ADD COLUMN task_id TEXT DEFAULT ''")
            self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_history_task ON history(task_id) WHERE task_id<>''")
            library_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(downloads)")}
            for column, sql_type in (("cover", "TEXT DEFAULT ''"), ("tags", "TEXT DEFAULT ''"),
                                     ("read_state", "TEXT DEFAULT '未读'"), ("favorite", "INTEGER DEFAULT 0"),
                                     ("year", "TEXT DEFAULT ''")):
                if column not in library_columns:
                    self._conn.execute("ALTER TABLE downloads ADD COLUMN %s %s" % (column, sql_type))
            # 出版年份（v1.3.1）：只新增可空列，不改 schema 版本，旧版程序仍可打开同一数据库
            if "year" not in {row[1] for row in self._conn.execute("PRAGMA table_info(history)")}:
                self._conn.execute("ALTER TABLE history ADD COLUMN year TEXT DEFAULT ''")
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                               (str(SCHEMA_VERSION),))
            self._conn.commit()

    # —— 最近收录：首次发现时间（v1.3.6，新表，不改 schema 版本）——

    def newbook_arrivals(self, ids) -> Dict[str, Tuple[float, float]]:
        """书目 ID → (首次发现时间, 确认此前尚未出现的最晚时间；0 表示无从判断)。没记录的不在结果里。"""
        ids = [str(i) for i in dict.fromkeys(ids) if i]
        found: Dict[str, Tuple[float, float]] = {}
        with self._lock:
            for start in range(0, len(ids), 500):
                chunk = ids[start:start + 500]
                rows = self._conn.execute("SELECT book_id, first_seen, not_before FROM newbook_seen WHERE book_id IN (%s)"
                                          % ",".join("?" * len(chunk)), chunk).fetchall()
                found.update({row[0]: (float(row[1]), float(row[2] or 0)) for row in rows})
        return found

    def newbook_observations_before(self, before: float, low: int) -> List[Dict[str, Any]]:
        """before 之前的历次列表观察中，可能涉及 ID ≥ low 的那些（覆盖范围在其上方的不相关）。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT seen_at, languages, wanted, year_from, year_to, low_id, high_id, top FROM newbook_observations "
                "WHERE seen_at < ? AND (high_id >= ? OR top = 1)", (before, low)).fetchall()
        return [{"seen_at": r[0], "languages": [x for x in (r[1] or "").split("|") if x], "wanted": r[2] or "",
                 "year_from": int(r[3] or 0), "year_to": int(r[4] or 0), "low": int(r[5]), "high": int(r[6]),
                 "top": bool(r[7])} for r in rows]

    def record_newbook_observation(self, *, seen_at: float, languages, wanted: str, year_from: int, year_to: int,
                                   low: int, high: int, top: bool, arrivals: Dict[str, Tuple[float, float]]) -> None:
        """写入一次列表观察及其中新出现书目的首次发现时间（已有记录不覆盖）。"""
        with self._lock, self._conn:
            self._conn.executemany("INSERT OR IGNORE INTO newbook_seen(book_id, first_seen, not_before) VALUES(?, ?, ?)",
                                   [(book_id, when, bound) for book_id, (when, bound) in arrivals.items()])
            if high:
                self._conn.execute(
                    "INSERT INTO newbook_observations(seen_at, languages, wanted, year_from, year_to, low_id, high_id, top) "
                    "VALUES(?, ?, ?, ?, ?, ?, ?, ?)",
                    (seen_at, "|".join(languages or []), wanted or "", int(year_from or 0), int(year_to or 0),
                     low, high, 1 if top else 0))
            # 只保留近 60 天的观察记录与首次发现时间，表不会无限增长
            horizon = seen_at - 60 * 86400
            self._conn.execute("DELETE FROM newbook_observations WHERE seen_at < ?", (horizon,))
            self._conn.execute("DELETE FROM newbook_seen WHERE first_seen < ?", (horizon,))

    def newbook_tracking_empty(self) -> bool:
        with self._lock:
            return self._conn.execute("SELECT 1 FROM newbook_seen LIMIT 1").fetchone() is None

    # —— 本地书库（重复下载检测）——

    def find_download(self, book_id: str, book_hash: str = "", extension: str = "", *,
                      exact: bool = False) -> Optional[Dict[str, Any]]:
        book_id, book_hash = str(book_id or ""), str(book_hash or "")
        extension = str(extension or "").strip().lstrip(".").lower()
        with self._lock:
            if extension:
                row = self._conn.execute(
                    "SELECT * FROM downloads WHERE book_id=? AND book_hash=? AND lower(extension)=?",
                    (book_id, book_hash, extension.lower())).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM downloads WHERE book_id=? AND book_hash=? ORDER BY id DESC LIMIT 1",
                    (book_id, book_hash)).fetchone()
            if row is None and book_hash and not exact:
                # 有的书换了 hash（重传），按 id 兜底
                row = self._conn.execute(
                    "SELECT * FROM downloads WHERE book_id=? ORDER BY id DESC LIMIT 1", (book_id,)).fetchone()
            return dict(row) if row else None

    def find_related_download(self, title: str, author: str) -> Optional[Dict[str, Any]]:
        """同书名同作者的其它版本，只用于界面提醒，不自动阻止下载。"""
        if not (title or "").strip() or not (author or "").strip():
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM downloads WHERE lower(trim(title))=lower(?) AND lower(trim(author))=lower(?) "
                "ORDER BY id DESC LIMIT 1", (title.strip(), author.strip())).fetchone()
        return dict(row) if row else None

    def record_download(self, *, book_id: str, book_hash: str, extension: str, title: str, author: str,
                        language: str = "", filesize: int = 0, file_path: str = "",
                        account_id: str = "", account_name: str = "", event: str = "download", task_id: str = "", cover: str = "",
                        year: str = "") -> None:
        stamp = _now()
        from .models import normalize_year
        year = normalize_year(year)
        with self._lock, self._conn:
            if not year:
                # 本次没带年份（如旧任务）时沿用书库里已知的年份，历史记录也不留空
                row = self._conn.execute(
                    "SELECT year FROM downloads WHERE book_id=? AND book_hash=? AND year<>'' LIMIT 1",
                    (str(book_id), str(book_hash))).fetchone()
                year = row[0] if row else ""
            self._conn.execute(
                """INSERT INTO downloads(book_id, book_hash, extension, title, author, language, filesize,
                        file_path, account_id, account_name, downloaded_at, year)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(book_id, book_hash, extension) DO UPDATE SET
                        title=excluded.title, author=excluded.author, language=excluded.language,
                        filesize=excluded.filesize, file_path=excluded.file_path,
                        account_id=excluded.account_id, account_name=excluded.account_name,
                        downloaded_at=excluded.downloaded_at,
                        year=CASE WHEN excluded.year<>'' THEN excluded.year ELSE downloads.year END""",
                (str(book_id), str(book_hash), str(extension or "").strip().lstrip(".").lower(), title or "", author or "",
                 language or "", int(filesize or 0), file_path or "", account_id or "", account_name or "", stamp, year))
            self._conn.execute(
                """INSERT OR IGNORE INTO history(book_id, book_hash, extension, title, author, language, filesize,
                        file_path, account_id, account_name, downloaded_at, event, task_id, year)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(book_id), str(book_hash), str(extension or "").strip().lstrip(".").lower(), title or "", author or "",
                 language or "", int(filesize or 0), file_path or "", account_id or "", account_name or "",
                 stamp, event or "download", task_id or "", year))
            if cover:
                self._conn.execute("UPDATE downloads SET cover=? WHERE book_id=? AND book_hash=? AND lower(extension)=?",
                    (cover, str(book_id), str(book_hash), str(extension).lower().lstrip('.')))

    def backfill_years(self, items) -> int:
        """为缺少年份的书库与历史记录补年份。items: [(book_id, book_hash, year), ...]

        只填空值，不覆盖已有年份；返回更新的行数。用于启动时从队列/搜索缓存回补，
        以及搜索、最近收录结果中出现已下载书目时顺手补全。
        """
        from .models import normalize_year
        rows = []
        seen = set()
        for book_id, book_hash, year in items:
            year = normalize_year(year)
            key = (str(book_id or ""), str(book_hash or ""))
            if not year or not key[0] or key in seen:
                continue
            seen.add(key)
            rows.append((year, key[0], key[1]))
        if not rows:
            return 0
        changed = 0
        with self._lock, self._conn:
            for table in ("downloads", "history"):
                cursor = self._conn.executemany(
                    "UPDATE %s SET year=? WHERE book_id=? AND book_hash=? AND (year IS NULL OR year='')" % table, rows)
                changed += max(0, cursor.rowcount)
        return changed

    def missing_year_ids(self) -> set:
        """书库或历史中缺年份的 (book_id, book_hash)。"""
        with self._lock:
            found = set()
            for table in ("downloads", "history"):
                found.update((str(r[0]), str(r[1])) for r in self._conn.execute(
                    "SELECT DISTINCT book_id, book_hash FROM %s WHERE year IS NULL OR year=''" % table))
        return found

    def delete_download(self, book_id: str, book_hash: str = "", extension: str = "") -> None:
        with self._lock:
            if extension:
                self._conn.execute("DELETE FROM downloads WHERE book_id=? AND book_hash=? AND lower(extension)=?",
                                   (book_id, book_hash, extension.lower()))
            else:
                self._conn.execute("DELETE FROM downloads WHERE book_id=? AND book_hash=?", (book_id, book_hash))
            self._conn.commit()

    def relink_download(self, record_id: int, file_path: str) -> None:
        if not os.path.isfile(file_path):
            raise ValueError("文件不存在")
        with self._lock:
            record = self._conn.execute("SELECT * FROM downloads WHERE id=?", (int(record_id),)).fetchone()
            if record is None:
                raise ValueError("下载记录已不存在")
            self._conn.execute("UPDATE downloads SET file_path=? WHERE id=?", (file_path, int(record_id)))
            self._conn.execute("UPDATE history SET file_path=? WHERE book_id=? AND book_hash=? AND extension=? AND file_path=?",
                               (file_path, record["book_id"], record["book_hash"], record["extension"], record["file_path"]))
            self._conn.commit()

    def count_downloads(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0])

    # —— 下载历史 ——

    @staticmethod
    def _history_where(*, query="", author="", account="", extension="", date_from="", date_to=""):
        for stamp in (date_from, date_to):
            if stamp:
                if len(stamp) != 10 or date.fromisoformat(stamp).isoformat() != stamp:
                    raise ValueError("日期请填写 YYYY-MM-DD，例如 2026-10-07")
        if date_from and date_to and date_from > date_to:
            raise ValueError("起始日期不能晚于结束日期")
        clauses, params = [], []
        if query:
            clauses.append("(title LIKE ? ESCAPE '\\' OR book_id LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\')")
            params.extend([_like(query)] * 3)
        if author:
            clauses.append("author LIKE ? ESCAPE '\\'")
            params.append(_like(author))
        if account:
            clauses.append("(account_id LIKE ? ESCAPE '\\' OR account_name LIKE ? ESCAPE '\\')")
            params.extend([_like(account)] * 2)
        if extension:
            clauses.append("lower(extension)=?")
            params.append(extension.lower())
        if date_from:
            clauses.append("downloaded_at >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("downloaded_at <= ?")
            params.append(date_to + " 23:59:59")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def history(self, *, limit=200, offset=0, **filters) -> List[HistoryEntry]:
        where, params = self._history_where(**filters)
        sql = "SELECT * FROM history%s ORDER BY id DESC LIMIT ? OFFSET ?" % where
        with self._lock:
            rows = self._conn.execute(sql, (*params, max(1, int(limit)), max(0, int(offset)))).fetchall()
        return [HistoryEntry.from_dict(dict(row)) for row in rows]

    def history_entry(self, entry_id: int) -> Optional[HistoryEntry]:
        """按记录 ID 取一条历史（不受分页或条数上限影响）。"""
        with self._lock:
            row = self._conn.execute("SELECT * FROM history WHERE id=?", (int(entry_id),)).fetchone()
        return HistoryEntry.from_dict(dict(row)) if row else None

    def history_count(self, **filters) -> int:
        where, params = self._history_where(**filters)
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM history" + where, params).fetchone()[0])

    def library(self, *, query="", extension="", favorite=False, read_state="", limit=100, offset=0):
        clauses, params = [], []
        if query:
            clauses.append("(title LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\')")
            params.extend([_like(query)] * 3)
        if extension:
            clauses.append("lower(extension)=?")
            params.append(extension.lower())
        if favorite:
            clauses.append("favorite=1")
        if read_state:
            clauses.append("read_state=?")
            params.append(read_state)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            count = int(self._conn.execute("SELECT COUNT(*) FROM downloads" + where, params).fetchone()[0])
            rows = self._conn.execute("SELECT * FROM downloads" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                (*params, max(1, int(limit)), max(0, int(offset)))).fetchall()
        return [dict(row) for row in rows], count

    def update_library(self, record_id, *, tags=None, read_state=None, favorite=None):
        values = {k: v for k, v in (("tags", tags), ("read_state", read_state), ("favorite", favorite)) if v is not None}
        if read_state is not None and read_state not in ("未读", "在读", "已读"):
            raise ValueError("无效的阅读状态")
        if values:
            with self._lock, self._conn:
                self._conn.execute("UPDATE downloads SET " + ",".join(k + "=?" for k in values) + " WHERE id=?",
                                   (*values.values(), int(record_id)))

    def backup_to(self, path):
        target = sqlite3.connect(path)
        try:
            with self._lock:
                self._conn.backup(target)
        finally:
            target.close()

    def delete_history(self, entry_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history WHERE id=?", (int(entry_id),))
            self._conn.commit()

    def clear_history(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history")
            self._conn.commit()

    # —— 任务持久化 ——

    def save_task(self, payload: Dict[str, Any]) -> None:
        task_id = str(payload.get("id") or "")
        if not task_id:
            return
        with self._lock:
            self._conn.execute(
                """INSERT INTO tasks(task_id, status, book_id, book_hash, title, payload, updated_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(task_id) DO UPDATE SET status=excluded.status, book_id=excluded.book_id,
                        book_hash=excluded.book_hash, title=excluded.title,
                        payload=excluded.payload, updated_at=excluded.updated_at""",
                (task_id, str(payload.get("status") or ""), str(payload.get("book_id") or ""),
                 str(payload.get("book_hash") or ""), str(payload.get("title") or ""),
                 json.dumps(payload, ensure_ascii=False), str(payload.get("updated_at") or _now())))
            self._conn.commit()

    def save_progress(self, task_id: str, downloaded: int, total: int, speed: float = 0.0) -> None:
        """只更新下载中任务的字节进度。

        不改状态列；任务已完成/取消/移出后此写入自动失效，所以可以在队列锁之外调用，
        不会用过期的进度覆盖较新的状态。
        """
        with self._lock:
            row = self._conn.execute("SELECT payload FROM tasks WHERE task_id=? AND status='downloading'",
                                     (str(task_id),)).fetchone()
            if row is None:
                return
            try:
                payload = json.loads(row[0])
            except (TypeError, ValueError):
                return
            payload.update(downloaded=int(downloaded or 0), total=int(total or 0), speed=float(speed or 0.0))
            self._conn.execute("UPDATE tasks SET payload=? WHERE task_id=? AND status='downloading'",
                               (json.dumps(payload, ensure_ascii=False), str(task_id)))
            self._conn.commit()

    def load_tasks(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT payload FROM tasks ORDER BY updated_at ASC").fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict):
                result.append(payload)
        return result

    def delete_task(self, task_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM tasks WHERE task_id=?", (task_id,))
            self._conn.commit()

    def prune_tasks(self, keep_completed: int = 200) -> None:
        """限制已结束任务的数量，避免 tasks 表无限增长。"""
        with self._lock:
            self._conn.execute(
                """DELETE FROM tasks WHERE task_id IN (
                       SELECT task_id FROM tasks
                       WHERE status IN ('completed','cancelled')
                       ORDER BY updated_at DESC LIMIT -1 OFFSET ?)""",
                (max(0, int(keep_completed)),))
            self._conn.commit()

    # —— 元数据 ——

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?,?)", (key, str(value)))
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception as exc:
                log.debug("关闭数据库失败：%s", exc)
