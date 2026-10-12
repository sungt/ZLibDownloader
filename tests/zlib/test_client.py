# -*- coding: utf-8 -*-
"""ZLibraryClient 单测：登录（含 rpc.php 回退）、搜索、详情、格式、新书、历史、错误语义。"""

from __future__ import annotations

import re
import unittest
from unittest import mock

from tests.zlib.fake_http import FakeResponse, FakeSession, html_response, json_response
from zlib_dl import errors
from zlib_dl.client import ZLibraryClient
from zlib_dl.errors import (
    AuthError,
    BotProtectionError,
    EAPIError,
    HTTPStatusError,
    ParseError,
    SessionExpiredError,
)

DOMAIN = "https://zlib.bz"

LOGIN_OK = {"success": 1, "user": {"id": 123, "remix_userkey": "KEY", "email": "a@b.c"}}
SEARCH_BOOK = {
    "id": 5719912,
    "hash": "ceb0ab",
    "title": "中国现代小说史",
    "author": "夏志清",
    "year": 2016,
    "publisher": "浙江人民出版社",
    "language": "Chinese",
    "extension": "epub",
    "filesize": 1350804,
    "filesizeString": "1.29 MB",
    "cover": "https://covers.example/x.jpg",
    "description": "一部关于中国现代小说的文学史。",
    "href": "https://zlib.bz/book/n1y0DgpQw8/x",
    "identifier": "9787308112345",
}


def make_client(**kwargs):
    session = FakeSession()
    client = ZLibraryClient(domain=DOMAIN, session=session, **kwargs)
    return client, session


