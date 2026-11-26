# -*- coding: utf-8 -*-
"""网页版搜索通道：卡片解析、筛选参数、EAPI 被关闭后的回退、/dl/ 下载入口。

背景见 zlib_dl/web_search.py 的模块注释：2026-11-25 起 /eapi/book/search 对所有请求
（含匿名）返回 400 Access denied，只能改走 /s/ 页面。
"""

from __future__ import annotations

import os
import re
import unittest

from tests.zlib.book_fixtures import EPUB_BYTES
from tests.zlib.fake_http import FakeResponse, FakeSession, html_response, json_response
from zlib_dl import web_search
from zlib_dl.client import ZLibraryClient
from zlib_dl.errors import EAPIError, DownloadIncompleteError, ParseError, SessionExpiredError
from zlib_dl.models import Book

DOMAIN = "https://zlib.bz"
FILE_ROUTE = re.compile(r"/eapi/book/5719912/ceb0ab/file$")

CARD_HTML = """<div id="searchResultBox">
  <div class="book-item resItemBoxBooks ">
    <z-bookcard
        id="129506966"
        isbn="9787020002207"
        termshash="a490ddc7042da11a525b97e716bf847e"
        href="/book/p23Jzl1mjO/han-jian.html"
        download="/dl/njOdD876kA"
        publisher="新华书店发行"
        language="Chinese"
        year="2026"
        extension="epub"
        filesize="755 KB"
        rating="4.5"
        quality="5">
      <img data-src="https://covers.example/a.jpg" />
      <div slot="title">汉奸刽子手曾国藩的一生</div>
      <div slot="author">范文澜</div>
      <div slot="note"></div>
    </z-bookcard>
  </div>
  <div class="book-item resItemBoxBooks ">
    <z-bookcard id="5928192" termshash="92ab5ea933cf300917a337bc6ca94c9a"
        href="/book/9gkq5y812m/ati.html" download="/dl/Oj5g02aOod"
        language="English" year="2020" extension="pdf" filesize="12.51 MB">
      <img data-src="https://covers.example/b.jpg" />
      <div slot="title">ATI TEAS Study Manual</div>
      <div slot="author">Test Prep Books</div>
    </z-bookcard>
  </div>
  <div class="paginator"><noscript><a href="/s/dune?page=3">next page</a></noscript></div>
  <script>
    var pagerOptions = {
        pagesTotal: 3,
        pagesSpan: 10,
        pageCurrent: 2,
        baseUrl: '/s/?page=%number%'
    };
  </script>
</div>"""


def make_client(**kwargs):
    session = FakeSession()
    client = ZLibraryClient(domain=DOMAIN, session=session, **kwargs)
    return client, session


class WebSearchParseTest(unittest.TestCase):
    def test_cards_map_to_books(self):
        books = web_search.parse_books(CARD_HTML, domain=DOMAIN)
        self.assertEqual(len(books), 2)
        first = books[0]
        self.assertEqual(first.id, "129506966")
        self.assertEqual(first.hash, "a490ddc7042da11a525b97e716bf847e")
        self.assertEqual(first.title, "汉奸刽子手曾国藩的一生")
        self.assertEqual(first.author, "范文澜")
        self.assertEqual(first.publisher, "新华书店发行")
        self.assertEqual(first.year, "2026")
        self.assertEqual(first.language, "Chinese")
        self.assertEqual(first.extension, "epub")
        self.assertEqual(first.filesize, 755 * 1024)
        self.assertEqual(first.filesize_string, "755 KB")
        self.assertEqual(first.cover, "https://covers.example/a.jpg")
        self.assertEqual(first.href, DOMAIN + "/book/p23Jzl1mjO/han-jian.html")

    def test_download_url_points_at_web_entry(self):
        book = web_search.parse_books(CARD_HTML, domain=DOMAIN)[0]
        # 新后端的书用 32 位 termshash，EAPI 的 /file 不认，必须留 /dl/{token}
        self.assertEqual(book.download_url, DOMAIN + "/dl/njOdD876kA")

    def test_pager_reads_pages_total_and_current(self):
        self.assertEqual(web_search.parse_pager(CARD_HTML), (2, 3))

    def test_pager_without_controls_is_single_page(self):
        self.assertEqual(web_search.parse_pager("<div>no pager</div>"), (1, 1))

    def test_parse_size_units(self):
        self.assertEqual(web_search.parse_size("430.04 MB"), int(430.04 * 1024 * 1024))
        self.assertEqual(web_search.parse_size("1.5 GB"), int(1.5 * 1024 ** 3))
        self.assertEqual(web_search.parse_size("900 KB"), 900 * 1024)
        self.assertEqual(web_search.parse_size(""), 0)
        self.assertEqual(web_search.parse_size("未知"), 0)

    def test_chinese_codes_collapse_to_one_web_param(self):
        # 网页版一个 languages 参数只认一个值，且 chinese 已涵盖简繁
        self.assertEqual(web_search.web_languages(["zh-Hans", "zh-Hant"]), ["chinese"])
        self.assertEqual(web_search.web_languages(["en"]), ["english"])
        self.assertEqual(web_search.web_languages(["zh-Hant"]), ["chinese"])
        self.assertEqual(web_search.web_languages(None), [])

    def test_build_search_path(self):
        path = web_search.build_search_path("三体", page=2, year_from=2015, year_to=2026,
                                            languages=["chinese"], order="date")
        self.assertTrue(path.startswith("/s/%E4%B8%89%E4%BD%93?"))
        self.assertIn("page=2", path)
        self.assertIn("yearFrom=2015", path)
        self.assertIn("yearTo=2026", path)
        self.assertIn("languages=chinese", path)
        self.assertIn("order=date", path)

    def test_build_search_path_without_query_keeps_filters(self):
        # “最近收录”就是空关键词 + 只有筛选
        path = web_search.build_search_path("", year_from=2024, year_to=2026, languages=["chinese"])
        self.assertTrue(path.startswith("/s/?"))
        self.assertIn("yearFrom=2024", path)
        self.assertIn("languages=chinese", path)


