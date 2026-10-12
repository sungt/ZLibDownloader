# -*- coding: utf-8 -*-
"""通知中心：环形缓冲、未读计数、筛选、跳转，以及下载事件自动写入。

通知只在内存里，重启即清；下载 worker 在后台线程写，界面在主线程读。
"""

from __future__ import annotations

import threading
import time
import unittest

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Book, TaskStatus
from zlib_dl.notices import NotificationCenter


class NotificationCenterTest(unittest.TestCase):
    def test_add_and_order_is_newest_first(self):
        center = NotificationCenter()
        center.add("info", "第一条")
        center.add("info", "第二条")
        self.assertEqual([item.title for item in center.items()], ["第二条", "第一条"])
        self.assertEqual(center.count(), 2)

    def test_unread_count_and_mark_all_read(self):
        center = NotificationCenter()
        center.add("complete", "甲")
        center.add("failed", "乙")
        self.assertEqual(center.unread(), 2)
        self.assertEqual(center.mark_all_read(), 2)
        self.assertEqual(center.unread(), 0)
        self.assertEqual(center.mark_all_read(), 0, "已读后再标一次不应重复计数")

    def test_read_notice_does_not_raise_unread(self):
        center = NotificationCenter()
        center.add("info", "历史条目", read=True)
        self.assertEqual(center.unread(), 0)
        self.assertEqual(center.count(), 1)

    def test_capacity_drops_oldest(self):
        center = NotificationCenter(capacity=10)
        for index in range(25):
            center.add("info", "第 %d 条" % index)
        self.assertEqual(center.count(), 10)
        self.assertEqual(center.items()[0].title, "第 24 条")
        self.assertEqual(center.items()[-1].title, "第 15 条")

    def test_filter_by_kind(self):
        center = NotificationCenter()
        center.complete("完成的书")
        center.failed("失败的书")
        self.assertEqual([item.title for item in center.items(kind="complete")], ["完成的书"])
        self.assertEqual([item.title for item in center.items(kind="failed")], ["失败的书"])
        self.assertEqual(center.items(kind="quota"), [])

    def test_kind_helpers_set_target_page(self):
        center = NotificationCenter()
        self.assertEqual(center.complete("书").page, "history")
        self.assertEqual(center.failed("书").page, "queue")
        self.assertEqual(center.quota("账户").page, "accounts")
        self.assertEqual(center.newbooks("新书").page, "newbooks")
        self.assertEqual(center.complete("书").kind_label, "完成")

    def test_unknown_kind_falls_back_to_info(self):
        center = NotificationCenter()
        notice = center.add("没有这个类型", "标题")
        self.assertEqual(notice.kind, "info")
        self.assertEqual(notice.kind_label, "提示")

    def test_empty_title_gets_placeholder(self):
        center = NotificationCenter()
        self.assertEqual(center.add("info", "   ").title, "（无标题）")

    def test_clear_returns_count_and_resets_unread(self):
        center = NotificationCenter()
        center.add("info", "甲")
        center.add("info", "乙")
        self.assertEqual(center.clear(), 2)
        self.assertEqual((center.count(), center.unread()), (0, 0))
        self.assertEqual(center.clear(), 0)

    def test_change_callback_fires_and_swallows_errors(self):
        calls = []
        center = NotificationCenter(on_change=lambda: calls.append(1))
        center.add("info", "甲")
        self.assertEqual(len(calls), 1)
        broken = NotificationCenter(on_change=lambda: (_ for _ in ()).throw(RuntimeError("界面炸了")))
        broken.add("info", "乙")   # 不应把异常抛给调用方（下载线程）

    def test_thread_safety_under_concurrent_writes(self):
        center = NotificationCenter(capacity=500)
        threads = [threading.Thread(target=lambda n=n: [center.add("info", "线程 %d" % n) for _ in range(50)])
                   for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(center.count(), 400)
        self.assertEqual(center.unread(), 400)

    def test_time_text_is_readable(self):
        center = NotificationCenter()
        notice = center.add("info", "甲")
        self.assertRegex(notice.time_text(), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class NotificationCenterGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows

    def show(self, page="notices"):
        self.app.show_page(page)
        self.root.deiconify()
        self._pump(0.15)

    def test_page_lists_notices_and_filter_works(self):
        self.ctx.notices.complete("完成的书")
        self.ctx.notices.failed("失败的书")
        self.show()
        table = self.app.notices_table
        self.assertEqual(len(table.tree.get_children()), 2)
        rows = table.tree.get_children()
        self.assertEqual(table.tree.set(rows[0], "kind"), "失败", "最新一条排在最前")
        self.app.notices_filter.set("完成")
        self.app.refresh_notices()
        self._pump(0.05)
        self.assertEqual(len(table.tree.get_children()), 1)
        self.assertEqual(table.tree.set(table.tree.get_children()[0], "title"), "完成的书")

    def test_opening_page_does_not_clear_unread_but_mark_button_does(self):
        self.ctx.notices.complete("完成的书")
        self.show()
        self.assertEqual(self.ctx.notices.unread(), 1)
        self.app.notices_mark_read()
        self._pump(0.05)
        self.assertEqual(self.ctx.notices.unread(), 0)

    def test_clear_asks_before_wiping(self):
        from unittest import mock
        self.ctx.notices.add("info", "甲")
        self.show()
        with mock.patch("tkinter.messagebox.askyesno", return_value=False) as confirm:
            self.app.notices_clear()
        self.assertEqual(self.ctx.notices.count(), 1, "拒绝后不应清空")
        confirm.assert_called_once()
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            self.app.notices_clear()
        self.assertEqual(self.ctx.notices.count(), 0)

    def test_double_click_jumps_to_the_related_page(self):
        self.ctx.notices.complete("完成的书")
        self.show()
        table = self.app.notices_table
        row = table.tree.get_children()[0]
        table.tree.selection_set(row)
        self.app.notices_open()
        self._pump(0.1)
        self.assertEqual(self.app.current_page, "history")
        self.assertEqual(self.ctx.notices.unread(), 0, "打开过的通知应记为已读")

    def test_double_click_failed_notice_selects_queue_row(self):
        book = Book(id="7", hash="h7", title="失败的书", extension="epub")
        task = self.ctx.downloads.prepare_task(book)
        task.status = TaskStatus.FAILED.value
        task.error = "连接被重置"
        self.ctx.downloads.queue.add(task)
        self.ctx.notices.failed("失败的书", task.error, task_id=task.id)
        self.show()
        table = self.app.notices_table
        row = table.tree.get_children()[0]
        table.tree.selection_set(row)
        self.app.notices_open()
        self._pump(0.2)
        self.assertEqual(self.app.current_page, "queue")
        iid = self.app._task_rows.get(task.id)
        self.assertIsNotNone(iid)
        self.assertIn(iid, self.app.queue_table.tree.selection(), "应选中队列里对应的任务行")

    def test_badge_shows_unread_and_disappears_after_read(self):
        self.ctx.notices.add("info", "甲")
        self.root.deiconify()
        self.app.show_page("notices")
        self._pump(0.15)
        self.app._update_notice_badge()
        self._pump(0.05)
        self.assertTrue(self.app.notice_badge.winfo_manager(), "有未读时角标应显示")
        self.assertEqual(self.app.notice_badge.cget("text"), "1")
        self.ctx.notices.mark_all_read()
        self.app._update_notice_badge()
        self._pump(0.05)
        self.assertFalse(self.app.notice_badge.winfo_manager(), "全部已读后角标应消失")

    def test_completed_download_writes_a_notice(self):
        book = Book(id="8", hash="h8", title="完成的书", extension="epub")
        task = self.ctx.downloads.prepare_task(book)
        task.status = TaskStatus.COMPLETED.value
        task.account_name = "主账号"
        with __import__("unittest").mock.patch.object(self.app, "_system_notify"):
            self.app._notify_download_complete(task)
        notices = self.ctx.notices.items(kind="complete")
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].title, "完成的书")
        self.assertEqual(notices[0].task_id, task.id)
        self.assertIn("主账号", notices[0].detail)

    def test_failed_download_writes_a_notice_with_retry_count(self):
        book = Book(id="9", hash="h9", title="失败的书", extension="epub")
        task = self.ctx.downloads.prepare_task(book)
        task.status = TaskStatus.FAILED.value
        task.error = "HTTP 522"
        task.retries = 3
        self.app._record_failure_notice(task)
        notices = self.ctx.notices.items(kind="failed")
        self.assertEqual(len(notices), 1)
        self.assertIn("HTTP 522", notices[0].detail)
        self.assertIn("3", notices[0].detail)

    def test_quota_notice_only_fires_once_until_recovered(self):
        account = self.ctx.accounts.add_account(name="甲")
        self.app._record_quota_notice({account.record.id: "额度已用完"})
        self.app._record_quota_notice({account.record.id: "额度已用完"})
        self.assertEqual(len(self.ctx.notices.items(kind="quota")), 1, "额度未恢复前不重复提醒")
        account.record.downloads_remaining = 5
        self.app._record_quota_notice({account.record.id: "剩余 5"})
        account.record.downloads_remaining = 0
        self.app._record_quota_notice({account.record.id: "额度已用完"})
        self.assertEqual(len(self.ctx.notices.items(kind="quota")), 2, "恢复后再耗尽应重新提醒")


if __name__ == "__main__":
    unittest.main()
