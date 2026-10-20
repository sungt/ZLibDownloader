# -*- coding: utf-8 -*-
"""网络诊断快照与导出单测：只读汇总、脱敏、切换/失败历史呈现。"""

from __future__ import annotations

import unittest

from zlib_dl import config
from zlib_dl.diagnostics import build_network_report, export_text, proxy_display
from zlib_dl.domains import DomainManager
from zlib_dl.health import SEARCH
from zlib_dl.models import Settings


class FakeNetwork:
    def snapshot(self):
        return {"text": "网络正常：搜索接口可用", "ok": True, "results": []}


class FakeQueue:
    def all(self):
        return []


class FakeDownloads:
    def __init__(self):
        self.queue = FakeQueue()

    def running_workers(self):
        return 2


class FakeAccounts:
    def __init__(self, domains=()):
        self.rows = [FakeAccount(domain) for domain in domains]

    def accounts(self):
        return self.rows

    def quota_summary(self):
        return (len(self.rows), 1, 9)

    def domain_source(self, account=None):
        return "账户会话（测试）"


class FakeAccount:
    def __init__(self, domain=""):
        record = type("Record", (), {})()
        record.id = "account_001"
        record.name = "测试账户"
        record.domain = domain
        record.downloads_remaining = 5
        record.last_success_at = "2026-10-16 10:00:00"
        record.last_error = ""
        record.enabled = True
        self.record = record
        self.display_name = "测试账户"
        self.status = type("Status", (), {"label": "正常", "value": "ok"})()
        self.has_session = True


class FakeContext:
    def __init__(self):
        self.settings = Settings(proxy="http://alice:topsecret@127.0.0.1:7890")
        self.domain_manager = DomainManager(auto_save=False)
        self.network = FakeNetwork()
        self.downloads = FakeDownloads()
        self.accounts = FakeAccounts(["https://zlib.bz"])

    def current_domain(self):
        return "https://zlib.bz"


class ProxyDisplayTest(unittest.TestCase):
    def test_empty(self):
        self.assertEqual(proxy_display(""), "未配置")

    def test_masks_credentials(self):
        text = proxy_display("http://alice:topsecret@127.0.0.1:7890")
        self.assertNotIn("topsecret", text)
        self.assertIn("127.0.0.1", text)

    def test_plain_address_kept(self):
        self.assertIn("127.0.0.1:10809", proxy_display("http://127.0.0.1:10809"))


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.ctx = FakeContext()
        self.manager = self.ctx.domain_manager
        self.manager.record_outcome("https://zlib.bz", SEARCH, True, latency_ms=120)
        self.manager.record_outcome("https://zliba.ru", SEARCH, False, error="证书已过期")
        self.manager.record_switch("https://zliba.ru", "https://zlib.bz",
                                   reason="TLS 证书过期", verified=True, account_id="account_001")

    def test_report_contains_key_lines(self):
        report = build_network_report(self.ctx)
        self.assertTrue(report["ok"])
        labels = [line["label"] for line in report["lines"]]
        for expected in ("当前 API 域名", "代理模式", "代理地址", "搜索 API", "账户会话",
                         "下载服务", "最近自动切换"):
            self.assertIn(expected, labels)
        self.assertEqual(report["current_domain"], "https://zlib.bz")
        self.assertEqual(report["search_state"], "正常")
        self.assertTrue(report["search_ok"])
        self.assertEqual(report["queue"]["running"], 2)
        self.assertIsNotNone(report["events"]["last_switch"])

    def test_report_masks_proxy_secret_everywhere(self):
        report = build_network_report(self.ctx)
        text = export_text(report)
        self.assertNotIn("topsecret", text)
        self.assertNotIn("topsecret", str(report))

    def test_export_text_lists_domains_and_switches(self):
        text = export_text(build_network_report(self.ctx))
        self.assertIn("候选域名", text)
        self.assertIn("https://zlib.bz", text)
        self.assertIn("最近自动切换", text)
        self.assertIn("已验证", text)

    def test_export_handles_failure_payload(self):
        self.assertIn("诊断失败", export_text({"ok": False, "error": "数据不可用"}))
        self.assertIn("诊断失败", export_text({}))

    def test_proxy_mode_reports_direct_when_no_candidates(self):
        from unittest import mock

        self.ctx.settings.proxy = ""
        with mock.patch("zlib_dl.proxy_tools.detect_proxy_candidates", return_value=[]):
            report = build_network_report(self.ctx)
        self.assertIn("直连", report["proxy_mode"])

    def test_proxy_mode_mentions_detected_candidate(self):
        from unittest import mock

        from zlib_dl.proxy_tools import ProxyCandidate

        self.ctx.settings.proxy = ""
        candidate = ProxyCandidate(url="http://127.0.0.1:10809", source="system", detail="系统代理")
        with mock.patch("zlib_dl.proxy_tools.detect_proxy_candidates", return_value=[candidate]):
            report = build_network_report(self.ctx)
        self.assertIn("自动沿用", report["proxy_mode"])
        self.assertIn("系统", report["proxy_mode"])


if __name__ == "__main__":
    unittest.main()
