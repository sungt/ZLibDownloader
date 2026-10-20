# -*- coding: utf-8 -*-
"""设置存储迁移与恢复单测：结构版本、迁移前备份、损坏回退、代理凭据不落盘。"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

from zlib_dl.models import Settings
from zlib_dl.storage import (
    PROXY_SECRET_FIELD,
    SETTINGS_SCHEMA_VERSION,
    AppPaths,
    ConfigManager,
    atomic_write_json,
    read_json,
)


class StorageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.paths = AppPaths(root=self.tmp.name).ensure()
        self.path = self.paths.settings_path

    def write_raw(self, payload, path=None):
        path = path or self.path
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            if isinstance(payload, str):
                handle.write(payload)
            else:
                json.dump(payload, handle, ensure_ascii=False)


class AtomicWriteTest(StorageTestCase):
    def test_round_trip(self):
        target = os.path.join(self.tmp.name, "sub", "data.json")
        atomic_write_json(target, {"a": 1, "中文": "值"})
        self.assertEqual(read_json(target), {"a": 1, "中文": "值"})

    def test_no_temporary_files_left(self):
        target = os.path.join(self.tmp.name, "data.json")
        atomic_write_json(target, {"a": 1})
        leftovers = [name for name in os.listdir(self.tmp.name) if name.startswith(".tmp")]
        self.assertEqual(leftovers, [])


class MigrationTest(StorageTestCase):
    def test_new_save_marks_schema_version(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings(theme="dark"))
        raw = read_json(self.path)
        self.assertEqual(raw["schema_version"], SETTINGS_SCHEMA_VERSION)
        self.assertEqual(raw["theme"], "dark")
        self.assertNotIn(PROXY_SECRET_FIELD, raw)

    def test_old_file_is_backed_up_before_first_save(self):
        self.write_raw({"theme": "dark", "max_concurrent": 2})
        manager = ConfigManager(self.paths)
        settings = manager.load()
        self.assertEqual(settings.theme, "dark")
        old_backup = self.path + ".pre-v0"
        self.assertTrue(os.path.isfile(old_backup), "旧结构首次加载应保留原文件")
        self.assertEqual(read_json(old_backup)["theme"], "dark")
        manager.save(settings)
        self.assertEqual(read_json(self.path)["schema_version"], SETTINGS_SCHEMA_VERSION)

    def test_load_of_v1_does_not_create_another_migration_backup(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings())
        ConfigManager(self.paths).load()
        self.assertFalse(os.path.exists(self.path + ".pre-v0"))

    def test_previous_save_is_kept_as_bak(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings(theme="dark"))
        manager.save(Settings(theme="light"))
        self.assertEqual(read_json(self.path + ".bak")["theme"], "dark")
        self.assertEqual(read_json(self.path)["theme"], "light")

    def test_unknown_fields_are_preserved_for_downgrade(self):
        self.write_raw({"schema_version": 0, "theme": "dark", "future_option": "x"})
        manager = ConfigManager(self.paths)
        settings = manager.load()
        manager.save(settings)
        self.assertEqual(read_json(self.path)["future_option"], "x")


class RecoveryTest(StorageTestCase):
    def test_corrupt_file_falls_back_to_backup(self):
        self.write_raw({"theme": "dark", "download_dir": "D:/books"})
        self.write_raw({"theme": "dark", "download_dir": "D:/books"}, path=self.path + ".bak")
        self.write_raw("{broken json")
        manager = ConfigManager(self.paths)
        settings = manager.load()
        self.assertTrue(manager.recovered_from_backup)
        self.assertEqual(settings.download_dir, "D:/books")
        corrupt = [name for name in os.listdir(os.path.dirname(self.path))
                   if os.path.basename(self.path) + ".corrupt-" in name]
        self.assertTrue(corrupt, "损坏文件应保留副本而不是直接丢弃")

    def test_corrupt_file_without_backup_uses_defaults(self):
        self.write_raw("{broken json")
        manager = ConfigManager(self.paths)
        settings = manager.load()
        self.assertFalse(manager.recovered_from_backup)
        self.assertEqual(settings.theme, "light")

    def test_backup_with_wrong_type_is_ignored(self):
        self.write_raw("[1, 2, 3]", path=self.path + ".bak")
        self.write_raw("{broken json")
        settings = ConfigManager(self.paths).load()
        self.assertEqual(settings.theme, Settings().theme)


@unittest.skipUnless(sys.platform == "win32", "DPAPI 代理凭据保护仅在 Windows 生效")
class ProxySecretTest(StorageTestCase):
    def test_proxy_password_never_written_in_plaintext(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings(proxy="http://alice:topsecret@127.0.0.1:7890"))
        with open(self.path, encoding="utf-8") as handle:
            text = handle.read()
        self.assertNotIn("topsecret", text)
        self.assertIn(PROXY_SECRET_FIELD, text)
        loaded = ConfigManager(self.paths).load()
        self.assertEqual(loaded.proxy, "http://alice:topsecret@127.0.0.1:7890")

    def test_switching_host_drops_old_secret(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings(proxy="http://alice:topsecret@127.0.0.1:7890"))
        manager.save(Settings(proxy="socks5://127.0.0.1:10808"))
        raw = read_json(self.path)
        self.assertNotIn(PROXY_SECRET_FIELD, raw)
        self.assertEqual(raw["proxy"], "socks5://127.0.0.1:10808")


if __name__ == "__main__":
    unittest.main()
