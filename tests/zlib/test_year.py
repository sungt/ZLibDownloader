# -*- coding: utf-8 -*-
"""v1.3.1 出版年份：数据库新增列与回补、各列表显示、旧布局自动补列、下载记录写入年份。"""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.test_queue import BOOK, ManagerTestCase
from zlib_dl.db import SCHEMA_VERSION, DatabaseManager
from zlib_dl.gui.widgets import BOOK_COLUMNS, DataTable
from zlib_dl.models import Book, DownloadTask, SearchPage, TaskStatus, normalize_year


class NormalizeYearTest(unittest.TestCase):
    def test_values(self):
        for raw, expected in (("2005", "2005"), (2005, "2005"), ("0", ""), ("", ""), (None, ""),
                              ("2005年", "2005"), ("1998-03", "1998"), ("123", ""), ("9999", "")):
            with self.subTest(raw=raw):
                self.assertEqual(normalize_year(raw), expected)


class YearDatabaseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self._tmp.name, "z.db")

    def tearDown(self):
        self._tmp.cleanup()

    def test_old_database_gets_year_columns_without_schema_bump(self):
        db = DatabaseManager(self.path)
        db.close()
        conn = sqlite3.connect(self.path)
        for table in ("downloads", "history"):
            # 模拟 v1.3.0 的数据库：没有 year 列
            columns = [row[1] for row in conn.execute("PRAGMA table_info(%s)" % table) if row[1] != "year"]
            conn.execute("CREATE TABLE tmp AS SELECT %s FROM %s" % (", ".join(columns), table))
            conn.execute("DROP TABLE %s" % table)
            conn.execute("ALTER TABLE tmp RENAME TO %s" % table)
        conn.commit()
        conn.close()
        db = DatabaseManager(self.path)
        try:
            for table in ("downloads", "history"):
                self.assertIn("year", [row[1] for row in db._conn.execute("PRAGMA table_info(%s)" % table)])
            version = db._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
            self.assertEqual(int(version), SCHEMA_VERSION, "只新增可空列，旧版程序仍能打开")
        finally:
            db.close()

    def test_record_and_backfill_never_overwrite_known_year(self):
        db = DatabaseManager(self.path)
        try:
            db.record_download(book_id="1", book_hash="a", extension="epub", title="甲", author="", year="2005")
            db.record_download(book_id="2", book_hash="b", extension="pdf", title="乙", author="")
            self.assertEqual(db.history(limit=10)[-1].year, "2005")
            # 再次记录时年份为空，不能把已有年份清掉
            db.record_download(book_id="1", book_hash="a", extension="epub", title="甲", author="", year="")
            self.assertEqual(db.find_download("1", "a", "epub")["year"], "2005")
            self.assertEqual(db.missing_year_ids(), {("2", "b")})
            changed = db.backfill_years([("1", "a", "1999"), ("2", "b", "2010"), ("2", "b", "2011"), ("3", "c", "2001")])
            self.assertEqual(db.find_download("1", "a", "epub")["year"], "2005", "回补只填空值")
            self.assertEqual(db.find_download("2", "b", "pdf")["year"], "2010")
            self.assertEqual({e.year for e in db.history(limit=10) if e.book_id == "2"}, {"2010"})
            self.assertEqual(changed, 2)   # downloads + history 各一行
            self.assertEqual(db.missing_year_ids(), set())
        finally:
            db.close()


