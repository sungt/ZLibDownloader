# -*- coding: utf-8 -*-
"""键盘与无障碍：F1/? 快捷键浮层、页面快捷键、焦点环样式、状态栏文字+图标。"""
from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from tkinter import ttk
from unittest import mock

from zlib_dl.gui import icons, shortcuts
from zlib_dl.gui.theme import PALETTE
from tests.zlib import test_gui_smoke as gui_fixture


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class ShortcutsGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.app._settings_dirty = False   # 切页快捷键用例不应弹出“设置未保存”对话框
        self.app.show_page(page)
        self.root.geometry("1280x820")
        self.root.deiconify()
        self._pump(.1)

    def press_until(self, sequence, predicate, attempts=80):
        for _ in range(attempts):
            if predicate():
                return True
            self.root.focus_force()
            self._pump(.03)
            self.root.event_generate(sequence)
            self._pump(.05)
        return predicate()

    # —— F1 / ? 快捷键浮层 ——

    def test_f1_and_question_open_shortcut_overlay(self):
        self.show("home")

        def window():
            existing = getattr(self.app, "shortcuts_window", None)
            return existing if existing is not None and existing.winfo_exists() else None

        self.assertTrue(self.press_until("<F1>", lambda: window() is not None), "F1 应打开快捷键浮层")
        overlay = window()
        rows = dict(overlay.shortcut_rows)
        self.assertIn("Ctrl+K", rows)
        self.assertIn("F1 或 ?", rows)
        self.assertIn("Ctrl+1…9 / Alt+1…9", rows)
        self.assertIn("命令面板", rows["Ctrl+K"])
        self.assertEqual(len(overlay.shortcut_rows),
                         sum(len(group_rows) for _, group_rows in shortcuts.SHORTCUT_GROUPS))
        # 浮层里按 F1 关闭
        overlay.focus_force()
        overlay.event_generate("<F1>")
        self._pump(.05)
        self.assertFalse(overlay.winfo_exists(), "浮层里按 F1 应关闭")
        # ? 也能打开（测试环境无系统焦点时重试到命中）
        self.assertTrue(self.press_until("<question>", lambda: window() is not None), "? 应打开快捷键浮层")
        window().destroy()
        self._pump(.05)

    def test_question_does_not_hijack_typing_but_f1_always_opens(self):
        self.show("search")
        self.app.search_entry.focus_force()
        self._pump(.05)
        self.assertIsNone(self.app.show_shortcuts(SimpleNamespace(keysym="question")), "输入框里 ? 放行")
        existing = getattr(self.app, "shortcuts_window", None)
        self.assertFalse(existing is not None and existing.winfo_exists(), "打字时不应弹窗")
        self.assertEqual(self.app.show_shortcuts(SimpleNamespace(keysym="F1")), "break")
        self.assertTrue(self.app.shortcuts_window.winfo_exists(), "F1 在输入框里也应打开帮助")
        self.app.shortcuts_window.destroy()
        self._pump(.05)

    # —— 页面快捷键 ——

    def test_ctrl_and_alt_page_shortcuts(self):
        cases = [("<Control-Key-4>", "queue"), ("<Alt-Key-4>", "queue"),
                 ("<Control-Key-9>", "settings"), ("<Control-comma>", "settings"), ("<Alt-comma>", "settings"),
                 ("<Alt-Key-l>", "library"), ("<Alt-Key-h>", "history"),
                 ("<Alt-Key-n>", "notices"), ("<Alt-Key-a>", "accounts")]
        self.show("home")
        for sequence, page in cases:
            self.assertTrue(self.root.bind(sequence), "%s 必须已绑定" % sequence)
            self.app._settings_dirty = False
            self.app.show_page("home")
            self._pump(.03)
            self.assertTrue(self.press_until(sequence, lambda target=page: self.app.current_page == target),
                            "%s 应切到 %s（实际 %s）" % (sequence, page, self.app.current_page))
        # Ctrl+2 / Alt+S 到搜索页并聚焦输入框
        self.app.show_page("home")
        self._pump(.03)
        self.assertTrue(self.press_until("<Alt-Key-s>", lambda: self.app.current_page == "search"))
        self.assertTrue(self.press_until("<Alt-Key-s>", lambda: self.root.focus_get() is self.app.search_entry),
                        "到搜索页后焦点应在搜索框（实际 %s）" % (self.root.focus_get(),))

    def test_alt_p_and_e_select_formats_on_search_page_only(self):
        self.show("search")
        with mock.patch.object(self.app, "select_search_format") as select:
            for sequence, extension in (("<Alt-Key-p>", "pdf"), ("<Alt-Key-e>", "epub")):
                self.root.focus_force()
                self._pump(.03)
                self.root.event_generate(sequence)
                self._pump(.05)
                select.assert_called_with(extension)
        buttons = [b for b in self.app.search_format_tools.winfo_children()
                   if b.winfo_class() == "TButton" and b.cget("text") in ("全选 PDF", "全选 EPUB")]
        self.assertEqual(len(buttons), 2)
        for button in buttons:
            self.assertEqual(int(button.cget("underline")), 3, "按钮上要画 Alt 助记符下划线")
        self.show("home")
        with mock.patch.object(self.app, "select_search_format") as select:
            self.root.event_generate("<Alt-Key-p>")
            self._pump(.05)
            select.assert_not_called()

    # —— 焦点环与状态栏 ——

    def test_focus_ring_styles_are_visible(self):
        style = ttk.Style(self.root)
        self.assertEqual(int(style.lookup("Nav.TButton", "focusthickness")), 1)
        self.assertEqual(style.lookup("Nav.TButton", "focuscolor"), PALETTE["sidebar_brand"])
        self.assertEqual(style.lookup("TButton", "focuscolor"), PALETTE["accent"])
        self.assertEqual(style.lookup("TNotebook.Tab", "focuscolor"), PALETTE["accent"])
        self.assertEqual(int(style.lookup("TCheckbutton", "focusthickness")), 1)

    @unittest.skipIf(icons.Image is None, "需要 Pillow 绘制状态栏图标")
    def test_statusbar_has_text_and_icons(self):
        self.app.statusbar.update(self.ctx.stats())
        self._pump(.05)
        for key in ("network", "account", "queue", "speed"):
            self.assertNotEqual(self.app.statusbar.short[key].get().strip(), "-", key)
        self.assertIn("网络：", self.app.statusbar.short["network"].get())
        for name in ("network_icon", "account_icon", "queue_icon", "speed_icon"):
            self.assertTrue(getattr(self.app.statusbar, name).cget("image"), name)
        # 网络状态变化时图标换色：颜色之外还有形状，且文字始终在
        self.app.statusbar.paint_dot(True)
        self.app.statusbar._refresh_icons()
        ok_image = self.app.statusbar.network_icon.cget("image")
        self.app.statusbar.paint_dot(False)
        self.app.statusbar._refresh_icons()
        self.assertNotEqual(ok_image, self.app.statusbar.network_icon.cget("image"))


if __name__ == "__main__":
    unittest.main()
