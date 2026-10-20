# -*- coding: utf-8 -*-
"""搜索服务：EAPI 搜索 + 简繁二次判定 + 短时缓存 + 语言筛选。

搜索无需登录（真实 API 验证），因此即使没有账户也可用；有账户时优先用
调度器选出的账户，配额/会话状态与下载共用一套逻辑。
"""

from __future__ import annotations

from typing import Callable, Dict, List, Optional, Sequence
import threading
import time

from .. import config
from ..cache import SearchCache, search_cache_key
from ..client import ZLibraryClient
from ..errors import ZlibError
from ..health import SEARCH
from .. import errors as error_kinds
from ..language import classify_language, matches_filter
from ..logs import log
from ..models import Book, SearchPage, Settings


class SearchService:
    def __init__(self, *, accounts=None, cache: Optional[SearchCache] = None,
                 settings_provider: Optional[Callable[[], Settings]] = None,
                 anonymous_client: Optional[ZLibraryClient] = None,
                 client_factory: Optional[Callable[..., ZLibraryClient]] = None) -> None:
        self.accounts = accounts
        self.cache = cache
        self._settings_provider = settings_provider or Settings
        self._anonymous = anonymous_client
        self._client_factory = client_factory
        self._client_guard = threading.RLock()

    def _settings(self) -> Settings:
        return self._settings_provider()

    # —— 客户端选择 ——

    def _anonymous_client(self) -> ZLibraryClient:
        with self._client_guard:
            if self._anonymous is None:
                settings = self._settings()
                domain = settings.domain or config.env_domain() or config.DEFAULT_DOMAIN
                factory = self._client_factory or ZLibraryClient
                self._anonymous = factory(domain=domain, proxy=settings.proxy,
                                          timeout=settings.network_timeout)
            self._anonymous.network_observer = getattr(self, "network_observer", None)
            return self._anonymous

    def client_for(self, account=None) -> ZLibraryClient:
        if account is not None and self.accounts is not None:
            return self.accounts.client_for(account)
        if self.accounts is not None:
            selected = self.accounts.select_available_account()
            if selected is not None:
                return self.accounts.client_for(selected)
        return self._anonymous_client()

    # —— 搜索 ——

    def search(self, query: str, *, page: int = 1, limit: int = config.SEARCH_PAGE_SIZE,
               exact: bool = False, year_from: int = 0, year_to: int = 0,
               languages: Optional[Sequence[str]] = None, extensions: Optional[Sequence[str]] = None,
               order: str = "", language_filter: str = "", force: bool = False,
               account=None, offline: bool = False) -> SearchPage:
        query = (query or "").strip()
        if not query and not (year_from or year_to or extensions or languages):
            raise ValueError("搜索关键词为空")
        settings = self._settings()
        wanted = language_filter or settings.language_filter or config.LANGUAGE_ALL
        # 显式传入的服务端条件优先；普通界面的语言选项也必须作用于服务器分页。
        if languages is None:
            api_language = config.LANGUAGE_API_NAMES.get(wanted)
            languages = [api_language] if api_language else []
            if wanted in (config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT):
                # Chinese 元数据不能可靠区分简繁，服务端先取中文，再保留二次判定。
                languages = ["chinese", "traditional chinese"]
        else:
            languages = list(languages)
        use_cache = bool(self.cache) and settings.cache_enabled and not force
        key = search_cache_key(kind="search-server-language-v3", q=query, page=page, limit=limit, exact=exact,
                               year_from=year_from, year_to=year_to,
                               languages=list(languages or []), extensions=list(extensions or []),
                               order=order or None, language=wanted)
        if use_cache or offline:
            cached = self.cache.get(key, ttl_seconds=10 ** 10 if offline else settings.search_cache_ttl) if self.cache else None
            if cached is not None:
                cached_page = SearchPage.from_dict(cached)
                cached_page.from_cache = True
                log.debug("搜索命中缓存：「%s」第 %d 页", query, page)
                return cached_page
        if offline:
            raise ValueError("该搜索条件和页码没有离线缓存，请联网搜索一次，或选择已有的最近搜索")

        client = self.client_for(account)
        started = time.monotonic()
        try:
            result = client.search(query, page=page, limit=limit, exact=exact,
                                   year_from=year_from, year_to=year_to,
                                   languages=languages, extensions=extensions, order=order)
        except ZlibError as exc:
            if error_kinds.is_domain_error(exc) or error_kinds.is_network_error(exc):
                self._record_search_outcome(getattr(client, "domain", ""), False, exc=exc)
            raise
        else:
            self._record_search_outcome(getattr(client, "domain", ""), True,
                                        latency_ms=int((time.monotonic() - started) * 1000))
        result.received_count = len(result.books)
        self.classify_books(result.books)
        api_language = config.LANGUAGE_API_NAMES.get(wanted)
        self._apply_filter(result, wanted, allow_unreported_language=bool(api_language and api_language in languages))
        if self.cache and settings.cache_enabled:
            self.cache.put(key, result.to_dict())
        return result

    # —— 语言分类与筛选 ——

    def _record_search_outcome(self, domain: str, ok: bool, *, latency_ms: int = 0,
                               exc: Optional[BaseException] = None) -> None:
        """把搜索请求结果回写到域名健康状态（熔断与诊断依据）。"""
        accounts = self.accounts
        manager = getattr(accounts, "domain_manager", None) if accounts is not None else None
        recorder = getattr(manager, "record_outcome", None) if manager is not None else None
        if recorder is None or not domain:
            return
        try:
            recorder(domain, SEARCH, ok, latency_ms=latency_ms, exc=exc)
        except Exception as error:  # noqa: BLE001 - 诊断记录不能影响搜索
            log.debug("记录搜索健康状态失败：%s", error)

    @staticmethod
    def classify_books(books: List[Book]) -> List[Book]:
        for book in books:
            if not book.language_classified:
                book.language_classified = classify_language(
                    book.language, title=book.title, description=book.description,
                    publisher=book.publisher, author=book.author)
        return books

    @staticmethod
    def _apply_filter(page: SearchPage, wanted: str, *, allow_unreported_language: bool = False) -> SearchPage:
        if wanted and wanted != config.LANGUAGE_ALL:
            def keep(book):
                if matches_filter(book.language_classified, wanted):
                    return True
                if not book.language and allow_unreported_language:
                    return wanted not in (config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT) or book.language_classified == config.LANGUAGE_OTHER
                return False
            page.books = [book for book in page.books if keep(book)]
        return page

    # —— 排序（本地）——

    @staticmethod
    def group_versions(books: List[Book], preference: Optional[List[str]] = None) -> List[List[Book]]:
        """把同一本书（书名 + 作者相同）的不同文件归为一组，保持首次出现的顺序。

        每组第一个是代表版本：按格式偏好（默认 EPUB 优先）挑选，同格式时保留网站排序靠前者。
        括号内容（如“修订版”）保留在比较键中，不同版次不会被合并。
        """
        import unicodedata
        order = [str(ext).lower() for ext in (preference or ["EPUB"]) if str(ext).strip()]
        if "epub" not in order:
            order.insert(0, "epub")

        def norm(text):
            text = unicodedata.normalize("NFKC", str(text or "")).lower()
            return "".join(ch for ch in text if ch.isalnum() or ch in "()（）[]【】")

        groups: Dict[tuple, List[Book]] = {}
        sequence = []
        for book in books:
            title = norm(book.title)
            key = (title, norm(book.author)) if title else ("#id", book.id, book.hash)
            if key not in groups:
                groups[key] = []
                sequence.append(key)
            groups[key].append(book)

        def rank(book):
            extension = (book.extension or "").strip().lstrip(".").lower()
            return order.index(extension) if extension in order else len(order)

        result = []
        for key in sequence:
            versions = groups[key]
            best = min(range(len(versions)), key=lambda i: (rank(versions[i]), i))
            result.append([versions[best]] + versions[:best] + versions[best + 1:])
        return result

    @staticmethod
    def sort_books(books: List[Book], sort_key: str, *, reverse: Optional[bool] = None, secondary: str = "title") -> List[Book]:
        aliases = {"书名": "title", "作者": "author", "出版社": "publisher", "年份": "year",
                   "语言": "language", "格式": "extension", "format": "extension", "大小": "size",
                   "book id": "book_id", "id": "book_id", "豆瓣评分": "douban_rating", "评分": "douban_rating"}
        key = (sort_key or "").strip().lower()
        key = aliases.get(key, key)
        if key == "douban_rating":
            from ..rating_filter import book_rating, sort_items
            return sort_items(list(books), book_rating, descending=True if reverse is None else reverse)
        descending = key in ("year", "size") if reverse is None else reverse
        if key not in ("title", "author", "publisher", "language", "hash", "extension", "year", "size", "book_id"):
            return list(books)
        def value(book):
            if key == "size":
                return book.filesize if book.filesize > 0 else None
            if key == "year":
                return int(book.year) if str(book.year).isdigit() and int(book.year) > 0 else None
            if key == "book_id":
                return (0, int(book.id)) if str(book.id).isdigit() else ((1, book.id.casefold()) if book.id else None)
            text = str(getattr(book, key) or "").strip().lstrip('.') if key == "extension" else str(getattr(book, key) or "").strip()
            return text.casefold() or None
        present = [book for book in books if value(book) is not None]
        missing = [book for book in books if value(book) is None]
        present.sort(key=lambda b: b.filesize if secondary == "size" else b.title.casefold())
        present.sort(key=value, reverse=descending)
        return present + missing

    def close(self) -> None:
        with self._client_guard:
            if self._anonymous is not None:
                self._anonymous.close()
                self._anonymous = None
