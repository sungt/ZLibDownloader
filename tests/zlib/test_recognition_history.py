# -*- coding: utf-8 -*-
"""识别历史（图片找书 / 书单找书）：存库、列表、载回、删除与条数上限。"""
from __future__ import annotations

import os
import tempfile
import time
import unittest

from zlib_dl import vision
from zlib_dl.db import DatabaseManager


class RecognitionHistoryDbTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))

    def tearDown(self):
        try:
            self.db.close()
        except Exception:  # noqa: BLE001 - 关闭失败不影响断言
            pass
        self._tmp.cleanup()

    def test_save_list_load_and_delete(self):
        record_id = self.db.save_recognition(
            "booklist",
            [vision.DetectedBook(title="原则", author="瑞·达利欧", confidence="high"),
             vision.DetectedBook(title="系统之美", confidence="low")],
            title="阅读记录.pdf", source="阅读记录.pdf", created_at=time.mktime((2026, 11, 11, 9, 30, 0, 0, 0, -1)))
        self.assertTrue(record_id)
        records = self.db.recognition_history("booklist")
        self.assertEqual(len(records), 1)
        self.assertEqual((records[0]["title"], records[0]["count"]), ("阅读记录.pdf", 2))
        record = self.db.load_recognition(record_id)
        self.assertEqual([book["title"] for book in record["books"]], ["原则", "系统之美"])
        self.assertEqual(record["books"][1]["confidence"], "low")
        self.db.delete_recognition(record_id)
        self.assertEqual(self.db.recognition_history("booklist"), [])
        with self.assertRaises(KeyError):
            self.db.load_recognition(record_id)

    def test_kinds_are_separate_and_newest_first(self):
        self.db.save_recognition("image", [vision.DetectedBook(title="甲")], title="1 张照片", created_at=100)
        self.db.save_recognition("image", [vision.DetectedBook(title="乙")], title="2 张照片", created_at=200)
        self.db.save_recognition("booklist", [vision.DetectedBook(title="丙")], title="书单.pdf", created_at=150)
        image_records = self.db.recognition_history("image")
        self.assertEqual([row["title"] for row in image_records], ["2 张照片", "1 张照片"])
        self.assertEqual([row["title"] for row in self.db.recognition_history("booklist")], ["书单.pdf"])
        self.assertEqual(len(self.db.recognition_history()), 3)

    def test_empty_and_duplicate_titles_are_ignored(self):
        self.assertEqual(self.db.save_recognition("image", [vision.DetectedBook(title="  ")]), 0)
        record_id = self.db.save_recognition("image", [
            {"title": "甲", "author": "某人"}, {"title": "甲", "author": "某人"},
            {"title": "甲", "author": "另一位"}])
        record = self.db.load_recognition(record_id)
        self.assertEqual([(b["title"], b["author"]) for b in record["books"]],
                         [("甲", "某人"), ("甲", "另一位")])

    def test_payload_is_saved_and_can_be_updated_later(self):
        record_id = self.db.save_recognition(
            "booklist", [vision.DetectedBook(title="原则")], title="阅读记录.pdf",
            payload={"text": "原文", "rows": []})
        record = self.db.load_recognition(record_id)
        self.assertEqual(record["payload"]["text"], "原文")
        self.db.update_recognition(record_id, payload={"text": "原文", "rows": [{"values": ["1"]}]})
        record = self.db.load_recognition(record_id)
        self.assertEqual(len(record["payload"]["rows"]), 1)
        self.assertEqual(len(self.db.recognition_history("booklist")), 1, "补写不新增记录")

    def test_payloads_helper_returns_id_and_payload(self):
        first = self.db.save_recognition("image", [vision.DetectedBook(title="甲")],
                                         payload={"token": "aaa"}, created_at=100)
        second = self.db.save_recognition("image", [vision.DetectedBook(title="乙")],
                                          payload={"token": "bbb"}, created_at=200)
        payloads = self.db.recognition_payloads("image")
        self.assertEqual([item["id"] for item in payloads], [second, first])
        self.assertEqual(payloads[0]["payload"]["token"], "bbb")

    def test_each_kind_keeps_only_the_latest_records(self):
        for index in range(6):
            self.db.save_recognition("image", [vision.DetectedBook(title="书%d" % index)],
                                     title="t%d" % index, created_at=index, keep=3)
        titles = [row["title"] for row in self.db.recognition_history("image")]
        self.assertEqual(titles, ["t5", "t4", "t3"])



class RecognitionStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        from zlib_dl.storage import AppPaths
        self.paths = AppPaths(root=self._tmp.name).ensure()

    def tearDown(self):
        self._tmp.cleanup()

    def test_photo_copies_are_downscaled_and_pruned(self):
        from PIL import Image
        from zlib_dl.recognition_store import (save_images, prune_images, purge_token,
                                               store_path, IMAGE_MAX_SIDE)
        source = os.path.join(self._tmp.name, "shelf.png")
        Image.new("RGB", (3200, 2000), (30, 60, 90)).save(source)
        entries = save_images(self.paths, "tok1", [source])
        self.assertEqual(len(entries), 1)
        stored = store_path(self.paths, entries[0]["file"])
        self.assertTrue(os.path.isfile(stored))
        with Image.open(stored) as image:
            self.assertLessEqual(max(image.size), IMAGE_MAX_SIDE, "照片副本要缩到预览尺寸")
        # 只保留最近 1 条记录的照片：别的记录在就删掉。
        prune_images(self.paths, [{"payload": {"token": "other"}}], keep=1)
        self.assertFalse(os.path.isfile(stored))
        entries = save_images(self.paths, "tok2", [source])
        stored = store_path(self.paths, entries[0]["file"])
        prune_images(self.paths, [{"payload": {"token": "tok2"}}], keep=1)
        self.assertTrue(os.path.isfile(stored))
        purge_token(self.paths, "tok2")
        self.assertFalse(os.path.isfile(stored))

    def test_missing_source_is_skipped(self):
        from zlib_dl.recognition_store import save_images
        self.assertEqual(save_images(self.paths, "tok3", [os.path.join(self._tmp.name, "nope.jpg")]), [])



class RecognitionHistoryGuiHelperTest(unittest.TestCase):
    """保存书单记录时不能把图片记录的照片副本清掉。"""

    def test_saving_a_booklist_record_keeps_photo_copies(self):
        from types import SimpleNamespace
        from zlib_dl.storage import AppPaths
        from zlib_dl.gui import recognition_history as history
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            paths = AppPaths(root=tmp).ensure()
            db = DatabaseManager(os.path.join(tmp, "z.db"))
            try:
                folder = os.path.join(paths.root, "recognition", "tok1")
                os.makedirs(folder)
                photo = os.path.join(folder, "0.jpg")
                open(photo, "wb").write(b"x")
                db.save_recognition("image", [vision.DetectedBook(title="甲")],
                                    payload={"token": "tok1"})
                host = SimpleNamespace(ctx=SimpleNamespace(db=db, paths=paths))
                history.save_recognition(host, "booklist", [vision.DetectedBook(title="乙")],
                                         title="书单.pdf", payload={"text": "原文"})
                self.assertTrue(os.path.isfile(photo), "书单记录不应清理图片记录的照片副本")
                self.assertEqual(len(db.recognition_history("booklist")), 1)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
