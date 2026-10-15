# -*- coding: utf-8 -*-
"""下载队列 + SQLite 持久化 + 账号切换单测（全部使用假 HTTP）。"""

from __future__ import annotations

import os
import re
import tempfile
import threading
import time
import unittest

from tests.zlib.book_fixtures import EPUB_BYTES
from tests.zlib.fake_http import FakeResponse, FakeSession, json_response
from tests.zlib.test_accounts import StubDomains
from zlib_dl.accounts import AccountManager
from zlib_dl.client import ZLibraryClient
from zlib_dl.db import DatabaseManager
from zlib_dl.errors import EAPIError, NetworkError
from zlib_dl.models import AccountStatus, Book, DownloadTask, Settings, TaskStatus
from zlib_dl.services.download import DownloadManager, DownloadQueue
from zlib_dl.storage import AppPaths

LOGIN_OK = {"success": 1, "user": {"id": 42, "remix_userkey": "KEY", "email": "a@b.c"}}
CDN = "https://cdn.example/book.epub"
BOOK = Book(id="5719912", hash="ceb0ab", title="测试书", author="作者", extension="epub", filesize=len(EPUB_BYTES))


def wait_for(predicate, timeout: float = 10.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class FakeDatabaseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "test.db"))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_download_library_unique_per_format(self):
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="作者",
                                file_path="/books/1.epub", account_id="account_001", account_name="A")
        found = self.db.find_download("1", "a", "epub")
        self.assertIsNotNone(found)
        self.assertEqual(found["file_path"], "/books/1.epub")
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="作者",
                                file_path="/books/1-v2.epub")
        self.assertEqual(self.db.find_download("1", "a", "epub")["file_path"], "/books/1-v2.epub")
        self.assertEqual(self.db.count_downloads(), 1)
        # 同书不同格式算不同版本
        self.db.record_download(book_id="1", book_hash="a", extension="pdf", title="书", author="作者")
        self.assertEqual(self.db.count_downloads(), 2)
        self.assertIsNone(self.db.find_download("999", "zz"))

    def test_history_filters(self):
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="中国现代小说史",
                                author="夏志清", account_id="account_001", account_name="主账号")
        self.db.record_download(book_id="2", book_hash="b", extension="pdf", title="Another Book",
                                author="Someone", account_id="account_002", account_name="备用")
        self.assertEqual(len(self.db.history()), 2)
        self.assertEqual(len(self.db.history(query="小说")), 1)
        self.assertEqual(len(self.db.history(author="夏")), 1)
        self.assertEqual(len(self.db.history(account="备用")), 1)
        self.assertEqual(len(self.db.history(extension="pdf")), 1)
        entry = self.db.history(query="小说")[0]
        self.db.delete_history(entry.id)
        self.assertEqual(len(self.db.history()), 1)

    def test_task_persistence(self):
        task = DownloadTask(id="t1", book_id="1", book_hash="a", title="书", status=TaskStatus.WAITING.value)
        self.db.save_task(task.to_dict())
        loaded = self.db.load_tasks()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["id"], "t1")
        self.db.delete_task("t1")
        self.assertEqual(self.db.load_tasks(), [])

    def test_prune_tasks_keeps_recent(self):
        for index in range(5):
            task = DownloadTask(id="c%d" % index, title="x", status=TaskStatus.COMPLETED.value,
                                updated_at="2026-01-%02d 00:00:00" % (index + 1))
            self.db.save_task(task.to_dict())
        self.db.prune_tasks(keep_completed=2)
        remaining = self.db.load_tasks()
        self.assertEqual(len(remaining), 2)
        self.assertEqual({t["id"] for t in remaining}, {"c3", "c4"})

    def test_prune_tasks_caps_failed_but_keeps_record_pending(self):
        for index in range(5):
            self.db.save_task(DownloadTask(id="f%d" % index, title="x", status=TaskStatus.FAILED.value,
                                           updated_at="2026-02-%02d 00:00:00" % (index + 1)).to_dict())
        self.db.save_task(DownloadTask(id="rp", title="x", status=TaskStatus.RECORD_PENDING.value,
                                       updated_at="2026-01-01 00:00:00").to_dict())
        removed = self.db.prune_tasks(keep_completed=2, keep_failed=2)
        self.assertEqual(removed, 3)
        self.assertEqual({t["id"] for t in self.db.load_tasks()}, {"f3", "f4", "rp"})

    def test_queue_clear_failed_keeps_other_states_and_db_in_sync(self):
        queue = DownloadQueue(db=self.db)
        queue.add(DownloadTask(id="f1", title="a", status=TaskStatus.FAILED.value))
        queue.add(DownloadTask(id="w1", title="b", status=TaskStatus.WAITING.value))
        queue.add(DownloadTask(id="c1", title="c", status=TaskStatus.COMPLETED.value))
        self.assertEqual(queue.clear_failed(), 1)
        self.assertEqual({t.id for t in queue.all()}, {"w1", "c1"})
        self.assertEqual({t["id"] for t in self.db.load_tasks()}, {"w1", "c1"})
        self.assertEqual(queue.clear_failed(), 0)


