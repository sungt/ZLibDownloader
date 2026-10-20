# -*- coding: utf-8 -*-
"""v1.26.0 核心逻辑（不依赖 Tk）：自动刷新放慢、失败原因短标签、评分筛选、外部工具、日志轮转。"""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime

from zlib_dl import external_tools, rating_filter
from zlib_dl.models import Book, DownloadTask, TaskStatus
from zlib_dl.services import douban
from zlib_dl.services.newbooks import adaptive_interval


class AdaptiveIntervalTest(unittest.TestCase):
    def test_short_interval_doubles_then_jumps_to_cap(self):
        self.assertEqual([adaptive_interval(3, n) for n in range(6)], [3, 6, 12, 30, 30, 30])
        self.assertEqual([adaptive_interval(10, n) for n in range(4)], [10, 20, 30, 30])

    def test_long_or_disabled_interval_is_kept(self):
        self.assertEqual(adaptive_interval(60, 5), 60, "用户本来就设得比上限长：不变")
        self.assertEqual(adaptive_interval(0, 3), 0)
        self.assertEqual(adaptive_interval(3, 999), 30, "次数很大也不溢出")


class FailureLabelTest(unittest.TestCase):
    def label(self, kind, error=""):
        from zlib_dl.gui.widgets import task_status_text
        return task_status_text(DownloadTask(id="t", status=TaskStatus.FAILED.value, error_kind=kind, error=error))

    def test_failed_tasks_show_short_reason(self):
        self.assertEqual(self.label("quota"), "额度用完")
        self.assertEqual(self.label("auth"), "账户失效")
        self.assertEqual(self.label("network", "Cloudflare 522 下载服务器连接超时：网站端临时故障"), "网站故障")
        self.assertEqual(self.label("network", "网络异常：连接被重置"), "网络失败")
        self.assertEqual(self.label("other", "服务端多次未返回下载链接：该文件可能暂不可用"), "无下载链")
        self.assertEqual(self.label("local", "磁盘空间不足：E:"), "磁盘已满")
        self.assertEqual(self.label(""), "失败")
        for text in ("额度用完", "账户失效", "网站故障", "无下载链"):
            self.assertLessEqual(len(text), 4, "状态列只有 72 像素")

    def test_other_statuses_keep_their_label_and_quota_shows_recovery(self):
        from zlib_dl.gui.widgets import format_task_row, quota_recovery_text
        task = DownloadTask(id="t", status=TaskStatus.WAITING_QUOTA.value, error="旧文字")
        row = format_task_row(task)
        self.assertEqual(row[0], "等待额度")
        self.assertIn("次日 0:00 恢复", row[-1])
        self.assertIn("约 2 小时 30 分", quota_recovery_text(datetime(2026, 10, 20, 21, 30)))
        self.assertIn("约 5 分钟", quota_recovery_text(datetime(2026, 10, 20, 23, 55)))


class RatingFilterTest(unittest.TestCase):
    def setUp(self):
        douban.clear_text_cache()
        self.addCleanup(douban.clear_text_cache)
        self.books = [Book(id=str(i), hash=str(i), title=title, author="某") for i, title in
                      enumerate(["甲", "乙", "丙", "丁", "戊"])]
        for title, text in (("甲", "7.2"), ("乙", "8.9"), ("丙", "暂无"), ("丁", "")):
            douban.remember_text(douban.rating_key(title, "某"), text)
        # 戊：还没查到

    def test_threshold_labels(self):
        self.assertEqual(rating_filter.threshold("豆瓣≥7.5"), 7.5)
        self.assertEqual(rating_filter.threshold(rating_filter.ANY_LABEL), 0)
        self.assertEqual(rating_filter.threshold("乱写"), 0)
        self.assertTrue(all(rating_filter.threshold(c) or c == rating_filter.ANY_LABEL for c in rating_filter.RATING_CHOICES))

    def test_filter_keeps_unknown_drops_known_below(self):
        kept, hidden = rating_filter.filter_items(self.books, 8.0, rating_filter.book_rating)
        self.assertEqual([b.title for b in kept], ["乙", "戊"], "已知低分/暂无/没找到的去掉，还没查到的先留着")
        self.assertEqual(hidden, 3)
        self.assertEqual(len(rating_filter.filter_items(self.books, 0, rating_filter.book_rating)[0]), 5)

    def test_sort_rated_first_others_keep_order(self):
        from zlib_dl.services.search import SearchService
        ordered = SearchService.sort_books(self.books, "豆瓣评分", reverse=True)
        self.assertEqual([b.title for b in ordered], ["乙", "甲", "丙", "丁", "戊"])
        ordered = SearchService.sort_books(self.books, "豆瓣评分", reverse=False)
        self.assertEqual([b.title for b in ordered][:2], ["甲", "乙"])

    def test_ratings_from_db_uses_sqlite_cache(self):
        class FakeDB:
            def douban_ratings(self, keys):
                return {douban.rating_key("己", "某"): {"status": "found", "value": "9.1"}}
        result = rating_filter.ratings_from_db(FakeDB(), [("己", "某"), ("乙", "某"), ("庚", "某")])
        self.assertEqual(result[douban.rating_key("己", "某")], (True, 9.1))
        self.assertEqual(result[douban.rating_key("乙", "某")], (True, 8.9), "本次运行已拿到的优先")
        self.assertEqual(result[douban.rating_key("庚", "某")], (False, None))



class ExternalToolsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.book = os.path.join(self._tmp.name, "万历 十五年.epub")
        with open(self.book, "wb") as handle:
            handle.write(b"PK epub")

    def test_normalize_drops_invalid_and_duplicates(self):
        tools = external_tools.normalize_tools([
            {"name": "Sigil", "kind": "program", "path": "C:/Sigil.exe", "formats": ".EPUB, azw3"},
            {"name": "Sigil", "kind": "program", "path": "D:/x.exe"}, {"name": "", "path": "x"},
            {"name": "坏类型", "kind": "shell", "path": "x"}, "坏数据"])
        self.assertEqual(len(tools), 1)
        self.assertEqual(tools[0]["formats"], "epub,azw3")
        self.assertEqual(tools[0]["args"], '"{file}"', "默认把文件路径作为参数")
        from zlib_dl.models import Settings
        self.assertEqual(Settings.from_dict({"external_tools": [{"name": "复制", "kind": "copy", "path": "E:/w"}]}).external_tools[0]["args"], "")
        self.assertEqual(Settings.from_dict({}).external_tools, [])

    def test_build_command_keeps_paths_with_spaces_whole(self):
        tool = external_tools.normalize_tool({"name": "S", "kind": "program", "path": r"C:\Program Files\Sigil\Sigil.exe",
                                              "args": '--open "{file}" --dir {dir}'})
        command = external_tools.build_command(tool, self.book)
        self.assertEqual(command, [tool["path"], "--open", self.book, "--dir", self._tmp.name])
        script = dict(tool, path=r"E:\tools\fix.bat", args="")
        self.assertEqual(external_tools.build_command(script, self.book), ["cmd", "/c", script["path"], self.book],
                         "没写占位符时文件放在最后")
        self.assertEqual(external_tools.build_command(dict(tool, path="E:/x.ps1", args="{stem}"), self.book)[-1], "万历 十五年")

    def test_run_program_and_format_filter(self):
        program = os.path.join(self._tmp.name, "tool.exe")
        open(program, "wb").close()
        calls = []
        tool = external_tools.normalize_tool({"name": "Sigil", "kind": "program", "path": program, "formats": "epub"})
        pdf = os.path.join(self._tmp.name, "b.pdf")
        open(pdf, "wb").close()
        ok, message = external_tools.run_tool(tool, [self.book, pdf, "/不存在.epub"], popen=lambda cmd, **kw: calls.append(cmd))
        self.assertTrue(ok)
        self.assertEqual(calls, [[program, self.book]])
        self.assertIn("1 个格式不符已跳过", message)
        ok, message = external_tools.run_tool(tool, [pdf], popen=lambda cmd, **kw: calls.append(cmd))
        self.assertFalse(ok)
        self.assertIn("EPUB", message)
        missing = dict(tool, path=os.path.join(self._tmp.name, "没有.exe"))
        self.assertFalse(external_tools.run_tool(missing, [self.book], popen=lambda *a, **k: None)[0])

    def test_copy_tool_renames_on_conflict(self):
        target = os.path.join(self._tmp.name, "工作区")
        tool = external_tools.normalize_tool({"name": "复制", "kind": "copy", "path": target})
        for _ in range(2):
            ok, message = external_tools.run_tool(tool, [self.book])
            self.assertTrue(ok, message)
        self.assertEqual(sorted(os.listdir(target)), ["万历 十五年 (2).epub", "万历 十五年.epub"])


if __name__ == "__main__":
    unittest.main()
