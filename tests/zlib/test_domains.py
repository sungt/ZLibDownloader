# -*- coding: utf-8 -*-
"""域名层单测：白名单校验、七种探测状态、动态域名补充、选择逻辑。"""

from __future__ import annotations

import hashlib
import unittest

import requests

from tests.zlib.fake_http import FakeResponse, FakeSession, html_response, json_response
from zlib_dl.domains import DomainManager, parse_allowed_domain, probe_domain, probe_domains, rank_checks
from zlib_dl.errors import DomainError
from zlib_dl.health import SEARCH
from zlib_dl.models import DomainCheck, DomainStatus


def challenge_html():
    challenge = ("ab" + "0123456789abcdef" * 3)[:40]
    index = int(challenge[0], 16)
    for i in range(2_000_000):
        digest = hashlib.sha1((challenge + str(i)).encode("ascii")).digest()
        if digest[index] == 0xB0 and digest[index + 1] == 0x0B:
            break
    return "<html><script>x=['%s','c_token='];</script></html>" % challenge


class AllowlistTest(unittest.TestCase):
    def test_accepts_allowed_and_subdomains(self):
        self.assertEqual(parse_allowed_domain("https://zlib.bz"), "https://zlib.bz")
        self.assertEqual(parse_allowed_domain("https://Z-Lib.GD/"), "https://z-lib.gd")
        self.assertEqual(parse_allowed_domain("https://www.zlib.bz"), "https://www.zlib.bz")

    def test_rejects_bad_origins(self):
        for raw in ("http://zlib.bz", "https://zlib.bz:8080", "https://zlib.bz/path",
                    "https://user:pw@zlib.bz", "https://evil.example", "not a url"):
            with self.assertRaises(DomainError, msg=raw):
                parse_allowed_domain(raw)


class ProbeTest(unittest.TestCase):
    def _probe(self, response):
        session = FakeSession()
        session.add("GET", "https://zlib.bz", response)
        return probe_domain("https://zlib.bz", session=session, timeout=1)

    def test_healthy(self):
        check = self._probe(html_response("<html><body>ok</body></html>"))
        self.assertEqual(check.status, DomainStatus.HEALTHY)
        self.assertTrue(check.usable)

    def test_challenged(self):
        check = self._probe(FakeResponse(503, challenge_html(), {"Content-Type": "text/html"}))
        self.assertEqual(check.status, DomainStatus.CHALLENGED)
        self.assertTrue(check.usable, "挑战页域名是可用的")

    def test_diamwall_status(self):
        check = self._probe(FakeResponse(513, b"", {"Content-Type": "text/html"}))
        self.assertEqual(check.status, DomainStatus.DIAMWALL_BLOCKED)

    def test_diamwall_title(self):
        check = self._probe(html_response("<html><title>Verifying - DiamWall</title></html>"))
        self.assertEqual(check.status, DomainStatus.DIAMWALL_BLOCKED)

    def test_http_error(self):
        check = self._probe(FakeResponse(404, b"nope", {"Content-Type": "text/html"}))
        self.assertEqual(check.status, DomainStatus.HTTP_ERROR)
        self.assertEqual(check.http_status, 404)

    def test_redirect_loop(self):
        def redirector(url, kwargs, calls):
            return FakeResponse(302, b"", {"Location": "https://zlib.bz"})

        check = self._probe(redirector)
        self.assertEqual(check.status, DomainStatus.REDIRECT_LOOP)

    def test_redirect_loop_with_diamwall_cookie_is_blocked(self):
        def redirector(url, kwargs, calls):
            return FakeResponse(302, b"", {"Location": "https://zlib.bz"},
                                set_cookies={"__diamwall": "1"})

        check = self._probe(redirector)
        self.assertEqual(check.status, DomainStatus.DIAMWALL_BLOCKED)

    def test_follows_redirect_to_healthy(self):
        session = FakeSession()
        session.add("GET", "https://zliba.ru", FakeResponse(302, b"", {"Location": "https://zlib.bz"}))
        session.add("GET", "https://zlib.bz", html_response("<html>ok</html>"))
        check = probe_domain("https://zliba.ru", session=session, timeout=1)
        self.assertEqual(check.status, DomainStatus.HEALTHY)
        self.assertEqual(check.final_url, "https://zlib.bz")

    def test_network_error(self):
        def boom(url, kwargs, calls):
            raise requests.ConnectionError("dns failure")

        check = self._probe(boom)
        self.assertEqual(check.status, DomainStatus.NETWORK_ERROR)
        self.assertIn("dns", check.detail.lower())

    def test_invalid_domain(self):
        check = probe_domain("http://zlib.bz", session=FakeSession(), timeout=1)
        self.assertEqual(check.status, DomainStatus.INVALID_DOMAIN)

    def test_probe_path(self):
        session = FakeSession()
        session.add("GET", "https://zlib.bz/eapi/info/domains", json_response({"success": 1}))
        check = probe_domain("https://zlib.bz", path="/eapi/info/domains", session=session, timeout=1)
        self.assertEqual(check.status, DomainStatus.HEALTHY)
        self.assertIn("/eapi/info/domains", session.calls[0].url)

    def test_probe_domains_keeps_order(self):
        session = FakeSession()
        session.add("GET", "https://ok.example", html_response("ok"))

        def factory():
            return session

        results = probe_domains(["https://bad.example", "https://ok.example"], session_factory=factory)
        self.assertEqual([r.domain for r in results], ["https://bad.example", "https://ok.example"])
        self.assertFalse(results[0].usable)


