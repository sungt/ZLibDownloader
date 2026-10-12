# -*- coding: utf-8 -*-
"""任务栏下载进度：后端失败/非 Windows 时静默降级，进度与状态按预期下发。"""
from __future__ import annotations

import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui
from zlib_dl.gui import taskbar
from zlib_dl.models import DownloadTask, TaskStatus


class FakeBackend:
    def __init__(self):
        self.calls = []

    def set_value(self, hwnd, completed, total):
        self.calls.append(("value", completed, total))

    def set_state(self, hwnd, state):
        self.calls.append(("state", state))

    def release(self):
        self.calls.append(("release",))


class TaskbarProgressTest(unittest.TestCase):
    def test_failed_backend_is_silent(self):
        with mock.patch.object(taskbar, "_create_backend", return_value=None), \
                mock.patch.object(taskbar, "_root_hwnd", return_value=123):
            bar = taskbar.TaskbarProgress(window=None)
            bar.set(1, 2, "normal")
            bar.clear()
            bar.close()
            self.assertTrue(bar._failed)

    def test_progress_and_state_are_sent_and_deduplicated(self):
        backend = FakeBackend()
        with mock.patch.object(taskbar, "_create_backend", return_value=backend), \
                mock.patch.object(taskbar, "_root_hwnd", return_value=123):
            bar = taskbar.TaskbarProgress(window=None)
            bar.set(50, 100, "normal")
            self.assertEqual(backend.calls, [("state", taskbar.TBPFLAG_NORMAL), ("value", 50, 100)])
            bar.set(50, 100, "normal")
            self.assertEqual(len(backend.calls), 2, "相同进度不应重复调用系统接口")
            bar.set(0, 0, "indeterminate")
            self.assertEqual(backend.calls[-1], ("state", taskbar.TBPFLAG_INDETERMINATE))
            bar.clear()
            self.assertEqual(backend.calls[-1], ("state", taskbar.TBPFLAG_NOPROGRESS))
            bar.close()
            self.assertEqual(backend.calls[-1], ("release",))

    def test_backend_exception_disables_future_calls(self):
        backend = mock.Mock()
        backend.set_state.side_effect = OSError("窗口已关闭")
        with mock.patch.object(taskbar, "_create_backend", return_value=backend), \
                mock.patch.object(taskbar, "_root_hwnd", return_value=123):
            bar = taskbar.TaskbarProgress(window=None)
            bar.set(1, 2, "normal")
            bar.set(2, 2, "normal")
        self.assertEqual(backend.set_state.call_count, 1)


@unittest.skipUnless(gui.HAVE_TK, "需要 Tk")
class TaskbarAppTest(unittest.TestCase):
    setUp = gui.GuiSmokeTest.setUp
    tearDown = gui.GuiSmokeTest.tearDown

    def test_queue_progress_maps_to_taskbar_and_clears_when_idle(self):
        bar = self.app.taskbar = mock.Mock()
        task = DownloadTask(id="t1", status=TaskStatus.DOWNLOADING.value, downloaded=30, total=100)
        self.ctx.downloads.queue.add(task)
        self.app._update_taskbar({"downloading": 1})
        bar.set.assert_called_with(30, 100, "normal")
        self.ctx.downloads.queue.update("t1", status=TaskStatus.PAUSED.value)
        self.app._update_taskbar({"downloading": 0})
        bar.set.assert_called_with(30, 100, "paused")
        self.ctx.downloads.queue.remove("t1")
        self.app._update_taskbar({"downloading": 0})
        bar.clear.assert_called_with()

    def test_downloading_without_known_total_is_indeterminate(self):
        bar = self.app.taskbar = mock.Mock()
        self.ctx.downloads.queue.add(DownloadTask(id="t2", status=TaskStatus.DOWNLOADING.value, total=0))
        self.app._update_taskbar({"downloading": 1})
        bar.set.assert_called_with(0, 0, "indeterminate")


if __name__ == "__main__":
    unittest.main()
