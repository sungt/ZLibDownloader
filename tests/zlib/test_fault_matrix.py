# -*- coding: utf-8 -*-
"""故障注入矩阵：复现 2026-10-16 搜索失败（article.sk 证书过期）等真实场景。

全部通过 FakeSession 离线模拟，不发起真实网络请求。
"""

from __future__ import annotations

import re
import tempfile
import unittest
from unittest import mock

import requests

from tests.zlib.fake_http import FakeResponse, FakeSession, html_response, json_response
from zlib_dl import config
from zlib_dl.accounts import AccountManager
from zlib_dl.client import ZLibraryClient, _wrap_request_exception
from zlib_dl.domains import DomainManager, probe_layers, probe_search_api
from zlib_dl.errors import (
    HTTPStatusError,
    ProxyConnectionError,
    TLSError,
    classify,
)
from zlib_dl.health import DOWNLOAD_TRANSFER, SEARCH, UNHEALTHY
from zlib_dl.models import Settings
from zlib_dl.storage import AppPaths

LOGIN_PAGE = "<html><title>Login</title><form id=\"loginForm\" action='/login'></form></html>"
_HASH_40 = "0123456789abcdef" * 2 + "01234567"
CHALLENGE_PAGE = "<html><script>x=['%s','c_token='];</script></html>" % _HASH_40


def tcp_ok(host, port, timeout=5.0, cancel_event=None):
    return True, "ok", 1, "假 L1"


def _tls_expired(session, domain="https://article.sk"):
    def responder(url, kwargs, calls):
        raise requests.exceptions.SSLError(
            "HTTPSConnectionPool(host='article.sk', port=443): certificate has expired")

    session.add("POST", "/eapi/book/search", responder)
    session.add("GET", re.compile(re.escape(domain) + "/$"), responder)
    return session


class TlsExpiredIncidentTest(unittest.TestCase):
    """2026-10-16：article.sk 证书过期导致搜索失败。"""

    def test_probe_reports_expired_certificate_in_chinese(self):
        session = _tls_expired(FakeSession())
        probe = probe_search_api("https://article.sk", session=session, timeout=1)
        self.assertFalse(probe.ok)
        self.assertEqual(probe.kind, "tls")
        self.assertIn("证书已过期", probe.detail)

    def test_record_outcome_marks_tls_error_and_domain_capability(self):
        manager = DomainManager(auto_save=False)
        error = TLSError("certificate has expired", kind="expired", host="article.sk")
        manager.record_outcome("https://article.sk", SEARCH, False, exc=error)
        record = manager.health("https://article.sk")
        self.assertEqual(record.capability(SEARCH).status, UNHEALTHY)
        self.assertEqual(record.tls_error, "expired")
        self.assertTrue(manager.should_use("https://article.sk", SEARCH), "单次失败不应立刻熔断")

    def test_repeated_tls_failures_open_breaker_and_switch_to_verified(self):
        manager = DomainManager(auto_save=False)
        error = TLSError("certificate has expired", kind="expired", host="article.sk")
        for _ in range(manager.policy.failure_threshold):
            manager.record_outcome("https://article.sk", SEARCH, False, exc=error)
        self.assertFalse(manager.should_use("https://article.sk", SEARCH))
        self.assertEqual(manager.breaker_label("https://article.sk", SEARCH), "熔断中")
        row = next(item for item in manager.snapshot()["domains"] if item["domain"] == "https://article.sk")
        self.assertEqual(row["breaker"], "熔断中")
        self.assertEqual(row["tls_error"], "expired")
        manager.record_outcome("https://zliba.ru", SEARCH, True, latency_ms=90)
        best = manager.best_verified(capability=SEARCH)
        self.assertEqual(best.domain, "https://zliba.ru")

    def test_client_search_surfaces_tls_error_not_silent_retry(self):
        session = _tls_expired(FakeSession())
        client = ZLibraryClient(domain="https://article.sk", session=session,
                                cookies={"remix_userid": "1", "remix_userkey": "K"})
        with mock.patch("zlib_dl.client._api_retry_sleep") as sleep:
            with self.assertRaises(TLSError) as caught:
                client.search("python")
        self.assertEqual(caught.exception.kind, "expired")
        self.assertFalse(caught.exception.retryable)
        sleep.assert_not_called()
        self.assertEqual(classify(caught.exception), "domain")


