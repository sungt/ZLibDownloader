# -*- coding: utf-8 -*-
"""download_book 端到端（假服务端）：事件、断点续传、停止/跳过、并发、失败不打包。"""
import os
import threading
import unittest
import zipfile

from weread_dl.control import JobControl, SkipCurrentBook
from weread_dl.downloader import download_book
from weread_dl.epub import validate_epub
from weread_dl.errors import AuthError, ParseError
from weread_dl.events import CH_CACHED, CH_DONE, CH_FAILED, CH_START, BookMeta, ChapterEvent, EpubBuilt, RecordingReporter
from tests.fakes import FakeChapter, FakeServer, TempEnvTestCase, default_chapters


def statuses(rec, status):
    return [e.index for e in rec.events if isinstance(e, ChapterEvent) and e.status == status]


class DownloadBookTest(TempEnvTestCase):
    def test_full_book_events_and_epub(self):
        srv = self.install_server(FakeServer())
        rec = RecordingReporter()
        result = download_book(self.config(), rec)
        self.assertEqual(result.code, 0)
        self.assertTrue(os.path.isfile(result.epub_path))
        self.assertEqual(result.problems, [])
        self.assertEqual(validate_epub(result.epub_path), [])
        self.assertEqual(result.downloaded, 5)
        # 事件：先 meta，再每章 start→done，最后 epub
        self.assertIsInstance(rec.events[0], BookMeta)
        self.assertEqual(rec.events[0].title, "测试书")
        self.assertEqual(rec.events[0].chapter_count, 5)
        self.assertEqual(statuses(rec, CH_START), [1, 2, 3, 4, 5])
        self.assertEqual(statuses(rec, CH_DONE), [1, 2, 3, 4, 5])
        self.assertIsInstance(rec.events[-1], EpubBuilt)
        # v4.19：每章都取自己的 CSS（e_2 每章一次）；内容相同只保留一份 style.css
        self.assertEqual(srv.calls.get("e_2"), 5)
        with zipfile.ZipFile(result.epub_path) as z:
            self.assertTrue(z.read("OEBPS/styles/style.css").decode().startswith(srv.css))
            text = z.read("OEBPS/text/chapter-003.xhtml").decode()
        self.assertIn("第3章正文第29段", text)
        # 成功后工作区被清理
        self.assertFalse(os.path.isdir(os.path.join(self.out, ".resume-695233")))

    def test_book_with_pure_image_chapter(self):
        # 回归：纯图片章（如“文前”）以前每次都被判残缺，导致整本永远不打包
        chs = default_chapters(3)
        chs.insert(1, FakeChapter(55, "文前", "".join(
            '<div class="qrbodyPic"><img alt="" src="https://res.weread.qq.com/wrepub/p%d.png"/></div>' % i
            for i in range(3)), words=1))
        self.install_server(FakeServer(chapters=chs))
        result = download_book(self.config())
        self.assertEqual(result.code, 0)
        self.assertEqual(result.problems, [])
        with zipfile.ZipFile(result.epub_path) as z:
            names = z.namelist()
            page = z.read("OEBPS/text/chapter-002.xhtml").decode()
        for i in range(3):
            self.assertIn("OEBPS/images/p%d.png" % i, names)
        self.assertEqual(page.count("<img"), 3)

    def test_book_with_tiny_dedication_chapter(self):
        # 回归：《帝王总统》“致词”目录标 7 字、正文 6 字，以前 4 次重试都判残缺，整本失败（v3.2 却能下）
        chs = default_chapters(3)
        chs.insert(1, FakeChapter(5, "致词", '<h1 title="致词"></h1>\n\n  <p class="content">致亚历山德拉</p>\n',
                                  words=7))
        srv = self.install_server(FakeServer(chapters=chs))
        result = download_book(self.config())
        self.assertEqual(result.code, 0)
        self.assertEqual(result.problems, [])
        self.assertEqual(srv.calls.get("e_0"), 4)  # 每章一次，没有因“疑似残缺”重抓
        with zipfile.ZipFile(result.epub_path) as z:
            self.assertIn("致亚历山德拉", z.read("OEBPS/text/chapter-002.xhtml").decode())

    def test_list_only(self):
        self.install_server(FakeServer())
        result = download_book(self.config(list_only=True))
        self.assertEqual(result.code, 0)
        self.assertEqual(len(result.chapters), 5)
        self.assertFalse(os.path.exists(os.path.join(self.out, "测试书.epub")))

    def test_css_retried_up_to_three_chapters(self):
        # 前两章取不到 CSS，第 3 章起取到；之后每章继续取。没取到的章节用整本书的主样式
        srv = FakeServer(); srv.css_from_call = 3
        self.install_server(srv)
        result = download_book(self.config())
        self.assertEqual(result.code, 0)
        self.assertEqual(srv.calls["e_2"], 5)
        with zipfile.ZipFile(result.epub_path) as z:
            names = z.namelist()
            first = z.read("OEBPS/text/chapter-001.xhtml").decode()
        self.assertNotIn("OEBPS/styles/style-2.css", names)
        self.assertIn('href="../styles/style.css"', first)

    def test_book_without_css(self):
        srv = self.install_server(FakeServer(css=None))
        self.assertEqual(download_book(self.config()).code, 0)
        self.assertEqual(srv.calls["e_2"], 3)

    def test_missing_psvts_once_recovers(self):
        srv = FakeServer(); srv.missing_psvts = "once"
        self.install_server(srv)
        self.assertEqual(download_book(self.config()).code, 0)
        self.assertGreaterEqual(srv.calls.get("renew", 0), 1)

    def test_missing_psvts_always_explains(self):
        srv = FakeServer(); srv.missing_psvts = "always"
        self.install_server(srv)
        with self.assertRaises(AuthError) as cm:
            download_book(self.config())
        self.assertIn("协议可能已变化", str(cm.exception))

    def test_short_response_is_retried(self):
        srv = FakeServer(); srv.short_once_uids = {1002}
        self.install_server(srv)
        result = download_book(self.config())
        self.assertEqual(result.code, 0)
        self.assertGreaterEqual(srv.calls["reader"], 1 + 5 + 1)   # 首页 + 每章 + 重试一次

    def test_failed_chapter_blocks_packing_then_resume(self):
        srv = FakeServer(); srv.fail_uids = {1003}
        self.install_server(srv)
        rec = RecordingReporter()
        result = download_book(self.config(), rec)
        self.assertEqual(result.code, 2)
        self.assertEqual([gi for gi, _t, _e in result.failed_chapters], [3])
        self.assertEqual(statuses(rec, CH_FAILED), [3])
        self.assertFalse(any(f.endswith(".epub") for f in os.listdir(self.out)))
        # 修复后重跑：其余 4 章命中断点，只下第 3 章
        srv.fail_uids = set()
        rec2 = RecordingReporter()
        result2 = download_book(self.config(), rec2)
        self.assertEqual(result2.code, 0)
        self.assertEqual(sorted(statuses(rec2, CH_CACHED)), [1, 2, 4, 5])
        self.assertEqual(statuses(rec2, CH_DONE), [3])

    def test_bad_book_ref(self):
        self.install_server(FakeServer())
        with self.assertRaises(ParseError):
            download_book(self.config(book="不是书"))

    def test_skip_and_limit_pack_subset(self):
        self.install_server(FakeServer())
        result = download_book(self.config(skip=1, limit=2))
        self.assertEqual(result.code, 0)
        with zipfile.ZipFile(result.epub_path) as z:
            names = [n for n in z.namelist() if n.startswith("OEBPS/text/")]
            first = z.read("OEBPS/text/chapter-001.xhtml").decode()
        self.assertEqual(len(names), 2)
        self.assertIn("第2章正文", first)


