# -*- coding: utf-8 -*-
"""跳页输入是数字输入框：上下小箭头、鼠标滚轮、↑↓ 键都能增减页码。

搜索、最近收录、下载历史、本地书库共用 PagerBar，这里逐个核对四个分页条都是
Spinbox，并在书库页验完整交互（滚轮 / X11 滚轮 / 箭头键 / 回车翻页 / 上下限）。
"""
from __future__ import annotations

import unittest

from tests.zlib import test_gui_smoke as gui_fixture


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class PagerJumpTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.app.show_page(page)
        self.root.geometry("1280x820")
        self.root.deiconify()
        self._pump(.15)

    def _fill_library(self, count=105):
        for i in range(count):
            self.ctx.db.record_download(book_id=str(i + 1), book_hash="h%d" % i, extension="epub",
                                        title="书 %03d" % i, author="甲")

    # —— 四个分页条统一用数字输入框 ——

    def test_all_pagers_use_number_spinner(self):
        for page in ("search", "newbooks", "history", "library"):
            pager = getattr(self.app, "%s_pager" % page)
            entry = pager.page_entry
            self.assertEqual(entry.winfo_class(), "TSpinbox", page)
            self.assertEqual(int(float(entry.cget("from"))), 1, page)
            self.assertEqual(int(float(entry.cget("increment"))), 1, page)
            for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                self.assertTrue(entry.bind(sequence), "%s 的跳页输入应响应 %s" % (page, sequence))

    # —— 书库页：滚轮 / 箭头 / 回车 ——

    def test_library_page_spinner_wheel_and_arrows(self):
        self._fill_library(105)
        self.show("library")
        self._wait_rows(self.app.library_table, 100)
        pager = self.app.library_pager
        entry = pager.page_entry
        self.assertEqual(int(float(entry.cget("to"))), 2, "增减的上限跟着总页数走")
        self.assertEqual(pager.page_var.get(), "1")

        entry.event_generate("<MouseWheel>", delta=120)
        self._pump(.05)
        self.assertEqual(pager.page_var.get(), "2", "滚轮一格一页")
        self.assertIn("第 1 / 2 页", self.app.library_status.get(), "滚轮只改数字，按“跳页”才翻页")

        entry.event_generate("<MouseWheel>", delta=120)
        self._pump(.05)
        self.assertEqual(pager.page_var.get(), "2", "到最后一页不再往上加")

        entry.event_generate("<MouseWheel>", delta=-120)
        self._pump(.05)
        self.assertEqual(pager.page_var.get(), "1")
        entry.event_generate("<MouseWheel>", delta=-120)
        self._pump(.05)
        self.assertEqual(pager.page_var.get(), "1", "第一页不再往下减")

        # X11 用 Button-4 / Button-5 上报滚轮
        entry.event_generate("<Button-4>")
        self._pump(.05)
        self.assertEqual(pager.page_var.get(), "2")
        entry.event_generate("<Button-5>")
        self._pump(.05)
        self.assertEqual(pager.page_var.get(), "1")

        # 输入框右侧的小箭头（键盘 ↑↓ 与点箭头走同一段 ttk 增减逻辑）
        # 键盘事件按焦点派发；并行测试时别的窗口可能抢走焦点，抢回焦点后重发（双保险）
        def press(key, expected):
            for _ in range(5):
                entry.focus_force()
                self._pump(.05)
                entry.event_generate(key)
                self._pump(.05)
                if pager.page_var.get() == expected:
                    break
            self.assertEqual(pager.page_var.get(), expected)
        press("<Up>", "2")
        press("<Down>", "1")

        # 改完数字回车（或点“跳页”）才真的翻页
        entry.event_generate("<MouseWheel>", delta=120)
        self._pump(.05)
        entry.event_generate("<Return>")
        self.assertTrue(self._wait_until(lambda: "第 2 / 2 页" in self.app.library_status.get()))
        self.assertEqual(len(self.app.library_table.tree.get_children()), 5)
        self.assertEqual(pager.page_var.get(), "2", "翻页后输入框回填当前页")
        self.assertEqual(int(float(entry.cget("to"))), 2)

    # —— 非法输入仍然保留，等用户改正 ——

    def test_spinner_keeps_bad_input_and_recovers_by_wheel(self):
        self._fill_library(105)
        self.show("library")
        self._wait_rows(self.app.library_table, 100)
        pager = self.app.library_pager
        pager.page_var.set("abc")
        pager.page_entry.event_generate("<MouseWheel>", delta=120)
        self._pump(.05)
        self.assertEqual(pager.page_var.get(), "2", "不是数字时从第 1 页起算")

    # —— 输入框里的数字改了但还没跳页时，上一页 / 下一页仍按“当前页”加减 ——

    def test_prev_next_follow_current_page_not_edited_number(self):
        self._fill_library(305)          # 每页 100 本 → 4 页
        self.show("library")
        self._wait_rows(self.app.library_table, 100)
        pager = self.app.library_pager
        self.assertIn("第 1 / 4 页", self.app.library_status.get())
        self.assertEqual(str(pager.prev.cget("state")), "disabled", "第一页没有上一页")
        pager.page_var.set("3")          # 只改数字，还没翻页
        self._pump(.05)
        self.assertIn("第 1 / 4 页", self.app.library_status.get())
        self.app.library_next.invoke()
        self.assertTrue(self._wait_until(lambda: "第 2 / 4 页" in self.app.library_status.get()),
                        "下一页按当前页 +1，不会被输入框里的 3 带跑")
        self.assertEqual(pager.page_var.get(), "2", "翻页后输入框回填当前页")


if __name__ == "__main__":
    unittest.main()
