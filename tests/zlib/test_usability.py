# -*- coding: utf-8 -*-
"""v1.4.0 可用性改进回归：Del 删除、取消选择置灰、自动刷新、队首/队尾、首页卡片、输入框右键粘贴。

全部使用隔离数据目录与假网络；GUI 用例在无图形环境自动跳过。
"""

from __future__ import annotations

import os
import tempfile
import tkinter as tk
import time
import unittest
from types import SimpleNamespace
from pathlib import Path
from tkinter import ttk
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.db import DatabaseManager
from zlib_dl.gui.widgets import build_input_menu
from zlib_dl.models import Book, SearchPage, TaskStatus


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class UsabilityGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def _wait_for_rows(self, table, expected, timeout: float = 5.0) -> None:
        """等待表格内容变成指定元组（行数不变时不能用 _wait_rows）。"""
        end = time.time() + timeout
        while time.time() < end:
            self.root.update()
            time.sleep(0.02)
            if table.tree.get_children() == expected:
                return
        self.assertEqual(table.tree.get_children(), expected)

    def show(self, page):
        self.app.show_page(page)
        self.root.deiconify()
        self._pump(0.1)

    def task(self, number, status=TaskStatus.PLANNED.value):
        book = Book(id=str(number), hash="a%d" % number, title="书目%d" % number, author="作者", extension="epub")
        task = self.ctx.downloads.prepare_task(book)
        task.status = status
        self.ctx.downloads.queue.add(task)
        return task

    def command_index(self, menu, label):
        return next(index for index in range(menu.index("end") + 1)
                    if menu.type(index) == "command" and menu.entrycget(index, "label") == label)

    # —— 1. Del 删除 ——

    def test_delete_key_removes_history_records_without_confirmation(self):
        for number in (1, 2):
            self.ctx.db.record_download(book_id=str(number), book_hash="a%d" % number, extension="epub",
                                        title="书%d" % number, author="作者")
        self.show("history")
        self._pump(0.2)
        table = self.app.history_table
        rows = table.tree.get_children()
        self.assertEqual(len(rows), 2)
        table.tree.selection_set(rows[0])
        self.assertTrue(table.tree.bind("<Delete>"), "历史列表应绑定 Del")
        with mock.patch("tkinter.messagebox.askyesno") as confirm:
            self.app._history_delete_shortcut()
            confirm.assert_not_called()
        self.assertEqual(self.ctx.db.history_count(), 1)

    def test_delete_key_in_library_confirms_before_recycling_files(self):
        """删除真实文件前默认确认一次：点一行 + Del 很容易误触，重下要再花额度。"""
        path = str(Path(self._tmp.name) / "owned.epub")
        Path(path).write_bytes(b"fixture")
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="",
                                    file_path=path)
        self.show("library")
        self._wait_rows(self.app.library_table, 1)
        table = self.app.library_table
        table.tree.selection_set(table.tree.get_children()[0])
        self.assertTrue(table.tree.bind("<Delete>"), "书库应绑定 Del")
        with mock.patch("zlib_dl.data_tools.recycle_files") as recycle, \
                mock.patch("tkinter.messagebox.askyesno", return_value=True) as confirm:
            self.app._library_delete_selected()
            confirm.assert_called_once()
            recycle.assert_called_once_with([path])
        self.assertIsNone(self.ctx.db.find_download("1", "a", "epub"))
        self._wait_rows(table, 0)

    def test_delete_key_in_library_keeps_everything_when_confirmation_is_declined(self):
        path = str(Path(self._tmp.name) / "keep.epub")
        Path(path).write_bytes(b"fixture")
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="",
                                    file_path=path)
        self.show("library")
        self._wait_rows(self.app.library_table, 1)
        table = self.app.library_table
        table.tree.selection_set(table.tree.get_children()[0])
        with mock.patch("zlib_dl.data_tools.recycle_files") as recycle, \
                mock.patch("tkinter.messagebox.askyesno", return_value=False):
            self.app._library_delete_selected()
            recycle.assert_not_called()
        self.assertIsNotNone(self.ctx.db.find_download("1", "a", "epub"), "取消后记录与文件都应保留")
        self._wait_rows(table, 1)

    def test_delete_key_can_skip_confirmation_by_setting(self):
        """设置里关掉确认后恢复旧版行为（文件移入回收站，不弹确认）。"""
        self.ctx.settings.confirm_delete_files = False
        path = str(Path(self._tmp.name) / "owned.epub")
        Path(path).write_bytes(b"fixture")
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="",
                                    file_path=path)
        self.show("library")
        self._wait_rows(self.app.library_table, 1)
        table = self.app.library_table
        table.tree.selection_set(table.tree.get_children()[0])
        with mock.patch("zlib_dl.data_tools.recycle_files") as recycle, \
                mock.patch("tkinter.messagebox.askyesno") as confirm:
            self.app._library_delete_selected()
            recycle.assert_called_once_with([path])
            confirm.assert_not_called()
        self.assertIsNone(self.ctx.db.find_download("1", "a", "epub"))

    def test_delete_key_on_missing_file_record_does_not_ask(self):
        """文件已经不在本地时只删记录，不弹确认。"""
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="",
                                    file_path=str(Path(self._tmp.name) / "gone.epub"))
        self.show("library")
        self._wait_rows(self.app.library_table, 1)
        table = self.app.library_table
        table.tree.selection_set(table.tree.get_children()[0])
        with mock.patch("tkinter.messagebox.askyesno") as confirm:
            self.app._library_delete_selected()
            confirm.assert_not_called()
        self.assertIsNone(self.ctx.db.find_download("1", "a", "epub"))

    def test_delete_key_removes_selected_queue_tasks_without_confirmation(self):
        tasks = [self.task(number) for number in (1, 2, 3)]
        self.show("queue")
        table = self.app.queue_table
        self._wait_rows(table, 3)
        table.tree.selection_set(["task-" + tasks[0].id, "task-" + tasks[1].id])
        self.assertTrue(table.tree.bind("<Delete>"), "队列应绑定 Del")
        with mock.patch("tkinter.messagebox.askyesno") as confirm:
            self.app._queue_delete_selected()
            self._pump(0.1)
            confirm.assert_not_called()
        self.assertEqual([task.id for task in self.ctx.downloads.queue.all()], [tasks[2].id])

    def test_delete_key_on_home_recent_removes_history_records(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="")
        self.show("home")
        self._pump(0.2)
        table = self.app.home_recent_table
        self.assertTrue(table.tree.get_children())
        table.tree.selection_set(table.tree.get_children()[0])
        self.assertTrue(table.tree.bind("<Delete>"), "首页最近下载应绑定 Del")
        with mock.patch("tkinter.messagebox.askyesno") as confirm:
            self.app._home_recent_delete()
            confirm.assert_not_called()
        self.assertEqual(self.ctx.db.history_count(), 0)
        self.assertEqual(table.tree.get_children(), ())

    def test_delete_key_accepts_clicked_row_without_checkbox(self):
        """点击一行只移动焦点（不要求先勾选）；不勾选也能按 Del 删除。"""
        for number in (1, 2):
            self.ctx.db.record_download(book_id=str(number), book_hash="a%d" % number, extension="epub",
                                        title="书%d" % number, author="作者")
        self.show("history")
        self._pump(0.2)
        table = self.app.history_table
        table.tree.focus(table.tree.get_children()[0])
        self.assertFalse(table.tree.selection(), "点击行不应产生勾选")
        self.app._history_delete_shortcut()
        self.assertEqual(self.ctx.db.history_count(), 1)

    def test_delete_key_in_library_accepts_clicked_row(self):
        path = str(Path(self._tmp.name) / "clicked.epub")
        Path(path).write_bytes(b"fixture")
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="",
                                    file_path=path)
        self.show("library")
        self._wait_rows(self.app.library_table, 1)
        table = self.app.library_table
        table.tree.focus(table.tree.get_children()[0])
        self.assertFalse(table.tree.selection())
        with mock.patch("zlib_dl.data_tools.recycle_files") as recycle,                 mock.patch("tkinter.messagebox.askyesno", return_value=True):
            self.app._library_delete_selected()
            recycle.assert_called_once_with([path])
        self.assertIsNone(self.ctx.db.find_download("1", "a", "epub"))

    def test_delete_key_in_queue_accepts_clicked_row(self):
        tasks = [self.task(number) for number in (1, 2)]
        self.show("queue")
        table = self.app.queue_table
        self._wait_rows(table, 2)
        table.tree.focus("task-" + tasks[0].id)
        self.assertFalse(table.tree.selection())
        self.app._queue_delete_selected()
        self.assertEqual([task.id for task in self.ctx.downloads.queue.all()], [tasks[1].id])

    def test_delete_key_on_home_recent_accepts_clicked_row(self):
        for number in (1, 2):
            self.ctx.db.record_download(book_id=str(number), book_hash="a%d" % number, extension="epub",
                                        title="书%d" % number, author="")
        self.show("home")
        self._pump(0.2)
        table = self.app.home_recent_table
        table.tree.focus(table.tree.get_children()[0])
        table.tree.selection_remove(*table.tree.selection())
        self.app._home_recent_delete()
        self.assertEqual(self.ctx.db.history_count(), 1)

    def test_deletion_rows_prefers_checked_over_focus(self):
        from zlib_dl.gui.table_tools import deletion_rows
        for number in (1, 2):
            self.ctx.db.record_download(book_id=str(number), book_hash="a%d" % number, extension="epub",
                                        title="书%d" % number, author="")
        self.show("history")
        self._pump(0.2)
        table = self.app.history_table
        rows = table.tree.get_children()
        table.tree.selection_set(rows[0])
        table.tree.focus(rows[1])
        self.assertEqual(deletion_rows(table), [rows[0]], "有勾选时优先批量删除勾选项")
        table.tree.selection_remove(*rows)
        self.assertEqual(deletion_rows(table), [rows[1]], "无勾选时退回点击（焦点）行")

    # —— 2. 最近收录“取消选择”置灰 ——

    def test_newbooks_clear_button_grays_out_until_selection_exists(self):
        self.show("newbooks")
        button = self.app.newbooks_clear_button
        self.assertIn("disabled", button.state())
        book = Book(id="1", hash="a", title="书一", extension="epub")
        self.app._show_newbooks(SearchPage(books=[book], page=1, total_pages=1, total_items=1))
        self._wait_rows(self.app.newbooks_table, 1)
        self.assertIn("disabled", button.state())
        self.app.newbooks_table.tree.selection_set("n-1-a")
        self.app.newbooks_checks.sync()
        self.assertNotIn("disabled", button.state())
        button.invoke()
        self._pump(0.05)
        self.assertIn("disabled", button.state())
        self.assertEqual(self.app.newbooks_table.tree.selection(), ())

    # —— 3. 最近收录自定义时间自动刷新 ——

    def test_newbooks_auto_refresh_saves_custom_minutes_and_refreshes(self):
        self.show("newbooks")
        self.assertEqual(self.ctx.settings.newbooks_auto_refresh, 0)
        self.assertIsNone(self.app._after_newbooks_refresh)
        self.app.newbooks_auto_minutes.set("7")
        self.app.newbooks_auto_var.set(True)
        self.app._apply_newbooks_auto_refresh()
        self.assertEqual(self.ctx.settings.newbooks_auto_refresh, 7)
        self.assertEqual(self.ctx.config_manager.load().newbooks_auto_refresh, 7)
        self.assertTrue(self.app._after_newbooks_refresh)
        with mock.patch.object(self.app, "refresh_newbooks") as refresh:
            self.app._auto_refresh_newbooks()
            refresh.assert_called_once_with(force=True, background=True, source='auto')
        self.assertTrue(self.app._after_newbooks_refresh, "每次触发后要重排下一次")
        self.app.newbooks_auto_var.set(False)
        self.app._apply_newbooks_auto_refresh()
        self.assertEqual(self.ctx.settings.newbooks_auto_refresh, 0)
        self.assertIsNone(self.app._after_newbooks_refresh)

    def test_newbooks_auto_refresh_runs_in_background_on_other_pages(self):
        """离开最近收录页也在后台自动刷新；只有关闭程序才停止。"""
        self.show("newbooks")
        self.app.newbooks_auto_var.set(True)
        self.app._apply_newbooks_auto_refresh()
        self.app.show_page("home")
        with mock.patch.object(self.app, "refresh_newbooks") as refresh:
            self.app._auto_refresh_newbooks()
            refresh.assert_called_once_with(force=True, background=True, source='auto')
        self.assertTrue(self.app._after_newbooks_refresh)
        self.app._force_exit = True   # 收进托盘不算退出，这里模拟明确退出
        self.app._on_close()
        with mock.patch.object(self.app, "refresh_newbooks") as refresh:
            self.app._auto_refresh_newbooks()
            refresh.assert_not_called()

    def test_auto_refresh_slows_down_when_idle_and_resets_on_new_books(self):
        """v1.26.0：连续无新书 3→6→12→30 分钟；发现新书立即回到用户设置的间隔。"""
        self.show("newbooks")
        self.app.newbooks_auto_minutes.set("3")
        self.app.newbooks_auto_var.set(True)
        self.app._apply_newbooks_auto_refresh()
        idle = SimpleNamespace(new_count=0)
        seen = []
        for _ in range(4):
            self.app._note_newbooks_refresh_result(idle, "auto")
            seen.append(self.app._newbooks_effective_interval())
        self.assertEqual(seen, [6, 12, 30, 30])
        self.assertIn("30 分钟", self.app.newbooks_auto_hint.get())
        self.app._note_newbooks_refresh_result(idle, "manual")
        self.assertEqual(self.app._newbooks_effective_interval(), 30, "手动刷新没有新书不影响自动间隔")
        self.app._note_newbooks_refresh_result(SimpleNamespace(new_count=2), "manual")
        self.assertEqual(self.app._newbooks_effective_interval(), 3)
        self.assertEqual(self.app.newbooks_auto_hint.get(), "")
        self.app._note_newbooks_refresh_result(idle, "auto")
        self.app.newbooks_auto_minutes.set("5")
        self.app._apply_newbooks_auto_refresh()
        self.assertEqual(self.app._newbooks_effective_interval(), 5, "改了设置就从新间隔重新开始")

    def test_background_auto_refresh_is_silent_and_skips_invalid_year(self):
        self.show("newbooks")
        self.app.newbooks_year_from.set("abcd")
        with mock.patch("tkinter.messagebox.showinfo") as info, \
                mock.patch.object(self.app, "run_async") as run_async:
            self.app.refresh_newbooks(force=True, background=True)
            info.assert_not_called()
            run_async.assert_not_called()
        self.app.newbooks_year_from.set("2025")
        with mock.patch.object(self.app, "run_async") as run_async:
            self.app.refresh_newbooks(force=True, background=True)
            self.assertTrue(run_async.call_args.kwargs["silent_error"], "后台刷新失败不能弹窗打断操作")

    def test_returning_to_newbooks_after_interval_refreshes_immediately(self):
        self.show("newbooks")
        self.app.newbooks_auto_var.set(True)
        self.app._apply_newbooks_auto_refresh()
        self.app._newbooks_loaded = True
        # 进入页面时触发的首次加载可能仍在后台进行（_newbooks_inflight），会让“过期即刷新”被跳过；
        # 上次刷新时间也不用 0：开机不久的机器上 time.monotonic() 本身就小于刷新间隔。
        self.app._newbooks_inflight = False
        self.app._newbooks_last_refresh = time.monotonic() - 10 ** 6
        with mock.patch.object(self.app, "refresh_newbooks") as refresh:
            self.app._on_show_newbooks()
            refresh.assert_called_once_with(force=True, source='auto')
        self.app._newbooks_last_refresh = time.monotonic()
        with mock.patch.object(self.app, "refresh_newbooks") as refresh:
            self.app._on_show_newbooks()
            refresh.assert_not_called()

    # —— 4. 下载队列自动到底 + 到顶/到底按钮 ——

    def test_queue_opens_at_bottom_and_scroll_buttons_work(self):
        for number in range(40):
            self.task(number)
        self.show("queue")
        table = self.app.queue_table
        self._wait_rows(table, 40)
        self._pump(0.1)
        self.assertAlmostEqual(table.tree.yview()[1], 1.0, places=2, msg="进入队列页应自动到最底部")
        self.app.queue_scroll_top()
        self.assertAlmostEqual(table.tree.yview()[0], 0.0, places=2)
        self.app.queue_scroll_bottom()
        self.assertAlmostEqual(table.tree.yview()[1], 1.0, places=2)

    def test_home_cards_align_when_extra_statistics_are_expanded(self):
        """默认一排核心统计；展开后保留两排各四张卡片。"""
        self.show("home")
        self.assertFalse(self.app.home_extra_stats.winfo_ismapped())
        self.app.home_stats_toggle.invoke()
        self._pump(.05)
        self.assertNotIn("downloading", self.app.home_card_frames)
        rows = [("accounts_usable", "remaining", "today_downloads", "total_downloads"),
                ("accounts_total", "today_new_books", "hans_downloads", "hant_downloads")]
        geometry = []
        for row in rows:
            frames = [self.app.home_card_frames[key] for key in row]
            widths = [frame.winfo_width() for frame in frames]
            self.assertLessEqual(max(widths) - min(widths), 1,
                                 "同一行四张卡片宽度应一致：%s" % (row,))
            geometry.append([(frame.winfo_x(), frame.winfo_width()) for frame in frames])
        for (x1, w1), (x2, w2) in zip(geometry[0], geometry[1]):
            self.assertLessEqual(abs(x1 - x2), 1, "上下两行应左右对齐")
            self.assertLessEqual(abs(w1 - w2), 1)

    # —— 5. 首页统计卡片 ——

    def test_home_account_cards_jump_to_accounts_page(self):
        self.show("home")
        self.app.home_stats_toggle.invoke()
        self._pump(.05)
        for key in ("accounts_total", "accounts_usable", "remaining"):
            with self.subTest(card=key):
                self.app.show_page("home")
                self.app.home_card_frames[key].event_generate("<Button-1>")
                self._pump(0.05)
                self.assertEqual(self.app.current_page, "accounts")

    def test_home_today_card_opens_today_list(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="今日书", author="作者")
        self.show("home")
        self.app.home_card_frames["today_downloads"].event_generate("<Button-1>")
        self._pump(0.1)
        dialog = self.app._today_done_dialog
        self.assertTrue(dialog["dialog"].winfo_exists())
        rows = dialog["table"].tree.get_children()
        self.assertEqual(len(rows), 1)
        self.assertEqual(dialog["table"].tree.set(rows[0], "title"), "今日书")
        dialog["dialog"].destroy()

    # —— 6. 年份筛选（全部 / 只看无年份 / 只看有年份） ——

    def test_queue_year_filter_tri_state(self):
        dated, undated = self.task(1), self.task(2)
        self.ctx.downloads.queue.update(dated.id, year="2011")
        self.show("queue")
        table = self.app.queue_table
        self._wait_rows(table, 2)
        self.app.queue_year_filter.set("只看无年份")
        self.app._reload_queue_table()
        self.assertEqual(table.tree.get_children(), ("task-" + undated.id,))
        self.app.queue_year_filter.set("只看有年份")
        self.app._reload_queue_table()
        self.assertEqual(table.tree.get_children(), ("task-" + dated.id,))
        self.app.queue_year_filter.set("全部")
        self.app._reload_queue_table()
        self.assertEqual(len(table.tree.get_children()), 2)

    def test_newbooks_year_filter_filters_current_page(self):
        from zlib_dl.gui.newbooks_tools import apply_local
        self.show("newbooks")
        self._pump(0.3)   # 先让页面打开时的空结果请求结束，避免竞态
        books = [Book(id="1", hash="a", title="有年", extension="epub", year="2011"),
                 Book(id="2", hash="b", title="无年", extension="epub")]
        self.app._show_newbooks(SearchPage(books=books, page=1, total_pages=1, total_items=2))
        self._wait_rows(self.app.newbooks_table, 2)
        self.app.newbooks_year_filter.set("只看无年份")
        apply_local(self.app)
        self._wait_rows(self.app.newbooks_table, 1)
        self.assertEqual(self.app.newbooks_table.tree.get_children(), ("n-2-b",))
        self.app.newbooks_year_filter.set("只看有年份")
        apply_local(self.app)
        self._wait_for_rows(self.app.newbooks_table, ("n-1-a",))
        self.assertEqual(self.app.newbooks_table.tree.get_children(), ("n-1-a",))

    def test_search_year_filter_ignores_server_range_and_filters_page(self):
        self.show("search")
        self.app.search_year_filter.set("只看无年份")
        self.app._search_advanced["year_from"].set("2000")
        _, options, _ = self.app.search_conditions()
        self.assertEqual((options["year_from"], options["year_to"]), (0, 0), "只看无年份时不发送年份范围")
        books = [Book(id="1", hash="a", title="有年", year="2001", extension="epub"),
                 Book(id="2", hash="b", title="无年", extension="epub")]
        self.assertEqual([b.title for b in self.app.filter_page_size(books, (0, 0))], ["无年"])
        self.app.search_year_filter.set("只看有年份")
        self.assertEqual([b.title for b in self.app.filter_page_size(books, (0, 0))], ["有年"])
        self.app.search_year_filter.set("全部")
        self.assertEqual(len(self.app.filter_page_size(books, (0, 0))), 2)

    def test_advanced_search_clear_button_empties_all_inputs(self):
        """高级筛选“清空条件”一键清掉全部输入与年份筛选（真实反馈）。"""
        self.show("search")
        self.app.toggle_advanced_search()
        for key, value in (("title", "三体"), ("author", "刘慈欣"), ("isbn", "9787"),
                           ("year_from", "2000"), ("year_to", "2025"),
                           ("extension", "EPUB"), ("min_size", "1"), ("max_size", "20")):
            self.app._search_advanced[key].set(value)
        self.app.search_year_filter.set("只看无年份")
        self.app.search_advanced_clear.invoke()
        self.assertEqual([var.get() for var in self.app._search_advanced.values()], [""] * 8)
        self.assertEqual(self.app.search_year_filter.get(), "全部")

    def test_library_year_filter_updates_list(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="有年", author="", year="2005")
        self.ctx.db.record_download(book_id="2", book_hash="b", extension="epub", title="无年", author="")
        self.show("library")
        self._wait_rows(self.app.library_table, 2)
        self.app.library_year_filter.set("只看无年份")
        self.app.refresh_library(1)
        self._wait_rows(self.app.library_table, 1)
        row = self.app.library_table.tree.get_children()[0]
        self.assertEqual(self.app.library_table.tree.set(row, "title"), "无年")

    def test_history_year_filter_updates_list(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="有年", author="", year="2005")
        self.ctx.db.record_download(book_id="2", book_hash="b", extension="epub", title="无年", author="")
        self.show("history")
        self.assertEqual(len(self.app.history_table.tree.get_children()), 2)
        self.app.history_year_filter.set("只看有年份")
        self.app.refresh_history()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()
                                         and self.app.history_table.tree.set(
                                             self.app.history_table.tree.get_children()[0], "title") == "有年"),
                        "历史列表应异步加载出筛选结果")
        self.app.history_year_filter.set("只看无年份")
        self.app.refresh_history()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()
                                         and self.app.history_table.tree.set(
                                             self.app.history_table.tree.get_children()[0], "title") == "无年"),
                        "切换筛选后历史列表应重新加载")

    # —— 7. 窗口 / 弹窗尺寸与列宽记忆 ——

    def test_main_window_geometry_saves_and_restores(self):
        self.show("home")
        self.root.geometry("1100x700+33+44")
        self._pump(0.1)
        self.app._save_window_state()
        self.assertEqual(self.ctx.settings.window_geometry, "1100x700+33+44")
        self.ctx.settings.window_geometry = "1120x710+55+66"
        self.app._restore_window_state(1024, 640)
        self._pump(0.05)
        self.assertEqual(self.root.geometry(), "1120x710+55+66")

    def test_main_window_geometry_is_saved_when_closing_to_tray(self):
        self.show("home")
        # 取不小于最小窗口的尺寸：高 DPI 的测试显示器上最小宽度会超过 1030，窗口会被放大
        min_w, min_h = self.root.minsize()
        geometry = "%dx%d+45+35" % (max(1030, min_w + 2), max(690, min_h + 2))
        self.root.geometry(geometry)
        self._pump(0.1)
        task = self.task(1)
        self.ctx.downloads.queue.update(task.id, status=TaskStatus.DOWNLOADING.value)
        self.app._on_close()
        self._pump(0.05)
        self.assertEqual(self.root.state(), "withdrawn")
        self.assertFalse(self.app._closing, "关闭窗口并未退出程序，而是收进托盘")
        self.assertTrue(self.app.tray.notifications, "首次收进托盘应有气泡说明")
        self.assertEqual(self.ctx.settings.window_geometry, geometry)
        self.app.restore_from_tray()
        self._pump(0.05)
        self.assertNotEqual(self.root.state(), "withdrawn")
        self.ctx.downloads.queue.remove(task.id)
        self.app._force_exit = True
        self.app._on_close()

    def test_today_done_dialog_remembers_geometry_and_columns(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="今日书", author="")
        self.show("home")
        self.app._home_show_today_done()
        self._pump(0.1)
        dialog = self.app._today_done_dialog["dialog"]
        table = self.app._today_done_dialog["table"]
        dialog.geometry("720x420+60+70")
        self._pump(0.1)
        table._manual_widths = True   # 模拟手动拖过列宽：拖拽后保存的就是这个标记
        table.tree.column("title", width=333)
        table._save_layout()
        dialog.destroy()
        self._pump(0.05)
        self.assertEqual(self.ctx.settings.today_done_geometry, "720x420+60+70")
        self.assertEqual(self.ctx.settings.table_layouts["today_done"]["widths"]["title"], 333)
        loaded = self.ctx.config_manager.load()
        self.assertEqual(loaded.today_done_geometry, "720x420+60+70")
        self.app._home_show_today_done()
        self._pump(0.1)
        reopened = self.app._today_done_dialog
        self.assertEqual(reopened["dialog"].geometry(), "720x420+60+70")
        self.assertEqual(reopened["table"].tree.column("title", "width"), 333)
        reopened["dialog"].destroy()

    # —— 8. 输入框右键粘贴 ——

    def test_input_context_menu_pastes_into_entry_spinbox_and_text(self):
        self.root.deiconify()
        entry = ttk.Entry(self.root)
        entry.pack()
        spin = ttk.Spinbox(self.root, from_=1, to=10)
        spin.pack()
        text = tk.Text(self.root)
        text.pack()
        self.root.clipboard_clear()
        self.root.clipboard_append("粘贴内容 ABC")
        with mock.patch("tkinter.Menu.tk_popup"):
            for widget, read in ((entry, lambda w: w.get()),
                                 (spin, lambda w: w.get()),
                                 (text, lambda w: w.get("1.0", "end-1c"))):
                menu = build_input_menu(widget)
                menu.invoke(self.command_index(menu, "粘贴"))
                self.assertEqual(read(widget), "粘贴内容 ABC")
                menu.destroy()
        entry.destroy()
        spin.destroy()
        text.destroy()

    def test_readonly_and_disabled_inputs_reject_paste(self):
        readonly = ttk.Combobox(self.root, values=["a"], state="readonly")
        readonly.pack()
        disabled = tk.Text(self.root, state="disabled")
        disabled.pack()
        self.root.clipboard_clear()
        self.root.clipboard_append("clip")
        menu = build_input_menu(readonly)
        self.assertEqual(menu.entrycget(self.command_index(menu, "粘贴"), "state"), "disabled")
        menu.destroy()
        menu = build_input_menu(disabled)
        self.assertEqual(menu.entrycget(self.command_index(menu, "粘贴"), "state"), "disabled")
        menu.destroy()
        readonly.destroy()
        disabled.destroy()

    def test_global_right_click_binding_is_installed(self):
        self.assertTrue(self.root.bind_all("<Button-3>"), "主窗口应安装全局右键输入菜单绑定")

    def test_global_right_click_opens_paste_menu_and_ignores_treeviews(self):
        self.root.deiconify()
        entry = ttk.Entry(self.root)
        entry.pack()
        tree = ttk.Treeview(self.root)
        tree.pack()
        self.root.clipboard_clear()
        self.root.clipboard_append("右键粘贴")
        self._pump(0.05)
        with mock.patch("tkinter.Menu.tk_popup") as popup:
            entry.event_generate("<Button-3>", x=3, y=3)
            self._pump(0.05)
            self.assertTrue(popup.called)
        menu = entry._input_context_menu
        menu.invoke(self.command_index(menu, "粘贴"))
        self.assertEqual(entry.get(), "右键粘贴")
        menu.destroy()
        with mock.patch("tkinter.Menu.tk_popup"):
            tree.event_generate("<Button-3>", x=3, y=3)
            self._pump(0.05)
        self.assertFalse(hasattr(tree, "_input_context_menu"), "表格右键应走各自的菜单")
        entry.destroy()
        tree.destroy()