class ControlTest(TempEnvTestCase):
    def _stop_after(self, n_done, event):
        class Rec(RecordingReporter):
            def chapter(self_inner, ev):
                super().chapter(ev)
                if len([e for e in self_inner.events if isinstance(e, ChapterEvent) and e.status == CH_DONE]) >= n_done:
                    event.set()
        return Rec()

    def test_stop_keeps_workspace_and_resumes(self):
        self.install_server(FakeServer())
        cancel = threading.Event()
        with self.assertRaises(KeyboardInterrupt):
            download_book(self.config(), self._stop_after(2, cancel), JobControl(cancel_event=cancel))
        ws = os.path.join(self.out, ".resume-695233", "text")
        self.assertEqual(len(os.listdir(ws)), 2)
        rec = RecordingReporter()
        self.assertEqual(download_book(self.config(), rec).code, 0)
        self.assertEqual(sorted(statuses(rec, CH_CACHED)), [1, 2])

    def test_skip_current_book(self):
        self.install_server(FakeServer())
        skip = threading.Event()
        with self.assertRaises(SkipCurrentBook):
            download_book(self.config(), self._stop_after(1, skip), JobControl(skip_event=skip))
        self.assertFalse(skip.is_set(), "跳过信号应在被处理后清除")

    def test_control_unbound_after_call(self):
        from weread_dl.control import check_cancel
        self.install_server(FakeServer())
        cancel = threading.Event()
        download_book(self.config(), None, JobControl(cancel_event=cancel))
        cancel.set()
        check_cancel()   # 调用结束后本线程不再受该控制影响