class QueueStateTest(unittest.TestCase):
    def test_add_update_remove_and_events(self):
        events = []
        queue = DownloadQueue(event_sink=lambda kind, payload: events.append(kind))
        queue.add(DownloadTask(id="t1", title="书"))
        self.assertEqual(queue.get("t1").title, "书")
        queue.update("t1", status=TaskStatus.DOWNLOADING.value)
        self.assertEqual([e for e in events], ["task_added", "task_updated"])
        self.assertTrue(queue.remove("t1"))
        self.assertIsNone(queue.get("t1"))

    def test_pause_and_resume_waiting_tasks(self):
        queue = DownloadQueue()
        queue.add(DownloadTask(id="t1", title="A"))
        queue.add(DownloadTask(id="t2", title="B"))
        queue.pause_all()
        self.assertTrue(queue.is_paused())
        self.assertEqual({t.status for t in queue.all()}, {TaskStatus.PAUSED.value})
        queue.resume_all()
        self.assertFalse(queue.is_paused())
        self.assertEqual({t.status for t in queue.all()}, {TaskStatus.WAITING.value})

    def test_load_marks_downloading_as_paused(self):
        queue = DownloadQueue()
        queue.load([
            {"id": "a", "title": "x", "status": "downloading"},
            {"id": "b", "title": "y", "status": "waiting"},
        ])
        self.assertEqual(queue.get("a").status, TaskStatus.PAUSED.value)
        self.assertEqual(queue.get("b").status, TaskStatus.WAITING.value)


class DownloadBackend:
    """支持每账户不同行为的假后端（含 download 全链路）。"""

    def __init__(self):
        self.sessions = {}
        self.content = {}
        self.file_errors = {}
        self.cdn_errors = {}
        self.quota = {}
        self.on_cdn_request = None

    def factory(self, account, domain, cookies):
        account_id = account.record.id
        session = FakeSession()
        self.sessions[account_id] = session
        session.add("POST", "/eapi/user/login", json_response(LOGIN_OK))

        def profile_responder(url, kwargs, calls):
            today, limit = self.quota.get(account_id, (1, 10))
            return json_response({"success": 1, "user": {"downloads_today": today, "downloads_limit": limit}})

        session.add("GET", "/eapi/user/profile", profile_responder)
        session.add("GET", re.compile(r"/eapi/book/\d+/[0-9a-f]+/formats$"), json_response({
            "success": 1,
            "books": [{"id": 1, "hash": "f1", "extension": "epub", "filesize": len(EPUB_BYTES), "filesizeString": "11 B"}],
        }))

        def file_responder(url, kwargs, calls):
            if account_id in self.file_errors:
                raise self.file_errors[account_id]
            return json_response({"success": 1, "file": {
                "downloadLink": CDN, "extension": "epub", "filesize": len(EPUB_BYTES), "description": "测试书"}})

        session.add("GET", re.compile(r"/eapi/book/\d+/[0-9a-f]+/file$"), file_responder)

        def cdn_responder(url, kwargs, calls):
            if self.on_cdn_request is not None:
                self.on_cdn_request(account_id, kwargs, calls)
            if account_id in self.cdn_errors:
                error = self.cdn_errors[account_id]
                if isinstance(error, BaseException):
                    raise error
                return error
            return FakeResponse(200, self.content.get(account_id, EPUB_BYTES),
                                {"Content-Length": str(len(EPUB_BYTES)), "Content-Type": "application/epub+zip"})

        session.add("GET", "https://cdn.example/", cdn_responder)
        return ZLibraryClient(domain=domain, cookies=cookies, session=session, download_retries=1)


class ManagerTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.paths = AppPaths(root=self.tmp).ensure()
        self.backend = DownloadBackend()
        self.accounts = AccountManager(paths=self.paths, settings=Settings(),
                                       domain_manager=StubDomains(), client_factory=self.backend.factory)
        self.db = DatabaseManager(self.paths.db_path)
        self.settings = Settings(download_dir=os.path.join(self.tmp, "books"), format_preference=["EPUB"],
                                 max_concurrent=1, max_retries=1)
        self.manager = DownloadManager(accounts=self.accounts, db=self.db,
                                       settings_provider=lambda: self.settings)
        self.account_a = self.accounts.add_account(name="A", email="a@x", cookies={
            "remix_userid": "1", "remix_userkey": "KA"})
        self.account_b = self.accounts.add_account(name="B", email="b@x", cookies={
            "remix_userid": "2", "remix_userkey": "KB"})

    def tearDown(self):
        self.manager.stop(timeout=3)
        self.accounts.close()
        self.db.close()
        self._tmp.cleanup()

    def _wait_status(self, task_id, status, timeout=10.0):
        ok = wait_for(lambda: self.manager.queue.get(task_id).status == status, timeout)
        self.assertTrue(ok, "任务 %s 未在 %.0fs 内变为 %s（实际 %s：%s）" % (
            task_id, timeout, status, self.manager.queue.get(task_id).status,
            self.manager.queue.get(task_id).error))
        return self.manager.queue.get(task_id)


class QueueDragReorderTest(ManagerTestCase):
    """拖拽排序 move_tasks：只动未开始任务，保持选中相对顺序，落点与“上移/下移”同规则。"""

    def seed(self, statuses):
        for i, status in enumerate(statuses, 1):
            self.manager.queue.add(DownloadTask(id="t%d" % i, title="书%d" % i, status=status))

    def order(self):
        return [task.id for task in self.manager.movable_tasks()]

    def test_drag_moves_selection_before_anchor_and_keeps_relative_order(self):
        self.seed([TaskStatus.WAITING.value] * 4)
        self.assertEqual(self.manager.move_tasks(["t3", "t4"], anchor_id="t2"), 2)
        self.assertEqual(self.order(), ["t1", "t3", "t4", "t2"])
        # 优先级重新编号，但只落在可移动任务上
        self.assertEqual([self.manager.queue.get(i).priority for i in self.order()], [1, 2, 3, 4])

    def test_drag_to_end_when_anchor_missing_or_dragged(self):
        self.seed([TaskStatus.WAITING.value] * 3)
        self.assertEqual(self.manager.move_tasks(["t1"]), 1)
        self.assertEqual(self.order(), ["t2", "t3", "t1"])
        self.assertEqual(self.manager.move_tasks(["t3", "t1"], anchor_id="t3"), 2, "落点在选中集内时移到末尾")
        self.assertEqual(self.order(), ["t2", "t3", "t1"])

    def test_drag_ignores_started_running_and_finished_tasks(self):
        self.manager.queue.add(DownloadTask(id="done", status=TaskStatus.COMPLETED.value))
        self.manager.queue.add(DownloadTask(id="started", status=TaskStatus.WAITING.value, has_started=True))
        self.manager.queue.add(DownloadTask(id="run", status=TaskStatus.WAITING.value))
        self.manager.queue._running.add("run")
        self.manager.queue.add(DownloadTask(id="wait", status=TaskStatus.WAITING.value))
        self.assertEqual(self.manager.movable_ids(), ["wait"])
        self.assertEqual(self.manager.move_tasks(["done", "started", "run"], anchor_id=None), 0)
        self.assertEqual(self.manager.queue.get("started").priority, 2, "不可移动任务的优先级不受影响")

    def test_paused_tasks_are_movable_like_up_down_buttons(self):
        self.seed([TaskStatus.PAUSED.value, TaskStatus.WAITING.value, TaskStatus.PLANNED.value])
        self.assertEqual(self.manager.move_tasks(["t3"], anchor_id="t1"), 1)
        self.assertEqual(self.order(), ["t3", "t1", "t2"])


