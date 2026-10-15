# -*- coding: utf-8 -*-
"""表格与布局一致性：列选择器全选/上下移、返回列表还原滚动位置、右键菜单统一、分页控件统一。"""
from __future__ import annotations

import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.test_queue_visuals import make_task
from zlib_dl import config
from zlib_dl.models import Book, SearchPage, TaskStatus


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class LayoutConsistencyGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.app.show_page(page)
        self.root.geometry("1280x820")
        self.root.deiconify()
        self._pump(.12)

    @staticmethod
    def command_labels(menu):
        return [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)
                if menu.type(i) in ("command", "cascade")]

    # —— 列选择器：全选 / 全不选 / 上移 / 下移 ——

    def test_columns_menu_select_all_and_move_are_available(self):
        self.show("search")
        table = self.app.search_table
        table._toggle_column("author")
        self.assertNotIn("author", table._visible_columns())
        with mock.patch("tkinter.Menu.tk_popup"):
            table.show_columns_menu()
        labels = self.command_labels(table.columns_menu)
        self.assertIn("全选列", labels)
        self.assertIn("全不选列（保留必选列）", labels)
        self.assertIn("调整列顺序", labels)
        order_titles = self.command_labels(table.columns_order_menu)
        for key in table._visible_columns():
            title = dict((key2, title2) for key2, title2, _ in table.columns)[key]
            self.assertIn(title, order_titles)
        # 全选 / 全不选
        table.columns_menu.invoke(table.columns_menu.index("全选列"))
        self.assertEqual(table._visible_columns(), list(table._column_order))
        table.columns_menu.invoke(table.columns_menu.index("全不选列（保留必选列）"))
        self.assertEqual(table._visible_columns(), ["checked", "title"])
        # 顺序：普通列可上/下移，“选择”列固定最左
        table.show_all_columns()
        visible = table._visible_columns()
        index = visible.index("author")
        table.move_column("author", -1)
        self.assertEqual(table._visible_columns().index("author"), index - 1)
        table.move_column("author", 1)
        self.assertEqual(table._visible_columns().index("author"), index)
        table.move_column("checked", 1)
        self.assertEqual(table._visible_columns()[0], "checked", "“选择”列固定最左")
        table.columns_menu.unpost()

    # —— 返回列表时回到原处 ——

    def test_scroll_position_survives_page_switch(self):
        for i in range(1, 121):
            self.ctx.downloads.queue.add(make_task(i, title="书 %03d" % i, status=TaskStatus.PLANNED.value))
        self.show("queue")
        self._wait_rows(self.app.queue_table, 120)
        tree = self.app.queue_table.tree
        tree.yview_moveto(0.5)
        self._pump(.05)
        before = tree.yview()[0]
        self.assertGreater(before, 0.2)
        self.app.show_page("home")
        self._pump(.1)
        self.app.show_page("queue")
        self.assertTrue(self._wait_until(
            lambda: abs(self.app.queue_table.tree.yview()[0] - before) < 0.06,
        ), "返回队列页应回到原来的滚动位置：before=%s now=%s" % (before, self.app.queue_table.tree.yview()))

    # —— 右键菜单统一：复制书名 / 作者 / 链接，打开详情 ——

    def test_book_menu_has_unified_copy_and_detail_actions(self):
        self.show("search")
        self.app._show_search_results(SearchPage(
            books=[Book(id="9", hash="zz", title="书九", author="作者甲", extension="epub")],
            page=1, total_pages=1, total_items=1))
        self._wait_rows(self.app.search_table, 1)
        table = self.app.search_table
        iid = table.tree.get_children()[0]
        x, y, width, height = table.tree.bbox(iid, "title")
        with mock.patch("tkinter.Menu.tk_popup"):
            table.tree.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
        self._pump(.05)
        menu = table.book_menu
        labels = self.command_labels(menu)
        for label in ("打开详情…", "复制书名", "复制作者", "复制书目链接"):
            self.assertIn(label, labels)
        menu.invoke(menu.index("复制作者"))
        self._pump(.05)
        self.assertEqual(self.root.clipboard_get(), "作者甲")
        menu.invoke(menu.index("复制书目链接"))
        self._pump(.05)
        self.assertIn("/book/9/zz", self.root.clipboard_get())
        with mock.patch.object(self.app, "show_book_detail_dialog") as detail:
            menu.invoke(menu.index("打开详情…"))
            detail.assert_called_once()

    # —— 分页控件统一：上一页 / 下一页 / 跳页 / 每页条数 ——

    def test_pager_controls_are_unified_with_page_size(self):
        for page in ("search", "newbooks", "history", "library"):
            pager = getattr(self.app, "%s_pager" % page)
            self.assertTrue(pager.frame.winfo_exists(), page)
            self.assertEqual(pager.prev.cget("text"), "上一页")
            self.assertEqual(pager.next.cget("text"), "下一页")
            self.assertEqual(pager.jump_button.cget("text"), "跳页")
            self.assertEqual([str(v) for v in pager.size_box.cget("values")],
                             [str(v) for v in config.PAGE_SIZE_CHOICES[page]])
            self.assertEqual(pager.size(), config.PAGE_SIZE_DEFAULTS[page])
        for i in range(105):
            self.ctx.db.record_download(book_id=str(i + 1), book_hash="h%d" % i, extension="epub",
                                        title="书 %03d" % i, author="甲")
        self.show("library")
        self._wait_rows(self.app.library_table, 100)
        self.assertIn("第 1 / 2 页", self.app.library_status.get())
        self.app.library_pager.size_var.set("50")
        self.app.library_pager._size_selected()
        self.assertTrue(self._wait_until(lambda: len(self.app.library_table.tree.get_children()) == 50))
        self.assertIn("第 1 / 3 页", self.app.library_status.get())
        self.assertEqual(self.ctx.settings.page_sizes["library"], 50)
        self.assertEqual(self.ctx.config_manager.load(force=True).page_sizes["library"], 50)

    def test_search_and_newbooks_page_size_flow_into_requests(self):
        page = SearchPage(books=[Book(id="1", hash="a", title="甲")], page=1, total_pages=2, total_items=30)
        self.show("search")
        with mock.patch.object(self.ctx.search, "search", return_value=page) as search:
            self.app.search_var.set("测试")
            self.app.do_search(1)
            self.assertTrue(self._wait_until(lambda: self.app._search_total_pages == 2), "第一次搜索结果先渲染完成")
            self.assertEqual(search.call_args.kwargs.get("limit"), 50)
            self.app.search_pager.size_var.set("20")
            self.app.search_pager._size_selected()
            self.assertTrue(self._wait_until(
                lambda: search.call_count >= 2 and search.call_args.kwargs.get("limit") == 20))
        self.assertEqual(self.ctx.config_manager.load(force=True).page_sizes["search"], 20)
        with mock.patch.object(self.ctx.newbooks, "fetch_today", return_value=SearchPage()) as fetch:
            self.app._newbooks_loaded = True
            self.app.newbooks_pager.size_var.set("30")
            self.app.newbooks_pager._size_selected()
            self.assertTrue(self._wait_until(lambda: fetch.called))
            self.assertEqual(fetch.call_args.kwargs.get("limit"), 30)
        self.assertEqual(self.ctx.config_manager.load(force=True).page_sizes["newbooks"], 30)


if __name__ == "__main__":
    unittest.main()
