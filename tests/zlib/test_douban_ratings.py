# -*- coding: utf-8 -*-
"""v1.9.5 豆瓣评分：搜索页解析、书名匹配、查询节流用的服务与本地缓存。"""

from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.db import SCHEMA_VERSION, DatabaseManager
from zlib_dl.models import Book, SearchPage
from zlib_dl.gui.douban_ratings import LOADING_TEXT
from zlib_dl.services.douban import (DoubanBlocked, DoubanError, DoubanRating, DoubanService, author_token,
                                     clear_text_cache, display_text, isbn_digits, normalize_text, parse_search_page,
                                     pick_match, query_text, rating_from_item, rating_key, search_items)


def page(items, *, wrapper="<html><body><script>\nwindow.__DATA__ = %s;\n</script></body></html>") -> str:
    payload = json.dumps({"count": len(items), "error_info": "", "items": items, "start": 0,
                          "text": "活着", "total": len(items)}, ensure_ascii=False)
    return wrapper % payload


def item(title, *, abstract="余华 / 作家出版社 / 2012-8 / 28.00元", value=9.4, count=927081, subject_id=4913064,
         tpl="search_subject"):
    return {"tpl_name": tpl, "title": title, "abstract": abstract, "id": subject_id,
            "rating": {"value": value, "count": count, "star_count": 4.5},
            "url": "https://book.douban.com/subject/%s/" % subject_id}


class FakeResponse:
    def __init__(self, text, status_code=200):
        self.text = text
        self.status_code = status_code


class FakeSession:
    def __init__(self, text="", status_code=200):
        self.text = text
        self.status_code = status_code
        self.headers = {}
        self.proxies = {}
        self.calls = []

    def get(self, url, params=None, timeout=None, **kwargs):
        self.calls.append((url, dict(params or {})))
        return FakeResponse(self.text, self.status_code)

    def close(self):
        pass


class RatingKeyTest(unittest.TestCase):
    def test_normalize_and_author_token(self):
        self.assertEqual(normalize_text("《活着》 （余华）"), "活着余华")
        self.assertEqual(normalize_text("ＡＢＣ １２３"), "abc123")
        self.assertEqual(author_token("(美)理查德·奎尔,科林·奎尔著"), "理查德·奎尔")
        self.assertEqual(author_token("[美]苏珊·林(Susan·Linn)"), "苏珊·林")
        self.assertEqual(author_token("【英】毛姆 著"), "毛姆")
        self.assertEqual(author_token("余华 著"), "余华")
        self.assertEqual(author_token("李亚萍 主编"), "李亚萍")
        self.assertEqual(author_token(""), "")

    def test_key_prefers_title_and_author_over_isbn(self):
        self.assertEqual(rating_key("活着", "余华"), "book:活着|余华")
        self.assertEqual(rating_key("活着", "余华"), rating_key("活着", "余华"))
        self.assertNotEqual(rating_key("活着", "余华"), rating_key("活着", "刘慈欣"))
        self.assertEqual(rating_key("", "余华"), "", "没有书名不建缓存键")

    def test_display_text(self):
        self.assertEqual(display_text(None), "")
        self.assertEqual(display_text({"status": "found", "value": "8.8"}), "8.8")
        self.assertEqual(display_text({"status": "unrated", "value": ""}), "暂无")
        self.assertEqual(display_text({"status": "missing", "value": ""}), "")


