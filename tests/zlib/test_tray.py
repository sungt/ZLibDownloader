# -*- coding: utf-8 -*-
"""系统托盘：线程与命令流转、气泡文案、非 Windows 降级与真实 Windows 冒烟。"""
from __future__ import annotations

import os
import threading
import time
import unittest
from unittest import mock

from zlib_dl.gui import tray


class _FakeBackend:
    """模拟 _Win32Tray：挂上图标、循环处理命令，收到 quit 结束。"""

    def __init__(self, owner):
        self.owner = owner
        self.commands = []
        self.started = threading.Event()
        self.finished = threading.Event()

    def run(self):
        owner = self.owner
        owner.available = True
        owner._ready.set()
        self.started.set()
        while True:
            command = owner._commands.get(timeout=2.0)
            self.commands.append(command)
            if command[0] == "quit":
                break
        self.finished.set()


class TrayIconTest(unittest.TestCase):
    def _started(self):
        backend = {}

        def factory(owner):
            backend["value"] = _FakeBackend(owner)
            return backend["value"]

        icon = tray.TrayIcon(tooltip="测试托盘", backend_factory=factory)
        self.addCleanup(icon.stop)
        with mock.patch.object(tray, "_is_windows", return_value=True):
            self.assertTrue(icon.start())
        self.assertTrue(icon.available)
        self.assertTrue(backend["value"].started.wait(1.0))
        return icon, backend["value"]

    def test_start_sends_events_and_commands(self):
        icon, backend = self._started()
        icon.events.put("show")
        icon.events.put("menu")
        self.assertEqual(icon.poll(), ["show", "menu"])
        icon.notify("标题", "内容")
        icon.set_tooltip("新提示")
        icon.set_tooltip("新提示")   # 相同提示不重复下发
        deadline = time.time() + 2.0
        while time.time() < deadline and len(backend.commands) < 2:
            time.sleep(0.01)
        self.assertEqual(backend.commands[0][0], "notify")
        self.assertEqual(backend.commands[0][1:3], ("标题", "内容"))
        self.assertEqual(backend.commands[1], ("tooltip", "新提示"))
        self.assertEqual([c[0] for c in backend.commands].count("tooltip"), 1)

    def test_stop_removes_icon_and_joins_thread(self):
        icon, backend = self._started()
        icon.stop()
        self.assertTrue(backend.finished.wait(2.0))
        self.assertFalse(icon.available)
        self.assertEqual(backend.commands[-1], ("quit",))
        icon.stop()   # 重复调用安全
        self.assertFalse(icon.start(), "停止后不再启动")

    def test_non_windows_is_noop(self):
        icon = tray.TrayIcon(tooltip="测试")
        with mock.patch.object(tray, "_is_windows", return_value=False):
            self.assertFalse(icon.start())
            icon.notify("标题", "内容")
            icon.set_tooltip("提示")
            icon.stop()
        self.assertFalse(icon.available)
        self.assertEqual(icon.poll(), [])

    def test_play_notice_sound_degrades_on_non_windows(self):
        with mock.patch.object(tray, "_is_windows", return_value=False):
            self.assertFalse(tray.play_notice_sound())


class NewbookNoticeTest(unittest.TestCase):
    def test_lists_titles_and_truncates(self):
        title, body = tray.newbook_notice(5, ["甲", "乙", "丙", "丁"])
        self.assertIn("5", title)
        self.assertEqual(body, "甲、乙、丙 等")
        title, body = tray.newbook_notice(1, ["唯一"])
        self.assertEqual(body, "唯一")
        _, body = tray.newbook_notice(2, [])
        self.assertIn("打开", body)
        _, body = tray.newbook_notice(1, ["长" * 1000])
        self.assertLessEqual(len(body), 255)


@unittest.skipUnless(os.name == "nt", "需要 Windows 通知区域")
class RealTraySmokeTest(unittest.TestCase):
    """真实 Shell_NotifyIcon 冒烟：验证结构体与消息循环可用；没有 Explorer 时跳过。"""

    def test_real_icon_adds_balloon_and_removes(self):
        icon = tray.TrayIcon(tooltip="ZLibraryDownloader 测试")
        if not icon.start():
            self.skipTest("当前会话没有可用的通知区域（Explorer）")
        try:
            self.assertTrue(icon.available)
            icon.notify("测试标题", "测试内容")
            icon.set_tooltip("ZLibraryDownloader 测试 · 1 项")
            time.sleep(0.3)
            icon.events.put("show")
            self.assertEqual(icon.poll(), ["show"])
        finally:
            icon.stop()
        self.assertFalse(icon.available)


if __name__ == "__main__":
    unittest.main()
