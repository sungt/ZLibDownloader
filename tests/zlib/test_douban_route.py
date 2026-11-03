# -*- coding: utf-8 -*-
"""v1.29 豆瓣连接方式（自动先直连 / 直连 / 走代理）与“连不上豆瓣时整体暂停”。"""

from __future__ import annotations

import time
import unittest
from unittest import mock

import requests

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib import test_douban_ratings as base
from tests.zlib.test_douban_ratings import FakeResponse, item, page
from zlib_dl.gui import douban_ratings as loader_module
from zlib_dl.models import Book, Settings
from zlib_dl.services.douban import (DoubanNetworkError, DoubanRating, DoubanService,
                                     network_reason)

PROXY = "http://127.0.0.1:10815"


class RouteSession:
    """按当前代理设置决定成功或失败的假会话：fail_on 里的出口（'' = 直连）抛连接错误。"""

    def __init__(self, fail_on=(), text=None):
        self.fail_on = set(fail_on)
        self.text = text if text is not None else page([item("活着")])
        self.headers = {}
        self.proxies = {}
        self.routes = []

    def get(self, url, params=None, timeout=None, **kwargs):
        route = self.proxies.get("https", "")
        self.routes.append(route)
        if route in self.fail_on:
            if route:
                raise requests.exceptions.ProxyError("Unable to connect to proxy")
            raise requests.exceptions.ConnectTimeout("timed out")
        return FakeResponse(self.text)

    def close(self):
        pass


