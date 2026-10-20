# -*- coding: utf-8 -*-
"""v1.3.4：网站端临时故障（Cloudflare 52x 等）自动重试，错误提示不再夹带网页源码。"""

from __future__ import annotations

import tempfile
import time
import unittest
from unittest import mock

from tests.zlib.fake_http import FakeResponse
from tests.zlib.test_download import EPUB_BYTES, make_book, make_client
from tests.zlib.test_queue import ManagerTestCase
from zlib_dl import errors
from zlib_dl.client import _body_summary
from zlib_dl.errors import DownloadError, HTTPStatusError
from zlib_dl.models import DownloadTask, TaskStatus

CLOUDFLARE_PAGE = (b'<!DOCTYPE html>\n<!--[if lt IE 7]> <html class="no-js ie6 oldie" lang="en-US"> <![endif]-->\n'
                   b'<!--[if IE 7]>    <html class="no-js ie7 oldie" lang="en-US"> <![endif]-->\n'
                   b'<head><title>z-library.sk | 522: Connection timed out</title></head><body>...</body></html>')


class ServerErrorDownloadTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_cloudflare_522_is_retryable_network_error(self):
        client, session = make_client(retries=0)
        session.add("GET", "https://cdn.example/", FakeResponse(522, CLOUDFLARE_PAGE, {"Content-Type": "text/html"}))
        with self.assertRaises(HTTPStatusError) as ctx:
            client.download(make_book(), self.tmp)
        exc = ctx.exception
        self.assertEqual(exc.status_code, 522)
        self.assertTrue(exc.retryable)
        self.assertEqual(errors.classify(exc), "network")
        message = errors.friendly_message(exc)
        self.assertIn("Cloudflare 522", message)
        self.assertNotIn("<", message, "提示里不能出现网页源码")

    def test_cloudflare_522_then_success(self):
        client, session = make_client(retries=1)
        session.add("GET", "https://cdn.example/", [
            FakeResponse(522, CLOUDFLARE_PAGE, {"Content-Type": "text/html"}),
            FakeResponse(200, EPUB_BYTES, {"Content-Length": str(len(EPUB_BYTES))}),
        ])
        with mock.patch("zlib_dl.client.retry_delay", return_value=0.0):
            result = client.download(make_book(), self.tmp)
        self.assertEqual(result.size, len(EPUB_BYTES))

    def test_all_cloudflare_codes_retryable(self):
        for code in (520, 521, 522, 523, 524, 525, 526, 527, 530, 429, 502, 503, 504):
            with self.subTest(code=code):
                self.assertTrue(HTTPStatusError(code).retryable)
        self.assertFalse(HTTPStatusError(500).retryable)
        self.assertFalse(HTTPStatusError(404).retryable)

    def test_other_html_error_shows_page_title_only(self):
        client, session = make_client(retries=0)
        page = b"<!DOCTYPE html><html><head><title>Not Found</title></head><body><div>...</div></body></html>"
        session.add("GET", "https://cdn.example/", FakeResponse(404, page, {"Content-Type": "text/html"}))
        with self.assertRaises(DownloadError) as ctx:
            client.download(make_book(), self.tmp)
        self.assertEqual(str(ctx.exception), "下载失败（HTTP 404）：Not Found")

    def test_body_summary(self):
        self.assertEqual(_body_summary(CLOUDFLARE_PAGE.decode()), "z-library.sk | 522: Connection timed out")
        self.assertEqual(_body_summary('<!DOCTYPE html>\n<!--[if lt IE 7]> <html class'), "", "截断的网页没有标题：不显示源码")
        self.assertEqual(_body_summary("  plain\n text "), "plain text")
        self.assertEqual(_body_summary(""), "")


class ServerErrorRetryPolicyTest(ManagerTestCase):
    def task(self):
        task = DownloadTask(id="t", book_id="1", book_hash="h", title="儒家自由主义", status=TaskStatus.DOWNLOADING.value)
        self.manager.queue.add(task)
        return task

    def test_server_errors_wait_longer_and_retry_at_least_five_times(self):
        task = self.task()
        account = self.accounts.get(self.account_a.record.id)
        self.account_b.record.enabled = False   # 只有一个账户：无处可换，按长间隔退避
        waits = []
        for attempt in range(1, 6):
            before = time.time()
            self.manager._handle_task_error(task, account, HTTPStatusError(522))
            current = self.manager.queue.get("t")
            self.assertEqual(current.status, TaskStatus.WAITING_NETWORK.value, attempt)
            self.assertIn("第 %d 次" % attempt, current.error)
            waits.append(round(current.retry_at - before))
        self.assertEqual(waits, [30, 60, 120, 240, 300])
        self.manager._handle_task_error(task, account, HTTPStatusError(522))
        current = self.manager.queue.get("t")
        self.assertEqual(current.status, TaskStatus.FAILED.value)
        self.assertIn("已自动重试 5 次", current.error)
        self.assertNotIn("<", current.error)
        # 网站端故障不连累账户状态
        self.assertNotEqual(account.status.value, "network_error")

    def test_plain_network_errors_keep_short_retry(self):
        task = self.task()
        account = self.accounts.get(self.account_a.record.id)
        before = time.time()
        self.manager._handle_task_error(task, account, errors.NetworkError("连接被重置"))
        self.assertLess(self.manager.queue.get("t").retry_at - before, 5)


