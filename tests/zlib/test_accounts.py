# -*- coding: utf-8 -*-
"""账户池单测：CRUD、会话隔离、状态机、额度与每日重置、调度选择、域名切换。"""

from __future__ import annotations

import os
import tempfile
import unittest

from tests.zlib.fake_http import FakeResponse, FakeSession
from zlib_dl.accounts import AccountManager
from zlib_dl.client import ZLibraryClient
from zlib_dl.errors import BotProtectionError, EAPIError, NetworkError
from zlib_dl.models import AccountStatus, DomainCheck, DomainStatus, Settings
from zlib_dl.session import SessionStore
from zlib_dl.storage import AppPaths

LOGIN_OK = {"success": 1, "user": {"id": 42, "remix_userkey": "KEY", "email": "a@b.c"}}


class StubDomains:
    def __init__(self, best="https://zlib.bz", health=None):
        self._best = best
        self._health = health or {}

    def best(self, force=False):
        return DomainCheck(domain=self._best, status=DomainStatus.HEALTHY)

    def domain_health(self, domain, force=False):
        return self._health.get(domain, DomainCheck(domain=domain, status=DomainStatus.HEALTHY))


class Backend:
    """为每个账户生成独立 FakeSession 的工厂。profile 响应是动态的，
    因此测试可以在客户端创建后修改返回值/异常。"""

    def __init__(self):
        self.sessions = {}
        self.profiles = {}
        self.login_payload = LOGIN_OK
        self.profile_calls = 0

    def set_profile(self, account_id, today, limit):
        self.profiles[account_id] = {"success": 1, "user": {"downloads_today": today, "downloads_limit": limit}}

    def set_profile_error(self, account_id, exc):
        self.profiles[account_id] = exc

    def factory(self, account, domain, cookies):
        from tests.zlib.fake_http import json_response

        account_id = account.record.id
        session = FakeSession()
        self.sessions[account_id] = session
        session.add("POST", "/eapi/user/login",
                    json_response(self.login_payload))

        def profile_responder(url, kwargs, calls):
            self.profile_calls += 1
            if "old.example" in domain:
                raise BotProtectionError(517, url)
            profile = self.profiles.get(account_id)
            if isinstance(profile, BaseException):
                raise profile
            if profile is None:
                profile = {"success": 1, "user": {"downloads_today": 1, "downloads_limit": 10}}
            return json_response(profile)

        session.add("GET", "/eapi/user/profile", profile_responder)
        session.add("GET", "https://old.example", FakeResponse(
            200, b"<html><title>x - DiamWall</title></html>", {"Content-Type": "text/html"}))
        return ZLibraryClient(domain=domain, cookies=cookies, session=session, download_retries=0)


class AccountTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name
        self.paths = AppPaths(root=self.tmp).ensure()
        self.backend = Backend()
        self.manager = AccountManager(
            paths=self.paths,
            settings=Settings(),
            domain_manager=StubDomains(),
            client_factory=self.backend.factory,
        )

    def tearDown(self):
        self.manager.close()
        self._tmp.cleanup()