class DoubanRouteServiceTest(unittest.TestCase):
    def service(self, route, session):
        return DoubanService(session=session, proxy_provider=lambda: PROXY, route_provider=lambda: route,
                             request_interval=0)

    def test_auto_tries_direct_first_and_falls_back_to_proxy_then_remembers(self):
        session = RouteSession(fail_on={""})
        service = self.service("auto", session)
        self.assertEqual(service.lookup("活着", "余华").value, "9.4")
        self.assertEqual(session.routes, ["", PROXY], "先直连，连不上再走代理")
        self.assertEqual(service.last_route, "代理")
        service.lookup("活着", "余华")
        self.assertEqual(session.routes[-1], PROXY, "记住上次成功的出口，不再每次先撞一次直连")

    def test_auto_prefers_direct_when_it_works(self):
        session = RouteSession()
        service = self.service("auto", session)
        service.lookup("活着")
        self.assertEqual(session.routes, [""])
        self.assertEqual(service.last_route, "直连")

    def test_auto_without_proxy_setting_is_just_direct(self):
        session = RouteSession(fail_on={""})
        service = DoubanService(session=session, proxy_provider=lambda: "", route_provider=lambda: "auto",
                                request_interval=0)
        with mock.patch("requests.utils.get_environ_proxies", return_value={}):
            with self.assertRaises(DoubanNetworkError):
                service.lookup("活着")
        self.assertEqual(session.routes, [""])

    def test_direct_and_proxy_modes_use_only_one_route(self):
        for route, expected in (("direct", ""), ("proxy", PROXY)):
            with self.subTest(route=route):
                session = RouteSession(fail_on={expected})
                with self.assertRaises(DoubanNetworkError) as caught:
                    self.service(route, session).lookup("活着")
                self.assertEqual(session.routes, [expected])
                self.assertIn("代理连不上" if expected else "连接超时", str(caught.exception))

    def test_both_routes_down_raises_network_error_with_reason(self):
        session = RouteSession(fail_on={"", PROXY})
        with self.assertRaises(DoubanNetworkError) as caught:
            self.service("auto", session).lookup("活着")
        self.assertIn("经代理：代理连不上", str(caught.exception))
        self.assertEqual(caught.exception.reason, "经代理：代理连不上")

    def test_network_reason_names(self):
        self.assertEqual(network_reason(requests.exceptions.ProxyError("x")), "代理连不上")
        self.assertEqual(network_reason(requests.exceptions.ReadTimeout("x")), "连接超时")
        self.assertEqual(network_reason(requests.exceptions.SSLError("x")), "TLS 握手失败")
        self.assertEqual(network_reason(requests.exceptions.ConnectionError(
            "('Connection aborted.', ConnectionResetError(10054))")), "连接被重置")

    def test_settings_default_and_normalize(self):
        self.assertEqual(Settings().douban_route, "auto")
        self.assertEqual(Settings.from_dict({"douban_route": "bogus"}).douban_route, "auto")
        self.assertEqual(Settings.from_dict({"douban_route": "direct"}).douban_route, "direct")


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class DoubanNetworkPauseGuiTest(unittest.TestCase):
    setUp = base.DoubanRatingGuiTest.setUp
    tearDown = base.DoubanRatingGuiTest.tearDown
    _pump = base.DoubanRatingGuiTest._pump
    wait = base.DoubanRatingGuiTest.wait
    show_search = base.DoubanRatingGuiTest.show_search

    def test_repeated_network_failures_pause_all_queries(self):
        books = [Book(id=str(i), hash="h%d" % i, title="书%d" % i, author="某人", extension="epub") for i in range(8)]
        loader = self.app.douban_loader
        calls = []

        def down(title, *args, **kwargs):
            calls.append(title)
            raise DoubanNetworkError("豆瓣请求失败（直连：连接超时），请检查网络与代理后重试", "直连：连接超时")

        with mock.patch.object(self.ctx.douban, "lookup", side_effect=down):
            self.show_search(books)
            self.assertTrue(self.wait(lambda: loader._pause_reason == "offline"), "连续连不上应整体暂停")
            self._pump(0.5)
        self.assertEqual(len(calls), loader_module.NETWORK_PAUSE_AFTER, "暂停后不再继续发请求")
        self.assertGreater(loader._blocked_until - time.time(), 60)
        self.assertTrue(loader.blocked_text().startswith(loader_module.OFFLINE_PREFIX))
        self.assertIn("连不上豆瓣（直连：连接超时）", self.app.douban_status_var.get())
        cell = self.app.search_table.tree.set("s-7-h7", "douban_rating")
        self.assertTrue(cell.startswith("暂停"), cell)
        self.assertTrue(loader.is_placeholder(cell))
        # 换了连接方式 / 点“立即重试”：清掉暂停，马上恢复查询
        with mock.patch.object(self.ctx.douban, "lookup",
                               return_value=DoubanRating(value="8.1", status="found", subject_id="5")):
            self.app.retry_douban_now()
            self.assertTrue(self.wait(lambda: self.app.search_table.tree.set("s-7-h7", "douban_rating") == "8.1"))
        self.assertEqual(loader._network_streak, 0)
        self.assertEqual(loader._pause_reason, "")

    def test_book_specific_errors_do_not_count_toward_pause(self):
        from zlib_dl.services.douban import DoubanError
        books = [Book(id=str(i), hash="h%d" % i, title="书%d" % i, author="某人", extension="epub") for i in range(6)]
        loader = self.app.douban_loader
        with mock.patch.object(self.ctx.douban, "lookup", side_effect=DoubanError("豆瓣页面不完整或格式已变化")):
            self.show_search(books)
            self.assertTrue(self.wait(lambda: len(loader._failed_keys) >= 5))
        self.assertEqual(loader._pause_reason, "", "页面问题只推迟那本书，不整体暂停")

    def test_route_setting_saved_from_settings_page(self):
        from zlib_dl.gui.settings_tools import CHOICE_LABELS
        self.app.show_page("settings")
        self._pump(0.2)
        self.app.setting_douban_route.set(CHOICE_LABELS["douban_route"]["proxy"])
        with mock.patch.object(self.app.douban_loader, "retry_now") as retry:
            self.app.save_settings()
            self.assertTrue(self.wait(lambda: self.ctx.settings.douban_route == "proxy"))
            self.assertTrue(self.wait(lambda: retry.called), "换了连接方式立即按新方式重试")
        self.assertEqual(self.ctx.douban.route_provider(), "proxy")


if __name__ == "__main__":
    unittest.main()
