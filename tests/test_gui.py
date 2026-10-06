# -*- coding: utf-8 -*-
"""GUI 集成测试：真实窗口 + 假服务端跑完整批量下载。无 Tk/无显示环境时自动跳过。"""
import os
import time
import unittest

from tests.fakes import FakeClient, FakeServer, TempEnvTestCase

try:
    import tkinter as tk
    from tkinter import messagebox
    _root_probe = tk.Tk()
    _root_probe.destroy()
    HAVE_TK = True
except Exception:   # 没有 tkinter 或没有显示器
    HAVE_TK = False


@unittest.skipUnless(HAVE_TK, "需要 tkinter 与图形显示环境")
class GuiTest(TempEnvTestCase):
    def setUp(self):
        super().setUp()
        self.dialogs = []
        for name in ("showinfo", "showwarning", "showerror"):
            self.patch(messagebox, name, lambda *a, _n=name, **k: self.dialogs.append((_n, a)))
        self.patch(messagebox, "askyesno", lambda *a, **k: True)
        self.srv = self.install_server(FakeServer())
        import weread_dl.gui.queue_view as QV
        import weread_dl.client as CL
        self.patch(QV, "WeReadClient", FakeClient)
        self.patch(CL, "WeReadClient", FakeClient)        # 启动时的联网登录检查
        from weread_dl.gui.app import WeReadDownloaderApp
        self.root = tk.Tk()
        self.app = WeReadDownloaderApp(self.root)
        self.app.cookie_var.set(self.cookie)
        self.app.out_var.set(self.out)
        self.app.sleep_var.set("0")
        self.app.chapter_sleep_var.set("0")
        self.app.no_renew_var.set(True)
        # 重复下载提示是模态对话框；默认测试里自动选“仍然下载”，专门的测试再用真实对话框
        self.app._ask_download_again = lambda hits, total, source="": "all"

    def tearDown(self):
        try:
            from weread_dl.logs import log
            log.removeHandler(self.app._log_handler)
            for after_id in self.root.tk.call("after", "info"):
                self.root.after_cancel(after_id)
            self.root.destroy()
        except Exception:
            pass
        super().tearDown()

    def pump_until(self, cond, timeout=30.0):
        end = time.time() + timeout
        while time.time() < end:
            self.root.update()
            if cond():
                for _ in range(5):
                    self.root.update(); time.sleep(0.02)
                return True
            time.sleep(0.02)
        self.fail("等待超时")

    def worker_done(self):
        return not (self.app.worker and self.app.worker.is_alive()) and self.app.queue.empty()

    def test_batch_download_through_gui(self):
        # 一本正常 + 一本无效（chapterInfos 中没有该 bookId → 失败），批量不应中断
        self.app._start_batch(["695233", "123"], source="测试批量")
        self.pump_until(self.worker_done)
        t = self.app.download_tasks
        self.assertEqual(t.get("695233")["status"], "completed")
        self.assertEqual(t.get("695233")["title"], "测试书")
        self.assertEqual(t.get("123")["status"], "failed")
        self.assertTrue(os.path.isfile(os.path.join(self.out, "测试书.epub")))
        self.assertTrue(self.app.last_epub.endswith("测试书.epub"))
        rows = self.app.download_detail_rows
        # 第二本书失败前已重置详情面板，因此检查日志与历史
        log_text = self.app.log.get("1.0", "end")
        self.assertIn("《测试书》", log_text)
        self.assertIn("本书失败", log_text)
        self.assertIn("批量统计", self.app.batch_stats_var.get())
        self.assertEqual([d[0] for d in self.dialogs], ["showwarning"])   # 有失败 → 警告汇总
        self.assertIsInstance(rows, dict)

    def test_single_job_progress_and_detail(self):
        self.app._start_single_job("695233", source="测试单本")
        self.pump_until(self.worker_done)
        self.assertEqual(self.app.status_var.get(), "下载完成")
        self.assertEqual(self.app.progress_var.get(), 100)
        statuses = [r["status"] for _, r in sorted(self.app.download_detail_rows.items())]
        self.assertEqual(statuses, ["已完成"] * 5)
        self.assertEqual(self.app.download_tasks.get("695233")["status"], "completed")

    def test_stop_then_resume(self):
        self.srv.request_delay = 0.05
        self.app._start_single_job("695233", source="测试停止")
        self.pump_until(lambda: any(r["status"] == "已完成" for r in self.app.download_detail_rows.values()))
        self.app._stop_job()
        self.pump_until(self.worker_done)
        self.assertEqual(self.app.status_var.get(), "已停止，可断点续传")
        self.assertEqual(self.app.download_tasks.get("695233")["status"], "stopped")
        self.srv.request_delay = 0
        self.app._start_single_job("695233", source="测试续传")
        self.pump_until(self.worker_done)
        statuses = [r["status"] for _, r in sorted(self.app.download_detail_rows.items())]
        self.assertIn("断点跳过", statuses)
        self.assertEqual(self.app.status_var.get(), "下载完成")

    def test_permission_reason_reaches_queue(self):
        self.srv.locked_from = 3
        self.srv.logged_in = False
        self.app._start_batch(["695233"], source="测试无权限")
        self.pump_until(self.worker_done)
        row = self.app.download_tasks.get("695233")
        self.assertEqual(row["status"], "failed")
        self.assertIn("[无阅读权限]", row["last_error"])
        self.assertIn("重新导出 Cookie", row["last_error"])
        self.assertIn("登录状态：未登录", self.app.log.get("1.0", "end"))

    def test_startup_login_check_and_migration(self):
        import weread_dl.cookies as CK
        import weread_dl.storage as ST
        from weread_dl.gui.app import WeReadDownloaderApp
        from tests.test_cookies import write_cookie
        # 启动时自动联网检查 → 状态行显示“已登录”
        self.pump_until(lambda: "已登录" in self.app.cookie_status_var.get(), timeout=10)
        # 设置里的 Cookie 位于程序文件夹 → 新开窗口时迁移到用户目录
        prog = os.path.join(self.tmp, "program")
        self.patch(ST, "_program_dir", lambda: prog)
        self.patch(CK, "HERE", prog)
        old = os.path.join(prog, CK.COOKIE_FILENAME)
        write_cookie(old, 0, 0)
        self.app.cookie_var.set(old)
        self.app._save_settings()
        root2 = tk.Toplevel(self.root)
        try:
            app2 = WeReadDownloaderApp(root2)
            self.assertEqual(app2.cookie_var.get(), CK.user_cookie_path())
            self.assertFalse(os.path.exists(old))
            self.assertIn("移到用户目录", app2.log.get("1.0", "end"))
        finally:
            from weread_dl.logs import log
            log.removeHandler(app2._log_handler)

    # ── 剪贴板自动探测：只处理“开启之后”的复制 ──
    LINK_A = "https://weread.qq.com/web/reader/ce032b305a9bc1ce0b0dd2a"            # 695233
    LINK_B = "https://weread.qq.com/web/reader/73c32c5071c790f073c460a"            # 29855984

    def copy(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()

    def poll(self):
        self.app._scan_clipboard_once()
        self.root.update()

    def queued_ids(self):
        return sorted(r["book_id"] for r in self.app.download_tasks.items)

    def test_clipboard_ignores_content_copied_before_enabling(self):
        self.copy(self.LINK_A)                      # 开启前已在剪贴板
        self.app.clipboard_watch_var.set(True)
        self.app._on_clipboard_watch_toggle()
        self.poll(); self.poll()
        self.assertEqual(self.queued_ids(), [])
        self.copy(self.LINK_B)                      # 开启后复制
        self.poll()
        self.assertEqual(self.queued_ids(), ["29855984"])

    def test_clipboard_accepts_book_detail_link(self):
        self.app.clipboard_watch_var.set(True)
        self.app._on_clipboard_watch_toggle()
        self.copy("https://weread.qq.com/web/bookDetail/e2c320d0813ab96f1g0190a8")
        self.poll()
        self.assertEqual(self.queued_ids(), ["3300124019"])
        # App 分享链接（微信内置浏览器复制）
        self.copy("https://weread.qq.com/book-detail?type=1&senderVid=6656880&v=71032a60813ab91feg018273"
                  "&wtheme=white&wfrom=app&wvid=6656880&scene=bottomSheetShare")
        self.poll()
        self.assertEqual(self.queued_ids(), ["3300111348", "3300124019"])

    def test_clipboard_ignores_content_present_at_startup(self):
        from weread_dl.gui.app import WeReadDownloaderApp
        self.app.clipboard_watch_var.set(True)
        self.app._save_settings()                   # 下次启动时监听已开启
        self.copy(self.LINK_A)                      # 程序启动前已复制
        root2 = tk.Toplevel(self.root)
        app2 = WeReadDownloaderApp(root2)
        try:
            app2._scan_clipboard_once()
            self.root.update()
            self.assertEqual(sorted(r["book_id"] for r in app2.download_tasks.items), [])
        finally:
            from weread_dl.logs import log
            log.removeHandler(app2._log_handler)

    def test_clipboard_windows_sequence_detects_recopy_of_same_link(self):
        import weread_dl.gui.input_view as IV
        seq = [100]
        self.patch(IV, "_clipboard_sequence_number", lambda: seq[0])
        self.copy(self.LINK_A)
        self.app.clipboard_watch_var.set(True)
        self.app._on_clipboard_watch_toggle()       # 基准：序号 100
        self.poll()
        self.assertEqual(self.queued_ids(), [])
        seq[0] = 101                                # 开启后再次复制同一个链接
        self.poll()
        self.assertEqual(self.queued_ids(), ["695233"])

    # ── 下载队列右键菜单（v4.18.4）──
    def menu_labels(self):
        m = self.app.queue_context_menu
        end = m.index("end")
        return [m.entrycget(i, "label") for i in range(end + 1) if m.type(i) != "separator"]

    def select_queue(self, *book_ids):
        tree = self.app.download_queue_tree
        iids = [iid for iid, bid in self.app.download_queue_item_map.items() if bid in book_ids]
        tree.selection_set(iids)
        self.app._queue_menu_anchor = book_ids[0]
        self.app._build_queue_context_menu()

    def test_queue_menu_open_page_and_folder(self):
        import webbrowser
        import weread_dl.gui.queue_view as QV
        from weread_dl.protocol import weread_e
        opened, revealed = [], []
        self.patch(webbrowser, "open", lambda url, new=0: opened.append(url))
        self.patch(QV, "reveal_in_file_manager", lambda p: revealed.append(p))
        self.app._start_single_job("695233", source="测试")
        self.pump_until(self.worker_done)
        epub = os.path.join(self.out, "测试书.epub")
        self.assertEqual(self.app.download_tasks.get("695233")["epub_path"], epub)
        self.select_queue("695233")
        labels = self.menu_labels()
        self.assertIn("打开微信读书网页", labels)
        self.assertIn("打开所在目录（选中 EPUB）", labels)
        self.app._open_selected_queue_weread_pages()
        self.assertEqual(opened, ["https://weread.qq.com/web/bookDetail/" + weread_e("695233")])
        self.app._open_queue_task_folder("695233")
        self.assertEqual(revealed, [epub])

    def test_queue_menu_no_folder_for_unfinished(self):
        self.app._enqueue_download_refs(["695233", "29855984"], source="测试")
        self.app._refresh_download_queue_ui()
        self.select_queue("695233", "29855984")
        labels = self.menu_labels()
        self.assertIn("打开微信读书网页（2 本）", labels)
        self.assertFalse(any("所在目录" in x for x in labels))

    def test_queue_folder_found_for_old_completed_item(self):
        import weread_dl.gui.queue_view as QV
        revealed = []
        self.patch(QV, "reveal_in_file_manager", lambda p: revealed.append(p))
        self.app._start_single_job("695233", source="测试")
        self.pump_until(self.worker_done)
        row = self.app.download_tasks.get("695233")
        row["epub_path"] = ""                          # 模拟旧版完成、没有记录路径
        epub = os.path.join(self.out, "测试书.epub")
        self.assertEqual(self.app._find_task_epub("695233"), epub)   # 按 EPUB 内 bookId 找回
        self.assertEqual(row["epub_path"], epub)
        os.rename(epub, os.path.join(self.out, "改名.epub"))         # 被改名也能找到
        self.assertTrue(self.app._find_task_epub("695233").endswith("改名.epub"))
        os.remove(os.path.join(self.out, "改名.epub"))
        self.app._open_queue_task_folder("695233")                   # 找不到：提示并打开输出目录
        self.assertEqual(revealed, [self.out])
        self.assertIn("showinfo", [d[0] for d in self.dialogs])

    def test_download_detail_width_draggable_and_remembered(self):
        self.root.geometry("1200x800")
        self.root.update()
        app = self.app
        app._toggle_download_detail()                      # 显示详情面板
        self.root.update()
        self.assertIn(str(app.download_detail_frame), app.queue_paned.panes())
        app.queue_paned.sashpos(0, 520)                    # 模拟拖动分隔条
        self.root.update()
        app._remember_download_detail_width()
        self.assertEqual(app.download_detail_width, 520)
        app._toggle_download_detail()                      # 隐藏
        self.root.update()
        self.assertNotIn(str(app.download_detail_frame), app.queue_paned.panes())
        app._toggle_download_detail()                      # 再显示：恢复 520
        for _ in range(5):
            self.root.update()
        self.assertEqual(app.queue_paned.sashpos(0), 520)
        app.queue_paned.sashpos(0, 50)                     # 拖得太窄：弹回最小宽度
        self.root.update()
        app._remember_download_detail_width()
        self.assertEqual(app.download_detail_width, app.DETAIL_MIN_WIDTH)
        from weread_dl.storage import _load_gui_settings
        self.assertEqual(_load_gui_settings()["download_detail_width"], app.DETAIL_MIN_WIDTH)

    # ── 插队（v4.18.6）──
    A, B, C = "695233", "29855984", "30153131"

    def install_multi(self, delay_a=0.03):
        from tests.fakes import FakeServer, MultiBookServer, default_chapters
        sa = FakeServer(book_id=self.A, title="甲书", chapters=default_chapters(8))
        sa.request_delay = delay_a
        sb = FakeServer(book_id=self.B, title="乙书", chapters=default_chapters(3))
        sc = FakeServer(book_id=self.C, title="丙书", chapters=default_chapters(3))
        multi = MultiBookServer(sa, sb, sc)
        FakeClient.server = multi
        return multi, sa

    def chapters_done(self):
        return sum(1 for r in self.app.download_detail_rows.values() if r["status"] == "已完成")

    def test_jump_now_interrupts_and_resumes(self):
        multi, sa = self.install_multi()
        self.app._start_batch([self.A, self.B, self.C], source="测试插队")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 2)
        self.app._queue_jump(self.C, True)
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.A, self.C, self.A, self.B])
        for bid in (self.A, self.B, self.C):
            self.assertEqual(self.app.download_tasks.get(bid)["status"], "completed", bid)
        log = self.app.log.get("1.0", "end")
        self.assertIn("让插队的书先下载", log)
        self.assertIn("checkpoint 命中", log)              # 甲书从断点继续
        self.assertEqual([d[0] for d in self.dialogs], ["showinfo"])   # 全部成功，无失败汇总
        self.assertIn("成功 3", self.app.batch_stats_var.get())

    def test_set_next_does_not_interrupt(self):
        multi, _ = self.install_multi()
        self.app._start_batch([self.A, self.B, self.C], source="测试下一本")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.app._queue_jump(self.C, False)
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.A, self.C, self.B])

    def test_jump_book_added_during_run(self):
        multi, _ = self.install_multi()
        self.app._start_batch([self.A, self.B], source="测试")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.app._enqueue_download_refs([self.C], source="剪贴板探测")   # 运行中新加入
        self.app._queue_jump(self.C, True)
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started[:4], [self.A, self.C, self.A, self.B])
        self.assertEqual(self.app.download_tasks.get(self.C)["status"], "completed")

    def test_start_now_when_idle(self):
        multi, _ = self.install_multi(delay_a=0)
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        self.app._queue_jump(self.C, True)                 # 未在下载：排到队首并开始
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.C, self.A, self.B])
        self.assertEqual(self.app.download_tasks.items[0]["book_id"], self.C)

    def test_queue_menu_running_and_queued_items(self):
        self.install_multi()
        self.app._start_batch([self.A, self.B], source="测试")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.app._refresh_download_queue_ui()
        self.select_queue(self.A)
        self.assertIn("暂停当前下载", self.menu_labels())
        self.app._pause_resume_job()
        self.select_queue(self.A)
        self.assertIn("继续当前下载", self.menu_labels())
        self.app._pause_resume_job()
        self.select_queue(self.B)
        labels = self.menu_labels()
        self.assertIn("插队：立即下载此书（当前书暂停，之后从断点继续）", labels)
        self.assertIn("设为下一本下载", labels)
        self.app._stop_job()
        self.pump_until(self.worker_done, timeout=30)

    def test_jump_while_paused(self):
        multi, _ = self.install_multi()
        self.app._start_batch([self.A, self.B, self.C], source="测试")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.app._pause_resume_job()                        # 先暂停
        self.app._queue_jump(self.C, True)                  # 暂停中插队：应自动放行
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.A, self.C, self.A, self.B])

    # ── 拖动排序 / 队列顺序即下载顺序（v4.18.8）──
    def row_y(self, book_id):
        tree = self.app.download_queue_tree
        iid = [i for i, b in self.app.download_queue_item_map.items() if b == book_id][0]
        tree.see(iid)
        self.root.update()
        x, y, w, h = tree.bbox(iid)
        return y + h // 2

    def drag(self, book_id, to_book_id, below=False, state=0):
        from types import SimpleNamespace as E
        y0 = self.row_y(book_id)
        y1 = self.row_y(to_book_id) + (4 if below else -4)
        self.app._queue_drag_start(E(x=40, y=y0, state=state))
        for y in (y0 + (8 if y1 > y0 else -8), y1):
            self.app._queue_drag_motion(E(x=40, y=y, state=state))
        self.app._queue_drag_end(E(x=40, y=y1, state=state))
        self.root.update()

    def order(self):
        return [str(r["book_id"]) for r in self.app.download_tasks.items]

    def test_drag_reorders_and_persists(self):
        self.root.geometry("1200x800"); self.root.update()
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        self.drag(self.C, self.A)                               # 把丙拖到最上面
        self.assertEqual(self.order(), [self.C, self.A, self.B])
        from weread_dl.storage import PersistentDownloadQueue, _download_queue_path
        self.assertEqual([r["book_id"] for r in PersistentDownloadQueue(_download_queue_path()).items],
                         [self.C, self.A, self.B])
        self.drag(self.C, self.B, below=True)                   # 再拖到最下面
        self.assertEqual(self.order(), [self.A, self.B, self.C])

    def test_drag_with_real_tk_mouse_events(self):
        """用真实 Tk 鼠标事件（含表格自带的点击选中绑定）验证拖动。"""
        self.root.geometry("1200x800")
        self.root.deiconify(); self.root.update()
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        tree = self.app.download_queue_tree
        y0, y1 = self.row_y(self.C), self.row_y(self.A) - 4
        tree.event_generate("<ButtonPress-1>", x=60, y=y0)
        for y in range(y0, y1 - 1, -5):
            tree.event_generate("<B1-Motion>", x=60, y=y, state=0x100)
        tree.event_generate("<ButtonRelease-1>", x=60, y=y1)
        self.root.update()
        self.assertEqual(self.order(), [self.C, self.A, self.B])
        self.assertEqual([self.app.download_queue_item_map[i] for i in tree.selection()], [self.C])

    def test_multi_selection_block_drag_with_real_mouse(self):
        """v4.19.1：多选后按住其中一行拖动，整块一起移动（以前按下时选择被收成一行）。"""
        self.root.geometry("1200x800")
        self.root.deiconify(); self.root.update()
        D = "4"
        self.app._enqueue_download_refs([self.A, self.B, self.C, D], source="测试")
        tree = self.app.download_queue_tree
        iid = {v: k for k, v in self.app.download_queue_item_map.items()}
        tree.selection_set([iid[self.A], iid[self.B]])
        self.root.update()
        y0, y1 = self.row_y(self.A), self.row_y(D) + 4
        tree.event_generate("<ButtonPress-1>", x=60, y=y0)
        for y in range(y0, y1 + 1, 5):
            tree.event_generate("<B1-Motion>", x=60, y=y, state=0x100)
        tree.event_generate("<ButtonRelease-1>", x=60, y=y1)
        self.root.update()
        self.assertEqual(self.order(), [self.C, D, self.A, self.B])

    def test_click_on_multi_selection_without_drag_selects_one(self):
        self.root.geometry("1200x800")
        self.root.deiconify(); self.root.update()
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        tree = self.app.download_queue_tree
        iid = {v: k for k, v in self.app.download_queue_item_map.items()}
        tree.selection_set([iid[self.A], iid[self.B]])
        self.root.update()
        y = self.row_y(self.B)
        tree.event_generate("<ButtonPress-1>", x=60, y=y)
        tree.event_generate("<ButtonRelease-1>", x=60, y=y)
        self.root.update()
        self.assertEqual([self.app.download_queue_item_map[i] for i in tree.selection()], [self.B])
        self.assertEqual(self.order(), [self.A, self.B, self.C])

    def test_remove_confirm_and_undo(self):
        from tkinter import messagebox
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        tree = self.app.download_queue_tree
        iid = {v: k for k, v in self.app.download_queue_item_map.items()}
        answers = [False]
        self.patch(messagebox, "askyesno", lambda *a, **k: answers.pop(0))
        tree.selection_set([iid[self.A], iid[self.C]])
        self.app._exclude_selected_queue_tasks()           # 多项：先确认；这次选“否”
        self.assertEqual(self.order(), [self.A, self.B, self.C])
        answers.append(True)
        self.app._exclude_selected_queue_tasks()
        self.assertEqual(self.order(), [self.B])
        self.app._undo_queue_remove()
        self.assertEqual(self.order(), [self.A, self.B, self.C])   # 回到原来的位置
        # 单项剔除不弹确认，直接用 Delete 键
        iid = {v: k for k, v in self.app.download_queue_item_map.items()}
        tree.selection_set([iid[self.B]])
        self.app._delete_key_remove()
        self.assertEqual(self.order(), [self.A, self.C])

    def test_close_while_downloading_asks_and_waits(self):
        from tkinter import messagebox
        self.srv.request_delay = 0.05
        answers = [False, True]
        self.patch(messagebox, "askyesno", lambda *a, **k: answers.pop(0))
        self.app._start_batch(["695233"], source="测试")
        self.pump_until(lambda: self.app.worker is not None and self.app.worker.is_alive())
        self.app._on_close()                          # 选“否”：什么都不发生
        self.assertFalse(getattr(self.app, "_closing", False))
        self.assertTrue(self.app.worker.is_alive())
        destroyed = []
        self.patch(self.app, "_finish_close", lambda: destroyed.append(True))
        self.app._on_close()                          # 选“是”：请求停止并等后台线程结束
        self.assertTrue(self.app.cancel_event.is_set())
        self.pump_until(lambda: bool(destroyed), timeout=15)
        self.assertFalse(self.app.worker.is_alive())

    def test_small_mouse_move_is_a_click_not_a_drag(self):
        from types import SimpleNamespace as E
        self.root.geometry("1200x800"); self.root.update()
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        y = self.row_y(self.C)
        self.app._queue_drag_start(E(x=40, y=y, state=0))
        self.app._queue_drag_motion(E(x=40, y=y - 3, state=0))
        self.app._queue_drag_end(E(x=40, y=y - 3, state=0))
        self.assertEqual(self.order(), [self.A, self.B, self.C])

    def test_drag_multi_selection_as_block(self):
        self.root.geometry("1200x800"); self.root.update()
        D = "3300111348"
        self.app._enqueue_download_refs([self.A, self.B, self.C, D], source="测试")
        tree = self.app.download_queue_tree
        sel = [i for i, b in self.app.download_queue_item_map.items() if b in (self.C, D)]
        tree.selection_set(sel)
        self.drag(self.C, self.A)
        self.assertEqual(self.order(), [self.C, D, self.A, self.B])
        selected = sorted(self.app.download_queue_item_map[i] for i in tree.selection())
        self.assertEqual(selected, sorted([self.C, D]), "刷新后保持选中")

    def test_drag_during_download_changes_order(self):
        self.root.geometry("1200x800"); self.root.update()
        multi, _ = self.install_multi()
        self.app._start_batch([self.A, self.B, self.C], source="测试拖动")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.drag(self.C, self.B)                               # 下载中把丙拖到乙前面
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.A, self.C, self.B])

    def test_jump_moves_book_to_first_row(self):
        multi, _ = self.install_multi()
        self.app._start_batch([self.A, self.B, self.C], source="测试")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.app._queue_jump(self.C, True)
        self.assertEqual(self.order()[:2], [self.C, self.A], "插队书第一、被打断的书第二")
        first_iid = self.app.download_queue_tree.get_children("")[0]
        self.assertEqual(self.app.download_queue_item_map[first_iid], self.C)
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.A, self.C, self.A, self.B])

    def test_book_added_during_run_follows_queue_order(self):
        multi, _ = self.install_multi()
        self.app._start_batch([self.A, self.B], source="测试")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.app._enqueue_download_refs([self.C], source="剪贴板探测")   # 排在队尾
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.A, self.B, self.C], "同一批次内按队列顺序继续")

    def test_removed_during_run_is_not_downloaded(self):
        multi, _ = self.install_multi()
        self.app._start_batch([self.A, self.B, self.C], source="测试")
        self.pump_until(lambda: self.app.current_book_id == self.A and self.chapters_done() >= 1)
        self.app.download_tasks.remove([self.B])
        self.app._refresh_download_queue_ui()
        self.pump_until(self.worker_done, timeout=60)
        self.assertEqual(multi.started, [self.A, self.C])

    def test_event_pump_survives_handler_error(self):
        self.app.queue.put(("dl_chapter", None))          # 处理器会抛异常
        self.app.queue.put(("log", "之后的日志仍应显示\n"))
        self.pump_until(lambda: "之后的日志仍应显示" in self.app.log.get("1.0", "end"), timeout=5)
        self.assertIn("处理事件 dl_chapter 时出错", self.app.log.get("1.0", "end"))

    def test_workers_setting_flows_into_config(self):
        self.app.workers_var.set("2")
        common = self.app._validate_common_inputs()
        self.assertEqual(self.app._make_job_config("695233", common).workers, 2)

    # ── v4.19 输出格式 ──
    def test_output_format_options_flow_into_config_and_persist(self):
        from weread_dl.storage import _load_gui_settings
        self.assertEqual(self.app.output_preset_var.get(), "duokan")
        self.assertEqual(list(self.app.preset_check_vars), ["duokan", "kindle", "epub3", "archive"])
        self.assertTrue(self.app.preset_check_vars["duokan"].get())
        self.app.output_preset_var.set("kindle")
        self.assertFalse(self.app.preset_check_vars["duokan"].get())
        self.assertTrue(self.app.preset_check_vars["kindle"].get())
        self.assertIn("Kindle", self.app.preset_hint_var.get())
        self.app.sigil_var.set(True)
        self.app.epubcheck_var.set(True)
        self.app.epubcheck_path_var.set(r"C:\tools\epubcheck.jar")
        cfg = self.app._make_job_config("695233", self.app._validate_common_inputs())
        self.assertEqual((cfg.preset, cfg.sigil, cfg.epubcheck, cfg.epubcheck_path),
                         ("kindle", True, True, r"C:\tools\epubcheck.jar"))
        saved = _load_gui_settings()
        self.assertEqual((saved["output_preset"], saved["sigil_friendly"], saved["run_epubcheck"]),
                         ("kindle", True, True))

    def test_kindle_preset_download_through_gui(self):
        self.app.output_preset_var.set("kindle")
        self.app._start_batch(["695233"], source="测试")
        self.pump_until(self.worker_done)
        self.assertEqual(self.app.download_tasks.get("695233")["status"], "completed")
        self.assertTrue(self.app.last_epub.endswith("测试书 [Kindle].epub"))
        self.assertEqual(self.app.download_tasks.get("695233").get("epub_path"), self.app.last_epub)


    # ── v4.21 体验 ──
    def test_queue_filter_and_search(self):
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        self.app.download_tasks.mark(self.B, "completed")
        self.app._refresh_download_queue_ui()
        tree = self.app.download_queue_tree
        self.assertEqual(len(tree.get_children("")), 3)
        self.app.queue_filter_var.set("已完成")
        self.app._refresh_download_queue_ui()
        self.assertEqual([self.app.download_queue_item_map[i] for i in tree.get_children("")], [self.B])
        self.assertIn("显示 1 / 3", self.app.queue_filter_hint_var.get())
        self.app._clear_queue_filter()
        self.app.queue_search_var.set(self.C)
        self.assertEqual([self.app.download_queue_item_map[i] for i in tree.get_children("")], [self.C])
        self.app.queue_search_var.set("")
        self.assertEqual(len(tree.get_children("")), 3)

    def test_queue_refresh_is_incremental(self):
        self.app._enqueue_download_refs([self.A, self.B], source="测试")
        tree = self.app.download_queue_tree
        iid_a = "dq_%s" % self.A
        tree.selection_set(iid_a)
        self.app._enqueue_download_refs([self.C], source="测试")
        self.assertTrue(tree.exists(iid_a))
        self.assertEqual(tree.selection(), (iid_a,))
        self.assertEqual(list(tree.get_children("")), ["dq_%s" % b for b in (self.A, self.B, self.C)])

    def test_per_book_preset_used_in_batch(self):
        self.app._enqueue_download_refs(["695233"], source="测试")
        self.app.download_queue_tree.selection_set("dq_695233")
        self.app._set_queue_preset("kindle")
        self.assertEqual(self.app.download_tasks.get("695233")["preset"], "kindle")
        self.assertEqual(self.app.download_queue_tree.item("dq_695233", "values")[3], "Kindle")
        self.app._start_persistent_queue()
        self.pump_until(self.worker_done)
        self.assertTrue(self.app.last_epub.endswith("测试书 [Kindle].epub"), self.app.last_epub)

    def test_repack_completed_book_without_redownload(self):
        self.app.keep_workspace_var.set(True)
        self.app._start_batch(["695233"], source="测试")
        self.pump_until(self.worker_done)
        e0 = self.srv.calls["e_0"]
        self.app.download_tasks.set_preset(["695233"], "epub3")
        self.assertTrue(self.app._queue_workspace_exists("695233"))
        self.app._queue_repack("695233")
        self.pump_until(self.worker_done)
        self.assertEqual(self.srv.calls["e_0"], e0)
        self.assertTrue(self.app.last_epub.endswith("测试书 [EPUB3].epub"))

    def test_export_queue(self):
        from tkinter import filedialog
        self.app._enqueue_download_refs([self.A, self.B], source="测试")
        out = os.path.join(self.tmp, "q.txt")
        self.patch(filedialog, "asksaveasfilename", lambda **k: out)
        self.app._export_queue()
        from weread_dl.inputs import _parse_batch_book_refs
        with open(out, encoding="utf-8-sig") as fp:
            refs, bad = _parse_batch_book_refs(fp.read())
        self.assertEqual(refs, [self.A, self.B])

    def test_title_progress_and_reset(self):
        seen = []
        orig = self.app._set_title_progress
        self.app._set_title_progress = lambda p: (seen.append(p), orig(p))
        self.app._start_batch(["695233"], source="测试")
        self.pump_until(self.worker_done)
        self.assertIn("[1/1] ", seen)
        self.assertTrue(self.root.title().startswith("微信读书"))

    def test_failure_breakdown(self):
        self.app._enqueue_download_refs([self.A, self.B, self.C], source="测试")
        self.app.download_tasks.mark(self.A, "failed", error="[登录状态失效] x")
        self.app.download_tasks.mark(self.B, "failed", error="[登录状态失效] y")
        self.app.download_tasks.mark(self.C, "failed", error="[无阅读权限] z")
        self.assertEqual(self.app._failure_breakdown([self.A, self.B, self.C]), "登录状态失效 2 本、无阅读权限 1 本")

    def test_log_is_capped_and_written_to_file(self):
        for i in range(7000):
            self.app._append_log("第 %d 行\n" % i)
        lines = int(self.app.log.index("end-1c").split(".")[0])
        self.assertLessEqual(lines, self.app.LOG_MAX_LINES + 200)
        self.assertIn("第 6999 行", self.app.log.get("end-3l", "end"))
        logdir = os.path.join(os.environ["APPDATA"], "WeReadDownloader", "logs")
        self.assertTrue([f for f in os.listdir(logdir) if f.startswith("weread-")])

    def test_detail_rows_updated_in_place(self):
        self.app._toggle_download_detail()
        self.app._reset_download_detail("1", "书")
        for i in range(1, 6):
            self.app._update_download_detail_chapter(i, 5, "第%d章" % i, "当前")
        self.app._update_download_detail_chapter(3, 5, "第3章", "已完成")
        tree = self.app.download_detail_tree
        self.assertEqual(len(tree.get_children("")), 5)
        self.assertEqual(tree.item("ch_00003", "values")[1], "已完成")

    def test_douban_manual_decision_kept_on_rematch(self):
        rows = [{"rank": 1, "title": "甲", "author": "a", "match_status": "matched", "manual": True,
                 "weread_book_id": "1"},
                {"rank": 2, "title": "乙", "author": "b", "match_status": "matched", "weread_book_id": "2"}]
        base = self.app._douban_base_rows(rows)
        self.assertEqual(base[0]["weread_book_id"], "1")
        self.assertNotIn("weread_book_id", base[1])

    def test_downloaded_ids(self):
        self.app._enqueue_download_refs([self.A, self.B], source="测试")
        self.app.download_tasks.mark(self.B, "completed")
        self.assertIn(self.B, self.app._downloaded_book_ids())
        self.assertNotIn(self.A, self.app._downloaded_book_ids())


    # ── v4.21.1 ──
    def test_global_multi_preset_checkboxes(self):
        v = self.app.preset_check_vars
        v["kindle"].set(True); self.app._on_preset_check("kindle")
        self.assertEqual(self.app.output_preset_var.get(), "duokan,kindle")
        self.assertIn("2 个 EPUB", self.app.preset_hint_var.get())
        cfg = self.app._make_job_config("695233", self.app._validate_common_inputs())
        self.assertEqual(cfg.preset, "duokan,kindle")
        # 不能一种都不选
        v["duokan"].set(False); self.app._on_preset_check("duokan")
        v["kindle"].set(False); self.app._on_preset_check("kindle")
        self.assertEqual(self.app.output_preset_var.get(), "kindle")
        self.assertTrue(v["kindle"].get())
        from weread_dl.storage import _load_gui_settings
        self.assertEqual(_load_gui_settings()["output_preset"], "kindle")

    def test_queue_preset_dialog_multi_select_and_download(self):
        self.app._enqueue_download_refs(["695233"], source="测试")
        tree = self.app.download_queue_tree
        tree.selection_set("dq_695233")
        self.app._open_queue_preset_dialog()
        mode, vars_ = self.app._queue_preset_dialog_state
        mode.set("custom")
        for k in ("duokan", "kindle"):
            vars_[k].set(True)
        self.app._queue_preset_dialog_ok()
        self.assertEqual(self.app.download_tasks.get("695233")["preset"], "duokan,kindle")
        self.assertEqual(tree.item("dq_695233", "values")[3], "多看+Kindle")
        self.app._start_persistent_queue()
        self.pump_until(self.worker_done)
        names = sorted(f for f in os.listdir(self.out) if f.endswith(".epub"))
        self.assertEqual(names, ["测试书 [Kindle].epub", "测试书.epub"])
        self.assertEqual(self.srv.calls["e_0"], 5)               # 只下载一次
        # 改回“跟随全局”
        tree.selection_set("dq_695233")
        self.app._open_queue_preset_dialog()
        mode, _v = self.app._queue_preset_dialog_state
        mode.set("global")
        self.app._queue_preset_dialog_ok()
        self.assertEqual(self.app.download_tasks.get("695233")["preset"], "")

    def test_category_window_marks_downloaded(self):
        self.app._enqueue_download_refs([self.A, self.B], source="测试")
        self.app.download_tasks.mark(self.B, "completed")
        books = [{"rank": 1, "title": "甲", "author": "a", "book_id": self.A, "reader_url": ""},
                 {"rank": 2, "title": "乙", "author": "b", "book_id": self.B, "reader_url": ""}]
        self.app._show_category_selector("https://weread.qq.com/web/category/rising", "测试榜", books, {})
        win = self.app._category_selector_window
        self.root.update()
        trees = []

        def walk(w):
            for c in w.winfo_children():
                if c.winfo_class() == "Treeview" and "done" in c.cget("columns"):
                    trees.append(c)
                walk(c)
        walk(win)
        tree = trees[0]
        vals = [tree.item(i, "values") for i in tree.get_children("")]
        self.assertEqual(vals[0][1], "")
        self.assertEqual(vals[1][1], "✓ 已下载")
        self.assertIn("downloaded", tree.item(tree.get_children("")[1], "tags"))
        win.destroy()

    # ── v4.22 已下载书库 ──
    def test_library_records_and_prompts_on_redownload(self):
        del self.app._ask_download_again              # 用真实对话框
        self.app._start_batch(["695233"], source="测试书库")
        self.pump_until(self.worker_done)
        rec = self.app.downloaded_library.get("695233")
        self.assertEqual((rec["title"], rec["count"]), ("测试书", 1))
        self.assertTrue(rec["epub_paths"][0].endswith("测试书.epub"))
        self.assertIn("695233", self.app.downloaded_library_ids)
        self.assertIn("695233", self.app._downloaded_book_ids())
        # 再次加入：弹出提示，选“跳过” → 不进入待下载
        clicks = []

        def answer(choice):
            def tick():
                dlg = getattr(self.app, "_download_again_dialog", None)
                if dlg is not None and dlg.winfo_exists():
                    clicks.append(choice)
                    self.app._download_again_choose(choice)
                else:
                    self.root.after(20, tick)
            self.root.after(20, tick)
        answer("skip")
        added = self.app._enqueue_download_refs(["695233", "777"], source="测试再次加入")
        self.assertEqual(clicks, ["skip"])
        self.assertEqual(added, ["777"])
        self.assertEqual(self.app.download_tasks.get("695233")["status"], "completed")
        # 取消 → 什么都不加
        answer("cancel")
        self.assertEqual(self.app._enqueue_download_refs(["695233", "888"], source="测试取消"), [])
        self.assertIsNone(self.app.download_tasks.get("888"))
        # 仍然下载 → 已完成的书重新排队，状态带“下过”，下载成功后次数 +1
        self.app.download_tasks.remove(["777"])
        answer("all")
        self.app._start_batch(["695233"], source="测试重下")
        self.pump_until(self.worker_done)
        self.assertEqual(self.app.downloaded_library.get("695233")["count"], 2)
        self.assertIn("已更新记录", self.app.log.get("1.0", "end"))
        # 队列里“待下载”的已下载书带标记
        answer("all")
        self.app._enqueue_download_refs(["695233"], source="测试标记")
        self.root.update()
        self.assertIn("下过", self.app.download_queue_tree.item("dq_695233", "values")[0])
        # 书库窗口：列出、搜索、删除记录
        self.app._open_library_window()
        self.root.update()
        tree = self.app._library_tree
        self.assertEqual(tree.get_children(""), ("lib_695233",))
        self.assertEqual(tree.item("lib_695233", "values")[0], "测试书")
        self.app.downloaded_library.remove(["695233"])
        self.app.downloaded_library_ids.discard("695233")
        self.app._library_refresh()
        self.assertEqual(tree.get_children(""), ())
        self.app._library_window.destroy()

    def test_library_imports_legacy_history(self):
        from weread_dl.library import DownloadedLibrary
        self.app.download_history.add("695233", "旧书", "旧版", "completed", code=0)
        lib = DownloadedLibrary(os.path.join(self.tmp, "x.db"))
        self.assertEqual(lib.import_legacy(self.app.download_history.items, []), 1)
        self.assertEqual(lib.import_legacy(self.app.download_history.items, []), 0)   # 只导入一次
        self.assertEqual(lib.get("695233")["title"], "旧书")

    # ── v4.23 当前任务面板：多任务同时显示 / 轮播 ──
    def test_task_board_shows_concurrent_tasks(self):
        app = self.app
        self.patch(app, "_download_running", lambda: True)
        self.patch(app, "_aux_running", lambda key: True)
        app.current_book_var.set("正在下载 [1/8]：《城乡中国》")
        app.batch_stats_var.set("批量统计：总计 8")
        app._set_side_task("douban", "正在匹配 [36/250]：《人类简史》")
        app._set_side_task("douban", stats="匹配统计：已匹配 32")
        self.root.update()
        self.assertEqual(app._task_board_lines(), [
            "正在下载 [1/8]：《城乡中国》｜批量统计：总计 8",
            "正在匹配 [36/250]：《人类简史》｜匹配统计：已匹配 32"])
        # 匹配进度不再改写下载的进度条/状态栏
        app.progress_var.set(40)
        app._side_progress(14)
        self.assertEqual(app.progress_var.get(), 40)
        # 三个任务：第二行轮播
        app._set_side_task("category", "正在加载分类/榜单：第 2 页")
        lines = app._task_board_lines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[1].startswith("(2/3) 正在匹配"))
        app._task_rotate_at -= 10
        app._task_board_tick()
        self.assertTrue(app._task_board_lines()[1].startswith("(3/3) 正在加载分类"))
        # 窗口太矮：只剩一行，全部轮播
        self.patch(app, "_task_row_capacity", lambda: 1)
        app._render_task_board()
        lines = app._task_board_lines()
        self.assertEqual(len(lines), 1)
        self.assertRegex(lines[0], r"^\(\d/3\) ")
        self.patch(app, "_task_row_capacity", lambda: 2)
        # 旁路任务结束（等待选择）→ 有下载在进行时不再占行
        app._set_side_task("category", "分类页：社会文化榜（等待选择）", done=True)
        app._set_side_task("douban", "豆瓣书单：X（等待选择）", done=True)
        self.assertEqual(app._task_board_lines(), ["正在下载 [1/8]：《城乡中国》｜批量统计：总计 8"])
        # 下载也结束 → 显示最近更新的那一个
        self.patch(app, "_download_running", lambda: False)
        app._render_task_board()
        self.assertEqual(app._task_board_lines(), ["豆瓣书单：X（等待选择）｜匹配统计：已匹配 32"])

    # ── v4.24 微信榜单重新获取：与上次比较 ──
    def test_category_refetch_marks_new_and_removed(self):
        url = "https://weread.qq.com/web/category/hot_search"
        old = [{"rank": 1, "title": "甲", "author": "a", "book_id": "101", "reader_url": ""},
               {"rank": 2, "title": "乙", "author": "b", "book_id": "102", "reader_url": ""},
               {"rank": 3, "title": "丙", "author": "c", "book_id": "103", "reader_url": ""}]
        self.app.saved_results.save("weread_category", url, "热搜榜", old, meta={})
        new = [{"rank": 1, "title": "丙", "author": "c", "book_id": "103", "reader_url": ""},
               {"rank": 2, "title": "丁", "author": "d", "book_id": "104", "reader_url": ""},
               {"rank": 3, "title": "甲", "author": "a", "book_id": "101", "reader_url": ""}]
        self.app._evt_category_books({"books": new, "title": "热搜榜", "url": url, "meta": {"complete": True}})
        self.root.update()
        log_text = self.app.log.get("1.0", "end")
        self.assertIn("新上榜 1 本，移出 1 本", log_text)
        self.assertIn("+ 《丁》", log_text)
        self.assertIn("− 《乙》（原第 2 名）", log_text)
        win = self.app._category_selector_window
        trees = []

        def walk(w):
            for c in w.winfo_children():
                if c.winfo_class() == "Treeview" and "done" in c.cget("columns"):
                    trees.append(c)
                walk(c)
        walk(win)
        tree = trees[0]
        ranks = [tree.item(i, "values")[0] for i in tree.get_children("")]
        self.assertEqual(ranks, ["1 ↑2", "2 新", "3"])
        self.assertIn("newentry", tree.item(tree.get_children("")[1], "tags"))
        self.app._category_select_new()
        self.assertEqual(tree.selection(), (tree.get_children("")[1],))
        # 新结果已覆盖保存，并记录了差异
        saved = self.app.saved_results.load(self.app.saved_results._path("weread_category", url))
        self.assertEqual([b["book_id"] for b in saved["data"]], ["103", "104", "101"])
        self.assertEqual(saved["meta"]["diff"]["added"], ["104"])
        win.destroy()


if __name__ == "__main__":
    unittest.main()
