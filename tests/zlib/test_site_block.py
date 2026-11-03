# -*- coding: utf-8 -*-
"""v1.29 网站整体拦截诊断：全部账户同时被拒 → 提示换代理节点，而不是让人去查账户。"""

from __future__ import annotations

import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.errors import HTTPStatusError, friendly_message
from zlib_dl.site_block import diagnose, looks_blocked

FORBIDDEN = "服务端返回 HTTP 403：网站拒绝访问。多个账户同时出现多半是代理节点 IP 被拦，换个节点即可；只有这一个账户出现才需要检查账户"


class SiteBlockCoreTest(unittest.TestCase):
    def test_all_accounts_forbidden_is_an_exit_ip_block(self):
        results = {"account_%03d" % i: FORBIDDEN for i in range(10)}
        text = diagnose(results)
        self.assertIn("10 个账户同时被拒", text)
        self.assertIn("换一个节点", text)
        self.assertIn("不是账户或密码的问题", text)

    def test_raw_texts_from_manual_refresh_also_count(self):
        self.assertTrue(diagnose({"a": "HTTP 403", "b": "域名被反爬拦截（HTTP 513），请切换域名"}))
        self.assertTrue(looks_blocked("DiamWall 反爬响应"))

    def test_one_working_account_means_not_an_exit_block(self):
        self.assertEqual(diagnose({"a": FORBIDDEN, "b": "可用", "c": FORBIDDEN}), "")
        self.assertEqual(diagnose({"a": FORBIDDEN, "b": "未登录"}), "")

    def test_single_account_is_not_enough_evidence(self):
        self.assertEqual(diagnose({"a": FORBIDDEN}), "")
        self.assertEqual(diagnose({}), "")

    def test_403_message_no_longer_blames_credentials_only(self):
        text = friendly_message(HTTPStatusError(403))
        self.assertIn("代理节点 IP 被拦", text)
        self.assertNotIn("凭据被拒或访问受限", text)
        self.assertIn("凭据被拒", friendly_message(HTTPStatusError(401)))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class SiteBlockGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump

    def test_report_adds_one_network_notice_and_toast(self):
        results = {"account_001": FORBIDDEN, "account_002": FORBIDDEN, "account_003": FORBIDDEN}
        with mock.patch.object(self.app, "toast") as toast:
            text = self.app.report_site_block(results)
            self.assertTrue(text)
            toast.assert_called_once()
            self.assertIn("换个节点", toast.call_args.args[0])
            # 30 分钟内再次刷新（如启动刷新后又手动刷新）不重复提醒
            self.assertTrue(self.app.report_site_block(results))
            toast.assert_called_once()
        notices = self.ctx.notices.items(kind="network")
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].page, "network", "双击通知跳到网络诊断页")
        self.assertEqual(notices[0].kind_label, "网络")

    def test_recovery_resets_so_next_block_is_reported_again(self):
        blocked = {"a": FORBIDDEN, "b": FORBIDDEN}
        with mock.patch.object(self.app, "toast") as toast:
            self.app.report_site_block(blocked)
            self.assertEqual(self.app.report_site_block({"a": "可用", "b": "可用"}), "")
            self.app.report_site_block(blocked)
        self.assertEqual(toast.call_count, 2)

    def test_startup_refresh_reports_block(self):
        results = {"account_001": FORBIDDEN, "account_002": FORBIDDEN}
        with mock.patch.object(self.ctx.accounts, "refresh_all", return_value=results), \
                mock.patch.object(self.app, "report_site_block") as report:
            self.app._startup_refresh()
            gui_fixture.GuiSmokeTest._wait_until(self, lambda: report.called, 4)
        report.assert_called_once_with(results)


if __name__ == "__main__":
    unittest.main()
