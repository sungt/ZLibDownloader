# -*- coding: utf-8 -*-
"""基础设施：限速器、搜索缓存、持久化队列、命令行、模块边界。"""
import ast
import io
import os
import pathlib
import threading
import time
import unittest
from contextlib import redirect_stdout

from weread_dl import netutil
from weread_dl.cache import SearchCache
from tests.fakes import FakeServer, TempEnvTestCase

PKG = pathlib.Path(__file__).resolve().parent.parent / "weread_dl"


class RateLimiterTest(unittest.TestCase):
    def test_spacing_across_threads(self):
        lim = netutil.RateLimiter(0.05)
        stamps = []
        lock = threading.Lock()

        def hit():
            lim.wait()
            with lock:
                stamps.append(time.monotonic())
        threads = [threading.Thread(target=hit) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stamps.sort()
        gaps = [b - a for a, b in zip(stamps, stamps[1:])]
        self.assertTrue(all(g >= 0.04 for g in gaps), gaps)

    def test_host_mapping(self):
        self.assertIs(netutil.limiter_for("https://weread.qq.com/web/x"), netutil.limiter_for("https://i.weread.qq.com/api"))
        self.assertIsNotNone(netutil.limiter_for("https://book.douban.com/series/1"))
        self.assertIsNone(netutil.limiter_for("https://example.com/"))


class SearchCacheTest(TempEnvTestCase):
    def test_get_put_ttl_and_limit(self):
        c = SearchCache(os.path.join(self.tmp, "c.sqlite3"), ttl=60)
        self.assertIsNone(c.get("秋园", 8))
        c.put("秋园", 14, [{"book_id": str(i)} for i in range(14)])
        self.assertEqual(len(c.get("秋园", 8)), 8)
        self.assertIsNone(c.get("秋园", 24), "当时只取了 14 条，要 24 条时不能用缓存")
        c.put("空", 8, [])
        self.assertIsNone(c.get("空", 8), "空结果不缓存")
        c.ttl = 0
        self.assertIsNone(c.get("秋园", 8))

    def test_search_uses_cache(self):
        import weread_dl.sources.search as S
        calls = []
        self.patch(S, "_weread_search_candidates_online",
                   lambda client, kw, limit=8: (calls.append(kw) or [{"book_id": "1", "title": kw}]))
        S._weread_search_candidates(None, "围城", 14)
        S._weread_search_candidates(None, "围城", 14)
        self.assertEqual(calls, ["围城"])


class QueueStoreTest(TempEnvTestCase):
    def test_persist_dedupe_and_recover_running(self):
        from weread_dl.storage import PersistentDownloadQueue
        path = os.path.join(self.tmp, "q.json")
        q = PersistentDownloadQueue(path)
        q.add("695233", title="书")
        q.add("https://weread.qq.com/web/reader/ce032b305a9bc1ce0b0dd2a")  # 同一本
        self.assertEqual(q.counts()["total"], 1)
        q.mark("695233", "running")
        q2 = PersistentDownloadQueue(path)
        self.assertEqual(q2.get("695233")["status"], "queued", "异常退出后 running 应恢复为待下载")

    def test_epub_path_persisted_and_old_rows_compatible(self):
        import json
        from weread_dl.storage import PersistentDownloadQueue
        path = os.path.join(self.tmp, "q.json")
        with open(path, "w", encoding="utf-8") as fp:      # 旧版队列文件：没有 epub_path 字段
            json.dump({"items": [{"book_id": "695233", "status": "completed"}]}, fp)
        q = PersistentDownloadQueue(path)
        self.assertEqual(q.get("695233")["epub_path"], "")
        q.set_epub_path("695233", "/out/书.epub")
        self.assertEqual(PersistentDownloadQueue(path).get("695233")["epub_path"], "/out/书.epub")


class CliTest(TempEnvTestCase):
    def test_argv_to_config(self):
        from weread_dl.cli import config_from_argv
        c = config_from_argv(["695233", "--limit", "3", "--workers", "2", "--fresh", "--out-root", self.out])
        self.assertEqual((c.book, c.limit, c.workers, c.fresh, c.out_root), ("695233", 3, 2, True, self.out))

    def test_run_cli_end_to_end(self):
        from weread_dl.cli import run_cli
        self.install_server(FakeServer())
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = run_cli(["695233", "--cookie-file", self.cookie, "--out-root", self.out,
                            "--sleep", "0", "--chapter-sleep", "0", "--no-renew"])
        self.assertEqual(code, 0)
        out = buf.getvalue()
        self.assertIn("《测试书》", out)
        self.assertIn("✅ 完成", out)

    def test_cli_library_warns_and_skips(self):
        from weread_dl.cli import run_cli
        from weread_dl.library import DownloadedLibrary
        srv = self.install_server(FakeServer())
        args = ["695233", "--cookie-file", self.cookie, "--out-root", self.out,
                "--sleep", "0", "--chapter-sleep", "0", "--no-renew"]
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_cli(args), 0)
        self.assertEqual(DownloadedLibrary().get("695233")["count"], 1)
        buf = io.StringIO()
        calls = srv.calls.get("e_0", 0)
        with redirect_stdout(buf):
            self.assertEqual(run_cli(args + ["--skip-downloaded"]), 0)
        self.assertIn("此前已经下载过", buf.getvalue())
        self.assertEqual(srv.calls.get("e_0", 0), calls)          # 跳过：没有再请求正文
        with redirect_stdout(io.StringIO()):
            self.assertEqual(run_cli(args), 0)                     # 默认只提示，照常下载
        self.assertEqual(DownloadedLibrary().get("695233")["count"], 2)

    def test_run_cli_fatal_error_exit_1(self):
        from weread_dl.cli import run_cli
        srv = FakeServer(); srv.missing_psvts = "always"
        self.install_server(srv)
        with redirect_stdout(io.StringIO()):
            import contextlib
            with contextlib.redirect_stderr(io.StringIO()) as err:
                code = run_cli(["695233", "--cookie-file", self.cookie, "--out-root", self.out, "--no-renew"])
        self.assertEqual(code, 1)
        self.assertIn("登录", err.getvalue())