class YearFilterDatabaseTest(unittest.TestCase):
    """年份三态筛选在数据层的 SQL 行为。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_history_and_library_year_state_filters(self):
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="有年份", author="", year="2005")
        self.db.record_download(book_id="2", book_hash="b", extension="pdf", title="无年份", author="")
        self.assertEqual([e.title for e in self.db.history(year_state="none")], ["无年份"])
        self.assertEqual([e.title for e in self.db.history(year_state="has")], ["有年份"])
        self.assertEqual(self.db.history_count(year_state="none"), 1)
        self.assertEqual(self.db.history_count(year_state="has"), 1)
        records, count = self.db.library(year_state="none")
        self.assertEqual(([r["title"] for r in records], count), (["无年份"], 1))
        records, count = self.db.library(year_state="has")
        self.assertEqual(([r["title"] for r in records], count), (["有年份"], 1))


class LibraryAdvancedFilterTest(unittest.TestCase):
    """书库高级筛选：ISBN（可带连字符）、出版年区间、文件大小区间。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="旧书", author="甲",
                                year="1998", isbn="978-7-101-00001-1", filesize=300 * 1024)
        self.db.record_download(book_id="2", book_hash="b", extension="pdf", title="新书", author="乙",
                                year="2010", isbn="9787101000028", filesize=5 * 1024 ** 2)
        self.db.record_download(book_id="3", book_hash="c", extension="epub", title="无信息", author="丙")

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def titles(self, **filters):
        return [r["title"] for r in self.db.library(**filters)[0]]

    def sorted_titles(self, **filters):
        """书库按 id DESC 返回；区间断言用排序后的集合，不依赖插入顺序。"""
        return sorted(self.titles(**filters))

    def test_isbn_matches_with_or_without_hyphens(self):
        self.assertEqual(self.titles(isbn="9787101000028"), ["新书"])
        self.assertEqual(self.titles(isbn="978-7-101-00001-1"), ["旧书"])
        self.assertEqual(self.titles(isbn="978 7 101 00001 1"), ["旧书"])
        self.assertEqual(self.titles(isbn="978710100002"), ["新书"], "ISBN 支持部分匹配")
        self.assertEqual(self.titles(isbn="9999999999999"), [])

    def test_keyword_query_also_matches_isbn(self):
        self.assertEqual(self.titles(query="9787101000028"), ["新书"])

    def test_year_range_excludes_rows_without_year(self):
        self.assertEqual(self.titles(year_from="2000", year_to="2015"), ["新书"])
        self.assertEqual(self.sorted_titles(year_from="1990"), sorted(["旧书", "新书"]))
        self.assertEqual(self.titles(year_to="1999"), ["旧书"])
        self.assertEqual(self.titles(year_from="2020"), [], "无年份的记录不应被当成 0 年混进来")

    def test_size_range(self):
        self.assertEqual(self.titles(min_size=1024 ** 2), ["新书"])
        self.assertEqual(self.sorted_titles(max_size=1024 ** 2), sorted(["旧书", "无信息"]),
                         "0 字节记录不设下限时仍会返回")
        self.assertEqual(self.titles(min_size=200 * 1024, max_size=1024 ** 2), ["旧书"])

    def test_filters_combine_with_year_state_and_extension(self):
        self.assertEqual(self.titles(year_state="none", extension="epub"), ["无信息"])
        self.assertEqual(self.titles(year_state="has", min_size=1024 ** 2), ["新书"])
        self.assertEqual(self.titles(year_state="has", max_size=1024 ** 2), ["旧书"])

    def test_size_text_parser(self):
        from zlib_dl.gui.library_view import LibraryMixin
        parse = LibraryMixin._parse_size
        self.assertEqual(parse(""), 0)
        self.assertEqual(parse("2"), 2)
        self.assertEqual(parse("2K"), 2048)
        self.assertEqual(parse("1.5M"), int(1.5 * 1024 ** 2))
        self.assertEqual(parse("1G"), 1024 ** 3)
        self.assertEqual(parse("乱写"), 0, "识别不了就不过滤，不要报错")

    def test_isbn_is_recorded_and_survives_upsert(self):
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="旧书", author="甲",
                                year="1998", isbn="", filesize=300 * 1024)
        self.assertEqual(self.titles(isbn="9787101000011"), ["旧书"], "本次没带 ISBN 时不能清掉已有值")