class NodeSelfHealTest(ManagerTestCase):
    """v1.26.0：下载节点故障（52x / 未返回下载链接）时换账户重新取链接，不再死等同一节点。"""

    def task(self):
        task = DownloadTask(id="t", book_id="1", book_hash="h", title="傳統十論", status=TaskStatus.DOWNLOADING.value)
        self.manager.queue.add(task)
        return task

    def test_cloudflare_on_download_node_switches_account_quickly(self):
        task = self.task()
        account = self.accounts.get(self.account_a.record.id)
        before = time.time()
        self.manager._handle_task_error(task, account, HTTPStatusError(522))
        current = self.manager.queue.get("t")
        self.assertEqual(current.status, TaskStatus.WAITING_NETWORK.value)
        self.assertLessEqual(round(current.retry_at - before), 8, "有别的账户可换：很快换节点重试")
        self.assertIn("换账户/下载节点", current.error)
        self.assertEqual(self.manager._avoid_accounts.get("t"), account.record.id)
        # 第三次起仍按服务端故障的长间隔退避，避免几十秒内把重试次数耗光
        self.manager._handle_task_error(task, account, HTTPStatusError(522))
        before = time.time()
        self.manager._handle_task_error(task, account, HTTPStatusError(522))
        self.assertGreaterEqual(round(self.manager.queue.get("t").retry_at - before), 100)

    def test_next_attempt_prefers_other_account_but_falls_back(self):
        task = self.task()
        self.manager._avoid_accounts["t"] = self.account_a.record.id
        task.error_kind, task.account_id = "network", self.account_a.record.id
        picked = []

        def run(task_, account):
            picked.append(account.record.id)
        with mock.patch.object(self.manager, "_run_with_account", side_effect=run):
            task.status = TaskStatus.WAITING.value
            self.manager._run_task(task)
            self.account_b.record.enabled = False
            self.manager._run_task(task)
        self.assertEqual(picked, [self.account_b.record.id, self.account_a.record.id],
                         "先换其它账户；没有其它账户时仍用原账户，不卡在“等待账户”")

    def test_missing_link_retries_with_other_account_then_fails_clearly(self):
        task = self.task()
        account = self.accounts.get(self.account_a.record.id)
        exc = errors.MissingLinkError("服务端未返回下载链接")
        self.assertEqual(errors.classify(exc), "other")
        self.settings.max_retries = 3
        for attempt in range(1, 4):
            before = time.time()
            self.manager._handle_task_error(task, account, exc)
            current = self.manager.queue.get("t")
            self.assertEqual(current.status, TaskStatus.WAITING_NETWORK.value, attempt)
            self.assertIn("换个账户重新获取", current.error)
            self.assertLessEqual(round(current.retry_at - before), 8)
        self.manager._handle_task_error(task, account, exc)
        current = self.manager.queue.get("t")
        self.assertEqual(current.status, TaskStatus.FAILED.value)
        self.assertIn("多次未返回下载链接", current.error)
        self.assertNotEqual(account.status.value, "network_error", "缺链接不改变账户状态")

    def test_missing_link_without_other_account_waits_longer(self):
        task = self.task()
        self.account_b.record.enabled = False
        account = self.accounts.get(self.account_a.record.id)
        before = time.time()
        self.manager._handle_task_error(task, account, errors.MissingLinkError("x"))
        current = self.manager.queue.get("t")
        self.assertEqual(round(current.retry_at - before), 20)
        self.assertIn("约 20 秒后重新获取", current.error)
        self.assertNotIn("t", self.manager._avoid_accounts)

    def test_retry_failed_forgets_avoided_account(self):
        task = self.task()
        self.manager._avoid_accounts["t"] = "x"
        self.manager.queue.update("t", status=TaskStatus.FAILED.value)
        self.manager.retry_failed()
        self.assertNotIn("t", self.manager._avoid_accounts)


if __name__ == "__main__":
    unittest.main()
