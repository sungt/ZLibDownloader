# -*- coding: utf-8 -*-
"""文件命名模板：占位符、缺失元数据的整理、路径安全，以及经下载管理器落盘的完整链路。"""

from __future__ import annotations

import os
import unittest
from dataclasses import replace

from tests.zlib.test_queue import BOOK, ManagerTestCase
from zlib_dl import naming
from zlib_dl.models import Settings, TaskStatus


def fields(**values):
    base = dict(title="中国现代小说史", author="夏志清", publisher="复旦大学出版社", year="2005",
                language="chinese", extension="epub", id="5719912")
    base.update(values)
    return naming.book_fields(**base)


class TemplateTest(unittest.TestCase):
    def test_presets_render(self):
        self.assertEqual(naming.render("{作者}/{书名}（{出版社}，{年份}）", fields()),
                         (["夏志清"], "中国现代小说史（复旦大学出版社，2005）"))
        self.assertEqual(naming.render("{格式}/{书名} - {作者}", fields()), (["EPUB"], "中国现代小说史 - 夏志清"))
        for template in naming.PRESETS:
            if template:
                naming.validate_template(template)

    def test_missing_metadata_leaves_no_empty_brackets_or_dangling_separators(self):
        template = "{书名}（{出版社}，{年份}）"
        self.assertEqual(naming.render(template, fields(publisher=""))[1], "中国现代小说史（2005）")
        self.assertEqual(naming.render(template, fields(year="0"))[1], "中国现代小说史（复旦大学出版社）")
        self.assertEqual(naming.render(template, fields(publisher="", year=""))[1], "中国现代小说史")
        self.assertEqual(naming.render("{书名} - {作者}", fields(author=""))[1], "中国现代小说史")

    def test_unsafe_templates_are_rejected(self):
        for bad in ("../{书名}", "/{书名}", "C:/{书名}", "{作者}", "{书", "{未知}", "a/b/c/d/{书名}", "{作者}//{书名}"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                naming.validate_template(bad)

    def test_metadata_cannot_create_folders_or_reserved_names(self):
        folders, stem = naming.render("{作者}/{书名}", fields(title="上/下册", author="CON"))
        self.assertEqual(folders, ["_CON"])
        self.assertNotIn("/", stem)
        folders, _ = naming.render("{作者}/{书名}", fields(author="保罗·M.肯尼迪"))
        self.assertEqual(folders, ["保罗·M.肯尼迪"], "目录名中的点号不是扩展名，不能改动作者名")
        folders, stem = naming.render("{作者}/{书名}", fields(title="", author="", id="77"))
        self.assertEqual((folders, stem), (["未知"], "77"))

    def test_invalid_template_in_settings_file_falls_back_to_default(self):
        self.assertEqual(Settings.from_dict({"filename_template": "../{书名}"}).filename_template, "")
        self.assertEqual(Settings.from_dict({"filename_template": "{作者}\\{书名}"}).filename_template, "{作者}/{书名}")


class TemplateDownloadTest(ManagerTestCase):
    def test_download_is_saved_under_template_folders(self):
        self.settings.filename_template = "{作者}/{书名}（{出版社}，{年份}）"
        book = replace(BOOK, author="保罗·M.肯尼迪", publisher="商务印书馆", year="2022")
        task, _ = self.manager.add_book(book)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        expected = os.path.join(self.settings.download_dir, "保罗·M.肯尼迪", "测试书（商务印书馆，2022）.epub")
        self.assertEqual(os.path.normpath(finished.file_path), os.path.normpath(expected))
        self.assertTrue(os.path.isfile(expected))

    def test_empty_template_keeps_site_filename(self):
        task, _ = self.manager.add_book(BOOK)
        self.manager.start()
        finished = self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertEqual(os.path.dirname(finished.file_path), self.settings.download_dir)


if __name__ == "__main__":
    unittest.main()
