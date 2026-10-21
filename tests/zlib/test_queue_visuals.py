# -*- coding: utf-8 -*-
"""队列与下载可视化：底部“当前下载”迷你条、失败原因筛选、失败行右键动作、拖拽排序。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest import mock

from zlib_dl.models import DownloadTask, TaskStatus
from tests.zlib import test_gui_smoke as gui_fixture


def make_task(number: int, **kwargs) -> DownloadTask:
    data = {"id": "t%d" % number, "book_id": str(number), "book_hash": "h%d" % number,
            "title": "任务 %d" % number, "author": "作者", "extension": "epub",
            "status": TaskStatus.WAITING.value}
    data.update(kwargs)
    return DownloadTask(**data)


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class QueueVisualsGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.app.show_page(page)
        self.root.geometry("1280x820")
        self.root.deiconify()
        self._pump(.12)

    def labels(self, menu):
        return [menu.entrycget(i, "label") for i in range(menu.index("end") + 1) if menu.type(i) == "command"]

    def titles(self, table):
        return [table.tree.set(row, "title") for row in table.tree.get_children()]

    # —— “当前下载”迷你条 ——

    def test_statusbar_current_download_mini_bar_shows_and_hides(self):
        task = make_task(1, title="正在下载的长书名" * 3, status=TaskStatus.DOWNLOADING.value,
                         downloaded=512 * 1024, total=2 * 1024 * 1024, speed=128 * 1024)
        self.ctx.downloads.queue.add(task)
        self.show("home")
        self.app.statusbar.update(self.ctx.stats())
        self.assertTrue(self.app.statusbar.mini.winfo_manager(), "下载中应显示迷你条")
        self.assertIn("当前下载", self.app.statusbar.mini_title.get())
        self.assertIn("正在下载的长书名", self.app.statusbar.mini_title.get())
        self.assertIn("25%", self.app.statusbar.mini_meta.get())
        self.assertIn("128 KB/s", self.app.statusbar.mini_meta.get())   # v1.28：状态栏里用短格式
        self.assertAlmostEqual(self.app.statusbar.mini_bar.cget("value"), 25.0, places=1)
        self.assertIn("current", self.ctx.stats())
        # 点击迷你条跳到队列页（所有页面可见）
        self.app.statusbar.mini_meta_label.event_generate("<Button-1>")
        self._pump(.05)
        self.assertEqual(self.app.current_page, "queue")
        # 下载结束或没有正在下载的任务时完全收起
        self.ctx.downloads.queue.update("t1", status=TaskStatus.COMPLETED.value, speed=0.0)
        self.app.statusbar.update(self.ctx.stats())
        self.assertFalse(self.app.statusbar.mini.winfo_manager(), "空闲时不占位")
        self.assertIsNone(self.ctx.stats()["current"])

    # —— 失败原因筛选 ——

    def test_status_filter_by_failure_kind(self):
        for i, kind in enumerate(("network", "quota", "local"), 1):
            self.ctx.downloads.queue.add(make_task(i, status=TaskStatus.FAILED.value,
                                                   error="失败 %s" % kind, error_kind=kind))
        self.show("queue")
        self._wait_rows(self.app.queue_table, 3)
        values = list(self.app.queue_status_combo.cget("values"))
        for label in ("网络", "登录", "额度", "域名", "解析", "本地"):
            self.assertIn(label, values)
        self.app.queue_status_filter.set("网络")
        self.app._queue_filter_changed()
        self._wait_rows(self.app.queue_table, 1)
        self.assertEqual(self.titles(self.app.queue_table), ["任务 1"])
        self.assertEqual(self.ctx.settings.queue_status_filter, "网络", "筛选项按页持久化")
        self.app.queue_status_filter.set("全部")
        self.app._queue_filter_changed()
        self._wait_rows(self.app.queue_table, 3)

    # —— 失败行右键动作 ——

    def test_failed_task_menu_has_retry_relogin_domain_and_copy(self):
        task = make_task(1, status=TaskStatus.FAILED.value, error="域名不可用", error_kind="domain",
                         account_id="acc-x")
        self.ctx.downloads.queue.add(task)
        self.show("queue")
        self._wait_rows(self.app.queue_table, 1)
        table = self.app.queue_table
        iid = table.tree.get_children()[0]
        stub = SimpleNamespace(display_name="主账号")
        with mock.patch.object(self.ctx.accounts, "get", side_effect=lambda aid: stub if aid == "acc-x" else None):
            x, y, width, height = table.tree.bbox(iid, "title")
            with mock.patch("tkinter.Menu.tk_popup"):
                table.tree.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
            self._pump(.05)
            menu = table.book_menu
            labels = self.labels(menu)
            for label in ("重试所指失败任务", "重新登录所选任务账户…", "检测域名", "复制错误信息"):
                self.assertIn(label, labels)
            index = menu.index("重新登录所选任务账户…")
            self.assertEqual(menu.entrycget(index, "state"), "normal")
            with mock.patch.object(self.app, "relogin_account") as relogin:
                menu.invoke(index)
                relogin.assert_called_once_with("acc-x")
            with mock.patch.object(self.app, "check_domains_dialog") as detect:
                menu.invoke(menu.index("检测域名"))
                detect.assert_called_once()
            menu.invoke(menu.index("复制错误信息"))
            self._pump(.05)
            self.assertIn("域名不可用", self.root.clipboard_get())

    # —— 拖拽排序 ——

    def test_drag_reorders_paused_tasks_like_up_down(self):
        for i in range(1, 4):
            self.ctx.downloads.queue.add(make_task(i, status=TaskStatus.PAUSED.value, pause_reason="manual"))
        self.show("queue")
        table = self.app.queue_table
        self._wait_rows(table, 3)
        self.assertEqual(self.titles(table), ["任务 1", "任务 2", "任务 3"])

        def center(row):
            x, y, width, height = table.tree.bbox(row, "title")
            return x + width // 2, y + height // 2

        rows = table.tree.get_children()
        x3, y3 = center(rows[2])
        x1, y1 = center(rows[0])
        table.tree.event_generate("<ButtonPress-1>", x=x3, y=y3)
        table.tree.event_generate("<B1-Motion>", x=x1, y=y1, state=256)
        table.tree.event_generate("<ButtonRelease-1>", x=x1, y=y1)
        self._pump(.1)
        self.assertTrue(self._wait_until(lambda: self.titles(table) == ["任务 3", "任务 1", "任务 2"]),
                        "拖到第一行之前应排到最前，实际 %s" % self.titles(table))
        self.assertEqual(self.ctx.downloads.movable_ids(), ["t3", "t1", "t2"])
        self.assertIn("已调整 1 个任务的顺序", self.app._toast.text())

    def test_running_and_finished_rows_cannot_be_dragged(self):
        self.ctx.downloads.queue.add(make_task(1, status=TaskStatus.COMPLETED.value))
        self.ctx.downloads.queue.add(make_task(2, status=TaskStatus.DOWNLOADING.value, downloaded=1, total=2))
        self.ctx.downloads.queue.add(make_task(3, status=TaskStatus.PAUSED.value, pause_reason="manual"))
        self.show("queue")
        table = self.app.queue_table
        self._wait_rows(table, 3)
        self.assertEqual(self.ctx.downloads.movable_ids(), ["t3"])
        rows = table.tree.get_children()
        for row in rows[:2]:   # 已完成 / 下载中：按住拖动不应改顺序
            x, y, width, height = table.tree.bbox(row, "title")
            table.tree.event_generate("<ButtonPress-1>", x=x + width // 2, y=y + height // 2)
            table.tree.event_generate("<B1-Motion>", x=x + width // 2, y=height, state=256)
            table.tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=height)
            self._pump(.05)
        self.assertEqual(self.ctx.downloads.movable_ids(), ["t3"])


if __name__ == "__main__":
    unittest.main()
