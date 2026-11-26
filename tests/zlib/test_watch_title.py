# -*- coding: utf-8 -*-
"""v1.25.0 核心逻辑：关注追更（watches.py）、书名清单匹配（title_match.py）、队列自动归档。不依赖 Tk。"""

from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timedelta

from zlib_dl import title_match, watches
from zlib_dl.models import Book, DownloadTask, Settings, TaskStatus


class WatchLogicTest(unittest.TestCase):
    def test_first_check_only_records_baseline_then_reports_new_books(self):
        watch = watches.new_watch("罗志田")
        books = [Book(id="1", hash="a", title="士变"), Book(id="2", hash="b", title="权势转移")]
        fresh, watch = watches.diff_books(watch, books)
        self.assertEqual(fresh, [], "第一次检查只建立基线，不提醒")
        self.assertTrue(watch["last_checked"])
        fresh, watch = watches.diff_books(watch, books + [Book(id="3", hash="c", title="近代读书人")])
        self.assertEqual([book.id for book in fresh], ["3"])
        self.assertEqual(watch["last_new"], 1)
        fresh, watch = watches.diff_books(watch, books)
        self.assertEqual(fresh, [], "已经见过的书不再重复提醒")

    def test_due_interval_pause_and_error_backoff(self):
        now = datetime(2026, 10, 20, 12, 0, 0)
        watch = watches.new_watch("剑桥中国史", interval_hours=24)
        self.assertTrue(watches.is_due(watch, now))
        _, watch = watches.diff_books(watch, [], now=now)
        self.assertFalse(watches.is_due(watch, now + timedelta(hours=23)))
        self.assertTrue(watches.is_due(watch, now + timedelta(hours=24)))
        failed = watches.mark_error(watch, "网络错误", now=now + timedelta(hours=24))
        self.assertFalse(watches.is_due(failed, now + timedelta(hours=25)), "失败后同样按间隔再试，不连续请求")
        self.assertEqual(failed["last_error"], "网络错误")
        self.assertFalse(watches.is_due(dict(watch, enabled=False), now + timedelta(days=9)))

    def test_normalize_drops_invalid_and_caps_known(self):
        raw = [{"query": ""}, "坏数据", {"query": "黄仁宇", "known": [str(i) for i in range(900)], "interval_hours": "x"}]
        result = watches.normalize_watches(raw)
        self.assertEqual(len(result), 1)
        self.assertEqual(len(result[0]["known"]), watches.KNOWN_LIMIT)
        self.assertEqual(result[0]["interval_hours"], watches.DEFAULT_INTERVAL)
        settings = Settings.from_dict({"watches": raw})
        self.assertEqual(settings.watches[0]["query"], "黄仁宇")
        self.assertEqual(Settings.from_dict({}).watches, [])

    def test_find_same_ignores_case_and_language(self):
        items = [watches.new_watch("Popper"), watches.new_watch("Popper", language="en")]
        self.assertIs(watches.find_same(items, "popper"), items[0])
        self.assertIs(watches.find_same(items, "POPPER", "en"), items[1])


