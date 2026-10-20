# -*- coding: utf-8 -*-
"""v1.3.2：队列插队、当前点击行高亮、账户序号、ZLibrary 专用图标。"""

from __future__ import annotations

import os
import time
import unittest
from dataclasses import replace
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.test_queue import ManagerTestCase
from zlib_dl.models import Book, DownloadTask, SearchPage, TaskStatus

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class JumpQueueTest(ManagerTestCase):
    def add(self, task_id, status=TaskStatus.WAITING.value, **extra):
        task = DownloadTask(id=task_id, book_id=task_id, book_hash="h", status=status, **extra)
        self.manager.queue.add(task)
        return task

    def order(self):
        waiting = [t for t in self.manager.queue.all() if t.status == TaskStatus.WAITING.value]
        return [t.id for t in sorted(waiting, key=lambda t: t.priority)]

    def test_jump_moves_selection_to_front_in_given_order(self):
        for name in "abcde":
            self.add(name)
        self.assertEqual(self.order(), list("abcde"))
        self.assertEqual(self.manager.jump_queue(["e", "c"]), 2)
        self.assertEqual(self.order(), ["e", "c", "a", "b", "d"])
        # 下一个被认领的就是插队的第一本
        import threading
        self.assertEqual(self.manager.queue.claim_waiting(threading.Event()).id, "e")

    def test_planned_paused_and_condition_tasks_are_started(self):
        self.add("a")
        self.add("p", status=TaskStatus.PLANNED.value)
        self.add("z", status=TaskStatus.PAUSED.value, pause_reason="manual", has_started=True)
        self.add("q", status=TaskStatus.WAITING_QUOTA.value)
        self.add("r", retry_at=time.time() + 600)       # 网络重试等待中
        self.assertEqual(self.manager.jump_queue(["p", "z", "q", "r"]), 4)
        self.assertEqual(self.order()[:4], ["p", "z", "q", "r"])
        self.assertEqual(self.manager.queue.get("r").retry_at, 0.0)
        for task_id in "pzq":
            self.assertEqual(self.manager.queue.get(task_id).status, TaskStatus.WAITING.value)

    def test_running_completed_and_unknown_tasks_are_ignored(self):
        self.add("a")
        self.add("done", status=TaskStatus.COMPLETED.value)
        running = self.add("run", status=TaskStatus.DOWNLOADING.value)
        self.manager.queue._running.add(running.id)
        self.assertFalse(self.manager.can_jump("run"))
        self.assertFalse(self.manager.can_jump("done"))
        self.assertEqual(self.manager.jump_queue(["run", "done", "missing"]), 0)
        self.assertEqual(self.manager.queue.get("run").status, TaskStatus.DOWNLOADING.value)

    def test_jump_lands_right_after_running_and_stays_below_finished(self):
        """插队紧跟正在下载的任务之后，不越过已完成记录跑到整个列表的最上面。"""
        self.add("done", status=TaskStatus.COMPLETED.value)
        self.add("old", status=TaskStatus.COMPLETED.value)
        running = self.add("run", status=TaskStatus.DOWNLOADING.value)
        self.manager.queue._running.add(running.id)
        self.add("a")
        self.add("b")
        self.assertEqual(self.manager.jump_queue(["b"]), 1)
        order = [t.id for t in sorted(self.manager.queue.all(), key=lambda item: item.priority)]
        self.assertEqual(order, ["done", "old", "run", "b", "a"], "已完成记录仍在上面，插队任务紧跟下载任务之后")
        # 正在下载的不受影响，插队任务仍是下一个被领取的
        import threading
        self.assertEqual(self.manager.queue.claim_waiting(threading.Event()).id, "b")

    def test_jump_without_running_tasks_stays_below_finished(self):
        """没有任务在下载时插到待下载队列最前，同样不越过已完成记录。"""
        self.add("done", status=TaskStatus.COMPLETED.value)
        self.add("a")
        self.add("b")
        self.manager.jump_queue(["b"])
        order = [t.id for t in sorted(self.manager.queue.all(), key=lambda item: item.priority)]
        self.assertEqual(order, ["done", "b", "a"])

    def test_multiple_jump_keeps_order_and_lands_after_running(self):
        self.add("done", status=TaskStatus.COMPLETED.value)
        running = self.add("run", status=TaskStatus.DOWNLOADING.value)
        self.manager.queue._running.add(running.id)
        for name in "abcd":
            self.add(name)
        self.assertEqual(self.manager.jump_queue(["d", "b"]), 2)
        order = [t.id for t in sorted(self.manager.queue.all(), key=lambda item: item.priority)]
        self.assertEqual(order, ["done", "run", "d", "b", "a", "c"])

    def test_jump_with_two_running_tasks_lands_after_the_last(self):
        """多账户并发时插队任务跟在最后一本正在下载的任务之后。"""
        self.add("done", status=TaskStatus.COMPLETED.value)
        run1 = self.add("run1", status=TaskStatus.DOWNLOADING.value)
        self.add("wait")
        run2 = self.add("run2", status=TaskStatus.DOWNLOADING.value)
        self.manager.queue._running.update({run1.id, run2.id})
        self.add("b")
        self.manager.jump_queue(["b"])
        order = [t.id for t in sorted(self.manager.queue.all(), key=lambda item: item.priority)]
        self.assertEqual(order, ["done", "run1", "wait", "run2", "b"])


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class Round6GuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def books(self):
        return [Book(id=str(i), hash="h", title="书%d" % i, author="甲", extension="epub") for i in range(1, 5)]

    def test_clicked_row_is_marked_and_follows_focus(self):
        self.app._show_search_results(SearchPage(books=self.books()))
        table = self.app.search_table
        tree = table.tree
        tree.focus("s-2-h")
        table._mark_current()
        self.assertIn("current", tree.item("s-2-h", "tags"))
        tree.focus("s-3-h")
        table._mark_current()
        self.assertNotIn("current", tree.item("s-2-h", "tags"))
        self.assertIn("current", tree.item("s-3-h", "tags"))
        # 其它代码改写这一行的标签（如下载状态色）时，高亮保留
        tree.item("s-3-h", tags=("downloaded",))
        self.assertEqual(set(tree.item("s-3-h", "tags")), {"current", "downloaded"})
        # 重新填充列表后不残留
        self.app._show_search_results(SearchPage(books=self.books()))
        self.assertFalse(any("current" in tree.item(i, "tags") for i in tree.get_children()))

    def test_current_row_style_is_distinct_from_selection(self):
        from zlib_dl.gui.theme import PALETTE as P
        from tkinter import font as tkfont
        tree = self.app.search_table.tree
        self.assertEqual(str(tree.tag_configure("current", "background")), P["ochre_soft"])
        self.assertNotEqual(P["ochre_soft"], P["selection"])
        self.assertEqual(tkfont.nametofont(str(tree.tag_configure("current", "font")), root=self.root).cget("weight"), "bold")

    def test_current_row_font_follows_font_size_setting(self):
        from tkinter import font as tkfont
        from zlib_dl.gui.widgets import setup_theme
        setup_theme(self.root, replace(self.ctx.settings, font_size=14))
        self.assertEqual(tkfont.nametofont("ZlibCurrentRow", root=self.root).cget("size"), 14)

    def test_click_marks_row_in_every_list(self):
        self.root.deiconify()
        self.app.show_page("search")
        self.app._show_search_results(SearchPage(books=self.books()))
        self._pump(0.2)
        tree = self.app.search_table.tree
        x, y, w, h = tree.bbox("s-2-h", "title")
        tree.event_generate("<ButtonPress-1>", x=x + 5, y=y + 5)
        tree.event_generate("<ButtonRelease-1>", x=x + 5, y=y + 5)
        self._pump(0.05)
        self.assertIn("current", tree.item("s-2-h", "tags"))

    def test_accounts_table_shows_sequence_numbers(self):
        table = self.app.accounts_table
        self.assertNotIn("tree", str(table.tree.cget("show")))
        self.assertEqual(table.tree.heading("no", "text"), "序号")
        accounts = [SimpleAccount(i) for i in range(3)]
        with mock.patch.object(self.ctx.accounts, "accounts", return_value=accounts):
            self.app._refresh_accounts_table()
        rows = table.tree.get_children()
        self.assertEqual([table.tree.set(r, "no") for r in rows], ["1", "2", "3"])
        self.assertEqual(table.tree.set(rows[1], "name"), "账户1")

    def test_queue_menu_jump_item(self):
        task = self.ctx.downloads.prepare_task(Book(id="7", hash="h", title="插队书", extension="epub"))
        self.ctx.downloads.queue.add(task)
        self.app._reload_queue_table()
        with mock.patch.object(self.ctx.downloads, "jump_queue", return_value=1) as jump:
            self.app.jump_queue_tasks([task.id])
        jump.assert_called_once_with([task.id])
        self.assertIn("已插队 1 本", self.app._toast.text())

    def test_queue_jump_lands_below_finished_and_after_downloading(self):
        """插队任务显示在已完成记录之下、正在下载的任务之后，而不是整个列表的最上面。"""
        self.ctx.downloads.stop(timeout=1)   # 同上：避免下载线程抢先改写刚加入任务的状态

        def task(number, status):
            book = Book(id=str(number), hash="h%d" % number, title="书%d" % number, author="甲", extension="epub")
            item = self.ctx.downloads.prepare_task(book)
            self.ctx.downloads.queue.add(item)
            self.ctx.downloads.queue.update(item.id, status=status)
            return item

        task(1, TaskStatus.COMPLETED.value)
        running = task(2, TaskStatus.DOWNLOADING.value)
        self.ctx.downloads.queue._running.add(running.id)
        task(3, TaskStatus.WAITING.value)
        waiting = task(4, TaskStatus.WAITING.value)
        self.app.show_page("queue")
        self.app._reload_queue_table()
        table = self.app.queue_table
        titles = lambda: [table.tree.set(row, "title") for row in table.tree.get_children()]
        self.assertEqual(titles(), ["书1", "书2", "书3", "书4"])
        self.assertEqual(self.ctx.downloads.jump_queue([waiting.id]), 1)
        self.app._reload_queue_table()
        self.assertEqual(titles(), ["书1", "书2", "书4", "书3"], "已完成的书仍在上面，插队书紧跟下载书之后")

    def test_queue_keeps_finished_above_active_even_with_legacy_jump_priority(self):
        """旧版插队留下的低优先级不能把正在下载 / 等待的任务顶到已完成记录上面，
        未完成任务统一排在窗口底部，进入队列页自动滚动到底部就能看到。"""
        # 先停下真实下载线程：任务刚加入时是“等待”，线程可能抢先把它改成“等待账户”，结果随线程先后变化
        self.ctx.downloads.stop(timeout=1)

        def task(number, status):
            book = Book(id=str(number), hash="h%d" % number, title="书%d" % number, author="甲", extension="epub")
            item = self.ctx.downloads.prepare_task(book)
            self.ctx.downloads.queue.add(item)
            self.ctx.downloads.queue.update(item.id, status=status)
            return item

        task(1, TaskStatus.COMPLETED.value)
        task(2, TaskStatus.COMPLETED.value)
        waiting_a = task(3, TaskStatus.WAITING.value)
        running = task(4, TaskStatus.DOWNLOADING.value)
        waiting_b = task(5, TaskStatus.WAITING.value)
        self.ctx.downloads.queue._running.add(running.id)
        for item, priority in ((waiting_a, -1), (running, -2), (waiting_b, 0)):
            self.ctx.downloads.queue.update(item.id, priority=priority)
        self.app.show_page("queue")
        self.app._reload_queue_table()
        table = self.app.queue_table
        self.assertEqual([table.tree.set(row, "title") for row in table.tree.get_children()],
                         ["书1", "书2", "书4", "书3", "书5"],
                         "已完成留在上面，未完成按优先级排在底部，下载中的仍在其前")