# 零结果页：真实页面里会塞一张 hidden 的占位卡（counter 0），不能当成一本书
EMPTY_PAGE = """<div id="searchResultBox">
  <div class="book-item resItemBoxBooks" hidden aria-hidden="true">
    <div class="counter">0</div>
    <z-bookcard id="69861933" isbn="" termshash="abc" href="/book/V2VZAaJeY2/zzqqxx.html"
        download="/dl/PLACEHOLDER" language="English" year="2020" extension="pdf" filesize="1.2 MB">
      <div slot="title">zzqqxx9999notexist</div>
      <div slot="author"></div>
    </z-bookcard>
  </div>
  <div class="notFound color3">Nothing found</div>
</div>"""

HIDDEN_ONLY_PAGE = EMPTY_PAGE.replace('<div class="notFound color3">Nothing found</div>', "")


class EmptyResultTest(unittest.TestCase):
    def test_hidden_placeholder_card_is_not_a_book(self):
        self.assertEqual(web_search.parse_books(EMPTY_PAGE, domain=DOMAIN), [])

    def test_hidden_card_skipped_even_without_not_found_marker(self):
        # 空态文案是英文且可能改版，hidden 才是硬依据
        self.assertEqual(web_search.parse_books(HIDDEN_ONLY_PAGE, domain=DOMAIN), [])

    def test_empty_page_reports_single_page(self):
        page = web_search.parse_search_page(EMPTY_PAGE, domain=DOMAIN, query="zzqqxx")
        self.assertEqual(page.books, [])
        self.assertEqual(page.total_pages, 1)

    def test_unrecognized_page_raises_instead_of_silent_zero(self):
        # 站点改版把卡片换掉时，宁可报错，也不要静默返回 0 本
        broken = '<div id="searchResultBox"><div class="book-item"><div>新版卡片</div></div></div>'
        with self.assertRaises(ParseError):
            web_search.parse_search_page(broken, domain=DOMAIN, query="dune")