class LoginTest(unittest.TestCase):
    def test_eapi_login_success_sets_credentials(self):
        client, session = make_client()
        session.add("POST", "/eapi/user/login", json_response(LOGIN_OK))
        client.login("a@b.c", "secret")
        self.assertTrue(client.logged_in)
        self.assertEqual(client.user_id, "123")
        call = session.calls[0]
        self.assertEqual(call.form()["email"], "a@b.c")
        self.assertEqual(call.form()["password"], "secret")
        self.assertEqual(call.header("remix-userid"), "")  # 登录请求本身不带旧凭据
        self.assertEqual(session.cookies.get("remix_userid", domain="zlib.bz"), "123")
        self.assertEqual(session.cookies.get("remix_userkey", domain="zlib.bz"), "KEY")

    def test_authenticated_request_carries_headers_and_cookies(self):
        client, session = make_client()
        session.add("POST", "/eapi/user/login", json_response(LOGIN_OK))
        client.login("a@b.c", "secret")
        session.add_json("GET", "/eapi/user/profile",
                         {"success": 1, "user": {"downloads_today": 3, "downloads_limit": 10}})
        limit = client.profile(force=True)
        self.assertEqual((limit.daily_amount, limit.daily_allowed, limit.daily_remaining), (3, 10, 7))
        call = session.calls[-1]
        self.assertEqual(call.header("remix-userid"), "123")
        self.assertEqual(call.header("remix-userkey"), "KEY")
        self.assertEqual(call.header("Accept"), "application/json")

    def test_eapi_login_rejected_falls_back_to_rpc(self):
        client, session = make_client()
        session.add_json("POST", "/eapi/user/login",
                         {"success": 0, "error": "Authorization failed"}, status=400)
        session.add("POST", "/rpc.php",
                    FakeResponse(200, b'{"response":{}}',
                                 {"Content-Type": "application/json"},
                                 set_cookies={"remix_userid": "42", "remix_userkey": "K2"}))
        client.login("a@b.c", "secret")
        self.assertTrue(client.logged_in)
        self.assertEqual(client.mode, "eapi")
        self.assertEqual(session.calls[-1].form()["action"], "login")
        self.assertEqual(session.calls[-1].form()["gg_json_mode"], "1")

    def test_rpc_validation_error_becomes_auth_error(self):
        client, session = make_client()
        session.add_json("POST", "/eapi/user/login",
                         {"success": 0, "error": "Authorization failed"}, status=400)
        session.add_json("POST", "/rpc.php",
                         {"response": {"validationError": "Incorrect email or password"}})
        with self.assertRaises(AuthError) as ctx:
            client.login("a@b.c", "wrong")
        self.assertIn("Incorrect email or password", str(ctx.exception))

    def test_eapi_login_without_credentials_falls_back(self):
        client, session = make_client()
        session.add_json("POST", "/eapi/user/login", {"success": 1, "user": {"id": 1}})
        session.add("POST", "/rpc.php", FakeResponse(200, b'{"response":{}}',
                                                     {"Content-Type": "application/json"}))
        with self.assertRaises(AuthError):
            client.login("a@b.c", "secret")

    def test_login_with_cookies_verifies_profile(self):
        client, session = make_client()
        session.add_json("GET", "/eapi/user/profile",
                         {"success": 1, "user": {"downloads_today": 0, "downloads_limit": 10}})
        limit = client.login_with_cookies({"remix_userid": "7", "remix_userkey": "K"})
        self.assertEqual(limit.daily_remaining, 10)


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.client, self.session = make_client()
        self.client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})

    def test_search_maps_fields_and_params(self):
        self.session.add_json("POST", "/eapi/book/search", {
            "success": 1,
            "books": [SEARCH_BOOK, {**SEARCH_BOOK, "id": "5719913", "hash": "ffff", "extension": "PDF"}],
            "pagination": {"current": 1, "total_pages": 155, "total_items": 463},
        })
        page = self.client.search("中国现代小说史", languages=["chinese"], extensions=["epub"],
                                  order="date_created")
        form = self.session.calls[-1].form()
        self.assertEqual(form["message"], "中国现代小说史")
        self.assertEqual(form["languages[]"], "chinese")
        self.assertEqual(form["extensions[]"], "epub")
        self.assertEqual(form["order"], "date_created")
        self.assertEqual(page.page, 1)
        self.assertEqual(page.total_pages, 155)
        self.assertEqual(page.total_items, 463)
        first = page.books[0]
        self.assertEqual(first.id, "5719912")
        self.assertEqual(first.title, "中国现代小说史")
        self.assertEqual(first.isbn, "9787308112345")
        self.assertEqual(first.filesize, 1350804)
        self.assertEqual(first.download_url, DOMAIN + "/eapi/book/5719912/ceb0ab/file")
        self.assertEqual(page.books[1].display_extension, "PDF")

    def test_pagination_defaults_to_requested_page(self):
        self.session.add_json("POST", "/eapi/book/search", {"success": 1, "books": []})
        page = self.client.search("dune", page=3)
        self.assertEqual(page.page, 3)

    def test_eapi_error_envelope_preserved(self):
        self.session.add_json("POST", "/eapi/book/search",
                              {"success": 0, "error": "Daily limit reached"}, status=400)
        with self.assertRaises(EAPIError) as ctx:
            self.client.search("dune")
        self.assertIn("Daily limit reached", str(ctx.exception))
        self.assertTrue(errors.is_quota_error(ctx.exception))

    def test_empty_query_rejected(self):
        with self.assertRaises(ParseError):
            self.client.search("   ")