class ParsePageTest(unittest.TestCase):
    def test_parse_and_filter_items(self):
        data = parse_search_page(page([item("活着"), item("活着 : 余华作品", tpl="search_more")]))
        self.assertEqual(data["count"], 2)
        items = search_items(data)
        self.assertEqual([entry["title"] for entry in items], ["活着"])

    def test_page_without_data_reports_block_or_change(self):
        with self.assertRaises(DoubanBlocked):
            parse_search_page("<html><title>豆瓣</title>请输入验证码 captcha</html>")
        with self.assertRaises(DoubanError):
            parse_search_page("<html>普通页面</html>")

    def test_rate_limit_error_is_a_block_not_a_miss(self):
        limited = page([]).replace('"error_info": ""', '"error_info": "搜索太频繁了"')
        with self.assertRaises(DoubanBlocked):
            parse_search_page(limited)

    def test_pick_key_uses_first_author_without_country_tag(self):
        self.assertEqual(query_text("屏幕前的童年", "[美]苏珊·林(Susan·Linn)"), "屏幕前的童年 苏珊·林")
        self.assertEqual(rating_key("屏幕前的童年", "[美]苏珊·林(Susan·Linn)"),
                         rating_key("屏幕前的童年", "苏珊·林"))

    def test_pick_match_prefers_exact_title_and_author(self):
        items = search_items(parse_search_page(page([
            item("活着", abstract="余华 / 作家出版社 / 2012-8", value=9.4, subject_id=1),
            item("活着 : 余华作品", abstract="余华 / 作家出版社 / 2012-8", value=9.4, subject_id=2),
            item("或者", abstract="别人 / 其它出版社 / 2001-1", value=7.0, subject_id=3),
        ])))
        chosen = pick_match(items, "活着", "余华", "2012")
        self.assertEqual(chosen["id"], 1)

    def test_pick_match_rejects_wrong_title(self):
        items = search_items(parse_search_page(page([
            item("围城", abstract="钱锺书 / 人民文学出版社 / 1991-1", value=9.0),
        ])))
        self.assertIsNone(pick_match(items, "活着", "余华", ""))

    def test_pick_match_ignores_subtitle_direction(self):
        # 豆瓣常把副标题放在书名里，Z-Library 与豆瓣任一侧取主标题都能匹配
        items = search_items(parse_search_page(page([
            item("屏幕前的童年", abstract="苏珊·林 / 新星出版社 / 2024-5", value=8.6, subject_id=11),
        ])))
        chosen = pick_match(items, "屏幕前的童年:科技产品、商业主义与我们的孩子", "[美]苏珊·林(Susan·Linn)", "2026")
        self.assertEqual(chosen["id"], 11)
        items = search_items(parse_search_page(page([
            item("活着 : 余华作品", abstract="余华 / 作家出版社 / 2012-8", value=9.4, subject_id=12),
        ])))
        self.assertEqual(pick_match(items, "活着", "余华", "")["id"], 12)

    def test_rating_from_item_marks_unrated(self):
        found = rating_from_item(item("活着"))
        self.assertEqual((found.value, found.count, found.status), ("9.4", 927081, "found"))
        self.assertEqual(found.subject_url, "https://book.douban.com/subject/4913064/")
        unrated = rating_from_item(item("新书", abstract="某人 / 某社 / 2026-1", value=0, count=0))
        self.assertEqual((unrated.value, unrated.status, unrated.display), ("", "unrated", "暂无"))

    def test_query_text_uses_isbn_then_title_and_author(self):
        self.assertEqual(query_text("活着", "余华", "9787506365437"), "9787506365437")
        self.assertEqual(query_text("活着", "(美)理查德·奎尔,科林·奎尔著"), "活着 理查德·奎尔")
        self.assertEqual(query_text("活着", ""), "活着")


class DoubanServiceTest(unittest.TestCase):
    def service(self, text="", status=200):
        session = FakeSession(text, status)
        service = DoubanService(session=session, timeout_provider=lambda: 5.0)
        return service, session

    def test_lookup_found(self):
        service, session = self.service(page([item("活着"), item("或者", value=7.0, subject_id=9)]))
        rating = service.lookup("活着", "余华", year="2012")
        self.assertEqual((rating.value, rating.status, rating.count), ("9.4", "found", 927081))
        self.assertEqual(session.calls[0][1]["search_text"], "活着 余华")

    def test_lookup_without_match_is_missing(self):
        service, _ = self.service(page([item("围城", abstract="钱锺书 / 人民文学出版社 / 1991-1", value=9.0)]))
        rating = service.lookup("活着", "余华")
        self.assertEqual((rating.value, rating.status), ("", "missing"))

    def test_blocked_and_error_statuses(self):
        with self.assertRaises(DoubanBlocked):
            self.service('{"msg": "need_login"}', status=403)[0].lookup("活着")
        with self.assertRaises(DoubanError):
            self.service("<html>丢失数据</html>", status=200)[0].lookup("活着")
        with self.assertRaises(DoubanError):
            self.service("boom", status=500)[0].lookup("活着")
        limited = page([]).replace('"error_info": ""', '"error_info": "搜索太频繁了"')
        with self.assertRaises(DoubanBlocked):
            self.service(limited)[0].lookup("活着", "余华")

    def test_proxy_applied_to_session(self):
        session = FakeSession(page([]))
        service = DoubanService(session=session, proxy_provider=lambda: "socks5://127.0.0.1:1080")
        service.lookup("活着")
        self.assertEqual(session.proxies.get("https"), "socks5://127.0.0.1:1080")


class DoubanCacheDbTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._tmp.name, "z.db")
        self.db = DatabaseManager(self.path)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_save_read_and_clear(self):
        key = rating_key("活着", "余华")
        self.db.save_douban_rating(key, value="9.4", count=927081, subject_id="4913064",
                                   subject_url="https://book.douban.com/subject/4913064/",
                                   matched_title="活着", matched_year="2012", status="found", fetched_at=1000.0)
        rows = self.db.douban_ratings([key, "book:没有|"])
        self.assertEqual(len(rows), 1)
        row = rows[key]
        self.assertEqual((row["value"], row["count"], row["status"]), ("9.4", 927081, "found"))
        self.assertEqual(display_text(row), "9.4")
        self.assertEqual(self.db.clear_douban_ratings(), 1)
        self.assertEqual(self.db.douban_ratings([key]), {})

    def test_clear_missing_keeps_found_and_unrated(self):
        self.db.save_douban_rating("book:甲|", value="9.0", status="found", fetched_at=1.0)
        self.db.save_douban_rating("book:乙|", status="unrated", fetched_at=1.0)
        self.db.save_douban_rating("book:丙|", status="missing", fetched_at=1.0)
        self.assertEqual(self.db.clear_douban_missing(), 1)
        left = self.db.douban_ratings(["book:甲|", "book:乙|", "book:丙|"])
        self.assertEqual(set(left), {"book:甲|", "book:乙|"})

    def test_new_table_keeps_old_database_openable(self):
        """只新增表，不改 schema 版本：旧版程序仍能打开同一数据库。"""
        version = self.db._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        self.assertEqual(int(version), SCHEMA_VERSION)
        self.assertIsNotNone(self.db._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='douban_ratings'").fetchone())

    def test_book_rating_field_roundtrip(self):
        book = Book.from_dict({"id": "1", "hash": "a", "title": "活着"})
        self.assertEqual(book.douban_rating, "")
        book.douban_rating = "9.4"
        self.assertEqual(Book.from_dict(book.to_dict()).douban_rating, "9.4")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class DoubanRatingGuiTest(unittest.TestCase):
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def setUp(self):
        gui_fixture.GuiSmokeTest.setUp(self)
        clear_text_cache()
        # 用实例属性注入快节奏参数，而不是打补丁改模块常量：
        # 以前用 mock.patch("...QUERY_INTERVAL") 时，去抖定时器可能在 mock 装好之前就到期，
        # 真实网络请求失败后把重试时间推后 120 秒，用例就偶发失败。
        loader = self.app.douban_loader
        loader.query_interval = 0.05
        loader.schedule_delay_ms = 5
        loader.error_retry = 0.5

    def tearDown(self):
        clear_text_cache()
        gui_fixture.GuiSmokeTest.tearDown(self)

    def rating(self, value="9.4"):
        return DoubanRating(value=value, count=927081, status="found", subject_id="4913064",
                            subject_url="https://book.douban.com/subject/4913064/", matched_title="活着")

    def wait(self, predicate, timeout=4.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self._pump(0.1)
            if predicate():
                return True
        return False

    def show_search(self, books):
        self.app.show_page("search")
        self.app._show_search_results(SearchPage(books=books))
        self._pump(0.1)
        self.app._schedule_douban_ratings()

    def test_cached_rating_fills_search_and_home_lists(self):
        book = Book(id="9", hash="z", title="活着", author="余华", extension="epub")
        key = rating_key(book.title, book.author)
        self.ctx.db.save_douban_rating(key, value="9.4", count=927081, status="found", fetched_at=time.time())
        self.show_search([book])
        self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-9-z", "douban_rating") == "9.4"))
        self.assertEqual(self.app.search_table.tree.set("s-9-z", "douban_rating"), "9.4")
        self.assertEqual(book.douban_rating, "9.4")
        self.ctx.db.record_download(book_id="9", book_hash="z", extension="epub", title="活着", author="余华")
        self.app._refresh_home_recent()
        row = next(iter(self.app.home_recent_table.tree.get_children()))
        self.assertTrue(self.wait(lambda: self.app.home_recent_table.tree.set(row, "douban_rating") == "9.4"))
        self.assertEqual(self.app.home_recent_table.tree.set(row, "douban_rating"), "9.4")

    def test_cached_rating_fills_queue_history_and_library(self):
        book = Book(id="9", hash="z", title="活着", author="余华", extension="epub", year="2012")
        self.ctx.db.save_douban_rating(rating_key(book.title, book.author), value="9.4", count=927081,
                                       status="found", fetched_at=time.time())
        task = self.ctx.downloads.prepare_task(book)
        self.ctx.downloads.queue.add(task)
        self.app.show_page("queue")
        self._pump(0.3)
        self.app._schedule_douban_ratings()
        self.assertTrue(self.wait(lambda: self.app.queue_table.tree.set("task-" + task.id, "douban_rating") == "9.4"))
        self.assertEqual(self.app.queue_table.tree.set("task-" + task.id, "douban_rating"), "9.4")
        self.ctx.db.record_download(book_id="9", book_hash="z", extension="epub", title="活着", author="余华", year="2012")
        self.app.refresh_history()
        self.app.refresh_library()
        self._pump(0.5)
        self.app._schedule_douban_ratings()
        self.assertTrue(self.wait(lambda: self.app.history_table.tree.get_children()),
                        "历史列表应异步加载出结果")
        history_row = next(iter(self.app.history_table.tree.get_children()))
        self.assertTrue(self.wait(lambda: self.app.history_table.tree.set(history_row, "douban_rating") == "9.4"))
        self.assertEqual(self.app.history_table.tree.set(history_row, "douban_rating"), "9.4")
        library_row = next(iter(self.app.library_table.tree.get_children()))
        self.assertTrue(self.wait(lambda: self.app.library_table.tree.set(library_row, "douban_rating") == "9.4"))
        self.assertEqual(self.app.library_table.tree.set(library_row, "douban_rating"), "9.4")

    def test_network_lookup_updates_cells_and_writes_cache(self):
        book = Book(id="9", hash="z", title="活着", author="余华", extension="epub")
        with mock.patch.object(self.ctx.douban, "lookup", return_value=self.rating()) as lookup:
            self.show_search([book])
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-9-z", "douban_rating") == "9.4"))
        self.assertTrue(lookup.called)
        self.assertEqual(lookup.call_args.args[0], "活着")
        self.assertEqual(self.app.search_table.tree.set("s-9-z", "douban_rating"), "9.4")
        self.assertEqual(display_text(self.ctx.db.douban_ratings([rating_key("活着", "余华")])[rating_key("活着", "余华")]),
                         "9.4")

    def test_missing_and_unrated_texts(self):
        missing = Book(id="1", hash="a", title="找不到的书", author="某人", extension="epub")
        unrated = Book(id="2", hash="b", title="暂无评分的书", author="某人", extension="epub")

        def fake(title, author="", isbn="", year=""):
            return DoubanRating(status="unrated") if title == "暂无评分的书" else DoubanRating()

        # 只展示一次，且从一开始就装好 mock：先 show_search 再打补丁时，
        # 去抖定时器可能在补丁生效前发起真实请求，失败后这本书会长时间显示占位符
        # （在 Windows 上表现为偶发失败，进而静默停在旧版本）。
        with mock.patch.object(self.ctx.douban, "lookup", side_effect=fake):
            self.show_search([missing, unrated])
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-2-b", "douban_rating") == "暂无"))
        self.assertEqual(self.app.search_table.tree.set("s-1-a", "douban_rating"), "")
        self.assertEqual(self.app.search_table.tree.set("s-2-b", "douban_rating"), "暂无")

    def test_disabled_setting_skips_network_but_keeps_cached(self):
        book = Book(id="9", hash="z", title="活着", author="余华", extension="epub")
        self.ctx.settings.douban_ratings = False
        self.show_search([book])
        with mock.patch.object(self.ctx.douban, "lookup") as lookup:
            self._pump(0.7)
        lookup.assert_not_called()
        self.assertEqual(self.app.search_table.tree.set("s-9-z", "douban_rating"), "")
        # 已有缓存仍然可以显示（不联网也能看到之前查到的评分）
        key = rating_key(book.title, book.author)
        self.ctx.db.save_douban_rating(key, value="8.8", count=10, status="found", fetched_at=time.time())
        self.app._schedule_douban_ratings()
        self._pump(0.6)
        self.assertEqual(self.app.search_table.tree.set("s-9-z", "douban_rating"), "8.8")
        lookup.assert_not_called()

    def test_queue_row_update_keeps_rating(self):
        from zlib_dl.gui.widgets import apply_task_row
        book = Book(id="9", hash="z", title="活着", author="余华", extension="epub")
        self.ctx.db.save_douban_rating(rating_key(book.title, book.author), value="9.4", status="found",
                                       fetched_at=time.time())
        task = self.ctx.downloads.prepare_task(book)
        self.ctx.downloads.queue.add(task)
        self.app.show_page("queue")
        self._pump(0.3)
        self.app._schedule_douban_ratings()
        iid = "task-" + task.id
        self.assertTrue(self.wait(lambda: self.app.queue_table.tree.set(iid, "douban_rating") == "9.4"))
        self.assertEqual(self.app.queue_table.tree.set(iid, "douban_rating"), "9.4")
        # 下载进度更新会重写整行：评分列不能被抹掉
        task.downloaded, task.total, task.speed = 2048, 4096, 1024.0
        apply_task_row(self.app.queue_table, iid, task)
        self.assertEqual(self.app.queue_table.tree.set(iid, "douban_rating"), "9.4")

    def test_softblock_is_not_cached_and_retries_after_backoff(self):
        book = Book(id="9", hash="z", title="屏幕前的童年", author="[美]苏珊·林(Susan·Linn)", extension="epub")
        calls = {"count": 0}

        def fake(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise DoubanBlocked("豆瓣搜索受限：搜索太频繁了")
            return self.rating()

        loader = self.app.douban_loader
        with mock.patch.object(self.ctx.douban, "lookup", side_effect=fake):
            self.show_search([book])
            deadline = time.time() + 3
            while time.time() < deadline and loader._blocked_until <= time.time():
                self._pump(0.1)
            self.assertGreater(loader._blocked_until, time.time(), "限流后应进入退避")
            key = rating_key(book.title, book.author)
            self.assertEqual(self.ctx.db.douban_ratings([key]), {}, "限流不能写成“没找到”缓存")
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-9-z", "douban_rating").startswith("受限")),
                            "限流期间标出“受限N分”，不留空白让人以为没有评分")
            self.assertEqual(book.douban_rating if hasattr(book, "douban_rating") else "", "", "占位文字不当评分值")
            self.assertIn("约 10 分钟后继续", self.app.douban_status_var.get())
            # 退避结束后重试成功（取消已排定的长退避定时，模拟时间到）
            loader._blocked_until = 0
            if loader._after is not None:
                self.root.after_cancel(loader._after)
                loader._after = None
            loader.schedule()
            deadline = time.time() + 3
            while time.time() < deadline and self.app.search_table.tree.set("s-9-z", "douban_rating") != "9.4":
                self._pump(0.1)
            self.assertEqual(self.app.search_table.tree.set("s-9-z", "douban_rating"), "9.4")
            self.assertEqual(self.ctx.db.douban_ratings([key])[key]["status"], "found")

    def test_softblock_reset_clears_legacy_missing_once(self):
        self.ctx.db.set_meta("douban_softblock_reset", "")
        self.ctx.db.save_douban_rating("book:甲|", status="missing", fetched_at=1.0)
        self.ctx._reset_douban_softblock_cache()
        self.assertEqual(self.ctx.db.douban_ratings(["book:甲|"]), {})
        # 标记已置位：之后真正“没找到”的缓存不会被反复清掉
        self.ctx.db.save_douban_rating("book:乙|", status="missing", fetched_at=1.0)
        self.ctx._reset_douban_softblock_cache()
        self.assertEqual(set(self.ctx.db.douban_ratings(["book:乙|"])), {"book:乙|"})

    def test_refresh_log_window_gets_ratings(self):
        import time as _time
        self.ctx.db.record_newbook_refresh(
            refreshed_at=_time.time(), source="manual", new_ids={"100"},
            books=[Book(id="100", hash="h100", title="活着", author="余华", extension="epub", filesize=1024)],
            year_from=2025, year_to=2026, languages=["chinese"], wanted="all", page=1,
            total_pages=1, total_items=1)
        self.app.show_refresh_log()
        self._pump(0.3)
        state = self.app._refresh_log_dialog
        state["events"].tree.selection_set(state["events"].tree.get_children()[0])
        self._pump(0.1)
        with mock.patch.object(self.ctx.douban, "lookup", return_value=self.rating()):
            self.app._schedule_douban_ratings()
            row = state["books"].tree.get_children()[0]
            self.assertTrue(self.wait(lambda: state["books"].tree.set(row, "douban_rating") == "9.4"))
        self.assertEqual(state["books"].tree.set(row, "douban_rating"), "9.4")
        state["dialog"].destroy()


    def test_one_book_failure_does_not_block_other_books(self):
        """一次网络抖动只退避那本书，不能把整页评分拖住两分钟。"""
        broken = Book(id="1", hash="a", title="查不到网络的书", author="某人", extension="epub")
        good = Book(id="2", hash="b", title="能查到的书", author="某人", extension="epub")
        loader = self.app.douban_loader

        def fake(title, author="", isbn="", year=""):
            if title == "查不到网络的书":
                raise DoubanError("网络请求失败")
            return DoubanRating(value="9.1", status="found", subject_id="1")

        with mock.patch.object(self.ctx.douban, "lookup", side_effect=fake):
            self.show_search([broken, good])  # 先隔离网络，再触发去抖查询。
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-2-b", "douban_rating") == "9.1"),
                            "一本书失败不应阻塞其它书的评分")
        self.assertGreater(loader._failed_keys.get(rating_key(broken.title, broken.author), 0), time.time(),
                           "失败的书应进入自己的退避")

    def test_failed_book_shows_loading_placeholder_then_retries(self):
        """退避期间显示占位符（区别于“没查到”），重试成功后回填真实评分。"""
        book = Book(id="9", hash="z", title="先失败后成功", author="某人", extension="epub")
        calls = {"count": 0}

        def fake(*args, **kwargs):
            calls["count"] += 1
            if calls["count"] == 1:
                raise DoubanError("临时网络错误")
            return DoubanRating(value="7.7", status="found", subject_id="2")

        loader = self.app.douban_loader
        loader.error_retry = 1.5   # 占位符窗口要足够宽：show_search 自带的 pump 在慢机器上可能超过 0.4 秒
        with mock.patch.object(self.ctx.douban, "lookup", side_effect=fake):
            self.show_search([book])
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-9-z", "douban_rating") == LOADING_TEXT),
                            "失败退避期间应显示加载占位符")
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-9-z", "douban_rating") == "7.7",
                                      timeout=6.0), "退避结束后应自动重试并回填")
        self.assertEqual(calls["count"], 2)

    def test_retry_now_clears_backoff_immediately(self):
        """设置页“立即重试评分查询”不必等两分钟退避。"""
        book = Book(id="9", hash="z", title="手动重试的书", author="某人", extension="epub")
        loader = self.app.douban_loader
        loader.error_retry = 600      # 模拟普通失败后的长退避
        with mock.patch.object(self.ctx.douban, "lookup", side_effect=DoubanError("网络错误")):
            self.show_search([book])
            self.assertTrue(self.wait(lambda: loader._failed_keys), "应先产生一次失败退避")
        self.app.retry_douban_now()
        self.assertEqual(loader._failed_keys, {}, "手动重试应清掉退避")
        with mock.patch.object(self.ctx.douban, "lookup",
                               return_value=DoubanRating(value="6.6", status="found", subject_id="3")):
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-9-z", "douban_rating") == "6.6"),
                            "手动重试后应立刻查询")

if __name__ == "__main__":
    unittest.main()