class WebSearchFallbackTest(unittest.TestCase):
    def _block_eapi(self, session):
        session.add_json("POST", "/eapi/book/search", {"success": 0, "error": "Access denied"}, status=400)

    def test_access_denied_falls_back_to_web_page(self):
        client, session = make_client()
        self._block_eapi(session)
        session.add("GET", "/s/dune", html_response(CARD_HTML))

        page = client.search("dune")

        self.assertEqual(len(page.books), 2)
        # 返回的是“请求的逻辑页”，不是前端 pagerOptions 里的 pageCurrent：
        # limit 小于 50 时要按全局窗口换算网页页码，逻辑页与网页页不再一一对应。
        self.assertEqual(page.page, 1)
        self.assertEqual(page.total_pages, 3)
        self.assertEqual(page.books[0].download_url, DOMAIN + "/dl/njOdD876kA")
        self.assertTrue(any(call.method == "GET" and "/s/dune" in call.url for call in session.calls))

    def test_fallback_remembers_blocked_eapi(self):
        client, session = make_client()
        self._block_eapi(session)
        session.add("GET", "/s/dune", html_response(CARD_HTML))

        client.search("dune")
        client.search("dune")

        eapi_calls = [c for c in session.calls if c.method == "POST" and "/eapi/book/search" in c.url]
        self.assertEqual(len(eapi_calls), 1, "判定被关闭后不应再白试 EAPI")

    def test_access_denied_by_policy_is_still_an_error(self):
        # 带限定的拒绝是真正的账户问题，换网页版也没有意义
        client, session = make_client()
        session.add_json("POST", "/eapi/book/search",
                         {"success": 0, "error": "Access denied by policy"}, status=403)
        with self.assertRaises(EAPIError):
            client.search("dune")

    def test_web_search_respects_limit_window(self):
        client, session = make_client()
        self._block_eapi(session)
        session.add("GET", "/s/dune", html_response(CARD_HTML))
        session.add("GET", "/s/dune?page=2", html_response(CARD_HTML))

        page = client.search("dune", page=1, limit=1)

        self.assertEqual(len(page.books), 1)
        self.assertEqual(page.books[0].id, "129506966")

    def test_resolve_file_link_follows_web_redirect(self):
        client, session = make_client()
        session.add("GET", "/dl/TOKEN", FakeResponse(302, b"", {"Location": "https://cdn.example/x.epub"},
                                                     url=DOMAIN + "/dl/TOKEN"))
        link = client.resolve_file_link(Book(id="1", hash="h", title="书名", extension="epub",
                                             download_url=DOMAIN + "/dl/TOKEN"))
        self.assertEqual(link.url, "https://cdn.example/x.epub")
        self.assertEqual(link.extension, "epub")

    def test_login_interstitial_is_session_error_not_a_file(self):
        # 会话失效/未登录时 /dl/ 回 200 的“Downloading …”网页，不能当文件地址
        client, session = make_client()
        session.add("GET", "/dl/TOKEN", FakeResponse(
            200, b"<html><title>Downloading Sapiens</title></html>",
            {"Content-Type": "text/html; charset=UTF-8"}, url=DOMAIN + "/dl/TOKEN"))
        with self.assertRaises(SessionExpiredError):
            client.resolve_file_link(Book(id="1", hash="h", title="书名", download_url=DOMAIN + "/dl/TOKEN"))

    def test_legacy_eapi_file_still_used_for_old_books(self):
        client, session = make_client()
        session.add_json("GET", "/eapi/book/5719912/ceb0ab/file",
                         {"success": 1, "file": {"downloadLink": "https://cdn.example/old.epub"}})
        link = client.resolve_file_link(Book(id="5719912", hash="ceb0ab", title="旧书"))
        self.assertEqual(link.url, "https://cdn.example/old.epub")


class WebEntryDownloadTest(unittest.TestCase):
    """网页版书目的下载：/dl/{token} → 302 → CDN，且不能用展示用的大小做精确校验。"""

    def setUp(self):
        import tempfile
        self._tmp_obj = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp_obj.name

    def tearDown(self):
        self._tmp_obj.cleanup()

    def _web_book(self, display_size):
        return Book(id="129506966", hash="a490ddc7042da11a525b97e716bf847e",
                    title="汉奸刽子手曾国藩的一生", extension="epub", filesize=display_size,
                    download_url=DOMAIN + "/dl/njOdD876kA")

    def test_approximate_display_size_does_not_fail_completion(self):
        # 卡片写 "755 KB"（四舍五入），真实文件多几 KB；按展示值校验会让每本书都在收尾时失败。
        client, session = make_client(download_retries=0)
        session.routes.clear()
        session.add("GET", "/dl/njOdD876kA", FakeResponse(302, b"", {"Location": "https://cdn.example/x.epub"}))
        session.add("GET", "https://cdn.example/x.epub",
                    FakeResponse(200, EPUB_BYTES, {"Content-Length": str(len(EPUB_BYTES)),
                                                   "Content-Type": "application/epub+zip"}))
        result = client.download(self._web_book(len(EPUB_BYTES) + 4096), self.tmp)
        self.assertEqual(os.path.getsize(result.path), len(EPUB_BYTES))

    def test_legacy_book_still_rejects_size_mismatch(self):
        # 反向保护：EAPI 给的是精确字节数，短传必须照样报错。
        client, session = make_client(download_retries=0)
        session.routes.clear()
        session.add("GET", FILE_ROUTE, json_response(
            {"success": 1, "file": {"downloadLink": "https://cdn.example/y.epub",
                                    "extension": "epub", "filesize": len(EPUB_BYTES)}}))
        session.add("GET", "https://cdn.example/y.epub",
                    FakeResponse(200, EPUB_BYTES[:-10], {"Content-Length": str(len(EPUB_BYTES) - 10),
                                                         "Content-Type": "application/epub+zip"}))
        with self.assertRaises(DownloadIncompleteError):
            client.download(Book(id="5719912", hash="ceb0ab", title="旧书", extension="epub",
                                 filesize=len(EPUB_BYTES)), self.tmp)


if __name__ == "__main__":
    unittest.main()
