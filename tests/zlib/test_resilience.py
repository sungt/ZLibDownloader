# -*- coding: utf-8 -*-
"""异常矩阵测试：状态码、重定向、TLS/DNS、HTML 响应、挑战、断流、文件名、
多格式选择、账号 Session 失效切换、域名切换。
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unittest
from unittest import mock

import requests

from tests.zlib.book_fixtures import EPUB_BYTES
from tests.zlib.fake_http import FakeResponse, FakeSession, html_response, json_response
from tests.zlib.test_accounts import StubDomains
from tests.zlib.test_queue import BOOK, CDN, LOGIN_OK, DownloadBackend, ManagerTestCase, wait_for
from zlib_dl import errors
from zlib_dl.accounts import AccountManager
from zlib_dl.challenge import is_challenge_page
from zlib_dl.client import ZLibraryClient
from zlib_dl.db import DatabaseManager
from zlib_dl.errors import (
    BotProtectionError,
    ChallengeError,
    DownloadIncompleteError,
    NetworkError,
    ParseError,
    RedirectLoopError,
    SessionExpiredError,
)
from zlib_dl.models import AccountStatus, Book, Settings, TaskStatus
from zlib_dl.netutil import sanitize_filename
from zlib_dl.services.download import DownloadManager

DOMAIN = "https://zlib.bz"


def make_challenge_html(prefix="00"):
    challenge = (prefix + "0123456789abcdef" * 3)[:40]
    index = int(challenge[0], 16)
    for i in range(5_000_000):
        digest = hashlib.sha1((challenge + str(i)).encode("ascii")).digest()
        if digest[index] == 0xB0 and digest[index + 1] == 0x0B:
            return "<html><script>x=['%s','c_token='];</script></html>" % challenge
    raise AssertionError("无法构造挑战")


class StatusMatrixTest(unittest.TestCase):
    def setUp(self):
        self.session = FakeSession()
        self.client = ZLibraryClient(domain=DOMAIN, session=self.session)
        self.client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})

    def _search_error(self):
        with self.assertRaises(Exception) as ctx:
            self.client.search("dune")
        return ctx.exception

    def test_retryable_statuses(self):
        for code in (502, 503, 504):
            self.session.routes.clear()
            self.session.add("POST", "/eapi/book/search", FakeResponse(code, b"gateway"))
            exc = self._search_error()
            self.assertEqual(errors.classify(exc), "network", code)
            self.assertTrue(getattr(exc, "retryable", False), code)

    def test_non_retryable_500_and_403(self):
        for code in (500, 403):
            self.session.routes.clear()
            self.session.add("POST", "/eapi/book/search", FakeResponse(code, b"nope"))
            exc = self._search_error()
            self.assertEqual(errors.classify(exc), "other", code)
            self.assertFalse(getattr(exc, "retryable", True), code)

    def test_307_preserves_post_body(self):
        self.session.add("POST", re.compile(r"^https://zlib\.bz/eapi/book/search$"),
                         FakeResponse(307, b"", {"Location": "https://zlib.bz/eapi/book/search2"}))
        self.session.add("POST", "https://zlib.bz/eapi/book/search2",
                         json_response({"success": 1, "books": []}))
        self.client.search("dune")
        first, second = self.session.calls[0], self.session.calls[1]
        self.assertEqual(first.method, "POST")
        self.assertEqual(second.method, "POST", "307 必须保留 POST")
        self.assertEqual(dict(second.form())["message"], "dune")

    def test_303_becomes_get(self):
        self.session.add("POST", re.compile(r"^https://zlib\.bz/eapi/book/search$"),
                         FakeResponse(303, b"", {"Location": "https://zlib.bz/result"}))
        self.session.add("GET", "https://zlib.bz/result", json_response({"success": 1, "books": []}))
        self.client.search("dune")
        self.assertEqual(self.session.calls[1].method, "GET")

    def test_redirect_loop(self):
        self.session.add("POST", "/eapi/book/search",
                         FakeResponse(307, b"", {"Location": "https://zlib.bz/eapi/book/search"}))
        exc = self._search_error()
        self.assertIsInstance(exc, RedirectLoopError)

    def test_dns_error(self):
        def boom(url, kwargs, calls):
            raise requests.ConnectionError("getaddrinfo failed")

        self.session.add("POST", "/eapi/book/search", boom)
        exc = self._search_error()
        self.assertIsInstance(exc, NetworkError)
        self.assertTrue(exc.retryable)
        self.assertEqual(errors.classify(exc), "network")

    def test_tls_error(self):
        def boom(url, kwargs, calls):
            raise requests.exceptions.SSLError("certificate verify failed")

        self.session.add("POST", "/eapi/book/search", boom)
        exc = self._search_error()
        self.assertIsInstance(exc, NetworkError)
        self.assertFalse(exc.retryable, "TLS 证书问题不应盲目重试")
        self.assertIn("TLS", str(exc))

    def test_timeout_error(self):
        def boom(url, kwargs, calls):
            raise requests.Timeout("read timed out")

        self.session.add("POST", "/eapi/book/search", boom)
        exc = self._search_error()
        self.assertIsInstance(exc, NetworkError)
        self.assertTrue(exc.retryable)

    def test_403_with_envelope_keeps_message(self):
        self.session.add_json("POST", "/eapi/book/search",
                              {"success": 0, "error": "Access denied by policy"}, status=403)
        exc = self._search_error()
        self.assertEqual(str(exc), "Access denied by policy")

    def test_html_body_is_parse_error(self):
        self.session.add("POST", "/eapi/book/search", html_response("<html>maintenance</html>"))
        self.assertIsInstance(self._search_error(), ParseError)

    def test_login_page_is_session_expired(self):
        self.session.add("POST", "/eapi/book/search", html_response('<form id="loginForm"></form>'))
        self.assertIsInstance(self._search_error(), SessionExpiredError)

    def test_diamwall_513_and_517_and_title(self):
        for response in (FakeResponse(513, b""), FakeResponse(517, b""),
                         html_response("<html><title>DiamWall</title></html>")):
            self.session.routes.clear()
            self.session.add("POST", "/eapi/book/search", response)
            self.assertIsInstance(self._search_error(), BotProtectionError)


class ChallengeRetryTest(unittest.TestCase):
    def test_html_login_solves_challenge_and_retries(self):
        session = FakeSession()
        challenge = make_challenge_html()
        self.assertTrue(is_challenge_page(challenge))
        session.add_json("POST", "/eapi/user/login",
                         {"success": 0, "error": "Authorization failed"}, status=400)
        calls = {"n": 0}

        def rpc(url, kwargs, count):
            calls["n"] += 1
            if calls["n"] == 1:
                return FakeResponse(503, challenge, {"Content-Type": "text/html"})
            # 第二次必须带着 c_token
            assert session.cookies.get("c_token", domain="zlib.bz"), "挑战解应写入 c_token cookie"
            return FakeResponse(200, b'{"response":{}}', {"Content-Type": "application/json"},
                                set_cookies={"remix_userid": "9", "remix_userkey": "K9"})

        session.add("POST", "/rpc.php", rpc)
        client = ZLibraryClient(domain=DOMAIN, session=session)
        with mock.patch("zlib_dl.client.sleep_cancelable", return_value=True):
            client.login("a@b.c", "pw")
        self.assertTrue(client.logged_in)
        self.assertEqual(client.user_id, "9")

    def test_challenge_budget_exhausted(self):
        session = FakeSession()
        challenge = make_challenge_html()
        session.add("POST", "/rpc.php", FakeResponse(503, challenge, {"Content-Type": "text/html"}))
        client = ZLibraryClient(domain=DOMAIN, session=session)
        with mock.patch("zlib_dl.client.sleep_cancelable", return_value=True), \
             mock.patch("zlib_dl.config.MAX_CHALLENGE_ATTEMPTS", 2):
            with self.assertRaises(ChallengeError):
                client._html_request("POST", DOMAIN + "/rpc.php", data={})


class StreamInterruptTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_stream_interrupt_keeps_part_then_resume(self):
        session = FakeSession()
        client = ZLibraryClient(domain=DOMAIN, session=session, download_retries=0)
        client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})
        session.add("GET", re.compile(r"/eapi/book/1/aa/file$"), json_response({
            "success": 1, "file": {"downloadLink": CDN, "extension": "epub",
                                   "filesize": len(EPUB_BYTES), "description": "断流测试"}}))

        state = {"calls": 0}

        def broken(url, kwargs, count):
            state["calls"] += 1
            if state["calls"] == 1:
                def gen():
                    yield EPUB_BYTES[:5]
                    raise requests.exceptions.ChunkedEncodingError("connection reset")
                return FakeResponse(200, chunks=gen, headers={"Content-Length": str(len(EPUB_BYTES)), "ETag": '"fixture-v1"'})
            self.assertEqual(kwargs["headers"].get("Range"), "bytes=5-")
            return FakeResponse(206, EPUB_BYTES[5:], {"Content-Length": str(len(EPUB_BYTES) - 5), "Content-Range": f"bytes 5-{len(EPUB_BYTES) - 1}/{len(EPUB_BYTES)}", "ETag": '"fixture-v1"'})

        session.add("GET", "https://cdn.example/", broken)
        with self.assertRaises(NetworkError):
            client.download(Book(id="1", hash="aa", title="断流测试", extension="epub"), self.tmp)
        part = client.partial_path(self.tmp, "断流测试.epub", book=Book(id="1", hash="aa"))
        self.assertEqual(os.path.getsize(part), 5, "断流后 .part 应保留已下载字节")

        result = client.download(Book(id="1", hash="aa", title="断流测试", extension="epub"), self.tmp)
        with open(result.path, "rb") as handle:
            self.assertEqual(handle.read(), EPUB_BYTES)


class FilenameTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.session = FakeSession()
        self.client = ZLibraryClient(domain=DOMAIN, session=self.session, download_retries=0)
        self.client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})

    def tearDown(self):
        self._tmp.cleanup()

    def _prepare(self, description: str, content: bytes = EPUB_BYTES):
        self.session.routes.clear()
        self.session.add("GET", re.compile(r"/eapi/book/2/bb/file$"), json_response({
            "success": 1, "file": {"downloadLink": CDN, "extension": "epub", "filesize": len(content),
                                   "description": description}}))
        self.session.add("GET", "https://cdn.example/",
                         FakeResponse(200, content, {"Content-Length": str(len(content))}))

    def test_illegal_filename_is_sanitized(self):
        self._prepare('../../etc/pa:ss<w>d|?.epub')
        result = self.client.download(Book(id="2", hash="bb", title="x", extension="epub"), self.tmp)
        self.assertNotIn("..", os.path.basename(result.path))
        self.assertNotIn(":", os.path.basename(result.path))
        self.assertTrue(os.path.basename(result.path).endswith(".epub"))

    def test_chinese_filename_preserved(self):
        self._prepare("中国现代小说史")
        result = self.client.download(Book(id="2", hash="bb", title="x", extension="epub"), self.tmp)
        self.assertEqual(os.path.basename(result.path), "中国现代小说史.epub")

    def test_duplicate_filename_gets_suffix(self):
        self._prepare("重复书名")
        first = self.client.download(Book(id="2", hash="bb", title="x", extension="epub"), self.tmp)
        second = self.client.download(Book(id="2", hash="bb", title="x", extension="epub"), self.tmp)
        self.assertEqual(os.path.basename(first.path), "重复书名.epub")
        self.assertEqual(os.path.basename(second.path), "重复书名 (2).epub")

    def test_all_illegal_name_falls_back(self):
        self._prepare("???")
        result = self.client.download(Book(id="2", hash="bb", title="x", extension="epub"), self.tmp)
        self.assertTrue(os.path.basename(result.path).endswith(".epub"))
        self.assertGreater(len(os.path.basename(result.path)), 5)


class MultiFormatQueueTest(ManagerTestCase):
    def test_queue_picks_preferred_format_version(self):
        # 覆盖 backend：返回 azw3 + pdf 两种格式，首选 AZW3
        class FormatBackend(DownloadBackend):
            def factory(self, account, domain, cookies):
                client = super().factory(account, domain, cookies)
                session = self.sessions[account.record.id]
                session.routes = [r for r in session.routes if "/formats" not in str(r.matcher)]
                session.add("GET", re.compile(r"/formats$"), json_response({
                    "success": 1,
                    "books": [
                        {"id": 10, "hash": "aaa", "extension": "azw3", "filesize": len(EPUB_BYTES)},
                        {"id": 11, "hash": "bbb", "extension": "pdf", "filesize": 22},
                    ],
                }))
                return client

        self.manager.stop(timeout=2)
        self.backend = FormatBackend()
        self.accounts.__init__(paths=self.paths, settings=Settings(),
                               domain_manager=StubDomains(), client_factory=self.backend.factory)
        self.account_a = self.accounts.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "KA"})
        self.account_b = self.accounts.add_account(name="B", cookies={"remix_userid": "2", "remix_userkey": "KB"})
        self.settings.format_preference = ["AZW3", "PDF"]
        self.manager = DownloadManager(accounts=self.accounts, db=self.db,
                                       settings_provider=lambda: self.settings)
        from dataclasses import replace
        task, _ = self.manager.add_book(replace(BOOK, extension="mobi"))
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertEqual(finished.extension, "epub")  # 实际下载接口返回 EPUB，任务按真实格式回写。
        self.assertEqual(finished.book_hash, "aaa")
        self.assertEqual(finished.book_id, "10")
        session = self.backend.sessions[finished.account_id]
        file_urls = [call.url for call in session.calls if call.url.endswith("/file")]
        self.assertEqual(file_urls, [DOMAIN + "/eapi/book/10/aaa/file"])
        self.assertIsNotNone(self.db.find_download("10", "aaa", "epub"))

    def test_session_expired_switches_account(self):
        from zlib_dl.errors import EAPIError

        self.backend.file_errors[self.account_a.record.id] = EAPIError("Please login")
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertEqual(finished.account_name, "B")
        self.assertEqual(self.accounts.get(self.account_a.record.id).status, AccountStatus.SESSION_EXPIRED)

    def test_domain_error_switches_domain_and_retries(self):
        old_domain = self.account_a.record.domain
        health = {old_domain: DomainCheck(domain=old_domain, status=DomainStatus.DIAMWALL_BLOCKED)}

        class Domains(StubDomains):
            def domain_health(self, domain, force=False):
                return health.get(domain, DomainCheck(domain=domain, status=DomainStatus.HEALTHY))

        class DomainBackend(DownloadBackend):
            def factory(self, account, domain, cookies):
                client = super().factory(account, domain, cookies)
                if "zlib.bz" in domain and account.record.id == self_a[0]:
                    from tests.zlib.fake_http import Route

                    def file_error(url, kwargs, calls):
                        raise BotProtectionError(517, url)

                    session = self.sessions[account.record.id]
                    session.routes.insert(0, Route(method="GET", matcher=re.compile(r"/file$"),
                                                   responder=file_error))
                return client

        self_a = [self.account_a.record.id]
        manager_domains = Domains(best="https://zlib.gl")
        self.manager.stop(timeout=2)
        self.backend = DomainBackend()
        self.accounts.__init__(paths=self.paths, settings=Settings(),
                               domain_manager=manager_domains, client_factory=self.backend.factory)
        self.account_a = self.accounts.get(self_a[0])
        self.accounts.set_enabled(self.account_b.record.id, False)
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        account = self.accounts.get(self.account_a.record.id)
        self.assertEqual(account.record.domain, "https://zlib.gl")
        self.assertEqual(finished.account_name, "A")


from zlib_dl.models import DomainCheck, DomainStatus  # noqa: E402  (供上面的测试使用)


if __name__ == "__main__":
    unittest.main()