class YearDownloadTest(ManagerTestCase):
    def test_completed_download_records_year(self):
        task, _ = self.manager.add_book(replace(BOOK, year="2014"))
        self.manager.start()
        self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertEqual(self.db.find_download(BOOK.id, BOOK.hash, "epub")["year"], "2014")
        self.assertEqual(self.db.history(limit=5)[0].year, "2014")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class YearGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def visible(self, table):
        columns = table.tree.cget("displaycolumns")
        return list(table.tree["columns"]) if columns in (("#all",), "#all") else list(columns)

    def test_every_book_list_shows_year_by_default(self):
        for name in ("search_table", "newbooks_table", "queue_table", "history_table", "library_table",
                     "home_recent_table", "home_new_table"):
            with self.subTest(table=name):
                self.assertIn("year", self.visible(getattr(self.app, name)))

    def test_rows_carry_year_values(self):
        book = Book(id="9", hash="z", title="书", author="甲", year="2016", extension="epub")
        self.app._show_search_results(SearchPage(books=[book, replace(book, id="8", hash="y", year="0")]))
        self.assertEqual(self.app.search_table.tree.set("s-9-z", "year"), "2016")
        self.assertEqual(self.app.search_table.tree.set("s-8-y", "year"), "", "“0”之类无效年份不显示")
        task = self.ctx.downloads.prepare_task(book)
        self.assertEqual(task.year, "2016")
        self.ctx.downloads.queue.add(task)
        self.app._reload_queue_table()
        self.assertEqual(self.app.queue_table.tree.set("task-" + task.id, "year"), "2016")
        self.ctx.db.record_download(book_id="9", book_hash="z", extension="epub", title="书", author="甲", year="2016")
        self.app.refresh_history()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()),
                        "历史列表应异步加载出结果")
        row = next(iter(self.app.history_table.tree.get_children()))
        self.assertEqual(self.app.history_table.tree.set(row, "year"), "2016")
        self.app.refresh_library()
        self._pump(0.3)
        row = next(iter(self.app.library_table.tree.get_children()))
        self.assertEqual(self.app.library_table.tree.set(row, "year"), "2016")
        self.app._refresh_home_recent()
        row = next(iter(self.app.home_recent_table.tree.get_children()))
        self.assertEqual(self.app.home_recent_table.tree.set(row, "year"), "2016")

    def test_title_keeps_room_at_minimum_window(self):
        """最小窗口下书名列至少保留 110 像素：Windows 字体与边框略宽，留出余量，避免出现横向滚动。"""
        self.root.geometry("1024x640")
        self.root.deiconify()
        for page, name in (("search", "search_table"), ("newbooks", "newbooks_table"), ("queue", "queue_table"),
                           ("history", "history_table"), ("library", "library_table")):
            self.app.show_page(page)
            self._pump(0.2)
            tree = getattr(self.app, name).tree
            with self.subTest(page=page):
                self.assertGreaterEqual(tree.column("title", "width"), 110)
                if os.name != "nt":
                    # Windows 实测比 Linux 窄约 35 像素（v1.3.6 收录页 Linux 127 → Windows 92）：
                    # 在 Linux 上按 150 把关，避免只有到 Windows 打包时才发现
                    self.assertGreaterEqual(tree.column("title", "width"), 150)
                self.assertAlmostEqual(tree.xview()[1], 1.0, places=2)

    def test_saved_layout_from_older_version_gets_year_once(self):
        old = {"columns": ["checked", "title", "author", "extension", "size", "status"],
               "manual_widths": False, "widths": {}}
        table = DataTable(self.root, columns=[("checked", "选择", 40), *BOOK_COLUMNS])
        table.configure_layout(["checked", "title", "author", "year", "extension", "size", "status"], saved=old)
        self.assertEqual(self.visible(table)[:4], ["checked", "title", "author", "year"])
        # 用户之后自己隐藏了年份：新版保存的布局带 known，不再自动加回
        table._toggle_column("year")
        saved = table.layout()
        self.assertIn("year", saved["known"])
        again = DataTable(self.root, columns=[("checked", "选择", 40), *BOOK_COLUMNS])
        again.configure_layout(["checked", "title", "author", "year", "extension", "size", "status"], saved=saved)
        self.assertNotIn("year", self.visible(again))

    def test_backfill_from_queue_records_and_search_cache(self):
        db = self.ctx.db
        db.record_download(book_id="1", book_hash="a", extension="epub", title="甲", author="")
        db.record_download(book_id="2", book_hash="b", extension="pdf", title="乙", author="")
        task = DownloadTask(id="t1", book_id="1", book_hash="a", year="2003", status="completed")
        db.save_task(task.to_dict())
        if self.ctx.cache is not None:
            self.ctx.cache.put("k", SearchPage(books=[Book(id="2", hash="b", year="2019")]).to_dict())
            expected = 4
        else:
            expected = 2
        self.assertEqual(self.ctx.backfill_years(), expected)
        self.assertEqual(db.find_download("1", "a", "epub")["year"], "2003")
        if self.ctx.cache is not None:
            self.assertEqual(db.find_download("2", "b", "pdf")["year"], "2019")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class TableFitsMinimumWindowTest(unittest.TestCase):
    """最小窗口下每个列表的默认可见列都要装得下：需要横向滚动就意味着右侧列看不到。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def visible_width(self, table):
        tree = table.tree
        columns = tree.cget("displaycolumns")
        if columns in (("#all",), "#all") or not columns:
            columns = tree["columns"]
        used = sum(tree.column(key, "width") for key in columns)
        if "tree" in [str(part) for part in tree.cget("show")]:
            used += tree.column("#0", "width")
        return used

    def test_default_columns_fit_without_horizontal_scroll(self):
        self.root.geometry("1024x640")
        self.root.deiconify()
        for page, name in (("search", "search_table"), ("newbooks", "newbooks_table"), ("queue", "queue_table"),
                           ("history", "history_table"), ("library", "library_table"), ("accounts", "accounts_table")):
            with self.subTest(table=name):
                self.app.show_page(page)
                self._pump(0.4)
                table = getattr(self.app, name)
                tree = table.tree
                available = tree.winfo_width()
                self.assertGreater(available, 100, "表格应已完成布局")
                self.assertLessEqual(self.visible_width(table), available + 2,
                                     "%s 默认列宽合计超出可视宽度，会出现横向滚动" % name)

    def test_accounts_hides_email_and_error_by_default_but_keeps_them_available(self):
        """邮箱与最近错误默认隐藏（右键“显示列”可打开），不再占着一屏宽度。"""
        self.app.show_page("accounts")
        self._pump(0.3)
        table = self.app.accounts_table
        visible = list(table.tree.cget("displaycolumns"))
        self.assertNotIn("email", visible)
        self.assertNotIn("last_error", visible)
        self.assertIn("last_used", visible, "常用列要保留")
        table._toggle_column("email")
        self.assertIn("email", list(table.tree.cget("displaycolumns")), "仍可手动打开")

if __name__ == "__main__":
    unittest.main()
