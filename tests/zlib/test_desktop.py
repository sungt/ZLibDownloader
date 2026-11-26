# -*- coding: utf-8 -*-
"""测试期的「不抢焦点」窗口处理（Windows）：样式是否生效、开关是否按环境变量工作。"""

from __future__ import annotations

import os
import unittest
from unittest import mock

from tests.zlib import desktop
from tests.zlib import test_gui_smoke as gui_fixture


class DesktopSwitchesTest(unittest.TestCase):
    def test_foreground_flag_disables_passive_windows(self):
        with mock.patch.dict(os.environ, {"ZLIB_TEST_FOREGROUND": "1"}):
            self.assertFalse(desktop.enabled())
        with mock.patch.dict(os.environ, {"ZLIB_TEST_FOREGROUND": "0"}):
            self.assertEqual(desktop.enabled(), os.name == "nt")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(desktop.enabled(), os.name == "nt")

    def test_install_is_idempotent(self):
        # tests.zlib 已安装过一次；再次调用不应重复包裹 Tk 构造器。
        self.assertFalse(desktop.install())


@unittest.skipUnless(os.name == "nt" and gui_fixture.HAVE_TK, "仅 Windows + Tk")
class PassiveWindowTest(unittest.TestCase):
    def test_make_passive_marks_the_window(self):
        import tkinter as tk
        import ctypes

        root = tk.Tk()
        try:
            root.withdraw()
            root.deiconify()
            root.geometry("240x120+60+60")
            root.update()
            desktop.make_passive(root)
            user32 = ctypes.windll.user32
            get_style = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
            handles = desktop._handles(root)
            self.assertTrue(handles, "应能拿到 Tk 窗口句柄")
            for hwnd in handles:
                style = get_style(ctypes.c_void_p(hwnd), desktop.GWL_EXSTYLE)
                self.assertTrue(style & desktop.WS_EX_NOACTIVATE,
                                "窗口应带 WS_EX_NOACTIVATE，避免抢前台焦点")
            # 窗口仍可正常测量（测试依赖 winfo_width/height）
            self.assertEqual((root.winfo_width(), root.winfo_height()), (240, 120))
        finally:
            root.destroy()


if __name__ == "__main__":
    unittest.main()
