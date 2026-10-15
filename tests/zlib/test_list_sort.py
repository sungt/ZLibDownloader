# -*- coding: utf-8 -*-
"""本地列表（书库 / 下载历史）点表头排序：SQL 白名单、方向记忆与按页保存。"""
from __future__ import annotations

import os
import tempfile
import unittest

from zlib_dl.db import DatabaseManager
from tests.zlib import test_gui_smoke as gui_fixture


class ListSortDatabaseTest(unittest.TestCase):
    """db.library / db.history 的排序参数：只认白名单列，方向可切换，默认仍是最新在前。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="β 旧", author="乙",
                                year="1998", filesize=300)
        self.db.record_download(book_id="2", book_hash="b", extension="pdf", title="α 新", author="甲",
                                year="", filesize=100)
        self.db.record_download(book_id="3", book_hash="c", extension="epub", title="γ 中", author="丙",
                                year="2010", filesize=200)

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def titles(self, **filters):
        return [row["title"] for row in self.db.library(**filters)[0]]

    def history_titles(self, **filters):
        return [entry.title for entry in self.db.history(**filters)]

    def test_default_stays_newest_first(self):
        self.assertEqual(self.titles(), ["γ 中", "α 新", "β 旧"])
        self.assertEqual(self.history_titles(), ["γ 中", "α 新", "β 旧"])

    def test_library_text_and_size_sort(self):
        self.assertEqual(self.titles(sort="title"), ["α 新", "β 旧", "γ 中"])
        self.assertEqual(self.titles(sort="title", descending=True), ["γ 中", "β 旧", "α 新"])
        self.assertEqual(self.titles(sort="size"), ["α 新", "γ 中", "β 旧"])
        self.assertEqual(self.titles(sort="size", descending=True), ["β 旧", "γ 中", "α 新"])

    def test_library_year_sort_keeps_empty_year_last_in_both_directions(self):
        self.assertEqual(self.titles(sort="year"), ["β 旧", "γ 中", "α 新"])
        self.assertEqual(self.titles(sort="year", descending=True), ["γ 中", "β 旧", "α 新"])

    def test_library_extension_sort_then_newest_first(self):
        self.assertEqual(self.titles(sort="extension"), ["γ 中", "β 旧", "α 新"])

    def test_unknown_sort_key_falls_back_and_cannot_reach_sql(self):
        self.assertEqual(self.titles(sort="id; DROP TABLE downloads"), ["γ 中", "α 新", "β 旧"])
        self.assertEqual(self.titles(sort="nosuchcolumn"), ["γ 中", "α 新", "β 旧"])
        self.assertEqual(len(self.titles()), 3, "表结构不应被排序参数破坏")

    def test_history_sort_and_filters_combine(self):
        self.assertEqual(self.history_titles(sort="title"), ["α 新", "β 旧", "γ 中"])
        self.assertEqual(self.history_titles(sort="size", descending=True), ["β 旧", "γ 中", "α 新"])
        self.assertEqual(self.history_titles(extension="epub", sort="title"),
                         ["β 旧", "γ 中"])
        self.assertEqual(self.db.history_count(extension="epub"), 2)


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class ListSortGuiTest(unittest.TestCase):
    """点表头：排序列换箭头、状态按页保存、再点一下换方向。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows
    _wait_until = gui_fixture.GuiSmokeTest._wait_until
    show = None

    def _show(self, page):
        self.app.show_page(page)
        self.root.geometry('1280x820')
        self.root.deiconify()
        self._pump(.12)

    def heading_x(self, tree, column, y=12):
        positions = [x for x in range(1, tree.winfo_width())
                     if tree.identify_region(x, y) == 'heading'
                     and tree.identify_column(x) and tree.column(tree.identify_column(x), 'id') == column]
        self.assertTrue(positions, '表头应在窗口内：' + column)
        return positions[len(positions) // 2]

    def click_heading(self, table, column, nudge=0):
        """点表头；连续点同一列时给几像素偏移——两次完全同点的合成点击会被 Tk 当成双击只算一次。"""
        x = self.heading_x(table.tree, column) + nudge
        table.tree.event_generate('<ButtonPress-1>', x=x, y=12)
        table.tree.event_generate('<ButtonRelease-1>', x=x, y=12)
        self._pump(.08)

    def first_title(self, table):
        rows = table.tree.get_children()
        return table.tree.set(rows[0], 'title') if rows else ''

    def wait_first_title(self, table, expected):
        self.assertTrue(self._wait_until(lambda: self.first_title(table) == expected),
                        '等待首行变为 %r，实际 %r' % (expected, self.first_title(table)))

    def test_library_heading_click_sorts_and_saves(self):
        db = self.ctx.db
        db.record_download(book_id="1", book_hash="a", extension="epub", title="α 新", author="甲",
                           year="", filesize=100)
        db.record_download(book_id="2", book_hash="b", extension="pdf", title="β 旧", author="乙",
                           year="1998", filesize=300)
        self._show('library')
        self._wait_rows(self.app.library_table, 2)
        table = self.app.library_table
        self.assertEqual(table.tree.heading('title', 'text'), '书名', '未排序时表头不带箭头')
        self.assertEqual(self.first_title(table), 'β 旧', '默认按最新入库在前')

        self.click_heading(table, 'title')
        self.wait_first_title(table, 'α 新')
        self.assertEqual(table.tree.heading('title', 'text'), '书名 ↑')
        self.assertEqual(self.ctx.settings.table_sorts.get('library'), {'key': 'title', 'desc': False})
        self.assertEqual(self.app.table_sort_state('library'), ('title', False))

        self.click_heading(table, 'title', nudge=6)
        self.wait_first_title(table, 'β 旧')
        self.assertEqual(table.tree.heading('title', 'text'), '书名 ↓')
        self.assertEqual(self.app.table_sort_state('library'), ('title', True))

        # “选择”列不参与排序：点击它只影响全选，不覆盖已保存的排序
        self.click_heading(table, 'checked', nudge=2)
        self.assertEqual(self.app.table_sort_state('library'), ('title', True))

    def test_history_heading_click_defaults_to_descending_for_time_columns(self):
        db = self.ctx.db
        db.record_download(book_id="1", book_hash="a", extension="epub", title="大书", author="甲", filesize=900)
        db.record_download(book_id="2", book_hash="b", extension="pdf", title="小书", author="乙", filesize=100)
        self._show('history')
        self._wait_rows(self.app.history_table, 2)
        table = self.app.history_table
        self.assertEqual(self.first_title(table), '小书', '默认按最新下载在前')

        self.click_heading(table, 'size')
        self.wait_first_title(table, '大书')
        self.assertEqual(table.tree.heading('size', 'text'), '大小 ↓', '数值列先看大的')
        self.assertEqual(self.ctx.settings.table_sorts.get('history'), {'key': 'size', 'desc': True})

        self.click_heading(table, 'size', nudge=6)
        self.wait_first_title(table, '小书')
        self.assertEqual(self.app.table_sort_state('history'), ('size', False))


if __name__ == "__main__":
    unittest.main()
