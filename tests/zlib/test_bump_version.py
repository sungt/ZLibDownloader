# -*- coding: utf-8 -*-
"""版本号同步脚本：五处一起改、保留 BOM 与换行、--check 能发现不一致。

"改漏一处 → 打包仍是旧版本"是用户实际踩过的坑，这里把 bump_version.py 的行为固定下来。
"""

from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

import bump_version


class BumpVersionTest(unittest.TestCase):
    """在临时目录里放一份五处版本文件，验证脚本只改该改的地方。"""

    def setUp(self):
        # 脚本的中文提示不写进测试日志：Windows 打包日志是 GBK，混进 UTF-8 输出会变成乱码
        stdout = mock.patch("sys.stdout", new_callable=io.StringIO)
        stdout.start()
        self.addCleanup(stdout.stop)
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = self._tmp.name
        os.makedirs(os.path.join(self.root, "zlib_dl"))
        os.makedirs(os.path.join(self.root, "docs"))
        # 模仿真实文件：README/使用说明带 BOM + CRLF，更新记录 CRLF 无 BOM，config 与 json 无 BOM
        self.write("zlib_dl/config.py", 'APP_VERSION = "1.0.0"\nBUILD_DATE = "2026-01-01"\n',
                   bom=False, nl="\r\n")
        self.write("docs/version.json", json.dumps({"application": "ZLibraryDownloader", "version": "1.0.0",
                                                    "build_date": "2026-01-01", "platform": "Windows x64"},
                                                   ensure_ascii=False, indent=2) + "\n", bom=False, nl="\n")
        self.write("README_ZLIB.txt", "ZLibraryDownloader v1.0.0（Windows x64）\n构建日期：2026-01-01\n",
                   bom=True, nl="\r\n")
        self.write("docs/使用说明.txt", "ZLibraryDownloader v1.0.0 分享版使用说明\n构建日期：2026-01-01\n",
                   bom=True, nl="\r\n")
        self.write("docs/更新记录.txt", "ZLibraryDownloader v1.0.0 — 2026-01-01\n\n旧内容\n", bom=False, nl="\r\n")

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name, text, *, bom, nl):
        path = os.path.join(self.root, *name.split("/"))
        raw = ("\ufeff" if bom else "") + text.replace("\n", nl)
        with open(path, "wb") as handle:
            handle.write(raw.encode("utf-8"))

    def read(self, name):
        with open(os.path.join(self.root, *name.split("/")), "rb") as handle:
            raw = handle.read()
        return raw.decode("utf-8-sig"), raw

    def test_bump_updates_all_five_places(self):
        bump_version.bump("1.2.3", "2026-05-06", root=self.root)
        config, _ = self.read("zlib_dl/config.py")
        self.assertIn('APP_VERSION = "1.2.3"', config)
        self.assertIn('BUILD_DATE = "2026-05-06"', config, "config.py 的构建日期应与 version.json 同步更新")
        self.assertEqual(json.loads(self.read("docs/version.json")[0])["version"], "1.2.3")
        self.assertEqual(json.loads(self.read("docs/version.json")[0])["build_date"], "2026-05-06")
        for name in ("README_ZLIB.txt", "docs/使用说明.txt", "docs/更新记录.txt"):
            first = self.read(name)[0].splitlines()[0]
            self.assertIn("1.2.3", first, "%s 第一行应带上新版本号" % name)

    def test_bump_preserves_bom_and_line_endings(self):
        bump_version.bump("1.2.3", "2026-05-06", root=self.root)
        for name, want_bom in (("README_ZLIB.txt", True), ("docs/使用说明.txt", True),
                               ("docs/更新记录.txt", False), ("zlib_dl/config.py", False),
                               ("docs/version.json", False)):
            with self.subTest(name=name):
                _, raw = self.read(name)
                self.assertEqual(raw.startswith(b"\xef\xbb\xbf"), want_bom, "%s 的 BOM 应保持原样" % name)
                self.assertGreater(raw.count(b"\r\n"), 0 if name != "docs/version.json" else -1,
                                   "%s 的换行应保持原样" % name)

    def test_bump_does_not_touch_other_version_like_text(self):
        self.write("docs/更新记录.txt",
                   "ZLibraryDownloader v1.0.0 — 2026-01-01\n\n上次更新到 0.9.9，见 v0.9.9 说明\n",
                   bom=False, nl="\r\n")
        bump_version.bump("1.2.3", "2026-05-06", root=self.root)
        body = self.read("docs/更新记录.txt")[0]
        self.assertIn("v1.2.3 — 2026-01-01", body.splitlines()[0])
        self.assertIn("v0.9.9", body, "正文里的历史版本号不应被改掉")

    def test_check_reports_mismatch_and_agreement(self):
        self.assertEqual(bump_version.check(self.root), 0)
        self.write("README_ZLIB.txt", "ZLibraryDownloader v9.9.9（Windows x64）\n构建日期：2026-01-01\n",
                   bom=True, nl="\r\n")
        self.assertEqual(bump_version.check(self.root), 1, "有一处不一致时 --check 应返回非零")

    def test_check_reports_build_date_mismatch(self):
        """config.py 的 BUILD_DATE 与 version.json 不一致时（关于页与打包记录会互相矛盾）也要报错。"""
        self.write("zlib_dl/config.py", 'APP_VERSION = "1.0.0"\nBUILD_DATE = "2026-01-02"\n',
                   bom=False, nl="\r\n")
        self.assertEqual(bump_version.check(self.root), 1, "构建日期不一致时 --check 也应返回非零")

    def test_check_on_real_repository(self):
        """真实仓库当前必须五处一致（test_release 也从另一侧校验）。"""
        self.assertEqual(bump_version.check(), 0)


if __name__ == "__main__":
    unittest.main()
