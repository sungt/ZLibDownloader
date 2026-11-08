# -*- coding: utf-8 -*-
"""GUI 冒烟测试：真实 Tk 窗口 + 空账户上下文（不联网）。无显示环境自动跳过。"""

from __future__ import annotations

import tempfile
import gc
import time
import unittest
from unittest import mock

from zlib_dl.context import AppContext
from zlib_dl.gui.accounts_view import parse_cookie_input
from zlib_dl.models import Settings, SearchPage
from zlib_dl.storage import AppPaths

try:
    import tkinter as tk

    _probe = tk.Tk()
    _probe.withdraw()
    _probe.destroy()
    HAVE_TK = True
except Exception:
    HAVE_TK = False


@unittest.skipUnless(HAVE_TK, "需要 tkinter 与图形显示环境")
class GuiSmokeTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.paths = AppPaths(root=self._tmp.name).ensure()
        settings = Settings(auto_detect_domain=False, refresh_quota_on_start=False,
                            cache_enabled=False, download_dir=self._tmp.name, selection_click_mode='row', show_batch_plan=False)
        self.ctx = AppContext(paths=self.paths, settings=settings, enable_logging=False)
        # 新书现已支持匿名浏览；GUI 测试在创建窗口前阻断真实请求。
        self.enterContext(mock.patch.object(self.ctx.newbooks, "fetch_today", return_value=SearchPage()))
        # 托盘用假后端：测试不在真实托盘留下图标或气泡
        from zlib_dl.gui import app as gui_app
        from tests.zlib.fake_tray import FakeTray
        self.enterContext(mock.patch.object(gui_app, "TrayIcon", FakeTray))
        self.root = tk.Tk()
        self.root.withdraw()
        from zlib_dl.gui.app import ZLibraryApp

        self.app = ZLibraryApp(self.root, self.ctx)

    def tearDown(self):
        try:
            self.app._force_exit = True   # 关闭按钮默认收进托盘，测试结束必须真正退出
            self.app._on_close()
        except Exception:
            pass
        try:
            self.ctx.close()
        except Exception:
            pass
        self._tmp.cleanup()
        self.app = None
        self.ctx = None
        self.root = None
        # GUI 测试对象应由主线程释放，不能留到随后下载 worker 的垃圾回收中。
        gc.collect()

    def _pump(self, seconds: float = 0.2) -> None:
        end = time.time() + seconds
        while time.time() < end:
            self.root.update()
            time.sleep(0.01)

    def _wait_rows(self, table, count: int, timeout: float = 5.0) -> None:
        end = time.time() + timeout
        while time.time() < end:
            self.root.update()
            time.sleep(0.02)
            if len(table.tree.get_children()) == count:
                return
        self.assertEqual(len(table.tree.get_children()), count)

    def _wait_until(self, predicate, timeout: float = 5.0) -> bool:
        """轮询等待条件成立（异步刷新后不要用固定 sleep，机器忙时会偶发失败）。"""
        end = time.time() + timeout
        while time.time() < end:
            self.root.update()
            time.sleep(0.02)
            try:
                if predicate():
                    return True
            except Exception:  # noqa: BLE001 - 控件尚未就绪时继续等待
                continue
        return False

    def _wait_history(self, count: int = None, timeout: float = 5.0) -> None:
        """等待下载历史异步加载完成（refresh_history 把查库放到后台线程）。"""
        table = self.app.history_table
        if count is None:
            # 先等出现任意行或确认请求已结束
            self._wait_until(lambda: table.tree.get_children() or not self.app._history_request)
            return
        if not self._wait_until(lambda: len(table.tree.get_children()) == count, timeout):
            self.assertEqual(len(table.tree.get_children()), count)

    def test_all_pages_can_show(self):
        for page in ("home", "search", "newbooks", "queue", "history", "library", "notices", "accounts", "settings", "vision", "network", "logs", "about"):
            self.app.show_page(page)
            self._pump(0.05)
        self.assertIn("accounts", self.app.status_vars)
        self.assertTrue(self.app.status_vars["domain"].get().startswith("当前 API 域名"))

    def test_network_page_snapshot_and_probe(self):
        from unittest import mock

        from zlib_dl.domains import DomainProbe, LayerResult, SearchProbe

        self.app.show_page("network")
        self._pump(0.1)
        self.assertGreaterEqual(len(self.app.network_summary_table.tree.get_children()), 5)
        probe = DomainProbe(
            domain="https://zlib.bz",
            layers=[LayerResult("L1", "网络与代理", True, "ok", "", 10),
                    LayerResult("L2", "TLS 安全连接", True, "ok", "", 20),
                    LayerResult("L3", "网站可达性", True, "ok", "HTTP 200", 25)],
            search=SearchProbe(domain="https://zlib.bz", ok=True, kind="ok", detail="搜索正常"),
            checked_at=time.time())
        with mock.patch.object(self.ctx.domain_manager, "probe_all", return_value=[probe]):
            self.app.probe_all_domains()
            self.assertTrue(self._wait_until(lambda: not self.app._probe_running))
        rows = self.app.network_domain_table.tree.get_children()
        self.assertEqual(len(rows), 1)
        values = self.app.network_domain_table.tree.item(rows[0], "values")
        self.assertEqual(values[0], "https://zlib.bz")
        self.assertIn("搜索正常", values[4])
        self.assertIn("搜索可用 1 / 1", self.app.network_status.get())

    def test_network_page_proxy_detection_offline(self):
        from unittest import mock

        from zlib_dl.proxy_tools import ProxyCandidate

        self.app.show_page("network")
        self._pump(0.05)
        candidate = ProxyCandidate(url="http://127.0.0.1:10809", source="scan", detail="测试候选")
        with mock.patch("zlib_dl.gui.network_view.detect_proxy_candidates", return_value=[candidate]) as detect:
            self.app.detect_local_proxies()
            self.assertTrue(self._wait_until(
                lambda: len(self.app.network_proxy_table.tree.get_children()) == 1))
        self.assertTrue(detect.called)
        self.assertIn("候选代理", self.app.network_proxy_hint.get())

    def test_queue_table_starts_empty_and_cookie_parse(self):
        self.app.show_page("queue")
        self._pump(0.1)
        self.assertEqual(len(self.app.queue_table.tree.get_children()), 0)
        parsed = parse_cookie_input("remix_userid=123; remix_userkey=ABC")
        self.assertEqual(parsed, {"remix_userid": "123", "remix_userkey": "ABC"})
        parsed = parse_cookie_input("remix_userid=1\nremix_userkey=K\n")
        self.assertEqual(parsed["remix_userkey"], "K")

    def test_log_event_appends(self):
        self.app._evt_log({"level": "INFO", "text": "[00:00:00] INFO 测试日志\n"})
        self.app.show_page("logs")
        self._pump(0.05)
        content = self.app.log_text.get("1.0", "end-1c")
        self.assertIn("测试日志", content)
        self.app.clear_logs()
        self.assertEqual(self.app.log_text.get("1.0", "end-1c"), "")

    def test_add_task_row_render(self):
        from zlib_dl.models import Book

        book = Book(id="1", hash="aa", title="测试书", author="作者", extension="epub")
        task = self.ctx.downloads.prepare_task(book, source="search")
        self.ctx.downloads.queue.add(task)
        self.app.show_page("queue")
        self._wait_rows(self.app.queue_table, 1)
        self.ctx.downloads.remove(task.id)
        self._wait_rows(self.app.queue_table, 0)

    def test_search_headings_and_dropdown_sort_without_losing_selection(self):
        from zlib_dl.models import Book, SearchPage
        books = [Book(id="2", hash="aa", title="B", extension="PDF", filesize=900 * 1024),
                 Book(id="10", hash="bb", title="A", extension="epub", filesize=1024 * 1024),
                 Book(id="30", hash="cc", title="C", extension="EPUB", filesize=20 * 1024)]
        self.app._show_search_results(SearchPage(books=books))
        tree = self.app.search_table.tree
        tree.selection_set("s-2-aa")
        tree.focus("s-2-aa")
        # 直接执行真实表头绑定的 Tk command，验证实际用户入口。
        self.root.tk.call(tree.heading("size", "command"))
        self.assertEqual(tree.get_children(), ("s-10-bb", "s-2-aa", "s-30-cc"))
        self.assertEqual(tree.heading("size", "text"), "大小 ↓")
        self.root.tk.call(tree.heading("size", "command"))
        self.assertEqual(tree.get_children(), ("s-30-cc", "s-2-aa", "s-10-bb"))
        self.assertEqual(tree.heading("size", "text"), "大小 ↑")
        self.app.search_sort_combo.set("格式")
        self.app.search_sort_combo.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(tree.get_children(), ("s-10-bb", "s-30-cc", "s-2-aa"))
        self.assertEqual(tree.heading("extension", "text"), "格式 ↑")
        self.app.search_sort_direction_button.invoke()
        self.assertEqual(tree.get_children(), ("s-2-aa", "s-10-bb", "s-30-cc"))
        self.assertEqual(tree.heading("extension", "text"), "格式 ↓")
        self.assertEqual(tree.selection(), ("s-2-aa",))
        self.assertEqual(tree.focus(), "s-2-aa")
        self.app.search_sort_combo.set("默认")
        self.app.search_sort_combo.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(tree.get_children(), ("s-2-aa", "s-10-bb", "s-30-cc"))
        self.assertEqual(tree.heading("extension", "text"), "格式")
        self.assertIn("disabled", self.app.search_sort_direction_button.state())
        self.assertEqual([b.id for b in books], ["2", "10", "30"])

    def test_search_sort_survives_new_page_and_restores_page_order(self):
        from zlib_dl.models import Book, SearchPage
        self.root.tk.call(self.app.search_table.tree.heading("size", "command"))
        books = [Book(id="1", hash="aa", filesize=20), Book(id="2", hash="bb", filesize=100)]
        self.app._show_search_results(SearchPage(books=books, page=2))
        self.assertEqual(self.app.search_table.tree.get_children(), ("s-2-bb", "s-1-aa"))
        self.assertEqual(self.app._search_page, 2)
        self.app.search_sort_combo.set("默认")
        self.app.search_sort_combo.event_generate("<<ComboboxSelected>>")
        self.root.update()
        self.assertEqual(self.app.search_table.tree.get_children(), ("s-1-aa", "s-2-bb"))


if __name__ == "__main__":
    unittest.main()
