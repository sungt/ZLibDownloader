# -*- coding: utf-8 -*-
"""v1.25.0 界面回归：收录页两行工具栏、搜索操作条单行、图书详情新版式、撤销删除、自动归档、关注与书名清单。"""

from __future__ import annotations

import time
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Book, DownloadTask, SearchPage, TaskStatus


def books(count=3):
    return [Book(id=str(100 + i), hash="h%d" % i, title="测试书%d" % i, author="作者%d" % i, extension="epub")
            for i in range(count)]


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class V125GuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.root.geometry("1024x640")
        self.root.deiconify()
        self.app.show_page(page)
        self._pump(0.2)

    # —— A1 最近收录 ——

    def test_newbooks_toolbar_is_two_rows_and_panel_toggles(self):
        self.app._show_newbooks(SearchPage(books=books()))
        self.app._newbooks_loaded = True
        self.show("newbooks")
        panel = self.app.newbooks_tools_panel
        self.assertFalse(panel.winfo_ismapped(), "筛选面板默认收起")
        self.assertFalse(self.app.newbooks_selected_tools.winfo_ismapped(), "未勾选时不显示已选相关按钮")
        table_top = self.app.newbooks_table.frame.winfo_rooty() - self.app._pages["newbooks"].winfo_rooty()
        self.assertLess(table_top, 130, "表格上方只有两行工具栏")
        self.app._toggle_newbooks_tools()
        self._pump(0.1)
        self.assertTrue(panel.winfo_ismapped())
        self.assertTrue(self.app.newbooks_auto_spin.winfo_ismapped())
        self.assertEqual(self.app.newbooks_tools_var.get(), "筛选 ▴")
        self.app._toggle_newbooks_tools()
        self._pump(0.05)
        self.assertFalse(panel.winfo_ismapped())
        tree = self.app.newbooks_table.tree
        tree.selection_set(tree.get_children()[0])
        self.app.newbooks_checks.sync()
        self._pump(0.1)
        self.assertTrue(self.app.newbooks_selected_tools.winfo_ismapped(), "勾选后出现取消选择 / 详情 / 暂存")

    # —— A2 搜索操作条 ——

    def test_search_action_bar_is_one_row_when_idle(self):
        self.app._show_search_results(SearchPage(books=books()))
        self.show("search")
        bar = self.app.search_action_bar
        check = self.app.search_all_check
        self.assertLess(bar.winfo_height(), check.winfo_reqheight() * 2 + 20, "未勾选时操作条只有一行")
        self.assertFalse(self.app.search_detail_button.winfo_ismapped())
        self.assertTrue(self.app.search_format_tools.winfo_ismapped())
        tree = self.app.search_table.tree
        tree.selection_set(tree.get_children()[0])
        self.app._sync_search_selection()
        self._pump(0.1)
        self.assertTrue(self.app.search_detail_button.winfo_ismapped())
        self.assertTrue(self.app.search_stage_button.winfo_ismapped())
        self.assertFalse(self.app.search_format_tools.winfo_ismapped())

    # —— A4 图书详情 ——

    def test_detail_dialog_shows_facts_chips_and_generated_cover(self):
        full = Book(id="1", hash="a", title="士变", author="罗志田", publisher="生活·读书·新知三联书店", year="2020",
                    isbn="9787108000000", pages="320", extension="epub", filesize=2 * 1024 * 1024)
        client = mock.Mock()
        client.book_detail.return_value = full
        with mock.patch.object(self.ctx.search, "client_for", return_value=client):
            self.app.show_book_detail_dialog(Book(id="1", hash="a", title="士变", extension="epub"))
            self._pump(0.3)
        state = self.app._detail_dialog
        self.assertEqual(state["facts"]["出版社"].get(), "生活·读书·新知三联书店")
        self.assertEqual(state["facts"]["版次 / 页数"].get(), "320 页")
        self.assertEqual(state["facts"]["丛书"].get(), "—")
        self.assertIn("EPUB", [var.get() for var in state["chips"]])
        self.assertTrue(state["cover"].find_all(), "没有网站封面时画出书名封面")
        buttons = [child for child in state["dialog"].winfo_children()]
        self.assertTrue(buttons)
        state["dialog"].destroy()

    def test_generated_cover_color_is_stable(self):
        from zlib_dl.gui.book_detail import cover_color
        self.assertEqual(cover_color("万历十五年"), cover_color("万历十五年"))

    # —— B4 撤销删除 ——

    def test_queue_delete_can_be_undone(self):
        self.ctx.downloads.stop(timeout=1)
        task = DownloadTask(id="u1", book_id="1", book_hash="a", title="撤销测试", status=TaskStatus.PLANNED.value)
        self.ctx.downloads.queue.add(task)
        self.show("queue")
        iid = self.app._task_rows["u1"]
        self.app.queue_table.tree.focus(iid)
        self.app._queue_delete_selected()
        self.assertIsNone(self.ctx.downloads.queue.get("u1"))
        link = self.app._toast.action_label
        self.assertIsNotNone(link, "提示条应带“撤销”")
        self.assertIn("撤销", link.cget("text"))
        link.event_generate("<Button-1>")
        self._pump(0.1)
        restored = self.ctx.downloads.queue.get("u1")
        self.assertIsNotNone(restored)
        self.assertEqual(restored.status, TaskStatus.PLANNED.value)
        self.assertIn("u1", self.app._task_rows)

    def test_history_delete_can_be_undone(self):
        self.ctx.db.record_download(book_id="9", book_hash="z", extension="epub", title="历史撤销", author="甲")
        self.app.refresh_history()
        self.show("history")
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()))
        row = self.app.history_table.tree.get_children()[0]
        self.app.history_table.tree.focus(row)
        before = self.ctx.db.history()
        self.app._history_delete_shortcut()
        self.assertEqual(self.ctx.db.history(), [])
        self.app._toast.action_label.event_generate("<Button-1>")
        self._pump(0.1)
        after = self.ctx.db.history()
        self.assertEqual([(e.id, e.title) for e in after], [(e.id, e.title) for e in before], "原样恢复，id 不变")

    # —— B2 自动归档 ——

    def test_maintenance_archives_old_completed_tasks(self):
        self.ctx.downloads.stop(timeout=1)
        old = DownloadTask(id="old", book_id="1", book_hash="a", title="旧任务", status=TaskStatus.COMPLETED.value,
                           completed_at="2020-01-01 00:00:00")
        fresh = DownloadTask(id="fresh", book_id="2", book_hash="b", title="新任务", status=TaskStatus.COMPLETED.value,
                             completed_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        self.ctx.downloads.queue.add(old)
        self.ctx.downloads.queue.add(fresh)
        self.ctx.settings.queue_archive_days = 7
        self.assertEqual(self.app.archive_finished_tasks(), 1)
        self.assertIsNone(self.ctx.downloads.queue.get("old"))
        self.assertIsNotNone(self.ctx.downloads.queue.get("fresh"))
        self.ctx.settings.queue_archive_days = 0
        self.assertEqual(self.app.archive_finished_tasks(), 0, "0 = 一直保留")

    # —— C1 关注 ——

    def test_watch_baseline_then_new_books_notify_and_auto_queue(self):
        self.ctx.downloads.stop(timeout=1)
        first = SearchPage(books=books(2))
        second = SearchPage(books=books(3))
        with mock.patch.object(self.ctx.search, "search", side_effect=[first, second]) as search, \
                mock.patch.object(self.app, "toast") as toast:
            watch = self.app.add_watch("作者甲")
            self.assertTrue(self._wait_until(lambda: self.ctx.settings.watches[0]["last_checked"]))
            self.assertEqual(search.call_args.kwargs["order"], "date")
            self.assertEqual(self.ctx.notices.items(kind="watch"), [], "基线检查不提醒")
            self.ctx.settings.watches = [dict(self.ctx.settings.watches[0], auto_queue=True)]
            self.app.check_due_watches(force=True)
            self.assertTrue(self._wait_until(lambda: self.ctx.notices.items(kind="watch")))
        notice = self.ctx.notices.items(kind="watch")[0]
        self.assertIn("1 本新书", notice.title)
        self.assertIn("测试书2", notice.detail)
        self.assertEqual(self.ctx.settings.watches[0]["last_new"], 1)
        planned = [t for t in self.ctx.downloads.queue.all() if t.status == TaskStatus.PLANNED.value]
        self.assertEqual([t.book_id for t in planned], ["102"], "开启自动待开始时新书进待开始队列")
        self.assertTrue(any("关注有新书" in str(call.args[0]) for call in toast.call_args_list))
        self.assertEqual(self.ctx.config_manager.load(force=True).watches[0]["id"], watch["id"], "关注写入设置文件")

    def test_watch_dialog_and_follow_author(self):
        with mock.patch.object(self.ctx.search, "search", return_value=SearchPage(books=[])):
            self.app.follow_author(Book(id="1", hash="a", title="书", author="[美]黄仁宇 著, 某译者"))
            self._pump(0.2)
            self.assertEqual(self.ctx.settings.watches[0]["query"], "黄仁宇")
            self.app.follow_author(Book(id="2", hash="b", title="书二", author="黄仁宇"))
            self.assertEqual(len(self.ctx.settings.watches), 1, "重复关注不新增")
            dialog = self.app.show_watches()
            self._pump(0.1)
            state = self.app._watch_dialog_state
            self.assertEqual(len(state["table"].tree.get_children()), 1)
            state["table"].tree.selection_set(state["table"].tree.get_children()[0])
            state["update"](lambda w: {"enabled": False})
            self.assertFalse(self.ctx.settings.watches[0]["enabled"])
            self.assertEqual(state["table"].tree.set(state["table"].tree.get_children()[0], "state"), "已暂停")
            with mock.patch("tkinter.messagebox.askyesno", return_value=True):
                state["table"].tree.selection_set(state["table"].tree.get_children()[0])
                state["remove"]()
            self.assertEqual(self.ctx.settings.watches, [])
            dialog.destroy()

    # —— 代理测试弹窗 ——

    def test_proxy_report_dialog_shows_all_layers_note_and_close_button(self):
        from zlib_dl.domains import CHALLENGE_NOTE, LayerResult
        from zlib_dl.proxy_tools import ProxyTestReport
        report = ProxyTestReport(proxy="http://127.0.0.1:7890", using_proxy=True, domain="https://z-lib.gd", layers=[
            LayerResult("L1", "", True, "ok", "已建立 TCP 连接"), LayerResult("L2", "", True, "ok", "ok"),
            LayerResult("L3", "", True, "challenge", CHALLENGE_NOTE), LayerResult("L4", "", True, "challenge", CHALLENGE_NOTE)])
        self.root.deiconify()
        self.app._show_proxy_report(report)
        self._pump(0.3)
        state = self.app._proxy_report_dialog
        dialog, table = state["dialog"], state["table"]
        rows = table.tree.get_children()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(table.tree.bbox(row) for row in rows), "四层结果都应完整可见")
        self.assertEqual(table.tree.set(rows[3], "state"), "需验证")
        bottom = dialog.winfo_rooty() + dialog.winfo_height()
        note = state["note"]
        self.assertLessEqual(note.winfo_rooty() + note.winfo_height(), bottom)
        close = next(w for w in self._buttons(dialog) if w.cget("text") == "关闭")
        self.assertTrue(close.winfo_ismapped())
        self.assertLessEqual(close.winfo_rooty() + close.winfo_height(), bottom, "“关闭”按钮不能被挤出窗口")
        close.invoke()
        self.assertFalse(dialog.winfo_exists())

    def _buttons(self, parent):
        found = []
        for child in parent.winfo_children():
            if child.winfo_class() == "TButton":
                found.append(child)
            found.extend(self._buttons(child))
        return found

    # —— C2 书名清单 ——

    def test_title_list_dialog_matches_and_checks_exact_results(self):
        def search(query, **kwargs):
            if query == "万历十五年":
                return SearchPage(books=[Book(id="7", hash="g", title="萬曆十五年", author="黄仁宇", extension="epub")])
            return SearchPage(books=[])
        with mock.patch.object(self.ctx.search, "search", side_effect=search), \
                mock.patch("zlib_dl.title_match.time.sleep"):
            self.app.import_title_list()
            state = self.app._title_state
            state["text"].insert("1.0", "万历十五年 / 黄仁宇\n不存在的书\n")
            state["start"]()
            self.assertTrue(self._wait_until(lambda: not state["running"], timeout=10))
            self._pump(0.1)
        table = state["table"]
        rows = table.tree.get_children()
        self.assertEqual([table.tree.set(r, "result") for r in rows], ["一致", "未找到"])
        self.assertEqual(table.selected(), [rows[0]], "书名一致的结果默认勾选")
        with mock.patch.object(self.app, "add_books_to_queue", return_value=1) as add:
            state["enqueue"](True)
        self.assertEqual(add.call_args.args[0][0].id, "7")
        self.assertTrue(add.call_args.kwargs["planned"])
        state["dialog"].destroy()


if __name__ == "__main__":
    unittest.main()