class DownloadFlowTest(ManagerTestCase):
    def test_completion_event_is_sent_after_library_record_is_written(self):
        seen = []
        arrived = threading.Event()

        def completed(kind, payload):
            if kind == "task_updated" and payload["task"]["status"] == TaskStatus.COMPLETED.value:
                seen.append(self.db.find_download(BOOK.id, BOOK.hash, "epub"))
                arrived.set()

        self.manager.queue.event_sink = completed
        self.manager.add_book(BOOK)
        self.manager.start()
        self.assertTrue(arrived.wait(10))
        self.assertTrue(seen and seen[0], "完成事件发布时必须已能查询到下载记录")

    def test_download_completes_and_records(self):
        task, duplicate = self.manager.add_book(BOOK)
        self.assertIsNone(duplicate)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertTrue(os.path.exists(finished.file_path))
        self.assertRegex(finished.completed_at, r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$",
                         "完成时应记录下载完成时间")
        with open(finished.file_path, "rb") as handle:
            self.assertEqual(handle.read(), EPUB_BYTES)
        # 记账：本地库 + 历史 + 账户额度
        self.assertIsNotNone(self.db.find_download(BOOK.id, BOOK.hash, "epub"))
        self.assertEqual(len(self.db.history()), 1)
        account = self.accounts.get(self.account_a.record.id)
        self.assertEqual(account.record.downloads_today, 2)
        self.assertEqual(account.record.downloads_remaining, 8)

    def test_duplicate_detection_blocks_without_force(self):
        self.manager.add_book(BOOK)
        self.manager.start()
        self._wait_status(self.manager.queue.all()[0].id, TaskStatus.COMPLETED.value)
        task, duplicate = self.manager.add_book(BOOK)
        self.assertIsNotNone(duplicate)
        self.assertEqual(len(self.manager.queue.all()), 1)
        # force=True 才重新入队
        forced, duplicate2 = self.manager.add_book(BOOK, force=True)
        self.assertIsNone(duplicate2)
        self.assertEqual(len(self.manager.queue.all()), 2)

    def test_account_switch_on_quota_error(self):
        # 先让 B 排在使用顺序之后（A 先被选中）
        self.backend.file_errors[self.account_a.record.id] = EAPIError("Daily limit reached")
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertEqual(finished.account_name, "B")
        self.assertEqual(self.accounts.get(self.account_a.record.id).status, AccountStatus.QUOTA_EXHAUSTED)
        self.assertEqual(self.accounts.get(self.account_b.record.id).status, AccountStatus.OK)

    def test_network_error_retries_same_account(self):
        counter = {"n": 0}

        def respond(account_id, kwargs, calls):
            if account_id == self.account_a.record.id and counter["n"] == 0:
                counter["n"] += 1
                raise NetworkError("连接被重置")

        self.backend.on_cdn_request = respond
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertEqual(finished.account_name, "A")
        self.assertEqual(counter["n"], 1)

    def test_no_account_pauses_task(self):
        for account in self.accounts.accounts():
            self.accounts.set_enabled(account.record.id, False)
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.WAITING_ACCOUNT.value)
        self.assertIn("等待可用账户", finished.error)

    def test_pause_all_then_resume(self):
        self.manager.pause_all()
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        time.sleep(0.8)
        self.assertEqual(self.manager.queue.get(task.id).status, TaskStatus.PAUSED.value)
        self.manager.resume_all()
        self._wait_status(task.id, TaskStatus.COMPLETED.value)

    def test_cancel_downloading_keeps_part(self):
        cancel_holder = {}

        def cancel_on_first(account_id, kwargs, calls):
            if calls == 1 and "task_id" in cancel_holder:
                self.manager.cancel(cancel_holder["task_id"])

        self.backend.on_cdn_request = cancel_on_first
        task, _ = self.manager.add_book(BOOK)
        cancel_holder["task_id"] = task.id
        self.manager.start()
        self._wait_status(task.id, TaskStatus.CANCELLED.value)
        part = self.manager.queue.get(task.id).part_path
        self.assertTrue(os.path.exists(part), "取消后应保留 .part 断点")
        self.assertFalse(os.path.exists(os.path.join(self.settings.download_dir, "测试书.epub")))

    def test_non_retryable_error_fails_and_can_be_retried(self):
        self.backend.file_errors[self.account_a.record.id] = EAPIError("book request was rejected")
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.FAILED.value)
        self.assertIn("book request was rejected", finished.error)
        self.backend.file_errors.clear()
        self.assertEqual(self.manager.retry_failed(), 1)
        self._wait_status(task.id, TaskStatus.COMPLETED.value)

    def test_all_accounts_exhausted_pauses_then_resume_completes(self):
        self.backend.file_errors[self.account_a.record.id] = EAPIError("Daily limit reached")
        self.backend.file_errors[self.account_b.record.id] = EAPIError("Daily limit reached")
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        # 两个账户都被标记额度用完 → 任务暂停等待（不丢任务）
        self._wait_status(task.id, TaskStatus.WAITING_QUOTA.value, timeout=15)
        self.assertEqual(self.accounts.get(self.account_a.record.id).status, AccountStatus.QUOTA_EXHAUSTED)
        self.assertEqual(self.accounts.get(self.account_b.record.id).status, AccountStatus.QUOTA_EXHAUSTED)
        # 额度恢复后点击“继续全部”，任务重试并完成
        self.backend.file_errors.clear()
        for account in self.accounts.accounts():
            account.set_status(AccountStatus.OK)
        self.accounts.save()
        self.manager.resume_all()
        self._wait_status(task.id, TaskStatus.COMPLETED.value)