class SettingsGeometryTest(unittest.TestCase):
    def test_today_done_geometry_roundtrip_and_validation(self):
        from zlib_dl.models import Settings
        self.assertEqual(Settings.from_dict({'today_done_geometry': '720x420+60+70'}).today_done_geometry, '720x420+60+70')
        self.assertEqual(Settings.from_dict({'today_done_geometry': 'garbage'}).today_done_geometry, '')
        self.assertEqual(Settings.from_dict({'today_done_geometry': None}).today_done_geometry, '')
        self.assertEqual(Settings().to_dict()['today_done_geometry'], '')

    def test_rename_plan_geometry_roundtrip_and_validation(self):
        from zlib_dl.models import Settings
        self.assertEqual(Settings.from_dict({'rename_plan_geometry': '980x600+10+20'}).rename_plan_geometry, '980x600+10+20')
        self.assertEqual(Settings.from_dict({'rename_plan_geometry': 'garbage'}).rename_plan_geometry, '')
        self.assertEqual(Settings.from_dict({'rename_plan_geometry': None}).rename_plan_geometry, '')
        self.assertEqual(Settings().to_dict()['rename_plan_geometry'], '')


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class InteractionPersistenceTest(unittest.TestCase):
    """v1.7 交互回归：队列筛选记忆、F5 刷新、状态栏导航、收录排序、标记刷新去抖、首页缓存。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def test_queue_filters_persist_to_settings_file(self):
        self.app.queue_status_filter.set(TaskStatus.FAILED.label)
        self.app.queue_year_filter.set("只看有年份")
        self.app._queue_filter_changed()
        self.assertEqual(self.ctx.settings.queue_status_filter, TaskStatus.FAILED.label)
        self.assertEqual(self.ctx.settings.queue_year_filter, "只看有年份")
        reloaded = self.ctx.config_manager.load(force=True)
        self.assertEqual(reloaded.queue_status_filter, TaskStatus.FAILED.label)
        self.assertEqual(reloaded.queue_year_filter, "只看有年份")

    def test_f5_refreshes_current_page(self):
        self.root.deiconify()
        self._pump(0.1)
        # event_generate 的键盘事件按焦点派发；测试窗口没拿到焦点时事件被丢弃，
        # 用例就会偶发失败（机器繁忙时窗口尚未取得焦点）。focus_force 不依赖系统焦点。
        self.root.focus_force()
        self._pump(0.05)

        def press_f5():
            # 事件按焦点派发；机器繁忙时窗口可能刚拿到焦点，补发几次直到命中
            self.root.focus_force()
            self._pump(0.02)
            self.root.event_generate("<F5>")
            self._pump(0.05)

        self.app.show_page("queue")
        with mock.patch.object(self.app, "_reload_queue_table") as reload_table:
            deadline = time.monotonic() + 5
            while not reload_table.called and time.monotonic() < deadline:
                press_f5()
        reload_table.assert_called_once()
        self.app.show_page("history")
        with mock.patch.object(self.app, "refresh_history") as refresh:
            deadline = time.monotonic() + 5
            while not refresh.called and time.monotonic() < deadline:
                press_f5()
        refresh.assert_called_once()

    def test_statusbar_regions_navigate(self):
        self.app.show_page("home")
        self.app.statusbar.account_label.event_generate("<Button-1>")
        self.assertEqual(self.app.current_page, "accounts")
        self.app.statusbar.queue_label.event_generate("<Button-1>")
        self.assertEqual(self.app.current_page, "queue")

    def test_stats_sums_speed_of_active_downloads_only(self):
        # 先停下真实下载线程：否则它会立刻把任务改成“等待账户”并清零速度，结果随线程先后变化
        self.ctx.downloads.stop(timeout=1)
        tasks = []
        for number in (1, 2, 3):
            task = self.ctx.downloads.prepare_task(
                Book(id=str(number), hash="s%d" % number, title="速度书%d" % number, extension="epub"))
            self.ctx.downloads.queue.add(task)
            tasks.append(task)
        first, second, paused = tasks
        self.ctx.downloads.queue.update(first.id, status=TaskStatus.DOWNLOADING.value, speed=2048.0)
        self.ctx.downloads.queue.update(second.id, status=TaskStatus.DOWNLOADING.value, speed=1024.0)
        self.ctx.downloads.queue.update(paused.id, status=TaskStatus.PAUSED.value, speed=9999.0)
        self.assertAlmostEqual(self.ctx.stats()["speed"], 3072.0)

    def test_newbooks_sort_choices_header_click_and_persistence(self):
        from zlib_dl.gui import newbooks_tools
        values = list(self.app.newbooks_sort_combo.cget("values"))
        for option in ("年份 ↓", "年份 ↑", "作者", "首次发现"):
            self.assertIn(option, values)
        with mock.patch.object(newbooks_tools, "apply_local") as apply:
            self.app._sort_newbooks_column("年份")
            self.assertEqual(self.app.newbooks_sort.get(), "年份 ↓")
            self.app._sort_newbooks_column("年份")
            self.assertEqual(self.app.newbooks_sort.get(), "年份 ↑")
            apply.assert_called()
        self.assertEqual(self.ctx.settings.newbooks_sort, "年份 ↑")
        self.assertEqual(self.ctx.config_manager.load(force=True).newbooks_sort, "年份 ↑")

    def test_marker_refresh_is_debounced(self):
        self.app._show_search_results(SearchPage(books=self._sample_books()))
        with mock.patch.object(self.app, "run_async") as run_async:
            for _ in range(4):
                self.app._refresh_book_download_markers()
            self.assertEqual(run_async.call_count, 0, "多次请求应合并为一次")
            self._pump(0.4)
            marker_calls = [call for call in run_async.call_args_list
                            if call.kwargs.get("name") == "刷新文件状态"]
            self.assertEqual(len(marker_calls), 1, "同一批标记刷新只发一次请求")

    @staticmethod
    def _sample_books():
        return [Book(id="1", hash="a", title="书一", author="作者", extension="epub")]

    def test_home_recent_hover_uses_cached_records(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书一", author="作者",
                                    file_path=os.path.join(self._tmp.name, "x.epub"))
        self.app._refresh_home_recent()
        getter = next(getter for table, getter, _source in self.app._book_tables
                      if table is self.app.home_recent_table)
        with mock.patch.object(self.ctx.db, "history", side_effect=AssertionError("悬浮/右键不应查询数据库")):
            books = getter()
        self.assertTrue(books)

    def test_queue_shows_completion_time(self):
        from datetime import datetime
        from zlib_dl.models import DownloadTask
        now = datetime.now()
        same_year = now.replace(month=10, day=9, hour=12, minute=34, second=56, microsecond=0)
        self.ctx.downloads.queue.add(DownloadTask(
            id="done", title="完成书", status=TaskStatus.COMPLETED.value,
            completed_at=same_year.strftime("%Y-%m-%d %H:%M:%S")))
        self.ctx.downloads.queue.add(DownloadTask(
            id="old", title="旧年完成", status=TaskStatus.COMPLETED.value,
            completed_at="2001-02-03 04:05:06"))
        self.ctx.downloads.queue.add(DownloadTask(id="running", title="进行中", status=TaskStatus.DOWNLOADING.value))
        self.app._reload_queue_table()
        tree = self.app.queue_table.tree
        self.assertIn("completed_at", tree.cget("displaycolumns"))
        self.assertEqual(tree.set("task-done", "completed_at"), same_year.strftime("%m-%d %H:%M"))
        self.assertEqual(tree.set("task-old", "completed_at"), "2001-02-03")
        self.assertEqual(tree.set("task-running", "completed_at"), "")

    def test_saved_queue_layout_gets_completed_at_once(self):
        from zlib_dl.gui.widgets import DataTable
        table = DataTable(self.root, columns=[("checked", "选择", 44), ("status", "状态", 80),
                                               ("title", "书名", 240), ("year", "年份", 50),
                                               ("completed_at", "完成时间", 96), ("error", "错误", 116)])
        saved = {"columns": ["checked", "status", "title", "year", "error"],
                 "known": ["checked", "status", "title", "author", "year", "extension", "size", "account",
                           "progress", "speed", "downloaded", "error"],
                 "manual_widths": False, "widths": {}}
        table.configure_layout(["status", "title", "year", "completed_at", "error"], saved=saved)
        visible = list(table.tree.cget("displaycolumns"))
        self.assertIn("completed_at", visible, "旧布局升级后应自动显示新的完成时间列")
        self.assertEqual(visible.index("completed_at"), visible.index("year") + 1)


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class LibraryRenameDialogTest(unittest.TestCase):
    """书库“按模板重排”：无模板时给提示，有模板时先出预览再移动，重名不覆盖。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def add_record(self, number, title, path, extension="epub"):
        self.ctx.db.record_download(book_id=str(number), book_hash="h%d" % number, extension=extension,
                                    title=title, author="作者", year="2005", file_path=str(path))

    def test_without_template_shows_hint_and_does_not_open_dialog(self):
        self.ctx.settings.filename_template = ""
        self.app.show_page("library")
        self._pump(0.2)
        with mock.patch("tkinter.messagebox.showinfo") as info:
            self.app.library_rename_by_template()
        self.assertTrue(info.called, "没有模板时应提示先去设置")
        self.assertIn("命名模板", info.call_args.args[1])

    def test_with_template_previews_then_moves_and_updates_records(self):
        source = Path(self._tmp.name) / "旧名字.epub"
        source.write_bytes(b"content")
        self.add_record(1, "中国现代小说史", source)
        self.ctx.settings.filename_template = "{作者}/{书名}"
        self.ctx.settings.download_dir = self._tmp.name
        self.app.show_page("library")
        self._wait_rows(self.app.library_table, 1)
        self.app.library_rename_by_template()
        self.assertTrue(self._wait_until(self._plan_dialog_exists), "应弹出重排预览")
        dialog = self._plan_dialog()
        buttons = self._buttons(dialog)
        confirm = next(button for button in buttons if button.cget("text") == "开始重排")
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            confirm.invoke()
        target = Path(self._tmp.name) / "作者" / "中国现代小说史.epub"
        self.assertTrue(self._wait_until(lambda: target.is_file()), "文件应移动到模板位置")
        self.assertEqual(target.read_bytes(), b"content")
        self.assertFalse(source.exists())
        records, _ = self.ctx.db.library()
        self.assertEqual(Path(records[0]["file_path"]), target, "书库记录应指向新位置")

    def _plan_dialog(self):
        return next(child for child in self.root.winfo_children()
                    if child.winfo_class() == "Toplevel" and "重排" in str(child.title()))

    def _plan_dialog_exists(self):
        try:
            self._plan_dialog()
            return True
        except StopIteration:
            return False

    @staticmethod
    def _buttons(widget):
        found, pending = [], [widget]
        while pending:
            current = pending.pop()
            if current.winfo_class() == "TButton":
                found.append(current)
            pending.extend(current.winfo_children())
        return found


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class SidebarOverflowTest(unittest.TestCase):
    """最小窗口下侧栏不能丢入口：1024×640 时“日志”“帮助与关于”曾经被压成 0 高度而消失。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def test_every_nav_entry_is_reachable_at_minimum_window(self):
        self.root.geometry("1024x640")
        self.root.deiconify()
        self._pump(0.3)
        # v1.28：低频页面收在“更多”里，展开后全部可见
        self.app.toggle_nav_more(True, save=False)
        self._pump(0.2)
        panel = self.app.nav_panel
        for key, button in self.app._nav_buttons.items():
            with self.subTest(page=key):
                self.assertTrue(button.winfo_ismapped(), "导航项 %s 在最小窗口下不应消失" % key)
                self.assertGreaterEqual(button.winfo_height(), button.winfo_reqheight(),
                                        "导航项 %s 不应被压扁" % key)
        # 导航内容装不下时滚动条必须出现，否则底部入口点不到
        self.assertTrue(panel._scrollbar_visible, "内容高于窗口时应显示侧栏滚动条")

    def test_switching_page_scrolls_active_entry_into_view(self):
        self.root.geometry("1024x640")
        self.root.deiconify()
        self._pump(0.3)
        panel = self.app.nav_panel
        canvas = panel.canvas
        for key in self.app._nav_buttons:
            with self.subTest(page=key):
                self.app.show_page(key)
                self._pump(0.2)
                button = self.app._nav_buttons[key]
                top = canvas.canvasy(0)
                bottom = top + canvas.winfo_height()
                self.assertGreaterEqual(button.winfo_y(), top - 1, "当前页应滚进可视区")
                self.assertLessEqual(button.winfo_y() + button.winfo_height(), bottom + 1,
                                     "当前页应滚进可视区")

    def test_low_frequency_pages_fold_into_more_and_open_on_demand(self):
        self.root.geometry("1024x640")
        self.root.deiconify()
        self.app.toggle_nav_more(False, save=False)
        self._pump(0.3)
        for key in ("network", "logs", "about"):
            self.assertFalse(self.app._nav_buttons[key].winfo_ismapped(), key)
        self.assertTrue(self.app.nav_more_button.winfo_ismapped())
        self.assertEqual(self.app.nav_more_button.cget("text"), "更多 ▾")
        self.app.show_page("logs")
        self._pump(0.2)
        self.assertTrue(self.app._nav_buttons["logs"].winfo_ismapped(), "进入收起的页面时自动展开")
        self.app.nav_more_button.invoke()
        self._pump(0.1)
        self.assertFalse(self.app._nav_buttons["logs"].winfo_ismapped())
        self.assertFalse(self.ctx.config_manager.load(force=True).nav_more_open, "展开状态记在设置里")
        self.app.nav_more_button.invoke()
        self.assertTrue(self.ctx.config_manager.load(force=True).nav_more_open)

    def test_theme_and_quit_stay_visible_while_scrolling(self):
        """底部固定区不随导航项滚动，任何页面上都能点到主题切换与退出。"""
        self.root.geometry("1024x640")
        self.root.deiconify()
        self._pump(0.3)
        quit_button = next(child for child in self.app.nav_panel.footer.winfo_children()
                           if "text" in child.keys() and child.cget("text") == "退出程序")
        for key in ("home", "about"):
            with self.subTest(page=key):
                self.app.show_page(key)
                self._pump(0.2)
                self.assertTrue(self.app.theme_toggle.winfo_ismapped())
                self.assertTrue(quit_button.winfo_ismapped())
                self.assertGreaterEqual(quit_button.winfo_height(), quit_button.winfo_reqheight())

    def test_no_scrollbar_when_everything_fits(self):
        """窗口够高时不显示滚动条，避免无谓占用侧栏宽度。"""
        self.root.geometry("1280x1000")
        self.root.deiconify()
        self._pump(0.4)
        panel = self.app.nav_panel
        self.assertFalse(panel._scrollbar_visible, "内容装得下时不应显示滚动条")
        self.assertFalse(panel.bar.winfo_ismapped())


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class QueueToolbarClarityTest(unittest.TestCase):
    """队列工具栏：全局与“选中”操作要能分辨，暂停/继续选中合并为一个随选择变义的按钮。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows

    def task(self, number, status=TaskStatus.WAITING.value):
        book = Book(id=str(number), hash="a%d" % number, title="书目%d" % number, author="作者", extension="epub")
        task = self.ctx.downloads.prepare_task(book)
        task.status = status
        self.ctx.downloads.queue.add(task)
        return task

    def toolbar_texts(self):
        page = self.app._pages["queue"]
        texts = []
        for child in page.winfo_children():
            if child.winfo_class() != "TFrame":
                continue
            for button in child.winfo_children():
                if button.winfo_class() == "TButton":
                    texts.append(str(button.cget("text")))
        return texts

    def test_global_and_selected_controls_are_labelled_distinctly(self):
        self.app.show_page("queue")
        self._pump(0.2)
        texts = self.toolbar_texts()
        self.assertIn("全部：暂停 0", texts)
        self.assertIn("全部：继续 0", texts)
        self.assertTrue(any(text.startswith("暂停选中") or text.startswith("开始 / 继续选中") for text in texts),
                        "选中操作应只有一个变义按钮：%s" % texts)
        self.assertNotIn("继续全部", texts, "“继续全部”与“开始 / 继续选中”容易混淆，已改名")
        self.assertNotIn("暂停全部", texts)

    def test_toggle_button_pauses_then_resumes_selection(self):
        task = self.task(1, TaskStatus.WAITING.value)
        self.app.show_page("queue")
        self._wait_rows(self.app.queue_table, 1)
        self.app.queue_table.tree.selection_set("task-" + task.id)
        self.app._show_task_mode_hint()
        self._pump(0.05)
        self.assertEqual(self.app.queue_toggle_selected._action, "pause")
        self.app.queue_toggle_selected.invoke()
        self._pump(0.1)
        self.assertEqual(self.ctx.downloads.queue.get(task.id).status, TaskStatus.PAUSED.value)
        # 暂停后同一按钮变为“开始 / 继续”
        self.app.queue_table.tree.selection_set("task-" + task.id)
        self.app._show_task_mode_hint()
        self._pump(0.05)
        self.assertEqual(self.app.queue_toggle_selected._action, "resume")
        self.app.queue_toggle_selected.invoke()
        self._pump(0.1)
        # 没有可用账户时 worker 会把任务推进到“等待账户”，只要不再是暂停即可
        self.assertNotEqual(self.ctx.downloads.queue.get(task.id).status, TaskStatus.PAUSED.value)

    def test_toggle_button_is_disabled_without_a_usable_selection(self):
        self.task(1, TaskStatus.COMPLETED.value)
        self.app.show_page("queue")
        self._wait_rows(self.app.queue_table, 1)
        self.app.queue_table.tree.selection_set("task-" + self.ctx.downloads.queue.all()[0].id)
        self.app._show_task_mode_hint()
        self._pump(0.05)
        self.assertIn("disabled", self.app.queue_toggle_selected.state(),
                      "已完成的任务既不能暂停也不能继续，按钮应置灰")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class HomePageFitsMinimumWindowTest(unittest.TestCase):
    """首页在最小窗口下不能把两张表挤得只剩表头：必须至少能看到一行数据。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def rows_visible(self, table):
        self.app.home_activity_tabs.select(1 if table is self.app.home_new_table else 0)
        self._pump(.08)
        self.assertTrue(table.tree.winfo_ismapped(), "选中的书目标签页必须可见")
        rowheight = int(self.app.style.lookup("Treeview", "rowheight") or 32)
        return table.tree.winfo_height() // max(1, rowheight)

    def test_tables_keep_at_least_one_row_without_accounts(self):
        """首次引导可见时，切换到任一书目标签页仍应显示一行。"""
        self.root.geometry("1024x640")
        self.root.deiconify()
        self._pump(0.3)
        self.app.show_page("home")
        self._pump(0.4)
        self.assertTrue(self.app.home_onboarding.winfo_ismapped(), "没有账户时应显示首次使用引导")
        for name in ("home_recent_table", "home_new_table"):
            with self.subTest(table=name):
                self.assertGreaterEqual(self.rows_visible(getattr(self.app, name)), 1,
                                        "%s 在最小窗口下应至少能显示一行数据" % name)

    def test_tables_keep_several_rows_with_accounts(self):
        """有账户时引导条收起，任一书目标签页应显示多行。"""
        # 用真实（离线）账户：mock 一个空对象会让 ctx.stats() 取 record 时报错，
        # _refresh_home_cards 把异常吞掉后引导条不会收起，用例会假失败。
        self.ctx.accounts.add_account(name="测试账户")
        self.root.geometry("1024x640")
        self.root.deiconify()
        self._pump(0.3)
        self.app.show_page("home")
        self.app._refresh_home_cards()
        self._pump(0.4)
        self.assertFalse(self.app.home_onboarding.winfo_ismapped(), "已有账户后引导条应收起")
        for name in ("home_recent_table", "home_new_table"):
            with self.subTest(table=name):
                self.assertGreaterEqual(self.rows_visible(getattr(self.app, name)), 2,
                                        "%s 收起引导条后应能看到至少两行" % name)


class LibraryGroupsDatabaseTest(unittest.TestCase):
    """书库分组统计（作者 / 出版年 / 出版社 / 格式）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="甲一", author="作者甲", year="2000")
        self.db.record_download(book_id="2", book_hash="b", extension="epub", title="甲二", author="作者甲", year="2001")
        self.db.record_download(book_id="3", book_hash="c", extension="pdf", title="乙一", author="作者乙", year="2000")
        self.db.record_download(book_id="4", book_hash="d", extension="epub", title="无信息", author="")

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_groups_by_author(self):
        groups = self.db.library_groups("author")
        self.assertEqual(groups[0], {"group": "作者甲", "total": 2, "favorites": 0})
        self.assertIn({"group": "作者乙", "total": 1, "favorites": 0}, groups)
        self.assertIn({"group": "", "total": 1, "favorites": 0}, groups, "空作者归到空字符串一组")

    def test_groups_by_year(self):
        groups = {row["group"]: row["total"] for row in self.db.library_groups("year")}
        self.assertEqual(groups.get("2000"), 2)
        self.assertEqual(groups.get("2001"), 1)
        self.assertEqual(groups.get(""), 1)

    def test_groups_by_extension(self):
        groups = {row["group"]: row["total"] for row in self.db.library_groups("extension")}
        self.assertEqual(groups, {"epub": 3, "pdf": 1})

    def test_favorites_are_counted(self):
        records, _ = self.db.library()
        self.db.update_library(records[0]["id"], favorite=True)
        groups = {row["group"]: row for row in self.db.library_groups("author")}
        self.assertEqual(groups["作者甲"]["favorites"] + groups["作者乙"]["favorites"]
                         + groups[""]["favorites"], 1)

    def test_unknown_field_is_rejected(self):
        with self.assertRaises(ValueError):
            self.db.library_groups("title; DROP TABLE downloads")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class LibraryGroupBrowseDialogTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def group_dialog(self):
        return next(child for child in self.root.winfo_children()
                    if child.winfo_class() == "Toplevel" and str(child.title()) == "分组浏览")

    def test_dialog_lists_groups_and_applying_filters_the_library(self):
        for number, author in ((1, "作者甲"), (2, "作者乙")):
            self.ctx.db.record_download(book_id=str(number), book_hash="h%d" % number, extension="epub",
                                        title="书%d" % number, author=author)
        self.app.show_page("library")
        self._pump(0.2)
        self.app.library_browse_groups()
        self.assertTrue(self._wait_until(lambda: self._dialog_exists()))
        self._pump(0.2)
        dialog = self.group_dialog()
        tables = [widget for widget in self._widgets(dialog) if widget.winfo_class() == "Treeview"]
        self.assertTrue(tables, "分组浏览应有一个表格")
        tree = tables[0]
        rows = tree.get_children()
        self.assertEqual(len(rows), 2)
        # 选中“作者乙”并查看这一组
        target = next(row for row in rows if tree.set(row, "group") == "作者乙")
        tree.selection_set(target)
        for widget in self._widgets(dialog):
            try:
                text = widget.cget("text")
            except Exception:  # noqa: BLE001
                continue
            if text == "查看这一组":
                widget.invoke()
                break
        self.assertTrue(self._wait_until(
            lambda: [self.app.library_table.tree.set(row, "title")
                     for row in self.app.library_table.tree.get_children()] == ["书2"]),
            "应用分组后书库应只剩该作者的书")

    def test_clear_button_resets_filters(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="甲")
        self.app.show_page("library")
        self._pump(0.2)
        self.app.library_query.set("不会匹配")
        self.app.library_browse_groups()
        self.assertTrue(self._wait_until(lambda: self._dialog_exists()))
        self._pump(0.2)
        dialog = self.group_dialog()
        for widget in self._widgets(dialog):
            try:
                text = widget.cget("text")
            except Exception:  # noqa: BLE001
                continue
            if text == "清除筛选":
                widget.invoke()
                break
        self.assertEqual(self.app.library_query.get(), "")
        self.assertEqual(self.app.library_year_filter.get(), "全部")

    def _dialog_exists(self):
        try:
            return self.group_dialog().winfo_exists()
        except StopIteration:
            return False

    @staticmethod
    def _widgets(widget):
        pending = [widget]
        while pending:
            current = pending.pop()
            yield current
            pending.extend(current.winfo_children())


if __name__ == "__main__":
    unittest.main()
