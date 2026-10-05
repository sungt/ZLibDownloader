# -*- coding: utf-8 -*-
"""Cookie 存放位置、迁移、离线状态与联网登录检查。"""
import io
import logging
import os
import time

import weread_dl.cookies as CK
import weread_dl.storage as ST
from weread_dl.cli import config_from_argv
from weread_dl.downloader import download_book
from weread_dl.logs import log
from tests.fakes import FakeClient, FakeServer, TempEnvTestCase

SECRET_SKEY = "SkEy1234"
SECRET_RT = "RefreshTokenValue0123456789"


def write_cookie(path, skey_exp, rt_exp, vid="12345880", name=""):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    rows = [("wr_vid", vid, int(time.time()) + 86400 * 300), ("wr_skey", SECRET_SKEY, skey_exp),
            ("wr_rt", SECRET_RT, rt_exp), ("wr_name", name, 0)]
    with open(path, "w") as fp:
        fp.write("# Netscape HTTP Cookie File\n")
        for k, v, exp in rows:
            fp.write("\t".join([".weread.qq.com", "TRUE", "/", "FALSE", str(exp) if exp else "", k, v]) + "\n")


class CookieTest(TempEnvTestCase):
    def setUp(self):
        super().setUp()
        self.prog = os.path.join(self.tmp, "program")
        os.makedirs(self.prog)
        self.patch(ST, "_program_dir", lambda: self.prog)
        self.patch(CK, "HERE", self.prog)

    def test_user_path_is_in_config_dir(self):
        self.assertEqual(os.path.dirname(CK.user_cookie_path()), os.path.dirname(ST._settings_file_path()))

    def test_inspect_expired_skey_but_renewable(self):
        p = os.path.join(self.tmp, "c.txt")
        write_cookie(p, int(time.time()) - 3600, int(time.time()) + 86400 * 300, name="%E8%AF%BB%E8%80%85")
        st = CK.inspect_cookie_file(p)
        s = st.summary()
        self.assertIn("账号尾号 880", s)
        self.assertIn("读者", s)
        self.assertIn("登录令牌已过期", s)
        self.assertIn("可自动续期", s)
        for secret in (SECRET_SKEY, SECRET_RT, "12345880"):
            self.assertNotIn(secret, s, "状态行不能泄露 Cookie 值")

    def test_inspect_missing_and_unrenewable(self):
        self.assertIn("未找到", CK.inspect_cookie_file(os.path.join(self.tmp, "none.txt")).summary())
        p = os.path.join(self.tmp, "c.txt")
        write_cookie(p, int(time.time()) - 10, int(time.time()) - 10)
        self.assertIn("需重新导出", CK.inspect_cookie_file(p).summary())

    def test_migrate_from_program_folder(self):
        old = os.path.join(self.prog, CK.COOKIE_FILENAME)
        write_cookie(old, 0, 0)
        new, note = CK.migrate_cookie_file(old)
        self.assertEqual(new, CK.user_cookie_path())
        self.assertTrue(os.path.isfile(new))
        self.assertFalse(os.path.exists(old), "程序文件夹里的旧文件应被移走")
        self.assertIn("用户目录", note)

    def test_migrate_keeps_newer_user_copy_and_filename(self):
        dest = CK.user_cookie_path()
        write_cookie(dest, 0, 0, vid="11111111")
        old = os.path.join(self.prog, CK.COOKIE_FILENAME)
        write_cookie(old, 0, 0, vid="22222222")
        os.utime(old, (time.time() - 1000, time.time() - 1000))
        CK.migrate_cookie_file(old)
        self.assertEqual(CK.inspect_cookie_file(dest).vid_tail, "111")
        other = os.path.join(self.prog, "账号2.txt")
        write_cookie(other, 0, 0)
        new, _ = CK.migrate_cookie_file(other)
        self.assertEqual(os.path.basename(new), "账号2.txt")

    def test_no_migration_outside_program_folder(self):
        p = os.path.join(self.tmp, "elsewhere.txt")
        write_cookie(p, 0, 0)
        self.assertEqual(CK.migrate_cookie_file(p), (p, ""))

    def test_default_path_prefers_user_dir_then_legacy(self):
        legacy = os.path.join(self.prog, CK.COOKIE_FILENAME)
        write_cookie(legacy, 0, 0)
        self.assertEqual(CK.default_cookie_path(), legacy)
        write_cookie(CK.user_cookie_path(), 0, 0)
        self.assertEqual(CK.default_cookie_path(), CK.user_cookie_path())
        self.assertEqual(config_from_argv(["695233"]).cookie_file, CK.user_cookie_path())

    def test_windows_case_insensitive_paths(self):
        """模拟 Windows：normcase 会把路径转成小写，但返回给界面的路径必须保留原大小写。"""
        prog = os.path.join(self.tmp, "Program Files", "WeReadDownloader")   # 含大写字母
        os.makedirs(prog)
        self.patch(ST, "_program_dir", lambda: prog)
        self.patch(CK, "HERE", prog)
        self.patch(os.path, "normcase", lambda p: p.lower())
        legacy = os.path.join(prog, CK.COOKIE_FILENAME)
        write_cookie(legacy, 0, 0)
        self.assertEqual(CK.default_cookie_path(), legacy)
        self.assertTrue(CK.is_in_program_folder(legacy.upper() if os.name == "nt" else legacy))
        new, note = CK.migrate_cookie_file(legacy)
        self.assertEqual(new, CK.user_cookie_path())
        self.assertTrue(note)

    def test_online_check(self):
        srv = FakeServer()
        FakeClient.server = srv
        self.assertTrue(CK.check_login_online("", client=FakeClient()).logged_in)
        srv.logged_in = False
        res = CK.check_login_online("", client=FakeClient())
        self.assertFalse(res.logged_in)
        self.assertIn("errCode=-2012", res.detail)
        srv.renew_logs_in = True
        self.assertTrue(CK.check_login_online("", client=FakeClient()).logged_in)

    def test_logged_in_even_when_page_user_field_empty(self):
        """回归：用户 Cookie 有效、续期成功，但页面 user 字段为空——旧版误判为“游客”。"""
        srv = FakeServer()
        FakeClient.server = srv
        res = CK.check_login_online("", client=FakeClient())
        self.assertIs(res.logged_in, True)
        self.assertNotIn("游客", res.detail)

    def test_unknown_errcode_is_not_reported_as_guest(self):
        class OddClient(FakeClient):
            def request(self, url, **kw):
                return b'{"errCode": -9999, "errMsg": "other"}'
        FakeClient.server = FakeServer()
        res = CK.api_login_state(OddClient())
        self.assertIsNone(res.logged_in)
        self.assertIn("无法确认", res.detail)

    def test_downloader_logs_cookie_status(self):
        self.install_server(FakeServer())
        write_cookie(self.cookie, int(time.time()) - 60, int(time.time()) + 86400)
        buf = io.StringIO()
        h = logging.StreamHandler(buf)
        log.addHandler(h)
        try:
            download_book(self.config())
        finally:
            log.removeHandler(h)
        self.assertIn("[cookie] 账号尾号 880", buf.getvalue())
        self.assertNotIn(SECRET_SKEY, buf.getvalue())