class ParallelTest(TempEnvTestCase):
    def test_two_workers_same_result(self):
        chapters = default_chapters(8)
        srv = FakeServer(chapters=chapters); srv.request_delay = 0.02
        self.install_server(srv)
        result = download_book(self.config(workers=2))
        self.assertEqual(result.code, 0)
        self.assertEqual(validate_epub(result.epub_path), [])
        self.assertGreaterEqual(srv.max_concurrency, 2)
        with zipfile.ZipFile(result.epub_path) as z:
            for i in range(1, 9):
                self.assertIn("第%d章正文" % i, z.read("OEBPS/text/chapter-%03d.xhtml" % i).decode())

    def test_parallel_with_images_and_footnotes(self):
        body = ('<h1>插图章</h1><p>%s<img alt="脚注内容" class="qqreader-footnote" src="../Images/note.png"/></p>'
                '<p><img src="https://res.weread.qq.com/wrepub/pic.png"/></p>' % ("正文" * 200))
        chapters = [FakeChapter(2000 + i, "插图章%d" % i, body.replace("插图章", "插图章%d" % i), words=400) for i in range(1, 5)]
        self.install_server(FakeServer(chapters=chapters))
        result = download_book(self.config(workers=3))
        self.assertEqual(result.code, 0)
        self.assertEqual(result.problems, [])
        with zipfile.ZipFile(result.epub_path) as z:
            names = z.namelist()
            self.assertIn("OEBPS/images/note.png", names)
            self.assertIn("OEBPS/images/pic.png", names)

    def test_parallel_stop(self):
        srv = FakeServer(chapters=default_chapters(10)); srv.request_delay = 0.01
        self.install_server(srv)
        cancel = threading.Event()
        rec = ControlTest._stop_after(None, 3, cancel)
        with self.assertRaises(KeyboardInterrupt):
            download_book(self.config(workers=3), rec, JobControl(cancel_event=cancel))
        leftover = [t.name for t in threading.enumerate() if t.name.startswith("weread-chapter")]
        self.assertEqual(leftover, [], "停止后不应残留章节线程")


if __name__ == "__main__":
    unittest.main()


