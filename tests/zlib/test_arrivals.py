# -*- coding: utf-8 -*-
"""v1.3.6：最近收录按“出现时间”排序——审核较晚、编号较小的书不再被埋在中间。"""

from __future__ import annotations

import os
import tempfile
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.fake_http import FakeSession
from zlib_dl import config
from zlib_dl.cache import SearchCache, search_cache_key
from zlib_dl.client import ZLibraryClient
from zlib_dl.db import DatabaseManager
from zlib_dl.models import Book, SearchPage, Settings
from zlib_dl.services.newbooks import NewBookService, order_by_arrival, record_observation
from zlib_dl.services.search import SearchService

ALL = dict(languages=["chinese", "traditional chinese"], wanted=config.LANGUAGE_ALL, year_from=2025, year_to=2026)
HANT = dict(languages=["traditional chinese"], wanted=config.LANGUAGE_ZH_HANT, year_from=2025, year_to=2026)


def book(number, lang="chinese", year="2026"):
    classified = config.LANGUAGE_ZH_HANT if lang == "traditional chinese" else config.LANGUAGE_ZH_HANS
    return Book(id=str(number), hash="h%d" % number, title="书%d" % number, language=lang,
                language_classified=classified, year=year, extension="epub")


def clock(now):
    """只替换收录服务看到的时间（不影响缓存模块自己的时间）。"""
    from types import SimpleNamespace
    from zlib_dl.services import newbooks
    return mock.patch.object(newbooks, "time", SimpleNamespace(time=lambda: now))


def ids(books):
    return [int(b.id) for b in books]


class ArrivalTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def observe(self, books, when, **filters):
        record_observation(self.db, books, when=when, **(filters or ALL))
        return order_by_arrival(books, self.db.newbook_arrivals([b.id for b in books]))

    def test_first_observation_keeps_site_order(self):
        page = [book(n) for n in (100, 99, 98, 97)]
        self.assertEqual(ids(self.observe(page, 1000)), [100, 99, 98, 97])
        self.assertTrue(all(v[1] == 0 for v in self.db.newbook_arrivals(["100", "97"]).values()))

    def test_late_book_with_small_id_goes_to_top(self):
        """用户场景：卷13–15 编号小，审核后才出现，应排在已经看过的书上面。"""
        self.observe([book(n) for n in (100, 99, 98, 96)], 1000)
        later = [book(n) for n in (103, 100, 99, 98, 97, 96)]   # 103 新上传；97 是迟到的
        order = ids(self.observe(later, 2000))
        self.assertEqual(order[:2], [103, 97])
        self.assertEqual(order[2:], [100, 99, 98, 96], "已看过的书保持网站顺序")

    def test_more_recent_absence_ranks_higher_within_one_refresh(self):
        """同一次刷新里出现的书：能证明“更晚还没出现”的排前面（真实缓存回放中的間諜家家酒 vs 磁阻炮）。"""
        self.observe([book(n) for n in (200, 199, 150, 149)], 1000)                       # 简繁合并，昨天
        hant = [book(n, "traditional chinese") for n in (260, 258, 230)]
        self.observe(hant, 2000, **HANT)                                                  # 今早只看繁体
        page = [book(300), book(260, "traditional chinese"), book(258, "traditional chinese"),
                book(240, "traditional chinese"), book(230, "traditional chinese"), book(200), book(199)]
        order = ids(self.observe(page, 3000))
        # 240（繁体）在 2000 的繁体列表范围内却没出现 → 2000 之后才出现；300（简体）只能确认 1000 之后
        self.assertEqual(order[:2], [240, 300])
        self.assertEqual(order[2:4], [260, 258], "2000 首次发现的排在 3000 首次发现的后面")

    def test_language_or_year_mismatch_is_not_counted_as_absent(self):
        self.observe([book(n, "traditional chinese") for n in (100, 98)], 1000, **HANT)
        # 99 是简体：不会出现在繁体列表里，不能据此判为“当时还没出现”
        later = [book(101), book(100, "traditional chinese"), book(99), book(98, "traditional chinese")]
        record_observation(self.db, later, when=2000, **ALL)
        arrivals = self.db.newbook_arrivals(["99", "101"])
        self.assertEqual(arrivals["99"][1], 0.0)
        self.assertEqual(arrivals["101"][1], 0.0, "繁体列表的上方也不能证明简体书当时不存在")
        old_year = [book(97, year="2020")]
        record_observation(self.db, old_year, when=3000, languages=["chinese"], wanted=config.LANGUAGE_ALL,
                           year_from=2025, year_to=2026)
        self.assertEqual(self.db.newbook_arrivals(["97"])["97"][1], 0.0)

    def test_unvisited_older_pages_are_not_mistaken_for_new(self):
        self.observe([book(n) for n in (100, 99, 98)], 1000)
        # 第一次翻到第 3 页：这些书编号更小、从未被任何列表覆盖，无从判断，保持网站顺序
        page3 = [book(n) for n in (50, 49, 48)]
        record_observation(self.db, page3, when=2000, top=False, **ALL)
        self.assertTrue(all(v[1] == 0 for v in self.db.newbook_arrivals(["50", "49", "48"]).values()))
        self.assertEqual(ids(order_by_arrival(page3, self.db.newbook_arrivals(["50", "49", "48"]))), [50, 49, 48])

    def test_first_seen_is_never_overwritten(self):
        self.observe([book(100)], 1000)
        self.observe([book(101), book(100)], 2000)
        self.assertEqual(self.db.newbook_arrivals(["100"])["100"][0], 1000)


class ArrivalServiceTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))
        self.cache = SearchCache(os.path.join(self._tmp.name, "c.db"))
        self.settings = Settings(cache_enabled=True)
        self.session = FakeSession()
        client = ZLibraryClient(domain="https://zlib.bz", session=self.session)
        self.service = NewBookService(cache=self.cache, db=self.db, settings_provider=lambda: self.settings,
                                      search_service=SearchService(anonymous_client=client))

    def tearDown(self):
        self.db.close()
        self.cache.close()
        self._tmp.cleanup()

    def respond(self, numbers):
        self.session.routes.clear()
        self.session.add_json("POST", "/eapi/book/search", {
            "success": 1, "pagination": {"current": 1, "total_pages": 1, "total_items": len(numbers)},
            "books": [{"id": str(n), "hash": "h%d" % n, "title": "书%d" % n, "language": "chinese",
                       "year": "2026", "extension": "epub"} for n in numbers]})

    def test_refresh_puts_late_books_first_and_cache_keeps_order(self):
        self.respond([100, 99, 98, 96])
        with clock(1000.0):
            first = self.service.fetch_today(force=True, year_from=2025, year_to=2026)
        self.assertEqual(ids(first.books), [100, 99, 98, 96])
        self.assertEqual(first.new_count, 0, "第一次刷新不能把既有书目当作新书提示")
        self.respond([101, 100, 99, 98, 97, 96])
        with clock(2000.0):
            second = self.service.fetch_today(force=True, year_from=2025, year_to=2026)
        self.assertEqual(ids(second.books)[:2], [101, 97])
        self.assertEqual(second.new_count, 2, "只有能确认此前尚未出现的书才算新书")
        self.assertEqual(second.new_titles, ["书101", "书97"])
        cached = self.service.fetch_today(year_from=2025, year_to=2026)
        self.assertTrue(cached.from_cache)
        self.assertEqual(ids(cached.books), ids(second.books))
        self.assertEqual(cached.new_count, 0, "缓存结果不重复提示新书")
        self.assertEqual(self.service.arrival("97"), (2000.0, 1000.0))

    def test_existing_cache_is_replayed_on_first_use(self):
        """升级后第一次刷新：用缓存里保存过的历次列表回放，不必从零开始积累。"""
        old = SearchPage(books=[book(n) for n in (100, 99, 96)], page=1)
        key = search_cache_key(kind="newbooks-filtered-v3", day="2026-10-07", page=1, year_from=2025, year_to=2026,
                               languages=["chinese", "traditional chinese"], language="all", order="date")
        self.cache.put(key, old.to_dict())
        self.respond([100, 99, 97, 96])
        page = self.service.fetch_today(force=True, year_from=2025, year_to=2026)
        self.assertEqual(ids(page.books)[0], 97)
        self.assertGreater(self.service.arrival("97")[1], 0)
        self.assertEqual(self.service.arrival("100")[1], 0.0)

    def test_tracking_failure_keeps_site_order(self):
        self.respond([100, 99])
        with mock.patch.object(self.db, "newbook_arrivals", side_effect=RuntimeError("locked")):
            page = self.service.fetch_today(force=True, year_from=2025, year_to=2026)
        self.assertEqual(ids(page.books), [100, 99])


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class ArrivalGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def test_first_seen_column_is_shown(self):
        visible = self.app.newbooks_table.tree.cget("displaycolumns")
        self.assertIn("first_seen", visible)
        self.assertEqual(self.app.newbooks_table.tree.heading("first_seen", "text"), "首次发现")
        books = [book(101), book(97), book(100)]
        arrivals = {"101": (1791432192.0, 1791422993.0), "97": (1791432192.0, 1791422993.0), "100": (1791382108.0, 0.0)}
        with mock.patch.object(self.ctx.newbooks, "arrival", side_effect=lambda i: arrivals.get(i)):
            self.app._render_newbooks(SearchPage(books=books, page=1, total_pages=1, total_items=3))
        tree = self.app.newbooks_table.tree
        rows = tree.get_children()
        self.assertRegex(tree.set(rows[0], "first_seen"),
                         r"^(今天|昨天) \d\d:\d\d$|^\d\d-\d\d \d\d:\d\d$|^\d{4}-\d\d-\d\d$")
        self.assertEqual(tree.set(rows[2], "first_seen"), "较早")

    def test_saved_old_layout_gets_first_seen_once(self):
        from zlib_dl.gui.newbooks_view import NEW_BOOK_COLUMNS
        from zlib_dl.gui.widgets import DataTable
        old = {"columns": ["checked", "title", "author", "year", "size", "status"], "manual_widths": False, "widths": {},
               "known": ["checked", "title", "author", "publisher", "language", "year", "extension", "size", "date",
                         "book_id", "hash", "status"]}
        table = DataTable(self.root, columns=[("checked", "选择", 44), *NEW_BOOK_COLUMNS])
        table.configure_layout(["title", "author", "year", "language", "extension", "size", "first_seen", "status"], saved=old)
        visible = list(table.tree.cget("displaycolumns"))
        self.assertEqual(visible[visible.index("size") + 1], "first_seen")


