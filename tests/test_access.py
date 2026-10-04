# -*- coding: utf-8 -*-
"""无阅读权限（只返回试读片段）的识别、快速失败与原因说明。

背景：付费/会员书在会话无权限时，服务器对 e_0/e_1/e_3 照常返回 200 和合法 MD5，
解码后却只是约 200 字纯文本试读片段。旧版把它当“残缺章”每章重试 4 次，最后只报“可见正文过短”。
"""
import io
import logging
import os
import threading

from weread_dl.downloader import download_book
from weread_dl.errors import PermissionDeniedError
from weread_dl.events import CH_DONE, CH_FAILED, ChapterEvent, RecordingReporter
from weread_dl.logs import log
from weread_dl.reader import is_preview_payload
from tests.fakes import FakeServer, TempEnvTestCase, default_chapters


class PreviewDetectionTest(TempEnvTestCase):
    def test_is_preview_payload(self):
        self.assertTrue(is_preview_payload("第十回\n勤王室马腾举义\n却说李、郭二贼欲弑献帝……..."))
        self.assertFalse(is_preview_payload('<?xml version="1.0"?><html><body><p>正文</p></body></html>'))
        self.assertFalse(is_preview_payload("<p>短</p>"))
        self.assertFalse(is_preview_payload("   "))


class AccessTest(TempEnvTestCase):
    def setUp(self):
        super().setUp()
        self.logbuf = io.StringIO()
        self.handler = logging.StreamHandler(self.logbuf)
        log.addHandler(self.handler)

    def tearDown(self):
        log.removeHandler(self.handler)
        super().tearDown()

    def locked_server(self, **kw):
        srv = FakeServer(chapters=default_chapters(6))
        srv.locked_from = 3                       # 前 2 章免费试读
        srv.book_flags = {"paid": 0, "free": 0, "soldout": 0, "maxFreeChapter": 2, "price": 24}
        for k, v in kw.items():
            setattr(srv, k, v)
        return self.install_server(srv)

    def statuses(self, rec, status):
        return [e.index for e in rec.events if isinstance(e, ChapterEvent) and e.status == status]

    def test_guest_fails_fast_with_cookie_advice(self):
        srv = self.locked_server(logged_in=False)
        rec = RecordingReporter()
        with self.assertRaises(PermissionDeniedError) as cm:
            download_book(self.config(), rec)
        msg = str(cm.exception)
        self.assertIn("未登录", msg)
        self.assertIn("重新导出 Cookie", msg)
        self.assertIn("第 3 章起共 4 章", msg)
        # 只对第一个上锁章节请求两次（原始 + 续期后重试），其余上锁章节不再请求
        self.assertEqual(srv.calls["e_0"], 2 + 2)
        self.assertEqual(self.statuses(rec, CH_DONE), [1, 2])
        self.assertEqual(self.statuses(rec, CH_FAILED), [3, 4, 5, 6])
        # 免费章节已保存，可断点续传
        self.assertEqual(len(os.listdir(os.path.join(self.out, ".resume-695233", "text"))), 2)
        self.assertIn("登录状态：未登录", self.logbuf.getvalue())
        self.assertIn("errCode=-2012", self.logbuf.getvalue())

    def test_logged_in_without_permission(self):
        self.locked_server(member=False)
        with self.assertRaises(PermissionDeniedError) as cm:
            download_book(self.config())
        self.assertIn("没有这本书的阅读权限", str(cm.exception))
        self.assertIn("可免费试读前 2 章", self.logbuf.getvalue())

    def test_soldout_book(self):
        srv = self.locked_server(member=False)
        srv.book_flags["soldout"] = 1
        with self.assertRaises(PermissionDeniedError) as cm:
            download_book(self.config())
        self.assertIn("已下架", str(cm.exception))

    def test_renewal_restores_login_and_succeeds(self):
        srv = self.locked_server(logged_in=False, renew_logs_in=True)
        result = download_book(self.config(no_renew=True))   # 开头不续期 → 以游客身份开始
        self.assertEqual(result.code, 0)
        self.assertEqual(result.locked_chapters, [])
        self.assertTrue(os.path.isfile(result.epub_path))
        self.assertGreaterEqual(srv.calls["renew"], 1)

    def test_resume_after_permission_fixed(self):
        srv = self.locked_server(member=False)
        with self.assertRaises(PermissionDeniedError):
            download_book(self.config())
        srv.member = True                          # 例如开通了会员卡
        rec = RecordingReporter()
        result = download_book(self.config(), rec)
        self.assertEqual(result.code, 0)
        self.assertEqual(sorted(e.index for e in rec.events
                                if isinstance(e, ChapterEvent) and e.status == "cached"), [1, 2])

    def test_parallel_locked(self):
        srv = self.locked_server(member=False)
        srv.request_delay = 0.01
        with self.assertRaises(PermissionDeniedError):
            download_book(self.config(workers=3))
        self.assertEqual([t.name for t in threading.enumerate() if t.name.startswith("weread-chapter")], [])
        self.assertLessEqual(srv.calls["e_0"], 2 + 4, "上锁后不应继续大量请求")

    def test_free_book_as_guest_still_works(self):
        srv = FakeServer()
        srv.logged_in = False
        self.install_server(srv)
        self.assertEqual(download_book(self.config()).code, 0)