class TitleMatchTest(unittest.TestCase):
    def test_parse_common_list_formats(self):
        items = title_match.parse_title_list(
            "1. 万历十五年 / 黄仁宇\n《中国人的特性》[美]明恩溥 著\n傳統十論\t秦晖\n\n士变：近代中国的思想转折 - 罗志田\n"
            "历史决定论的贫困，卡尔·波普尔\n科雷马故事\n万历十五年 / 黄仁宇\n")
        self.assertEqual([(i["title"], i["author"]) for i in items], [
            ("万历十五年", "黄仁宇"), ("中国人的特性", "明恩溥"), ("傳統十論", "秦晖"),
            ("士变：近代中国的思想转折", "罗志田"), ("历史决定论的贫困", "卡尔·波普尔"), ("科雷马故事", "")])

    def test_parse_title_list_keeps_every_line_of_a_long_reading_log(self):
        """回归：1104 本的阅读记录曾只入队前 200 条（识别 1105 本、结果只匹配 200 本）。"""
        lines = ["书名%04d / 作者%04d" % (index, index) for index in range(1105)]
        items = title_match.parse_title_list("\n".join(lines))
        self.assertEqual(len(items), 1105)
        self.assertEqual((items[-1]["title"], items[-1]["author"]), ("书名1104", "作者1104"))
        # 需要限额时由调用方显式传 limit，不再静默截断。
        self.assertEqual(len(title_match.parse_title_list("\n".join(lines), limit=200)), 200)

    def test_best_match_prefers_exact_title_author_and_epub(self):
        books = [Book(id="1", hash="a", title="万历十五年（增订本）", author="黄仁宇", extension="pdf"),
                 Book(id="2", hash="b", title="万历十五年", author="黄仁宇", extension="epub"),
                 Book(id="3", hash="c", title="万历十五年的故事", author="某人", extension="epub")]
        item = {"title": "萬曆十五年", "author": "黄仁宇"}
        result = title_match.best_match(item, books, group=lambda same: [sorted(same, key=lambda b: b.extension != "epub")])
        self.assertEqual(result["status"], "found", "繁简不同也算书名一致")
        self.assertEqual(result["book"].id, "2")

    def test_author_conflict_and_missing(self):
        books = [Book(id="1", hash="a", title="传统十论", author="另一个人")]
        self.assertEqual(title_match.best_match({"title": "传统十论", "author": "秦晖"}, books)["status"], "guess")
        self.assertEqual(title_match.best_match({"title": "完全无关的书", "author": ""},
                                                [Book(id="9", hash="z", title="量子力学")])["status"], "missing")
        self.assertEqual(title_match.best_match({"title": "传统十论", "author": ""}, [])["status"], "missing")

    def test_match_titles_retries_main_title_and_isolates_errors(self):
        calls = []

        def search(query):
            calls.append(query)
            if query == "坏":
                raise RuntimeError("网络中断")
            if query == "士变":
                return [Book(id="5", hash="e", title="士变", author="罗志田")]
            return []
        items = [{"line": 1, "title": "士变：近代中国的思想转折", "author": "罗志田"},
                 {"line": 2, "title": "坏", "author": ""}]
        progress = []
        results = title_match.match_titles(items, search, delay=0, progress=lambda i, r: progress.append(r["status"]))
        self.assertEqual(calls, ["士变：近代中国的思想转折", "士变", "坏"], "带副标题找不到时再用主标题搜一次")
        self.assertEqual([r["status"] for r in results], ["found", "error"], "主标题一致且作者吻合")
        self.assertEqual(results[0]["book"].id, "5")
        self.assertEqual(progress, ["found", "error"])


class QueueArchiveTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        from zlib_dl.db import DatabaseManager
        from zlib_dl.services.download import DownloadQueue
        self.db = DatabaseManager(self._tmp.name + "/t.db")
        self.queue = DownloadQueue(db=self.db)

    def tearDown(self):
        try:
            self.db.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_archive_only_old_finished_tasks(self):
        rows = [("old-done", TaskStatus.COMPLETED.value, "2026-10-01 08:00:00"),
                ("new-done", TaskStatus.COMPLETED.value, "2026-10-19 08:00:00"),
                ("old-cancel", TaskStatus.CANCELLED.value, "2026-09-01 08:00:00"),
                ("old-failed", TaskStatus.FAILED.value, "2026-09-01 08:00:00"),
                ("old-pending", TaskStatus.RECORD_PENDING.value, "2026-09-01 08:00:00")]
        for index, (task_id, status, stamp) in enumerate(rows):
            self.queue.add(DownloadTask(id=task_id, book_id=str(index), book_hash="h", status=status,
                                        completed_at=stamp if status == TaskStatus.COMPLETED.value else ""))
            self.queue._tasks[task_id].updated_at = stamp
        removed = self.queue.archive_finished("2026-10-13 00:00:00")
        self.assertEqual(sorted(removed), ["old-cancel", "old-done"])
        self.assertEqual(sorted(t.id for t in self.queue.all()), ["new-done", "old-failed", "old-pending"])
        self.assertEqual(sorted(p["id"] for p in self.db.load_tasks()), ["new-done", "old-failed", "old-pending"],
                         "移出的任务也从任务表删除")

    def test_settings_archive_days_clamped(self):
        self.assertEqual(Settings.from_dict({}).queue_archive_days, 7)
        self.assertEqual(Settings.from_dict({"queue_archive_days": 999}).queue_archive_days, 365)
        self.assertEqual(Settings.from_dict({"queue_archive_days": "x"}).queue_archive_days, 7)


if __name__ == "__main__":
    unittest.main()
