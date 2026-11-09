# -*- coding: utf-8 -*-
"""域名故障切换（v1.34.1–v1.34.2）。

官方镜像整站迁移：zliba.ru 把请求 302 到 z-lib.by 时，搜索 POST 不能被降级成 GET。

2026-11-09 实测：z-lib.gd / z-lib.gl / zlib.bz / article.sk 共用的服务器（79.124.59.190）全网不可达；
zliba.ru 整站 302 到新域名 z-lib.by。旧逻辑把 POST 改成 GET 跟随跳转，服务端回“Requested book not found”。
"""
from __future__ import annotations

import unittest

from tests.zlib.fake_http import FakeResponse, FakeSession, json_response
from zlib_dl import config
from zlib_dl.client import ZLibraryClient
from zlib_dl import domains
from zlib_dl.domains import parse_allowed_domain, probe_search_api

BOOK = {"id": 1, "hash": "abc", "title": "测试书", "author": "某人", "extension": "epub"}


class MirrorWhitelistTest(unittest.TestCase):
    def test_new_official_domain_is_whitelisted(self):
        self.assertIn("z-lib.by", config.ALLOWED_DOMAIN_SUFFIXES)
        self.assertEqual(parse_allowed_domain("https://Z-Lib.BY/"), "https://z-lib.by")
        self.assertIn("https://z-lib.by", config.DEFAULT_PROBE_DOMAINS)


class MirrorRedirectTest(unittest.TestCase):
    def make(self, domain="https://zliba.ru"):
        session = FakeSession()
        client = ZLibraryClient(domain=domain, session=session)
        client.set_cookies({"remix_userid": "5", "remix_userkey": "K"})
        return client, session

    def test_search_post_survives_mirror_redirect(self):
        client, session = self.make()
        session.add("POST", "https://zliba.ru/eapi/book/search",
                    FakeResponse(302, b"", {"Location": "https://z-lib.by/eapi/book/search"}))
        session.add("POST", "https://z-lib.by/eapi/book/search",
                    json_response({"success": 1, "books": [BOOK], "pagination": {"current": 1, "total_pages": 1}}))
        with self.assertLogs("zlib", level="INFO") as logs:
            page = client.search("历史")
        self.assertEqual([b.title for b in page.books], ["测试书"])
        first, second = session.calls[0], session.calls[1]
        self.assertEqual(second.method, "POST", "镜像跳转后仍是 POST")
        self.assertEqual(second.form().get("message"), "历史", "表单随跳转一起提交")
        self.assertEqual(second.header("remix-userid"), "5", "官方镜像之间保留登录凭据")
        self.assertTrue(any("https://zliba.ru 已跳转到 https://z-lib.by" in line for line in logs.output))

    def test_non_mirror_redirect_still_downgrades_and_strips_credentials(self):
        client, session = self.make(domain="https://zlib.bz")
        session.add("POST", "https://zlib.bz/eapi/book/search",
                    FakeResponse(302, b"", {"Location": "https://cdn.example/eapi/book/search"}))
        session.add("GET", "https://cdn.example/eapi/book/search",
                    json_response({"success": 1, "books": []}))
        client.search("历史")
        second = session.calls[1]
        self.assertEqual(second.method, "GET")
        self.assertEqual(second.header("remix-userid"), "")

    def test_mirror_redirect_to_other_path_keeps_old_rules(self):
        """跳到镜像的别的路径（如登录页）不是整站迁移，按原规则降级为 GET。"""
        client, session = self.make()
        session.add("POST", "https://zliba.ru/eapi/book/search",
                    FakeResponse(302, b"", {"Location": "https://z-lib.by/"}))
        session.add("GET", "https://z-lib.by/", json_response({"success": 1, "books": []}))
        client.search("历史")
        self.assertEqual(session.calls[1].method, "GET")


class SearchProbeQueryTest(unittest.TestCase):
    """2026-11-09：新后端把 the/a/of/and 当作非法搜索词（HTTP 400），探测词用 the 会让所有域名验证失败。"""

    REJECTED = '{"success":0,"error":"Search query is incorrect!"}'

    def probe(self, response):
        session = FakeSession()
        session.add("POST", "https://z-lib.by/eapi/book/search", response)
        return probe_search_api("https://z-lib.by", session=session, timeout=1), session

    def test_default_probe_word_is_not_a_stopword(self):
        self.assertNotIn(domains.SEARCH_PROBE_QUERY.lower(), {"the", "a", "an", "of", "and", "to", "in"})
        _probe, session = self.probe(json_response({"success": 1, "books": [BOOK]}))
        self.assertEqual(session.calls[0].form().get("message"), domains.SEARCH_PROBE_QUERY)

    def test_rejected_probe_word_still_counts_as_usable(self):
        probe, _ = self.probe(FakeResponse(400, self.REJECTED, {"Content-Type": "application/json"}))
        self.assertTrue(probe.ok, "接口回了“搜索词不对”，说明搜索接口本身可用")
        self.assertIn("探测词", probe.detail)
        probe, _ = self.probe(json_response({"success": 0, "error": "Search query is incorrect!"}))
        self.assertTrue(probe.ok)

    def test_other_400_is_still_a_failure(self):
        probe, _ = self.probe(FakeResponse(400, '{"success":0,"error":"Bad request"}',
                                           {"Content-Type": "application/json"}))
        self.assertFalse(probe.ok)
        probe, _ = self.probe(FakeResponse(400, "<html>Search query is incorrect</html>",
                                           {"Content-Type": "text/html"}))
        self.assertFalse(probe.ok, "HTML 页面不算 JSON 接口响应")


if __name__ == "__main__":
    unittest.main()