class CircuitBreakerTest(TempEnvTestCase):
    """v4.19.1：断网/限流/登录失效时整本书尽快停下，而不是每章空转 4 轮重试。"""

    def run_with(self, err):
        srv = FakeServer(chapters=default_chapters(10))
        srv.content_error = err
        self.install_server(srv)
        with self.assertRaises(err) as cm:
            download_book(self.config())
        return srv, str(cm.exception)

    def test_network_down_stops_after_three_chapters(self):
        from weread_dl.errors import NetworkError
        srv, msg = self.run_with(NetworkError)
        self.assertIn("连续 3 章", msg)
        self.assertLessEqual(srv.calls["e_0"], 3 * 4)       # 3 章 × 每章 4 次，之后不再请求
        self.assertTrue(os.path.isdir(os.path.join(self.out, ".resume-695233")))

    def test_rate_limit_stops_immediately(self):
        from weread_dl.errors import RateLimitError
        srv, msg = self.run_with(RateLimitError)
        self.assertEqual(srv.calls["e_0"], 1)
        self.assertIn("限流", msg)

    def test_auth_error_stops_immediately(self):
        from weread_dl.errors import AuthError
        srv, msg = self.run_with(AuthError)
        self.assertEqual(srv.calls["e_0"], 2)          # 续期后重试一次，仍失效就停止整本
        self.assertIn("Cookie", msg)


class NetworkDetailTest(unittest.TestCase):
    """v4.20 网络细节。"""

    def test_json_error_from_content_endpoint(self):
        from weread_dl.errors import ApiError, AuthError
        from weread_dl.reader import _raise_for_json_error
        with self.assertRaises(AuthError):
            _raise_for_json_error("e_0", '{"errCode":-2012,"errMsg":"登录超时"}')
        with self.assertRaises(ApiError):
            _raise_for_json_error("e_0", '{"errCode":-1,"errMsg":"系统繁忙"}')
        _raise_for_json_error("e_0", '{"bookId":"1","chapterUid":2}')      # TXT 书元数据：不是错误
        _raise_for_json_error("e_0", "ABCDEF0123")                           # 正常分片

    def test_txt_preview_detected(self):
        from weread_dl.reader import is_txt_preview
        preview = "第一章\n" + "无权限时服务器返回的试读文字。" * 12 + "..."
        self.assertTrue(is_txt_preview(preview, 3000))
        self.assertFalse(is_txt_preview(preview, 150))               # 本来就是短章
        self.assertFalse(is_txt_preview("正文" * 300 + "...", 3000))   # 内容够长
        self.assertFalse(is_txt_preview("短章结束。", 3000))           # 没有省略号

    def test_retry_after(self):
        from weread_dl.netutil import _retry_delay
        self.assertEqual(_retry_delay(1, "5"), 5.0)
        self.assertEqual(_retry_delay(1, "600"), 120.0)             # 以前超过 120 秒就被忽略
        import email.utils
        import time
        future = email.utils.formatdate(time.time() + 30, usegmt=True)
        self.assertTrue(20 <= _retry_delay(1, future) <= 31)

    def test_login_redirect_is_auth_error(self):
        from weread_dl.client import _check_login_redirect
        from weread_dl.errors import AuthError

        class R:
            def __init__(self, u):
                self.u = u

            def geturl(self):
                return self.u
        with self.assertRaises(AuthError):
            _check_login_redirect("https://weread.qq.com/web/reader/abc", R("https://weread.qq.com/web/login?x=1"))
        with self.assertRaises(AuthError):
            _check_login_redirect("https://weread.qq.com/web/reader/abc", R("https://weread.qq.com/"))
        _check_login_redirect("https://weread.qq.com/web/reader/abc", R("https://weread.qq.com/web/reader/abc"))

    def test_bad_initial_state_is_parse_error(self):
        from weread_dl.errors import ParseError
        from weread_dl.reader import extract_initial_state
        with self.assertRaises(ParseError):
            extract_initial_state("<script>window.__INITIAL_STATE__={bad json};(function(){})</script>")

