# -*- coding: utf-8 -*-
"""v1.27.0 核心逻辑（不依赖 Tk）：MD5 一致的有损文件照样保存、登录错误中文化、查找被移动的文件。"""

from __future__ import annotations

import hashlib
import os
import tempfile
import unittest

from tests.zlib.book_fixtures import EPUB_BYTES
from zlib_dl.client import ZLibraryClient, login_error_text
from zlib_dl.errors import DownloadContentError
from zlib_dl.file_validation import verify_md5
from zlib_dl.osutil import find_file_named

BROKEN_EPUB = b"PK\x03\x04" + b"\x00" * 40 + b"not really a zip archive" * 20


class TrustedBrokenFileTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.folder = self._tmp.name

    def part(self, data, name="书.epub.part"):
        path = os.path.join(self.folder, name)
        with open(path, "wb") as handle:
            handle.write(data)
        return path

    def test_verify_md5_reports_whether_it_matched(self):
        path = self.part(EPUB_BYTES)
        self.assertTrue(verify_md5(path, hashlib.md5(EPUB_BYTES).hexdigest(), "书.epub"))
        self.assertFalse(verify_md5(path, "", "书.epub"), "网站没给 MD5：不算核实")

    def test_broken_epub_matching_site_md5_is_kept_with_warning(self):
        path = self.part(BROKEN_EPUB)
        result = ZLibraryClient._finalize(path, os.path.join(self.folder, "书.epub"), "书.epub", len(BROKEN_EPUB),
                                          resumed=False, trusted=True)
        self.assertTrue(os.path.isfile(result.path), "与网站 MD5 一致：重下只会再耗一次额度，照样保存")
        self.assertIn("网站上的文件本身结构有损", result.warning)

    def test_broken_epub_without_md5_is_still_rejected(self):
        path = self.part(BROKEN_EPUB)
        with self.assertRaises(DownloadContentError):
            ZLibraryClient._finalize(path, os.path.join(self.folder, "书.epub"), "书.epub", len(BROKEN_EPUB),
                                     resumed=False, trusted=False)

    def test_webpage_is_rejected_even_when_trusted(self):
        page = b"<!DOCTYPE html><html><body>login</body></html>"
        path = self.part(page)
        with self.assertRaises(DownloadContentError):
            ZLibraryClient._finalize(path, os.path.join(self.folder, "书.epub"), "书.epub", len(page),
                                     resumed=False, trusted=True)

    def test_queue_marks_kept_broken_file(self):
        from zlib_dl.gui.widgets import task_status_text
        from zlib_dl.models import DownloadTask, TaskStatus
        task = DownloadTask(id="t", status=TaskStatus.COMPLETED.value,
                            error="已保存，但网站上的文件本身结构有损（与网站 MD5 一致）：x")
        self.assertEqual(task_status_text(task), "有损已存")
        self.assertEqual(task_status_text(DownloadTask(id="u", status=TaskStatus.COMPLETED.value)), "完成")

    def test_good_file_has_no_warning(self):
        path = self.part(EPUB_BYTES)
        result = ZLibraryClient._finalize(path, os.path.join(self.folder, "书.epub"), "书.epub", len(EPUB_BYTES),
                                          resumed=False, trusted=True)
        self.assertEqual(result.warning, "")


class LoginErrorTextTest(unittest.TestCase):
    def test_numeric_code_falls_back_to_eapi_reason(self):
        self.assertEqual(login_error_text(1, "Incorrect email or password"), "邮箱或密码错误（Incorrect email or password）")
        self.assertEqual(login_error_text("1", ""), "网站拒绝登录（未给出原因），请检查邮箱和密码")
        self.assertTrue(login_error_text(True, "user not found").startswith("账户不存在"))

    def test_unknown_text_is_kept(self):
        self.assertEqual(login_error_text("账户已被封禁"), "账户已被封禁")


class FindMovedFileTest(unittest.TestCase):
    def test_finds_same_name_in_subfolder_case_insensitive(self):
        with tempfile.TemporaryDirectory() as root:
            deep = os.path.join(root, "历史", "明清")
            os.makedirs(deep)
            target = os.path.join(deep, "万历十五年.EPUB")
            open(target, "wb").close()
            self.assertEqual(find_file_named(root, "万历十五年.epub"), target)
            self.assertEqual(find_file_named(root, "万历十五年.epub", max_depth=1), "", "只找前几层")
            self.assertEqual(find_file_named(root, "不存在.epub"), "")
            self.assertEqual(find_file_named(os.path.join(root, "没有"), "x"), "")



class CrashLogTest(unittest.TestCase):
    def test_clean_runs_are_dropped_and_crash_is_reported(self):
        from datetime import datetime
        from zlib_dl.gui import crash_header, prepare_crash_log
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "crash.log")
            old = "Windows fatal exception: access violation\n  File \"tkinter\\__init__.py\", line 1613 in mainloop\n"
            with open(path, "w", encoding="utf-8") as stream:
                stream.write(old)                                              # 旧版本：没有启动行，原样保留
                stream.write(crash_header(datetime(2026, 10, 20, 8, 0, 0)))     # 正常退出的一次
                stream.write(crash_header(datetime(2026, 10, 21, 9, 15, 0)))    # 崩溃的一次
                stream.write("Windows fatal exception: access violation\n")
            self.assertTrue(prepare_crash_log(path).startswith("2026-10-21 09:15:00"))
            with open(path, encoding="utf-8") as stream:
                text = stream.read()
            self.assertNotIn("2026-10-20 08:00:00", text, "正常退出的启动行被清掉")
            self.assertIn("2026-10-21 09:15:00", text)
            self.assertTrue(text.startswith("Windows fatal exception"))
            with open(path, "a", encoding="utf-8") as stream:
                stream.write(crash_header(datetime(2026, 10, 22, 7, 0, 0)))     # 又一次正常运行
            self.assertEqual(prepare_crash_log(path), "", "上一次没有崩溃")
            self.assertEqual(prepare_crash_log(os.path.join(folder, "没有.log")), "")


if __name__ == "__main__":
    unittest.main()