class FirstSeenTextTest(unittest.TestCase):
    def test_relative_and_absolute_formats(self):
        import datetime as real_datetime
        from zlib_dl.gui import newbooks_view

        now = real_datetime.datetime(2026, 10, 9, 12, 0)
        fake_date = mock.Mock()
        fake_date.today.return_value = now.date()
        fake_datetime = mock.Mock()
        fake_datetime.fromtimestamp.side_effect = real_datetime.datetime.fromtimestamp
        with mock.patch.object(newbooks_view, "date", fake_date), \
             mock.patch.object(newbooks_view, "datetime", fake_datetime):
            stamp = lambda dt: (dt.timestamp(), dt.timestamp())
            self.assertEqual(newbooks_view._first_seen_text(stamp(now)), "今天 12:00")
            self.assertEqual(newbooks_view._first_seen_text(stamp(now - real_datetime.timedelta(days=1))), "昨天 12:00")
            self.assertEqual(newbooks_view._first_seen_text(stamp(now - real_datetime.timedelta(days=3))),
                             (now - real_datetime.timedelta(days=3)).strftime("%m-%d %H:%M"))
            self.assertEqual(newbooks_view._first_seen_text(stamp(real_datetime.datetime(2025, 12, 31, 9, 30))),
                             "2025-12-31")
        self.assertEqual(newbooks_view._first_seen_text((12345.0, 0.0)), "较早")
        self.assertEqual(newbooks_view._first_seen_text(None), "")


if __name__ == "__main__":
    unittest.main()
