# -*- coding: utf-8 -*-
"""v1.3.0 新功能：窗口记忆、单行状态栏与角标、浮动提示、空状态、搜索操作条、同书多版本、
ISBN 批量查找、下载完成后动作、页面注册表。"""

from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.test_queue import BOOK, ManagerTestCase
from zlib_dl import isbn as isbn_tools
from zlib_dl import post_actions
from zlib_dl.models import Book, SearchPage, Settings, TaskStatus
from zlib_dl.services.search import SearchService


def books_with_versions():
    return [
        Book(id="1", hash="a", title="中国现代小说史", author="夏志清", extension="pdf", filesize=900),
        Book(id="2", hash="b", title="中国现代小说史", author="夏志清", extension="epub", filesize=300),
        Book(id="3", hash="c", title="中國現代小說史", author="夏志清", extension="mobi", filesize=400),
        Book(id="4", hash="d", title="中国现代小说史 ", author="夏志清", extension="azw3", filesize=500),
        Book(id="5", hash="e", title="士变", author="罗志田", extension="pdf", filesize=100),
    ]


class GroupVersionsTest(unittest.TestCase):
    def test_groups_keep_order_and_prefer_epub(self):
        groups = SearchService.group_versions(books_with_versions(), ["EPUB", "AZW3"])
        self.assertEqual([[b.id for b in g] for g in groups], [["2", "1", "4"], ["3"], ["5"]])

    def test_different_editions_in_brackets_are_not_merged(self):
        books = [Book(id="1", title="书（修订版）", author="甲", extension="epub"),
                 Book(id="2", title="书", author="甲", extension="epub")]
        self.assertEqual(len(SearchService.group_versions(books)), 2)

    def test_books_without_title_are_never_merged(self):
        books = [Book(id="1", hash="a", title=""), Book(id="2", hash="b", title="")]
        self.assertEqual(len(SearchService.group_versions(books)), 2)


class IsbnTest(unittest.TestCase):
    def test_parse_validates_converts_and_dedupes(self):
        codes, invalid = isbn_tools.parse_isbn_list(
            "ISBN 0-306-40615-2\n978-0-306-40615-7, 9787100000000\n978-0-306-40615-8\n12345")
        self.assertEqual(codes, ["9780306406157", "9787100000000"])
        self.assertEqual([item["reason"] for item in invalid], ["校验位不正确", "长度不是 10 或 13 位"])

    def test_batch_limit(self):
        valid = []
        n = 0
        while len(valid) < isbn_tools.MAX_BATCH + 3:
            core = "978710%06d" % n
            check = (10 - sum(int(c) * (1 if i % 2 == 0 else 3) for i, c in enumerate(core)) % 10) % 10
            valid.append(core + str(check))
            n += 1
        codes, invalid = isbn_tools.parse_isbn_list("\n".join(valid))
        self.assertEqual(len(codes), isbn_tools.MAX_BATCH)
        self.assertEqual(len(invalid), 3)

    def test_lookup_marks_exact_and_guess_and_continues_after_errors(self):
        exact = Book(id="1", title="甲", isbn="978-0-306-40615-7, 0306406152", extension="pdf")
        exact_epub = Book(id="2", title="甲", isbn="9780306406157", extension="epub")
        other = Book(id="3", title="乙", isbn="9999999999999")

        def search(code):
            if code == "9787100000000":
                raise RuntimeError("网络中断")
            return [exact, exact_epub] if code == "9780306406157" else [other]
        results = isbn_tools.lookup(["9780306406157", "9787100000000", "9787111111110"], search,
                                    group=lambda books: SearchService.group_versions(books), delay=0)
        self.assertEqual([r["status"] for r in results], ["found", "error", "guess"])
        self.assertEqual(results[0]["book"].id, "2", "同一 ISBN 的多个文件按 EPUB 优先选代表版本")
        self.assertIn("网络中断", results[1]["note"])

    def test_lookup_stops_when_cancelled(self):
        cancel = threading.Event()
        seen = []

        def search(code):
            seen.append(code)
            cancel.set()
            return []
        isbn_tools.lookup(["9780306406157", "9787100000000"], search, cancel=cancel, delay=0.01)
        self.assertEqual(len(seen), 1)


