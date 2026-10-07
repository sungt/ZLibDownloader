# -*- coding: utf-8 -*-
"""新书：按出版年份及语言过滤，服务端按新增时间排序。"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Callable, Optional

from .. import config
from ..cache import SearchCache, search_cache_key
from ..logs import log
from ..models import SearchPage, Settings
from .search import SearchService


def seconds_until_midnight(now: Optional[datetime] = None) -> int:
    now = now or datetime.now()
    tomorrow = datetime(now.year, now.month, now.day) + timedelta(days=1)
    return max(60, int((tomorrow - now).total_seconds()))


class NewBookService:
    def __init__(self, *, accounts=None, cache: Optional[SearchCache] = None,
                 settings_provider: Optional[Callable[[], Settings]] = None,
                 search_service: Optional[SearchService] = None) -> None:
        self.cache = cache
        self._settings_provider = settings_provider or Settings
        self._search = search_service or SearchService(accounts=accounts, settings_provider=settings_provider)

    def fetch_today(self, *, force: bool = False, language_filter: str = "",
                    account=None, page: int = 1, year_from: Optional[int] = None,
                    year_to: Optional[int] = None, languages=None, offline: bool = False) -> SearchPage:
        settings = self._settings_provider()
        today = date.today()
        start = today.year - 1 if year_from is None else int(year_from)
        end = today.year if year_to is None else int(year_to)
        if not 1 <= start <= end <= 9999:
            raise ValueError("请输入有效的出版年份范围，起始年份不能大于结束年份")
        page = max(1, int(page))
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
        key = search_cache_key(kind="newbooks-filtered-v3", day=today.isoformat(), page=page,
                               year_from=start, year_to=end, languages=languages, language=wanted, order="date")
        use_cache = bool(self.cache) and settings.cache_enabled
        if (use_cache and not force) or offline:
            cached = self.cache.get(key, ttl_seconds=10 ** 10 if offline else seconds_until_midnight()) if self.cache else None
            if cached is not None:
                result = SearchPage.from_dict(cached)
                result.from_cache = True
                return result
        if offline:
            raise ValueError("这些年份、语言和页码没有当天的离线缓存，请先联网获取")

        client = self._search.client_for(account)
        # 浏览筛选必须省略 message，发送空字符串会被接口拒绝。
        result = client.search("", page=page, limit=config.SEARCH_PAGE_SIZE,
                               year_from=start, year_to=end, languages=languages, order="date")
        self._search.classify_books(result.books)
        self._search._apply_filter(result, wanted)
        label = " + ".join(config.LANGUAGE_LABELS[c] for c in codes) if 'codes' in locals() else (
            "简繁中文" if wanted == config.LANGUAGE_ALL else config.LANGUAGE_LABELS[wanted])
        result.query = "%d–%d 年%s新书（按新增时间）" % (start, end, label)
        if use_cache:
            self.cache.put(key, result.to_dict())
        log.info("新书：%s，%d–%d，第 %d 页，%d 本", label, start, end, page, len(result.books))
        return result
