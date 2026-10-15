# -*- coding: utf-8 -*-
"""代理凭据保护：settings.json 不落明文密码，DPAPI 密文可回读；换用户/密文不可读时保留密文不猜密码。"""

from __future__ import annotations

import json
import tempfile
import unittest
from unittest import mock

from zlib_dl import storage
from zlib_dl.models import Settings
from zlib_dl.secrets import SessionProtectionError
from zlib_dl.storage import (AppPaths, ConfigManager, PROXY_SECRET_FIELD,
                             proxy_host, sanitize_proxy, strip_proxy_credentials)


class ProxyFormatTest(unittest.TestCase):
    def test_sanitize_keeps_host_and_hides_credentials(self):
        self.assertEqual(sanitize_proxy("http://user:pass@127.0.0.1:7890"), "http://user:***@127.0.0.1:7890")
        self.assertEqual(sanitize_proxy("socks5h://token@127.0.0.1:1080"), "socks5h://***@127.0.0.1:1080")
        self.assertEqual(sanitize_proxy("socks5://127.0.0.1:1080"), "socks5://127.0.0.1:1080")
        self.assertEqual(sanitize_proxy(""), "")

    def test_strip_credentials_keeps_socks_scheme(self):
        self.assertEqual(strip_proxy_credentials("socks5h://token@127.0.0.1:1080"), "socks5h://127.0.0.1:1080")
        self.assertEqual(proxy_host("socks5h://token@127.0.0.1:1080"), "127.0.0.1:1080")

    def test_settings_document_never_carries_the_cipher_field(self):
        self.assertNotIn(PROXY_SECRET_FIELD, Settings(proxy="http://u:p@h:1").to_dict())


class ProxySecretTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.paths = AppPaths(root=self._tmp.name).ensure()

    def tearDown(self):
        self._tmp.cleanup()

    def raw(self):
        with open(self.paths.settings_path, encoding="utf-8") as handle:
            return json.load(handle)

    def read_text(self):
        with open(self.paths.settings_path, encoding="utf-8") as handle:
            return handle.read()

    def test_save_encrypts_and_load_restores(self):
        ConfigManager(self.paths).save(Settings(proxy="http://user:secret@127.0.0.1:7890"))
        raw = self.raw()
        self.assertEqual(raw["proxy"], "http://user:***@127.0.0.1:7890")
        self.assertTrue(raw[PROXY_SECRET_FIELD])
        self.assertNotIn("secret", self.read_text(), "明文密码不能出现在设置文件里")
        self.assertEqual(ConfigManager(self.paths).load().proxy, "http://user:secret@127.0.0.1:7890")

    def test_sentinel_edit_keeps_saved_password(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings(proxy="http://user:secret@127.0.0.1:7890"))
        manager.update(proxy="http://user:***@127.0.0.1:9999")
        self.assertEqual(ConfigManager(self.paths).load().proxy, "http://user:secret@127.0.0.1:9999")
        manager.update(proxy="http://user:brandnew@127.0.0.1:9999")
        self.assertEqual(ConfigManager(self.paths).load().proxy, "http://user:brandnew@127.0.0.1:9999")

    def test_token_only_username_is_protected_too(self):
        ConfigManager(self.paths).save(Settings(proxy="socks5h://token123@127.0.0.1:1080"))
        self.assertNotIn("token123", self.read_text())
        restored = ConfigManager(self.paths).load().proxy
        self.assertTrue(restored.startswith("socks5h://token123"), restored)

    def test_clearing_proxy_removes_secret(self):
        manager = ConfigManager(self.paths)
        manager.save(Settings(proxy="http://user:secret@127.0.0.1:7890"))
        manager.update(proxy="")
        raw = self.raw()
        self.assertEqual(raw["proxy"], "")
        self.assertNotIn(PROXY_SECRET_FIELD, raw)

    def test_unreadable_secret_is_preserved_for_the_original_user(self):
        ConfigManager(self.paths).save(Settings(proxy="http://user:secret@127.0.0.1:7890"))
        manager = ConfigManager(self.paths)
        with mock.patch.object(storage, "unprotect", side_effect=SessionProtectionError("另一用户")):
            settings = manager.load()
        self.assertEqual(settings.proxy, "http://127.0.0.1:7890", "解密失败时不能把 *** 当密码使用")
        self.assertNotIn("***", settings.proxy)
        manager.save(settings)   # 用户此时保存其它设置
        raw = self.raw()
        self.assertIn(PROXY_SECRET_FIELD, raw, "换用户后无法解密的密文不应被抹掉")
        self.assertEqual(raw["proxy"], "http://127.0.0.1:7890")
        # 回到原用户后仍能读回完整地址
        self.assertEqual(ConfigManager(self.paths).load().proxy, "http://user:secret@127.0.0.1:7890")

    def test_plaintext_left_by_older_version_is_migrated(self):
        self.paths.ensure()
        with open(self.paths.settings_path, "w", encoding="utf-8") as handle:
            json.dump({"proxy": "http://user:secret@127.0.0.1:7890", "font_size": 10}, handle)
        manager = ConfigManager(self.paths)
        self.assertEqual(manager.load().proxy, "http://user:secret@127.0.0.1:7890")
        manager.save(manager.load())
        self.assertNotIn("secret", self.read_text())
        self.assertEqual(ConfigManager(self.paths).load().proxy, "http://user:secret@127.0.0.1:7890")


if __name__ == "__main__":
    unittest.main()
