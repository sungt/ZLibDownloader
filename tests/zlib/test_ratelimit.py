# -*- coding: utf-8 -*-
"""全局限速：令牌桶行为、取消响应、设置项与下载链路接线。

限速只在“按写入字节扣令牌”的地方生效；不限速时必须零等待。
"""

from __future__ import annotations

import os
import threading
import time
import unittest
from unittest import mock
from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.book_fixtures import EPUB_BYTES
from tests.zlib.test_download import make_book
from zlib_dl.models import Settings
from zlib_dl.ratelimit import SpeedLimiter, SpeedLimitCancelled


class SpeedLimiterTest(unittest.TestCase):
    def test_disabled_limiter_never_waits(self):
        limiter = SpeedLimiter(0)
        self.assertFalse(limiter.enabled())
        start = time.monotonic()
        for _ in range(50):
            limiter.consume(1024 * 1024)
        self.assertLess(time.monotonic() - start, 0.5, "不限速时不应有可感知的等待")

    def test_negative_limit_is_treated_as_disabled(self):
        limiter = SpeedLimiter(-100)
        self.assertFalse(limiter.enabled())
        self.assertEqual(limiter.limit_kbps, 0)

    def test_consume_over_burst_waits_roughly_the_right_time(self):
        # 100 KB/s，突发额度 0.5 秒（约 50KB）；一次要 150KB 应等约 1 秒
        limiter = SpeedLimiter(100)
        start = time.monotonic()
        limiter.consume(150 * 1024)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.6, "扣掉突发额度后应等待剩余部分")
        self.assertLess(elapsed, 3.0, "不应等待过久")

    def test_small_chunks_are_limited_in_aggregate(self):
        limiter = SpeedLimiter(64)
        start = time.monotonic()
        for _ in range(16):        # 16 × 16KB = 256KB，64KB/s 约需 4 秒减去突发
            limiter.consume(16 * 1024)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 1.0, "累计字节应受全局上限约束")

    def test_set_limit_takes_effect_immediately(self):
        limiter = SpeedLimiter(0)
        self.assertFalse(limiter.enabled())
        limiter.set_limit(200)
        self.assertTrue(limiter.enabled())
        self.assertEqual(limiter.limit_kbps, 200)
        limiter.set_limit(0)
        self.assertFalse(limiter.enabled())

    def test_cancel_during_wait_raises(self):
        limiter = SpeedLimiter(10)          # 10 KB/s
        cancel = threading.Event()
        threading.Timer(0.15, cancel.set).start()
        start = time.monotonic()
        with self.assertRaises(SpeedLimitCancelled):
            limiter.consume(500 * 1024, cancel_event=cancel)
        self.assertLess(time.monotonic() - start, 2.0, "取消后不应继续等满令牌")

    def test_already_cancelled_returns_immediately(self):
        limiter = SpeedLimiter(10)
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(SpeedLimitCancelled):
            limiter.consume(500 * 1024, cancel_event=cancel)

    def test_zero_or_negative_amount_is_noop(self):
        limiter = SpeedLimiter(10)
        limiter.consume(0)
        limiter.consume(-5)

    def test_threads_share_the_same_budget(self):
        """多 worker 共用上限：4 个线程各扣 64KB，总量仍受 128KB/s 约束。"""
        limiter = SpeedLimiter(128)
        done = []

        def worker():
            limiter.consume(64 * 1024)
            done.append(time.monotonic())

        threads = [threading.Thread(target=worker) for _ in range(4)]
        start = time.monotonic()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        elapsed = time.monotonic() - start
        # 总共 256KB，突发约 64KB，其余 192KB 按 128KB/s 约需 1.5 秒
        self.assertGreaterEqual(elapsed, 0.8, "总吞吐应受全局上限约束")


class SpeedLimitSettingsTest(unittest.TestCase):
    def test_default_is_unlimited(self):
        self.assertEqual(Settings().speed_limit_kbps, 0)

    def test_roundtrip_and_validation(self):
        self.assertEqual(Settings.from_dict({"speed_limit_kbps": 500}).speed_limit_kbps, 500)
        self.assertEqual(Settings.from_dict({"speed_limit_kbps": "abc"}).speed_limit_kbps, 0)
        self.assertEqual(Settings.from_dict({"speed_limit_kbps": None}).speed_limit_kbps, 0)
        self.assertEqual(Settings.from_dict({"speed_limit_kbps": -5}).speed_limit_kbps, 0)
        self.assertEqual(Settings.from_dict({"speed_limit_kbps": 10 ** 9}).speed_limit_kbps, 100 * 1024,
                         "上限钳制，避免误填超大数字")
        self.assertEqual(Settings().to_dict()["speed_limit_kbps"], 0)

    def test_manager_applies_limit_from_settings(self):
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

        settings = Settings(max_concurrent=1, speed_limit_kbps=256)
        manager = DownloadManager(accounts=FakeAccounts(), settings_provider=lambda: settings)
        try:
            self.assertEqual(manager.limiter.limit_kbps, 256)
            settings.speed_limit_kbps = 0
            manager.apply_settings()
            self.assertEqual(manager.limiter.limit_kbps, 0, "保存设置后应立刻更新限速")
            settings.speed_limit_kbps = 512
            manager.apply_settings()
            self.assertEqual(manager.limiter.limit_kbps, 512)
        finally:
            manager.stop(timeout=3)


