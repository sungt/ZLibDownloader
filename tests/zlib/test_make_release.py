# -*- coding: utf-8 -*-
"""make_release.py：打包后生成 ZLibraryDownloader-v<版本> 目录、zip 与 sha256。"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import unittest
import zipfile

import make_release


class MakeReleaseTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        os.makedirs(os.path.join(self.root, "docs"))
        self.write("docs/version.json", json.dumps({"version": "9.8.7"}))
        self.write("README_ZLIB.txt", "readme")
        self.write("启动ZLibrary.bat", "@echo off")
        self.write("zlib-dist/ZLibraryDownloader/ZLibraryDownloader.exe", "exe")
        self.write("zlib-dist/ZLibraryDownloader/_internal/version.json", json.dumps({"version": "9.8.7"}))
        self.write("zlib-dist/ZLibraryDownloader/_internal/PIL/a.pyd", "pyd")

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, relative, text):
        path = os.path.join(self.root, *relative.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(text)

    def test_creates_versioned_folder_zip_and_checksum(self):
        result = make_release.make_release(root=self.root)
        dist = os.path.join(self.root, "zlib-dist")
        folder = os.path.join(dist, "ZLibraryDownloader-v9.8.7")
        for name in ("ZLibraryDownloader.exe", "README_ZLIB.txt", "启动ZLibrary.bat", "_internal/PIL/a.pyd"):
            self.assertTrue(os.path.isfile(os.path.join(folder, name)), name)
        zip_path = os.path.join(dist, "ZLibraryDownloader-v9.8.7-Windows-x64.zip")
        with zipfile.ZipFile(zip_path) as archive:
            names = set(archive.namelist())
        self.assertIn("ZLibraryDownloader/ZLibraryDownloader.exe", names)
        self.assertIn("ZLibraryDownloader/启动ZLibrary.bat", names)
        self.assertIn("ZLibraryDownloader/_internal/version.json", names)
        with open(zip_path, "rb") as handle:
            digest = hashlib.sha256(handle.read()).hexdigest()
        with open(zip_path + ".sha256", "rb") as handle:
            self.assertEqual(handle.read(), ("%s  ZLibraryDownloader-v9.8.7-Windows-x64.zip\r\n" % digest).encode())
        self.assertEqual(result["version"], "9.8.7")
        self.assertFalse(any(name.endswith((".tmp", ".part")) for name in os.listdir(dist)), "不应留下临时文件")

    def test_rebuild_same_version_replaces_old_release(self):
        make_release.make_release(root=self.root)
        stale = os.path.join(self.root, "zlib-dist", "ZLibraryDownloader-v9.8.7", "stale.txt")
        with open(stale, "w") as handle:
            handle.write("old")
        make_release.make_release(root=self.root)
        self.assertFalse(os.path.exists(stale), "同版本重新打包应整体替换旧目录")

    def test_refuses_when_built_exe_is_older_than_source(self):
        self.write("docs/version.json", json.dumps({"version": "9.9.0"}))
        with self.assertRaises(make_release.ReleaseError):
            make_release.make_release(root=self.root)
        self.assertFalse(os.path.exists(os.path.join(self.root, "zlib-dist", "ZLibraryDownloader-v9.8.7")))

    def test_missing_exe_is_reported(self):
        os.remove(os.path.join(self.root, "zlib-dist", "ZLibraryDownloader", "ZLibraryDownloader.exe"))
        with self.assertRaises(make_release.ReleaseError):
            make_release.make_release(root=self.root)


if __name__ == "__main__":
    unittest.main()
