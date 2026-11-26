# -*- coding: utf-8 -*-
"""SQLite 数据库：本地已下载书库、下载历史、任务队列持久化。

- downloads：每本书每个格式一条（重复下载检测的依据）
- history：每次成功下载一条（可重下，历史只增不改）
- tasks：队列任务的完整载荷（JSON）+ 关键列，用于重启恢复
- WAL + 版本号迁移；连接用 RLock 串行化（GUI 会从多个线程调用）
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

from . import config
from .logs import log
from .models import HistoryEntry
from .library_catalog import LibraryCatalogStore

SCHEMA_VERSION = 3
REFRESH_SUMMARY_KEEP_DAYS = 400   # “最近收录”刷新摘要保留天数（约一年）
REFRESH_BOOKS_KEEP_DAYS = 180     # 每次刷新的书目明细保留天数（相同内容复用，不会因自动刷新膨胀）

# 出现这些错误说明数据库文件本身已损坏（而不是权限/路径问题）：
# 自动改名保留原文件并重建空库，避免“损坏一次就再也打不开”。
CORRUPTION_MARKERS = ("file is not a database", "database disk image is malformed",
                      "database corruption", "file is encrypted", "malformed database schema")

# 列表排序白名单：界面只传列名，SQL 片段只从这里取，避免把任意列名拼进 SQL。
# 年份列先按“有/无年份”分组，空年份在升序和降序里都排在最后。
_YEAR_ORDER = "(CASE WHEN TRIM(COALESCE(year,''))='' THEN 1 ELSE 0 END), CAST(TRIM(year) AS INTEGER)"
LIBRARY_SORT_COLUMNS = {
    "title": "title", "author": "author", "year": _YEAR_ORDER, "extension": "extension",
    "size": "filesize", "read": "read_state",
}
HISTORY_SORT_COLUMNS = {
    "time": "downloaded_at", "title": "title", "author": "author", "year": _YEAR_ORDER,
    "extension": "extension", "size": "filesize", "account": "account_name",
}


def _order_clause(sort: str, descending: bool, columns: Dict[str, str]) -> str:
    """把界面传来的排序键转成 ORDER BY；键不在白名单或为空时保持默认（最新在前）。"""
    expression = columns.get(str(sort or ""))
    if not expression:
        return " ORDER BY id DESC"
    return " ORDER BY %s %s, id DESC" % (expression, "DESC" if descending else "ASC")


def _like(text: str) -> str:
    """把用户输入当作字面文字参与 LIKE：转义 % _ 和转义符本身。"""
    text = str(text).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return "%" + text + "%"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _recognition_rows(books) -> List[Dict[str, str]]:
    """把 DetectedBook 或字典统一成可存的书名行；同名同作者只留一条。"""
    rows: List[Dict[str, str]] = []
    seen = set()
    for book in books or ():
        if isinstance(book, dict):
            title = str(book.get("title") or "").strip()
            author = str(book.get("author") or "").strip()
            confidence = str(book.get("confidence") or "medium")
            source = str(book.get("source") or "")
            path = str(book.get("path") or "")
        else:
            title = str(getattr(book, "title", "") or "").strip()
            author = str(getattr(book, "author", "") or "").strip()
            confidence = str(getattr(book, "confidence", "") or "medium")
            source = str(getattr(book, "source", "") or "")
            path = str(getattr(book, "path", "") or "")
        if not title or (title, author) in seen:
            continue
        seen.add((title, author))
        rows.append({"title": title, "author": author, "confidence": confidence,
                     "source": source, "path": path})
    return rows


class DatabaseManager(LibraryCatalogStore):
    def __init__(self, path: str) -> None:
        self.path = path
        # 损坏库被保留到的路径；正常启动为空。GUI 据此在启动后提示用户并可去恢复备份。
        self.recovered_corruption = ""
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._lock = threading.RLock()
        self._revision = 0
        try:
            self._open_and_migrate()
        except sqlite3.DatabaseError as exc:
            if not self._looks_corrupt(exc):
                raise
            self.recovered_corruption = self._quarantine_corrupt(exc)
            log.error("数据库损坏（%s），已保留原文件并重建空库：%s", exc, self.recovered_corruption)
            self._open_and_migrate()

    def _open_and_migrate(self) -> None:
        conn = sqlite3.connect(self.path, check_same_thread=False, timeout=30)
        conn.row_factory = sqlite3.Row
        self._conn = conn
        # 数据版本号：每次写入自增。界面用它判断“统计缓存还能不能用”，
        # 避免每秒轮询都去查一遍 SQLite（history_stats 是全表 COUNT，随历史增长变慢）。
        self._revision = 0
        try:
            with self._lock:
                exists = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
                version = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() if exists else None
                if version and int(version[0]) > SCHEMA_VERSION:
                    raise ValueError('数据库由较新版本创建，请使用新版程序；原数据未修改')
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("PRAGMA synchronous=NORMAL")
                conn.execute("PRAGMA foreign_keys=ON")
            self._migrate()
        except BaseException:
            try:
                conn.close()
            except Exception:
                pass
            raise

    @staticmethod
    def _looks_corrupt(exc: Exception) -> bool:
        message = str(exc).lower()
        return any(marker in message for marker in CORRUPTION_MARKERS)

    def _quarantine_corrupt(self, exc: Exception) -> str:
        """把损坏的主库与 -wal/-shm 一起改名保留（不删除），用户仍可手动抢救或从备份恢复。"""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        preserved = "%s.corrupt-%s" % (self.path, stamp)
        for suffix in ("", "-wal", "-shm"):
            source = self.path + suffix
            if os.path.exists(source):
                try:
                    os.replace(source, preserved + suffix)
                except OSError as rename_error:
                    log.warning("保留损坏数据库失败：%s（%s）", source, rename_error)
        return preserved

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
                CREATE TABLE IF NOT EXISTS newbook_refreshes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    refreshed_at REAL NOT NULL,
                    day TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    year_from INTEGER DEFAULT 0,
                    year_to INTEGER DEFAULT 0,
                    languages TEXT DEFAULT '',
                    wanted TEXT DEFAULT '',
                    page INTEGER DEFAULT 1,
                    total_pages INTEGER DEFAULT 0,
                    total_items INTEGER DEFAULT 0,
                    book_count INTEGER DEFAULT 0,
                    new_count INTEGER DEFAULT 0,
                    content_key TEXT DEFAULT '',
                    books_ref INTEGER DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_newbook_refreshes_day ON newbook_refreshes(day, id);
                CREATE INDEX IF NOT EXISTS idx_newbook_refreshes_at ON newbook_refreshes(refreshed_at);
                CREATE TABLE IF NOT EXISTS newbook_refresh_books (
                    refresh_id INTEGER NOT NULL,
                    book_id TEXT NOT NULL,
                    book_hash TEXT DEFAULT '',
                    is_new INTEGER DEFAULT 0,
                    title TEXT DEFAULT '',
                    author TEXT DEFAULT '',
                    publisher TEXT DEFAULT '',
                    year TEXT DEFAULT '',
                    language TEXT DEFAULT '',
                    extension TEXT DEFAULT '',
                    filesize INTEGER DEFAULT 0,
                    PRIMARY KEY(refresh_id, book_id)
                );
                CREATE TABLE IF NOT EXISTS newbook_refreshed (
                    book_id TEXT PRIMARY KEY,
                    book_hash TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    author TEXT DEFAULT '',
                    publisher TEXT DEFAULT '',
                    year TEXT DEFAULT '',
                    language TEXT DEFAULT '',
                    extension TEXT DEFAULT '',
                    first_refreshed_at REAL NOT NULL,
                    last_refreshed_at REAL NOT NULL,
                    refresh_count INTEGER DEFAULT 1
                );
                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    status TEXT DEFAULT '',
                    book_id TEXT DEFAULT '',
                    book_hash TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    payload TEXT NOT NULL,
                    updated_at TEXT DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS book_lists (
                    name TEXT PRIMARY KEY,
                    books TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS recognition_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    title TEXT DEFAULT '',
                    source TEXT DEFAULT '',
                    books TEXT NOT NULL,
                    payload TEXT DEFAULT '',
                    count INTEGER DEFAULT 0,
                    created_at REAL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_recognition_kind
                    ON recognition_history(kind, created_at DESC);
                CREATE TABLE IF NOT EXISTS douban_ratings (
                    key TEXT PRIMARY KEY,
                    value TEXT DEFAULT '',
                    count INTEGER DEFAULT 0,
                    subject_id TEXT DEFAULT '',
                    subject_url TEXT DEFAULT '',
                    matched_title TEXT DEFAULT '',
                    matched_year TEXT DEFAULT '',
                    status TEXT DEFAULT 'missing',
                    fetched_at REAL DEFAULT 0
                );
                """
            )
            recognition_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(recognition_history)")}
            if recognition_columns and "payload" not in recognition_columns:
                self._conn.execute("ALTER TABLE recognition_history ADD COLUMN payload TEXT DEFAULT ''")
            columns = {row[1] for row in self._conn.execute("PRAGMA table_info(history)")}
            if "task_id" not in columns:
                self._conn.execute("ALTER TABLE history ADD COLUMN task_id TEXT DEFAULT ''")
            self._conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_history_task ON history(task_id) WHERE task_id<>''")
            library_columns = {row[1] for row in self._conn.execute("PRAGMA table_info(downloads)")}
            for column, sql_type in (("cover", "TEXT DEFAULT ''"), ("tags", "TEXT DEFAULT ''"),
                                     ("read_state", "TEXT DEFAULT '未读'"), ("favorite", "INTEGER DEFAULT 0"),
                                     ("year", "TEXT DEFAULT ''"), ("isbn", "TEXT DEFAULT ''"),
                                     ("publisher", "TEXT DEFAULT ''"),
                                     # v1.28：EPUB 底本质量检查结果（JSON，见 epub_quality.py）；只新增可空列
                                     ("quality", "TEXT DEFAULT ''")):
                if column not in library_columns:
                    self._conn.execute("ALTER TABLE downloads ADD COLUMN %s %s" % (column, sql_type))
            if "publisher" not in {row[1] for row in self._conn.execute("PRAGMA table_info(history)")}:
                self._conn.execute("ALTER TABLE history ADD COLUMN publisher TEXT DEFAULT ''")
            # 出版年份（v1.3.1）：只新增可空列，不改 schema 版本，旧版程序仍可打开同一数据库
            if "year" not in {row[1] for row in self._conn.execute("PRAGMA table_info(history)")}:
                self._conn.execute("ALTER TABLE history ADD COLUMN year TEXT DEFAULT ''")
            # 语言/简繁归类（v1.9.0）：只新增可空列，不改 schema 版本
            for table in ("downloads", "history"):
                if "language_classified" not in {row[1] for row in self._conn.execute("PRAGMA table_info(%s)" % table)}:
                    self._conn.execute("ALTER TABLE %s ADD COLUMN language_classified TEXT DEFAULT ''" % table)
            # 首页统计（history_stats）是高频读：覆盖索引让全表 COUNT 走索引扫描，5 万行从 9ms 降到 3ms。
            # 只新增索引，不改 schema 版本，旧版程序仍能打开同一数据库。
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_history_lang ON history(language_classified)")
            self._migrate_library_catalog()
            self._conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
                               (str(SCHEMA_VERSION),))
            self._conn.commit()

    # —— 数据版本号 ——

    def revision(self) -> int:
        """当前数据版本；写入后自增。读操作不改变它。"""
        return self._revision

    def bump_revision(self) -> int:
        """手工标记数据已变化（例如恢复备份、外部改库）。"""
        with self._lock:
            self._revision += 1
            return self._revision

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

    # —— 最近收录：刷新记录（v1.8.0，新表，不改 schema 版本）——

    def record_newbook_refresh(self, *, refreshed_at: float, source: str, books, new_ids=(),
                               year_from: int = 0, year_to: int = 0, languages=(), wanted: str = "",
                               page: int = 1, total_pages: int = 0, total_items: int = 0) -> Dict[str, Any]:
        """记录一次“最近收录”刷新：摘要、本次书目与该书累计被刷到次数，返回最新统计。

        同一筛选、同一页的书目没变化时不重复存明细，指向最近一次相同内容（books_ref），
        自动刷新不会把数据库撑大。新出现的书由 new_ids 标记。
        """
        from .models import normalize_year
        stamp = float(refreshed_at)
        new_ids = {str(value) for value in (new_ids or ())}
        rows = []
        for book in books:
            book_id = str(getattr(book, "id", "") or "")
            if not book_id:
                continue
            rows.append((book_id, str(getattr(book, "hash", "") or ""), 1 if book_id in new_ids else 0,
                         str(getattr(book, "title", "") or ""), str(getattr(book, "author", "") or ""),
                         str(getattr(book, "publisher", "") or ""), normalize_year(getattr(book, "year", "")),
                         str(getattr(book, "language", "") or ""),
                         str(getattr(book, "extension", "") or "").lower(),
                         int(getattr(book, "filesize", 0) or 0)))
        fingerprint = "|".join("%s:%d" % (row[0], row[2]) for row in rows)
        content_key = hashlib.sha1(fingerprint.encode("utf-8")).hexdigest()
        day = time.strftime("%Y-%m-%d", time.localtime(stamp))
        summary_horizon = stamp - REFRESH_SUMMARY_KEEP_DAYS * 86400
        books_horizon = stamp - REFRESH_BOOKS_KEEP_DAYS * 86400
        with self._lock, self._conn:
            reuse = None
            if rows:
                # 指向真正保存明细的那条记录（可能被后续刷新复用），保证只查一层就能拿到书目
                reuse = self._conn.execute(
                    "SELECT COALESCE(NULLIF(books_ref,0), id) FROM newbook_refreshes "
                    "WHERE content_key=? AND book_count=? AND refreshed_at>=? "
                    "AND (books_ref<>0 OR EXISTS(SELECT 1 FROM newbook_refresh_books b WHERE b.refresh_id=newbook_refreshes.id)) "
                    "ORDER BY id DESC LIMIT 1", (content_key, len(rows), books_horizon)).fetchone()
            books_ref = int(reuse[0]) if reuse else 0
            cursor = self._conn.execute(
                "INSERT INTO newbook_refreshes(refreshed_at, day, source, year_from, year_to, languages, wanted, "
                "page, total_pages, total_items, book_count, new_count, content_key, books_ref) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (stamp, day, str(source or ""), int(year_from or 0), int(year_to or 0),
                 "|".join(dict.fromkeys(str(value).lower() for value in (languages or ()))),
                 str(wanted or ""), max(1, int(page or 1)), int(total_pages or 0), int(total_items or 0),
                 len(rows), sum(row[2] for row in rows), content_key, books_ref))
            refresh_id = int(cursor.lastrowid)
            if rows and not books_ref:
                self._conn.executemany(
                    "INSERT OR IGNORE INTO newbook_refresh_books(refresh_id, book_id, book_hash, is_new, title, "
                    "author, publisher, year, language, extension, filesize) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    [(refresh_id, *row) for row in rows])
            if rows:
                self._conn.executemany(
                    "INSERT INTO newbook_refreshed(book_id, book_hash, title, author, publisher, year, language, "
                    "extension, first_refreshed_at, last_refreshed_at, refresh_count) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,1) ON CONFLICT(book_id) DO UPDATE SET "
                    "book_hash=excluded.book_hash, title=excluded.title, author=excluded.author, "
                    "publisher=excluded.publisher, "
                    "year=CASE WHEN excluded.year<>'' THEN excluded.year ELSE newbook_refreshed.year END, "
                    "language=excluded.language, extension=excluded.extension, "
                    "last_refreshed_at=excluded.last_refreshed_at, "
                    "refresh_count=newbook_refreshed.refresh_count+1",
                    [(row[0], row[1], row[3], row[4], row[5], row[6], row[7], row[8], stamp, stamp) for row in rows])
            # 先删明细再删摘要，并清掉指向已清理明细的引用，避免留下查不到书目的空记录
            self._conn.execute("DELETE FROM newbook_refresh_books WHERE refresh_id IN "
                               "(SELECT id FROM newbook_refreshes WHERE refreshed_at < ?)", (books_horizon,))
            self._conn.execute("DELETE FROM newbook_refreshes WHERE refreshed_at < ?", (summary_horizon,))
            self._conn.execute("DELETE FROM newbook_refresh_books WHERE refresh_id NOT IN "
                               "(SELECT id FROM newbook_refreshes)")
            self._conn.execute("UPDATE newbook_refreshes SET books_ref=0 WHERE books_ref<>0 AND books_ref NOT IN "
                               "(SELECT DISTINCT refresh_id FROM newbook_refresh_books)")
        self._revision += 1   # 刷新记录变化：首页“当日新增书目”需重算
        return {"id": refresh_id, "books_ref": books_ref, "new_count": sum(row[2] for row in rows),
                **self.newbook_refresh_summary(now=stamp)}

    def newbook_refresh_summary(self, *, now: Optional[float] = None) -> Dict[str, Any]:
        """今日与累计统计：刷新次数、刷到的书（去重）、新出现数量、首末刷新时间。"""
        stamp = time.time() if now is None else float(now)
        day = time.strftime("%Y-%m-%d", time.localtime(stamp))
        with self._lock:
            today = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(new_count),0), COALESCE(SUM(book_count),0), "
                "MIN(refreshed_at), MAX(refreshed_at) FROM newbook_refreshes WHERE day=?", (day,)).fetchone()
            today_books = int(self._conn.execute(
                "SELECT COUNT(DISTINCT book_id) FROM newbook_refresh_books WHERE refresh_id IN "
                "(SELECT COALESCE(NULLIF(books_ref,0), id) FROM newbook_refreshes WHERE day=?)",
                (day,)).fetchone()[0])
            total = self._conn.execute(
                "SELECT COUNT(*), COALESCE(MIN(refreshed_at),0), COALESCE(MAX(refreshed_at),0) "
                "FROM newbook_refreshes").fetchone()
            total_books = int(self._conn.execute("SELECT COUNT(*) FROM newbook_refreshed").fetchone()[0])
        return {"day": day, "today_count": int(today[0] or 0), "today_new": int(today[1] or 0),
                "today_books": today_books, "today_received": int(today[2] or 0),
                "today_first_at": float(today[3] or 0), "today_last_at": float(today[4] or 0),
                "total_refreshes": int(total[0] or 0), "total_books": total_books,
                "first_refreshed_at": float(total[1] or 0), "last_refreshed_at": float(total[2] or 0)}

    def newbook_refresh_events(self, *, limit: int = 1000, day: str = "") -> List[Dict[str, Any]]:
        """刷新摘要列表（最新在前），附带该记录在当天是第几次（daily_index）。"""
        index = ("(SELECT COUNT(*) FROM newbook_refreshes earlier WHERE earlier.day = r.day "
                 "AND earlier.id <= r.id) AS daily_index")
        with self._lock:
            if day:
                rows = self._conn.execute(
                    "SELECT r.*, %s FROM newbook_refreshes r WHERE r.day=? ORDER BY r.id DESC LIMIT ?" % index,
                    (str(day), max(1, int(limit)))).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT r.*, %s FROM newbook_refreshes r ORDER BY r.id DESC LIMIT ?" % index,
                    (max(1, int(limit)),)).fetchall()
        return [dict(row) for row in rows]

    def newbook_refresh_books(self, refresh_id: int) -> List[Dict[str, Any]]:
        """某次刷新取到的书目明细；内容相同的刷新会读到被复用的那份。"""
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(NULLIF(books_ref,0), id) FROM newbook_refreshes WHERE id=?",
                                     (int(refresh_id),)).fetchone()
            if row is None or not row[0]:
                return []
            rows = self._conn.execute(
                "SELECT book_id, book_hash, is_new, title, author, publisher, year, language, extension, filesize "
                "FROM newbook_refresh_books WHERE refresh_id=? ORDER BY rowid", (int(row[0]),)).fetchall()
        return [dict(row) for row in rows]

    def clear_newbook_refreshes(self) -> int:
        """清空刷新摘要、书目明细和累计书目；不影响“首次发现”时间。返回删除的摘要条数。"""
        with self._lock, self._conn:
            count = int(self._conn.execute("SELECT COUNT(*) FROM newbook_refreshes").fetchone()[0])
            for table in ("newbook_refresh_books", "newbook_refreshes", "newbook_refreshed"):
                self._conn.execute("DELETE FROM " + table)
            self._revision += 1
        return count

    # —— 豆瓣评分（v1.9.5，新表，不改 schema 版本）——

    def douban_ratings(self, keys) -> Dict[str, Dict[str, Any]]:
        """按缓存键批量读豆瓣评分（键见 services/douban.py 的 rating_key）。"""
        keys = [str(key) for key in dict.fromkeys(keys) if key]
        found: Dict[str, Dict[str, Any]] = {}
        if not keys:
            return found
        with self._lock:
            for start in range(0, len(keys), 400):
                chunk = keys[start:start + 400]
                rows = self._conn.execute("SELECT * FROM douban_ratings WHERE key IN (%s)"
                                          % ",".join("?" * len(chunk)), chunk).fetchall()
                found.update({row["key"]: dict(row) for row in rows})
        return found

    def save_douban_rating(self, key: str, *, value: str = "", count: int = 0, subject_id: str = "",
                           subject_url: str = "", matched_title: str = "", matched_year: str = "",
                           status: str = "missing", fetched_at: float = 0.0) -> None:
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO douban_ratings(key, value, count, subject_id, subject_url, matched_title, "
                "matched_year, status, fetched_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (str(key), str(value or ""), int(count or 0), str(subject_id or ""), str(subject_url or ""),
                 str(matched_title or ""), str(matched_year or ""), str(status or "missing"), float(fetched_at or 0.0)))

    def clear_douban_ratings(self) -> int:
        """清空豆瓣评分缓存，返回删除的条数。"""
        with self._lock, self._conn:
            count = int(self._conn.execute("SELECT COUNT(*) FROM douban_ratings").fetchone()[0])
            self._conn.execute("DELETE FROM douban_ratings")
        return count

    def clear_douban_missing(self) -> int:
        """只删除“没找到”的缓存（保留有评分/暂无评分），返回删除条数。

        用于修复旧版把豆瓣限流误当缺书的假阴性缓存。
        """
        with self._lock, self._conn:
            count = int(self._conn.execute("SELECT COUNT(*) FROM douban_ratings WHERE status='missing'").fetchone()[0])
            self._conn.execute("DELETE FROM douban_ratings WHERE status='missing'")
        return count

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

    @staticmethod
    def _normalize_isbn(value: str) -> str:
        """去掉连字符/空格，只保留数字与 X（ISBN-10 校验位可能是 X）。"""
        return "".join(ch for ch in str(value or "").upper() if ch.isdigit() or ch == "X")

    def find_download_by_isbn(self, isbn: str, *, exclude_key=()) -> Optional[Dict[str, Any]]:
        """按 ISBN 找同一本书的其它上传者版本（评审 §4.8）。

        book_id/hash 只能识别同一份上传；同一本书常被不同用户重复上传，ISBN 才是稳定标识。
        只在 ISBN 有效（10 或 13 位）时查询，避免空值/短串误匹配。
        """
        normalized = self._normalize_isbn(isbn)
        if len(normalized) not in (10, 13):
            return None
        wanted = tuple(str(part or "") for part in exclude_key)
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM downloads WHERE REPLACE(REPLACE(REPLACE(UPPER(isbn),'-',''),' ',''),'–','') = ? "
                "ORDER BY id DESC LIMIT 20", (normalized,)).fetchall()
        for row in rows:
            record = dict(row)
            if wanted and (str(record.get("book_id") or ""), str(record.get("book_hash") or ""),
                           str(record.get("extension") or "").lower()) == wanted:
                continue
            return record
        return None

    def find_related_download(self, title: str, author: str) -> Optional[Dict[str, Any]]:
        """同书名同作者的其它版本，只用于界面提醒，不自动阻止下载。"""
        if not (title or "").strip() or not (author or "").strip():
            return None
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM downloads WHERE lower(trim(title))=lower(?) AND lower(trim(author))=lower(?) "
                "ORDER BY id DESC LIMIT 1", (title.strip(), author.strip())).fetchone()
        return dict(row) if row else None

    def downloads_for_book(self, book_id: str, title: str = "", author: str = "", *,
                           limit: int = 100) -> List[Dict[str, Any]]:
        """某本书对应的本机全部已下载文件：同一次上传的各个格式 + 同书名同作者的其它版本。

        界面上的“✓ 已下载其他版本”只说明本地有相关文件，却看不到具体是哪几个；
        这里按下载时间倒序返回全部匹配记录，供“已下载文件明细”窗口逐条定位。
        只读，不改变任何记录。
        """
        book_id = str(book_id or "").strip()
        title, author = str(title or "").strip(), str(author or "").strip()
        clauses, params = [], []
        if book_id:
            clauses.append("book_id=?")
            params.append(book_id)
        if title and author:
            clauses.append("(lower(trim(title))=lower(?) AND lower(trim(author))=lower(?))")
            params.extend([title, author])
        if not clauses:
            return []
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM downloads WHERE " + " OR ".join(clauses) +
                " ORDER BY downloaded_at DESC, id DESC LIMIT ?", (*params, max(1, int(limit)))).fetchall()
        return [dict(row) for row in rows]

    def record_download(self, *, book_id: str, book_hash: str, extension: str, title: str, author: str,
                        language: str = "", filesize: int = 0, file_path: str = "",
                        account_id: str = "", account_name: str = "", event: str = "download", task_id: str = "", cover: str = "",
                        year: str = "", language_classified: str = "", isbn: str = "", publisher: str = "") -> None:
        stamp = _now()
        from .models import normalize_year
        year = normalize_year(year)
        if not language_classified:
            from .language import classify_language
            language_classified = classify_language(language, title=title, author=author)
        with self._lock, self._conn:
            if not year:
                # 本次没带年份（如旧任务）时沿用书库里已知的年份，历史记录也不留空
                row = self._conn.execute(
                    "SELECT year FROM downloads WHERE book_id=? AND book_hash=? AND year<>'' LIMIT 1",
                    (str(book_id), str(book_hash))).fetchone()
                year = row[0] if row else ""
            if not publisher:
                row = self._conn.execute(
                    "SELECT publisher FROM downloads WHERE book_id=? AND book_hash=? AND publisher<>'' ORDER BY id DESC LIMIT 1",
                    (str(book_id), str(book_hash))).fetchone()
                publisher = row[0] if row else ''
            self._conn.execute(
                """INSERT INTO downloads(book_id, book_hash, extension, title, author, language, language_classified,
                        filesize, file_path, account_id, account_name, downloaded_at, year, isbn, publisher)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(book_id, book_hash, extension) DO UPDATE SET
                        title=excluded.title, author=excluded.author, language=excluded.language,
                        language_classified=CASE WHEN excluded.language_classified<>'' THEN excluded.language_classified
                                                 ELSE downloads.language_classified END,
                        filesize=excluded.filesize, file_path=excluded.file_path,
                        account_id=excluded.account_id, account_name=excluded.account_name,
                        downloaded_at=excluded.downloaded_at,
                        isbn=CASE WHEN excluded.isbn<>'' THEN excluded.isbn ELSE downloads.isbn END,
                        publisher=CASE WHEN excluded.publisher<>'' THEN excluded.publisher ELSE downloads.publisher END,
                        year=CASE WHEN excluded.year<>'' THEN excluded.year ELSE downloads.year END""",
                (str(book_id), str(book_hash), str(extension or "").strip().lstrip(".").lower(), title or "", author or "",
                 language or "", language_classified or "", int(filesize or 0), file_path or "", account_id or "",
                 account_name or "", stamp, year, str(isbn or ""), str(publisher or "")))
            self._conn.execute(
                """INSERT OR IGNORE INTO history(book_id, book_hash, extension, title, author, language,
                        language_classified, filesize, file_path, account_id, account_name, downloaded_at, event, task_id, year, publisher)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (str(book_id), str(book_hash), str(extension or "").strip().lstrip(".").lower(), title or "", author or "",
                 language or "", language_classified or "", int(filesize or 0), file_path or "", account_id or "",
                 account_name or "", stamp, event or "download", task_id or "", year, str(publisher or "")))
            if cover:
                self._conn.execute("UPDATE downloads SET cover=? WHERE book_id=? AND book_hash=? AND lower(extension)=?",
                    (cover, str(book_id), str(book_hash), str(extension).lower().lstrip('.')))
            self._revision += 1   # 新增下载记录：首页统计与历史列表需重算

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
            if changed:
                self._revision += 1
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
            self._revision += 1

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
            self._revision += 1

    def count_downloads(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM downloads").fetchone()[0])

    def history_stats(self) -> Dict[str, int]:
        """下载历史总数与简繁分布（按下载时归类的 language_classified；老记录由后台回补）。"""
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(language_classified='%s'),0), "
                "COALESCE(SUM(language_classified='%s'),0) FROM history" % (
                    config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT)).fetchone()
        return {"total": int(row[0] or 0), "hans": int(row[1] or 0), "hant": int(row[2] or 0)}

    def download_report(self, *, since: str = "", top: int = 15) -> Dict[str, Any]:
        """统计页：按月下载量、格式与语言分布、常下的作者和出版社（来自下载历史）。

        since 为 "YYYY-MM-DD"（含），空 = 全部。作者取“;，,、”前的第一位；出版社为空的不计。
        """
        where, params = "", []
        if since:
            where, params = " WHERE downloaded_at >= ?", [str(since)]
        with self._lock:
            months = [(row[0], int(row[1]), int(row[2] or 0)) for row in self._conn.execute(
                "SELECT substr(downloaded_at,1,7) AS month, COUNT(*), SUM(filesize) FROM history%s "
                "GROUP BY month HAVING month<>'' ORDER BY month" % where, params)]
            formats = [(row[0] or "未知", int(row[1])) for row in self._conn.execute(
                "SELECT upper(COALESCE(NULLIF(extension,''),'未知')) AS ext, COUNT(*) FROM history%s "
                "GROUP BY ext ORDER BY COUNT(*) DESC" % where, params)]
            languages = [(row[0] or "", int(row[1])) for row in self._conn.execute(
                "SELECT COALESCE(language_classified,'') AS lang, COUNT(*) FROM history%s "
                "GROUP BY lang ORDER BY COUNT(*) DESC" % where, params)]
            people = self._conn.execute("SELECT author, publisher FROM history%s" % where, params).fetchall()
        import re as _re
        from collections import Counter
        authors, publishers = Counter(), Counter()
        for author, publisher in people:
            first = _re.split(r"[;；,，、/]| 著| 编| 译", str(author or "").strip())[0].strip()
            if first:
                authors[first] += 1
            publisher = str(publisher or "").strip()
            if publisher:
                publishers[publisher] += 1
        total = sum(count for _, count, _ in months)
        return {"months": months, "formats": formats, "languages": languages,
                "authors": authors.most_common(top), "publishers": publishers.most_common(top),
                "total": total, "bytes": sum(size for _, _, size in months)}

    def backfill_language_classified(self) -> int:
        """为缺归类的书库和历史记录补语言/简繁归类；只填空值，返回更新行数。"""
        from .language import classify_language
        changed = 0
        with self._lock:
            for table in ("downloads", "history"):
                rows = self._conn.execute(
                    "SELECT id, language, title, author FROM %s "
                    "WHERE language_classified IS NULL OR language_classified=''" % table).fetchall()
                updates = [(classify_language(row["language"], title=row["title"], author=row["author"]), row["id"])
                           for row in rows]
                if updates:
                    with self._conn:
                        self._conn.executemany("UPDATE %s SET language_classified=? WHERE id=?" % table, updates)
                    changed += len(updates)
            if changed:
                self._revision += 1
        return changed

    # —— 下载历史 ——

    @staticmethod
    def validate_history_dates(date_from: str = "", date_to: str = "") -> None:
        """只校验日期格式与先后顺序，不查库；供界面线程在发起后台查询前先给出提示。"""
        for stamp in (date_from, date_to):
            if stamp:
                if len(stamp) != 10 or date.fromisoformat(stamp).isoformat() != stamp:
                    raise ValueError("日期请填写 YYYY-MM-DD，例如 2026-10-07")
        if date_from and date_to and date_from > date_to:
            raise ValueError("起始日期不能晚于结束日期")

    @staticmethod
    def _history_where(*, query="", author="", account="", extension="", date_from="", date_to="", year_state=""):
        DatabaseManager.validate_history_dates(date_from, date_to)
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
        if year_state == "none":
            clauses.append("(year IS NULL OR TRIM(year)='')")
        elif year_state == "has":
            clauses.append("(year IS NOT NULL AND TRIM(year)<>'')")
        if date_from:
            clauses.append("downloaded_at >= ?")
            params.append(date_from)
        if date_to:
            clauses.append("downloaded_at <= ?")
            params.append(date_to + " 23:59:59")
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return where, params

    def history(self, *, limit=200, offset=0, sort="", descending=False, **filters) -> List[HistoryEntry]:
        where, params = self._history_where(**filters)
        sql = "SELECT * FROM history%s%s LIMIT ? OFFSET ?" % (where, _order_clause(sort, descending, HISTORY_SORT_COLUMNS))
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

    def library(self, *, query="", extension="", favorite=False, read_state="", year_state="",
                isbn="", year_from="", year_to="", min_size=0, max_size=0, limit=100, offset=0,
                sort="", descending=False, group_field="", group_value="", tag="", origin="", quality=""):
        """书库查询。除关键词/格式/阅读状态/年份三态外，还支持 ISBN、出版年区间与文件大小区间；
        点表头排序由 sort（列名白名单）/ descending 决定，默认仍按最新入库在前。"""
        clauses, params = [], []
        if tag:
            clauses.append('library_has_tag(tags,?)=1')
            params.append(str(tag))
        if quality:
            # 底本质量标签：JSON 里 labels 含该标签；“未检查”= 还没有结果
            if quality == "未检查":
                clauses.append("COALESCE(quality,'')=''")
            else:
                clauses.append("quality LIKE ? ESCAPE '\\'")
                params.append('%"' + str(quality).replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '"%')
        if origin:
            if origin not in ('local', 'download'):
                raise ValueError('无效的书目来源')
            clauses.append("COALESCE(NULLIF(origin,''),'download')=?")
            params.append(origin)
        if group_field:
            if group_field not in ('author', 'publisher', 'year', 'extension'):
                raise ValueError('无效的书库分组字段')
            clauses.append("TRIM(COALESCE(%s,''))=?" % group_field)
            params.append(str(group_value or '').strip())
        if query:
            clauses.append("(title LIKE ? ESCAPE '\\' OR author LIKE ? ESCAPE '\\' OR tags LIKE ? ESCAPE '\\'"
                           " OR isbn LIKE ? ESCAPE '\\')")
            clauses[-1] = clauses[-1][:-1] + " OR EXISTS (SELECT 1 FROM library_members m JOIN library_editions e ON e.id=m.edition_id JOIN library_works w ON w.id=e.work_id WHERE m.record_id=downloads.id AND (w.title LIKE ? ESCAPE '\\' OR e.title LIKE ? ESCAPE '\\' OR e.label LIKE ? ESCAPE '\\')))"
            params.extend([_like(query)] * 7)
        if extension:
            clauses.append("lower(extension)=?")
            params.append(extension.lower())
        if favorite:
            clauses.append("favorite=1")
        if read_state:
            clauses.append("read_state=?")
            params.append(read_state)
        if year_state == "none":
            clauses.append("(year IS NULL OR TRIM(year)='')")
        elif year_state == "has":
            clauses.append("(year IS NOT NULL AND TRIM(year)<>'')")
        if isbn:
            clauses.append("REPLACE(REPLACE(REPLACE(isbn,'-',''),' ',''),'\u2013','') LIKE ? ESCAPE '\\'")
            params.append("%" + str(isbn).replace("-", "").replace(" ", "") + "%")
        # 年份与大小用 CAST 后比较；先要求 year 非空，否则空串会被 CAST 成 0、混进“年份 ≤ 1999”的结果
        if str(year_from).strip():
            clauses.append("TRIM(year)<>'' AND CAST(year AS INTEGER) >= ?")
            params.append(int(year_from))
        if str(year_to).strip():
            clauses.append("TRIM(year)<>'' AND CAST(year AS INTEGER) <= ?")
            params.append(int(year_to))
        if min_size:
            clauses.append("filesize >= ?")
            params.append(int(min_size))
        if max_size:
            clauses.append("filesize <= ?")
            params.append(int(max_size))
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self._lock:
            count = int(self._conn.execute("SELECT COUNT(*) FROM downloads" + where, params).fetchone()[0])
            rows = self._conn.execute("SELECT * FROM downloads" + where
                + _order_clause(sort, descending, LIBRARY_SORT_COLUMNS) + " LIMIT ? OFFSET ?",
                (*params, max(1, int(limit)), max(0, int(offset)))).fetchall()
        return [dict(row) for row in rows], count

    def set_quality(self, record_id: int, quality: str) -> None:
        """写入一条书库记录的底本质量检查结果（JSON 字符串）。"""
        with self._lock, self._conn:
            self._conn.execute("UPDATE downloads SET quality=? WHERE id=?", (str(quality or ""), int(record_id)))

    def set_quality_for_file(self, file_path: str, quality: str) -> int:
        """按文件路径写入（下载完成后用）；返回更新的行数。"""
        with self._lock, self._conn:
            cursor = self._conn.execute("UPDATE downloads SET quality=? WHERE file_path=?", (str(quality or ""), str(file_path)))
            return cursor.rowcount

    def backfill_publishers(self, items) -> int:
        """只填出版社空值。来源为同一 ID/Hash 的本地任务和缓存，不推测出版社。"""
        rows = {}
        for book_id, book_hash, publisher in items:
            if book_id and str(publisher or '').strip():
                rows.setdefault((str(book_id), str(book_hash or '')), str(publisher).strip())
        changed = 0
        with self._lock, self._conn:
            for (book_id, book_hash), publisher in rows.items():
                for table in ('downloads', 'history'):
                    cursor = self._conn.execute(
                        "UPDATE %s SET publisher=? WHERE book_id=? AND book_hash=? "
                        "AND TRIM(COALESCE(publisher,''))=''" % table, (publisher, book_id, book_hash))
                    changed += cursor.rowcount
            if changed:
                self._revision += 1
        return changed

    def edit_library_annotations(self, record_ids, *, tags=None, tag_mode='append', read_state=None):
        """事务内批量编辑；None 表示不修改。返回变更前后值用于有条件撤销。"""
        import re
        if tag_mode not in ('append', 'remove', 'replace'):
            raise ValueError('无效的标签操作')
        if read_state is not None and read_state not in ('未读', '在读', '已读'):
            raise ValueError('无效的阅读状态')
        def split(value):
            return list(dict.fromkeys(t.strip() for t in re.split(r'[,，;；\n、]+', str(value or '')) if t.strip()))
        edits = []
        with self._lock, self._conn:
            for record_id in dict.fromkeys(int(i) for i in record_ids):
                row = self._conn.execute('SELECT id,tags,read_state FROM downloads WHERE id=?', (record_id,)).fetchone()
                if row is None:
                    continue
                before = {'tags': row['tags'] or '', 'read_state': row['read_state']}
                after = dict(before)
                if tags is not None:
                    old, new = split(before['tags']), split(tags)
                    merged = list(dict.fromkeys(old + new)) if tag_mode == 'append' else \
                             [t for t in old if t not in new] if tag_mode == 'remove' else new
                    if not new and tag_mode != 'replace':
                        after['tags'] = before['tags']
                    else:
                        after['tags'] = ', '.join(merged)
                if read_state is not None:
                    after['read_state'] = read_state
                if after != before:
                    self._conn.execute('UPDATE downloads SET tags=?,read_state=? WHERE id=?',
                                       (after['tags'], after['read_state'], record_id))
                    edits.append({'id': record_id, 'before': before, 'after': after})
            if edits:
                self._revision += 1
        return edits

    def undo_library_annotations(self, edits) -> int:
        """仅撤销仍为本次编辑结果的记录，保留之后发生的人工修改。"""
        restored = 0
        with self._lock, self._conn:
            for item in edits:
                before, after = item['before'], item['after']
                cursor = self._conn.execute(
                    'UPDATE downloads SET tags=?,read_state=? WHERE id=? AND tags=? AND read_state=?',
                    (before['tags'], before['read_state'], item['id'], after['tags'], after['read_state']))
                restored += cursor.rowcount
            if restored:
                self._revision += 1
        return restored

    def save_book_list(self, name, books) -> None:
        """持久化公开书目快照；不保存临时下载地址和任何登录信息。"""
        from .data_tools import public_book
        name = str(name or '').strip()
        if not name or len(name) > 120:
            raise ValueError('书单名称须为 1–120 个字符')
        rows, seen = [], set()
        for book in books:
            key = (book.id, book.hash, book.extension.lower())
            if not book.id or key in seen:
                continue
            seen.add(key)
            rows.append({**public_book(book), 'cover': book.cover})
        if len(rows) > 10000:
            raise ValueError('一份书单最多保存 10000 个版本')
        with self._lock, self._conn:
            self._conn.execute('INSERT INTO book_lists(name,books,updated_at) VALUES(?,?,?) '
                               'ON CONFLICT(name) DO UPDATE SET books=excluded.books,updated_at=excluded.updated_at',
                               (name, json.dumps(rows, ensure_ascii=False), _now()))

    def load_book_list(self, name):
        from .models import Book
        with self._lock:
            row = self._conn.execute('SELECT books FROM book_lists WHERE name=?', (name,)).fetchone()
        if row is None:
            return []
        payload = json.loads(row[0])
        if not isinstance(payload, list):
            raise ValueError('书单数据格式无效')
        return [Book.from_dict(item) for item in payload if isinstance(item, dict) and item.get('id')]

    def book_list_names(self):
        with self._lock:
            return [r[0] for r in self._conn.execute("SELECT name FROM book_lists WHERE name<>'__basket__' ORDER BY updated_at DESC,name")]

    def delete_book_list(self, name) -> None:
        with self._lock, self._conn:
            self._conn.execute('DELETE FROM book_lists WHERE name=?', (name,))

    # —— 识别历史（图片找书 / 书单找书）——

    def save_recognition(self, kind: str, books, *, title: str = "", source: str = "",
                         payload: Optional[Dict[str, Any]] = None,
                         created_at: Optional[float] = None, keep: int = 100) -> int:
        """保存一次识别结果；返回记录 id，没有可用书名时返回 0。

        书名清单存 books 列；原文、照片副本引用、匹配表行等放进 payload（JSON）。
        不存图片本身（照片副本在数据目录的 recognition/ 下）、凭据与请求内容。
        每个功能只保留最近 keep 条，避免历史记录无限增长。
        """
        rows = _recognition_rows(books)
        if not rows:
            return 0
        moment = float(created_at if created_at is not None else time.time())
        with self._lock, self._conn:
            cursor = self._conn.execute(
                'INSERT INTO recognition_history(kind,title,source,books,payload,count,created_at)'
                ' VALUES(?,?,?,?,?,?,?)',
                (str(kind), str(title or '')[:200], str(source or '')[:200],
                 json.dumps(rows, ensure_ascii=False),
                 json.dumps(payload, ensure_ascii=False) if payload else '',
                 len(rows), moment))
            self._conn.execute(
                'DELETE FROM recognition_history WHERE kind=? AND id NOT IN '
                '(SELECT id FROM recognition_history WHERE kind=? ORDER BY created_at DESC, id DESC LIMIT ?)',
                (str(kind), str(kind), max(1, int(keep))))
            record_id = int(cursor.lastrowid or 0)
        return record_id

    def recognition_history(self, kind: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """识别历史列表（不含书名明细）：[{id, kind, title, source, count, created_at}]，新的在前。"""
        sql = 'SELECT id,kind,title,source,count,created_at FROM recognition_history'
        args: List[Any] = []
        if kind:
            sql += ' WHERE kind=?'
            args.append(str(kind))
        sql += ' ORDER BY created_at DESC, id DESC LIMIT ?'
        args.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        return [{'id': row[0], 'kind': row[1], 'title': row[2], 'source': row[3],
                 'count': row[4], 'created_at': row[5]} for row in rows]

    def load_recognition(self, record_id: int) -> Dict[str, Any]:
        """读取一条识别历史（含书名明细）。记录不存在时抛 KeyError。"""
        with self._lock:
            row = self._conn.execute(
                'SELECT id,kind,title,source,books,payload,count,created_at'
                ' FROM recognition_history WHERE id=?', (int(record_id),)).fetchone()
        if row is None:
            raise KeyError('识别历史不存在')
        try:
            items = json.loads(row[4] or '[]')
        except ValueError:
            items = []
        try:
            payload = json.loads(row[5] or '{}')
        except ValueError:
            payload = {}
        books = [item for item in items if isinstance(item, dict) and str(item.get('title') or '').strip()]
        return {'id': row[0], 'kind': row[1], 'title': row[2], 'source': row[3],
                'books': books, 'payload': payload if isinstance(payload, dict) else {},
                'count': row[6], 'created_at': row[7]}

    def delete_recognition(self, record_id: int) -> None:
        with self._lock, self._conn:
            self._conn.execute('DELETE FROM recognition_history WHERE id=?', (int(record_id),))

    def update_recognition(self, record_id: int, *, books=None,
                           payload: Optional[Dict[str, Any]] = None,
                           title: Optional[str] = None) -> bool:
        """补写已有记录（匹配结果通常在识别之后才产生）。只改传入的列。"""
        sets, args = [], []
        if books is not None:
            rows = _recognition_rows(books)
            sets += ['books=?', 'count=?']
            args += [json.dumps(rows, ensure_ascii=False), len(rows)]
        if payload is not None:
            sets.append('payload=?')
            args.append(json.dumps(payload, ensure_ascii=False) if payload else '')
        if title is not None:
            sets.append('title=?')
            args.append(str(title)[:200])
        if not sets:
            return False
        args.append(int(record_id))
        with self._lock, self._conn:
            cursor = self._conn.execute(
                'UPDATE recognition_history SET ' + ','.join(sets) + ' WHERE id=?', args)
        return bool(cursor.rowcount)

    def recognition_payloads(self, kind: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        """只取 id 与 payload（清理照片副本用），避免列表取出全部书名。"""
        sql = 'SELECT id,payload FROM recognition_history'
        args: List[Any] = []
        if kind:
            sql += ' WHERE kind=?'
            args.append(str(kind))
        sql += ' ORDER BY created_at DESC, id DESC LIMIT ?'
        args.append(max(1, int(limit)))
        with self._lock:
            rows = self._conn.execute(sql, args).fetchall()
        result = []
        for row in rows:
            try:
                payload = json.loads(row[1] or '{}')
            except ValueError:
                payload = {}
            result.append({'id': row[0], 'payload': payload if isinstance(payload, dict) else {}})
        return result

    def library_groups(self, field: str, *, limit: int = 500) -> List[Dict[str, Any]]:
        """按作者或出版年分组统计书库（评审 §4.3：图书管理工具最常被要求的维度）。

        field 只接受白名单，避免把任意列名拼进 SQL。空值归到“未填写”一组。
        """
        column = {"author": "author", "year": "year", "publisher": "publisher", "extension": "extension"}.get(field)
        if column is None:
            raise ValueError("不支持的分组字段：%s" % field)
        with self._lock:
            rows = self._conn.execute(
                "SELECT CASE WHEN TRIM(COALESCE(%s,''))='' THEN '' ELSE %s END AS grp, "
                "COUNT(*) AS total, COALESCE(SUM(favorite),0) AS favorites "
                "FROM downloads GROUP BY grp ORDER BY total DESC, grp ASC LIMIT ?" % (column, column),
                (max(1, int(limit)),)).fetchall()
        return [{"group": row["grp"], "total": int(row["total"]), "favorites": int(row["favorites"])}
                for row in rows]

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
            self._revision += 1

    def history_rows(self, entry_ids) -> List[Dict[str, Any]]:
        """取出历史记录的完整原始行（含 id），供“撤销删除”原样写回。"""
        ids = [int(i) for i in entry_ids]
        if not ids:
            return []
        with self._lock:
            cursor = self._conn.execute("SELECT * FROM history WHERE id IN (%s)" % ",".join("?" * len(ids)), ids)
            names = [column[0] for column in cursor.description]
            return [dict(zip(names, row)) for row in cursor.fetchall()]

    def restore_history(self, rows) -> int:
        """把 history_rows 取出的行原样写回（同一 id 已存在时跳过）。"""
        rows = [dict(row) for row in rows or [] if row]
        if not rows:
            return 0
        restored = 0
        with self._lock:
            for row in rows:
                names = list(row)
                cursor = self._conn.execute("INSERT OR IGNORE INTO history(%s) VALUES(%s)" % (
                    ",".join(names), ",".join("?" * len(names))), [row[name] for name in names])
                restored += cursor.rowcount or 0
            self._conn.commit()
            self._revision += 1
        return restored

    def clear_history(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM history")
            self._conn.commit()
            self._revision += 1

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

    def prune_tasks(self, keep_completed: int = 200, keep_failed: int = 200) -> int:
        """限制已结束任务的数量，避免 tasks 表无限增长。返回删除条数。

        completed/cancelled/skipped：只留最近 keep_completed 条；
        failed：保留最近 keep_failed 条（失败任务可重试、要看原因，但也不能无限堆）；
        record_pending 必须保留：它代表“文件已保存、记录待修复”，删了会丢失修复入口。
        """
        with self._lock:
            finished = self._conn.execute(
                """DELETE FROM tasks WHERE task_id IN (
                       SELECT task_id FROM tasks
                       WHERE status IN ('completed','cancelled','skipped')
                       ORDER BY updated_at DESC LIMIT -1 OFFSET ?)""",
                (max(0, int(keep_completed)),))
            failed = self._conn.execute(
                """DELETE FROM tasks WHERE task_id IN (
                       SELECT task_id FROM tasks
                       WHERE status='failed'
                       ORDER BY updated_at DESC LIMIT -1 OFFSET ?)""",
                (max(0, int(keep_failed)),))
            self._conn.commit()
            return max(0, finished.rowcount) + max(0, failed.rowcount)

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