class CrudTest(AccountTestCase):
    def test_add_with_login_saves_session_but_never_password(self):
        account = self.manager.add_account(name="主账号", email="a@b.c", password="SECRETPW")
        self.assertEqual(account.status, AccountStatus.OK)
        self.assertEqual(account.record.user_id, "42")
        self.assertEqual(account.record.downloads_limit, 10)
        stored = SessionStore(self.tmp).load(account.record.id)
        self.assertIsNotNone(stored)
        self.assertEqual(stored.cookies["remix_userkey"], "KEY")
        # 密码绝不能出现在任何落盘文件里
        for root, _dirs, files in os.walk(self.tmp):
            for name in files:
                with open(os.path.join(root, name), "rb") as handle:
                    self.assertNotIn(b"SECRETPW", handle.read(), os.path.join(root, name))

    def test_add_without_credentials_is_not_logged_in(self):
        account = self.manager.add_account(name="空账户", email="x@y.z")
        self.assertEqual(account.status, AccountStatus.NOT_LOGGED_IN)
        self.assertIsNone(self.manager.select_available_account())

    def test_rename_enable_disable_delete(self):
        account = self.manager.add_account(name="A", email="a@b.c", password="pw")
        account_id = account.record.id
        self.assertTrue(self.manager.rename_account(account_id, "备用"))
        self.assertEqual(self.manager.get(account_id).display_name, "备用")
        self.assertTrue(self.manager.set_enabled(account_id, False))
        self.assertEqual(self.manager.get(account_id).status, AccountStatus.DISABLED)
        self.assertTrue(self.manager.set_enabled(account_id, True))
        self.assertNotEqual(self.manager.get(account_id).status, AccountStatus.DISABLED)
        self.assertTrue(self.manager.delete_account(account_id))
        self.assertIsNone(self.manager.get(account_id))
        self.assertIsNone(SessionStore(self.tmp).load(account_id))

    def test_persistence_across_restart(self):
        account = self.manager.add_account(name="A", email="a@b.c", password="pw")
        account_id = account.record.id
        self.manager.save()
        reopened = AccountManager(paths=self.paths, settings=Settings(),
                                  domain_manager=StubDomains(), client_factory=self.backend.factory)
        try:
            loaded = reopened.get(account_id)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded.record.email, "a@b.c")
            self.assertTrue(loaded.has_session)
        finally:
            reopened.close()

    def test_ids_are_sequential(self):
        first = self.manager.add_account(name="A")
        second = self.manager.add_account(name="B")
        self.assertEqual(first.record.id, "account_001")
        self.assertEqual(second.record.id, "account_002")

    def test_mark_used_writes_are_throttled(self):
        account = self.manager.add_account(name="A", email="a@b.c", password="pw")
        writes = []
        original_save = self.manager.save
        self.manager.save = lambda: (writes.append(1), original_save())[1]
        self.manager._last_save = 0.0  # 模拟距上次保存已超过节流窗口
        try:
            for _ in range(5):
                self.manager.mark_used(account)
            self.assertEqual(len(writes), 1, "节流窗口内的多次 mark_used 只落盘一次")
            self.manager.save()  # 其它路径的保存不受节流影响
            self.assertEqual(len(writes), 2)
            self.assertFalse(self.manager._dirty)
        finally:
            self.manager.save = original_save


class IsolationTest(AccountTestCase):
    def test_sessions_do_not_leak_between_accounts(self):
        a1 = self.manager.add_account(name="A", email="a@x", cookies={"remix_userid": "1", "remix_userkey": "KA"})
        a2 = self.manager.add_account(name="B", email="b@x", cookies={"remix_userid": "2", "remix_userkey": "KB"})
        self.manager.refresh_all()
        s1 = self.backend.sessions[a1.record.id]
        s2 = self.backend.sessions[a2.record.id]
        last1 = [c for c in s1.calls if "/eapi/user/profile" in c.url][-1]
        last2 = [c for c in s2.calls if "/eapi/user/profile" in c.url][-1]
        self.assertEqual(last1.header("remix-userkey"), "KA")
        self.assertEqual(last2.header("remix-userkey"), "KB")
        self.assertEqual(last1.header("remix-userid"), "1")
        self.assertNotIn("KB", [c.header("remix-userkey") for c in s1.calls])
        self.assertNotIn("KA", [c.header("remix-userkey") for c in s2.calls])
        # session 文件彼此独立
        store = SessionStore(self.tmp)
        self.assertEqual(store.load(a1.record.id).cookies["remix_userkey"], "KA")
        self.assertEqual(store.load(a2.record.id).cookies["remix_userkey"], "KB")


