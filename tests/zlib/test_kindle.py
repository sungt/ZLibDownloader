# -*- coding: utf-8 -*-
"""本机 Send to Kindle 集成：安装探测、官方命令行与批量/格式处理（全部离线）。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from zlib_dl import kindle

_UNINSTALL_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"


class _FakeKey:
    def __init__(self, values=None, children=None):
        self.values = values or {}
        self.children = children or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeWinreg:
    """够用的 winreg 替身：只覆盖 _registry_candidate 用到的接口。"""

    HKEY_CURRENT_USER = 1
    HKEY_LOCAL_MACHINE = 2

    def __init__(self, install_dir, display_name="Amazon Send to Kindle"):
        entry = _FakeKey({
            "DisplayName": display_name,
            "InstallLocation": "",
            "UninstallString": '"%s" /S' % os.path.join(install_dir, "uninstall.exe"),
        })
        self.root = _FakeKey(children={display_name: entry})

    def OpenKey(self, hive, name):
        if isinstance(hive, _FakeKey):
            return hive.children[name]
        if (hive, name) == (self.HKEY_CURRENT_USER, _UNINSTALL_SUBKEY):
            return self.root
        raise FileNotFoundError(2, "no such key")

    def EnumKey(self, key, index):
        try:
            return list(key.children)[index]
        except IndexError:
            raise OSError(22, "no more data") from None

    def QueryValueEx(self, key, name):
        if name not in key.values:
            raise FileNotFoundError(2, "no such value")
        return key.values[name], 1


class FindSendToKindleTest(unittest.TestCase):
    def setUp(self):
        kindle._cache.clear()   # 清掉其它用例留下的进程缓存

    def tearDown(self):
        kindle._cache.clear()

    def test_finds_app_under_program_files_and_caches_result(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "Amazon" / "SendToKindle"
            install.mkdir(parents=True)
            exe = install / "SendToKindle.exe"
            exe.write_bytes(b"fixture")
            with mock.patch.dict(os.environ, {"ProgramFiles(x86)": tmp}), \
                    mock.patch.object(kindle.shutil, "which", return_value=""), \
                    mock.patch.object(kindle, "_registry_candidate", return_value=""):
                self.assertEqual(kindle.find_send_to_kindle(refresh=True), str(exe))
                exe.unlink()   # 缓存后不再重复探测；显式 refresh 才重查
                self.assertEqual(kindle.find_send_to_kindle(), str(exe))
                self.assertEqual(kindle.find_send_to_kindle(refresh=True), "")

    def test_returns_empty_when_not_installed(self):
        with mock.patch.object(kindle, "_standard_candidates", return_value=[]), \
                mock.patch.object(kindle.shutil, "which", return_value=""), \
                mock.patch.object(kindle, "_registry_candidate", return_value=""):
            self.assertEqual(kindle.find_send_to_kindle(refresh=True), "")

    def test_falls_back_to_command_path(self):
        with mock.patch.object(kindle, "_standard_candidates", return_value=[]), \
                mock.patch.object(kindle.shutil, "which", return_value="/opt/SendToKindle") as which:
            self.assertEqual(kindle.find_send_to_kindle(refresh=True), "/opt/SendToKindle")
            which.assert_called_once_with("SendToKindle")

    def test_registry_fallback_handles_custom_install_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "Portable Apps" / "SendToKindle Custom"
            install.mkdir(parents=True)
            exe = install / "SendToKindle.exe"
            exe.write_bytes(b"fixture")
            fake = _FakeWinreg(install)
            with mock.patch.dict(sys.modules, {"winreg": fake}), \
                    mock.patch.object(kindle, "IS_WINDOWS", True), \
                    mock.patch.object(kindle, "_standard_candidates", return_value=[]), \
                    mock.patch.object(kindle.shutil, "which", return_value=""):
                self.assertEqual(kindle.find_send_to_kindle(refresh=True), str(exe))

    def test_registry_fallback_ignores_unrelated_programs(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "SendToKindle"
            install.mkdir()
            (install / "SendToKindle.exe").write_bytes(b"fixture")
            fake = _FakeWinreg(install, display_name="Calibre")
            with mock.patch.dict(sys.modules, {"winreg": fake}), \
                    mock.patch.object(kindle, "IS_WINDOWS", True), \
                    mock.patch.object(kindle, "_standard_candidates", return_value=[]), \
                    mock.patch.object(kindle.shutil, "which", return_value=""):
                self.assertEqual(kindle.find_send_to_kindle(refresh=True), "")

    def test_install_value_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "Program Files (x86)" / "Amazon" / "SendToKindle"
            install.mkdir(parents=True)
            exe = str(install / "SendToKindle.exe")
            (install / "SendToKindle.exe").write_bytes(b"fixture")
            self.assertEqual(kindle._exe_from_install_value(str(install)), exe)
            self.assertEqual(kindle._exe_from_install_value('"%s"' % (install / "uninstall.exe")), exe)
            self.assertEqual(kindle._exe_from_install_value('%s /S' % (install / "uninstall.exe")), exe)
            self.assertEqual(kindle._exe_from_install_value(""), "")
            self.assertEqual(kindle._exe_from_install_value(str(Path(tmp) / "nowhere")), "")

    def test_supported_extensions_cover_amazon_list(self):
        for extension in ("epub", "EPUB", "pdf", "docx", "txt", "html", "jpg", "BMP"):
            with self.subTest(extension=extension):
                self.assertTrue(kindle.supported_file("书." + extension))
        for extension in ("mobi", "azw3", "djvu", "fb2", ""):
            with self.subTest(extension=extension):
                self.assertFalse(kindle.supported_file("书" + ("." + extension if extension else "")))


class SendToKindleCommandTest(unittest.TestCase):
    EXE = r"C:\Program Files (x86)\Amazon\SendToKindle\SendToKindle.exe"

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._tmp.cleanup)

    def make(self, name: str) -> str:
        path = os.path.abspath(os.path.join(self._tmp.name, name))
        with open(path, "wb") as handle:
            handle.write(b"fixture")
        return path

    def command_for(self, files):
        command = [self.EXE, "-cmd", "send", "-launcher", "shellextension"]
        for path in files:
            command += ["-file", path]
        return command

    def test_builds_official_command_line(self):
        epub = self.make("book.epub")
        with mock.patch.object(kindle.subprocess, "Popen") as popen:
            ok, message = kindle.send_to_kindle([epub], executable=self.EXE)
        self.assertTrue(ok)
        popen.assert_called_once_with(self.command_for([epub]), close_fds=True)
        self.assertIn("1 个文件", message)

    def test_duplicate_paths_are_sent_once(self):
        epub = self.make("book.epub")
        with mock.patch.object(kindle.subprocess, "Popen") as popen:
            ok, _ = kindle.send_to_kindle([epub, epub, epub], executable=self.EXE)
        self.assertTrue(ok)
        popen.assert_called_once_with(self.command_for([epub]), close_fds=True)

    def test_unsupported_and_missing_files_do_not_launch(self):
        mobi = self.make("book.mobi")
        missing = os.path.join(self._tmp.name, "gone.epub")
        with mock.patch.object(kindle.subprocess, "Popen") as popen:
            ok, message = kindle.send_to_kindle([mobi, missing], executable=self.EXE)
        self.assertFalse(ok)
        popen.assert_not_called()
        self.assertIn("格式", message)

    def test_mixed_batch_reports_what_was_skipped(self):
        epub = self.make("book.epub")
        mobi = self.make("book.mobi")
        missing = os.path.join(self._tmp.name, "gone.epub")
        with mock.patch.object(kindle.subprocess, "Popen") as popen:
            ok, message = kindle.send_to_kindle([epub, mobi, missing], executable=self.EXE)
        self.assertTrue(ok)
        popen.assert_called_once_with(self.command_for([epub]), close_fds=True)
        self.assertIn("1 个格式不受支持", message)
        self.assertIn("1 个已不存在", message)

    def test_more_than_25_files_is_split_at_official_limit(self):
        files = [self.make("book%02d.epub" % index) for index in range(26)]
        with mock.patch.object(kindle.subprocess, "Popen") as popen:
            ok, message = kindle.send_to_kindle(files, executable=self.EXE)
        self.assertTrue(ok)
        self.assertEqual(popen.call_count, 2)
        self.assertEqual(popen.call_args_list[0].args[0], self.command_for(files[:25]))
        self.assertEqual(popen.call_args_list[1].args[0], self.command_for(files[25:]))
        self.assertIn("分 2 次", message)

    def test_reports_when_app_is_not_installed(self):
        epub = self.make("book.epub")
        with mock.patch.object(kindle, "find_send_to_kindle", return_value=""), \
                mock.patch.object(kindle.subprocess, "Popen") as popen:
            ok, message = kindle.send_to_kindle([epub])
        self.assertFalse(ok)
        popen.assert_not_called()
        self.assertIn("未检测到", message)

    def test_reports_start_failure(self):
        epub = self.make("book.epub")
        with mock.patch.object(kindle.subprocess, "Popen", side_effect=OSError("拒绝访问")):
            ok, message = kindle.send_to_kindle([epub], executable=self.EXE)
        self.assertFalse(ok)
        self.assertIn("无法启动", message)


if __name__ == "__main__":
    unittest.main()
