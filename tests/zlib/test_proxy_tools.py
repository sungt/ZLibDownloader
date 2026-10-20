# -*- coding: utf-8 -*-
"""代理工具单测：地址规范化、候选来源、受限端口扫描、四层测试；全程不联网。"""

from __future__ import annotations

import os
import socket
import threading
import unittest
from unittest import mock

from tests.zlib.fake_http import FakeResponse, FakeSession, json_response
from zlib_dl.proxy_tools import (
    MAX_SCAN_PORTS,
    PROXY_SCHEMES,
    ProxyCandidate,
    detect_proxy_candidates,
    normalize_proxy_url,
    read_windows_system_proxy,
    scan_local_ports,
    test_proxy,
)


class NormalizeTest(unittest.TestCase):
    def test_accepts_supported_schemes(self):
        for scheme in PROXY_SCHEMES:
            self.assertEqual(normalize_proxy_url("%s://127.0.0.1:10809" % scheme),
                             "%s://127.0.0.1:10809" % scheme)

    def test_keeps_credentials(self):
        url = "http://user:secret@127.0.0.1:7890"
        self.assertEqual(normalize_proxy_url(url), url)

    def test_rejects_bad_input(self):
        for raw in ("", "   ", "127.0.0.1:10809", "ftp://127.0.0.1:21",
                    "http://", "socks4://127.0.0.1:1080"):
            self.assertEqual(normalize_proxy_url(raw), "", raw)

    def test_candidate_display_masks_password(self):
        candidate = ProxyCandidate(url="http://alice:topsecret@127.0.0.1:7890",
                                   source="settings", detail="已保存")
        self.assertNotIn("topsecret", candidate.display)
        self.assertIn("127.0.0.1", candidate.display)
        self.assertEqual(candidate.source_label, "已保存设置")


class CandidateTest(unittest.TestCase):
    def test_detects_environment_and_system_proxy(self):
        environment = {"HTTPS_PROXY": "http://127.0.0.1:10809", "ALL_PROXY": "socks5://127.0.0.1:10808"}
        with mock.patch.dict(os.environ, environment, clear=False), \
             mock.patch("zlib_dl.proxy_tools.read_windows_system_proxy",
                        return_value=("http://127.0.0.1:10810", "系统代理")):
            candidates = detect_proxy_candidates()
        urls = [candidate.url for candidate in candidates]
        self.assertIn("http://127.0.0.1:10809", urls)
        self.assertIn("socks5://127.0.0.1:10808", urls)
        self.assertIn("http://127.0.0.1:10810", urls)

    def test_configured_proxy_comes_first_and_deduplicates(self):
        # 只保留这一个代理变量：运行环境自带的 http_proxy / ALL_PROXY 等不应影响去重结果
        clean = {key: value for key, value in os.environ.items() if "proxy" not in key.lower()}
        clean["HTTPS_PROXY"] = "http://127.0.0.1:10809"
        with mock.patch.dict(os.environ, clean, clear=True), \
             mock.patch("zlib_dl.proxy_tools.read_windows_system_proxy", return_value=("", "")):
            candidates = detect_proxy_candidates(configured="http://127.0.0.1:10809")
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].source, "settings")

    @unittest.skipIf(os.name == "nt", "Linux 分支：Windows 注册表读取应安全返回空")
    def test_windows_system_proxy_is_noop_on_non_windows(self):
        self.assertEqual(read_windows_system_proxy(), ("", ""))

    def test_system_proxy_read_never_raises(self):
        url, detail = read_windows_system_proxy()
        self.assertIsInstance(url, str)
        self.assertIsInstance(detail, str)
        if url:
            self.assertTrue(normalize_proxy_url(url))


class ScanTest(unittest.TestCase):
    def test_scan_uses_only_loopback_and_respects_cap(self):
        opened = []

        class FakeSocket:
            def __init__(self, port):
                self.port = port

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def close(self):
                pass

        def connect(address, timeout=0.3):
            opened.append(address)
            if address[1] == 10809:
                return FakeSocket(address[1])
            raise OSError("closed")

        with mock.patch("zlib_dl.proxy_tools.socket.create_connection", side_effect=connect), \
             mock.patch("zlib_dl.proxy_tools._probe_proxy_protocol", return_value="socks5"):
            candidates = scan_local_ports(ports=[10808, 10809, 80, 443, 7890])
        self.assertTrue(all(address[0] == "127.0.0.1" for address in opened))
        self.assertEqual([candidate.url for candidate in candidates], ["socks5h://127.0.0.1:10809"])
        self.assertIn("需要用户确认", candidates[0].detail)
        self.assertLessEqual(len(scan_local_ports(ports=list(range(1, 200)), timeout=0.1)), MAX_SCAN_PORTS)

    def test_scan_is_cancellable(self):
        cancel = threading.Event()
        cancel.set()
        with mock.patch("zlib_dl.proxy_tools.socket.create_connection") as connect:
            self.assertEqual(scan_local_ports(ports=[10809, 10810], cancel_event=cancel), [])
        connect.assert_not_called()