class StatusTest(AccountTestCase):
    def test_auth_error_marks_session_expired(self):
        account = self.manager.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        self.backend.set_profile_error(account.record.id, EAPIError("Please login"))
        with self.assertRaises(EAPIError):
            self.manager.refresh_status(account.record.id)
        self.assertEqual(self.manager.get(account.record.id).status, AccountStatus.SESSION_EXPIRED)

    def test_network_error_marks_network_only_when_not_verified(self):
        account = self.manager.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        account.set_status(AccountStatus.NOT_LOGGED_IN)
        self.backend.set_profile_error(account.record.id, NetworkError("timeout"))
        with self.assertRaises(NetworkError):
            self.manager.refresh_status(account.record.id)
        self.assertEqual(self.manager.get(account.record.id).status, AccountStatus.NETWORK_ERROR)

    def test_network_blip_keeps_verified_account_usable(self):
        """网络抖动不把已确认正常的账户改成“网络异常”：首页可用账户与剩余额度不应被误减。"""
        account = self.manager.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        account.set_status(AccountStatus.OK)
        self.backend.set_profile_error(account.record.id, NetworkError("TLS 错误"))
        with self.assertRaises(NetworkError):
            self.manager.refresh_status(account.record.id)
        record = self.manager.get(account.record.id)
        self.assertEqual(record.status, AccountStatus.OK)
        self.assertIn("网络波动", record.record.last_error)

    def test_quota_error_marks_quota(self):
        account = self.manager.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        self.backend.set_profile_error(account.record.id, EAPIError("Daily limit reached"))
        with self.assertRaises(EAPIError):
            self.manager.refresh_status(account.record.id)
        self.assertEqual(self.manager.get(account.record.id).status, AccountStatus.QUOTA_EXHAUSTED)

    def test_domain_error_switches_domain_and_retries(self):
        # 账户记录旧域名；旧域名被判定不可用，切换到新域名后 profile 成功
        account = self.manager.add_account(name="A", email="a@b.c", password="pw")
        account.record.domain = "https://old.example"
        account.session.domain = "https://old.example"
        self.manager.save()
        self.manager._save_session(account)
        manager = AccountManager(
            paths=self.paths,
            settings=Settings(),
            domain_manager=StubDomains(best="https://zlib.gl", health={
                "https://old.example": DomainCheck(domain="https://old.example", status=DomainStatus.DIAMWALL_BLOCKED),
            }),
            client_factory=self.backend.factory,
        )
        try:
            manager.refresh_status(account.record.id, force=True)
            self.assertEqual(manager.get(account.record.id).record.domain, "https://zlib.gl")
            self.assertEqual(manager.get(account.record.id).status, AccountStatus.OK)
        finally:
            manager.close()

    def test_quota_exhausted_then_daily_reset(self):
        account = self.manager.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        self.backend.set_profile(account.record.id, 10, 10)
        self.manager.refresh_status(account.record.id)
        self.assertEqual(account.status, AccountStatus.QUOTA_EXHAUSTED)
        self.assertEqual(account.record.downloads_remaining, 0)
        # 模拟“昨天刷新的额度”
        account.record.quota_refreshed_at = "2000-01-01 09:00:00"
        self.assertTrue(self.manager.apply_daily_reset())
        self.assertEqual(account.status, AccountStatus.OK)
        self.assertEqual(account.record.downloads_remaining, -1)

    def test_mark_download_success_decrements_quota(self):
        account = self.manager.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        self.backend.set_profile(account.record.id, 8, 10)
        self.manager.refresh_status(account.record.id)
        self.manager.mark_download_success(account)
        self.assertEqual(account.record.downloads_today, 9)
        self.assertEqual(account.record.downloads_remaining, 1)
        self.manager.mark_download_success(account)
        self.assertEqual(account.record.downloads_remaining, 0)
        self.assertEqual(account.status, AccountStatus.QUOTA_EXHAUSTED)


class QuotaUnknownTest(AccountTestCase):
    """v1.31.0：额度未知（跨天重置后）要能被识别出来并只补刷这些账户。"""

    def _account(self, name, *, enabled=True):
        account = self.manager.add_account(name=name, cookies={"remix_userid": name, "remix_userkey": "K"})
        if not enabled:
            self.manager.set_enabled(account.record.id, False)
        return account

    def test_known_quota_is_not_reported_unknown(self):
        account = self._account("A")
        self.backend.set_profile(account.record.id, 2, 10)
        self.manager.refresh_status(account.record.id)
        self.assertEqual(self.manager.quota_unknown_ids(), [])

    def test_daily_reset_makes_exactly_those_accounts_unknown(self):
        refreshed = self._account("刚刷过的")
        self.backend.set_profile(refreshed.record.id, 2, 10)
        self.manager.refresh_status(refreshed.record.id)
        stale = self._account("昨天的")
        self.backend.set_profile(stale.record.id, 1, 10)
        self.manager.refresh_status(stale.record.id)
        stale.record.quota_refreshed_at = "2000-01-01 09:00:00"
        self.assertTrue(self.manager.apply_daily_reset())
        self.assertEqual(self.manager.quota_unknown_ids(), [stale.record.id])

    def test_disabled_and_logged_out_accounts_are_skipped(self):
        disabled = self._account("禁用", enabled=False)
        logged_out = self._account("没登录")
        logged_out.record.downloads_remaining = -1
        logged_out.set_status(AccountStatus.NOT_LOGGED_IN)
        self.manager.save()
        self.assertNotIn(disabled.record.id, self.manager.quota_unknown_ids())
        self.assertNotIn(logged_out.record.id, self.manager.quota_unknown_ids())

    def test_refresh_all_with_ids_only_touches_those_accounts(self):
        wanted = self._account("要刷的")
        other = self._account("别动的")
        wanted.record.downloads_remaining = -1
        other.record.downloads_remaining = -1
        self.manager.save()
        before = self.backend.profile_calls
        self.manager.refresh_all(force=True, ids=[wanted.record.id])
        self.assertEqual(self.backend.profile_calls - before, 1, "只应请求被点名的那一个账户")
        self.assertEqual(self.manager.get(wanted.record.id).record.downloads_remaining, 9)
        self.assertEqual(self.manager.get(other.record.id).record.downloads_remaining, -1)

    def test_refresh_all_with_unknown_ids_refreshes_nothing(self):
        self._account("A")
        before = self.backend.profile_calls
        self.assertEqual(self.manager.refresh_all(force=True, ids=[]), {})
        self.assertEqual(self.backend.profile_calls, before)


