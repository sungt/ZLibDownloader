# -*- coding: utf-8 -*-
"""v1.27.0 界面回归：点空白列不报错、文件被移走的提示、收录自动刷新失败补刷、窄列排序标题、有损文件的完成提示。"""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl import errors
from zlib_dl.models import Book, SearchPage


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class V127GuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def test_click_beyond_last_column_does_not_raise(self):
        """日志里的“界面操作失败：Invalid column index”：点在最后一列右侧空白处。"""
        book = Book(id="1", hash="a", title="书一", author="作者", extension="epub")
        self.app._show_search_results(SearchPage(books=[book]))
        tree = self.app.search_table.tree
        iid = tree.get_children()[0]
        event = SimpleNamespace(x=5, y=5, state=0)
        with mock.patch.object(tree, "identify_region", return_value="cell"), \
                mock.patch.object(tree, "identify_row", return_value=iid), \
                mock.patch.object(tree, "identify_column", return_value="#99"):
            self.assertEqual(self.app.search_checks.click(event), "break")
        self.assertIn(iid, tree.selection(), "默认整行点击模式下照常勾选")

    def test_missing_file_shows_toast_and_can_find_moved_copy(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        self.ctx.settings.download_dir = folder
        moved = os.path.join(folder, "子目录", "活着.epub")
        os.makedirs(os.path.dirname(moved))
        open(moved, "wb").close()
        with mock.patch.object(self.app, "toast") as toast, mock.patch("tkinter.messagebox.showwarning") as warn:
            self.app.reveal_file(os.path.join(folder, "活着.epub"))
            warn.assert_not_called()
            text, kind = toast.call_args.args
            self.assertIn("活着.epub", text)
            self.assertEqual(kind, "warning")
            action = toast.call_args.kwargs["action"]
        with mock.patch.object(self.app, "reveal_file") as reveal, mock.patch.object(self.app, "toast") as toast:
            action[1]()
            self.assertTrue(self._wait_until(lambda: reveal.called, 4))
            self.assertEqual(reveal.call_args.args[0], moved)
            self.assertIn("找到同名文件", toast.call_args.args[0])

    def test_auto_refresh_failure_retries_once_soon(self):
        self.ctx.settings.newbooks_auto_refresh = 10
        exc = errors.NetworkError("连接被重置")
        with mock.patch.object(self.app.root, "after", return_value="after#1") as after:
            self.app._newbooks_quick_retried = False
            self.app._schedule_newbooks_quick_retry(exc)
            self.assertEqual(after.call_args.args[0], self.app.QUICK_RETRY_SECONDS * 1000)
            after.reset_mock()
            self.app._schedule_newbooks_quick_retry(exc)
            after.assert_not_called()   # 每轮只补一次
            self.app._newbooks_quick_retried = False
            self.app._schedule_newbooks_quick_retry(errors.SessionExpiredError("x"))
            after.assert_not_called()   # 登录类错误补刷也没用
        self.ctx.settings.newbooks_auto_refresh = 0
        self.app._newbooks_quick_retried = False
        with mock.patch.object(self.app.root, "after") as after:
            self.app._schedule_newbooks_quick_retry(exc)
            after.assert_not_called()   # 自动刷新已关闭

    def test_narrow_rating_column_keeps_sort_arrow(self):
        book = Book(id="1", hash="a", title="书一", author="作者", extension="epub")
        self.app._show_search_results(SearchPage(books=[book]))
        self.app.search_sort_var.set("豆瓣评分")
        self.app._on_search_sort_changed()
        self.assertEqual(self.app.search_table.tree.heading("douban_rating", "text"), "评分 ↓")
        self.app.search_sort_var.set("默认")
        self.app._on_search_sort_changed()
        self.assertEqual(self.app.search_table.tree.heading("douban_rating", "text"), "豆瓣评分")
        self.app.library_table.set_sort_indicator("douban_rating", False)
        self.assertEqual(self.app.library_table.tree.heading("douban_rating", "text"), "评分 ↑")


    # —— 首页“最近收录”与收录页一致 ——

    def test_home_newbooks_uses_the_same_conditions_as_the_newbooks_page(self):
        self.ctx.settings.newbooks_filter = {"start": 2020, "end": 2026, "language": "简繁中文", "languages": []}
        books = [Book(id=str(900 + i), hash="h%d" % i, title="收录书%d" % i, author="作者", extension="epub")
                 for i in range(40)]
        page = SearchPage(books=books, page=1, total_pages=10, total_items=500)
        with mock.patch.object(self.ctx.newbooks, "fetch_today", return_value=page) as fetch:
            self.app._refresh_home_newbooks()
            self.assertTrue(self._wait_until(lambda: self.app.home_new_table.tree.get_children()))
        kwargs = fetch.call_args.kwargs
        self.assertEqual((kwargs["year_from"], kwargs["year_to"]), (2020, 2026), "以前首页固定用去年–今年")
        self.assertEqual(kwargs["limit"], self.app.page_size("newbooks"))
        self.assertFalse(kwargs["force"])
        rows = self.app.home_new_table.tree.get_children()
        self.assertEqual(len(rows), self.app.HOME_NEWBOOKS_ROWS)
        self.assertEqual(self.app.home_new_table.tree.set(rows[0], "title"), "收录书0")
        status = self.app.home_new_status.get()
        self.assertIn("出版年 2020–2026", status)
        self.assertIn("显示前 30 本", status)

    def test_newbooks_page_refresh_updates_home_list(self):
        fresh = [Book(id=str(800 + i), hash="f%d" % i, title="刚收录%d" % i, author="作者", extension="pdf")
                 for i in range(3)]
        page = SearchPage(books=fresh, page=1, total_pages=1, total_items=3)
        self.app.newbooks_year_from.set("2020")
        self.app.newbooks_year_to.set("2026")
        with mock.patch.object(self.ctx.newbooks, "fetch_today", return_value=page):
            self.app.refresh_newbooks(force=True, source="manual")
            self.assertTrue(self._wait_until(lambda: len(self.app.home_new_table.tree.get_children()) == 3, 4))
        titles = [self.app.home_new_table.tree.set(i, "title") for i in self.app.home_new_table.tree.get_children()]
        self.assertEqual(titles, ["刚收录0", "刚收录1", "刚收录2"], "收录页刷新后首页立即换成同一批书")
        self.assertEqual(self.ctx.settings.newbooks_filter["start"], 2020)


if __name__ == "__main__":
    unittest.main()
