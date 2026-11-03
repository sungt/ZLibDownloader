# -*- coding: utf-8 -*-
"""v1.29.1 窗口图标：<Configure> / <Map> 回调里不刷新界面、不直接调用 Win32，改为空闲时合并执行。"""

from __future__ import annotations

import time
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.test_round6 import FakeWinApi


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class WinIconEventTest(unittest.TestCase):
    def setUp(self):
        import tkinter as tk
        from zlib_dl.gui import winicon
        self.tk = tk
        self.winicon = winicon
        self.root = tk.Tk()
        self.root.geometry("400x300")
        self.api = FakeWinApi(dpi=96)
        patches = [mock.patch.object(winicon, "os", SimpleNamespace(name="nt")),
                   mock.patch.object(winicon, "_api", return_value=self.api)]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)
        self.assertTrue(winicon.install(self.root, "x.ico"))
        self.pump(0.5)   # 让启动时的 300 毫秒补设与首次映射都完成
        self.baseline = len(self.api.sent)

    def tearDown(self):
        self.root.destroy()

    def pump(self, seconds):
        end = time.time() + seconds
        while time.time() < end:
            self.root.update()
            time.sleep(0.01)

    def configure_events(self, count):
        for index in range(count):
            self.root.event_generate("<Configure>", width=400 + index, height=300)

    def test_configure_with_same_dpi_does_nothing_and_never_refreshes_inside_handler(self):
        refreshes = []
        original = self.tk.Misc.update_idletasks
        with mock.patch.object(self.tk.Misc, "update_idletasks",
                               lambda widget: (refreshes.append(widget), original(widget))):
            self.configure_events(50)   # 拖动窗口时一秒能来几十次
            self.pump(0.2)
        self.assertEqual(refreshes, [], "事件回调里不再调用 update_idletasks")
        self.assertEqual(len(self.api.sent), self.baseline, "DPI 没变就不重设图标")

    def test_dpi_change_is_applied_once_on_idle_not_in_the_event(self):
        loads = len(self.api.loads)
        self.api.dpi = 144                       # 窗口拖到 150% 缩放的显示器
        self.configure_events(20)
        self.assertEqual(len(self.api.loads), loads, "事件回调里不加载图标，只排队")
        self.pump(0.2)
        self.assertEqual(sorted(size for size, _ in self.api.loads[loads:]), [24, 48], "空闲时按新 DPI 加载一次")
        self.assertEqual(len(self.api.sent) - self.baseline, 2, "多次事件合并成一次设置（大、小图标各一条）")

    def test_map_forces_reapply_on_idle(self):
        self.root.withdraw()
        self.pump(0.1)
        sent = len(self.api.sent)
        self.root.deiconify()               # 从托盘恢复
        self.pump(0.3)
        self.assertGreater(len(self.api.sent), sent, "重新显示后补设图标（Tk 映射时可能重设自己的图标）")

    def test_native_icon_handles_are_kept_apart_from_tk_image_cache(self):
        self.assertIn(("big", 32), self.root._zlib_native_icons)
        self.assertNotIn(("big", 32), getattr(self.root, "_zlib_icon_cache", {}))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class TitleCoverCacheTest(unittest.TestCase):
    """书名小封面缓存有上限：超出后释放不在任何列表里显示的旧图，正在显示的不动。"""

    def setUp(self):
        import tkinter as tk
        from tkinter import ttk
        self.root = tk.Tk()
        self.tree = ttk.Treeview(self.root)
        self.tree.pack()

    def tearDown(self):
        self.root.destroy()

    def test_cache_is_bounded_and_keeps_images_in_use(self):
        from zlib_dl.gui import cover_images
        with mock.patch.object(cover_images, "TITLE_COVER_LIMIT", 20):
            shown = cover_images.title_cover(self.tree, "甲书")
            self.tree.insert("", "end", "row", image=shown)
            for code in range(0x4E01, 0x4E01 + 60):   # 60 个不同首字
                cover_images.title_cover(self.tree, chr(code) + "书")
            cache = self.root._zlib_icon_cache
            titles = [key for key in cache if key[0] == "title_cover"]
            self.assertLessEqual(len(titles), 21, "缓存不再随首字无限增长")
            self.assertIn(str(shown), self.root.tk.call("image", "names"), "列表正在显示的封面不被释放")
            self.assertIs(cover_images.title_cover(self.tree, "甲书"), shown, "仍在缓存里，复用同一张图")
            images = len(self.root.tk.call("image", "names"))
            self.assertLess(images, 40, "被释放的图片在 Tk 里也删除了")


if __name__ == "__main__":
    unittest.main()
