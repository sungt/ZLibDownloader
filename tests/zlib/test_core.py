# -*- coding: utf-8 -*-
"""基础层测试：文件名/大小/退避、挑战求解、会话文件、配置存储。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import unittest

from zlib_dl import storage
from zlib_dl.challenge import (
    find_challenge_string,
    is_bot_protection_response,
    is_challenge_page,
    is_diamwall_status,
    is_html_body,
    is_login_page,
    solve_challenge,
)
from zlib_dl.models import Settings
from zlib_dl.netutil import (
    content_disposition_filename,
    clean_library_suffix,
    filename_from_url,
    human_size,
    human_speed,
    parse_size_text,
    retry_delay,
    sanitize_filename,
    unique_path,
)
from zlib_dl.session import SessionRecord, SessionStore


class FilenameTest(unittest.TestCase):
    def test_illegal_chars_and_paths(self):
        self.assertEqual(sanitize_filename('a<b>c:d"e|h?i*j.epub'), "a_b_c_d_e_h_i_j.epub")
        self.assertEqual(sanitize_filename("../../etc/passwd.epub"), "passwd.epub")
        self.assertEqual(sanitize_filename("dir/sub/name.epub"), "name.epub")
        self.assertEqual(sanitize_filename("dir\\sub\\name.epub"), "name.epub")

    def test_reserved_and_trailing(self):
        self.assertEqual(sanitize_filename("CON.epub"), "_CON.epub")
        self.assertEqual(sanitize_filename("name. .epub"), "name.epub")
        self.assertEqual(sanitize_filename("   "), "download")

    def test_long_chinese_name(self):
        name = "中" * 400 + ".epub"
        clean = sanitize_filename(name)
        self.assertTrue(clean.endswith(".epub"))
        self.assertLessEqual(len(clean) - len(".epub"), 150)
        # 中文名不被转码
        self.assertIn("中", clean)

    def test_same_name_gets_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            first = os.path.join(tmp, "book.epub")
            open(first, "w").close()
            self.assertEqual(os.path.basename(unique_path(tmp, "book.epub")), "book (2).epub")

    def test_library_suffix_removed(self):
        self.assertEqual(clean_library_suffix("Dune (z-library.sk, 1lib.sk).epub"), "Dune.epub")
        self.assertEqual(clean_library_suffix("Dune.epub"), "Dune.epub")
        self.assertEqual(clean_library_suffix("Dune (z-library.sk, 1lib.sk, z-lib.sk)"), "Dune")
        self.assertEqual(clean_library_suffix("Python 3.14 入门"), "Python 3.14 入门")

    def test_content_disposition(self):
        self.assertEqual(
            content_disposition_filename("attachment; filename*=UTF-8''%E4%B8%AD%E6%96%87.epub"),
            "中文.epub",
        )
        self.assertEqual(content_disposition_filename('attachment; filename="plain.pdf"'), "plain.pdf")
        self.assertEqual(filename_from_url("https://x/%E4%B8%AD%E6%96%87.epub"), "中文.epub")


class SizeTest(unittest.TestCase):
    def test_parse_and_human(self):
        self.assertEqual(parse_size_text("1.29 MB"), int(1.29 * 1024 * 1024))
        self.assertEqual(parse_size_text("748 KB"), 748 * 1024)
        self.assertEqual(parse_size_text("1936779"), 1936779)
        self.assertEqual(parse_size_text("bogus"), 0)
        self.assertEqual(human_size(1024), "1.00 KB")
        self.assertEqual(human_size(0), "")

    def test_human_speed_keeps_slow_speeds_visible(self):
        # 真实反馈：20 KB/s 曾按 MB/s 显示成“0.0 MB/s”，看起来像卡死
        self.assertEqual(human_speed(20 * 1024), "20 KB/s")
        self.assertEqual(human_speed(512), "512 B/s")
        self.assertEqual(human_speed(0.5), "0.5 B/s")
        self.assertEqual(human_speed(2 * 1024 ** 2), "2.0 MB/s")
        self.assertEqual(human_speed(0), "")
        self.assertEqual(human_speed(-5), "")

    def test_retry_delay(self):
        self.assertEqual(retry_delay(1, base=1.0), 1.0)
        self.assertEqual(retry_delay(2, base=1.0), 2.0)
        self.assertEqual(retry_delay(10, base=1.0, cap=15.0), 15.0)

    def test_parse_book_reference(self):
        from zlib_dl.netutil import parse_book_reference

        self.assertEqual(parse_book_reference("5719912:ceb0ab"), ("5719912", "ceb0ab"))
        self.assertEqual(parse_book_reference(" 5719912 ceb0ab "), ("5719912", "ceb0ab"))
        self.assertEqual(parse_book_reference("https://zlib.bz/book/n1y0DgpQw8/%E4%B8%AD%E6%96%87"),
                         ("n1y0DgpQw8", "%E4%B8%AD%E6%96%87"))
        self.assertEqual(parse_book_reference("/book/5719912/ceb0ab?x=1"), ("5719912", "ceb0ab"))
        self.assertEqual(parse_book_reference("5719912"), ("5719912", ""))
        self.assertEqual(parse_book_reference(""), ("", ""))


class ChallengeTest(unittest.TestCase):
    def _make_challenge(self, prefix="ab"):
        challenge = (prefix + "0123456789abcdef" * 3)[:40]
        index = int(challenge[0], 16)
        for i in range(2_000_000):
            digest = hashlib.sha1((challenge + str(i)).encode("ascii")).digest()
            if digest[index] == 0xB0 and digest[index + 1] == 0x0B:
                return challenge, challenge + str(i)
        self.fail("测试用挑战串没有解")

    def test_solve(self):
        challenge, expected = self._make_challenge()
        html = "<html><script>var x=['%s','c_token=','array'];</script></html>" % challenge
        self.assertTrue(is_challenge_page(html))
        self.assertEqual(find_challenge_string(html), challenge)
        token, error = solve_challenge(html)
        self.assertIsNone(error)
        self.assertEqual(token, expected)

    def test_page_size_guard(self):
        challenge, _ = self._make_challenge()
        html = "<html><body>x" * 5000 + "'%s','c_token='" % challenge
        self.assertFalse(is_challenge_page(html))

    def test_diamwall_detection_is_narrow(self):
        self.assertTrue(is_diamwall_status(513))
        self.assertTrue(is_diamwall_status(517))
        self.assertFalse(is_diamwall_status(503))
        self.assertTrue(is_html_body(""))
        self.assertTrue(is_html_body("text/html; charset=utf-8"))
        self.assertFalse(is_html_body("application/json"))
        blocked = b"<html><head><title>Access denied - DiamWall</title></head></html>"
        self.assertTrue(is_bot_protection_response(200, "text/html", blocked))
        self.assertTrue(is_bot_protection_response(517, "text/html", b""))
        # 正文提到 diamwall 不算拦截
        self.assertFalse(is_bot_protection_response(200, "text/html", b"<p>book about diamwall</p>"))
        # JSON 响应即使是 200 也不扫描
        self.assertFalse(is_bot_protection_response(200, "application/json", blocked))

    def test_login_page_marker(self):
        self.assertTrue(is_login_page('<form id="loginForm"></form>'))
        self.assertFalse(is_login_page("<html>ok</html>"))


class SessionStoreTest(unittest.TestCase):
    def test_roundtrip_and_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(tmp)
            record = SessionRecord(cookies={"remix_userid": "1", "remix_userkey": "K"},
                                   domain="https://zlib.bz", mode="eapi", user_id="1", email="a@b.c")
            path = store.save("account_001", record)
            self.assertTrue(os.path.exists(path))
            loaded = store.load("account_001")
            self.assertEqual(loaded.cookies["remix_userkey"], "K")
            self.assertEqual(loaded.domain, "https://zlib.bz")
            self.assertEqual(store.list_ids(), ["account_001"])
            store.delete("account_001")
            self.assertIsNone(store.load("account_001"))
            self.assertEqual(store.list_ids(), [])

    def test_corrupt_file_is_moved_aside(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = SessionStore(tmp)
            os.makedirs(store.dir, exist_ok=True)
            with open(store.path("account_009"), "w", encoding="utf-8") as handle:
                handle.write("{not json")
            self.assertIsNone(store.load("account_009"))
            leftovers = [n for n in os.listdir(store.dir) if n.startswith("account_009.json.corrupt-")]
            self.assertEqual(len(leftovers), 1)


class StorageTest(unittest.TestCase):
    def test_atomic_json_and_corrupt_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "a.json")
            storage.atomic_write_json(path, {"x": 1})
            self.assertEqual(storage.read_json(path), {"x": 1})
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("broken")
            self.assertEqual(storage.read_json(path, {}), {})
            self.assertTrue(any(n.startswith("a.json.corrupt-") for n in os.listdir(tmp)))

    def test_settings_roundtrip_and_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = storage.AppPaths(root=tmp).ensure()
            manager = storage.ConfigManager(paths)
            settings = manager.load()
            self.assertEqual(settings.max_concurrent, 1)
            self.assertEqual(settings.format_preference[:2], ["EPUB", "AZW3"])
            settings.download_dir = os.path.join(tmp, "books")
            settings.format_preference = ["PDF", "EPUB"]
            manager.save(settings)
            with open(paths.settings_path, encoding="utf-8") as handle:
                stored = json.load(handle)
            self.assertEqual(stored["format_preference"], ["PDF", "EPUB"])
            reloaded = storage.ConfigManager(paths).load(force=True)
            self.assertEqual(reloaded.download_dir, os.path.join(tmp, "books"))

    def test_settings_clamps_values(self):
        settings = Settings.from_dict({"max_concurrent": 99, "max_retries": -5, "network_timeout": 0})
        self.assertEqual(settings.max_concurrent, 3)
        self.assertEqual(settings.max_retries, 0)
        self.assertGreaterEqual(settings.network_timeout, 5.0)

    def test_accounts_document_helpers(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = storage.AppPaths(root=tmp)
            document = storage.load_accounts_document(paths)
            self.assertEqual(document["accounts"], [])
            document["accounts"].append({"id": "account_001"})
            storage.save_accounts_document(document, paths)
            self.assertEqual(storage.load_accounts_document(paths)["accounts"][0]["id"], "account_001")


class StorageConcurrencyTest(unittest.TestCase):
    def test_atomic_write_json_concurrent_writers(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            path = os.path.join(tmp, "accounts.json")
            errors = []

            def writer(index):
                try:
                    for step in range(25):
                        storage.atomic_write_json(path, {"writer": index, "step": step})
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(5)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            self.assertIsInstance(storage.read_json(path), dict)
            leftovers = [n for n in os.listdir(tmp) if ".tmp-" in n]
            self.assertEqual(leftovers, [], "临时文件应被清理")

    def test_session_store_concurrent_save(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            store = SessionStore(tmp)
            errors = []

            def writer(index):
                try:
                    for step in range(20):
                        store.save("account_001", SessionRecord(
                            cookies={"remix_userid": str(index), "remix_userkey": "K%d" % step},
                            domain="https://zlib.bz"))
                except BaseException as exc:  # noqa: BLE001
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(errors, [])
            record = store.load("account_001")
            self.assertIsNotNone(record)
            self.assertIn("remix_userid", record.cookies)


class ShortcutDataTest(unittest.TestCase):
    """快捷键帮助数据：全局键必须收录，且同一按键不重复说明。"""

    def test_groups_cover_global_shortcuts_and_have_unique_keys(self):
        try:
            from zlib_dl.gui.shortcuts import SHORTCUT_GROUPS
        except ImportError:
            self.skipTest("环境没有 tkinter")

        keys = [key for _, rows in SHORTCUT_GROUPS for key, _ in rows]
        self.assertEqual(len(keys), len(set(keys)), "同一按键只在一处说明")
        joined = " ".join(keys)
        for expected in ("Ctrl+K", "Ctrl+F", "F1 或 ?", "Ctrl+1…9 / Alt+1…9", "Ctrl+, / Alt+,",
                         "Ctrl+C", "Shift+F10"):
            self.assertIn(expected, joined)
        self.assertTrue(all(action.strip() for _, rows in SHORTCUT_GROUPS for _, action in rows),
                        "每条快捷键都要有说明文字")


if __name__ == "__main__":
    unittest.main()