class RankTest(unittest.TestCase):
    def test_rank_prefers_healthy_then_challenged(self):
        checks = [
            DomainCheck(domain="c", status=DomainStatus.NETWORK_ERROR),
            DomainCheck(domain="b", status=DomainStatus.CHALLENGED),
            DomainCheck(domain="a", status=DomainStatus.HEALTHY),
            DomainCheck(domain="d", status=DomainStatus.DIAMWALL_BLOCKED),
        ]
        ranked = rank_checks(checks)
        self.assertEqual([c.domain for c in ranked], ["a", "b", "c", "d"])


class DomainManagerTest(unittest.TestCase):
    def test_add_candidate_filters_allowlist(self):
        manager = DomainManager()
        self.assertTrue(manager.add_candidate("https://www.zlib.bz"))
        self.assertFalse(manager.add_candidate("https://www.zlib.bz"))
        self.assertFalse(manager.add_candidate("https://evil.example"))

    def test_best_uses_l3_check_cache_when_no_real_evidence(self):
        import time

        manager = DomainManager(cache_ttl=9999, auto_save=False)
        manager._candidates = ["https://bad.example", "https://zlib.bz", "https://zlib.gl"]
        manager._checks = {
            "https://bad.example": DomainCheck(domain="https://bad.example", status=DomainStatus.HTTP_ERROR),
            "https://zlib.bz": DomainCheck(domain="https://zlib.bz", status=DomainStatus.CHALLENGED),
            "https://zlib.gl": DomainCheck(domain="https://zlib.gl", status=DomainStatus.HEALTHY),
        }
        manager._last_refresh = time.time()
        best = manager.best()
        self.assertIsNotNone(best)
        self.assertEqual(best.domain, "https://zlib.gl")
        self.assertIsNone(manager.best_verified(), "没有真实请求证据时不得凭空认为域名已验证")

    def test_best_returns_none_when_all_unusable(self):
        import time

        manager = DomainManager(cache_ttl=9999, auto_save=False)
        manager._candidates = ["https://bad.example"]
        manager._checks = {
            "https://bad.example": DomainCheck(domain="https://bad.example", status=DomainStatus.NETWORK_ERROR),
        }
        manager._last_refresh = time.time()
        self.assertIsNone(manager.best())

    def test_best_prefers_capability_verified_over_cached_check(self):
        manager = DomainManager(cache_ttl=9999, auto_save=False)
        manager.record_outcome("https://1lib.sk", SEARCH, True, latency_ms=1500)
        manager.record_outcome("https://zliba.ru", SEARCH, True, latency_ms=120)
        manager.record_outcome("https://zlib.bz", SEARCH, False, error="HTTP 503")
        best = manager.best()
        self.assertEqual(best.domain, "https://zliba.ru")

    def test_breaker_excludes_domain_after_repeated_failures(self):
        manager = DomainManager(cache_ttl=9999, auto_save=False)
        for _ in range(manager.policy.failure_threshold):
            manager.record_outcome("https://1lib.sk", SEARCH, False, error="HTTP 503")
        self.assertFalse(manager.should_use("https://1lib.sk", SEARCH))
        manager.record_outcome("https://zliba.ru", SEARCH, True, latency_ms=100)
        best = manager.best()
        self.assertEqual(best.domain, "https://zliba.ru")
        self.assertNotEqual(manager.best_verified().domain, "https://1lib.sk")

    def test_fetch_dynamic_domains_filters(self):
        session = FakeSession()
        session.add("GET", "/eapi/info/domains", json_response({
            "success": 1,
            "domains": [{"domain": "z-library.sk"}, {"domain": "evil.example"}, {"domain": "zlib.bz"}],
        }))
        manager = DomainManager()
        manager._candidates = []
        added = manager.fetch_dynamic_domains(session, "https://zlib.bz")
        self.assertIn("https://z-library.sk", added)
        self.assertNotIn("https://evil.example", added)
        self.assertNotIn("https://evil.example", manager.candidates())


if __name__ == "__main__":
    unittest.main()
