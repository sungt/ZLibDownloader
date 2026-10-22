# -*- coding: utf-8 -*-
"""复制 / 剪切文件到系统剪贴板：CF_HDROP 数据格式、Win32 调用顺序，以及各列表的右键菜单与快捷键。"""

from __future__ import annotations

import os
import struct
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.zlib import test_ui_feedback as feedback
from zlib_dl import file_clipboard
from zlib_dl.file_clipboard import CF_HDROP, build_drop_effect, build_hdrop, set_files


class FakeClipboard:
    def __init__(self, *, busy=0, fail_set=False):
        self.busy, self.fail_set = busy, fail_set
        self.calls, self.data = [], {}

    def open(self, hwnd=0):
        self.calls.append("open")
        self.hwnd = hwnd
        if self.busy:
            self.busy -= 1
            return False
        return True

    def empty(self):
        self.calls.append("empty")
        self.data.clear()
        return True

    def close(self):
        self.calls.append("close")

    def register_format(self, name):
        self.calls.append("register:" + name)
        return 49999

    def set_data(self, fmt, data):
        self.calls.append("set:%d" % fmt)
        if self.fail_set:
            return False
        self.data[fmt] = data
        return True


def parse_hdrop(data: bytes):
    offset, _x, _y, _nc, wide = struct.unpack("<IiiII", data[:20])
    text = data[offset:].decode("utf-16-le" if wide else "mbcs")
    return [part for part in text.split("\0") if part], text.endswith("\0\0")


class FileClipboardCoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.paths = []
        for name in ("万历十五年.epub", "士变 近代中国.pdf"):
            path = os.path.join(self._tmp.name, name)
            Path(path).write_bytes(b"x")
            self.paths.append(path)

    def test_hdrop_layout_is_dropfiles_plus_wide_double_null_list(self):
        data = build_hdrop(self.paths)
        files, terminated = parse_hdrop(data)
        self.assertEqual(files, self.paths)
        self.assertTrue(terminated, "列表以两个 \\0 结尾")
        self.assertEqual(struct.unpack("<I", build_drop_effect(False))[0], 1)
        self.assertEqual(struct.unpack("<I", build_drop_effect(True))[0], 2)

    def test_copy_and_cut_write_hdrop_and_drop_effect(self):
        for cut, effect in ((False, 1), (True, 2)):
            api = FakeClipboard()
            ok, message = set_files(self.paths + [self.paths[0], os.path.join(self._tmp.name, "没有.epub"), ""],
                                    cut=cut, api=api)
            self.assertTrue(ok)
            self.assertIn("已%s 2 个文件" % ("剪切" if cut else "复制"), message)
            self.assertEqual(parse_hdrop(api.data[CF_HDROP])[0], self.paths, "去重并跳过不存在的文件")
            self.assertEqual(struct.unpack("<I", api.data[49999])[0], effect)
            self.assertEqual(api.calls[:2], ["open", "empty"])
            self.assertEqual(api.calls[-1], "close")

    def test_busy_clipboard_is_retried_then_reported(self):
        with mock.patch.object(file_clipboard.time, "sleep"):
            api = FakeClipboard(busy=3)
            self.assertTrue(set_files(self.paths, api=api)[0])
            api = FakeClipboard(busy=99)
            ok, message = set_files(self.paths, api=api)
        self.assertFalse(ok)
        self.assertIn("占用", message)
        self.assertNotIn("empty", api.calls)

    def test_failures_and_no_files(self):
        api = FakeClipboard(fail_set=True)
        ok, message = set_files(self.paths, api=api)
        self.assertFalse(ok)
        self.assertEqual(api.calls[-1], "close", "失败也要关闭剪贴板")
        ok, message = set_files([os.path.join(self._tmp.name, "没有.epub")], api=FakeClipboard())
        self.assertFalse(ok)
        self.assertIn("没有本地文件", message)
        with mock.patch.object(file_clipboard, "IS_WINDOWS", False):
            ok, message = set_files(self.paths)
        self.assertFalse(ok)
        self.assertIn("Windows", message)


@unittest.skipUnless(feedback.gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class FileClipboardGuiTest(unittest.TestCase):
    _base = feedback.FeedbackGuiTest
    setUp = _base.setUp
    tearDown = _base.tearDown
    _pump = _base._pump
    _wait_until = _base._wait_until
    show = _base.show
    menu = _base.menu
    labels = _base.labels
    invoke = _base.invoke
    task = _base.task

    def test_queue_multi_select_copy_and_cut_files(self):
        self.ctx.downloads.stop(timeout=1)
        tasks = [self.task(number, completed=True) for number in (1, 2, 3)]
        self.task(4)   # 没有文件的任务
        self.show("queue")
        table = self.app.queue_table
        self.assertTrue(self._wait_until(lambda: len(table.tree.get_children()) == 4, 4))
        rows = ["task-" + task.id for task in tasks[:2]]
        table.tree.selection_set(rows)
        menu = self.menu(table, rows[0])
        labels = self.labels(menu)
        self.assertIn("复制文件（2 个）", labels)
        self.assertIn("剪切文件（2 个）", labels)
        index = next(i for i in range(menu.index("end") + 1)
                     if menu.type(i) == "command" and menu.entrycget(i, "label") == "复制文件（2 个）")
        self.assertEqual(menu.entrycget(index, "accelerator"), "Ctrl+Shift+C")
        with mock.patch("zlib_dl.file_clipboard.set_files", return_value=(True, "已复制 2 个文件")) as put, \
                mock.patch.object(self.app, "toast") as toast:
            self.invoke(menu, "复制文件（2 个）")
            self.assertEqual(put.call_args.args[0], [task.file_path for task in tasks[:2]])
            self.assertFalse(put.call_args.kwargs["cut"])
            self.assertIn("hwnd", put.call_args.kwargs, "用本程序窗口句柄打开剪贴板")
            self.invoke(self.menu(table, rows[0]), "剪切文件（2 个）")
            self.assertTrue(put.call_args.kwargs["cut"])
            self.assertIn("修复路径", toast.call_args.args[0], "剪切时提醒书库记录会变成文件缺失")
            # 快捷键：Ctrl+X 剪切、Ctrl+Shift+C 复制
            table.tree.selection_set(["task-" + tasks[2].id])
            table.tree.focus_force()
            self._pump(.05)
            self.assertEqual(self.app._clipboard_rows(table, lambda: {
                "task-" + t.id: self.app._book_from_record(t) for t in self.ctx.downloads.queue.all()}, cut=True), "break")
            self.assertEqual(put.call_args.args[0], [tasks[2].file_path])
            self.assertTrue(put.call_args.kwargs["cut"])
        planned = next(row for row in table.tree.get_children() if row not in rows and row != "task-" + tasks[2].id)
        table.tree.selection_set([planned])
        menu = self.menu(table, planned)
        index = self.labels(menu).index("复制文件")
        command_indexes = [i for i in range(menu.index("end") + 1) if menu.type(i) == "command"]
        self.assertEqual(menu.entrycget(command_indexes[index], "state"), "disabled", "没有本地文件时不可点")

    def test_key_bindings_reach_handler(self):
        self.show("queue")
        table = self.app.queue_table
        for sequence in ("<Control-Shift-KeyPress-C>", "<Control-x>"):
            self.assertTrue(table.tree.bind(sequence), sequence)
        self.assertTrue(self.app.library_table.tree.bind("<Control-x>"))
        self.assertTrue(self.app.history_table.tree.bind("<Control-x>"))


if __name__ == "__main__":
    unittest.main()
