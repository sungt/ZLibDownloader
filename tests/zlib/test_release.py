# -*- coding: utf-8 -*-
"""发布一致性检查：版本号各处一致、打包所需文件齐全、所有模块可导入。

这些问题以前都要到 Windows 上运行 build_zlib_exe.bat 才暴露（或者根本不报错、只是打出旧版本），
现在在任何系统上跑测试就能发现。
"""

from __future__ import annotations

import ast
import importlib
import json
import os
import pkgutil
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8-sig") as handle:
        return handle.read()


def _first_line(*parts):
    return _read(*parts).splitlines()[0]


class ReleaseConsistencyTest(unittest.TestCase):
    def test_version_is_the_same_everywhere(self):
        from zlib_dl.config import APP_VERSION
        self.assertRegex(APP_VERSION, r"^\d+\.\d+\.\d+$")
        places = {
            "docs/version.json": json.loads(_read("docs", "version.json"))["version"],
            "README_ZLIB.txt 第一行": _first_line("README_ZLIB.txt"),
            "docs/使用说明.txt 第一行": _first_line("docs", "使用说明.txt"),
            "docs/更新记录.txt 第一行（最新一条）": _first_line("docs", "更新记录.txt"),
        }
        for where, text in places.items():
            with self.subTest(where=where):
                found = re.search(r"\d+\.\d+\.\d+", text)
                self.assertIsNotNone(found, "%s 里没有版本号" % where)
                self.assertEqual(found.group(0), APP_VERSION,
                                 "%s 的版本号与 zlib_dl/config.py 的 APP_VERSION 不一致" % where)

    def test_build_date_is_the_same_everywhere(self):
        """构建日期只有 config.BUILD_DATE 一个来源（关于页/诊断读它），三处文档必须与它一致。"""
        from zlib_dl.config import BUILD_DATE
        self.assertRegex(BUILD_DATE, r"^\d{4}-\d{2}-\d{2}$")
        payload = json.loads(_read("docs", "version.json"))
        self.assertEqual(payload["build_date"], BUILD_DATE,
                         "docs/version.json 的 build_date 与 config.BUILD_DATE 不一致")
        for name in ("README_ZLIB.txt", "docs/使用说明.txt"):
            lines = _read(*name.split("/")).splitlines()
            with self.subTest(where=name):
                self.assertIn("构建日期：" + BUILD_DATE, lines[1] if len(lines) > 1 else "",
                              "%s 第二行的构建日期与 config.BUILD_DATE 不一致" % name)

    def test_spec_data_files_exist(self):
        """spec 里列出的数据文件和图标都必须存在，否则 PyInstaller 在最后一步才报错。"""
        spec = _read("ZLibraryDownloader.spec")
        tree = ast.parse(spec)
        datas, icons = [], []
        for node in ast.walk(tree):
            if isinstance(node, ast.keyword) and node.arg == "datas":
                datas = [elt.elts[0].value for elt in node.value.elts]
            if isinstance(node, ast.keyword) and node.arg == "icon":
                icons = [elt.value for elt in node.value.elts] if isinstance(node.value, ast.List) else [node.value.value]
        self.assertTrue(datas, "spec 中没有找到 datas")
        for path in [*datas, *icons, "ZLibraryDownloader_GUI.py"]:
            with self.subTest(path=path):
                self.assertTrue(os.path.isfile(os.path.join(ROOT, path)), "打包需要的文件不存在：%s" % path)

    def test_every_module_imports(self):
        """逐个导入 zlib_dl 下的全部模块：只在某个页面或某个系统才用到的模块，语法/导入错误也能提前发现。"""
        import zlib_dl
        failures = []
        for info in pkgutil.walk_packages(zlib_dl.__path__, "zlib_dl."):
            try:
                importlib.import_module(info.name)
            except Exception as exc:  # noqa: BLE001
                failures.append("%s: %s" % (info.name, exc))
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