class ClientLimiterWiringTest(unittest.TestCase):
    """下载循环要把 limiter 传下去，并在取消时把限速等待转成下载取消。"""

    def setUp(self):
        import tempfile
        self._tmp_obj = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp_obj.name
        os.makedirs(os.path.join(self.tmp, ".zlib-parts"))

    def tearDown(self):
        self._tmp_obj.cleanup()

    def make_client(self):
        import re
        from tests.zlib.fake_http import FakeResponse, FakeSession, json_response
        from tests.zlib.book_fixtures import EPUB_BYTES
        from zlib_dl.client import ZLibraryClient
        session = FakeSession()
        client = ZLibraryClient(domain="https://zlib.bz", session=session, download_retries=0)
        client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})
        session.add("GET", re.compile(r"/eapi/book/5719912/ceb0ab/file$"), json_response({
            "success": 1, "file": {"downloadLink": "https://cdn.example/book.epub", "extension": "epub",
                                    "filesize": len(EPUB_BYTES), "description": "书", "author": "作者"}}))
        session.add("GET", "https://cdn.example/", FakeResponse(
            200, EPUB_BYTES, {"Content-Length": str(len(EPUB_BYTES)), "Content-Type": "application/epub+zip"}))
        return client

    def test_download_passes_limiter_to_attempt(self):
        client = self.make_client()
        limiter = mock.Mock()
        with mock.patch.object(client, "_download_attempt", return_value="result") as attempt:
            result = client.download(make_book(), self.tmp, limiter=limiter)
        self.assertEqual(result, "result")
        self.assertEqual(attempt.call_args.kwargs.get("limiter"), limiter)

    def test_limiter_consumes_each_written_chunk(self):
        """真实走一遍下载循环：每块都应扣一次令牌。"""
        client = self.make_client()
        limiter = SpeedLimiter(0)          # 不限速，但要记录调用
        calls = []
        real_consume = limiter.consume

        def record(amount, cancel_event=None):
            calls.append(amount)
            return real_consume(amount, cancel_event=cancel_event)

        limiter.consume = record
        result = client.download(make_book(), self.tmp, limiter=limiter)
        self.assertTrue(os.path.exists(result.path))
        self.assertEqual(sum(calls), len(EPUB_BYTES), "写入的字节都应经过限速器")

    def test_limiter_cancellation_becomes_download_cancelled(self):
        from zlib_dl.errors import DownloadCancelledError
        client = self.make_client()
        limiter = SpeedLimiter(1)          # 1 KB/s
        cancel = threading.Event()

        def boom(amount, cancel_event=None):
            cancel.set()
            raise SpeedLimitCancelled()

        limiter.consume = boom
        with self.assertRaises(DownloadCancelledError):
            client.download(make_book(), self.tmp, limiter=limiter, cancel_event=cancel)


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class SpeedLimitSettingsGuiTest(unittest.TestCase):
    """设置页要能读到、保存全局限速，并在保存后同步到下载管理器。"""

    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def test_field_exists_and_saves(self):
        self.app.show_page("settings")
        self._pump(0.2)
        variables = self.app._settings_variables
        self.assertIn("speed_limit_kbps", variables, "设置页应有全局限速输入框")
        variables["speed_limit_kbps"].set("256")
        with mock.patch.object(self.app, "run_async") as run_async:
            self.assertTrue(self.app.save_settings())
            run_async.assert_called()
            run_async.call_args.args[0]()          # 真正执行保存（否则只是记下了待执行）
        self.assertEqual(self.ctx.settings.speed_limit_kbps, 256)
        self.assertEqual(self.ctx.downloads.limiter.limit_kbps, 256, "保存后应立即生效")

    def test_invalid_value_is_rejected(self):
        self.app.show_page("settings")
        self._pump(0.2)
        self.app._settings_variables["speed_limit_kbps"].set("-3")
        self.assertFalse(self.app.save_settings(), "负数应被拒绝")
        self.assertIn("尚未保存", self.app.settings_save_hint.get())


if __name__ == "__main__":
    unittest.main()