class SimpleAccount:
    def __init__(self, index):
        from types import SimpleNamespace
        from zlib_dl.models import AccountStatus
        self.record = SimpleNamespace(id="a%d" % index, enabled=True, downloads_today=0, downloads_remaining=10,
                                      domain="", last_used_at="", last_success_at="", email="", last_error="")
        self.session = SimpleNamespace(domain="")
        self.status = AccountStatus.OK
        self.display_name = "账户%d" % index


class IconTest(unittest.TestCase):
    def test_zlib_icon_files_have_all_sizes(self):
        from PIL import Image
        with Image.open(os.path.join(ROOT, "zlib_icon.ico")) as ico:
            self.assertEqual(sorted(ico.info["sizes"]), [(s, s) for s in (16, 20, 24, 28, 30, 32, 36, 40, 48, 56, 64, 72, 96, 128, 256)])
        with Image.open(os.path.join(ROOT, "zlib_icon.png")) as png:
            self.assertEqual(png.size, (512, 512))
            self.assertEqual(png.mode, "RGBA")
            self.assertEqual(png.getpixel((0, 0))[3], 0, "圆角外透明")

    def test_spec_uses_zlib_icon_not_shared_icon(self):
        with open(os.path.join(ROOT, "ZLibraryDownloader.spec"), encoding="utf-8") as handle:
            spec = handle.read()
        self.assertIn("icon=['zlib_icon.ico']", spec)
        self.assertNotIn("'app_icon.ico'", spec)

    def test_small_icons_are_drawn_crisp(self):
        from zlib_dl.gui.logo import render
        image = render(16).convert("RGBA")
        # 上横笔整行为米白（对齐整像素），不应出现半透明过渡
        row = [image.getpixel((x, 5)) for x in range(5, 11)]
        self.assertTrue(all(pixel[0] > 230 and pixel[1] > 225 for pixel in row), row)


