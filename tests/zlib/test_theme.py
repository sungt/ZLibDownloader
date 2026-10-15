# -*- coding: utf-8 -*-
"""深浅色主题：设置校验、色板就地切换、侧栏开关往返（无显示环境时 GUI 部分自动跳过）。"""

from __future__ import annotations

import unittest

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Settings


class ThemeSettingsTest(unittest.TestCase):
    def test_invalid_theme_falls_back_to_light(self):
        self.assertEqual(Settings.from_dict({"theme": "purple"}).theme, "light")
        self.assertEqual(Settings.from_dict({}).theme, "light")
        for value in ("light", "dark", "system"):
            self.assertEqual(Settings.from_dict({"theme": value}).theme, value)

    def test_palette_is_swapped_in_place(self):
        from zlib_dl.gui import theme
        palette = theme.PALETTE
        try:
            theme.apply_palette("dark")
            self.assertIs(theme.PALETTE, palette)
            self.assertEqual(palette["bg"], theme.DARK["bg"])
            self.assertEqual(set(theme.DARK), set(theme.LIGHT))
        finally:
            theme.apply_palette("light")
        self.assertEqual(palette["bg"], theme.LIGHT["bg"])


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class ThemeToggleTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown

    def test_sidebar_toggle_round_trip_keeps_other_unsaved_settings(self):
        from zlib_dl.gui import theme
        self.app.show_page("settings")
        self.app.setting_font_size.set(12)          # 一项未保存的修改
        self.assertTrue(self.app._settings_dirty)
        self.app.toggle_theme()
        self.assertEqual(theme.current_mode(), "dark")
        self.assertEqual(self.ctx.settings.theme, "dark")
        self.assertEqual(self.app.theme_toggle.cget("text"), "浅色模式")
        self.assertEqual(self.app.setting_theme.get(), "深色")
        self.assertEqual(str(self.app.setting_font_size.get()), "12")
        self.assertTrue(self.app._settings_dirty)
        self.assertEqual(self.app.style.lookup("TFrame", "background"), theme.DARK["bg"])
        self.assertEqual(self.app.nav_panel.canvas.cget("background"), theme.DARK["sidebar"],
                         "切到深色后侧栏空白区也要是 sidebar 色")
        self.app.toggle_theme()
        self.assertEqual(theme.current_mode(), "light")
        self.assertEqual(self.app.style.lookup("TFrame", "background"), theme.LIGHT["bg"])
        self.assertEqual(self.app.nav_panel.canvas.cget("background"), theme.LIGHT["sidebar"],
                         "切回浅色后侧栏空白区不能变成窗口底色（回归：白色空白）")


if __name__ == "__main__":
    unittest.main()