class RestoreTest(ManagerTestCase):
    def test_waiting_task_survives_restart_and_completes(self):
        task, _ = self.manager.add_book(BOOK)
        self.manager.stop(timeout=3)
        # 新实例从 SQLite 恢复
        queue = DownloadQueue(db=self.db)
        loaded = queue.load(self.db.load_tasks())
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0].id, task.id)
        self.assertEqual(loaded[0].status, TaskStatus.WAITING.value)

        manager2 = DownloadManager(accounts=self.accounts, db=self.db,
                                   settings_provider=lambda: self.settings)
        manager2.queue.load(self.db.load_tasks())
        manager2.start()
        self.assertTrue(wait_for(lambda: manager2.queue.get(task.id).status == TaskStatus.COMPLETED.value, 10))
        manager2.stop(timeout=3)

    def test_interrupted_task_restores_as_paused(self):
        self.db.save_task(DownloadTask(id="t9", book_id="1", book_hash="a", title="中断",
                                       status=TaskStatus.DOWNLOADING.value).to_dict())
        queue = DownloadQueue(db=self.db)
        loaded = queue.load(self.db.load_tasks())
        self.assertEqual(loaded[0].status, TaskStatus.PAUSED.value)


if __name__ == "__main__":
    unittest.main()


class FailureBreakdownTest(unittest.TestCase):
    """队列汇总的失败原因分类（评审 §4.6）。"""

    def test_counts_by_error_kind_and_sorts(self):
        from zlib_dl.services.queue_controls import failure_breakdown
        tasks = [DownloadTask(id="1", status=TaskStatus.FAILED.value, error_kind="network"),
                 DownloadTask(id="2", status=TaskStatus.FAILED.value, error_kind="network"),
                 DownloadTask(id="3", status=TaskStatus.FAILED.value, error_kind="quota"),
                 DownloadTask(id="4", status=TaskStatus.COMPLETED.value, error_kind="network"),
                 DownloadTask(id="5", status=TaskStatus.FAILED.value)]
        result = {item["kind"]: item["count"] for item in failure_breakdown(tasks)}
        self.assertEqual(result["network"], 2)
        self.assertEqual(result["quota"], 1)
        self.assertEqual(result["other"], 1, "没有 error_kind 的失败归到 other")
        self.assertNotIn("completed", result, "只统计失败状态")
        self.assertEqual(failure_breakdown(tasks)[0]["kind"], "network", "数量多的排前面")

    def test_labels_are_chinese(self):
        from zlib_dl.services.queue_controls import FAILURE_LABELS, failure_breakdown
        self.assertIn("network", FAILURE_LABELS)
        self.assertEqual(failure_breakdown([DownloadTask(id="1", status=TaskStatus.FAILED.value,
                                                         error_kind="network")])[0]["label"],
                         FAILURE_LABELS["network"])

    def test_empty_when_no_failures(self):
        from zlib_dl.services.queue_controls import failure_breakdown
        self.assertEqual(failure_breakdown([DownloadTask(id="1", status=TaskStatus.COMPLETED.value)]), [])

    def test_progress_summary_includes_breakdown(self):
        from zlib_dl.services.download import DownloadManager

        class FakeAccounts:
            def accounts(self):
                return []

            def enabled_accounts(self):
                return []

            def quota_summary(self):
                return (0, 0, 0)

            def count(self):
                return 0

        manager = DownloadManager(accounts=FakeAccounts(), settings_provider=lambda: Settings())
        try:
            task = manager.prepare_task(Book(id="1", hash="a", title="书", extension="epub"))
            task.status = TaskStatus.FAILED.value
            task.error_kind = "auth"
            manager.queue.add(task)
            summary = manager.progress_summary()
            self.assertEqual(summary["failures"][0]["kind"], "auth")
        finally:
            manager.stop(timeout=3)


