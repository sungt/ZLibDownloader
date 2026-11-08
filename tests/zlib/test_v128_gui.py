# -*- coding: utf-8 -*-
"""v1.28.0 界面回归：书库两行工具栏、首次向导步骤条、状态栏单行、Ctrl+V 识别剪贴板。"""

from __future__ import annotations

import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import DownloadTask, TaskStatus


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class V128GuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page, size="1024x640"):
        self.root.geometry(size)
        self.root.deiconify()
        self.app.show_page(page)
        self._pump(0.3)

    # —— A3 书库工具栏 ——

    def test_library_toolbar_is_two_rows_and_panel_toggles(self):
        self.show("library")
        panel = self.app.library_tools_panel
        self.assertFalse(panel.winfo_ismapped(), "筛选面板默认收起")
        page = self.app._pages["library"]
        top = self.app.library_table.frame.winfo_rooty() - page.winfo_rooty()
        self.assertLess(top, 130, "表格上方只有两行工具栏")
        self.app._toggle_library_tools()
        self._pump(0.1)
        self.assertTrue(panel.winfo_ismapped())
        self.assertEqual(self.app.library_tools_var.get(), "筛选 ▴")
        self.assertFalse(self.app.library_undo_group.winfo_ismapped(), "没有可撤销的修改时不占位")
        self.app.set_library_undo(True)
        self._pump(0.1)
        self.assertTrue(self.app.library_undo_button.winfo_ismapped())
        self.app.set_library_undo(False)

    # —— A7 首次启动向导 ——

    def test_wizard_has_step_rail_and_bottom_buttons(self):
        self.root.geometry("1024x640")
        self.root.deiconify()
        self._pump(0.2)
        wizard = self.app.show_first_run_wizard()
        self._pump(0.2)
        styles = [str(item.cget("style")) for item in wizard.step_items]
        self.assertEqual(styles[0], "WizardStepActive.TLabel")
        wizard.dir_var.set(self._tmp.name)
        wizard.go_to(2)
        self._pump(0.1)
        self.assertEqual(wizard.step, 2, "点左侧步骤直接跳转")
        self.assertTrue(str(wizard.step_items[0].cget("text")).startswith("✓"), "已完成的步骤打勾")
        # Windows 上窗口首次绘制较慢：未映射时 winfo_rooty() 返回 0，必须等控件真正显示后再比位置
        self.assertTrue(self._wait_until(lambda: wizard.next_button.winfo_ismapped()
                                         and wizard.step_label.winfo_ismapped(), 6), "向导控件应已显示")
        wizard.window.update_idletasks()
        self.assertGreater(wizard.next_button.winfo_rooty(), wizard.step_label.winfo_rooty() + 40, "按钮在底部")
        wizard.skip()

    # —— A10 状态栏与“当前下载”同一行 ——

    def test_current_download_shares_the_status_line(self):
        self.ctx.downloads.stop(timeout=1)
        task = DownloadTask(id="d1", book_id="1", book_hash="h", title="很长很长的正在下载的书名" * 2,
                            status=TaskStatus.DOWNLOADING.value, downloaded=512 * 1024, total=2048 * 1024,
                            speed=64 * 1024)
        self.ctx.downloads.queue.add(task)
        self.show("home")
        bar = self.app.statusbar
        bar.update(self.ctx.stats())
        self._pump(0.1)
        self.assertIs(bar.mini.master, bar.line, "当前下载并入状态栏那一行")
        self.assertTrue(bar.mini.winfo_ismapped())
        self.assertFalse(bar.right_group.winfo_ismapped(), "下载时速度与域名让位")
        right = self.app.root.winfo_rootx() + self.app.root.winfo_width()
        self.assertLessEqual(bar.mini_meta_label.winfo_rootx() + bar.mini_meta_label.winfo_width(), right,
                             "最小窗口下一行放得下")
        self.ctx.downloads.queue.update("d1", status=TaskStatus.COMPLETED.value, speed=0.0)
        bar.update(self.ctx.stats())
        self._pump(0.1)
        self.assertFalse(bar.mini.winfo_manager())
        self.assertTrue(bar.right_group.winfo_ismapped())

    # —— B5 Ctrl+V ——

    def paste(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.app._pages["home"].focus_set()
        return self.app.smart_paste()

    def test_ctrl_v_routes_clipboard_to_batch_tools(self):
        self.show("home")
        with mock.patch.object(self.app, "import_book_links") as links:
            self.assertEqual(self.paste("https://z-lib.gd/book/1/ab12"), "break")
            links.assert_called_once_with(initial_text="https://z-lib.gd/book/1/ab12")
        with mock.patch.object(self.app, "import_isbn_list") as isbn:
            self.paste("9787108009821\n9780306406157")
            isbn.assert_called_once()
        with mock.patch.object(self.app, "import_title_list") as titles:
            self.paste("万历十五年\n士变 / 罗志田")
            titles.assert_called_once()
        with mock.patch.object(self.app, "do_search") as search:
            self.paste("傳統十論")
            search.assert_called_once_with(1)
            self.assertEqual(self.app.search_var.get(), "傳統十論")

    def test_ctrl_v_image_continues_current_vision_results(self):
        """已有识别结果时，Ctrl+V 粘贴图片也必须弹出保留/清空询问。"""
        from PIL import Image
        self.show("vision")
        from zlib_dl.vision import DetectedBook
        self.app._vision_show_books([DetectedBook(title="民主")])
        image = Image.new("RGB", (40, 30), (10, 40, 70))
        with mock.patch("zlib_dl.vision.clipboard_image", return_value=image),                 mock.patch.object(self.app, "_vision_ask_add_mode", return_value="cancel") as ask,                 mock.patch.object(self.app, "toast"):
            self.assertEqual(self.app.smart_paste(), "break")
        # 选择「取消」后旧结果不变，也没有把剪贴板图片加入列表
        ask.assert_called_once()
        self.assertEqual(self.app.vision_text.get("1.0", "end-1c"), "民主")
        self.assertEqual(self.app._vision_state["paths"], [])

    def test_ctrl_v_in_entry_is_normal_paste(self):
        self.show("search")
        self.app.search_entry.focus_force()
        self._pump(0.1)
        with mock.patch.object(self.app, "import_book_links") as links:
            self.root.clipboard_clear()
            self.root.clipboard_append("https://z-lib.gd/book/1/ab12")
            if self.root.focus_get() is self.app.search_entry:
                self.assertIsNone(self.app.smart_paste())
            links.assert_not_called()

    def test_links_dialog_is_prefilled_and_previewed(self):
        dialog = self.app.import_book_links(initial_text="https://z-lib.gd/book/7/abc7")
        self._pump(0.1)
        state = self.app._import_dialog
        self.assertIn("/book/7/abc7", state["text"].get("1.0", "end"))
        self.assertEqual(len(state["table"].tree.get_children()), 1, "填好后直接预览")
        dialog.destroy()


    # —— C3 底本质量 ——

    def test_library_quality_column_filter_and_check(self):
        import os
        from tests.zlib.test_v128_core import make_epub
        path = make_epub(os.path.join(self._tmp.name, "好底本.epub"))
        self.ctx.db.record_download(book_id="1", book_hash="h", extension="epub", title="好底本", author="某", file_path=path)
        self.ctx.db.record_download(book_id="2", book_hash="h", extension="pdf", title="别的书", author="某")
        self.show("library")
        self.assertTrue(self._wait_until(lambda: len(self.app.library_table.tree.get_children()) == 2, 4))
        records = list(self.app._library_records.values())
        self.assertEqual(self.app.library_check_quality(records), 1, "只检查本地可用的 EPUB")
        self.assertTrue(self._wait_until(lambda: any(
            self.app.library_table.tree.set(i, "quality").startswith("适合精排")
            for i in self.app.library_table.tree.get_children()), 6), "检查完自动刷新并显示摘要")
        self.app.library_quality.set("适合精排")
        self.app.refresh_library(1)
        self.assertTrue(self._wait_until(lambda: len(self.app.library_table.tree.get_children()) == 1, 4))
        self.app.library_quality.set("未检查")
        self.app.refresh_library(1)
        self.assertTrue(self._wait_until(lambda: [self.app.library_table.tree.set(i, "title")
                                                  for i in self.app.library_table.tree.get_children()] == ["别的书"], 4))
        record = self.ctx.db.find_download("1", "h", "epub")
        with mock.patch("tkinter.messagebox.showinfo") as info:
            self.app.library_quality_detail(record)
        self.assertIn("目录：4 条", info.call_args.args[1])

    def test_downloaded_epub_is_checked_automatically(self):
        import os
        from tests.zlib.test_v128_core import make_epub
        path = make_epub(os.path.join(self._tmp.name, "刚下载.epub"), cover=False)
        self.ctx.db.record_download(book_id="9", book_hash="h", extension="epub", title="刚下载", author="某", file_path=path)
        self.assertTrue(self.ctx.downloads.start_quality_check(path))
        self.assertTrue(self._wait_until(lambda: (self.ctx.db.find_download("9", "h", "epub") or {}).get("quality"), 4))
        self.assertIn("无封面", self.ctx.db.find_download("9", "h", "epub")["quality"])
        self.assertFalse(self.ctx.downloads.start_quality_check(os.path.join(self._tmp.name, "x.pdf")))

    # —— C4 版本对比 ——

    def test_version_compare_dialog_lists_versions_and_enqueues(self):
        from zlib_dl.gui.version_compare import show_version_compare
        from zlib_dl.models import Book
        books = [Book(id="1", hash="a", title="士变", author="罗志田", extension="epub", publisher="甲社", year="2021"),
                 Book(id="2", hash="b", title="士变", author="罗志田", extension="pdf", publisher="乙社", year="2015")]
        dialog = show_version_compare(self.app, "士变", books)
        table = dialog._zlib_table.tree
        rows = table.get_children()
        self.assertEqual(len(rows), 2)
        self.assertEqual(table.set(rows[0], "mark"), "★")
        self.assertEqual((table.set(rows[1], "publisher"), table.set(rows[1], "year")), ("乙社", "2015"))
        table.selection_set(rows[1])
        with mock.patch.object(self.app, "add_books_to_queue", return_value=1) as add:
            dialog._zlib_enqueue(True)
            self.assertEqual(add.call_args.args[0][0].id, "2")
            self.assertTrue(add.call_args.kwargs["planned"])
        dialog.destroy()

    def test_compare_versions_from_context_searches_by_title(self):
        from zlib_dl.models import Book, SearchPage
        original = Book(id="1", hash="a", title="士变", author="罗志田", extension="pdf")
        found = SearchPage(books=[Book(id="5", hash="e", title="士變", author="罗志田", extension="epub"), original])
        with mock.patch.object(self.ctx.search, "search", return_value=found):
            self.app.compare_book_versions(original)
            self.assertTrue(self._wait_until(lambda: getattr(self.app, "_version_compare", None) is not None, 4))
        table = self.app._version_compare._zlib_table.tree
        self.assertEqual([table.set(i, "book_id") for i in table.get_children()], ["5", "1"])
        self.app._version_compare.destroy()

    # —— C5 额度规划 / C7 统计页 ——

    def test_quota_plan_in_queue_summary_and_palette(self):
        from zlib_dl.quota_plan import QuotaPlan
        fake = QuotaPlan(accounts=2, remaining_today=5, daily_capacity=20, pending=45, days_left=2)
        with mock.patch.object(self.app, "quota_plan", return_value=fake), mock.patch.object(self.app, "toast") as toast:
            self.app.update_queue_summary()
            self.assertIn("额度：2 天下完", self.app.queue_summary.get())
            self.app.show_quota_plan()
            self.assertIn("队列 45 本", toast.call_args.args[0])
            self.assertEqual(self.app._home_quota_caption({"account_today": 3}), "队列 45 本 · 2 天下完")

    def test_stats_page_renders(self):
        for index in range(3):
            self.ctx.db.record_download(book_id=str(index), book_hash="h", extension="epub", title="书%d" % index,
                                        author="罗志田", publisher="中华书局", filesize=2048)
        self.show("stats", "1280x800")
        self.assertTrue(self._wait_until(lambda: self.app._stats_report is not None, 4))
        self.assertEqual(self.app.stats_cards["total"][0].cget("text"), "3 本")
        table = self.app.stats_tables["authors"].tree
        self.assertEqual(table.set(table.get_children()[0], "name"), "罗志田")
        self.assertTrue(self.app.stats_month_canvas.find_all(), "画出了月度柱状图")
        self.assertTrue(self.app._nav_buttons["stats"].winfo_ismapped(), "进入统计页时“更多”自动展开")
        table.selection_set(table.get_children()[0])
        with mock.patch.object(self.app, "do_search") as search:
            self.app._stats_search(self.app.stats_tables["authors"])
            search.assert_called_once_with(1)
        self.assertEqual(self.app.search_var.get(), "罗志田")


if __name__ == "__main__":
    unittest.main()
