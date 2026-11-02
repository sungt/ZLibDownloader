# -*- coding: utf-8 -*-
"""翻页 / 换条件后列表回到顶部；同一页刷新保持原位置（最近收录、搜索、书库、历史、队列、通知）。"""

from __future__ import annotations

import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Book, DownloadTask, SearchPage, TaskStatus


def books(page, count=50):
    return [Book(id="%d%02d" % (page, i), hash="h%d%02d" % (page, i), title="第%d页书%02d" % (page, i),
                 author="作者", extension="epub", year="2026") for i in range(count)]


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class PageTopTest(unittest.TestCase):
    tearDown = gui_fixture.GuiSmokeTest.tearDown

    def setUp(self):
        gui_fixture.GuiSmokeTest.setUp(self)
        # 回调里出异常时程序会弹错误框：这里记下来并判失败（否则测试会卡在弹窗上）
        self.errors = mock.patch("tkinter.messagebox.showerror").start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(lambda: self.assertFalse(self.errors.called, "界面回调出错：%s" % (self.errors.call_args,)))
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.root.geometry("1280x800")
        self.root.deiconify()
        self.app.show_page(page)
        self._pump(0.3)

    def scroll_down(self, table):
        table.tree.yview_moveto(0.5)
        self._pump(0.05)
        self.assertGreater(table.tree.yview()[0], 0.2, "前提：列表已经往下滚")

    def top(self, table):
        self._pump(0.05)
        return table.tree.yview()[0]

    def test_newbooks_next_page_starts_at_top_and_same_page_refresh_keeps_position(self):
        self.show("newbooks")
        table = self.app.newbooks_table
        self.app._show_newbooks(SearchPage(books=books(1), page=1, total_pages=3, total_items=150))
        self._pump(0.2)
        self.scroll_down(table)
        # 同一页刷新（如评分到达后重新筛选、自动刷新第 1 页）：不动
        self.app._show_newbooks(SearchPage(books=books(1), page=1, total_pages=3, total_items=150))
        self._pump(0.2)
        self.assertGreater(self.top(table), 0.2, "同一页刷新保持原位置")
        # 下一页：回到顶部
        self.app._show_newbooks(SearchPage(books=books(2), page=2, total_pages=3, total_items=150))
        self._pump(0.2)
        self.assertEqual(self.top(table), 0.0, "翻页后从第一行开始")

    def test_search_new_page_starts_at_top_and_local_rerender_keeps_position(self):
        self.show("search")
        table = self.app.search_table
        self.app._show_search_results(SearchPage(books=books(1), page=1, total_pages=3, query="书"))
        self._pump(0.2)
        self.scroll_down(table)
        self.app._show_search_results(self.app._last_search_page)   # 本页筛选切换后的重绘
        self.assertGreater(self.top(table), 0.2, "本页重绘保持原位置")
        self.app._show_search_results(SearchPage(books=books(2), page=2, total_pages=3, query="书"))
        self.assertEqual(self.top(table), 0.0, "下一页从第一行开始")

    def fill_records(self, count):
        for i in range(count):
            self.ctx.db.record_download(book_id=str(i + 1), book_hash="h%d" % i, extension="epub",
                                        title="书%03d" % i, author="作者")

    def test_library_and_history_page_changes_go_to_top(self):
        self.fill_records(150)
        for page, table, refresh in (("library", self.app.library_table, self.app.refresh_library),
                                     ("history", self.app.history_table, self.app.refresh_history)):
            with self.subTest(page=page):
                self.show(page)
                refresh(1)
                self.assertTrue(self._wait_until(lambda: len(table.tree.get_children()) >= 50, 5))
                self.scroll_down(table)
                refresh()   # 原页重载（下载完成、编辑后）
                self._pump(0.4)
                self.assertGreater(self.top(table), 0.2, "原页重载保持位置")
                refresh(2)
                self.assertTrue(self._wait_until(lambda: table.tree.yview()[0] == 0.0 and
                                                 len(table.tree.get_children()) == 50, 5), "下一页从第一行开始")

    def test_queue_filter_change_goes_to_top(self):
        self.ctx.downloads.stop(timeout=1)
        for i in range(80):
            self.ctx.downloads.queue.add(DownloadTask(id="t%d" % i, book_id=str(i), book_hash="h", title="任务%d" % i,
                                                      status=TaskStatus.COMPLETED.value))
        self.show("queue")
        table = self.app.queue_table
        self.scroll_down(table)
        self.app.queue_status_filter.set(TaskStatus.COMPLETED.label)
        self.app._queue_status_changed()
        self.assertEqual(self.top(table), 0.0)

    def test_show_view_only_scrolls_when_key_changes(self):
        from zlib_dl.gui.data_table import DataTable
        self.show("home")
        table = DataTable(self.app._pages["home"], columns=[("a", "A", 100)], height=5, show_tree=False)
        table.frame.pack()
        for i in range(60):
            table.add(("行%d" % i,), iid="r%d" % i)
        self.assertTrue(table.show_view(1))
        self.scroll_down(table)
        self.assertFalse(table.show_view(1))
        self.assertGreater(self.top(table), 0.2)
        self.assertTrue(table.show_view(2))
        self.assertEqual(self.top(table), 0.0)
        table.frame.destroy()


if __name__ == "__main__":
    unittest.main()
