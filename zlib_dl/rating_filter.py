# -*- coding: utf-8 -*-
"""按豆瓣评分排序与筛选（搜索结果、最近收录、书库共用；不依赖 Tk）。

评分是异步查到的，同一时刻有三种书：
- 已知有分（如 8.6）；
- 已知没有分（豆瓣暂无评分，或豆瓣上没找到）；
- 还不知道（尚未查询，或查询受限）。
“豆瓣≥X”筛选去掉前两种里不达标的书，**还不知道的先保留**（评分到了会自动重新筛选），
排序时有分的按分数排在前面，其余保持原顺序排在后面。
"""

from __future__ import annotations

from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .services.douban import _TEXT_CACHE, display_text, rating_key

ANY_LABEL = "评分不限"
RATING_CHOICES = (ANY_LABEL, "豆瓣≥6", "豆瓣≥7", "豆瓣≥7.5", "豆瓣≥8", "豆瓣≥8.5", "豆瓣≥9")
SORT_LABEL = "豆瓣评分"

# (是否已知, 分数或 None)
Rating = Tuple[bool, Optional[float]]


def threshold(label: Any) -> float:
    """“豆瓣≥7.5” → 7.5；“评分不限”或无法识别 → 0。"""
    text = str(label or "")
    if "≥" not in text:
        return 0.0
    try:
        return max(0.0, min(10.0, float(text.split("≥", 1)[1])))
    except ValueError:
        return 0.0


def parse_value(text: Any) -> Optional[float]:
    try:
        value = float(str(text or "").strip())
    except ValueError:
        return None
    return value if 0 < value <= 10 else None


def cached_rating(title: Any, author: Any = "") -> Rating:
    """本次运行已拿到的评分（列表行显示用的同一份缓存）。"""
    key = rating_key(title, author)
    if not key or key not in _TEXT_CACHE:
        return False, None
    return True, parse_value(_TEXT_CACHE[key])


def ratings_from_db(db, items: Iterable[Tuple[Any, Any]], *, ttl_check: Optional[Callable[[Dict], bool]] = None) -> Dict[str, Rating]:
    """书库等整表场景：直接读 SQLite 评分缓存（行未显示过也能参与排序/筛选）。返回 rating_key → Rating。"""
    keys = [rating_key(title, author) for title, author in items]
    keys = [key for key in keys if key]
    records = db.douban_ratings(keys) if keys else {}
    result: Dict[str, Rating] = {}
    for key in keys:
        if key in _TEXT_CACHE:
            result[key] = (True, parse_value(_TEXT_CACHE[key]))
        elif key in records and (ttl_check is None or ttl_check(records[key])):
            result[key] = (True, parse_value(display_text(records[key])))
        else:
            result[key] = (False, None)
    return result


def passes(rating: Rating, minimum: float) -> bool:
    known, value = rating
    if minimum <= 0 or not known:
        return True
    return value is not None and value >= minimum


def filter_items(items: List[Any], minimum: float, rating_of: Callable[[Any], Rating]) -> Tuple[List[Any], int]:
    """返回（保留的项目，去掉的数量）。"""
    if minimum <= 0:
        return list(items), 0
    kept = [item for item in items if passes(rating_of(item), minimum)]
    return kept, len(items) - len(kept)


def sort_items(items: List[Any], rating_of: Callable[[Any], Rating], *, descending: bool = True) -> List[Any]:
    """有分的按分数排序（同分保持原顺序），没分/未知的保持原顺序排在后面。"""
    rated, rest = [], []
    for item in items:
        value = rating_of(item)[1]
        (rated if value is not None else rest).append((value, item))
    rated.sort(key=lambda pair: pair[0], reverse=descending)
    return [item for _, item in rated] + [item for _, item in rest]


def book_rating(book: Any) -> Rating:
    if isinstance(book, dict):
        return cached_rating(book.get("title"), book.get("author"))
    return cached_rating(getattr(book, "title", ""), getattr(book, "author", ""))
