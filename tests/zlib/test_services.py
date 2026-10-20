# -*- coding: utf-8 -*-
"""语言判定、缓存、搜索/今日新书服务单测。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest

from tests.zlib.fake_http import FakeResponse, FakeSession, json_response
from zlib_dl import config
from zlib_dl.cache import CoverCache, SearchCache, search_cache_key
from zlib_dl.client import ZLibraryClient
from zlib_dl.errors import HTTPStatusError
from zlib_dl.language import classify_language, detect_chinese_variant, matches_filter
from zlib_dl.models import Book, Settings
from zlib_dl.services.newbooks import NewBookService, seconds_until_midnight
from zlib_dl.services.search import SearchService

DOMAIN = "https://zlib.bz"

SIMPLIFIED_BOOK = {
    "id": 1, "hash": "aa", "title": "中国现代小说史", "author": "夏志清",
    "language": "Chinese", "extension": "epub", "filesize": 100,
    "description": "这是一部关于中国现代小说的书，讲述了文学的发展。", "publisher": "浙江人民出版社",
}
TRADITIONAL_BOOK = {
    "id": 2, "hash": "bb", "title": "中國現代小說史", "author": "夏志清",
    "language": "Chinese", "extension": "epub", "filesize": 100,
    "description": "這是一部關於中國現代小說的書，講述了文學的發展。", "publisher": "浙江人民出版社",
}
ENGLISH_BOOK = {
    "id": 3, "hash": "cc", "title": "Dune", "author": "Frank Herbert",
    "language": "English", "extension": "epub", "filesize": 100,
}


class LanguageTest(unittest.TestCase):
    def test_mainstream_languages_and_regional_codes_override_title_characters(self):
        groups = {
            config.LANGUAGE_EN: ("English", "en-US"),
            config.LANGUAGE_JA: ("Japanese", "ja-JP", "jpn", "日本語"),
            config.LANGUAGE_DE: ("German", "de_DE", "deu", "Deutsch"),
            config.LANGUAGE_FR: ("French", "fr-FR", "fra", "Français"),
            config.LANGUAGE_ES: ("Spanish", "es-ES", "spa", "Español"),
            config.LANGUAGE_KO: ("Korean", "ko-KR", "kor", "한국어"),
        }
        for code, names in groups.items():
            for name in names:
                with self.subTest(language=name):
                    classified = classify_language(name, title="国学中国學漢書體")
                    self.assertEqual(classified, code)
                    self.assertTrue(matches_filter(classified, code))
                    self.assertFalse(matches_filter(classified, config.LANGUAGE_ZH_HANS))

    def test_explicit_traditional_and_simplified_language_names(self):
        for language in ("Traditional Chinese", "Chinese (Traditional)", "繁體中文"):
            self.assertEqual(classify_language(language, title="简体标题"), config.LANGUAGE_ZH_HANT)
        self.assertEqual(classify_language("Simplified Chinese"), config.LANGUAGE_ZH_HANS)

    def test_variant_detection(self):
        self.assertEqual(detect_chinese_variant("这是一部中国现代小说史，讲述了发展"), config.LANGUAGE_ZH_HANS)
        self.assertEqual(detect_chinese_variant("這是一部中國現代小說史，講述了發展"), config.LANGUAGE_ZH_HANT)
        self.assertIsNone(detect_chinese_variant("模糊文段"))
        self.assertIsNone(detect_chinese_variant(""))

    def test_classify(self):
        self.assertEqual(classify_language("Chinese", title="中国现代小说"), config.LANGUAGE_ZH_HANS)
        self.assertEqual(classify_language("Chinese", title="中國現代小說"), config.LANGUAGE_ZH_HANT)
        self.assertEqual(classify_language("Chinese", title="人山海"), config.LANGUAGE_ZH_UNKNOWN)
        self.assertEqual(classify_language("English", title="Dune"), config.LANGUAGE_EN)
        self.assertEqual(classify_language("", title="Dune"), config.LANGUAGE_OTHER)
        self.assertEqual(classify_language("Russian", title="Война"), config.LANGUAGE_OTHER)

    def test_filter_keeps_undetermined_chinese(self):
        self.assertTrue(matches_filter(config.LANGUAGE_ZH_UNKNOWN, config.LANGUAGE_ZH_HANS))
        self.assertTrue(matches_filter(config.LANGUAGE_ZH_UNKNOWN, config.LANGUAGE_ZH_HANT))
        self.assertFalse(matches_filter(config.LANGUAGE_EN, config.LANGUAGE_ZH_HANS))
        self.assertTrue(matches_filter(config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANS))
        self.assertFalse(matches_filter(config.LANGUAGE_ZH_HANT, config.LANGUAGE_ZH_HANS))
        self.assertTrue(matches_filter(config.LANGUAGE_ALL, config.LANGUAGE_ALL))


class SearchCacheTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.cache = SearchCache(os.path.join(self._tmp.name, "c.db"), ttl_seconds=60)

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_put_get_expiry_clear(self):
        self.cache.put("k", {"v": 1})
        self.assertEqual(self.cache.get("k"), {"v": 1})
        self.assertIsNone(self.cache.get("k", ttl_seconds=0))
        self.assertIsNone(self.cache.get("missing"))
        self.cache.clear()
        self.assertIsNone(self.cache.get("k"))

    def test_prune(self):
        cache = SearchCache(os.path.join(self._tmp.name, "p.db"), max_entries=10)
        for index in range(30):
            cache.put("k%d" % index, {"v": index})
        self.assertLessEqual(cache.stats(), 10)
        cache.close()

    def test_key_is_stable_and_order_independent(self):
        self.assertEqual(search_cache_key(a=1, b="x"), search_cache_key(b="x", a=1))
        self.assertNotEqual(search_cache_key(a=1), search_cache_key(a=2))
        self.assertEqual(search_cache_key(a=1, empty=""), search_cache_key(a=1))


class CoverCacheTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.session = FakeSession()

    def tearDown(self):
        self._tmp.cleanup()

    def _png(self, size=200):
        return b"\x89PNG\r\n\x1a\n" + b"x" * size

    def test_download_and_reuse(self):
        self.session.add("GET", "https://covers.example/a.jpg",
                         FakeResponse(200, self._png(), {"Content-Type": "image/jpeg"}))
        cache = CoverCache(self._tmp.name, session=self.session)
        path = cache.get("https://covers.example/a.jpg")
        self.assertIsNotNone(path)
        self.assertTrue(os.path.exists(path))
        self.assertEqual(len(self.session.calls), 1)
        again = cache.get("https://covers.example/a.jpg")
        self.assertEqual(path, again)
        self.assertEqual(len(self.session.calls), 1, "第二次应命中缓存")

    def test_proxy_refused_falls_back_to_direct_for_a_while(self):
        """代理端口连不上时封面改为直连，并在一段时间内直接直连（接口能用、封面却全是占位图的回归）。"""
        import requests
        from unittest import mock

        class RefusingSession:
            calls = 0

            def get(self, url, **kwargs):
                RefusingSession.calls += 1
                raise requests.exceptions.ProxyError("Unable to connect to proxy 127.0.0.1:10815")
        direct = FakeSession()
        for name in ("d", "e"):
            direct.add("GET", "https://covers.example/%s.jpg" % name,
                       FakeResponse(200, self._png(), {"Content-Type": "image/jpeg"}))
        cache = CoverCache(self._tmp.name, session=RefusingSession())
        cache.proxy = "http://127.0.0.1:10815"
        with mock.patch.object(cache, "_direct", return_value=direct):
            self.assertIsNotNone(cache.get("https://covers.example/d.jpg"))
            self.assertIsNotNone(cache.get("https://covers.example/e.jpg"))
        self.assertEqual(RefusingSession.calls, 1, "确认代理不可用后不再每张都先试代理")
        self.assertEqual(len(direct.calls), 2)
        self.assertFalse(any("proxies" in (getattr(call, "kwargs", None) or {}) for call in direct.calls),
                         "直连请求不带代理参数")

    def test_direct_session_ignores_environment_proxy(self):
        cache = CoverCache(self._tmp.name)
        self.assertFalse(cache._direct().trust_env)
        self.assertIs(cache._direct(), cache._direct())

    def test_site_placeholder_cover_is_never_requested(self):
        cache = CoverCache(self._tmp.name, session=self.session)
        for url in ("/img/cover-not-exists.png", "https://z-lib.gd/img/cover-not-exists.png", "", "ftp://x/a.jpg"):
            self.assertIsNone(cache.get(url))
        self.assertEqual(self.session.calls, [], "无封面占位地址不发请求")
        self.assertFalse(CoverCache.usable_url("/img/cover-not-exists.png"))
        self.assertTrue(CoverCache.usable_url("https://covers.example/a.jpg"))

    def test_cooldown_depends_on_failure_kind(self):
        import time as real_time
        from types import SimpleNamespace
        from unittest import mock
        import zlib_dl.cache as cache_module
        self.session.add("GET", "https://covers.example/gone.jpg", FakeResponse(404, b"", {}))
        self.session.add("GET", "https://covers.example/busy.jpg", FakeResponse(503, b"", {}))
        cache = CoverCache(self._tmp.name, session=self.session)
        clock = {"now": 1000.0}
        fake = SimpleNamespace(time=lambda: clock["now"], sleep=real_time.sleep, monotonic=real_time.monotonic)
        with mock.patch.object(cache_module, "time", fake):
            self.assertIsNone(cache.get("https://covers.example/gone.jpg"))
            self.assertIsNone(cache.get("https://covers.example/busy.jpg"))
            clock["now"] += 120
            calls = len(self.session.calls)
            cache.get("https://covers.example/gone.jpg")
            cache.get("https://covers.example/busy.jpg")
            self.assertEqual(len(self.session.calls), calls + 1, "404 当天不再请求，临时错误 1 分钟后可再试")

    def test_replace_retries_when_target_is_briefly_locked(self):
        from unittest import mock
        cache = CoverCache(self._tmp.name, session=self.session)
        tmp = os.path.join(self._tmp.name, "x.part")
        target = os.path.join(self._tmp.name, "x.jpg")
        with open(tmp, "wb") as handle:
            handle.write(self._png())
        real_replace = os.replace
        attempts = {"n": 0}

        def flaky(src, dst):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise PermissionError(32, "另一个程序正在使用此文件")
            return real_replace(src, dst)
        with mock.patch("zlib_dl.cache.os.replace", side_effect=flaky):
            self.assertTrue(cache._replace(tmp, target))
        self.assertTrue(os.path.isfile(target))
        self.assertEqual(attempts["n"], 3)

    def test_rejects_non_image_and_tiny(self):
        cache = CoverCache(self._tmp.name, session=self.session)
        self.session.add("GET", "https://covers.example/b.jpg",
                         FakeResponse(200, b"not an image" * 10, {"Content-Type": "text/html"}))
        self.assertIsNone(cache.get("https://covers.example/b.jpg"))
        self.session.add("GET", "https://covers.example/c.jpg",
                         FakeResponse(200, b"x", {"Content-Type": "image/jpeg"}))
        self.assertIsNone(cache.get("https://covers.example/c.jpg"))

    def test_failed_stream_cleans_part_file(self):
        def broken_chunks():
            yield b"x" * 100
            raise OSError("连接中断")

        self.session.add("GET", "https://covers.example/broken.jpg",
                         FakeResponse(200, b"", {"Content-Type": "image/jpeg"}, chunks=broken_chunks))
        cache = CoverCache(self._tmp.name, session=self.session)
        self.assertIsNone(cache.get("https://covers.example/broken.jpg"))
        self.assertEqual([name for name in os.listdir(self._tmp.name) if name.endswith(".part")], [],
                         "下载失败不应留下 .part 垃圾")

    def test_trim_is_throttled_but_eventually_runs(self):
        cache = CoverCache(self._tmp.name, session=self.session)
        calls = []
        original_trim = cache.trim

        def counting_trim():
            calls.append(1)
            return original_trim()

        cache.trim = counting_trim
        for name in ("a", "b", "c"):
            self.session.add("GET", "https://covers.example/%s.jpg" % name,
                             FakeResponse(200, self._png(), {"Content-Type": "image/jpeg"}))
        cache.get("https://covers.example/a.jpg")
        self.assertEqual(len(calls), 1)
        cache.get("https://covers.example/b.jpg")
        self.assertEqual(len(calls), 1, "间隔内不应重复扫描整个缓存目录")
        cache._last_trim -= CoverCache.TRIM_INTERVAL + 1
        cache.get("https://covers.example/c.jpg")
        self.assertEqual(len(calls), 2, "超过间隔后应再次清理")

    def test_trim_removes_stale_part_files(self):
        cache = CoverCache(self._tmp.name)
        stale = os.path.join(self._tmp.name, "stale.part")
        fresh = os.path.join(self._tmp.name, "fresh.part")
        for path in (stale, fresh):
            with open(path, "wb") as handle:
                handle.write(b"x")
        old = time.time() - CoverCache.PART_TTL - 10
        os.utime(stale, (old, old))
        cache.trim()
        self.assertFalse(os.path.exists(stale), "超期的 .part 应被清理")
        self.assertTrue(os.path.exists(fresh), "未超期的 .part 保留给正在进行的下载")


class SearchServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.session = FakeSession()
        self.session.add("POST", "/eapi/book/search", json_response({
            "success": 1,
            "books": [SIMPLIFIED_BOOK, TRADITIONAL_BOOK, ENGLISH_BOOK],
            "pagination": {"current": 1, "total_pages": 2, "total_items": 3},
        }))
        self.client = ZLibraryClient(domain=DOMAIN, session=self.session)
        self.cache = SearchCache(os.path.join(self._tmp.name, "s.db"))
        self.settings = Settings(cache_enabled=True, search_cache_ttl=300)
        self.service = SearchService(cache=self.cache, settings_provider=lambda: self.settings,
                                     anonymous_client=self.client)

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_search_classifies_languages(self):
        page = self.service.search("小说")
        classified = {b.id: b.language_classified for b in page.books}
        self.assertEqual(classified["1"], config.LANGUAGE_ZH_HANS)
        self.assertEqual(classified["2"], config.LANGUAGE_ZH_HANT)
        self.assertEqual(classified["3"], config.LANGUAGE_EN)

    def test_language_filter(self):
        page = self.service.search("小说", language_filter=config.LANGUAGE_ZH_HANS, force=True)
        self.assertEqual([b.id for b in page.books], ["1"])
        page = self.service.search("小说", language_filter=config.LANGUAGE_ZH_HANT, force=True)
        self.assertEqual([b.id for b in page.books], ["2"])
        page = self.service.search("小说", language_filter=config.LANGUAGE_ALL, force=True)
        self.assertEqual(len(page.books), 3)

    def test_cache_hit_and_force(self):
        first = self.service.search("小说")
        self.assertFalse(first.from_cache)
        second = self.service.search("小说")
        self.assertTrue(second.from_cache)
        self.assertEqual(len(self.session.calls), 1)
        self.service.search("小说", force=True)
        self.assertEqual(len(self.session.calls), 2)

    def test_cache_disabled_by_settings(self):
        self.settings.cache_enabled = False
        self.service.search("小说")
        self.service.search("小说")
        self.assertEqual(len(self.session.calls), 2)

    def test_sort_books(self):
        books = [Book(title="b", year="2000", filesize=5), Book(title="a", year="2010", filesize=9)]
        self.assertEqual([b.title for b in self.service.sort_books(books, "title")], ["a", "b"])
        self.assertEqual([b.title for b in self.service.sort_books(books, "size")], ["a", "b"])
        self.assertEqual([b.title for b in self.service.sort_books(books, "year")], ["a", "b"])

    def test_sort_size_format_and_numeric_id_in_both_directions(self):
        books = [Book(id="10", extension="PDF", filesize=900 * 1024),
                 Book(id="2", extension="epub", filesize=1024 * 1024),
                 Book(id="30", extension=".EPUB", filesize=20 * 1024)]
        def ids(key, reverse):
            return [b.id for b in self.service.sort_books(books, key, reverse=reverse)]
        self.assertEqual(ids("大小", False), ["30", "10", "2"])
        self.assertEqual(ids("大小", True), ["2", "10", "30"])
        self.assertEqual(ids("格式", False), ["2", "30", "10"])
        self.assertEqual(ids("格式", True), ["10", "2", "30"])
        self.assertEqual(ids("Book ID", False), ["2", "10", "30"])
        self.assertEqual([b.id for b in books], ["10", "2", "30"])


class FakeAccount:
    def __init__(self, client):
        self.record = type("R", (), {"id": "account_001"})()
        self._client = client

    @property
    def display_name(self):
        return "测试账户"


class NewBookServiceTest(unittest.TestCase):
    def test_six_languages_send_server_filters_preserve_books_and_separate_cache(self):
        session = FakeSession()
        foreign = [dict(ENGLISH_BOOK, id=str(index), language=api_name.title())
                   for index, (code, api_name) in enumerate(config.LANGUAGE_API_NAMES.items(), start=10)
                   if code not in (config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT)]
        session.add_json("POST", "/eapi/book/search", {
            "success": 1, "books": [SIMPLIFIED_BOOK, *foreign],
            "pagination": {"current": 2, "total_pages": 10, "total_items": 500},
        })
        client = ZLibraryClient(domain=DOMAIN, session=session)
        service = NewBookService(cache=self.cache, settings_provider=lambda: self.settings,
                                 search_service=SearchService(anonymous_client=client))
        expected = [(code, name) for code, name in config.LANGUAGE_API_NAMES.items()
                    if code not in (config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT)]
        self.assertEqual(len(expected), 6)
        for code, name in expected:
            with self.subTest(language=name):
                result = service.fetch_today(language_filter=code, page=2, year_from=2025, year_to=2026)
                self.assertFalse(result.from_cache)
                self.assertEqual(len(result.books), 1)
                self.assertEqual(result.books[0].language_classified, code)
                self.assertEqual((result.page, result.total_pages, result.total_items), (2, 10, 500))
                form = session.calls[-1].form()
                self.assertEqual(form["languages[]"], name)
                self.assertEqual(form["page"], "2")
                self.assertEqual(form["order"], "date")
                self.assertNotIn("message", form)
                self.assertIn(config.LANGUAGE_LABELS[code], result.query)
                cached = service.fetch_today(language_filter=code, page=2, year_from=2025, year_to=2026)
                self.assertTrue(cached.from_cache)
                self.assertEqual(cached.books[0].language_classified, code)
        self.assertEqual(len(session.calls), 6)
        with self.assertRaises(ValueError):
            service.fetch_today(language_filter="unknown-language")
        self.assertEqual(len(session.calls), 6)

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.session = FakeSession()
        self.session.add_json("POST", "/eapi/book/search", {
            "success": 1, "books": [SIMPLIFIED_BOOK, TRADITIONAL_BOOK],
            "pagination": {"current": 1, "total_pages": 3, "total_items": 102},
        })
        self.client = ZLibraryClient(domain=DOMAIN, session=self.session)

        class Accounts:
            def __init__(self, client):
                self.client = client

            def select_available_account(self):
                return FakeAccount(self.client)

            def client_for(self, account):
                return account._client

        self.accounts = Accounts(self.client)
        self.cache = SearchCache(os.path.join(self._tmp.name, "n.db"))
        self.settings = Settings(cache_enabled=True)
        self.service = NewBookService(accounts=self.accounts, cache=self.cache,
                                      settings_provider=lambda: self.settings)

    def tearDown(self):
        self.cache.close()
        self._tmp.cleanup()

    def test_fetch_and_classify(self):
        page = self.service.fetch_today()
        self.assertEqual(len(page.books), 2)
        self.assertEqual(page.books[0].language_classified, config.LANGUAGE_ZH_HANS)
        self.assertTrue(all(not b.date for b in page.books), "不能把获取日期伪装成加入时间")
        self.assertEqual(page.total_pages, 3)
        form = self.session.calls[-1].form()
        self.assertNotIn("message", form)
        self.assertEqual(form["order"], "date")
        self.assertEqual(form["languages[]"], ["chinese", "traditional chinese"])

    def test_filter_and_cache(self):
        page = self.service.fetch_today(language_filter=config.LANGUAGE_ZH_HANT)
        self.assertEqual([b.id for b in page.books], ["2"])
        cached = self.service.fetch_today(language_filter=config.LANGUAGE_ZH_HANT)
        self.assertTrue(cached.from_cache)
        self.assertEqual(len(self.session.calls), 1)
        self.service.fetch_today(language_filter=config.LANGUAGE_ZH_HANT, force=True)
        self.assertEqual(len(self.session.calls), 2)

    def test_can_browse_without_account(self):
        search = SearchService(anonymous_client=self.client)
        service = NewBookService(cache=self.cache, settings_provider=lambda: self.settings, search_service=search)
        self.assertEqual(len(service.fetch_today().books), 2)

    def test_cache_separates_year_language_and_page(self):
        self.service.fetch_today(year_from=2025, year_to=2026, page=1)
        self.service.fetch_today(year_from=2025, year_to=2026, page=2)
        self.service.fetch_today(year_from=2024, year_to=2026, page=1)
        self.service.fetch_today(year_from=2025, year_to=2026, page=1, language_filter=config.LANGUAGE_ZH_HANT)
        self.assertEqual(len(self.session.calls), 4)
        self.assertEqual(self.session.calls[1].form()["page"], "2")
        self.assertEqual(self.session.calls[2].form()["yearFrom"], "2024")
        self.assertEqual(self.session.calls[3].form()["languages[]"], "traditional chinese")
        self.assertTrue(self.service.fetch_today(year_from=2025, year_to=2026).from_cache)

    def test_invalid_year_does_not_request_server(self):
        with self.assertRaises(ValueError):
            self.service.fetch_today(year_from=2026, year_to=2025)
        self.assertFalse(self.session.calls)

    def test_api_failure_message(self):
        session = FakeSession()
        session.add("POST", "/eapi/book/search", FakeResponse(500, b"oops", {"Content-Type": "text/plain"}))
        client = ZLibraryClient(domain=DOMAIN, session=session)

        class Accounts:
            def select_available_account(self):
                return FakeAccount(client)

            def client_for(self, account):
                return client

        service = NewBookService(accounts=Accounts(), cache=self.cache,
                                 settings_provider=lambda: self.settings)
        with self.assertRaises(HTTPStatusError) as ctx:
            service.fetch_today(force=True)
        self.assertEqual(ctx.exception.status_code, 500)

    def test_seconds_until_midnight(self):
        from datetime import datetime

        remaining = seconds_until_midnight(datetime(2026, 10, 6, 23, 59, 30))
        self.assertGreaterEqual(remaining, 60)
        self.assertLessEqual(remaining, 120)


class SettingsToggleTest(unittest.TestCase):
    def test_search_only_undownloaded_default_and_normalization(self):
        self.assertFalse(Settings().search_only_undownloaded, "默认关闭，不改变现有用户行为")
        self.assertIn("search_only_undownloaded", Settings().to_dict())
        self.assertTrue(Settings.from_dict({"search_only_undownloaded": True}).search_only_undownloaded)
        self.assertFalse(Settings.from_dict({"search_only_undownloaded": 0}).search_only_undownloaded)
        self.assertFalse(Settings.from_dict({}).search_only_undownloaded)

    def test_page_sizes_default_and_normalization(self):
        """每页条数：默认值、白名单归一化、损坏值回落，并随设置序列化。"""
        self.assertEqual(Settings().page_sizes, dict(config.PAGE_SIZE_DEFAULTS))
        self.assertIn("page_sizes", Settings().to_dict())
        settings = Settings.from_dict({"page_sizes": {"search": 20, "newbooks": 999, "library": "abc"}})
        self.assertEqual(settings.page_sizes["search"], 20)
        self.assertEqual(settings.page_sizes["newbooks"], config.PAGE_SIZE_DEFAULTS["newbooks"])
        self.assertEqual(settings.page_sizes["library"], config.PAGE_SIZE_DEFAULTS["library"])
        self.assertEqual(settings.page_sizes["history"], config.PAGE_SIZE_DEFAULTS["history"])
        self.assertEqual(Settings.from_dict({"page_sizes": [1, 2]}).page_sizes, dict(config.PAGE_SIZE_DEFAULTS),
                         "非字典的脏数据回默认")
        self.assertEqual(Settings.from_dict({}).page_sizes, dict(config.PAGE_SIZE_DEFAULTS))

    def test_first_run_and_seen_version_normalization(self):
        """首启向导与更新亮点的记忆字段：默认值安全，脏数据类型不会抛错。"""
        self.assertFalse(Settings().first_run_done)
        self.assertEqual(Settings().seen_version, "")
        self.assertIn("first_run_done", Settings().to_dict())
        self.assertIn("seen_version", Settings().to_dict())
        settings = Settings.from_dict({"first_run_done": 1, "seen_version": 17})
        self.assertTrue(settings.first_run_done)
        self.assertEqual(settings.seen_version, "17")
        self.assertFalse(Settings.from_dict({"first_run_done": 0}).first_run_done)
        self.assertEqual(Settings.from_dict({}).seen_version, "")


class FirstRunDetectionTest(unittest.TestCase):
    """首次启动标志：只有真实启动（没注入 settings）且数据目录里没有 settings.json 才成立。"""

    def test_first_run_flag_only_when_settings_file_missing(self):
        from zlib_dl.context import AppContext
        from zlib_dl.storage import AppPaths
        with tempfile.TemporaryDirectory() as tmp:
            paths = AppPaths(root=tmp).ensure()
            ctx = AppContext(paths=paths, enable_logging=False)
            try:
                self.assertTrue(ctx.first_run, "全新数据目录的第一次启动")
                self.assertTrue(ctx.settings_loaded_from_disk)
                ctx.config_manager.save(ctx.settings)
            finally:
                ctx.close()
            ctx = AppContext(paths=paths, enable_logging=False)
            try:
                self.assertFalse(ctx.first_run, "已有 settings.json 后不再视为首次启动")
                self.assertTrue(ctx.settings_loaded_from_disk)
            finally:
                ctx.close()
            ctx = AppContext(paths=paths, settings=Settings(), enable_logging=False)
            try:
                self.assertFalse(ctx.first_run, "注入设置（测试/恢复）不触发启动弹窗")
                self.assertFalse(ctx.settings_loaded_from_disk)
            finally:
                ctx.close()


if __name__ == "__main__":
    unittest.main()
