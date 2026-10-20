# -*- coding: utf-8 -*-
"""批量与搜索效率：搜索页浮动条“复制”、只看未下载、队列全选同类失败。"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from zlib_dl.models import Book, DownloadTask, SearchPage, TaskStatus
from zlib_dl.gui.widgets import book_iid
from tests.zlib import test_gui_smoke as gui_fixture


def make_book(number: int, title: str = "") -> Book:
    return Book(id=str(number), hash="h%d" % number, title=title or "书 %d" % number,
                author="作者", extension="epub", filesize=1024)


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class BulkSearchGuiTest(unittest.TestCase):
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

    # —— 浮动操作条：复制 ——

    def test_search_selection_bar_copies_visible_columns(self):
        self.show("search")
        books = [make_book(1, "甲书"), make_book(2, "乙书")]
        self.app._show_search_results(SearchPage(books=books))
        tree = self.app.search_table.tree
        self._wait_rows(self.app.search_table, 2)
        rows = tree.get_children()
        tree.selection_set(rows)
        self.app._sync_search_selection()
        self.assertEqual(str(self.app.search_copy_button.cget("state")), "normal")
        self.app.copy_search_selection()
        self._pump(.05)
        lines = self.root.clipboard_get().splitlines()
        self.assertEqual(len(lines), 2, "两行都要复制")
        self.assertTrue(all("\t" in line for line in lines), "制表符分隔")
        self.assertIn("已复制 2 行", self.app._toast.text())
        # 没有勾选时提示，不写入剪贴板
        tree.selection_remove(*rows)
        self.app._sync_search_selection()
        self.assertEqual(str(self.app.search_copy_button.cget("state")), "disabled")
        with mock.patch.object(self.root, "clipboard_append") as append:
            self.app.copy_search_selection()
        append.assert_not_called()

    # —— 只看未下载 ——

    def test_search_only_undownloaded_hides_records_and_persists(self):
        missing, present, fresh, queued = (make_book(i) for i in range(1, 5))
        self.ctx.db.record_download(book_id=missing.id, book_hash=missing.hash, extension="epub",
                                    title=missing.title, author=missing.author,
                                    file_path=os.path.join(self._tmp.name, "missing.epub"))
        saved = os.path.join(self._tmp.name, "present.epub")
        with open(saved, "wb") as handle:
            handle.write(b"epub")
        self.ctx.db.record_download(book_id=present.id, book_hash=present.hash, extension="epub",
                                    title=present.title, author=present.author, file_path=saved)
        self.ctx.downloads.queue.add(DownloadTask(id="q1", book_id=queued.id, book_hash=queued.hash,
                                                  extension="epub", title=queued.title,
                                                  status=TaskStatus.PAUSED.value, pause_reason="manual"))
        self.show("search")
        self.app._show_search_results(SearchPage(books=[missing, present, fresh, queued]))
        self._wait_rows(self.app.search_table, 4)
        self.app.search_only_undownloaded.set(True)
        self.app._toggle_search_only_undownloaded()
        self.assertTrue(self._wait_until(
            lambda: set(self.app.search_table.tree.get_children()) == {book_iid("s", fresh), book_iid("s", queued)}),
            "已下载的两本应隐藏，未下载和已在队列的保留：%s" % (self.app.search_table.tree.get_children(),))
        self.assertIn("隐藏下载记录 2 本", self.app.search_status_var.get())
        self.assertTrue(self.ctx.config_manager.load(force=True).search_only_undownloaded, "开关写入设置文件")
        self.app.search_only_undownloaded.set(False)
        self.app._toggle_search_only_undownloaded()
        self._wait_rows(self.app.search_table, 4)
        self.assertFalse(self.ctx.config_manager.load(force=True).search_only_undownloaded)

    # —— 队列：一键全选同类失败 ——

    def test_queue_menu_selects_same_kind_failures(self):
        tasks = [
            DownloadTask(id="n1", book_id="1", book_hash="a", title="网络一", status=TaskStatus.FAILED.value,
                         error="超时", error_kind="network"),
            DownloadTask(id="n2", book_id="2", book_hash="b", title="网络二", status=TaskStatus.FAILED.value,
                         error="重置", error_kind="network"),
            DownloadTask(id="q1", book_id="3", book_hash="c", title="额度", status=TaskStatus.FAILED.value,
                         error="额度耗尽", error_kind="quota"),
        ]
        for task in tasks:
            self.ctx.downloads.queue.add(task)
        self.show("queue")
        table = self.app.queue_table
        self._wait_rows(table, 3)
        x, y, width, height = table.tree.bbox("task-n1", "title")
        with mock.patch("tkinter.Menu.tk_popup"):
            table.tree.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
        self._pump(.05)
        menu = table.book_menu
        label = "全选同类失败（2 项）…"
        self.assertIn(label, [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) == "command"])
        menu.invoke(menu.index(label))
        self._pump(.05)
        self.assertEqual(set(table.tree.selection()), {"task-n1", "task-n2"}, "只选同一失败原因的失败行")
        for iid in table.tree.get_children():
            self.assertEqual(table.tree.set(iid, "checked"), "☑" if iid in ("task-n1", "task-n2") else "☐")
        self.assertIn("已选中同类失败 2 项", self.app._toast.text())


if __name__ == "__main__":
    unittest.main()
