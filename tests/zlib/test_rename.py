# -*- coding: utf-8 -*-
"""按命名模板重排书库文件：计划计算、重名不覆盖、数据库路径回写。

全部在临时目录里跑，不联网、不动真实书库。
"""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from zlib_dl.db import DatabaseManager
from zlib_dl.naming import preview
from zlib_dl.services.rename import RenameItem, apply_rename, describe, plan_rename


def record(number, title, author="作者", year="2005", extension="epub", path=""):
    return {"id": number, "book_id": str(number), "book_hash": "h%d" % number, "title": title,
            "author": author, "year": year, "language": "chinese", "extension": extension,
            "file_path": path, "publisher": "出版社"}


class PlanRenameTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def touch(self, name, data=b"x"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return str(path)

    def test_empty_template_makes_empty_plan(self):
        plan = plan_rename([record(1, "书", path=self.touch("a.epub"))], base_dir=str(self.root), template="")
        self.assertEqual(plan.items, [])
        self.assertEqual(plan.moves, [])

    def test_plans_move_into_template_folders(self):
        source = self.touch("旧名字.epub")
        plan = plan_rename([record(1, "中国现代小说史", path=source)], base_dir=str(self.root),
                           template="{作者}/{书名}")
        self.assertEqual(len(plan.items), 1)
        item = plan.items[0]
        self.assertFalse(item.skipped)
        self.assertTrue(item.changed)
        self.assertEqual(Path(item.target), self.root / "作者" / "中国现代小说史.epub")
        self.assertEqual(plan.moves, [item])

    def test_already_matching_file_is_not_moved(self):
        target = self.touch("作者/中国现代小说史.epub")
        plan = plan_rename([record(1, "中国现代小说史", path=target)], base_dir=str(self.root),
                           template="{作者}/{书名}")
        self.assertEqual(plan.moves, [])
        self.assertEqual(len(plan.unchanged), 1)

    def test_missing_file_is_skipped_with_reason(self):
        plan = plan_rename([record(1, "书", path=str(self.root / "不存在.epub"))], base_dir=str(self.root),
                           template="{书名}")
        self.assertTrue(plan.items[0].skipped)
        self.assertIn("不存在", plan.items[0].reason)
        self.assertEqual(plan.moves, [])

    def test_record_without_path_is_skipped(self):
        plan = plan_rename([record(1, "书", path="")], base_dir=str(self.root), template="{书名}")
        self.assertTrue(plan.items[0].skipped)
        self.assertIn("路径", plan.items[0].reason)

    def test_conflict_with_existing_file_gets_suffix(self):
        source = self.touch("旧.epub")
        self.touch("作者/中国现代小说史.epub", b"already here")
        plan = plan_rename([record(1, "中国现代小说史", path=source)], base_dir=str(self.root),
                           template="{作者}/{书名}")
        item = plan.items[0]
        self.assertTrue(item.conflict, "目标已存在时应标记重名")
        self.assertNotEqual(Path(item.target), self.root / "作者" / "中国现代小说史.epub")
        self.assertIn("(2)", Path(item.target).name)

    def test_two_records_with_same_template_target_do_not_collide(self):
        """同一作者下两本同名书（不同版本）不能互相覆盖。"""
        first = self.touch("a.epub")
        second = self.touch("b.pdf")
        plan = plan_rename([record(1, "同名书", extension="epub", path=first),
                            record(2, "同名书", extension="pdf", path=second)],
                           base_dir=str(self.root), template="{作者}/{书名}")
        targets = [item.target for item in plan.moves]
        self.assertEqual(len(set(os.path.normcase(t) for t in targets)), 2, "两个目标不能相同")

    def test_invalid_template_marks_every_item_skipped(self):
        source = self.touch("a.epub")
        plan = plan_rename([record(1, "书", path=source)], base_dir=str(self.root), template="{未知占位符}")
        self.assertTrue(plan.items[0].skipped)
        self.assertIn("模板无效", plan.items[0].reason)

    def test_describe_uses_relative_path(self):
        source = self.touch("作者/书.epub")
        item = RenameItem(record_id=1, title="书", author="作者", extension="epub", source=source, target=source)
        self.assertEqual(describe(item, base_dir=str(self.root)), os.path.join("作者", "书.epub"))


class ApplyRenameTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)
        self.db = DatabaseManager(str(self.root / "z.db"))

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def record_download(self, number, title, path):
        self.db.record_download(book_id=str(number), book_hash="h%d" % number, extension="epub",
                                title=title, author="作者", year="2005", file_path=path)

    def test_apply_moves_file_and_updates_database(self):
        source = self.root / "旧.epub"
        source.write_bytes(b"content")
        self.record_download(1, "中国现代小说史", str(source))
        plan = plan_rename([record(1, "中国现代小说史", path=str(source))], base_dir=str(self.root),
                           template="{作者}/{书名}")
        result = apply_rename(plan, update_path=lambda record_id, path: self.db.relink_download(record_id, path))
        self.assertEqual(result, {"moved": 1, "skipped": 0, "failed": 0})
        target = self.root / "作者" / "中国现代小说史.epub"
        self.assertTrue(target.is_file(), "文件应移动到模板位置")
        self.assertFalse(source.exists(), "旧位置不应残留")
        self.assertEqual(target.read_bytes(), b"content", "内容必须原样")
        stored, _ = self.db.library()
        self.assertEqual(Path(stored[0]["file_path"]), target)

    def test_apply_does_not_overwrite_existing_file(self):
        source = self.root / "旧.epub"
        source.write_bytes(b"new content")
        target = self.root / "作者" / "中国现代小说史.epub"
        target.parent.mkdir(parents=True)
        target.write_bytes(b"precious")
        self.record_download(1, "中国现代小说史", str(source))
        plan = plan_rename([record(1, "中国现代小说史", path=str(source))], base_dir=str(self.root),
                           template="{作者}/{书名}")
        apply_rename(plan, update_path=lambda record_id, path: self.db.relink_download(record_id, path))
        self.assertEqual(target.read_bytes(), b"precious", "已有文件不能被覆盖")
        moved = list((self.root / "作者").glob("*"))
        self.assertEqual(len(moved), 2, "新文件应另起名字")

    def test_apply_failure_is_counted_and_does_not_stop_others(self):
        good = self.root / "旧好.epub"
        good.write_bytes(b"ok")
        bad = self.root / "旧坏.epub"
        bad.write_bytes(b"bad")
        plan = plan_rename([record(1, "好", path=str(good)), record(2, "坏", path=str(bad))],
                           base_dir=str(self.root), template="{书名}")
        self.assertEqual(len(plan.moves), 2, "两个文件都应进入计划")
        real_replace = os.replace

        def flaky(source, target):
            if "坏" in str(source):
                raise OSError("模拟占用")
            return real_replace(source, target)

        with mock.patch("zlib_dl.services.rename.os.replace", side_effect=flaky):
            result = apply_rename(plan, update_path=lambda record_id, path: None)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["moved"], 1)
        self.assertTrue((self.root / "好.epub").is_file(), "成功的那个仍应移动")
        self.assertTrue(bad.exists(), "失败的文件保持原样")

    def test_apply_reports_database_failure_after_move(self):
        source = self.root / "旧.epub"
        source.write_bytes(b"content")
        plan = plan_rename([record(1, "书", path=str(source))], base_dir=str(self.root), template="{书名}")

        def failing_update(record_id, path):
            raise RuntimeError("数据库锁住")

        result = apply_rename(plan, update_path=failing_update)
        self.assertEqual(result["failed"], 1)
        self.assertEqual(result["moved"], 0)
        self.assertTrue((self.root / "书.epub").is_file(), "文件已经移动，不应回滚")
        self.assertIn("更新记录失败", plan.items[0].reason)


class TemplatePreviewConsistencyTest(unittest.TestCase):
    """预览与实际重排必须用同一套命名规则，否则用户看到的示例是假的。"""

    def test_preview_matches_plan_target(self):
        _tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(_tmp.cleanup)
        root = Path(_tmp.name)
        source = root / "旧.epub"
        source.write_bytes(b"x")
        template = "{作者}/{书名}（{出版社}，{年份}）"
        item_record = record(1, "中国现代小说史", path=str(source))
        plan = plan_rename([item_record], base_dir=str(root), template=template)
        # 用同一套字段跑 naming.render，结果应与计划里的目标一致
        from zlib_dl.naming import book_fields, render
        fields = book_fields(title=item_record["title"], author=item_record["author"],
                             publisher=item_record["publisher"], year=item_record["year"],
                             language=item_record["language"], extension=item_record["extension"],
                             id=item_record["book_id"])
        folders, stem = render(template, fields)
        self.assertEqual(Path(plan.items[0].target), root.joinpath(*folders, stem + ".epub"))
        # preview() 用的是固定示例书，只校验它仍能正常渲染（不抛异常）
        self.assertTrue(preview(template, "epub").endswith(".epub"))


if __name__ == "__main__":
    unittest.main()