class ArchitectureTest(unittest.TestCase):
    """模块边界：内核不依赖 GUI，不直接 print（日志一律走 logging）。"""

    def core_files(self):
        for p in PKG.rglob("*.py"):
            if "gui" in p.parts or p.name == "cli.py":
                continue
            yield p

    def test_core_does_not_import_tkinter_or_gui(self):
        for p in self.core_files():
            tree = ast.parse(p.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    mod = getattr(node, "module", None) or ""
                    names = [a.name for a in node.names]
                    self.assertFalse(mod.startswith("tkinter") or any(n.startswith("tkinter") for n in names), p)
                    self.assertNotIn("gui", mod.split("."), p)

    def test_core_has_no_print(self):
        for p in self.core_files():
            tree = ast.parse(p.read_text(encoding="utf-8"))
            calls = [n.lineno for n in ast.walk(tree)
                     if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "print"]
            self.assertEqual(calls, [], "%s 中仍有 print（行 %s）" % (p.name, calls))


if __name__ == "__main__":
    unittest.main()


class StorageRobustnessTest(unittest.TestCase):
    """v4.19.1：本地 JSON 损坏时不再静默清空。"""

    def setUp(self):
        import tempfile
        self.dir = tempfile.mkdtemp()
        from weread_dl import storage
        storage.pop_storage_notes()

    def tearDown(self):
        import shutil
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_corrupt_queue_recovered_from_backup(self):
        import os
        from weread_dl.storage import PersistentDownloadQueue, pop_storage_notes
        path = os.path.join(self.dir, "download_queue.json")
        q = PersistentDownloadQueue(path)
        for bid in ("101", "102"):
            q.add(bid, title="书%s" % bid, source="t")      # 第二次保存时第一次的内容轮换成 .bak
        q.add("103", title="书103", source="t")
        with open(path, "r+", encoding="utf-8") as fp:      # 模拟断电写坏
            fp.truncate(40)
        q2 = PersistentDownloadQueue(path)
        self.assertEqual([r["book_id"] for r in q2.items], ["101", "102"])
        notes = pop_storage_notes()
        self.assertTrue(notes and "备份恢复" in notes[0], notes)
        self.assertTrue([f for f in os.listdir(self.dir) if ".corrupt-" in f])

    def test_corrupt_without_backup_keeps_bad_file_and_reports(self):
        import os
        from weread_dl.storage import DownloadHistory, pop_storage_notes
        path = os.path.join(self.dir, "download_history.json")
        with open(path, "w", encoding="utf-8") as fp:
            fp.write('{"items": [{"book_id"')
        h = DownloadHistory(path)
        self.assertEqual(h.items, [])
        self.assertIn("没有可用备份", pop_storage_notes()[0])
        self.assertTrue([f for f in os.listdir(self.dir) if ".corrupt-" in f])

    def test_atomic_write_leaves_no_temp_files(self):
        import os
        from weread_dl.storage import atomic_write_json, load_json_file
        path = os.path.join(self.dir, "x.json")
        for i in range(3):
            atomic_write_json(path, {"n": i})
        self.assertEqual(load_json_file(path, "x"), {"n": 2})
        self.assertEqual(sorted(os.listdir(self.dir)), ["x.json", "x.json.bak"])

    def test_fresh_option_not_persisted(self):
        import re
        import os
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "weread_dl", "gui", "app.py"), encoding="utf-8") as fp:
            src = fp.read()
        self.assertNotIn('"fresh": bool(self.fresh_var.get())', src)
        self.assertTrue(re.search(r"self\.fresh_var = tk\.BooleanVar\(value=False\)", src))



class PauseAckTest(unittest.TestCase):
    def test_pause_acknowledged_while_blocked(self):
        import threading
        import time
        from weread_dl.control import JobControl, check_cancel, pause_acknowledged
        cancel, pause, skip = threading.Event(), threading.Event(), threading.Event()
        pause.set()
        ctl = JobControl(cancel, pause, skip)

        def work():
            with ctl.bound():
                check_cancel()
        t = threading.Thread(target=work)
        t.start()
        deadline = time.time() + 3
        while not pause_acknowledged() and time.time() < deadline:
            time.sleep(0.02)
        self.assertTrue(pause_acknowledged())
        pause.clear()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertFalse(pause_acknowledged())
