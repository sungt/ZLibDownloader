# -*- coding: utf-8 -*-
"""界面低成本快赢：失败错误查看/复制、列宽双击自适应、Ctrl+C 复制行、
书库跳页、设置搜索、托盘暂停/继续全部。"""
from __future__ import annotations

import time
import unittest
from unittest import mock

from zlib_dl.models import DownloadTask, TaskStatus
from tests.zlib import test_gui_smoke as gui_fixture


def failed_task(number: int, *, error: str, error_kind: str = "network") -> DownloadTask:
    return DownloadTask(id="t%d" % number, book_id=str(number), title="书 %d" % number, author="作者",
                        status=TaskStatus.FAILED.value, error=error, error_kind=error_kind)


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class LowCostWinsGuiTest(unittest.TestCase):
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

    def labels(self, menu):
        return [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) == "command"]

    # —— 队列失败任务：查看与复制完整错误 ——

    def test_failed_task_error_can_be_viewed_and_copied(self):
        item = failed_task(1, error="连接超时：\n第二行细节")
        item.retries = 2
        item.updated_at = "2026-10-15 10:00"
        self.ctx.downloads.queue.add(item)
        self.show("queue")
        self._wait_rows(self.app.queue_table, 1)
        text = self.app.failed_task_text(item)
        self.assertIn("网络 / 网站端故障", text)
        self.assertIn("已重试：2 次", text)
        self.assertIn("第二行细节", text, "完整错误不能被截断")
        self.assertEqual(self.app.failed_task_ids([item.id]), [item.id])
        self.app.copy_failed_task_errors([item.id])
        self.assertIn("第二行细节", self.root.clipboard_get())
        window = self.app.show_task_error_details([item.id])
        self.assertIsNotNone(window)
        self.assertEqual(window.title(), "任务错误详情（1 项）")
        self.assertIn("连接超时", window.error_text.get("1.0", "end-1c"))
        window.destroy()

    def test_queue_context_and_more_menu_expose_error_actions(self):
        item = failed_task(2, error="域名解析失败")
        self.ctx.downloads.queue.add(item)
        self.show("queue")
        self._wait_rows(self.app.queue_table, 1)
        table = self.app.queue_table
        iid = table.tree.get_children()[0]
        x, y, width, height = table.tree.bbox(iid, "title")
        with mock.patch("tkinter.Menu.tk_popup"):
            table.tree.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
        self._pump(.05)
        labels = self.labels(table.book_menu)
        self.assertIn("查看错误详情…", labels)
        self.assertIn("复制错误信息", labels)
        table.book_menu.invoke(table.book_menu.index("复制错误信息"))
        self._pump(.05)
        self.assertIn("域名解析失败", self.root.clipboard_get())
        with mock.patch("tkinter.Menu.post"):
            self.app.queue_more_menu()
        more = self.labels(self.app.queue_more)
        self.assertIn("查看失败详情", more)
        self.assertIn("复制失败信息", more)

    # —— 表头分隔线双击：列宽自适应 ——

    def test_double_click_separator_fits_column_to_content(self):
        db = self.ctx.db
        db.record_download(book_id="1", book_hash="a", extension="epub",
                           title="一本名字特别长的书" * 4, author="甲")
        self.show("library")
        self._wait_rows(self.app.library_table, 1)
        table = self.app.library_table
        tree = table.tree
        expected = table._content_width("title")
        positions = [x for x in range(1, tree.winfo_width())
                     if tree.identify_region(x, 12) == "separator"
                     and tree.column(tree.identify_column(x), "id") == "title"]
        self.assertTrue(positions, "应能找到 title 列右分隔线")
        x = positions[len(positions) // 2]
        tree.event_generate("<ButtonPress-1>", x=x, y=12)
        tree.event_generate("<ButtonRelease-1>", x=x, y=12)
        tree.event_generate("<ButtonPress-1>", x=x + 2, y=12)   # 同像素两次合成按下会被当成一次点击
        tree.event_generate("<ButtonRelease-1>", x=x + 2, y=12)
        self._pump(.08)
        self.assertEqual(tree.column("title", "width"), expected)
        self.assertTrue(table._manual_widths, "自适应后不再被窗口宽度联动改写")

    # —— Ctrl+C：选中行复制为制表符文本 ——

    def test_ctrl_c_copies_selected_rows_with_visible_columns(self):
        db = self.ctx.db
        db.record_download(book_id="1", book_hash="a", extension="epub", title="甲书", author="张三")
        db.record_download(book_id="2", book_hash="b", extension="pdf", title="乙书", author="李四")
        self.show("library")
        table = self.app.library_table
        self._wait_rows(table, 2)
        tree = table.tree
        tree["displaycolumns"] = ("title", "author")
        rows = tree.get_children()
        tree.selection_set(rows)
        tree.focus(rows[0])
        tree.focus_force()
        tree.event_generate("<Control-c>")
        self._pump(.05)
        lines = self.root.clipboard_get().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertEqual([len(line.split("\t")) for line in lines], [2, 2], "只复制当前可见列")
        self.assertEqual({line.split("\t")[0] for line in lines}, {"甲书", "乙书"})

    # —— 书库跳页 ——

    def test_library_jump_page_entry(self):
        db = self.ctx.db
        for i in range(105):
            db.record_download(book_id=str(i + 1), book_hash="h%d" % i, extension="epub",
                               title="书 %03d" % i, author="甲")
        self.show("library")
        table = self.app.library_table
        self._wait_rows(table, 100)
        self.assertIn("第 1 / 2 页", self.app.library_status.get())
        self.assertEqual(self.app.library_page_var.get(), "1")
        self.app.library_page_var.set("2")
        self.app.jump_library_page()
        self.assertTrue(self._wait_until(lambda: "第 2 / 2 页" in self.app.library_status.get()))
        self.assertEqual(len(table.tree.get_children()), 5)
        with mock.patch("tkinter.messagebox.showinfo") as info:
            self.app.library_page_var.set("abc")
            self.app.jump_library_page()
        info.assert_called_once()
        self.assertEqual(self.app.library_page_var.get(), "abc", "非法输入保留，等待用户改正")

    # —— 设置搜索 ——

    def test_settings_search_locates_tab_and_field(self):
        self.show("settings")
        app = self.app
        self.assertTrue(app.settings_search_entry.winfo_exists())

        def search(query, expected):
            # 键盘事件按焦点派发；窗口不一定拿到系统焦点，用 focus_force 强制并把重发当作双保险
            deadline = time.monotonic() + 5
            hint = ''
            while time.monotonic() < deadline:
                app.settings_search_entry.focus_force()
                app.settings_search_var.set(query)
                app.settings_search_entry.event_generate("<Return>")
                self._pump(.05)
                hint = app.settings_search_hint.get()
                if expected in hint:
                    return hint
            return hint

        self.assertIn("已定位", search("代理", "已定位"))
        self.assertEqual(app.settings_notebook.tab(app.settings_notebook.select(), "text"), "网络")
        self.assertIn("已定位", search("浅色", "已定位"))
        self.assertEqual(app.settings_notebook.tab(app.settings_notebook.select(), "text"), "界面", "当前值命中时也要能定位")
        self.assertIn("已切换到", search("数据", "已切换到"))
        self.assertEqual(app.settings_notebook.tab(app.settings_notebook.select(), "text"), "数据")
        self.assertIn("没有找到", search("不存在设置项 xyz", "没有找到"))


if __name__ == "__main__":
    unittest.main()
