# -*- coding: utf-8 -*-
"""v1.3.5：繁体转简体（OpenCC 词典，词组优先）与图书详情的“繁体转简体”按钮。"""

from __future__ import annotations

import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Book
from zlib_dl.t2s import has_traditional, to_simplified

DESC = "<p>「我的女兒，她要過跟我相反的生活。」</p><p>媽媽還繼續著多年以來的習慣。</p>"


class T2STest(unittest.TestCase):
    def test_sentences(self):
        self.assertEqual(to_simplified("媽媽獨自來到異國，與定居於此的待產女兒重啟久違的同居生活"),
                         "妈妈独自来到异国，与定居于此的待产女儿重启久违的同居生活")
        self.assertEqual(to_simplified("在小山和小山之間 = 在小山和小山之间"), "在小山和小山之间 = 在小山和小山之间")

    def test_phrases_beat_single_characters(self):
        cases = {"著作": "著作", "名著": "名著", "著名作家": "著名作家", "看著": "看着", "隨著時間": "随着时间",
                 "乾隆皇帝喝乾了酒": "乾隆皇帝喝干了酒", "一目瞭然": "一目了然", "頭髮發展": "头发发展",
                 "計畫": "计划", "臺灣": "台湾", "裏面": "里面", "象徵": "象征"}
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(to_simplified(source), expected)

    def test_non_chinese_and_empty(self):
        self.assertEqual(to_simplified("English 123 / ISBN"), "English 123 / ISBN")
        self.assertEqual(to_simplified(""), "")
        self.assertFalse(has_traditional("简体中文"))
        self.assertTrue(has_traditional("繁體"))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class DetailConvertTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def open(self, full):
        client = mock.Mock()
        client.book_detail.return_value = full
        with mock.patch.object(self.ctx.search, "client_for", return_value=client):
            self.app.show_book_detail_dialog(Book(id=full.id, hash=full.hash, title=full.title, extension="epub"))
            self._pump(0.3)
        return self.app._detail_dialog

    def test_toggle_converts_display_only_and_is_remembered(self):
        full = Book(id="1", hash="a", title="在小山和小山之間", author="李琴峰", publisher="聯經出版公司",
                    extension="epub", description=DESC)
        state = self.open(full)
        button = state["convert_button"]
        self.assertEqual(str(button.cget("state")), "normal")
        self.assertIn("女兒", state["description"].get("1.0", "end"))
        state["convert"]()
        self.assertEqual(state["title"].get(), "在小山和小山之间")
        self.assertIn("联经出版公司", state["metadata"].get())
        self.assertIn("女儿", state["description"].get("1.0", "end"))
        self.assertEqual(button.cget("text"), "显示原文")
        self.assertIn("之间", state["dialog"].title())
        # 只改显示：下载用的书目数据保持原文
        self.assertEqual(state["current"]().title, "在小山和小山之間")
        state["dialog"].destroy()
        # 下一本详情自动沿用简体显示
        state = self.open(full)
        self.assertTrue(state["simplified"].get())
        self.assertIn("女儿", state["description"].get("1.0", "end"))
        state["convert"]()
        self.assertIn("女兒", state["description"].get("1.0", "end"))
        self.assertFalse(self.app._detail_simplified)
        state["dialog"].destroy()

    def test_button_disabled_when_nothing_to_convert(self):
        state = self.open(Book(id="2", hash="b", title="中国现代小说史", author="夏志清", extension="epub",
                               description="<p>简体简介</p>"))
        self.assertEqual(str(state["convert_button"].cget("state")), "disabled")
        state["dialog"].destroy()

    def test_copy_description_copies_what_is_shown(self):
        state = self.open(Book(id="3", hash="c", title="書", extension="epub", description=DESC))
        state["convert"]()
        with mock.patch("tkinter.Menu.tk_popup"):
            from types import SimpleNamespace
            state["show_local_menu"](SimpleNamespace(x_root=1, y_root=1))
        menu = state["local_menu"]
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)]
        index = labels.index("复制简介（当前显示）")
        with mock.patch.object(self.app, "toast") as toast:
            menu.invoke(index)
        self.assertIn("女儿", self.root.clipboard_get())
        toast.assert_called_once()
        state["dialog"].destroy()


if __name__ == "__main__":
    unittest.main()