class FunctionalProbeTest(unittest.TestCase):
    """首页 503 / 登录页 / 挑战页 / 坏 JSON 的判定。"""

    def test_homepage_503_but_search_api_works_is_usable(self):
        session = FakeSession()
        session.add("GET", re.compile(r"^https://z-lib\.gd/$"), FakeResponse(503, b"busy", {"Content-Type": "text/html"}))
        session.add("POST", "/eapi/book/search", json_response({"success": 1, "books": []}))
        probe = probe_layers("https://z-lib.gd", session=session, timeout=1, tcp_probe_fn=tcp_ok)
        self.assertFalse(probe.layer("L3").ok)
        self.assertTrue(probe.usable_for_search, "首页 503 但搜索接口可用仍应视为功能可用")

    def test_login_page_is_not_healthy(self):
        session = FakeSession()
        session.add("POST", "/eapi/book/search", html_response(LOGIN_PAGE))
        probe = probe_search_api("https://zlib.bz", session=session, timeout=1)
        self.assertFalse(probe.ok)
        self.assertEqual(probe.kind, "login_page")

    def test_challenge_page_is_not_healthy(self):
        session = FakeSession()
        session.add("POST", "/eapi/book/search", FakeResponse(503, CHALLENGE_PAGE, {"Content-Type": "text/html"}))
        probe = probe_search_api("https://zlib.bz", session=session, timeout=1)
        self.assertFalse(probe.ok)
        self.assertEqual(probe.kind, "challenge")

    def test_bad_json_is_not_healthy(self):
        session = FakeSession()
        session.add("POST", "/eapi/book/search", FakeResponse(200, b"<html>hi</html>", {"Content-Type": "text/html"}))
        probe = probe_search_api("https://zlib.bz", session=session, timeout=1)
        self.assertFalse(probe.ok)
        self.assertIn(probe.kind, ("protocol", "login_page", "bad_json"))

    def test_empty_books_is_healthy(self):
        session = FakeSession()
        session.add("POST", "/eapi/book/search", json_response({"success": 1, "books": []}))
        probe = probe_search_api("https://zlib.bz", session=session, timeout=1)
        self.assertTrue(probe.ok)
        self.assertEqual(probe.book_count, 0)

    def test_closed_search_route_keeps_domain_usable(self):
        """2026-11-25：EAPI 搜索被停用，域名仍然是好的，不能因此熔断所有节点。"""
        session = FakeSession()
        session.add_json("POST", "/eapi/book/search", {"success": 0, "error": "Access denied"}, status=400)
        probe = probe_search_api("https://zlib.bz", session=session, timeout=1)
        self.assertTrue(probe.ok, "搜索路由被关闭不代表域名不可用")
        self.assertEqual(probe.kind, "search_closed")
        self.assertIn("网页版", probe.detail)

    def test_dynamic_domain_becomes_trusted_only_after_search_verification(self):
        failing = FakeSession()
        failing.add("POST", "/eapi/book/search", html_response(LOGIN_PAGE))
        failing.add("GET", re.compile(r"^https://www\.zlib\.bz/$"), html_response("<html>ok</html>"))
        manager = DomainManager(auto_save=False, session_factory=lambda: failing)
        self.assertTrue(manager.add_candidate("https://www.zlib.bz", source="dynamic"))
        self.assertFalse(manager.health("https://www.zlib.bz").trusted)
        manager.probe_health("https://www.zlib.bz", force=True)
        self.assertFalse(manager.health("https://www.zlib.bz").trusted,
                         "验证未通过时不能把动态域名标成可信")
        working = FakeSession()
        working.add("POST", "/eapi/book/search", json_response({"success": 1, "books": []}))
        working.add("GET", re.compile(r"^https://www\.zlib\.bz/$"), html_response("<html>ok</html>"))
        manager.session_factory = lambda: working
        manager.probe_health("https://www.zlib.bz", force=True)
        self.assertTrue(manager.health("https://www.zlib.bz").trusted)