class SchedulingTest(AccountTestCase):
    def _make(self, name, today, limit, cookies_key="K"):
        account = self.manager.add_account(name=name, cookies={"remix_userid": name, "remix_userkey": cookies_key})
        self.backend.set_profile(account.record.id, today, limit)
        self.manager.refresh_status(account.record.id)
        return account

    def test_picks_account_with_quota(self):
        exhausted = self._make("耗尽", 10, 10)
        usable = self._make("可用", 3, 10)
        disabled = self._make("禁用", 0, 10)
        self.manager.set_enabled(disabled.record.id, False)
        chosen = self.manager.select_available_account()
        self.assertEqual(chosen.record.id, usable.record.id)
        self.assertEqual(self.manager.get(exhausted.record.id).status, AccountStatus.QUOTA_EXHAUSTED)

    def test_exclude_and_none(self):
        usable = self._make("可用", 3, 10)
        self.assertIsNone(self.manager.select_available_account(exclude=[usable.record.id]))

    def test_round_robin_prefers_least_recently_used(self):
        first = self._make("A", 1, 10)
        second = self._make("B", 1, 10)
        first.record.last_used_at = "2026-01-01 00:00:00"
        second.record.last_used_at = "2026-06-01 00:00:00"
        chosen = self.manager.select_available_account()
        self.assertEqual(chosen.record.id, first.record.id)

    def test_quota_summary(self):
        self._make("A", 3, 10)
        self._make("B", 10, 10)
        enabled, usable, remaining = self.manager.quota_summary()
        self.assertEqual(enabled, 2)
        self.assertEqual(usable, 1)
        self.assertEqual(remaining, 7)


class ApplySettingsTest(AccountTestCase):
    """设置变更（尤其代理）必须立刻生效并重建客户端。"""

    def test_proxy_change_closes_clients_and_updates_domain_manager(self):
        account = self.manager.add_account(name="A")
        self.manager.client_for(account, domain="https://zlib.bz")
        self.assertIsNotNone(account.client)
        self.manager.apply_settings(Settings(proxy="http://127.0.0.1:7890", domain="https://zlib.bz"))
        self.assertEqual(self.manager.settings.proxy, "http://127.0.0.1:7890")
        self.assertIsNone(account.client, "代理变化后旧客户端必须销毁")
        self.assertEqual(self.manager.domain_manager.proxy, "http://127.0.0.1:7890")

    def test_preferred_domains_change_is_treated_as_network_change(self):
        account = self.manager.add_account(name="A")
        self.manager.client_for(account, domain="https://zlib.bz")
        self.manager.apply_settings(Settings(preferred_domains=["https://zliba.ru"]))
        self.assertIsNone(account.client)
        self.assertEqual(self.manager.settings.preferred_domains, ["https://zliba.ru"])


if __name__ == "__main__":
    unittest.main()


class SessionSaveThrottleTest(AccountTestCase):
    def test_unchanged_session_is_not_rewritten_every_request(self):
        from unittest import mock
        account = self.manager.add_account(name="A", cookies={"remix_userid": "1", "remix_userkey": "K"})
        with mock.patch.object(self.manager.session_store, "save") as save:
            self.manager._save_session(account)
            self.manager._save_session(account)
            self.manager._save_session(account)
            self.assertLessEqual(save.call_count, 1, "关键字段不变时不重复写盘")
            before = save.call_count
            account.close_client()
            account.session.cookies["remix_userkey"] = "K2"
            self.manager._save_session(account)
            self.assertEqual(save.call_count, before + 1, "登录凭据变化时立即写盘")
            before = save.call_count
            self.manager._save_session(account, force=True)
            self.assertEqual(save.call_count, before + 1, "登录等场景强制写盘")
