# -*- coding: utf-8 -*-
"""v1.8.0：“刷新记录”——每次收录刷新的时间、书目、当日次数与累计数量，不联网。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.fake_http import FakeSession
from zlib_dl import config
from zlib_dl.cache import SearchCache
from zlib_dl.client import ZLibraryClient
from zlib_dl.db import DatabaseManager, REFRESH_BOOKS_KEEP_DAYS
from zlib_dl.gui.refresh_log import _stamp_text, filter_text, language_text, source_label
from zlib_dl.models import Book, SearchPage, Settings
from zlib_dl.services.newbooks import NewBookService, record_observation
from zlib_dl.services.search import SearchService


def book(number, **overrides):
    data = dict(id=str(number), hash="h%d" % number, title="书%d" % number, author="作者%d" % number,
                publisher="测试出版社", year="2026", language="chinese", extension="epub",
                filesize=1024 * number)
    data.update(overrides)
    return Book(**data)


def clock(now):
    """只替换收录服务看到的时间（不影响缓存等其它模块）。"""
    from zlib_dl.services import newbooks
    return mock.patch.object(newbooks, "time", SimpleNamespace(time=lambda: now))


def find_button(widget, text):
    """在窗口里按按钮文字查找控件（GUI 测试用）。"""
    if widget.winfo_class() == "TButton" and str(widget.cget("text")) == text:
        return widget
    for child in widget.winfo_children():
        found = find_button(child, text)
        if found is not None:
            return found
    return None


class RefreshLogDbTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))
        self.now = time.time()

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def record(self, when=None, *, source="manual", books=None, new_ids=(), **kwargs):
        params = dict(refreshed_at=self.now if when is None else when, source=source,
                      books=[book(100), book(99)] if books is None else books, new_ids=new_ids,
                      year_from=2025, year_to=2026, languages=["chinese", "traditional chinese"],
                      wanted=config.LANGUAGE_ALL, page=1, total_pages=3, total_items=120)
        params.update(kwargs)
        return self.db.record_newbook_refresh(**params)

    def test_each_refresh_is_counted_for_today_and_cumulatively(self):
        first = self.record(books=[book(100), book(99)], new_ids={"100", "99"})
        self.assertEqual((first["today_count"], first["today_new"], first["today_books"]), (1, 2, 2))
        self.assertEqual((first["new_count"], first["total_refreshes"], first["total_books"]), (2, 1, 2))
        second = self.record(self.now + 60, source="auto")
        self.assertEqual(second["today_count"], 2)
        self.assertEqual(second["new_count"], 0)
        self.assertEqual(second["today_new"], 2, "今日新出现数量累计当天所有刷新")
        self.assertEqual((second["total_refreshes"], second["total_books"]), (2, 2),
                         "同一本书即使被多次刷到，也只计入一次累计数量")
        self.assertEqual(self.db.newbook_refresh_summary(now=self.now)["today_count"], 2)

    def test_book_details_are_saved_with_the_refresh(self):
        self.record(books=[book(101, title="书名甲", author="作者乙", publisher="社丙", year="2024",
                               extension="PDF", filesize=5566)], new_ids={"101"})
        rows = self.db.newbook_refresh_books(self.db.newbook_refresh_events()[0]["id"])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row["book_id"], row["book_hash"], row["is_new"]), ("101", "h101", 1))
        self.assertEqual((row["title"], row["author"], row["publisher"], row["year"]), ("书名甲", "作者乙", "社丙", "2024"))
        self.assertEqual((row["extension"], row["filesize"]), ("pdf", 5566))

    def test_same_content_reuses_details_and_keeps_one_copy(self):
        for offset in (0, 60, 120):
            self.record(self.now + offset, source="auto")
        events = self.db.newbook_refresh_events()
        self.assertEqual(len(events), 3)
        self.assertEqual(events[0]["books_ref"], events[1]["books_ref"],
                         "内容相同的刷新复用同一份明细")
        self.assertEqual(events[2]["books_ref"], 0, "第一次刷新自己保存明细")
        for event in events:
            self.assertEqual([row["book_id"] for row in self.db.newbook_refresh_books(event["id"])],
                             ["100", "99"])
        summary = self.db.newbook_refresh_summary(now=self.now)
        self.assertEqual(summary["total_refreshes"], 3)
        self.assertEqual(summary["total_books"], 2)

    def test_changed_content_gets_its_own_details(self):
        self.record(books=[book(100), book(99)])
        self.record(self.now + 60, books=[book(101), book(100), book(99)], new_ids={"101"})
        events = self.db.newbook_refresh_events()
        self.assertEqual(events[0]["books_ref"], 0)
        self.assertEqual([row["book_id"] for row in self.db.newbook_refresh_books(events[0]["id"])],
                         ["101", "100", "99"])
        self.assertEqual([row["is_new"] for row in self.db.newbook_refresh_books(events[0]["id"])],
                         [1, 0, 0])

    def test_daily_index_is_complete_even_when_the_list_is_truncated(self):
        for offset in range(4):
            self.record(self.now + offset)
        events = self.db.newbook_refresh_events(limit=2)
        self.assertEqual([event["daily_index"] for event in events], [4, 3],
                         "列表被截断时“当日第几次”仍要在数据库里数全部记录")

    def test_day_boundary_splits_today_from_cumulative(self):
        self.record(self.now - 86400)
        self.record(self.now)
        summary = self.db.newbook_refresh_summary(now=self.now)
        self.assertEqual(summary["today_count"], 1)
        self.assertEqual(summary["total_refreshes"], 2)
        yesterday = time.strftime("%Y-%m-%d", time.localtime(self.now - 86400))
        self.assertEqual(len(self.db.newbook_refresh_events(day=yesterday)), 1)
        self.assertEqual(len(self.db.newbook_refresh_events()), 2)

    def test_details_expire_but_summary_and_registry_stay(self):
        self.record(self.now - (REFRESH_BOOKS_KEEP_DAYS + 20) * 86400)
        old_id = self.db.newbook_refresh_events()[-1]["id"]
        self.record(self.now)
        events = self.db.newbook_refresh_events()
        self.assertEqual(len(events), 2, "一年以内的刷新摘要仍然保留")
        self.assertEqual(self.db.newbook_refresh_books(old_id), [], "超过保留期的明细已清理")
        summary = self.db.newbook_refresh_summary(now=self.now)
        self.assertEqual((summary["total_refreshes"], summary["total_books"]), (2, 2),
                         "累计数量来自长期保存的书目清单，不受明细清理影响")

    def test_old_summary_is_pruned_with_its_details(self):
        self.record(self.now - 500 * 86400)
        self.record(self.now)
        self.assertEqual(self.db.newbook_refresh_summary(now=self.now)["total_refreshes"], 1)
        self.assertEqual(self.db.newbook_refresh_summary(now=self.now)["total_books"], 2)

    def test_clear_removes_refresh_records_but_not_first_seen(self):
        record_observation(self.db, [book(100)], languages=["chinese"], wanted=config.LANGUAGE_ALL,
                           year_from=2025, year_to=2026, when=self.now)
        self.record(self.now, new_ids={"100"})
        self.assertEqual(self.db.clear_newbook_refreshes(), 1)
        summary = self.db.newbook_refresh_summary(now=self.now)
        self.assertEqual((summary["total_refreshes"], summary["total_books"], summary["today_books"]), (0, 0, 0))
        self.assertIn("100", self.db.newbook_arrivals(["100"]), "“首次发现”记录不受清空影响")


class RefreshLogServiceTest(unittest.TestCase):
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

    def fetch(self, when, source="manual", **kwargs):
        with clock(when):
            return self.service.fetch_today(force=True, year_from=2025, year_to=2026, source=source, **kwargs)

    def test_refresh_writes_source_books_and_new_count(self):
        self.respond([100, 99, 98])
        self.fetch(1000.0)
        summary = self.db.newbook_refresh_summary(now=1000.0)
        self.assertEqual((summary["today_count"], summary["today_new"], summary["today_books"]), (1, 3, 3))
        event = self.db.newbook_refresh_events()[0]
        self.assertEqual((event["source"], event["book_count"], event["new_count"]), ("manual", 3, 3))
        self.assertEqual([row["book_id"] for row in self.db.newbook_refresh_books(event["id"])],
                         ["100", "99", "98"])

    def test_repeat_refresh_counts_only_the_new_books(self):
        self.respond([100, 99])
        self.fetch(1000.0)
        self.respond([101, 100, 99])
        self.fetch(2000.0, source="auto")
        events = self.db.newbook_refresh_events()
        self.assertEqual((events[0]["source"], events[0]["new_count"]), ("auto", 1))
        self.assertEqual(events[1]["new_count"], 2)
        summary = self.db.newbook_refresh_summary(now=2000.0)
        self.assertEqual((summary["today_count"], summary["today_new"], summary["total_books"]), (2, 3, 3))

    def test_success_log_records_source_time_and_result(self):
        self.respond([100, 99])
        with self.assertLogs("zlib", level="INFO") as captured:
            self.fetch(1000.0, source="auto")
        text = "\n".join(captured.output)
        self.assertIn("最近收录刷新（自动）", text)
        self.assertIn("成功，第 1 页取到 2 本（新出现 2 本）", text)
        self.assertRegex(text, r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d")

    def test_cached_and_offline_fetches_are_not_extra_refreshes(self):
        self.respond([100, 99])
        self.fetch(1000.0)
        self.service.fetch_today(year_from=2025, year_to=2026)          # 当天缓存
        with clock(1100.0):
            self.service.fetch_today(year_from=2025, year_to=2026, offline=True)
        self.assertEqual(self.db.newbook_refresh_summary(now=1000.0)["total_refreshes"], 1)

    def test_tracking_or_saving_failure_never_breaks_the_fetch(self):
        self.respond([100, 99])
        with mock.patch.object(self.db, "newbook_arrivals", side_effect=RuntimeError("locked")):
            page = self.fetch(1000.0)
        self.assertEqual([b.id for b in page.books], ["100", "99"], "首次发现跟踪失败时保持网站顺序")
        event = self.db.newbook_refresh_events()[0]
        self.assertEqual(event["new_count"], 0, "没有可靠的新书判断时只记数量，不猜新书")
        self.respond([101])
        with mock.patch.object(self.db, "record_newbook_refresh", side_effect=RuntimeError("disk full")):
            page = self.fetch(2000.0)
        self.assertEqual([b.id for b in page.books], ["101"])


class RefreshLogTextTest(unittest.TestCase):
    def test_filter_and_language_text(self):
        self.assertEqual(filter_text({"year_from": 2025, "year_to": 2026, "wanted": config.LANGUAGE_ZH_HANS,
                                      "languages": "chinese"}), "2025–2026 年 · 简体中文")
        self.assertEqual(filter_text({"year_from": 0, "year_to": 0, "wanted": config.LANGUAGE_ALL,
                                      "languages": "chinese|traditional chinese"}),
                         "全部年份 · 简体中文 + 繁体中文")
        self.assertEqual(filter_text({}), "全部年份 · 全部语言")
        self.assertEqual(language_text("chinese"), "简体中文")
        self.assertEqual(language_text("traditional chinese"), "繁体中文")
        self.assertEqual(language_text(""), "未提供")
        self.assertEqual(language_text("klingon"), "klingon")
        self.assertEqual(source_label("auto"), "自动")
        self.assertEqual(source_label(""), "手动")

    def test_stamp_text_uses_relative_and_absolute_dates(self):
        now = datetime(2026, 10, 10, 12, 0)
        self.assertEqual(_stamp_text(now.timestamp(), now=now), "今天 12:00:00")
        self.assertEqual(_stamp_text((now - timedelta(days=1)).timestamp(), now=now), "昨天 12:00")
        self.assertEqual(_stamp_text(datetime(2026, 10, 7, 9, 5).timestamp(), now=now), "10-07 09:05")
        self.assertEqual(_stamp_text(datetime(2025, 12, 31, 9, 30).timestamp(), now=now), "2025-12-31 09:30")
        self.assertEqual(_stamp_text(0, now=now), "")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class RefreshLogGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def seed(self):
        return self.ctx.db.record_newbook_refresh(
            refreshed_at=time.time(), source="manual", books=[book(100), book(99)], new_ids={"100"},
            year_from=2025, year_to=2026, languages=["chinese", "traditional chinese"],
            wanted=config.LANGUAGE_ALL, page=1, total_pages=3, total_items=120)

    def test_dialog_shows_today_summary_events_and_books(self):
        self.seed()
        self.app.show_refresh_log()
        self._pump(0.1)
        state = self.app._refresh_log_dialog
        self.assertTrue(state["dialog"].winfo_exists())
        self.assertIn("今日刷新 1 次", state["summary"].get())
        self.assertIn("累计刷到 2 本", state["detail"].get())
        rows = state["events"].tree.get_children()
        self.assertEqual(len(rows), 1)
        self.assertEqual(state["events"].tree.set(rows[0], "source"), "手动")
        self.assertEqual(state["events"].tree.set(rows[0], "new_count"), "1")
        state["events"].tree.selection_set(rows[0])
        self._pump(0.05)
        book_rows = state["books"].tree.get_children()
        self.assertEqual(len(book_rows), 2)
        self.assertEqual(state["books"].tree.set(book_rows[0], "title"), "书100")
        self.assertEqual(state["books"].tree.set(book_rows[0], "is_new"), "新")

    def test_export_writes_events_with_their_books(self):
        import json
        self.seed()
        self.app.show_refresh_log()
        self._pump(0.05)
        state = self.app._refresh_log_dialog
        path = os.path.join(self._tmp.name, "refresh.json")
        with mock.patch("zlib_dl.gui.refresh_log.filedialog.asksaveasfilename", return_value=path):
            state["export"]()
        self._pump(0.05)
        with open(path, encoding="utf-8") as handle:
            rows = json.load(handle)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source_text"], "手动")
        self.assertEqual(rows[0]["filter_text"], "2025–2026 年 · 简体中文 + 繁体中文")
        self.assertEqual([item["book_id"] for item in rows[0]["books"]], ["100", "99"])
        self.assertNotIn("content_key", rows[0])

    def test_refresh_log_records_manual_auto_failure_and_offline(self):
        import logging
        from zlib_dl.logs import log as zlog
        records = []

        class Capture(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())

        handler = Capture()
        zlog.addHandler(handler)
        try:
            with mock.patch.object(self.ctx.newbooks, "fetch_today", return_value=SearchPage(books=[book(100)])):
                self.app.refresh_newbooks(force=True)                 # 手动
                self._pump(0.3)
                self.ctx.settings.newbooks_auto_refresh = 10
                self.app._auto_refresh_newbooks()                     # 自动定时
                self._pump(0.3)
                self.app.refresh_newbooks(force=False, offline=True)  # 离线读缓存
                self._pump(0.3)
            self.assertTrue(any("最近收录手动刷新开始：" in text and "第 1 页" in text for text in records), records)
            self.assertTrue(any("最近收录自动刷新触发：" in text for text in records), records)
            self.assertTrue(any("最近收录刷新（离线）" in text and "取到 1 本" in text for text in records), records)

            records.clear()
            with mock.patch.object(self.ctx.newbooks, "fetch_today", side_effect=RuntimeError("网络断了")), \
                    mock.patch("tkinter.messagebox.showerror"):
                self.app.refresh_newbooks(force=True)
                self._pump(0.3)
            self.assertTrue(any("最近收录刷新（手动）" in text and "失败，网络断了" in text for text in records), records)

            records.clear()
            self.app.newbooks_year_from.set("2026")
            self.app.newbooks_year_to.set("2025")
            with mock.patch("tkinter.messagebox.showinfo") as info:
                self.app.refresh_newbooks(force=True)
                info.assert_called()
            self.assertTrue(any("已跳过，出版年份筛选无效" in text for text in records), records)
        finally:
            zlog.removeHandler(handler)

    def test_logs_page_can_filter_to_refresh_records_only(self):
        self.app.show_page("logs")
        self.app.clear_logs()
        self.app._evt_log({"level": "INFO", "text": "下载完成：某书.epub\n"})
        self.app._evt_log({"level": "INFO", "text": "最近收录手动刷新开始：2026-10-10 10:00:00（第 1 页，2025–2026 年 · 简繁中文）\n"})
        self.app._evt_log({"level": "INFO", "text": "最近收录刷新（自动）2026-10-10 10:10:00：成功，第 1 页取到 50 本（新出现 0 本）\n"})
        self.app.log_category_combo.set("刷新记录")
        self.app.log_category_combo.event_generate("<<ComboboxSelected>>")
        content = self.app.log_text.get("1.0", "end-1c")
        self.assertIn("最近收录手动刷新开始", content)
        self.assertIn("最近收录刷新（自动）", content)
        self.assertNotIn("下载完成：某书", content)
        # 筛选期间新到的日志也要即时按类型过滤
        self.app._evt_log({"level": "INFO", "text": "加入队列：另一本书\n"})
        self.app._evt_log({"level": "INFO", "text": "最近收录刷新（筛选）2026-10-10 10:20:00：成功，第 1 页取到 50 本\n"})
        content = self.app.log_text.get("1.0", "end-1c")
        self.assertNotIn("加入队列：另一本书", content)
        self.assertIn("最近收录刷新（筛选）", content)
        self.app.log_category_combo.set("全部")
        self.app.log_category_combo.event_generate("<<ComboboxSelected>>")
        self.assertIn("下载完成：某书", self.app.log_text.get("1.0", "end-1c"))

    def test_copy_title_button_and_context_menu(self):
        self.seed()
        self.app.show_refresh_log()
        self._pump(0.1)
        state = self.app._refresh_log_dialog
        state["events"].tree.selection_set(state["events"].tree.get_children()[0])
        self._pump(0.05)
        books = state["books"].tree
        rows = books.get_children()
        self.assertEqual(len(rows), 2)
        with mock.patch.object(self.root, "clipboard_clear"), \
                mock.patch.object(self.root, "clipboard_append") as append:
            # 右键被点中的那一行：复制它的书名
            with mock.patch.object(books, "identify_row", return_value=rows[1]), \
                    mock.patch("tkinter.Menu.tk_popup"):
                books.event_generate("<Button-3>", x=8, y=8)
            self._pump(0.05)
            menu = next(w for w in books.winfo_children() if w.winfo_class() == "Menu")
            menu.invoke("复制书名")
            append.assert_called_with("书99")
            # 工具栏按钮：复制当前选中的那一本
            books.selection_set(rows[0])
            books.focus(rows[0])
            button = find_button(state["dialog"], "复制书名")
            self.assertIsNotNone(button)
            button.invoke()
            append.assert_called_with("书100")
        # 没有选中书目时给出提示，不写剪贴板
        if books.selection():
            books.selection_remove(*books.selection())
        with mock.patch.object(self.app, "toast") as toast, \
                mock.patch.object(self.root, "clipboard_append") as append:
            state["copy_title"]()
            append.assert_not_called()
        self.assertIn("请先选择一本书", toast.call_args.args[0])

    def test_toolbar_button_opens_the_dialog_and_clear_needs_confirmation(self):
        self.seed()
        self.app.show_page("newbooks")
        self._pump(0.05)

        def find_button(widget, text):
            if widget.winfo_class() == "TButton" and str(widget.cget("text")) == text:
                return widget
            for child in widget.winfo_children():
                found = find_button(child, text)
                if found is not None:
                    return found
            return None

        button = find_button(self.app._pages["newbooks"], "刷新记录")
        self.assertIsNotNone(button, "工具栏应有“刷新记录”按钮")
        button.invoke()
        self._pump(0.05)
        state = self.app._refresh_log_dialog
        self.assertTrue(state["dialog"].winfo_exists())
        with mock.patch("zlib_dl.gui.refresh_log.messagebox.askyesno", return_value=False) as ask:
            state["clear"]()
            ask.assert_called_once()
        self.assertEqual(self.ctx.db.newbook_refresh_summary()["total_refreshes"], 1, "取消后不清空")
        with mock.patch("zlib_dl.gui.refresh_log.messagebox.askyesno", return_value=True):
            state["clear"]()
        self._pump(0.05)
        self.assertEqual(state["events"].tree.get_children(), ())
        self.assertEqual(self.ctx.db.newbook_refresh_summary()["total_refreshes"], 0)


if __name__ == "__main__":
    unittest.main()
