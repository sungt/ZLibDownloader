# -*- coding: utf-8 -*-
"""托盘界面集成：最小化/关闭收进托盘、菜单事件、新书与下载完成的托盘提示。"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui
from zlib_dl.models import Book, DownloadTask, SearchPage


@unittest.skipUnless(gui.HAVE_TK, "需要 Tk")
class TrayUiTest(unittest.TestCase):
    setUp = gui.GuiSmokeTest.setUp
    tearDown = gui.GuiSmokeTest.tearDown

    def _pump(self, seconds=0.2):
        gui.GuiSmokeTest._pump(self, seconds)

    def _wait_for(self, check, timeout=3.0):
        import time
        end = time.time() + timeout
        while time.time() < end:
            if check():
                return True
            self._pump(0.05)
        return check()

    def test_iconify_hides_to_tray_and_restores(self):
        self.root.deiconify()
        self._pump(0.2)
        self.root.iconify()
        hidden = self._wait_for(lambda: self.root.state() == "withdrawn")
        if not hidden and os.name != "nt" and self.root.state() != "iconic":
            # 无窗口管理器的虚拟显示（xvfb）不会真正最小化，也就收不到 <Unmap>
            self.skipTest("当前显示环境没有窗口管理器，无法模拟最小化")
        self.assertTrue(hidden, "最小化应收进托盘")
        self.assertFalse(self.app._closing)
        self.assertTrue(self.app.tray.notifications, "首次收进托盘应有气泡说明")
        self.app.restore_from_tray()
        self._pump(0.2)
        self.assertNotEqual(self.root.state(), "withdrawn")

    def test_hide_to_tray_tip_only_once_and_restores_zoomed(self):
        self.root.deiconify()
        self._pump(0.1)
        self.app._hide_to_tray("最小化")
        self._pump(0.05)
        self.assertEqual(self.root.state(), "withdrawn")
        count = len(self.app.tray.notifications)
        self.app.restore_from_tray()
        self._pump(0.1)
        self.app._hide_to_tray("最小化")
        self._pump(0.05)
        self.assertEqual(len(self.app.tray.notifications), count, "气泡每次程序运行只提示一次")

    def test_tray_show_event_restores_window(self):
        self.app._hide_to_tray("最小化")
        self._pump(0.05)
        self.assertEqual(self.root.state(), "withdrawn")
        self.app._handle_tray_event("show")
        self._pump(0.05)
        self.assertNotEqual(self.root.state(), "withdrawn")
        self.app._hide_to_tray("最小化")
        self._pump(0.05)
        self.app._handle_tray_event("balloon_click")
        self._pump(0.05)
        self.assertNotEqual(self.root.state(), "withdrawn")

    def test_repeated_show_events_restore_once(self):
        """一次单击托盘会连发几条“显示”消息：只恢复一次，置顶/抢焦点放到空闲时再做。"""
        self.app._hide_to_tray("最小化")
        self._pump(0.05)
        self.app.tray.push("show", "show", "show")
        with mock.patch.object(self.app, "restore_from_tray", wraps=self.app.restore_from_tray) as restore:
            self.app._poll_tray()
        self.assertEqual(restore.call_count, 1, "同一批的多条显示消息只恢复一次")
        self.assertIsNotNone(self.app._after_tray_focus, "置顶与抢焦点排到空闲时")
        with mock.patch.object(self.root, "deiconify") as deiconify:
            self.app.restore_from_tray()   # 收尾前再次调用：忽略
        deiconify.assert_not_called()
        self._pump(0.1)
        self.assertIsNone(self.app._after_tray_focus)
        self.assertNotEqual(self.root.state(), "withdrawn")
        self.app._hide_to_tray("最小化")   # 收起会取消尚未执行的抢焦点
        self.app.restore_from_tray()
        self.app._hide_to_tray("最小化")
        self.assertIsNone(self.app._after_tray_focus)
        self._pump(0.05)
        self.assertEqual(self.root.state(), "withdrawn")

    def test_tray_menu_has_show_refresh_and_exit(self):
        with mock.patch("tkinter.Menu.tk_popup") as popup:
            self.app._handle_tray_event("menu")
            popup.assert_called_once()
        menu = self.app._tray_menu
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)
                  if menu.type(i) == "command"]
        self.assertIn("显示主窗口", labels)
        self.assertIn("刷新最近收录", labels)
        self.assertIn("退出程序", labels)

    def test_tray_menu_pause_resume_all(self):
        from zlib_dl.models import Book
        for i in (1, 2):
            item = self.ctx.downloads.prepare_task(Book(id=str(i), hash="h%d" % i, title="书%d" % i, extension="epub"))
            self.ctx.downloads.queue.add(item)
        with mock.patch("tkinter.Menu.tk_popup"):
            self.app._handle_tray_event("menu")
        menu = self.app._tray_menu
        labels = [menu.entrycget(i, "label") for i in range(menu.index("end") + 1)
                  if menu.type(i) == "command"]
        self.assertIn("暂停全部下载", labels)
        self.assertIn("继续全部下载", labels)
        self.app.tray.notifications.clear()
        menu.invoke(menu.index("暂停全部下载"))
        self._pump(0.05)
        # 后台 worker 可能已把任务推进到“等待账户”等条件状态，这里验证全局暂停开关而不是单个任务状态
        self.assertTrue(self.ctx.downloads.queue._paused)
        self.assertIn("已暂停全部下载", [title for title, _ in self.app.tray.notifications])
        menu.invoke(menu.index("继续全部下载"))
        self._pump(0.05)
        self.assertFalse(self.ctx.downloads.queue._paused)
        self.assertIn("已继续全部下载", [title for title, _ in self.app.tray.notifications])

    def test_tray_tooltip_reflects_download_state(self):
        self.app._update_tray_tooltip({"downloading": 2})
        self.assertIn("2", self.app.tray.tooltips[-1])
        self.app._update_tray_tooltip({"downloading": 0})
        self.assertNotIn("正在下载", self.app.tray.tooltips[-1])

    def test_system_notify_prefers_tray_icon(self):
        self.app._system_notify("标题", "内容")
        self.assertEqual(self.app.tray.notifications[-1], ("标题", "内容"))

    def test_newbooks_found_plays_sound_and_shows_balloon(self):
        page = SearchPage(books=[], new_count=3, new_titles=["甲", "乙", "丙"])
        with mock.patch("zlib_dl.gui.app_notify.play_notice_sound", return_value=True) as sound:
            self.app._notify_newbooks_found(page)
        sound.assert_called_once()
        title, text = self.app.tray.notifications[-1]
        self.assertIn("3", title)
        self.assertIn("甲", text)

    def test_newbooks_notification_can_be_disabled(self):
        self.ctx.settings.notify_on_newbooks = False
        with mock.patch("zlib_dl.gui.app_notify.play_notice_sound") as sound:
            self.app._notify_newbooks_found(SearchPage(new_count=1, new_titles=["甲"]))
        sound.assert_not_called()
        self.assertEqual(self.app.tray.notifications, [])

    def test_newbooks_notification_ignores_zero_count(self):
        with mock.patch("zlib_dl.gui.app_notify.play_notice_sound") as sound:
            self.app._notify_newbooks_found(SearchPage(books=[Book(id="1", title="旧书")]))
        sound.assert_not_called()
        self.assertEqual(self.app.tray.notifications, [])

    def test_refresh_newbooks_triggers_notice_for_manual_and_auto(self):
        page = SearchPage(books=[Book(id="1", hash="a", title="新书")], page=1, total_pages=1,
                          new_count=1, new_titles=["新书"])
        self.ctx.newbooks.fetch_today.return_value = page
        with mock.patch.object(self.app, "_notify_newbooks_found") as notice:
            self.app.refresh_newbooks(force=True, source="manual")
            self.assertTrue(self._wait_for(lambda: notice.called), "手动刷新发现新书后应提示")
        with mock.patch.object(self.app, "_notify_newbooks_found") as notice:
            self.app.refresh_newbooks(force=True, source="page")
            self._pump(0.4)
        notice.assert_not_called()

    def test_download_complete_uses_system_notification_setting(self):
        task = DownloadTask(id="t1", book_id="1", title="某书")
        self.ctx.settings.system_notifications = True
        with mock.patch.object(self.app, "_system_notify") as notify:
            self.app._notify_download_complete(task)
        notify.assert_called_once()

    def test_close_to_tray_can_be_forced_out_by_exit(self):
        self.app._force_exit = True
        self.app._on_close()
        self.assertTrue(self.app._closing)
        self.assertTrue(self.app.tray.stopped)


if __name__ == "__main__":
    unittest.main()
