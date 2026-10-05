# -*- coding: utf-8 -*-
"""已下载书库（v4.22）。"""
import os
import shutil
import tempfile
import threading
import unittest

from weread_dl.library import DownloadedLibrary, describe


class LibraryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="weread-lib-")
        self.lib = DownloadedLibrary(os.path.join(self.tmp, "sub", "books.db"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_record_update_and_lookup(self):
        r = self.lib.record("1", title="甲书", author="甲", presets="duokan", epub_paths=["/a.epub"], when=100)
        self.assertEqual((r["count"], r["first_time"], r["last_time"]), (1, 100, 100))
        r = self.lib.record("1", presets="duokan,kindle", epub_paths=["/a.epub", "/a [Kindle].epub"], when=200)
        self.assertEqual((r["count"], r["first_time"], r["last_time"]), (2, 100, 200))
        self.assertEqual(r["title"], "甲书")                       # 空值不覆盖旧值
        self.assertEqual(r["epub_paths"], ["/a.epub", "/a [Kindle].epub"])
        self.assertIn("已下载 2 次", describe(r))
        self.assertIn("多看+Kindle", describe(r))
        self.lib.record("2", title="乙_100%", when=150)
        self.assertEqual(set(self.lib.lookup(["1", "2", "3"])), {"1", "2"})
        self.assertEqual(self.lib.ids(), {"1", "2"})
        self.assertEqual([x["book_id"] for x in self.lib.search()], ["1", "2"])   # 最近的在前
        self.assertEqual([x["book_id"] for x in self.lib.search("100%")], ["2"])
        self.assertEqual(self.lib.search("_"), [x for x in self.lib.search() if "_" in x["title"]])
        self.assertEqual(self.lib.remove(["2"]), 1)
        self.assertEqual(self.lib.count(), 1)
        # 重新打开同一文件，数据仍在
        self.assertEqual(DownloadedLibrary(self.lib.path).get("1")["count"], 2)

    def test_concurrent_records(self):
        def work(k):
            for i in range(20):
                self.lib.record(str(i), title="书%d" % i)
        ts = [threading.Thread(target=work, args=(k,)) for k in range(4)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(self.lib.count(), 20)
        self.assertEqual({r["count"] for r in self.lib.search()}, {4})

    def test_import_legacy_once(self):
        hist = [{"book_id": "11", "title": "旧甲", "status": "completed", "code": 0, "time": 10},
                {"book_id": "11", "title": "旧甲", "status": "completed", "code": 0, "time": 20},
                {"book_id": "12", "title": "失败的", "status": "failed", "code": 1, "time": 30}]
        queue = [{"book_id": "13", "title": "队列完成", "status": "completed", "updated_at": 40},
                 {"book_id": "14", "title": "待下载", "status": "queued"}]
        self.assertEqual(self.lib.import_legacy(hist, queue), 2)
        a = self.lib.get("11")
        self.assertEqual((a["count"], a["first_time"], a["last_time"]), (2, 10, 20))
        self.assertIsNone(self.lib.get("12"))
        self.assertEqual(self.lib.get("13")["last_time"], 40)
        self.assertEqual(self.lib.import_legacy(hist, queue), 0)


if __name__ == "__main__":
    unittest.main()