class ResponseSemanticsTest(unittest.TestCase):
    def setUp(self):
        self.client, self.session = make_client()
        self.client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})

    def test_please_login_is_auth_error(self):
        self.session.add_json("GET", "/eapi/user/profile", {"success": 0, "error": "Please login"})
        with self.assertRaises(EAPIError) as ctx:
            self.client.profile(force=True)
        self.assertTrue(errors.is_auth_error(ctx.exception))

    def test_login_page_instead_of_json_means_expired(self):
        self.session.add_json("POST", "/eapi/book/search",
                              {"success": 0, "error": "Please login"})
        self.session.routes.clear()
        self.session.add("POST", "/eapi/book/search",
                         html_response('<html><form id="loginForm"></form></html>'))
        with self.assertRaises(SessionExpiredError):
            self.client.search("dune")

    def test_plain_html_is_parse_error(self):
        self.session.add("POST", "/eapi/book/search", html_response("<html><body>maintenance</body></html>"))
        with self.assertRaises(ParseError) as ctx:
            self.client.search("dune")
        self.assertIn("不是 JSON", str(ctx.exception))

    def test_diamwall_status(self):
        self.session.add("POST", "/eapi/book/search", FakeResponse(517, b"", {"Content-Type": "text/html"}))
        with self.assertRaises(BotProtectionError):
            self.client.search("dune")

    def test_diamwall_title_page(self):
        self.session.add("POST", "/eapi/book/search",
                         html_response("<html><title>Access denied - DiamWall</title></html>"))
        with self.assertRaises(BotProtectionError):
            self.client.search("dune")

    def test_http_error_without_envelope(self):
        self.session.add("POST", "/eapi/book/search", FakeResponse(500, b"oops", {"Content-Type": "text/plain"}))
        with self.assertRaises(HTTPStatusError) as ctx:
            self.client.search("dune")
        self.assertEqual(ctx.exception.status_code, 500)
        self.assertFalse(ctx.exception.retryable)

    def test_retryable_502_is_marked(self):
        self.session.add("POST", "/eapi/book/search", FakeResponse(502, b"bad gateway"))
        with self.assertRaises(HTTPStatusError) as ctx:
            self.client.search("dune")
        self.assertTrue(ctx.exception.retryable)
        self.assertEqual(errors.classify(ctx.exception), "network")

    def test_retryable_503_is_retried_then_succeeds(self):
        self.session.add("POST", "/eapi/book/search", [
            FakeResponse(503, b"busy"),
            json_response({"success": 1, "books": [], "pagination": {"current": 1, "total_pages": 0}}),
        ])
        with mock.patch("zlib_dl.client._api_retry_sleep") as sleep:
            page = self.client.search("dune")
        self.assertEqual(len(self.session.calls), 2, "第一次 503 后应自动重试")
        sleep.assert_called_once()
        self.assertEqual(page.page, 1)

    def test_non_retryable_500_is_not_retried(self):
        self.session.add("POST", "/eapi/book/search", FakeResponse(500, b"oops"))
        with mock.patch("zlib_dl.client._api_retry_sleep") as sleep:
            with self.assertRaises(HTTPStatusError):
                self.client.search("dune")
        self.assertEqual(len(self.session.calls), 1)
        sleep.assert_not_called()

    def test_login_failure_is_not_retried(self):
        client, session = make_client()
        session.add("POST", "/eapi/user/login", FakeResponse(503, b"busy"))
        with mock.patch("zlib_dl.client._api_retry_sleep") as sleep:
            with self.assertRaises(HTTPStatusError):
                client.login("a@b.c", "secret")
        self.assertEqual(len(session.calls), 1, "登录不应自动重试")
        sleep.assert_not_called()


