# -*- coding: utf-8 -*-
"""新书：按出版年份及语言过滤。

网站按书目 ID（上传顺序）倒序返回，但书要审核通过后才出现在列表里：上传早、审核晚的书 ID 较小，
会插在中间，看上去“新书排在后面”。这里在本地记录每本书第一次出现的时间：
之前某次列表能证明它当时还没出现（ID 落在那页范围内或高于第 1 页最上面一本，语言与年份也符合，却不在其中），
就说明它是那之后才出现的新书。本页按“首次发现、确认未出现”的时间新→旧排列，其余保持网站顺序。
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from .. import config
from ..cache import SearchCache, search_cache_key
from ..language import matches_filter
from ..logs import log
from ..models import Book, SearchPage, Settings, normalize_year
from .search import SearchService


def seconds_until_midnight(now: Optional[datetime] = None) -> int:
    now = now or datetime.now()
    tomorrow = datetime(now.year, now.month, now.day) + timedelta(days=1)
    return max(60, int((tomorrow - now).total_seconds()))


# 自动刷新“连续无新书就放慢”：每次翻倍，接近上限时直接到上限；有新书立即回到用户设置的间隔
IDLE_INTERVAL_CAP = 30


def adaptive_interval(base_minutes: int, idle_streak: int) -> int:
    """用户设定 base 分钟、已连续 idle_streak 次自动刷新没有新书时，下一次应隔多少分钟。

    base=3：3 → 6 → 12 → 30；base=10：10 → 20 → 30；base 已 ≥ 30 时保持 base 不变。
    """
    base = max(0, int(base_minutes or 0))
    if base <= 0:
        return 0
    cap = max(base, IDLE_INTERVAL_CAP)
    minutes = base * (2 ** max(0, min(int(idle_streak or 0), 10)))
    if minutes >= cap * 0.75:
        return cap
    return minutes


class NewBookService:
    def __init__(self, *, accounts=None, cache: Optional[SearchCache] = None,
                 settings_provider: Optional[Callable[[], Settings]] = None,
                 search_service: Optional[SearchService] = None, db=None) -> None:
        self.cache = cache
        self.db = db
        self._arrivals: Dict[str, Tuple[float, float]] = {}
        self._seeded = False
        self._settings_provider = settings_provider or Settings
        self._search = search_service or SearchService(accounts=accounts, settings_provider=settings_provider)

    def fetch_today(self, *, force: bool = False, language_filter: str = "",
                    account=None, page: int = 1, year_from: Optional[int] = None,
                    year_to: Optional[int] = None, languages=None, offline: bool = False,
                    source: str = "manual", limit: int = config.SEARCH_PAGE_SIZE) -> SearchPage:
        settings = self._settings_provider()
        today = date.today()
        start = today.year - 1 if year_from is None else int(year_from)
        end = today.year if year_to is None else int(year_to)
        if not 1 <= start <= end <= 9999:
            raise ValueError("请输入有效的出版年份范围，起始年份不能大于结束年份")
        page = max(1, int(page))
        limit = max(1, min(50, int(limit or config.SEARCH_PAGE_SIZE)))
        wanted = language_filter or config.LANGUAGE_ALL
        if languages is not None:
            codes = list(dict.fromkeys(languages))
            if not codes or any(code not in config.LANGUAGE_API_NAMES for code in codes):
                raise ValueError("请选择至少一种支持的语言")
            languages = list(dict.fromkeys(config.LANGUAGE_API_NAMES[code] for code in codes))
            wanted = config.LANGUAGE_ALL if len(codes) > 1 else codes[0]
        elif wanted == config.LANGUAGE_ALL:
            languages = ["chinese", "traditional chinese"]
        elif wanted in config.LANGUAGE_API_NAMES:
            languages = [config.LANGUAGE_API_NAMES[wanted]]
        else:
            raise ValueError("不支持的新书语言，请选择列表中的语言")
        key = search_cache_key(kind="newbooks-filtered-v3", day=today.isoformat(), page=page, limit=limit,
                               year_from=start, year_to=end, languages=languages, language=wanted, order="date")
        use_cache = bool(self.cache) and settings.cache_enabled
        if (use_cache and not force) or offline:
            cached = self.cache.get(key, ttl_seconds=10 ** 10 if offline else seconds_until_midnight()) if self.cache else None
            if cached is not None:
                result = SearchPage.from_dict(cached)
                result.from_cache = True
                self._order_by_arrival(result)
                return result
        if offline:
            raise ValueError("这些年份、语言和页码没有当天的离线缓存，请先联网获取")

        client = self._search.client_for(account)
        # 浏览筛选必须省略 message，发送空字符串会被接口拒绝。
        result = client.search("", page=page, limit=limit,
                               year_from=start, year_to=end, languages=languages, order="date")
        result.received_count = len(result.books)
        self._search.classify_books(result.books)
        self._search._apply_filter(result, wanted)
        when = time.time()
        new_ids = self._observe(result.books, languages=languages, wanted=wanted, year_from=start, year_to=end,
                                when=when, top=page == 1)
        # 只把“能确认此前尚未出现”的书算作新书：第一次刷新时全部书目都还没有记录，不应该响成一片
        fresh = [book for book in result.books if (new_ids.get(book.id) or (0.0, 0.0))[1] > 0]
        result.new_count = len(fresh)
        result.new_titles = [book.title for book in fresh if book.title]
        result.new_ids = [str(book.id) for book in fresh]
        self._order_by_arrival(result)
        self._record_refresh(result, new_ids=new_ids, when=when, source=source, year_from=start, year_to=end,
                             languages=languages, wanted=wanted)
        label = " + ".join(config.LANGUAGE_LABELS[c] for c in codes) if 'codes' in locals() else (
            "简繁中文" if wanted == config.LANGUAGE_ALL else config.LANGUAGE_LABELS[wanted])
        result.query = "%d–%d 年%s新书（按新增时间）" % (start, end, label)
        if use_cache:
            self.cache.put(key, result.to_dict())
        log.info("新书：%s，%d–%d，第 %d 页，%d 本", label, start, end, page, len(result.books))
        return result

    # —— 首次发现时间与“新到”排序 ——

    def arrival(self, book_id: str) -> Optional[Tuple[float, float]]:
        """(首次发现时间, 确认此前尚未出现的时间；0 = 无从判断)；未记录返回 None。"""
        return self._arrivals.get(str(book_id))

    def _order_by_arrival(self, result: SearchPage) -> None:
        if self.db is None or not result.books:
            return
        try:
            self._seed_from_cache()
            found = self.db.newbook_arrivals([b.id for b in result.books])
        except Exception as exc:  # noqa: BLE001 - 排序只是增强，失败时保留网站顺序
            log.warning("读取首次发现时间失败：%s", exc)
            return
        self._arrivals.update(found)
        result.books = order_by_arrival(result.books, found)

    def _observe(self, books: List[Book], *, languages, wanted: str, year_from: int, year_to: int, when: float,
                 top: bool) -> Dict[str, Tuple[float, float]]:
        if self.db is None:
            return {}
        try:
            self._seed_from_cache()
            return record_observation(self.db, books, languages=languages, wanted=wanted,
                                      year_from=year_from, year_to=year_to, when=when, top=top)
        except Exception as exc:  # noqa: BLE001
            log.warning("记录收录首次发现时间失败：%s", exc)
            return {}

    def _record_refresh(self, result: SearchPage, *, new_ids, when: float, source: str,
                        year_from: int, year_to: int, languages, wanted: str) -> None:
        """把这次刷新写入本机记录：时间、来源、书目和当日/累计统计（失败不影响取书）。"""
        if self.db is None:
            return
        try:
            summary = self.db.record_newbook_refresh(
                refreshed_at=when, source=source, books=result.books, new_ids=new_ids,
                year_from=year_from, year_to=year_to, languages=languages or (), wanted=wanted,
                page=result.page, total_pages=result.total_pages, total_items=result.total_items)
        except Exception as exc:  # noqa: BLE001
            log.warning("写入收录刷新记录失败：%s", exc)
            return
        moment = datetime.fromtimestamp(when).strftime("%Y-%m-%d %H:%M:%S")
        log.info("最近收录刷新（%s）%s：成功，第 %d 页取到 %d 本（新出现 %d 本）；今日第 %d 次、共 %d 本；累计 %d 次、共 %d 本",
                 config.REFRESH_SOURCE_LABELS.get(source, source or "手动"), moment, result.page,
                 len(result.books), summary["new_count"], summary["today_count"], summary["today_books"],
                 summary["total_refreshes"], summary["total_books"])

    def _seed_from_cache(self) -> None:
        """首次使用时，用缓存里保存过的历次收录列表回放，立刻得到已有书目的首次发现时间。"""
        if self._seeded or self.db is None:
            return
        self._seeded = True
        if self.cache is None or not self.db.newbook_tracking_empty():
            return
        count = 0
        for parts, created_at, payload in self.cache.entries("newbooks"):
            books = [Book.from_dict(item) for item in payload.get("books") or [] if isinstance(item, dict)]
            if not books or not created_at:
                continue
            languages = parts.get("languages") or []
            record_observation(self.db, books, languages=languages, wanted=parts.get("language") or config.LANGUAGE_ALL,
                               year_from=int(parts.get("year_from") or 0), year_to=int(parts.get("year_to") or 0),
                               when=created_at, top=int(parts.get("page") or 1) == 1)
            count += 1
        if count:
            log.info("已用 %d 份收录缓存回放首次发现时间", count)


def _book_number(book: Book) -> int:
    try:
        return int(str(book.id))
    except (TypeError, ValueError):
        return 0


def _matches(book: Book, observation: dict) -> bool:
    """这本书是否符合那次列表的筛选（语言、本地语言判定、出版年份）。"""
    if observation["languages"] and (book.language or "").lower() not in observation["languages"]:
        return False
    wanted = observation["wanted"]
    if wanted and wanted != config.LANGUAGE_ALL and not matches_filter(book.language_classified, wanted):
        return False
    year = normalize_year(book.year)
    if not observation["year_from"]:
        return True
    return bool(year) and observation["year_from"] <= int(year) <= (observation["year_to"] or 9999)


def _absent_from(book: Book, observation: dict) -> bool:
    """那次列表能证明这本书当时还没出现：网站按 ID 倒序，ID 落在那页范围内（或高于第 1 页最上面一本）却不在其中。"""
    number = _book_number(book)
    inside = observation["low"] <= number <= observation["high"]
    above_top = observation["top"] and number > observation["high"]
    return (inside or above_top) and _matches(book, observation)


def record_observation(db, books: Iterable[Book], *, languages, wanted: str, year_from: int, year_to: int,
                       when: float, top: bool = True) -> Dict[str, Tuple[float, float]]:
    """写入一次列表观察；返回其中新出现书目的 (首次发现时间, 确认此前尚未出现的时间)。"""
    books = [b for b in books if _book_number(b)]
    if not books:
        return {}
    known = db.newbook_arrivals([b.id for b in books])
    fresh = [b for b in books if b.id not in known]
    numbers = [_book_number(b) for b in books]
    arrivals = {}
    if fresh:
        earlier = db.newbook_observations_before(when, min(_book_number(b) for b in fresh))
        for book in fresh:
            bounds = [obs["seen_at"] for obs in earlier if _absent_from(book, obs)]
            arrivals[book.id] = (when, max(bounds) if bounds else 0.0)
    db.record_newbook_observation(seen_at=when, languages=[str(x).lower() for x in languages or []], wanted=wanted,
                                  year_from=year_from, year_to=year_to, low=min(numbers), high=max(numbers),
                                  top=top, arrivals=arrivals)
    return arrivals


def order_by_arrival(books: List[Book], arrivals: Dict[str, Tuple[float, float]]) -> List[Book]:
    """新出现的书排在本页最前：按首次发现时间、再按“确认此前尚未出现”的时间，新→旧。

    无从判断出现时间的书（此前从未有列表覆盖到它）保持网站顺序，排在后面。
    """
    def is_new(book):
        return arrivals.get(book.id, (0.0, 0.0))[1] > 0
    fresh = [b for b in books if is_new(b)]
    if not fresh:
        return list(books)
    position = {id(b): index for index, b in enumerate(books)}
    fresh.sort(key=lambda b: (-arrivals[b.id][0], -arrivals[b.id][1], position[id(b)]))
    chosen = {id(b) for b in fresh}
    return fresh + [b for b in books if id(b) not in chosen]
