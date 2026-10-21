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


if __name__ == "__main__":
    unittest.main()