class QueueRowSpeedTest(unittest.TestCase):
    """队列行的“速度”列：慢速也要显示具体数值（真实反馈：曾显示 0.0 MB/s）。"""

    def test_slow_speed_shows_kb_not_zero_mb(self):
        from zlib_dl.gui.widgets import format_task_row
        task = DownloadTask(id="1", book_id="1", title="书", extension="epub",
                            status=TaskStatus.DOWNLOADING.value, total=1024 * 1024,
                            downloaded=256 * 1024, speed=20.62 * 1024)
        self.assertEqual(format_task_row(task)[9], "21 KB/s")

    def test_fast_speed_still_uses_mb(self):
        from zlib_dl.gui.widgets import format_task_row
        task = DownloadTask(id="2", book_id="2", title="书", extension="pdf",
                            status=TaskStatus.DOWNLOADING.value, total=10 * 1024 ** 2,
                            downloaded=1024 ** 2, speed=1.5 * 1024 ** 2)
        self.assertEqual(format_task_row(task)[9], "1.5 MB/s")

    def test_idle_task_has_empty_speed(self):
        from zlib_dl.gui.widgets import format_task_row
        task = DownloadTask(id="3", book_id="3", title="书", extension="epub",
                            status=TaskStatus.WAITING.value, speed=0.0)
        self.assertEqual(format_task_row(task)[9], "")
