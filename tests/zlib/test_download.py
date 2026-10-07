# -*- coding: utf-8 -*-
"""下载链路单测：.part 落盘、Range 续传、大小校验、重试、取消、异常分类。"""

from __future__ import annotations

import os
import io
import re
import threading
import unittest
import zipfile
from unittest import mock

from tests.zlib.book_fixtures import EPUB_BYTES
from tests.zlib.fake_http import FakeResponse, FakeSession, json_response
from zlib_dl.client import ZLibraryClient
from zlib_dl.errors import (
    DiskSpaceError,
    DownloadCancelledError,
    DownloadError,
    DownloadIncompleteError,
    SessionExpiredError,
)
from zlib_dl.models import Book
from zlib_dl.resume import ResumeState

DOMAIN = "https://zlib.bz"
CDN_URL = "https://cdn.example/%E4%B8%AD%E6%96%87%E4%B9%A6%E5%90%8D.epub"
FILE_PAYLOAD = {
    "success": 1,
    "file": {
        "downloadLink": CDN_URL,
        "extension": "epub",
        "filesize": len(EPUB_BYTES),
        "description": "中文书名",
        "author": "夏志清",
    },
}
FILE_ROUTE = re.compile(r"/eapi/book/5719912/ceb0ab/file$")


def make_book():
    return Book(id="5719912", hash="ceb0ab", title="中国现代小说史", author="夏志清",
                extension="epub", filesize=len(EPUB_BYTES))


def make_client(retries=3):
    session = FakeSession()
    client = ZLibraryClient(domain=DOMAIN, session=session, download_retries=retries)
    client.set_cookies({"remix_userid": "1", "remix_userkey": "K"})
    session.add("GET", FILE_ROUTE, json_response(FILE_PAYLOAD))
    return client, session


class DownloadTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp_obj = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp_obj.name
        os.makedirs(os.path.join(self.tmp, ".zlib-parts"))

    def tearDown(self):
        self._tmp_obj.cleanup()

    def test_epub_description_with_domains_gets_real_extension(self):
        # 真实问题：description 无后缀，但域名含点号，旧逻辑漏加 .epub。
        content = EPUB_BYTES
        for description, expected in (
            ("宋太宗 (吴晓凡) (z-library.sk, 1lib.sk, z-lib.sk)", "宋太宗 (吴晓凡).epub"),
            ("书名 (z-library.sk, 1lib.sk).epub", "书名.epub"),
            ("Python 3.14 入门", "Python 3.14 入门.epub"),
            ("旧文件名.pdf", "旧文件名.epub"),
            ("保留大写.EPUB", "保留大写.EPUB"),
        ):
            with self.subTest(description=description):
                client, session = make_client(retries=0)
                session.routes.clear()
                payload = {"success": 1, "file": {
                    **FILE_PAYLOAD["file"], "description": description, "filesize": len(content)}}
                session.add("GET", FILE_ROUTE, json_response(payload))
                session.add("GET", "https://cdn.example/", FakeResponse(200, content,
                            {"Content-Length": str(len(content)), "Content-Type": "application/epub+zip"}))
                result = client.download(make_book(), self.tmp)
                self.assertEqual(result.filename, expected)
                with zipfile.ZipFile(result.path) as archive:
                    self.assertEqual(archive.read("mimetype"), b"application/epub+zip")
                self.assertFalse(os.path.exists(result.path + ".part"))

    def test_basic_download_writes_part_then_final(self):
        client, session = make_client()
        session.add("GET", "https://cdn.example/",
                    FakeResponse(200, EPUB_BYTES, {"Content-Length": str(len(EPUB_BYTES)), "Content-Type": "application/epub+zip"}))
        result = client.download(make_book(), self.tmp)
        self.assertTrue(os.path.exists(result.path))
        self.assertEqual(result.size, len(EPUB_BYTES))
        self.assertEqual(result.filename, "中文书名.epub")
        self.assertFalse(os.path.exists(result.path + ".part"))
        with open(result.path, "rb") as handle:
            self.assertEqual(handle.read(), EPUB_BYTES)
        # 下载请求带 Referer，不带 remix 凭据（参考 newDownloadRequest）
        cdn_call = session.calls[-1]
        self.assertTrue(cdn_call.header("Referer").startswith(DOMAIN))
        self.assertEqual(cdn_call.header("remix-userid"), "")

    def test_resume_with_range(self):
        client, session = make_client()
        part = client.partial_path(self.tmp, "中文书名.epub", book=make_book())
        with open(part, "wb") as handle:
            handle.write(EPUB_BYTES[:5])
        ResumeState(part, CDN_URL, len(EPUB_BYTES)).save({"ETag": '"fixture-v1"'}, len(EPUB_BYTES))

        def cdn(url, kwargs, calls):
            self.assertEqual(kwargs["headers"].get("Range"), "bytes=5-")
            return FakeResponse(206, EPUB_BYTES[5:], {
                "Content-Length": str(len(EPUB_BYTES) - 5),
                "Content-Range": f"bytes 5-{len(EPUB_BYTES) - 1}/{len(EPUB_BYTES)}",
                "ETag": '"fixture-v1"',
            })

        session.add("GET", "https://cdn.example/", cdn)
        result = client.download(make_book(), self.tmp)
        self.assertTrue(result.resumed)
        with open(result.path, "rb") as handle:
            self.assertEqual(handle.read(), EPUB_BYTES)
        self.assertFalse(os.path.exists(part))

    def test_server_ignores_range_and_restarts(self):
        client, session = make_client()
        part = client.partial_path(self.tmp, "中文书名.epub", book=make_book())
        with open(part, "wb") as handle:
            handle.write(EPUB_BYTES[:5])
        session.add("GET", "https://cdn.example/",
                    FakeResponse(200, EPUB_BYTES, {"Content-Length": str(len(EPUB_BYTES))}))
        result = client.download(make_book(), self.tmp)
        self.assertFalse(result.resumed)
        with open(result.path, "rb") as handle:
            self.assertEqual(handle.read(), EPUB_BYTES)

    def test_416_means_already_complete(self):
        client, session = make_client()
        part = client.partial_path(self.tmp, "中文书名.epub", book=make_book())
        with open(part, "wb") as handle:
            handle.write(EPUB_BYTES)
        ResumeState(part, CDN_URL, len(EPUB_BYTES)).save({"ETag": '"fixture-v1"'}, len(EPUB_BYTES))
        session.add("GET", "https://cdn.example/",
                    FakeResponse(416, b"", {"Content-Range": f"bytes */{len(EPUB_BYTES)}", "ETag": '"fixture-v1"'}))
        result = client.download(make_book(), self.tmp)
        self.assertEqual(result.size, len(EPUB_BYTES))
        self.assertFalse(os.path.exists(part))

    def test_incomplete_download_keeps_part_and_raises(self):
        client, session = make_client(retries=0)
        session.add("GET", "https://cdn.example/",
                    FakeResponse(200, b"short", {"Content-Length": "100"}))
        with self.assertRaises(DownloadIncompleteError):
            client.download(make_book(), self.tmp)
        part = client.partial_path(self.tmp, "中文书名.epub", book=make_book())
        self.assertTrue(os.path.exists(part))
        self.assertEqual(os.path.getsize(part), 5)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "中文书名.epub")))

    def test_retryable_503_is_retried(self):
        client, session = make_client(retries=1)
        session.add("GET", "https://cdn.example/", [
            FakeResponse(503, b"busy"),
            FakeResponse(200, EPUB_BYTES, {"Content-Length": str(len(EPUB_BYTES))}),
        ])
        with mock.patch("zlib_dl.client.retry_delay", return_value=0.0):
            result = client.download(make_book(), self.tmp)
        self.assertEqual(result.size, len(EPUB_BYTES))
        self.assertEqual(os.path.getsize(result.path), len(EPUB_BYTES))

    def test_cancel_keeps_part(self):
        client, session = make_client()
        session.add("GET", "https://cdn.example/",
                    FakeResponse(200, chunks=[b"aa", b"bb"], headers={"Content-Length": "4"}))
        with open(client.partial_path(self.tmp, "中文书名.epub", book=make_book()), "wb") as handle:
            handle.write(EPUB_BYTES[:5])
        cancel = threading.Event()
        cancel.set()
        with self.assertRaises(DownloadCancelledError):
            client.download(make_book(), self.tmp, cancel_event=cancel)
        self.assertTrue(os.path.exists(client.partial_path(self.tmp, "中文书名.epub", book=make_book())))

    def test_disk_space_checked_before_download(self):
        client, session = make_client()
        session.routes.clear()
        session.add("GET", FILE_ROUTE, json_response({
            "success": 1,
            "file": {"downloadLink": CDN_URL, "extension": "epub",
                     "filesize": 10 ** 18, "description": "big"},
        }))
        with self.assertRaises(DiskSpaceError):
            client.download(make_book(), self.tmp)

    def test_file_endpoint_without_link_is_error(self):
        client, session = make_client()
        session.routes.clear()
        session.add("GET", FILE_ROUTE, json_response({"success": 1, "file": {}}))
        with self.assertRaises(DownloadError):
            client.download(make_book(), self.tmp)

    def test_forbidden_with_login_body_means_session_expired(self):
        client, session = make_client(retries=0)
        session.add("GET", "https://cdn.example/",
                    FakeResponse(403, b"Please login", {"Content-Type": "text/plain"}))
        with self.assertRaises(SessionExpiredError):
            client.download(make_book(), self.tmp)

    def test_eapi_file_url_is_resolved_before_download(self):
        client, session = make_client()
        session.add("GET", "https://cdn.example/",
                    FakeResponse(200, EPUB_BYTES, {"Content-Length": str(len(EPUB_BYTES))}))
        url = DOMAIN + "/eapi/book/5719912/ceb0ab/file"
        result = client.download(url, self.tmp)
        self.assertEqual(result.size, len(EPUB_BYTES))


if __name__ == "__main__":
    unittest.main()