class PostActionTest(unittest.TestCase):
    VALUES = {"文件": r"C:\书 & 库\a.epub", "文件夹": r"C:\书 & 库", "书名": '书 "名"; rm -rf /',
              "作者": "", "格式": "EPUB", "ID": "1"}

    def test_values_are_single_quoted_arguments(self):
        line = post_actions.render_command('tool.exe "{文件}" --title {书名}', self.VALUES, windows=True)
        self.assertEqual(line, r'tool.exe "C:\书 & 库\a.epub" --title "书 \"名\"; rm -rf /"')
        args = post_actions.render_command("tool '{文件}' {书名}", self.VALUES, windows=False)
        self.assertEqual(args, ["tool", r"C:\书 & 库\a.epub", '书 "名"; rm -rf /'])

    def test_invalid_commands_are_rejected(self):
        for bad in ("", "tool {书名}", "tool {文件} {未知}"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                post_actions.validate_command(bad)

    def test_run_reports_success_failure_and_timeout(self):
        task = SimpleNamespace(title="书", author="", book_id="1")
        python = '"%s"' % sys.executable

        def settings(command):
            return SimpleNamespace(after_download_action="command", after_download_command=command)
        ok, message = post_actions.run(settings(python + ' -c "print(1)" {文件}'), task, __file__)
        self.assertTrue(ok, message)
        ok, message = post_actions.run(settings(python + ' -c "import sys; sys.exit(4)" {文件}'), task, __file__)
        self.assertFalse(ok)
        self.assertIn("退出码 4", message)
        ok, message = post_actions.run(settings(python + ' -c "import time; time.sleep(5)" {文件}'), task, __file__, timeout=1)
        self.assertFalse(ok)
        self.assertIn("超过", message)
        self.assertEqual(post_actions.run(SimpleNamespace(after_download_action="none"), task, __file__), (True, ""))

    def test_missing_calibre_is_reported_not_raised(self):
        with mock.patch.object(post_actions, "find_calibredb", return_value=""):
            ok, message = post_actions.run(SimpleNamespace(after_download_action="calibre", calibre_library=""),
                                           SimpleNamespace(title="", author="", book_id=""), __file__)
        self.assertFalse(ok)
        self.assertIn("calibredb", message)

    def test_settings_validation(self):
        self.assertEqual(Settings.from_dict({"after_download_action": "rm"}).after_download_action, "none")
        self.assertEqual(Settings.from_dict({"window_geometry": "evil"}).window_geometry, "")
        self.assertEqual(Settings.from_dict({"window_geometry": "1200x800+-20+30"}).window_geometry, "1200x800+-20+30")


class PostActionDownloadTest(ManagerTestCase):
    def test_command_runs_after_download_without_blocking_queue(self):
        code = "import sys; open(sys.argv[1] + '.done', 'w').close()"
        self.settings.after_download_action = "command"
        self.settings.after_download_command = '"%s" -c "%s" {文件}' % (sys.executable, code)
        events = []
        self.manager.event_sink = lambda kind, payload: events.append((kind, payload))
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(finished.file_path + ".done"):
            time.sleep(0.05)
        self.assertTrue(os.path.exists(finished.file_path + ".done"))
        deadline = time.time() + 5
        while time.time() < deadline and not any(kind == "async" for kind, _ in events):
            time.sleep(0.05)
        result = next(payload for kind, payload in events if kind == "async")
        self.assertEqual(result["handler"], "_post_action_done")
        self.assertTrue(result["data"]["ok"])


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class Round4GuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def test_page_registry_drives_navigation(self):
        from zlib_dl.gui.pages import PAGES
        self.assertEqual(list(self.app._pages), [page.key for page in PAGES])
        self.assertEqual(list(self.app._nav_buttons), [page.key for page in PAGES])
        self.assertEqual(self.app._nav_buttons["queue"].cget("text"), "下载队列")

    def test_window_state_saved_on_close_and_restored(self):
        self.root.deiconify()
        self.root.geometry("1100x700+40+50")
        self._pump(0.1)
        self.app._save_window_state()
        saved = self.ctx.config_manager.load()
        self.assertTrue(saved.window_geometry.startswith("1100x700"))
        self.assertFalse(saved.window_zoomed)
        # 屏幕外的位置不恢复，只保留尺寸
        self.ctx.settings = replace(self.ctx.settings, window_geometry="1000x650+20000+20000", window_zoomed=False)
        self.app._restore_window_state(800, 500)
        self._pump(0.1)
        self.assertLess(self.root.winfo_x(), 20000)

    def test_status_line_and_queue_badge(self):
        self.root.deiconify()
        stats = dict(self.ctx.stats(), downloading=2, waiting=1, conditions=0, network_ok=True,
                     network_text="最近请求成功", domain="https://zlib.bz/")
        # 状态栏每秒用真实统计刷新一次；让统计返回同一组数字，避免刷新时机不同导致结果不稳定
        self.enterContext(mock.patch.object(self.ctx, "stats", return_value=stats))
        self.app.statusbar.update(stats)
        self.app.show_page("home")
        self._pump(0.1)
        self.assertEqual(self.app.statusbar.short["domain"].get(), "API 域名：zlib.bz")
        self.assertTrue(self.app.status_vars["domain"].get().startswith("当前 API 域名"))
        self.assertEqual(self.app.statusbar.badge.cget("text"), "3")
        self.assertTrue(self.app.statusbar.badge.winfo_ismapped())
        idle = dict(stats, downloading=0, waiting=0)
        self.ctx.stats.return_value = idle
        self.app.statusbar.update(idle)
        self._pump(0.05)
        self.assertFalse(self.app.statusbar.badge.winfo_ismapped())

    def test_status_line_shows_download_speed_and_opens_queue(self):
        self.root.deiconify()
        stats = dict(self.ctx.stats(), speed=250.76 * 1024, network_ok=True, network_text="最近请求成功",
                     domain="https://zlib.bz/")
        self.app.statusbar.update(stats)
        self.assertEqual(self.app.statusbar.short["speed"].get(), "速度 250.76 KB/s")
        self.assertEqual(self.app.status_vars["speed"].get(), "下载速度：250.76 KB/s")
        self.app.statusbar.speed_label.event_generate("<Button-1>")
        self.assertEqual(self.app.current_page, "queue")
        self.app.statusbar.update(dict(stats, speed=0.0))
        self.assertEqual(self.app.statusbar.short["speed"].get(), "速度 0 B/s")

    def test_selection_hint_uses_toast_not_dialog(self):
        with mock.patch("tkinter.messagebox.showinfo") as dialog:
            self.app.show_page("queue")
            self.app.cancel_selected_tasks()   # 没有选中任务 → 提示“请先选择任务”
            dialog.assert_not_called()
        self.assertIn("请先", self.app._toast.text())
        self.app._toast.hide()
        self.assertEqual(self.app._toast.text(), "")

    def test_empty_states_follow_rows(self):
        self.root.deiconify()
        table = self.app.accounts_table
        self.app.show_page("accounts")
        self._pump(0.1)
        self.assertTrue(table._empty_widget.winfo_ismapped())
        table.add(("A", "正常", "0", "10", "", "", ""), iid="x")
        self._pump(0.05)
        self.assertFalse(table._empty_widget.winfo_ismapped())
        table.clear()
        self._pump(0.05)
        self.assertTrue(table._empty_widget.winfo_ismapped())

    def test_search_action_bar_switches_with_selection(self):
        self.root.deiconify()
        self.app.show_page("search")
        self.app._show_search_results(SearchPage(books=books_with_versions()))
        self._pump(0.1)
        self.assertFalse(self.app.search_download_button.winfo_ismapped())
        self.assertTrue(self.app.search_format_tools.winfo_ismapped())
        self.app.search_table.tree.selection_set(self.app.search_table.tree.get_children()[0])
        self.app._sync_search_selection()
        self._pump(0.1)
        self.assertTrue(self.app.search_download_button.winfo_ismapped())
        self.assertFalse(self.app.search_format_tools.winfo_ismapped())
        self.assertEqual(str(self.app.search_action_bar.cget("style")), "BarActive.TFrame")
        with mock.patch("tkinter.Menu.post"):
            self.app.search_more_menu()
        labels = [self.app.search_more.entrycget(i, "label") for i in range(self.app.search_more.index("end") + 1)
                  if self.app.search_more.type(i) != "separator"]
        self.assertIn("按 ISBN 批量查找", labels)
        self.assertIn("全选本页 EPUB", labels)

    def test_grouped_search_rows_and_version_switch(self):
        self.app.show_page("search")
        self.app.search_group_var.set(True)
        self.app._toggle_search_grouping()
        self.app._show_search_results(SearchPage(books=books_with_versions()))
        self._pump(0.1)
        tree = self.app.search_table.tree
        self.assertEqual(tree.get_children(), ("s-2-b", "s-3-c", "s-5-e"))
        self.assertEqual(tree.set("s-2-b", "extension"), "EPUB +2")
        self.assertIn("合并为", self.app.search_status_var.get())
        self.assertIn("服务器 未知 条 / 未知 页", self.app.search_status_var.get())
        tree.selection_set("s-2-b")
        self.app._sync_search_selection()
        pdf = self.app._search_groups["s-2-b"][1]
        self.app.choose_search_version("s-2-b", pdf)
        self.assertEqual(tree.get_children()[0], "s-1-a")
        self.assertIn("s-1-a", tree.selection())
        self.assertEqual(tree.set("s-1-a", "extension"), "PDF +2")
        self.assertIs(self.app._search_books["s-1-a"], pdf)
        # 版本选择对话框：双击/确认后替换
        self.app.show_version_picker("s-1-a")
        self._pump(0.1)
        self.assertTrue(self.app._version_dialog.winfo_exists())
        self.app._version_dialog.destroy()
        self.assertTrue(Settings.from_dict(self.ctx.config_manager.load().to_dict()).search_group_versions)

    def test_isbn_dialog_lists_results_and_enqueues(self):
        found = Book(id="7", hash="g", title="甲", author="作者", isbn="9780306406157", extension="epub")

        def search(code, page=1, **kwargs):
            return SearchPage(books=[found] if code == "9780306406157" else [])
        with mock.patch.object(self.ctx.search, "search", side_effect=search), \
                mock.patch.object(self.app, "post_to_ui", side_effect=lambda handler, data=None: getattr(self.app, handler)(data)), \
                mock.patch.object(self.app, "run_async",
                                  side_effect=lambda fn, on_done=None, **kw: on_done(fn())), \
                mock.patch("zlib_dl.isbn.time.sleep"), mock.patch("zlib_dl.isbn.time.monotonic", side_effect=iter(range(10 ** 6))):
            self.app.import_isbn_list()
            state = self.app._isbn_state
            state["text"].insert("1.0", "0-306-40615-2\n9787100000000\nabc")
            state["start"]()
        table = state["table"]
        self.assertEqual(table.tree.set("i-9780306406157", "result"), "ISBN 一致")
        self.assertEqual(table.tree.set("i-9787100000000", "result"), "未找到")
        self.assertEqual(table.selected(), ["i-9780306406157"])
        self.assertIn("完成 2 / 2", state["status"].get())
        with mock.patch.object(self.app, "add_books_to_queue", return_value=1) as add:
            state["enqueue"](False)
        self.assertEqual(add.call_args.args[0], [found])
        state["dialog"].destroy()

    def test_dark_mode_repaints_new_components(self):
        from zlib_dl.gui import theme
        self.app.toggle_theme()
        try:
            self.assertEqual(str(self.app.statusbar.dot.cget("background")), theme.DARK["surface"])
            self.assertEqual(self.app.style.lookup("BarActive.TFrame", "background"), theme.DARK["accent_soft"])
        finally:
            self.app.toggle_theme()


if __name__ == "__main__":
    unittest.main()