class ProxyFaultTest(unittest.TestCase):
    def test_proxy_failure_does_not_taint_domain(self):
        manager = DomainManager(auto_save=False)
        error = ProxyConnectionError("代理错误：Cannot connect to proxy 127.0.0.1:10815")
        for _ in range(5):
            manager.record_outcome("https://zlib.bz", SEARCH, False, exc=error)
        record = manager.health("https://zlib.bz")
        self.assertTrue(manager.should_use("https://zlib.bz", SEARCH), "本机代理故障不应熔断域名")
        self.assertEqual(record.capability(SEARCH).status, "unknown")
        self.assertIn("代理", record.last_failure)

    def test_proxy_error_is_not_wrapped_as_domain_error(self):
        wrapped = _wrap_request_exception(requests.exceptions.ProxyError("127.0.0.1:10815 refused"))
        self.assertIsInstance(wrapped, ProxyConnectionError)
        self.assertEqual(classify(wrapped), "network")


class RetryPolicyTest(unittest.TestCase):
    def _client(self, route):
        session = FakeSession()
        session.add("POST", "/eapi/book/search", route)
        return ZLibraryClient(domain="https://zlib.bz", session=session,
                              cookies={"remix_userid": "1", "remix_userkey": "K"}), session

    def test_503_with_retry_after_is_bounded_and_reported(self):
        client, session = self._client(FakeResponse(503, b"busy",
                                                    {"Content-Type": "text/html", "Retry-After": "30"}))
        seen = []
        with mock.patch("zlib_dl.client._api_retry_sleep", side_effect=lambda attempt, exc=None: seen.append(exc)):
            with self.assertRaises(HTTPStatusError) as caught:
                client.search("python")
        self.assertLessEqual(len(session.calls), 1 + max(0, int(config.API_RETRIES)),
                             "重试必须有上限")
        self.assertGreaterEqual(len(seen), 1, "瞬时故障应按预算重试")
        self.assertEqual(float(caught.exception.retry_after), 30.0)
        self.assertTrue(all(getattr(item, "retry_after", 0) == 30.0 for item in seen))

    def test_http_400_is_not_retried(self):
        client, session = self._client(FakeResponse(400, b"bad request", {"Content-Type": "text/plain"}))
        with mock.patch("zlib_dl.client._api_retry_sleep") as sleep:
            with self.assertRaises(HTTPStatusError) as caught:
                client.search("python")
        self.assertEqual(len(session.calls), 1)
        sleep.assert_not_called()
        self.assertFalse(caught.exception.retryable)


