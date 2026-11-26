# -*- coding: utf-8 -*-
"""网页版书目详情页解析：JSON-LD 字段、属性区块、/dl/ 刷新、合并时不覆盖已有值。"""

from __future__ import annotations

import unittest

from tests.zlib.fake_http import FakeSession, html_response
from zlib_dl import config, web_book
from zlib_dl.client import ZLibraryClient
from zlib_dl.errors import EAPIError, ParseError
from zlib_dl.models import Book

DOMAIN = "https://zlib.bz"

BOOK_PAGE = """<!DOCTYPE html><html><head>
<title>Sapiens | Yuval Noah Harari | download on Z-Library</title>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"WebSite","name":"Z-Library"}
</script>
<script type="application/ld+json">
{"@context":"https://schema.org","@type":"Book",
 "name":"Sapiens",
 "description":"Planet Earth is 4.5 billion years old. In just a fraction of that time, one species conquered it.",
 "author":[{"@type":"Person","name":"Yuval Noah Harari","url":"https://x/author/a"}],
 "publisher":{"@type":"Organization","name":"HarperCollins Publishers"},
 "image":"https://covers.example/sapiens.webp",
 "isbn":"9780062316097",
 "numberOfPages":464,
 "datePublished":2015,
 "inLanguage":{"@type":"Language","name":"english"},
 "review":{"@type":"Review","reviewBody":"",
   "reviewRating":{"@type":"AggregateRating","ratingValue":"5.0","ratingCount":1}}}
</script>
</head><body>
<h1 class="book-title" itemprop="name">Sapiens</h1>
<div class="details-buttons-container">
  <a class="btn btn-default dlButton addDownloadedBook" href="/dl/W0jDNM0nol"
     data-book_id="2639909" rel="nofollow">Download</a>
</div>
<div class='bookProperty property_year'>
  <div class='property_label'>Year:</div><div class="property_value">2015</div>
</div>
<div class='bookProperty property_edition'>
  <div class='property_label'>Edition:</div><div class="property_value">First U.S. edition</div>
</div>
<div class='bookProperty property_publisher'>
  <div class='property_label'>Publisher:</div><div class="property_value">HarperCollins Publishers</div>
</div>
<div class='bookProperty property_language'>
  <div class='property_label'>Language:</div><span class="property_value text-capitalize">English</span>
</div>
<div class='bookProperty property_file'>
  <div class='property_label'>File:</div><div class="property_value">EPUB, 13.48 MB</div>
</div>
</body></html>"""

# 用户上传的书没有简介、页数为 0，作者被模板包了一层花括号
THIN_PAGE = """<html><head>
<script type="application/ld+json">
{"@type":"Book","name":"汉奸刽子手曾国藩的一生","description":"",
 "author":[{"@type":"Person","name":"{范文澜}"}],
 "publisher":{"@type":"Organization","name":"新华书店发行"},
 "image":"https://covers.example/x.webp","isbn":"","numberOfPages":0,
 "datePublished":2026,"inLanguage":{"@type":"Language","name":"chinese"}}
</script></head><body>
<template><a href="/dl/MGmdpL77Mo" rel="nofollow" aria-hidden="true" hidden></a></template>
<div class='bookProperty property_file'>
  <div class='property_label'>File:</div><div class="property_value">EPUB, 755 KB</div>
</div>
</body></html>"""


class ParseBookPageTest(unittest.TestCase):
    def test_full_page_fields(self):
        data = web_book.parse_book_page(BOOK_PAGE, domain=DOMAIN)
        self.assertEqual(data["title"], "Sapiens")
        self.assertEqual(data["author"], "Yuval Noah Harari")
        self.assertEqual(data["publisher"], "HarperCollins Publishers")
        self.assertEqual(data["year"], "2015")
        self.assertEqual(data["language"], "english")
        self.assertEqual(data["edition"], "First U.S. edition")
        self.assertEqual(data["isbn"], "9780062316097")
        self.assertEqual(data["pages"], "464")
        self.assertEqual(data["rating"], "5.0")
        self.assertEqual(data["cover"], "https://covers.example/sapiens.webp")
        self.assertEqual(data["extension"], "epub")
        self.assertEqual(data["filesize_string"], "13.48 MB")
        self.assertEqual(data["filesize"], int(13.48 * 1024 ** 2))
        self.assertIn("4.5 billion", data["description"])
        self.assertEqual(data["download_url"], DOMAIN + "/dl/W0jDNM0nol")

    def test_thin_page_keeps_only_known_fields(self):
        data = web_book.parse_book_page(THIN_PAGE, domain=DOMAIN)
        self.assertEqual(data["author"], "范文澜", "模板包的花括号要去掉")
        self.assertNotIn("description", data, "空简介不能覆盖搜索结果里的旧值")
        self.assertNotIn("pages", data, "页数 0 视为网站未提供")
        self.assertNotIn("isbn", data)
        self.assertEqual(data["filesize_string"], "755 KB")
        self.assertEqual(data["download_url"], DOMAIN + "/dl/MGmdpL77Mo")

    def test_page_without_json_ld_returns_nothing(self):
        self.assertEqual(web_book.parse_book_page("<html><body>maintenance</body></html>", domain=DOMAIN), {})

    def test_parse_size_units(self):
        self.assertEqual(web_book.parse_size("13.48 MB"), int(13.48 * 1024 ** 2))
        self.assertEqual(web_book.parse_size("755 KB"), 755 * 1024)
        self.assertEqual(web_book.parse_size("1.5 GB"), int(1.5 * 1024 ** 3))
        self.assertEqual(web_book.parse_size(""), 0)


