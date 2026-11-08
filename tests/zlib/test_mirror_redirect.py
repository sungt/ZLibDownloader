# -*- coding: utf-8 -*-
"""官方镜像整站迁移：zliba.ru 把请求 302 到 z-lib.by 时，搜索 POST 不能被降级成 GET。

2026-11-09 实测：z-lib.gd / z-lib.gl / zlib.bz / article.sk 共用的服务器（79.124.59.190）全网不可达；
zliba.ru 整站 302 到新域名 z-lib.by。旧逻辑把 POST 改成 GET 跟随跳转，服务端回“Requested book not found”。
"""
from __future__ import annotations

import unittest

from tests.zlib.fake_http import FakeResponse, FakeSession, json_response
from zlib_dl import config
from zlib_dl.client import ZLibraryClient
from zlib_dl.domains import parse_allowed_domain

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


if __name__ == "__main__":
    unittest.main()