class BookAndFormatTest(unittest.TestCase):
    def setUp(self):
        self.client, self.session = make_client()
        self.client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})

    def test_book_detail_uses_id_hash_path(self):
        self.session.add("GET", re.compile(r"/eapi/book/123/abc$"),
                         json_response({"success": 1, "book": {**SEARCH_BOOK, "id": 123, "hash": "abc"}}))
        book = self.client.book(123, "abc")
        self.assertEqual(book.id, "123")
        self.assertEqual(book.hash, "abc")
        self.assertIn("/eapi/book/123/abc", self.session.calls[-1].url)

    def test_book_missing_object_keeps_id_hash(self):
        """与参考项目 fetchBookEAPI 一致：book 缺失时仍用入参补齐 id/hash，不报错。"""
        self.session.add("GET", re.compile(r"/eapi/book/123/abc$"), json_response({"success": 1}))
        book = self.client.book("123", "abc")
        self.assertEqual((book.id, book.hash), ("123", "abc"))
        self.assertEqual(book.title, "")

    def test_choose_format_follows_preference(self):
        self.session.add("GET", re.compile(r"/eapi/book/9/ff/formats$"), json_response({
            "success": 1,
            "books": [
                {"id": 1, "hash": "a", "extension": "azw3", "filesize": 200},
                {"id": 2, "hash": "b", "extension": "epub", "filesize": 100},
                {"id": 3, "hash": "c", "extension": "pdf", "filesize": 300},
            ],
        }))
        chosen = self.client.choose_format("9", "ff", ["PDF", "EPUB"])
        self.assertEqual((chosen.id, chosen.extension), ("3", "pdf"))

    def test_choose_format_falls_back_when_formats_fail(self):
        self.session.add("GET", re.compile(r"/eapi/book/9/ff/formats$"), FakeResponse(500, b"oops"))
        chosen = self.client.choose_format("9", "ff", ["EPUB"], fallback_extension="mobi")
        self.assertEqual((chosen.id, chosen.hash, chosen.extension), ("9", "ff", "mobi"))

    def test_choose_format_preserves_original_epub_when_variants_are_pdf(self):
        self.session.add("GET", re.compile(r"/eapi/book/9/ff/formats$"), json_response({
            "success": 1,
            "books": [{"id": 3, "hash": "c", "extension": "pdf", "filesize": 300}],
        }))
        chosen = self.client.choose_format("9", "ff", ["EPUB", "PDF"], fallback_extension="epub")
        self.assertEqual((chosen.id, chosen.hash, chosen.extension), ("9", "ff", "epub"))

    def test_choose_format_uses_fallback_extension_if_not_in_preference(self):
        self.session.add("GET", re.compile(r"/eapi/book/9/ff/formats$"), json_response({
            "success": 1,
            "books": [{"id": 1, "hash": "a", "extension": "mobi", "filesize": 5}],
        }))
        chosen = self.client.choose_format("9", "ff", ["EPUB"], fallback_extension="mobi")
        self.assertEqual(chosen.extension, "mobi")


class RecentlyHistoryTest(unittest.TestCase):
    def setUp(self):
        self.client, self.session = make_client()
        self.client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})

    def test_recently_parses_books(self):
        self.session.add_json("GET", "/eapi/book/recently",
                              {"success": 1, "books": [SEARCH_BOOK]})
        books = self.client.recently()
        self.assertEqual(len(books), 1)
        self.assertEqual(books[0].id, "5719912")

    def test_recently_empty_envelope(self):
        self.session.add_json("GET", "/eapi/book/recently", {"success": 1})
        self.assertEqual(self.client.recently(), [])

    def test_history_pagination_and_ordering_param(self):
        self.session.add_json("GET", "/eapi/user/book/downloaded", {
            "success": 1,
            "books": [{**SEARCH_BOOK, "downloaded_at": "2026-10-01"}],
            "pagination": {"current": 2, "total_pages": 4},
        })
        page = self.client.history(page=2, limit=50, order="date")
        self.assertEqual(page.page, 2)
        self.assertEqual(page.total_pages, 4)
        self.assertEqual(page.books[0].date, "2026-10-01")
        call = self.session.calls[-1]
        self.assertEqual(dict(call.params)["page"], "2")

    def test_available_domains(self):
        self.session.add_json("GET", "/eapi/info/domains",
                              {"success": 1, "domains": [{"domain": "z-library.sk"}, {"domain": "zlib.bz"}]})
        self.assertEqual(self.client.available_domains(), ["z-library.sk", "zlib.bz"])


class CrossHostCredentialsTest(unittest.TestCase):
    def test_credentials_stripped_on_cross_host_redirect(self):
        client, session = FakeSession(), None
        session = FakeSession()
        client = ZLibraryClient(domain=DOMAIN, session=session)
        client.set_cookies({"remix_userid": "5", "remix_userkey": "K"})
        # 第一次 302 到 CDN，第二次返回 JSON
        session.add("GET", re.compile(r"^https://zlib\.bz/eapi/user/profile$"),
                    FakeResponse(302, b"", {"Location": "https://cdn.example/profile"}))
        session.add("GET", "https://cdn.example/profile",
                    json_response({"success": 1, "user": {"downloads_today": 1, "downloads_limit": 10}}))
        client.profile(force=True)
        first, second = session.calls[0], session.calls[1]
        self.assertEqual(first.header("remix-userid"), "5")
        self.assertEqual(second.header("remix-userid"), "")
        self.assertEqual(second.header("remix-userkey"), "")


if __name__ == "__main__":
    unittest.main()
