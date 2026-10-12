# -*- coding: utf-8 -*-
"""封面墙：从当前列表打开、显示标题、无封面时占位、双击打开详情。

封面缓存用假实现（临时目录里放一张 PNG），不联网。
"""

from __future__ import annotations

import os
import unittest
from pathlib import Path
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Book

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class CoverGridTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def make_cover(self, name="cover.png"):
        path = Path(self._tmp.name) / name
        path.write_bytes(PNG_BYTES)
        return str(path)

    def grid_dialog(self):
        return next(child for child in self.root.winfo_children()
                    if child.winfo_class() == "Toplevel" and str(child.title()).startswith("封面墙"))

    def test_no_pillow_is_reported(self):
        with mock.patch("zlib_dl.gui.cover_grid.HAVE_PIL", False), \
                mock.patch.object(self.app, "toast") as toast:
            self.app.show_cover_grid("search_table", [("b-1", Book(id="1", title="书"))], "搜索结果")
        self.assertIn("Pillow", toast.call_args.args[0])

    def test_empty_list_is_reported(self):
        with mock.patch.object(self.app, "toast") as toast:
            self.app.show_cover_grid("search_table", [], "搜索结果")
        self.assertIn("没有", toast.call_args.args[0])

    def test_grid_opens_with_tiles_and_cover_loaded(self):
        cover = self.make_cover()
        books = [("b-1", Book(id="1", title="第一本", cover="http://img/1.png")),
                 ("b-2", Book(id="2", title="第二本", cover=""))]
        with mock.patch.object(self.ctx.covers, "get", return_value=cover):
            self.app.show_cover_grid("search_table", books, "搜索结果")
            self.assertTrue(self._wait_until(lambda: self._grid_exists()))
            self._pump(0.3)
        state = self.app._cover_grid_state
        self.assertEqual(len(state["items"]), 2)
        self.assertIn("b-1", state["refs"], "有封面的书应加载出缩略图")
        self.assertIn("2 本", self.app.grid_status.get())
        self.assertIn("1 本有封面", self.app.grid_status.get())

    def test_tiles_show_titles_and_double_click_opens_detail(self):
        books = [("b-1", Book(id="1", title="很长的书名" * 5, cover="")),
                 ("b-2", Book(id="2", title="短书名", cover=""))]
        self.app.show_cover_grid("search_table", books, "搜索结果")
        self.assertTrue(self._wait_until(lambda: self._grid_exists()))
        self._pump(0.2)
        dialog = self.grid_dialog()
        labels = self._texts(dialog)
        self.assertTrue(any(text.startswith("很长的书名") and text.endswith("…") for text in labels),
                        "过长的书名应截断：%s" % labels)
        self.assertIn("短书名", labels)
        with mock.patch.object(self.app, "show_book_detail_dialog") as detail:
            for widget in self._widgets(dialog):
                try:
                    text = widget.cget("text")
                except Exception:  # noqa: BLE001 - 非文本控件没有 -text
                    continue
                if text == "短书名":
                    self.assertTrue(widget.bind("<Double-Button-1>"), "书名标签应绑定双击")
                    widget._zlib_open()     # Tk 的 event_generate 不接受 Double 修饰符
                    break
            self._pump(0.1)
        self.assertTrue(detail.called, "双击书名应打开详情")
        self.assertEqual(detail.call_args.args[0].id, "2")

    def test_missing_cover_shows_placeholder(self):
        books = [("b-1", Book(id="1", title="无封面", cover="http://img/missing.png"))]
        with mock.patch.object(self.ctx.covers, "get", return_value=""):
            self.app.show_cover_grid("search_table", books, "搜索结果")
            self.assertTrue(self._wait_until(lambda: self._grid_exists()))
            self._pump(0.3)
        self.assertEqual(self.app._cover_grid_state["refs"], {})
        self.assertIn("0 本有封面", self.app.grid_status.get())

    def test_cover_failure_does_not_break_the_grid(self):
        books = [("b-1", Book(id="1", title="出错", cover="http://img/boom.png"))]
        with mock.patch.object(self.ctx.covers, "get", side_effect=RuntimeError("网络炸了")):
            self.app.show_cover_grid("search_table", books, "搜索结果")
            self.assertTrue(self._wait_until(lambda: self._grid_exists()))
            self._pump(0.3)
        self.assertTrue(self.grid_dialog().winfo_exists(), "单张封面失败不应让窗口报错退出")

    def test_tile_count_is_capped(self):
        books = [("b-%d" % index, Book(id=str(index), title="书 %d" % index)) for index in range(400)]
        self.app.show_cover_grid("search_table", books, "搜索结果")
        self.assertTrue(self._wait_until(lambda: self._grid_exists()))
        self._pump(0.2)
        self.assertLessEqual(len(self.app._cover_grid_state["items"]), 300)

    def test_library_page_menu_entry_exists(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="")
        self.app.show_page("library")
        self._pump(0.2)
        self.assertTrue(self._wait_until(lambda: len(self.app.library_table.tree.get_children()) == 1))
        self.app.library_cover_grid()
        self.assertTrue(self._wait_until(lambda: self._grid_exists()))

    def _grid_exists(self):
        try:
            return self.grid_dialog().winfo_exists()
        except StopIteration:
            return False

    @staticmethod
    def _widgets(widget):
        pending = [widget]
        while pending:
            current = pending.pop()
            yield current
            pending.extend(current.winfo_children())

    def _texts(self, widget):
        values = []
        for child in self._widgets(widget):
            try:
                text = child.cget("text")
            except Exception:  # noqa: BLE001
                continue
            if text:
                values.append(str(text))
        return values


if __name__ == "__main__":
    unittest.main()