class CredentialSafetyTest(unittest.TestCase):
    """账户凭据只允许发送到已通过匿名搜索验证的域名。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        paths = AppPaths(root=self.tmp.name).ensure()
        self.current_session = FakeSession()
        # 默认的额度响应：add_account(cookies=...) 会自动刷新一次状态。
        self.current_session.add("GET", "/eapi/user/profile", json_response({
            "success": 1, "user": {"downloads_today": 0, "downloads_limit": 10}}))

        def session_factory():
            return self.current_session

        def client_factory(account, domain, cookies):
            return ZLibraryClient(domain=domain, mode=account.record.mode or "eapi",
                                  cookies=cookies, session=self.current_session)

        manager_domains = DomainManager(auto_save=False, session_factory=session_factory)
        self.manager = AccountManager(paths=paths, settings=Settings(auto_detect_domain=False),
                                      domain_manager=manager_domains, client_factory=client_factory)
        self.addCleanup(self.manager.close)
        # 不传密码：add_account 默认会尝试自动登录，本测试只手动调用 login_account。
        self.account = self.manager.add_account(
            name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        self.account.record.email = "a@b.c"

    def test_untrusted_domain_never_receives_credentials(self):
        self.current_session = FakeSession()
        self.current_session.add("POST", "/eapi/book/search", html_response(LOGIN_PAGE))
        self.current_session.add("GET", re.compile(r"^https://www\.zlib\.bz/$"), html_response("<html>ok</html>"))
        self.current_session.add("POST", "/eapi/user/login", json_response({"success": 1}))
        self.manager.domain_manager.session_factory = lambda: self.current_session
        from zlib_dl.errors import AuthError

        with self.assertRaises(AuthError) as caught:
            self.manager.login_account(self.account.record.id, email="a@b.c", password="pw",
                                       domain="https://www.zlib.bz")
        self.assertIn("尚未通过匿名搜索验证", str(caught.exception))
        self.assertFalse(any("/eapi/user/login" in call.url for call in self.current_session.calls),
                         "验证失败时不得发送账户凭据")

    def test_verified_domain_receives_credentials(self):
        working = FakeSession()
        working.add("POST", "/eapi/book/search", json_response({"success": 1, "books": []}))
        working.add("GET", re.compile(r"^https://www\.zlib\.bz/$"), html_response("<html>ok</html>"))
        working.add("POST", "/eapi/user/login", json_response({
            "success": 1, "user": {"id": "7", "remix_userkey": "KEY", "email": "a@b.c"}}))
        working.add("GET", "/eapi/user/profile", json_response({
            "success": 1, "user": {"downloads_today": 0, "downloads_limit": 10, "id": "7"}}))
        self.current_session = working
        self.manager.domain_manager.session_factory = lambda: working
        limit = self.manager.login_account(self.account.record.id, email="a@b.c", password="pw",
                                           domain="https://www.zlib.bz")
        self.assertEqual(limit.daily_remaining, 10)
        self.assertTrue(self.manager.get(self.account.record.id).has_session)

    def test_switched_domain_is_persisted_per_account(self):
        working = FakeSession()
        working.add("GET", "/eapi/user/profile", json_response({
            "success": 1, "user": {"downloads_today": 0, "downloads_limit": 10}}))
        self.current_session = working
        account = self.manager.get(self.account.record.id)
        account.record.domain = "https://www.zlib.bz"
        if account.session is not None:
            account.session.domain = "https://www.zlib.bz"
        self.manager.refresh_status(account.record.id, force=True)
        self.assertEqual(self.manager.get(account.record.id).record.domain, "https://www.zlib.bz")
        reopened = AccountManager(paths=self.manager.paths, settings=Settings(auto_detect_domain=False),
                                  domain_manager=DomainManager(auto_save=False))
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get(account.record.id).record.domain, "https://www.zlib.bz")


class DownloadCapabilityHealthTest(unittest.TestCase):
    """传输阶段失败要回写 DOWNLOAD_TRANSFER 能力，供后续选域参考。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        session = FakeSession()
        session.add("GET", "/eapi/user/profile", json_response({
            "success": 1, "user": {"downloads_today": 0, "downloads_limit": 10}}))
        self.domains = DomainManager(auto_save=False, session_factory=lambda: session)
        self.manager = AccountManager(paths=AppPaths(root=self.tmp.name).ensure(),
                                      settings=Settings(auto_detect_domain=False),
                                      domain_manager=self.domains,
                                      client_factory=lambda account, domain, cookies: ZLibraryClient(
                                          domain=domain, cookies=cookies, session=session))
        self.addCleanup(self.manager.close)
        self.account = self.manager.add_account(
            name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        self.account.close_client()
        self.account.record.domain = "https://zliba.ru"

    def test_transfer_failure_marks_download_capability(self):
        error = TLSError("certificate has expired", kind="expired", host="zliba.ru")
        self.manager.mark_download_failure(self.account, error)
        record = self.domains.health("https://zliba.ru")
        self.assertEqual(record.capability(DOWNLOAD_TRANSFER).status, UNHEALTHY)
        self.assertEqual(record.tls_error, "expired")
        self.assertTrue(self.domains.should_use("https://zliba.ru", SEARCH),
                        "下载能力失败不应影响搜索能力")

    def test_proxy_failure_does_not_mark_download_capability(self):
        self.manager.mark_download_failure(self.account, ProxyConnectionError("无法连接代理 127.0.0.1:10815"))
        record = self.domains.health("https://zliba.ru")
        self.assertEqual(record.capability(DOWNLOAD_TRANSFER).status, "unknown")
        self.assertIn("代理", record.last_failure)


if __name__ == "__main__":
    unittest.main()