class FakeWinApi:
    """模拟 user32/kernel32：记录 LoadImageW 的尺寸与 WM_SETICON 调用。"""

    def __init__(self, dpi=144):
        self.dpi = dpi
        self.loads, self.sent = [], []
        self.GetSystemMetrics = lambda index: {11: 32, 49: 16}[index]
        self.GetSystemMetricsForDpi = lambda index, dpi: {11: 32, 49: 16}[index] * dpi // 96
        self.GetDpiForWindow = lambda hwnd: self.dpi
        self.GetParent = lambda hwnd: 4242
        self.GetModuleHandleW = lambda name: 1

    def LoadImageW(self, module, name, kind, cx, cy, flags):
        self.loads.append((cx, flags))
        return 1000 + len(self.loads)

    def SendMessageW(self, hwnd, msg, wparam, lparam):
        self.sent.append((hwnd, msg, wparam, lparam))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class NativeIconTest(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        self.root = tk.Tk()
        self.root.withdraw()

    def tearDown(self):
        self.root.destroy()

    def test_loads_exact_sizes_for_current_dpi(self):
        from types import SimpleNamespace
        from zlib_dl.gui import winicon
        api = FakeWinApi(dpi=144)          # 150% 缩放：大图标 48，小图标 24
        with mock.patch.object(winicon, "os", SimpleNamespace(name="nt")), \
                mock.patch.object(winicon, "_api", return_value=api):
            self.assertTrue(winicon.apply_native_icon(self.root, "x.ico", force=True))
            self.assertEqual(sorted(size for size, _ in api.loads), [24, 48])
            self.assertTrue(all(flags == winicon.LR_LOADFROMFILE for _, flags in api.loads), "源码运行从 .ico 精确加载")
            self.assertEqual({(m[1], m[2]) for m in api.sent}, {(0x80, 1), (0x80, 0)})
            self.assertTrue(all(m[0] == 4242 for m in api.sent), "设置在 Tk 的外层窗口上")
            # 同一 DPI 不重复加载；强制重设复用缓存句柄
            self.assertTrue(winicon.apply_native_icon(self.root, "x.ico"))
            winicon.apply_native_icon(self.root, "x.ico", force=True)
            self.assertEqual(len(api.loads), 2)
            # 移到 100% 显示器：重新按 32/16 加载
            api.dpi = 96
            winicon.apply_native_icon(self.root, "x.ico")
            self.assertEqual(sorted(size for size, _ in api.loads[2:]), [16, 32])

    def test_non_windows_keeps_tk_icon(self):
        from zlib_dl.gui import winicon
        self.assertFalse(winicon.apply_native_icon(self.root, "x.ico") and os.name != "nt")
        self.assertTrue(os.path.exists(os.path.join(ROOT, "zlib_icon.ico")))


if __name__ == "__main__":
    unittest.main()