class BookFromWebTest(unittest.TestCase):
    def make_client(self):
        session = FakeSession()
        client = ZLibraryClient(domain=DOMAIN, session=session)
        return client, session

    def make_book(self, **kwargs):
        base = dict(id="2639909", hash="a" * 32, title="Sapiens", extension="epub",
                    filesize=14 * 1024 * 1024, href=DOMAIN + "/book/eGxQy1WQxO/sapiens.html",
                    download_url=DOMAIN + "/dl/OLDTOKEN")
        base.update(kwargs)
        return Book(**base)

    def test_merges_page_fields_and_keeps_identity(self):
        client, session = self.make_client()
        session.add("GET", "/book/eGxQy1WQxO/sapiens.html", html_response(BOOK_PAGE))

        full = client.book_from_web(self.make_book())

        self.assertEqual(full.id, "2639909")
        self.assertEqual(full.hash, "a" * 32)
        self.assertEqual(full.publisher, "HarperCollins Publishers")
        self.assertEqual(full.pages, "464")
        self.assertEqual(full.isbn, "9780062316097")
        self.assertEqual(full.rating, "5.0")
        self.assertIn("4.5 billion", full.description)
        # 页面上的 /dl/ token 比搜索结果里的新，应当覆盖
        self.assertEqual(full.download_url, DOMAIN + "/dl/W0jDNM0nol")

    def test_empty_page_values_do_not_erase_search_data(self):
        client, session = self.make_client()
        session.add("GET", "/book/x/y.html", html_response(THIN_PAGE))
        book = self.make_book(title="汉奸刽子手曾国藩的一生", description="搜索结果里的简介",
                              href=DOMAIN + "/book/x/y.html")

        full = client.book_from_web(book)

        self.assertEqual(full.description, "搜索结果里的简介", "页面简介为空时保留原值")
        self.assertEqual(full.download_url, DOMAIN + "/dl/MGmdpL77Mo")

    def test_missing_href_is_an_error(self):
        client, _ = self.make_client()
        with self.assertRaises(ParseError):
            client.book_from_web(self.make_book(href=""))

    # —— 缓存 ——

    def test_page_is_fetched_once_within_ttl(self):
        client, session = self.make_client()
        session.add("GET", "/book/eGxQy1WQxO/sapiens.html", html_response(BOOK_PAGE))
        book = self.make_book()

        client.book_from_web(book)
        client.book_from_web(book)

        page_calls = [c for c in session.calls if "/book/" in c.url]
        self.assertEqual(len(page_calls), 1, "同一页在缓存有效期内只抓一次")

    def test_cache_expiry_refetches(self):
        client, session = self.make_client()
        session.add("GET", "/book/eGxQy1WQxO/sapiens.html", html_response(BOOK_PAGE))
        book = self.make_book()

        client.book_from_web(book)
        url = book.href
        stamp, fields = client._book_page_cache[url]
        client._book_page_cache[url] = (stamp - config.BOOK_PAGE_CACHE_TTL - 1, fields)
        client.book_from_web(book)

        page_calls = [c for c in session.calls if "/book/" in c.url]
        self.assertEqual(len(page_calls), 2, "缓存过期后应重新抓取")

    # —— 详情统一入口 ——

    def test_web_book_detail_never_calls_eapi(self):
        client, session = self.make_client()
        session.add("GET", "/book/eGxQy1WQxO/sapiens.html", html_response(BOOK_PAGE))

        full = client.book_detail(self.make_book())

        self.assertEqual(full.publisher, "HarperCollins Publishers")
        self.assertFalse([c for c in session.calls if "/eapi/book/" in c.url])

    def test_legacy_book_uses_eapi_when_available(self):
        client, session = self.make_client()
        session.add_json("GET", "/eapi/book/5719912/ceb0ab",
                         {"success": 1, "book": {"id": 5719912, "hash": "ceb0ab", "title": "旧书",
                                                 "publisher": "老出版社"}})
        book = Book(id="5719912", hash="ceb0ab", title="旧书", href=DOMAIN + "/book/old/x.html")

        full = client.book_detail(book)

        self.assertEqual(full.publisher, "老出版社")
        self.assertFalse([c for c in session.calls if "/book/old/" in c.url], "EAPI 可用时不该抓页面")

    def test_legacy_book_falls_back_to_page_when_eapi_fails(self):
        # 搜索已经下线过一次；详情接口哪天也下线时，旧书仍要有简介和 ISBN
        client, session = self.make_client()
        session.add_json("GET", "/eapi/book/5719912/ceb0ab",
                         {"success": 0, "error": "Invalid hash"}, status=400)
        session.add("GET", "/book/eGxQy1WQxO/sapiens.html", html_response(BOOK_PAGE))
        book = Book(id="5719912", hash="ceb0ab", title="旧书",
                    href=DOMAIN + "/book/eGxQy1WQxO/sapiens.html")

        full = client.book_detail(book)

        self.assertEqual(full.isbn, "9780062316097")
        self.assertEqual(full.pages, "464")
        self.assertEqual(full.id, "5719912", "回退不应改变书目身份")

    def test_legacy_book_without_href_still_raises(self):
        client, session = self.make_client()
        session.add_json("GET", "/eapi/book/5719912/ceb0ab",
                         {"success": 0, "error": "Invalid hash"}, status=400)
        with self.assertRaises(EAPIError):
            client.book_detail(Book(id="5719912", hash="ceb0ab", title="旧书"))


if __name__ == "__main__":
    unittest.main()