def _layer_probe():
    """L1 探测替身：不碰真实套接字。"""
    return lambda host, port, timeout=5.0, cancel_event=None: (True, "ok", 3, "假探测")


class ProxyTestTest(unittest.TestCase):
    def _session(self, *, search_ok=True, home_status=200):
        session = FakeSession()
        session.add("GET", "https://zlib.bz/", FakeResponse(home_status, b"<html>ok</html>",
                                                             {"Content-Type": "text/html"}))
        if search_ok:
            session.add("POST", "/eapi/book/search", json_response(
                {"success": 1, "books": [{"id": "1", "title": "t"}]}))
        else:
            session.add("POST", "/eapi/book/search", FakeResponse(503, b"busy", {"Content-Type": "text/plain"}))
        return session

    def test_four_layers_with_direct_connection(self):
        report = test_proxy("", domain="https://zlib.bz", timeout=2, session=self._session(),
                            tcp_probe_fn=_layer_probe())
        self.assertFalse(report.using_proxy)
        self.assertEqual(report.domain, "https://zlib.bz")
        self.assertEqual([name for name, _ in report.lines()],
                         ["本地代理", "TLS 验证", "网站连接", "搜索 API"])
        self.assertEqual(report.line(0).name, "网络连接（未使用显式代理）")
        self.assertTrue(report.ok)
        self.assertIn("搜索 API", report.summary_text())

    def test_search_failure_makes_report_not_ok(self):
        report = test_proxy("http://127.0.0.1:10809", domain="https://zlib.bz", timeout=2,
                            session=self._session(search_ok=False), tcp_probe_fn=_layer_probe())
        self.assertTrue(report.using_proxy)
        self.assertFalse(report.ok)
        self.assertFalse(report.line(3).ok)
        self.assertIn("异常", report.detail_text())

    def test_challenge_pages_are_shown_as_needing_verification_not_failure(self):
        """首页 JS 挑战页（503）+ 搜索接口因缺少挑战凭据返回 400：代理是通的，显示“需验证”且不算失败。"""
        from tests.zlib.test_fault_matrix import CHALLENGE_PAGE
        from zlib_dl.domains import CHALLENGE_NOTE
        session = FakeSession()
        session.add("GET", "https://z-lib.gd/", FakeResponse(503, CHALLENGE_PAGE, {"Content-Type": "text/html"}))
        session.add("POST", "/eapi/book/search", FakeResponse(400, b"", {"Content-Type": "text/plain"}))
        report = test_proxy("http://127.0.0.1:7890", domain="https://z-lib.gd", timeout=2,
                            session=session, tcp_probe_fn=_layer_probe())
        self.assertTrue(report.ok, "挑战页不算失败")
        self.assertEqual([report.state_text(layer) for _, layer in report.lines()], ["正常", "正常", "需验证", "需验证"])
        self.assertEqual(report.line(2).detail, CHALLENGE_NOTE)
        self.assertEqual(report.line(3).detail, CHALLENGE_NOTE)
        self.assertNotIn("异常", report.summary_text())
        self.assertIn("c_token", session.cookies.keys(), "探测时照样求解挑战，并把凭据带给搜索接口")

    def test_search_works_after_solving_homepage_challenge(self):
        from tests.zlib.test_fault_matrix import CHALLENGE_PAGE
        session = FakeSession()
        session.add("GET", "https://z-lib.gd/", FakeResponse(503, CHALLENGE_PAGE, {"Content-Type": "text/html"}))
        session.add("POST", "/eapi/book/search", json_response({"success": 1, "books": [{"id": "1", "title": "t"}]}))
        report = test_proxy("", domain="https://z-lib.gd", timeout=2, session=session, tcp_probe_fn=_layer_probe())
        self.assertTrue(report.ok)
        self.assertEqual(report.state_text(report.line(3)), "正常")

    def test_plain_503_without_challenge_is_still_a_failure(self):
        session = FakeSession()
        session.add("GET", "https://z-lib.gd/", FakeResponse(503, b"busy", {"Content-Type": "text/html"}))
        session.add("POST", "/eapi/book/search", FakeResponse(400, b"", {"Content-Type": "text/plain"}))
        report = test_proxy("", domain="https://z-lib.gd", timeout=2, session=session, tcp_probe_fn=_layer_probe())
        self.assertFalse(report.ok)
        self.assertEqual(report.state_text(report.line(2)), "异常")

    def test_homepage_http_error_is_reported(self):
        report = test_proxy("", domain="https://zlib.bz", timeout=2,
                            session=self._session(home_status=503), tcp_probe_fn=_layer_probe())
        self.assertFalse(report.line(2).ok)
        self.assertEqual(report.line(2).http_status, 503)


if __name__ == "__main__":
    unittest.main()
