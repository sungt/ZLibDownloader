# -*- coding: utf-8 -*-
"""关注作者 / 关键词：定时检查网站上是否出现了新书。

每条关注保存在 Settings.watches 里（普通 dict，便于 JSON 存取）：
    id, name, query, language, interval_hours, auto_queue, enabled,
    last_checked（"YYYY-MM-DD HH:MM:SS"）, last_new（上次发现的新书数）, known（已见过的书目键，最多 KNOWN_LIMIT 条）

第一次检查只记录“基线”（当前已有的书），不提醒；之后出现基线里没有的书才算新书。
本模块不联网、不依赖 Tk：检索由调用方完成后把结果交给 diff_books。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Tuple

KNOWN_LIMIT = 500
INTERVAL_CHOICES = (6, 12, 24, 72, 168)       # 小时：6 小时 / 半天 / 每天 / 三天 / 每周
DEFAULT_INTERVAL = 24
MAX_WATCHES = 50
STAMP = "%Y-%m-%d %H:%M:%S"


def interval_label(hours: int) -> str:
    return {6: "每 6 小时", 12: "每 12 小时", 24: "每天", 72: "每 3 天", 168: "每周"}.get(int(hours), "每 %d 小时" % int(hours))


def book_key(book) -> str:
    return "%s:%s" % (getattr(book, "id", ""), getattr(book, "hash", "") or "")


def normalize_watch(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    query = str(raw.get("query") or "").strip()
    if not query:
        return None
    try:
        interval = int(raw.get("interval_hours") or DEFAULT_INTERVAL)
    except (TypeError, ValueError):
        interval = DEFAULT_INTERVAL
    try:
        last_new = max(0, int(raw.get("last_new") or 0))
    except (TypeError, ValueError):
        last_new = 0
    known = [str(item) for item in (raw.get("known") or []) if item][-KNOWN_LIMIT:]
    return {
        "id": str(raw.get("id") or uuid.uuid4().hex[:10]),
        "name": str(raw.get("name") or query).strip()[:60],
        "query": query[:200],
        "language": str(raw.get("language") or ""),
        "interval_hours": max(1, min(24 * 30, interval)),
        "auto_queue": bool(raw.get("auto_queue", False)),
        "enabled": bool(raw.get("enabled", True)),
        "last_checked": str(raw.get("last_checked") or ""),
        "last_new": last_new,
        "last_error": str(raw.get("last_error") or "")[:200],
        "known": known,
    }


def normalize_watches(raw: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    result, seen = [], set()
    for item in raw:
        watch = normalize_watch(item)
        if watch is None or watch["id"] in seen:
            continue
        seen.add(watch["id"])
        result.append(watch)
    return result[:MAX_WATCHES]


def new_watch(query: str, *, name: str = "", language: str = "", interval_hours: int = DEFAULT_INTERVAL,
              auto_queue: bool = False) -> Dict[str, Any]:
    watch = normalize_watch({"query": query, "name": name or query, "language": language,
                             "interval_hours": interval_hours, "auto_queue": auto_queue})
    if watch is None:
        raise ValueError("关注的关键词不能为空")
    return watch


def find_same(watches: Iterable[Dict[str, Any]], query: str, language: str = "") -> Optional[Dict[str, Any]]:
    query = (query or "").strip().lower()
    for watch in watches:
        if watch["query"].strip().lower() == query and watch.get("language", "") == (language or ""):
            return watch
    return None


def _parse(stamp: str) -> Optional[datetime]:
    try:
        return datetime.strptime(stamp, STAMP)
    except (TypeError, ValueError):
        return None


def is_due(watch: Dict[str, Any], now: Optional[datetime] = None) -> bool:
    if not watch.get("enabled", True):
        return False
    last = _parse(watch.get("last_checked", ""))
    if last is None:
        return True
    return (now or datetime.now()) - last >= timedelta(hours=int(watch.get("interval_hours") or DEFAULT_INTERVAL))


def next_check_text(watch: Dict[str, Any], now: Optional[datetime] = None) -> str:
    if not watch.get("enabled", True):
        return "已暂停"
    last = _parse(watch.get("last_checked", ""))
    if last is None:
        return "即将检查"
    due = last + timedelta(hours=int(watch.get("interval_hours") or DEFAULT_INTERVAL))
    now = now or datetime.now()
    if due <= now:
        return "即将检查"
    return due.strftime("%m-%d %H:%M")


def diff_books(watch: Dict[str, Any], books, *, now: Optional[datetime] = None) -> Tuple[list, Dict[str, Any]]:
    """比对一次检索结果：返回 (新书列表, 更新后的关注)。第一次检查只建立基线，新书列表为空。"""
    updated = dict(watch)
    known = list(watch.get("known") or [])
    known_set = set(known)
    baseline = not watch.get("last_checked") and not known
    fresh = []
    for book in books:
        key = book_key(book)
        if key in known_set:
            continue
        known_set.add(key)
        known.append(key)
        if not baseline:
            fresh.append(book)
    updated["known"] = known[-KNOWN_LIMIT:]
    updated["last_checked"] = (now or datetime.now()).strftime(STAMP)
    updated["last_new"] = len(fresh)
    updated["last_error"] = ""
    return fresh, updated


def mark_error(watch: Dict[str, Any], error: str, *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """检查失败：记下原因并把下一次检查推迟到正常间隔之后（避免网络异常时反复请求）。"""
    updated = dict(watch)
    updated["last_checked"] = (now or datetime.now()).strftime(STAMP)
    updated["last_error"] = str(error or "")[:200]
    return updated
