# -*- coding: utf-8 -*-
"""书目右键“按书名搜索”与“已下载其他版本”的文件明细回归（离线、隔离数据）。"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib import test_buttons as button_fixture
from zlib_dl.db import DatabaseManager
from zlib_dl.models import Book, SearchPage


class DownloadsForBookDbTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def keys(self, book_id, title="", author=""):
        return {(record["book_id"], record["book_hash"], record["extension"])
                for record in self.db.downloads_for_book(book_id, title, author)}

    def test_returns_same_upload_formats_and_other_uploads(self):
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="同书", author="作者")
        self.db.record_download(book_id="1", book_hash="a", extension="pdf", title="同书", author="作者")
        self.db.record_download(book_id="2", book_hash="b", extension="epub", title="同书", author="作者")
        self.db.record_download(book_id="3", book_hash="c", extension="epub", title="别的书", author="作者")
        self.assertEqual(self.keys("1", "同书", "作者"),
                         {("1", "a", "epub"), ("1", "a", "pdf"), ("2", "b", "epub")})
        # 没有书名/作者时只按 book_id，不误伤其它书
        self.assertEqual(self.keys("1"), {("1", "a", "epub"), ("1", "a", "pdf")})

    def test_without_book_id_and_keywords_returns_nothing(self):
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="同书", author="作者")
        self.assertEqual(self.db.downloads_for_book(""), [])
        self.assertEqual(self.db.downloads_for_book("", "", ""), [])
        # 只有书名没有作者时不按书名模糊匹配，避免同书名误报
        self.assertEqual(self.db.downloads_for_book("", "同书", ""), [])


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk")
class BookFilesGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until
    prepare_mocks = button_fixture.ButtonAuditTest.prepare_mocks

    def show(self, page):
        self.app.show_page(page)
        self.root.deiconify()
        self._pump(0.1)

    def menu(self, table, iid):
        table.tree.see(iid)
        self._pump(.02)
        box = table.tree.bbox(iid, "title")
        self.assertIsNotNone(box, "行不可见：" + iid)
        x, y, width, height = box
        with mock.patch("tkinter.Menu.tk_popup"):
            table.tree.event_generate("<Button-3>", x=x + min(width // 2, 60), y=y + height // 2)
        return table.book_menu

    def labels(self, menu):
        return [menu.entrycget(index, "label") for index in range(menu.index("end") + 1)
                if menu.type(index) == "command"]

    def invoke(self, menu, label):
        index = next(index for index in range(menu.index("end") + 1)
                     if menu.type(index) == "command" and menu.entrycget(index, "label") == label)
        menu.invoke(index)

    def test_search_by_title_is_available_in_every_book_list(self):
        self.prepare_mocks()
        self._pump(.25)   # 先处理完首页等启动查询，再填入测试数据
        book = Book(id="1", hash="a", title="书三", author="作者", extension="epub")
        self.ctx.db.record_download(book_id="2", book_hash="b", extension="epub",
                                    title=book.title, author=book.author)
        self.app._show_search_results(SearchPage(books=[book]))
        self.app._show_newbooks(SearchPage(books=[book]))
        self.app._newbooks_loaded = True   # 切页时不再拉取空结果覆盖测试数据
        self.app.refresh_history()
        self.app.refresh_library()
        self.app._refresh_home_recent()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()),
                        "历史列表应异步加载出结果")
        self.assertTrue(self._wait_until(lambda: self.app.library_table.tree.get_children()),
                        "书库列表应异步加载出结果")
        task = self.ctx.downloads.prepare_task(book)
        self.ctx.downloads.queue.add(task)
        self._pump(.1)
        self.app._home_new_books = {"hn-1-a": book}
        self.app.home_new_table.clear()
        self.app.home_new_table.add((book.title, book.author, "中文", "epub"), iid="hn-1-a")
        pages = ("search", "newbooks", "home", "home", "history", "queue", "library")
        with mock.patch.object(self.app, "refresh_home"), mock.patch.object(self.app, "do_search") as do_search:
            for page, (table, _getter, _source) in zip(pages, self.app._book_tables):
                with self.subTest(page=page, table=str(table.tree)):
                    self.show(page)
                    iid = table.tree.get_children()[0]
                    menu = self.menu(table, iid)
                    self.assertIn("按书名搜索", self.labels(menu))
                    self.invoke(menu, "按书名搜索")
                    self.assertEqual(self.app.search_var.get(), book.title)
                    do_search.assert_called_once_with(1)
                    do_search.reset_mock()

    def test_search_by_title_clears_leftover_conditions_that_would_hide_the_book(self):
        self.show("search")
        self.app.toggle_advanced_search()
        self.app._search_advanced["author"].set("另一位作者")
        self.app._search_advanced["year_from"].set("1900")
        self.app.search_year_filter.set("只看无年份")
        self.app.search_var.set("旧关键词")
        with mock.patch.object(self.app, "do_search") as do_search:
            self.app.search_by_book_title(Book(id="1", hash="a", title="目标书名", author="作者"))
        self.assertEqual(self.app.search_var.get(), "目标书名")
        self.assertEqual(self.app._search_advanced["author"].get(), "")
        self.assertEqual(self.app._search_advanced["year_from"].get(), "")
        self.assertEqual(self.app.search_year_filter.get(), "全部")
        do_search.assert_called_once_with(1)

    def test_other_version_status_lists_downloaded_files_and_reveals_each(self):
        self.prepare_mocks()
        self._pump(.25)
        self.show("newbooks")
        book = Book(id="1", hash="a", title="同书", author="作者", extension="epub")
        first = str(Path(self._tmp.name) / "owned.pdf")
        second = str(Path(self._tmp.name) / "other upload.epub")
        Path(first).write_bytes(b"fixture")
        Path(second).write_bytes(b"fixture")
        self.ctx.db.record_download(book_id="2", book_hash="b", extension="pdf", title=book.title,
                                    author=book.author, file_path=first)
        self.ctx.db.record_download(book_id="3", book_hash="c", extension="epub", title=book.title,
                                    author=book.author, file_path=second)
        self.app._show_newbooks(SearchPage(books=[book]))
        tree = self.app.newbooks_table.tree
        self.assertTrue(self._wait_until(lambda: tree.set("n-1-a", "status") == "✓ 已下载其他版本"),
                        "状态列应标出已下载其他版本")
        labels = self.labels(self.menu(self.app.newbooks_table, "n-1-a"))
        for expected in ("按书名搜索", "查看已下载的文件（2 个）…",
                         "打开所在目录并选中文件", "重新定位已下载文件"):
            self.assertIn(expected, labels)
        with mock.patch.object(self.app, "show_book_detail_dialog") as detail:
            x, y, width, height = tree.bbox("n-1-a", "status")
            self.app._newbooks_double_click(SimpleNamespace(x=x + width // 2, y=y + height // 2))
        detail.assert_not_called()
        state = self.app._downloaded_files_dialog
        rows = state["table"].tree.get_children()
        self.assertEqual(len(rows), 2)
        self.assertEqual({state["table"].tree.set(row, "version") for row in rows},
                         {"其它版本"})
        self.assertEqual({state["table"].tree.set(row, "state") for row in rows}, {"本地可用"})
        row = next(row for row in rows if state["table"].tree.set(row, "path") == first)
        state["table"].tree.selection_set(row)
        with mock.patch.object(self.app, "reveal_file") as reveal:
            state["reveal"]()
            reveal.assert_called_once_with(first)
        state["dialog"].destroy()

    def test_exact_download_status_also_opens_file_list(self):
        self.prepare_mocks()
        self._pump(.25)
        self.show("newbooks")
        book = Book(id="1", hash="a", title="同书", author="作者", extension="epub")
        path = str(Path(self._tmp.name) / "owned.epub")
        Path(path).write_bytes(b"fixture")
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title=book.title,
                                    author=book.author, file_path=path)
        self.app._show_newbooks(SearchPage(books=[book]))
        tree = self.app.newbooks_table.tree
        self.assertTrue(self._wait_until(lambda: tree.set("n-1-a", "status") == "✓ 已下载"))
        x, y, width, height = tree.bbox("n-1-a", "status")
        self.app._newbooks_double_click(SimpleNamespace(x=x + width // 2, y=y + height // 2))
        state = self.app._downloaded_files_dialog
        self.assertEqual(len(state["table"].tree.get_children()), 1)
        self.assertEqual(state["table"].tree.set(state["table"].tree.get_children()[0], "version"), "当前版本")
        state["dialog"].destroy()

    def test_downloaded_file_dialog_reports_missing_files_without_lying(self):
        from zlib_dl.gui.downloaded_files import show_downloaded_files
        self.prepare_mocks()
        book = Book(id="1", hash="a", title="同书", author="作者", extension="epub")
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title=book.title,
                                    author=book.author, file_path=str(Path(self._tmp.name) / "gone.epub"))
        dialog = show_downloaded_files(self.app, book)
        self._pump(.05)
        state = self.app._downloaded_files_dialog
        self.assertEqual(state["table"].tree.set(state["table"].tree.get_children()[0], "state"), "文件缺失")
        with mock.patch.object(self.app, "reveal_file") as reveal:
            state["table"].tree.selection_set(state["table"].tree.get_children()[0])
            state["reveal"]()
            reveal.assert_not_called()
        dialog.destroy()


if __name__ == "__main__":
    unittest.main()
