# -*- coding: utf-8 -*-
"""v1.29 Tk 对象只在主线程释放：后台线程放手的 StringVar / PhotoImage / Font 交回主线程析构。"""

from __future__ import annotations

import gc
import threading
import tkinter as tk
import tkinter.font
import unittest

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.gui import tk_threadsafe


def release_in_worker(holder: list) -> list:
    """在后台线程里丢掉 holder 中最后一个引用，并记录那一刻析构是否在后台线程执行。"""
    seen = []

    def run():
        seen.append(threading.current_thread().name)
        holder.clear()
        gc.collect()
    thread = threading.Thread(target=run, name="zlib-test-worker")
    thread.start()
    thread.join(5)
    return seen


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class TkThreadSafeTest(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        tk_threadsafe.install()

    def tearDown(self):
        tk_threadsafe.drain()
        self.root.destroy()

    def var_exists(self, name):
        return self.root.getboolean(self.root.tk.call("info", "exists", name))

    def test_variable_with_trace_released_in_worker_is_unset_on_main_thread(self):
        var = tk.StringVar(master=self.root, value="x")
        var.trace_add("write", lambda *args: None)
        name, command = str(var), var._tclCommands[0]
        holder = [var]
        del var
        before = tk_threadsafe.deferred_total()
        release_in_worker(holder)
        self.assertEqual(tk_threadsafe.deferred_total(), before + 1, "后台线程里的析构被推迟")
        self.assertTrue(self.var_exists(name), "Tcl 变量还在：没有在后台线程里调用 Tcl")
        self.assertIn(command, self.root.tk.call("info", "commands", command))
        self.assertEqual(tk_threadsafe.drain(), 1)
        self.assertFalse(self.var_exists(name), "主线程释放后 Tcl 变量被删除")
        self.assertEqual(self.root.tk.call("info", "commands", command), "", "trace 回调命令也被删除")

    def test_photo_and_font_released_in_worker(self):
        photo = tk.PhotoImage(master=self.root, width=4, height=4)
        font = tkinter.font.Font(root=self.root, family="TkDefaultFont", size=9)
        image_name, font_name = str(photo), font.name
        holder = [photo, font]
        del photo, font
        release_in_worker(holder)
        self.assertIn(image_name, self.root.tk.call("image", "names"))
        self.assertIn(font_name, self.root.tk.call("font", "names"))
        self.assertEqual(tk_threadsafe.drain(), 2)
        self.assertNotIn(image_name, self.root.tk.call("image", "names"))
        self.assertNotIn(font_name, self.root.tk.call("font", "names"))

    def test_pil_photo_released_in_worker(self):
        try:
            from PIL import Image, ImageTk
        except ImportError:
            self.skipTest("没有 Pillow")
        photo = ImageTk.PhotoImage(Image.new("RGB", (4, 4)), master=self.root)
        name = str(photo)
        holder = [photo]
        del photo
        release_in_worker(holder)
        self.assertIn(name, self.root.tk.call("image", "names"))
        tk_threadsafe.drain()
        self.assertNotIn(name, self.root.tk.call("image", "names"))

    def test_main_thread_release_is_immediate(self):
        var = tk.StringVar(master=self.root, value="x")
        name = str(var)
        del var
        gc.collect()
        self.assertFalse(self.var_exists(name))
        self.assertEqual(tk_threadsafe.pending(), 0)

    def test_drain_off_main_thread_does_nothing_and_install_is_idempotent(self):
        result = []
        thread = threading.Thread(target=lambda: result.append(tk_threadsafe.drain()))
        thread.start()
        thread.join(5)
        self.assertEqual(result, [0])
        self.assertFalse(tk_threadsafe.install(), "重复安装无副作用")
        self.assertTrue(getattr(tk.Variable.__del__, "_zlib_threadsafe", False))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class AppDrainTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def test_event_pump_releases_objects_from_run_async_closures(self):
        """run_async 的工作函数闭包持有一个 StringVar，后台线程结束后由事件泵在主线程释放。"""
        names = []

        def start():
            var = tk.StringVar(master=self.root, value="闭包里的变量")
            names.append(str(var))

            def work():
                return len(var.get.__name__)   # 只引用，不在后台读写 Tk
            self.app.run_async(work, name="测试")
        start()
        self.assertTrue(self._wait_until(lambda: not self.root.getboolean(
            self.root.tk.call("info", "exists", names[0])), 4), "事件泵在主线程释放了变量")
        self.assertEqual(tk_threadsafe.pending(), 0)


if __name__ == "__main__":
    unittest.main()
