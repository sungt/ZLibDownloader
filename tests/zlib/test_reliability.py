# -*- coding: utf-8 -*-
"""落盘可靠性：fsync、MD5 校验与“网站记录有误”时的保留策略；数据库与日志的小修复。"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

from tests.zlib.book_fixtures import EPUB_BYTES
from tests.zlib.fake_http import FakeResponse
from tests.zlib.test_download import make_book, make_client
from zlib_dl.db import DatabaseManager
from zlib_dl.errors import DownloadIncompleteError
from zlib_dl.resume import md5_mismatch_path

GOOD_MD5 = hashlib.md5(EPUB_BYTES).hexdigest()


def cdn(body=EPUB_BYTES):
    def respond(url, kwargs, calls):
        return FakeResponse(200, body, {"Content-Length": str(len(body)), "Content-Type": "application/epub+zip"})
    return respond


class Md5VerificationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def download(self, md5, body=EPUB_BYTES):
        client, session = make_client(retries=0)
        session.add("GET", "https://cdn.example/", cdn(body))
        book = make_book()
        book.md5 = md5
        return client, book, client.download(book, self.tmp, max_retries=0)

    def part_dir_files(self):
        folder = os.path.join(self.tmp, ".zlib-parts")
        return sorted(os.listdir(folder)) if os.path.isdir(folder) else []

    def test_matching_md5_saves_file_and_fsyncs(self):
        with mock.patch("zlib_dl.client.os.fsync", wraps=os.fsync) as fsync:
            _, _, result = self.download(GOOD_MD5.upper())
        self.assertTrue(fsync.called)
        with open(result.path, "rb") as handle:
            self.assertEqual(handle.read(), EPUB_BYTES)
        self.assertEqual([name for name in self.part_dir_files() if name.endswith(".md5-mismatch")], [])

    def test_missing_or_invalid_md5_is_not_checked(self):
        for value in ("", "not-a-hash", "0" * 31):
            with self.subTest(value=value):
                _, _, result = self.download(value)
                self.assertTrue(os.path.isfile(result.path))

    def test_first_mismatch_discards_part_then_identical_result_is_kept(self):
        wrong = "0" * 32
        client, session = make_client(retries=0)
        session.add("GET", "https://cdn.example/", cdn())
        book = make_book()
        book.md5 = wrong
        with self.assertRaises(DownloadIncompleteError) as caught:
            client.download(book, self.tmp, max_retries=0, transfer_id="t1")
        self.assertIn("MD5", str(caught.exception))
        part = client.partial_path(self.tmp, "中文书名.epub", book=book, transfer_id="t1")
        self.assertFalse(os.path.exists(part), "不符的临时文件必须丢弃，不能续传拼接")
        self.assertTrue(os.path.exists(md5_mismatch_path(part)))
        # 任务重试：同一份字节再次下载 → 认定网站记录有误，保留成品
        result = client.download(book, self.tmp, max_retries=0, transfer_id="t1")
        self.assertTrue(os.path.isfile(result.path))
        self.assertFalse(os.path.exists(md5_mismatch_path(part)))

    def test_mismatch_then_different_bytes_still_fails(self):
        client, session = make_client(retries=0)
        bodies = [EPUB_BYTES, EPUB_BYTES[:-1] + bytes([EPUB_BYTES[-1] ^ 1])]
        session.add("GET", "https://cdn.example/",
                    lambda url, kwargs, calls: FakeResponse(200, bodies[min(calls - 1, 1)],
                        {"Content-Length": str(len(EPUB_BYTES)), "Content-Type": "application/epub+zip"}))
        book = make_book()
        book.md5 = "f" * 32
        for _ in range(2):
            with self.assertRaises(Exception):
                client.download(book, self.tmp, max_retries=0, transfer_id="t2")
        saved = [n for n in os.listdir(self.tmp) if n.endswith(".epub")]
        self.assertEqual(saved, [])


class TaskMd5Test(unittest.TestCase):
    def test_task_carries_md5_of_requested_version(self):
        from zlib_dl.models import DownloadTask
        task = DownloadTask(id="x", book_id="1", book_hash="a", md5="ab" * 16)
        self.assertEqual(DownloadTask.from_dict(task.to_dict()).md5, "ab" * 16)


class DatabaseFixesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def test_like_wildcards_are_literal(self):
        self.db.record_download(book_id="1", book_hash="a", extension="epub", title="100% 中国", author="甲")
        self.db.record_download(book_id="2", book_hash="b", extension="epub", title="1000 年", author="乙")
        self.db.record_download(book_id="3", book_hash="c", extension="epub", title="a_b", author="丙")
        self.db.record_download(book_id="4", book_hash="d", extension="epub", title="axb", author="丁")
        self.assertEqual([e.title for e in self.db.history(query="100%")], ["100% 中国"])
        self.assertEqual([e.title for e in self.db.history(query="a_b")], ["a_b"])
        self.assertEqual(self.db.history_count(query="%"), 1)

    def test_progress_write_never_overwrites_newer_status(self):
        import json
        self.db.save_task({"id": "t1", "status": "downloading", "downloaded": 0, "total": 100})
        self.db.save_progress("t1", 40, 100, 1.5)
        payload = json.loads(self.db._conn.execute("SELECT payload FROM tasks WHERE task_id='t1'").fetchone()[0])
        self.assertEqual((payload["downloaded"], payload["total"], payload["status"]), (40, 100, "downloading"))
        # 任务已完成后，迟到的进度写入必须作废
        self.db.save_task({"id": "t1", "status": "completed", "downloaded": 100, "total": 100})
        self.db.save_progress("t1", 60, 100)
        payload = json.loads(self.db._conn.execute("SELECT payload FROM tasks WHERE task_id='t1'").fetchone()[0])
        self.assertEqual((payload["downloaded"], payload["status"]), (100, "completed"))
        # 已移出的任务不会被进度写入重新插入
        self.db.save_progress("gone", 1, 2)
        self.assertIsNone(self.db._conn.execute("SELECT 1 FROM tasks WHERE task_id='gone'").fetchone())

    def test_history_entry_lookup_by_id(self):
        for index in range(3):
            self.db.record_download(book_id=str(index), book_hash="h", extension="pdf", title="书%d" % index, author="")
        first = self.db.history(limit=10)[-1]
        self.assertEqual(self.db.history_entry(first.id).title, first.title)
        self.assertIsNone(self.db.history_entry(999999))

    def test_healthy_database_reports_no_recovery(self):
        self.assertEqual(self.db.recovered_corruption, "")

    def test_corrupt_database_is_quarantined_and_rebuilt(self):
        """损坏的数据库文件不能把程序卡死在“启动失败”：改名保留原文件 + 重建空库，并暴露原路径供界面提示。"""
        path = os.path.join(self._tmp.name, "corrupt.db")
        junk = b"\x00 not a sqlite database " * 64
        with open(path, "wb") as handle:
            handle.write(junk)
        db = DatabaseManager(path)
        try:
            self.assertTrue(db.recovered_corruption, "应记录被保留的损坏文件路径")
            self.assertEqual(os.path.dirname(db.recovered_corruption), self._tmp.name)
            self.assertTrue(os.path.basename(db.recovered_corruption).startswith("corrupt.db.corrupt-"))
            with open(db.recovered_corruption, "rb") as handle:
                self.assertEqual(handle.read(), junk, "原文件应原样保留，方便手动抢救")
            db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="")
            self.assertEqual(db.history_count(), 1)
        finally:
            db.close()

    def test_newer_schema_error_is_not_treated_as_corruption(self):
        path = os.path.join(self._tmp.name, "newer.db")
        conn = sqlite3.connect(path)
        try:
            conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
            conn.execute("INSERT INTO meta VALUES ('schema_version','999')")
            conn.commit()
        finally:
            conn.close()
        with self.assertRaises(ValueError):
            DatabaseManager(path)
        self.assertTrue(os.path.isfile(path), "较新版本的数据库应原样保留，不能当作损坏改名")
        self.assertFalse(any(name.startswith("newer.db.corrupt-") for name in os.listdir(self._tmp.name)))


class LoggingConfigTest(unittest.TestCase):
    def test_log_rotates_daily_and_keeps_two_weeks(self):
        from zlib_dl import logs
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            path = os.path.join(folder, "z.log")
            # 旧版按大小轮转留下的文件：超过保留期的清掉，近期的保留
            for name, age in (("z.log.1", 1), ("z.log.4", 30), ("z.log.2026-10-01", 30), ("other.log.3", 30)):
                full = os.path.join(folder, name)
                open(full, "w").close()
                stamp = time.time() - age * 86400
                os.utime(full, (stamp, stamp))
            handler = logs.setup_file_logging(path)
            try:
                self.assertEqual((handler.when, handler.backupCount), ("MIDNIGHT", logs.LOG_KEEP_DAYS))
                self.assertEqual(sorted(os.listdir(folder)), ["other.log.3", "z.log", "z.log.1", "z.log.2026-10-01"],
                                 "按日期命名的旧日志交给轮转处理器按天数清理")
                logs.log.info("轮转前")
                with mock.patch("os.rename", side_effect=PermissionError("被占用")), \
                        mock.patch("os.replace", side_effect=PermissionError("被占用")):
                    handler.doRollover()   # Windows 上文件被占用：不抛错，继续写原文件
                logs.log.info("轮转失败后仍可写")
                handler.flush()
                with open(path, encoding="utf-8") as stream:
                    self.assertIn("轮转失败后仍可写", stream.read())
            finally:
                logs.log.removeHandler(handler)
                handler.close()
                logs._file_handler = None


if __name__ == "__main__":
    unittest.main()
