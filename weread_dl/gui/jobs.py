# -*- coding: utf-8 -*-
"""GUI：下载任务（单本/批量）的启动、停止、进度事件与结束汇总。"""

from __future__ import annotations

import dataclasses
import json
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from ..client import WeReadClient
from ..config import ROOT
from ..control import JobControl, SkipCurrentBook, _check_gui_cancel, _clear_gui_thread_control, _set_gui_thread_control
from ..downloader import DownloadConfig, download_book
from ..errors import RateLimitError, WeReadError
from ..events import CH_CACHED, CH_DONE, CH_FAILED, CH_START, DownloadReporter
from ..inputs import _parse_batch_book_refs
from ..presets import join_presets, normalize_preset, parse_presets
from ..protocol import parse_book_ref, weread_e
from ..reader import extract_initial_state, fetch_catalog, readable_chapters
from ..sources.category import _normalize_category_url
from ..sources.douban import _normalize_douban_booklist_url
from .platform import _apply_window_icon

def _norm_book_id(ref: str) -> str:
    raw = str(ref or "").strip()
    try:
        return str(parse_book_ref(raw) or raw)
    except Exception:
        return raw


class _GuiReporter(DownloadReporter):
    """把下载进度事件投递到 GUI 事件队列（工作线程调用，主线程消费）。"""

    def __init__(self, event_queue) -> None:
        self.event_queue = event_queue

    def book_meta(self, meta) -> None:
        self.event_queue.put(("dl_meta", meta))

    def chapter(self, event) -> None:
        self.event_queue.put(("dl_chapter", event))

    def epub_built(self, event) -> None:
        self.event_queue.put(("dl_epub", event))


_CHAPTER_STATUS_TEXT = {CH_START: "当前", CH_DONE: "已完成", CH_CACHED: "断点跳过", CH_FAILED: "失败"}


RATE_LIMIT_COOLDOWN_S = 300


class JobsMixin:

    def _post_log(self, text: str) -> None:
        """工作线程安全地追加日志（经事件队列由主线程写入）。"""
        self.queue.put(("log", text))

    def _job_control(self) -> JobControl:
        return JobControl(self.cancel_event, self.pause_event, self.skip_event)

    def _show_catalog_result_window(self, payload: Dict[str, Any]) -> None:
        tk, ttk = self.tk, self.ttk
        chapters = list((payload or {}).get("chapters") or [])
        title = str((payload or {}).get("title") or (payload or {}).get("book_id") or "目录")
        author = str((payload or {}).get("author") or "")
        win = tk.Toplevel(self.root)
        win.title("目录：%s" % title)
        win.geometry("760x620")
        win.transient(self.root)
        _apply_window_icon(win)
        frm = ttk.Frame(win, padding=10)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(1, weight=1)
        ttk.Label(frm, text="《%s》%s · 共 %d 章" % (
            title, (" · %s" % author) if author else "", len(chapters)),
            font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="ew", pady=(0, 6))
        tree = ttk.Treeview(frm, columns=("idx", "title", "words"), show="headings")
        tree.heading("idx", text="#")
        tree.heading("title", text="章节")
        tree.heading("words", text="字数")
        tree.column("idx", width=55, stretch=False, anchor="center")
        tree.column("title", width=520, stretch=True)
        tree.column("words", width=90, stretch=False, anchor="e")
        sb = ttk.Scrollbar(frm, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.grid(row=1, column=0, sticky="nsew")
        sb.grid(row=1, column=1, sticky="ns")
        for ch in chapters:
            idx = int(ch.get("index") or 0)
            indent = "  " * max(0, int(ch.get("level") or 1) - 1)
            tree.insert("", "end", values=(idx, indent + str(ch.get("title") or ""), ch.get("words") or 0))
        ttk.Button(frm, text="关闭", command=win.destroy).grid(row=2, column=0, sticky="e", pady=(8, 0))

    def _pause_resume_job(self) -> None:
        """真正暂停/继续后台任务；在下一个安全检查点生效。"""
        if not (self.worker and self.worker.is_alive()):
            return
        if self.paused:
            self.pause_event.clear()
            self.paused = False
            self.pause_btn.configure(text="暂停")
            self.status_var.set("继续下载中…")
            self._append_log("[control] 已继续下载。\n")
        else:
            self.pause_event.set()
            self.paused = True
            self.pause_btn.configure(text="继续")
            self.status_var.set("正在暂停…（等当前请求结束）")
            self._append_log("[control] 已请求暂停；当前网络请求结束后在安全检查点暂停。\n")
            self.root.after(300, self._check_pause_ack)

    def _check_pause_ack(self) -> None:
        """后台线程真正停在检查点后，状态改为“已暂停”（v4.21；以前一直显示“正在暂停…”）。"""
        from ..control import pause_acknowledged
        if not self.paused or not (self.worker and self.worker.is_alive()):
            return
        if pause_acknowledged():
            self.status_var.set("已暂停 · 点“继续”恢复下载")
            return
        self.root.after(300, self._check_pause_ack)

    def _skip_current_job(self) -> None:
        """只跳过当前书，保留其断点并继续队列下一本。"""
        from tkinter import messagebox
        if not (self.worker and self.worker.is_alive()) or not self.batch_mode:
            messagebox.showinfo("当前不可跳过", "当前没有正在运行的下载队列。")
            return
        if not self.current_book_id:
            messagebox.showinfo("尚未开始当前书", "队列正在切换任务，请稍后再试。")
            return
        # 若处于暂停，先放行后台线程，使 SkipCurrentBook 能在检查点抛出。
        self.pause_event.clear()
        self.paused = False
        self.pause_btn.configure(text="暂停")
        self.skip_event.set()
        self.status_var.set("正在跳过当前书…")
        self._append_log("[control] 已请求跳过当前书：%s；将保留 .resume 并继续下一本。\n" % self.current_book_id)

    def _batch_retry_path(self, out_root: Optional[str] = None) -> str:
        out = (out_root or self.out_var.get().strip() or "").strip()
        return os.path.join(out, ".weread_batch_retry.json") if out else ""

    def _save_batch_retry_refs(self, refs: List[str], out_root: Optional[str] = None) -> None:
        refs = list(dict.fromkeys(str(x).strip() for x in refs if str(x).strip()))
        path = self._batch_retry_path(out_root)
        self.batch_retry_refs = refs
        self.batch_retry_file = path
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if refs:
                payload = {
                    "version": 1,
                    "savedAt": int(time.time()),
                    "books": refs,
                }
                with open(path, "w", encoding="utf-8") as fp:
                    json.dump(payload, fp, ensure_ascii=False, indent=2)
            elif os.path.isfile(path):
                os.remove(path)
        except Exception as e:
            self._append_log("[batch] 保存失败续传队列失败：%s\n" % e)

    def _load_batch_retry_refs(self) -> List[str]:
        # 内存里已有时优先；否则从当前输出目录恢复，支持程序重启后继续。
        if self.batch_retry_refs:
            return list(self.batch_retry_refs)
        path = self._batch_retry_path()
        if not path or not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as fp:
                payload = json.load(fp)
            refs = payload.get("books") if isinstance(payload, dict) else []
            refs = list(dict.fromkeys(str(x).strip() for x in (refs or []) if str(x).strip()))
            self.batch_retry_refs = refs
            self.batch_retry_file = path
            return refs
        except Exception as e:
            self._append_log("[batch] 读取失败续传队列失败：%s\n" % e)
            return []

    def _retry_failed_batch(self) -> None:
        from tkinter import messagebox
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在运行", "请等待当前任务结束，或先点击‘停止’。")
            return

        # 先导入 v2.7-v3.6 的旧失败队列，完成一次向 v3.7 统一队列的迁移。
        legacy = self._load_batch_retry_refs()
        if legacy:
            self._enqueue_download_refs(legacy, source="旧版失败队列迁移", check_downloaded=False)
            self._save_batch_retry_refs([])

        refs = self.download_tasks.retry_failed()
        # 迁移进来的旧任务可能已经是 queued；一并执行所有待下载项。
        queued = self.download_tasks.refs(("queued",))
        if not queued:
            messagebox.showinfo("没有待续传书籍", "当前统一队列中没有失败、停止或待下载的书籍。")
            return
        self._refresh_download_queue_ui()
        self._append_log("\n[queue] 重试失败/未完成：%d 本；统一队列当前待下载 %d 本。将保留 .resume 断点。\n" % (
            len(refs), len(queued)))
        self._start_batch(
            queued, source="失败/未完成续传", force_resume=True,
            title_map={str(x.get("book_id")): str(x.get("title") or "") for x in self.download_tasks.items},
            queue_managed=True)

    def _validate_common_inputs(self):
        from tkinter import messagebox
        cookie = self.cookie_var.get().strip()
        out = self.out_var.get().strip()
        if not cookie or not os.path.isfile(cookie):
            messagebox.showwarning("缺少 Cookie", "请选择有效的 Netscape Cookie 文件。")
            return None
        if not out:
            messagebox.showwarning("缺少输出目录", "请选择输出目录。")
            return None
        try:
            limit = int(self.limit_var.get() or "0")
            skip = int(self.skip_var.get() or "0")
            sleep_s = float(self.sleep_var.get() or "0.3")
            chapter_sleep = float(self.chapter_sleep_var.get() or "0.8")
            if min(limit, skip) < 0 or sleep_s < 0 or chapter_sleep < 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("参数错误", "章节数量和时间间隔必须是非负数字。")
            return None
        self._save_settings()
        return cookie, out, limit, skip, sleep_s, chapter_sleep

    def _make_job_config(self, book: str, common, list_only: bool = False,
                         force_resume: bool = False) -> DownloadConfig:
        """主线程中把界面选项固化为 DownloadConfig（后台线程不直接访问 Tk 变量）。"""
        cookie, out, limit, skip, sleep_s, chapter_sleep = common
        return DownloadConfig(
            book=book, cookie_file=cookie, out_root=out, list_only=list_only,
            limit=limit, skip=skip, sleep=sleep_s, chapter_sleep=chapter_sleep,
            # “重试失败”必须续用已有 .resume；即使界面仍勾着“全部重下”，也不全部重下。
            fresh=bool(self.fresh_var.get() and not force_resume),
            no_renew=bool(self.no_renew_var.get()),
            keep_workspace=bool(self.keep_workspace_var.get()),
            dump_meta=bool(self.dump_meta_var.get()),
            workers=self._workers_setting(),
            preset=join_presets(parse_presets(self.output_preset_var.get())),
            sigil=bool(self.sigil_var.get()),
            epubcheck=bool(self.epubcheck_var.get()),
            epubcheck_path=self.epubcheck_path_var.get().strip(),
        )

    def _book_config(self, base, book_id: str, **overrides):
        """批量下载中某本书的配置：在模板上换 bookId，并套用这本书单独指定的输出预设（v4.21）。"""
        row = self.download_tasks.get(str(book_id)) or {}
        preset = str(row.get("preset") or "")
        if preset:
            overrides["preset"] = preset
        return dataclasses.replace(base, book=book_id, **overrides)

    def _workers_setting(self) -> int:
        try:
            return max(1, min(3, int(self.workers_var.get() or 1)))
        except Exception:
            return 1

    def _set_running_controls(self, running: bool) -> None:
        """只锁定“第二个正文下载”入口；辅助浏览/匹配/书架/批量添加保持可用。"""
        self.start_btn.configure(state="disabled" if running else "normal")
        # 读取目录、批量添加、分类/豆瓣工作区、书架读取均允许与正文下载并行。
        for name in ("list_btn", "batch_btn", "category_btn", "douban_btn",
                     "shelf_batch_btn", "queue_remove_btn", "queue_clear_btn",
                     "queue_clear_all_btn"):
            btn = getattr(self, name, None)
            if btn is not None:
                try:
                    btn.configure(state="normal")
                except Exception:
                    pass
        # shelf_btn 仅由书架自己的后台任务决定是否暂时禁用。
        if hasattr(self, "shelf_btn") and not self._aux_running("shelf"):
            self.shelf_btn.configure(state="normal")
        if hasattr(self, "retry_batch_btn"):
            self.retry_batch_btn.configure(state="disabled" if running else "normal")
        if hasattr(self, "queue_start_btn"):
            self.queue_start_btn.configure(state="disabled" if running else "normal")
        if hasattr(self, "pause_btn"):
            self.pause_btn.configure(state="normal" if running else "disabled")
        if hasattr(self, "skip_btn"):
            self.skip_btn.configure(state="normal" if (running and self.batch_mode) else "disabled")
        self.stop_btn.configure(state="normal" if running else "disabled")
        if not running:
            self.pause_event.clear()
            self.skip_event.clear()
            self.paused = False
            if hasattr(self, "pause_btn"):
                self.pause_btn.configure(text="暂停")


    def _start_batch(self, refs: List[str], source: str = "批量输入", force_resume: bool = False,
                     title_map: Optional[Dict[str, str]] = None, queue_managed: bool = False) -> None:
        from tkinter import messagebox
        if self.worker and self.worker.is_alive():
            return
        common = self._validate_common_inputs()
        if not common:
            return
        refs = list(dict.fromkeys(str(x).strip() for x in refs if str(x).strip()))
        if not refs:
            messagebox.showwarning("没有有效书籍", "批量队列为空。")
            return
        if not queue_managed:
            self._enqueue_download_refs(refs, source=source, title_map=title_map or {})
            if getattr(self, "_enqueue_cancelled", False):
                return
            skipped = getattr(self, "_enqueue_skipped", set()) or set()
            refs = [r for r in refs if _norm_book_id(r) not in skipped]
            if not refs:
                return
        self.batch_active_refs = set(refs)
        self.batch_excluded_ids.clear()
        self.removed_during_batch_ids.clear()
        self.remove_after_skip_ids.clear()
        os.makedirs(common[1], exist_ok=True)
        self.cancel_event.clear()
        self.pause_event.clear()
        self.skip_event.clear()
        self.paused = False
        self.batch_mode = True
        self.batch_current = 0
        self.batch_total = len(refs)
        self.batch_success = 0
        self.batch_failed = 0
        self.batch_excluded = 0
        self.batch_book_titles = dict(title_map or {})
        self.current_book_id = ""
        self._batch_started_at = time.time()
        self.progress_var.set(0)
        self.status_var.set("批量 0/%d" % self.batch_total)
        self.current_book_var.set("当前下载：等待开始（共 %d 本）" % self.batch_total)
        self.batch_stats_var.set("批量统计：总计 %d｜成功 0｜失败 0｜待处理 %d" % (self.batch_total, self.batch_total))
        self._set_running_controls(True)
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("[batch] %s：共 %d 本，按顺序下载。\n" % (source, len(refs)))
        # 所有 Tk 变量都在主线程读取并固化为参数，后台线程不直接访问 Tk。
        # 普通新批次遵从“全部重下”；失败续传批次强制保留断点。
        # v4.18.6：待下载清单可在运行中调整（插队），由 _batch_lock 保护。
        self._batch_template = self._make_job_config("", common, False, force_resume=force_resume)
        if not hasattr(self, "_batch_lock"):
            self._batch_lock = threading.RLock()
        with self._batch_lock:
            self._batch_pending = [(book, self._book_config(self._batch_template, book)) for book in refs]
            self._jump_interrupt_book = ""
        self._batch_current_config = None
        self.worker = threading.Thread(
            target=self._worker_run_batch,
            args=(common,),
            daemon=True,
        )
        self.worker.start()
        self._sync_batch_pending()      # v4.18.8：按下载队列表格的顺序执行

    def _worker_run_batch(self, common) -> None:
        """批量/队列下载线程。

        v4.18.6：不再在开始时固定顺序，而是每次从 self._batch_pending 取下一本（主线程可在运行中
        调整它来“插队”）。被插队打断的书以 SkipCurrentBook 结束，回到待下载并保留断点。
        """
        import traceback
        _set_gui_thread_control(self.cancel_event, self.pause_event, self.skip_event)
        reporter = _GuiReporter(self.queue)
        lock = self._batch_lock
        success = 0
        failed: List[Tuple[str, int]] = []
        excluded = 0
        finished = 0                     # 已处理完（成功/失败/跳过/剔除）的书数
        done_ok = set()                  # 本批已成功的书（插队重排可能让同一本再次出现）
        cancelled = False
        current: Optional[Tuple[str, DownloadConfig]] = None
        current_book_started = False

        def total() -> int:
            with lock:
                return finished + len(self._batch_pending) + (1 if current else 0)

        try:
            while True:
                with lock:
                    if not self._batch_pending:
                        break
                    book, config = self._batch_pending.pop(0)
                    # 在同一把锁内登记“正在处理”，主线程同步待下载清单时不会把它再加回来
                    self.active_download_book_id = book
                bid = _norm_book_id(book)
                if bid in done_ok:
                    continue
                # v4.16：批次运行期间允许从队列剔除尚未开始的书。
                row = self.download_tasks.get(book)
                if book in self.batch_excluded_ids or row is None:
                    excluded += 1
                    finished += 1
                    self.batch_excluded_ids.discard(book)
                    self.queue.put(("batch_book_excluded", {
                        "current": finished, "total": total(), "book": book, "excluded": excluded,
                    }))
                    self._post_log("[batch %d/%d] ⊘ 已从队列剔除，跳过：%s\n" % (finished, total(), book))
                    continue
                # 若上一书恰好在用户点击“跳过/插队”前已经自行结束，不能误跳过下一本。
                if self.skip_event.is_set():
                    self.skip_event.clear()
                _check_gui_cancel()
                current = (book, config)
                self._batch_current_config = config
                self.active_download_book_id = book
                current_book_started = True
                idx, tot = finished + 1, total()
                self.queue.put(("task_status", {"book": book, "status": "running"}))
                self.queue.put(("batch_book_start", {"current": idx, "total": tot, "book": book}))
                self._post_log("\n" + "=" * 72 + "\n")
                self._post_log("[batch %d/%d] 开始：%s\n" % (idx, tot, book))
                code = 1
                skipped_current = False
                error_text = ""
                rate_limited = False
                try:
                    res = download_book(config, reporter)
                    code = res.code
                    if code == 0:
                        self._record_downloaded(res, config, str((self.download_tasks.get(bid) or {}).get("source") or ""))
                except SkipCurrentBook:
                    with lock:
                        yielded = (self._jump_interrupt_book == bid)
                        if yielded:
                            self._jump_interrupt_book = ""
                    if yielded:
                        # 让路给插队的书：回到待下载（已重新排在插队书之后），断点保留。
                        self.queue.put(("task_status", {"book": book, "status": "queued"}))
                        self._post_log("\n[batch] ⇄ 已暂停当前书，让插队的书先下载；稍后从断点继续：%s\n" % book)
                        current = None
                        current_book_started = False
                        self.active_download_book_id = ""
                        continue
                    skipped_current = True
                    code = 125
                    self._post_log("\n[batch] 用户跳过当前书；已保留 .resume，继续下一本。\n")
                except KeyboardInterrupt:
                    raise
                except WeReadError as exc:
                    self._post_log("\n[batch] 本书失败 [%s]：%s\n" % (exc.category, str(exc)))
                    error_text = "[%s] %s" % (exc.category, str(exc))
                    rate_limited = isinstance(exc, RateLimitError)
                    code = 1
                except Exception:
                    self._post_log("\n[batch] 本书发生内部异常：\n" + traceback.format_exc() + "\n")
                    code = 1
                with lock:
                    if self._jump_interrupt_book == bid:      # 插队请求到达前本书已结束
                        self._jump_interrupt_book = ""
                finished += 1
                current = None
                tot = total()
                if code == 0:
                    success += 1
                    done_ok.add(bid)
                    self.queue.put(("task_status", {"book": book, "status": "completed", "code": 0}))
                    self._post_log("[batch %d/%d] ✓ 本书完成\n" % (finished, tot))
                elif skipped_current:
                    failed.append((book, code))
                    self.queue.put(("task_status", {
                        "book": book, "status": "stopped", "code": code,
                        "error": "用户跳过当前书籍",
                    }))
                    self._post_log("[batch %d/%d] ↷ 已跳过当前书，继续下一本\n" % (finished, tot))
                else:
                    failed.append((book, code))
                    self.queue.put(("task_status", {
                        "book": book, "status": "failed", "code": code,
                        "error": error_text or ("部分章节失败，可重试续传（code=2）" if code == 2
                                                else "下载失败（code=%s）" % code),
                    }))
                    self._post_log("[batch %d/%d] ✗ 本书失败（code=%s），已保留在统一队列，继续下一本\n" % (finished, tot, code))
                self.queue.put(("batch_book_done", {
                    "current": finished, "total": tot, "book": book,
                    "code": code, "success": success, "failed": len(failed),
                }))
                current_book_started = False
                self.active_download_book_id = ""
                with lock:
                    more = bool(self._batch_pending)
                if more:
                    wait_s = max(1.0, float(common[5] or 0.0))
                    if rate_limited:
                        # v4.19.1：被限流时不要马上下载下一本（只会继续被拒、甚至延长限流）
                        wait_s = RATE_LIMIT_COOLDOWN_S
                        self._post_log("[batch] 被微信读书限流，暂停 %d 分钟后再继续下一本（可随时点“停止”）。\n"
                                       % (wait_s // 60))
                    deadline = time.time() + wait_s
                    while time.time() < deadline:
                        if self.skip_event.is_set():
                            with lock:
                                jump_pending = bool(self._jump_interrupt_book)
                            if not jump_pending:
                                self.skip_event.clear()
                        _check_gui_cancel()
                        time.sleep(min(0.2, max(0.0, deadline - time.time())))
        except KeyboardInterrupt:
            cancelled = True
            # 正在下载的书保留断点并标为“已停止”；尚未开始的书本来就是 queued，保持不变。
            if current_book_started and current is not None:
                book = current[0]
                if self.download_tasks.get(book) is not None and book not in self.batch_excluded_ids:
                    failed.append((book, 130))
                    self.queue.put(("task_status", {
                        "book": book, "status": "stopped", "code": 130, "error": "用户停止任务",
                    }))
            self._post_log("\n  ⏸ 批量任务已停止；正在下载的书保留断点，尚未开始的任务继续保留为待下载。\n")
        finally:
            self.active_download_book_id = ""
            self._batch_current_config = None
            with lock:
                remaining = len(self._batch_pending)
                self._batch_pending = []
                self._jump_interrupt_book = ""
            _clear_gui_thread_control()
            final_code = 130 if cancelled else (0 if not failed else 2)
            self.queue.put(("done", {
                "code": final_code,
                "cancelled": cancelled,
                "list_only": False,
                "batch": True,
                "total": finished + remaining + (1 if cancelled and current_book_started else 0),
                "success": success,
                "failed": len(failed),
                "excluded": excluded,
                "failed_items": failed,
                "out_root": common[1],
            }))

    # ── 插队（v4.18.6）──
    def _batch_running(self) -> bool:
        return bool(self.worker and self.worker.is_alive() and self.batch_mode)

    def _sync_batch_pending(self) -> None:
        """v4.18.8：让正在运行的批量下载始终按“下载队列表格”的顺序取下一本。

        队列表格（持久队列 items 的顺序）是唯一的顺序来源：拖动排序、插队、运行中新加入、
        删除/剔除、重试失败之后都会调用这里，用当前顺序重建待下载清单。
        """
        if not self._batch_running() or self._batch_template is None:
            return
        with self._batch_lock:
            old = {_norm_book_id(b): c for b, c in self._batch_pending}
            active = _norm_book_id(self.active_download_book_id) if self.active_download_book_id else ""
            interrupted = self._jump_interrupt_book
            pending = []
            for row in self.download_tasks.items:
                bid = str(row.get("book_id") or "")
                if not bid or bid in self.batch_excluded_ids:
                    continue
                if bid == interrupted:
                    # 被插队打断的书：排在插队书之后，从断点续传（不“全部重下”）
                    base = self._batch_current_config or self._batch_template
                    pending.append((bid, self._book_config(base, bid, fresh=False)))
                elif row.get("status") == "queued" and bid != active:
                    cfg = old.get(bid) or self._book_config(self._batch_template, bid)
                    pending.append((bid, cfg))
            self._batch_pending = pending

    def _queue_jump(self, book_id: str, interrupt: bool) -> None:
        """让某本书插队：移到队列第一位。

        interrupt=True：立即下载——当前书暂停（保留断点）并排在第二位，之后从断点继续；
        interrupt=False：设为下一本——当前书下完后先下这本。
        未在运行时：移到队首；interrupt=True 时立即开始队列。
        """
        bid = _norm_book_id(book_id)
        row = self.download_tasks.get(bid)
        if row is None:
            return
        if row.get("status") in ("failed", "stopped", "completed"):
            self.download_tasks.mark(bid, "queued")
        title = str(row.get("title") or bid)
        if not self._batch_running():
            self.download_tasks.move_to_front(bid)
            self._refresh_download_queue_ui()
            if interrupt and not (self.worker and self.worker.is_alive()):
                self._append_log("[queue] 立即下载：《%s》排到队首并开始队列。\n" % title)
                self._start_persistent_queue(source="插队下载")
            else:
                self._append_log("[queue] 《%s》已移到队首。\n" % title)
            return
        cur = self.active_download_book_id
        cur_id = _norm_book_id(cur) if cur else ""
        do_interrupt = bool(interrupt and cur_id and cur_id != bid)
        if do_interrupt:
            with self._batch_lock:
                self._jump_interrupt_book = cur_id
            self.download_tasks.move_to_front(cur_id)      # 被打断的书排第二
        self.download_tasks.move_to_front(bid)             # 插队书排第一
        self._refresh_download_queue_ui()                  # 刷新表格并同步待下载清单
        if do_interrupt:
            # 若处于暂停，先放行，使跳过信号能在检查点生效
            self.pause_event.clear()
            self.paused = False
            if hasattr(self, "pause_btn"):
                self.pause_btn.configure(text="暂停")
            self.skip_event.set()
            self.status_var.set("插队：正在暂停当前书…")
            self._append_log("[queue] 插队：暂停当前书（保留断点），先下载《%s》；之后继续当前书。\n" % title)
        else:
            self._append_log("[queue] 《%s》设为下一本下载。\n" % title)

    def _validate_inputs(self):
        from tkinter import messagebox
        book = self.book_var.get().strip()
        if not book:
            messagebox.showwarning("缺少书籍", "请输入微信读书 bookId、Reader 链接或分类页链接。")
            return None
        common = self._validate_common_inputs()
        if not common:
            return None
        return (book,) + common

    def _start_single_job(self, book: str, list_only: bool = False, source: str = "单本输入",
                          common=None, track_retry: bool = False) -> None:
        """启动一个确定 bookId/链接的单本任务；供普通输入和智能队列共同调用。"""
        if self.worker and self.worker.is_alive():
            return
        if common is None:
            common = self._validate_common_inputs()
        if not common:
            return
        cookie, out, limit, skip, sleep_s, chapter_sleep = common
        os.makedirs(out, exist_ok=True)
        config = self._make_job_config(book, common, list_only)
        config = self._book_config(config, config.book)

        if not list_only:
            self._enqueue_download_refs([book], source=source or "单本输入")
            bid = parse_book_ref(str(book)) or str(book).strip()
            if getattr(self, "_enqueue_cancelled", False) or bid in (getattr(self, "_enqueue_skipped", set()) or set()):
                return
            try:
                self.download_tasks.mark(bid, "running")
                self._refresh_download_queue_ui()
            except Exception:
                pass
        self.smart_single_ref = str(book).strip() if (track_retry and not list_only) else ""
        self.cancel_event.clear()
        self.pause_event.clear()
        self.skip_event.clear()
        self.paused = False
        self.progress_var.set(0)
        self.status_var.set("读取目录…" if list_only else "正在下载…")
        self.current_book_id = parse_book_ref(str(book)) or str(book).strip()
        if not list_only:
            self._reset_download_detail(self.current_book_id, "")
        self.current_book_var.set(("正在读取目录：" if list_only else "正在读取书籍信息：") + str(book).strip())
        self.batch_stats_var.set("批量统计：—")
        self.batch_mode = False
        self._set_running_controls(True)
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("开始：%s%s\n" % (book, ("（%s）" % source) if source else ""))

        self.worker = threading.Thread(target=self._worker_run, args=(config, list_only), daemon=True)
        self.worker.start()

    def _start_list_only_aux(self, book: str, common) -> None:
        """正文下载进行中也可独立读取另一书的目录。"""
        from tkinter import messagebox
        if self._aux_running("catalog"):
            messagebox.showinfo("正在读取目录", "已有目录读取任务正在后台运行，请稍候。", parent=self.root)
            return
        cookie = str(common[0] or "")
        bid = str(parse_book_ref(str(book)) or str(book)).strip()
        if not bid.isdigit():
            messagebox.showwarning("无法识别书籍", "请输入有效的微信读书 bookId 或 Reader 链接。", parent=self.root)
            return
        self._append_log("[catalog] 后台读取目录：bookId=%s；当前正文下载不会暂停。\n" % bid)
        self._start_aux_thread("catalog", self._worker_list_catalog, args=(bid, cookie))

    def _worker_list_catalog(self, book_id: str, cookie_file: str) -> None:
        _set_gui_thread_control(None, None, None)
        try:
            client = WeReadClient(cookie_file if cookie_file and os.path.isfile(cookie_file) else None, None)
            reader_url = ROOT + "/web/reader/" + weread_e(book_id)
            page = client.get_text(reader_url, referer=ROOT + "/")
            title = book_id
            author = ""
            try:
                state_obj = extract_initial_state(page)
                reader = state_obj.get("reader", {}) if isinstance(state_obj, dict) else {}
                info = reader.get("bookInfo", {}) if isinstance(reader, dict) else {}
                if isinstance(info, dict):
                    title = str(info.get("title") or title)
                    author = str(info.get("author") or "")
            except Exception:
                pass
            record, chapters = fetch_catalog(client, book_id, reader_url)
            chapters = readable_chapters(chapters)
            book_obj = (record.get("book", {}) if isinstance(record, dict) else {}) or {}
            title = str(book_obj.get("title") or (record.get("title") if isinstance(record, dict) else "") or title)
            author = str(book_obj.get("author") or (record.get("author") if isinstance(record, dict) else "") or author)
            self.queue.put(("catalog_result", {
                "book_id": book_id, "title": title, "author": author,
                "chapters": [{"index": i, "title": c.title, "level": c.level, "words": c.words}
                             for i, c in enumerate(chapters, 1)]
            }))
        except Exception as exc:
            self.queue.put(("catalog_error", {"book_id": book_id, "error": str(exc)}))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("catalog_done", None))

    def _start_job(self, list_only: bool) -> None:
        """统一入口：下载任务全部进入持久化队列；“读取目录”仍是只读单本操作。"""
        if self.worker and self.worker.is_alive() and not list_only:
            return

        douban_url = _normalize_douban_booklist_url(self.book_var.get())
        if douban_url:
            self._start_douban_fetch(douban_url)
            return
        category_url = _normalize_category_url(self.book_var.get())
        if category_url:
            self._start_category_fetch(category_url)
            return

        if list_only:
            v = self._validate_inputs()
            if not v:
                return
            book, cookie, out, limit, skip, sleep_s, chapter_sleep = v
            common = (cookie, out, limit, skip, sleep_s, chapter_sleep)
            if self._download_running():
                self._start_list_only_aux(book, common)
            else:
                self._start_single_job(book, True, source="单本目录", common=common)
            return

        current = self.book_var.get().strip()
        if current:
            refs, invalid = _parse_batch_book_refs(current)
            if refs:
                self._enqueue_download_refs(refs, source="单本输入")
            elif invalid:
                from tkinter import messagebox
                messagebox.showwarning("无法识别书籍", "请输入有效的微信读书 bookId 或 Reader 链接。")
                return

        refs = self.download_tasks.refs(("queued",))
        if not refs:
            from tkinter import messagebox
            messagebox.showwarning("没有待下载任务", "请输入书籍链接/ID，或先通过剪贴板、书架、分类页加入下载队列。")
            return
        self._append_log("\n[queue] ‘开始下载’启动统一持久化队列：%d 本。\n" % len(refs))
        self._start_persistent_queue(source="开始下载")

    def _worker_run(self, config: DownloadConfig, list_only: bool) -> None:
        import traceback
        code = 1
        cancelled = False
        error_text = ""
        try:
            res = download_book(config, _GuiReporter(self.queue), self._job_control())
            code = res.code
            if code == 0 and not list_only:
                bid = str(res.book_id or "")
                self._record_downloaded(res, config, str((self.download_tasks.get(bid) or {}).get("source") or ""))
        except (KeyboardInterrupt, SkipCurrentBook):
            cancelled = True
            self._post_log("\n  ⏸ 已停止。当前断点工作区已保留，可稍后继续。\n")
            code = 130
        except WeReadError as exc:
            self._post_log("\n[错误][%s] %s\n" % (exc.category, str(exc)))
            error_text = "[%s] %s" % (exc.category, str(exc))
            code = 1
        except Exception:
            self._post_log("\n[错误][程序内部错误]\n" + traceback.format_exc() + "\n")
            code = 1
        finally:
            self.queue.put(("done", {"code": code, "cancelled": cancelled, "list_only": list_only,
                                     "error": error_text}))

    def _record_downloaded(self, res, config, source: str = "") -> None:
        """v4.22：下载成功的书记入“已下载书库”（下载线程里调用；失败只记日志）。"""
        lib = getattr(self, "downloaded_library", None)
        if lib is None or not getattr(res, "book_id", ""):
            return
        try:
            from ..library import describe
            paths = list(res.epub_paths or ([res.epub_path] if res.epub_path else []))
            rec = lib.record(res.book_id, title=res.title, author=res.author, presets=config.preset,
                             epub_paths=paths, out_dir=config.out_root, source=source)
            self.downloaded_library_ids.add(str(rec["book_id"]))
            if int(rec.get("count") or 1) > 1:
                self._post_log("[书库] 已更新记录：%s\n" % describe(rec))
            else:
                self._post_log("[书库] 已记入已下载书库。\n")
        except Exception as exc:
            self._post_log("[书库] 记录失败（不影响 EPUB）：%s\n" % exc)

    def _stop_job(self) -> None:
        if self.worker and self.worker.is_alive():
            self.pause_event.clear()
            self.paused = False
            self.cancel_event.set()
            self.status_var.set("正在停止…")
            self.stop_btn.configure(state="disabled")
            self._append_log("\n[GUI] 已请求停止；当前网络请求结束后停止。\n")

    # ── 下载进度事件（来自 _GuiReporter；替代旧版对日志文字的正则解析）──
    def _evt_dl_meta(self, meta) -> None:
        book_id, title = str(meta.book_id), str(meta.title or "")
        self.current_book_id = book_id
        if self.download_detail_book_id != book_id:
            self._reset_download_detail(book_id, title)
        else:
            self.download_detail_summary_var.set("当前：《%s》" % title)
        self.download_detail_total = int(meta.chapter_count or 0)
        self._dl_finished = set()
        try:
            self.download_tasks.update_title(book_id, title)
            self._refresh_download_queue_ui()
        except Exception:
            pass
        if self.batch_mode:
            self.batch_book_titles[book_id] = title
            self.current_book_var.set("正在下载 [%d/%d]：《%s》" % (
                self.batch_current or 1, self.batch_total or 1, title))
        else:
            self.current_book_var.set("正在下载：《%s》" % title)

    def _evt_dl_chapter(self, ev) -> None:
        self._update_download_detail_chapter(
            ev.index, ev.total, ev.title, _CHAPTER_STATUS_TEXT.get(ev.status, ev.status))
        finished = getattr(self, "_dl_finished", None)
        if finished is None:
            finished = self._dl_finished = set()
        if ev.status != CH_START:
            finished.add(ev.index)
        total = int(ev.total or 0)
        if not total:
            return
        cur = len(finished)
        if self.batch_mode and self.batch_total and self.batch_current:
            frac = (self.batch_current - 1) + (cur / float(total))
            self.progress_var.set(frac * 100.0 / self.batch_total)
            self.status_var.set("批量 %d/%d · 章节 %d/%d" % (
                self.batch_current, self.batch_total, cur, total))
        else:
            self.progress_var.set(cur * 100.0 / total)
            self.status_var.set("进度 %d/%d" % (cur, total))

    def _evt_dl_epub(self, ev) -> None:
        self.last_epub = str(ev.path or "")
        self.progress_var.set(100)
        # v4.18.4：记住每本书的 EPUB 位置，供下载队列右键“打开所在目录”使用
        bid = str(getattr(ev, "book_id", "") or self.current_book_id or "")
        if bid and self.last_epub:
            try:
                self.download_tasks.set_epub_path(bid, self.last_epub)
            except Exception:
                pass

    def _batch_eta_text(self, pending: int) -> str:
        started = getattr(self, "_batch_started_at", 0) or 0
        done = int(self.batch_current or 0)
        if not started or done <= 0 or pending <= 0:
            return ""
        per_book = (time.time() - started) / done
        left = int(per_book * pending)
        if left < 60:
            return "预计还需不到 1 分钟"
        h, m = divmod(left // 60, 60)
        return "预计还需 %s%d 分钟" % (("%d 小时 " % h) if h else "", m)

    def _set_title_progress(self, prefix: str) -> None:
        from ..config import APP_VERSION
        try:
            self.root.title("%s微信读书 EPUB 下载器 v%s" % (prefix, APP_VERSION))
        except Exception:
            pass

    def _failure_breakdown(self, book_ids) -> str:
        """失败原因按类别汇总（v4.21）：如“登录状态失效 2 本、无阅读权限 3 本”。"""
        import re as _re
        counts = {}
        for bid in book_ids:
            err = str((self.download_tasks.get(str(bid)) or {}).get("last_error") or "")
            m = _re.match(r"^\[([^\]]{1,20})\]", err)
            cat = m.group(1) if m else ("部分章节失败" if "code=2" in err or "部分章节" in err else "其它")
            counts[cat] = counts.get(cat, 0) + 1
        return "、".join("%s %d 本" % (k, v) for k, v in sorted(counts.items(), key=lambda kv: -kv[1]))

    def _notify_batch_done(self, title: str, text: str) -> None:
        """批量下载结束：托盘气泡 + 窗口不在前台时闪烁任务栏（v4.21）。"""
        tray = getattr(self, "tray_icon", None)
        if tray is not None:
            try:
                tray.notify(title, text)
            except Exception:
                pass
        try:
            from .platform import flash_taskbar
            flash_taskbar(self.root)
        except Exception:
            pass

    def _job_done(self, result) -> None:
        self._set_running_controls(False)
        self._set_title_progress("")
        is_batch = bool(result.get("batch"))
        if is_batch:
            total = int(result.get("total") or self.batch_total or 0)
            success = int(result.get("success") or 0)
            failed = int(result.get("failed") or 0)
            excluded = int(result.get("excluded") or 0)
            raw_items = list(result.get("failed_items") or [])
            removed_ids = set(self.removed_during_batch_ids)
            removed_running = sum(1 for book, _code in raw_items if str(book) in removed_ids)
            if removed_running:
                excluded += removed_running
                failed = max(0, failed - removed_running)
            items = [(book, code) for book, code in raw_items if str(book) not in removed_ids]
            effective_total = max(0, total - excluded)
            skipped_count = sum(1 for _book, code in items if int(code or 0) == 125)
            stopped_count = sum(1 for _book, code in items if int(code or 0) == 130)
            real_failed = max(0, failed - skipped_count - stopped_count)
            retry_refs = list(dict.fromkeys(str(book).strip() for book, _code in items if str(book).strip()))
            # v3.7：失败/停止状态以统一队列为准；旧 retry 文件仅作为向后兼容备份。
            for book, code in items:
                try:
                    stop_code = int(code or 0) in (125, 130)
                    # 失败原因以工作线程记录的具体原因为准（如“[无阅读权限] …”），不要被通用文字覆盖。
                    known = str((self.download_tasks.get(str(book)) or {}).get("last_error") or "")
                    self.download_tasks.mark(
                        str(book),
                        "stopped" if stop_code else "failed",
                        code=code,
                        error=("用户跳过当前书籍" if int(code or 0) == 125 else
                               "用户停止任务" if int(code or 0) == 130 else
                               known or "下载失败（code=%s）" % code))
                except Exception:
                    pass
            self._refresh_download_queue_ui()
            self._save_batch_retry_refs(retry_refs, result.get("out_root"))

            # 主界面永久保留本轮统计；完成后用户无需翻日志即可看到结果。
            self.batch_stats_var.set("批量统计：执行 %d｜成功 %d｜失败 %d｜跳过 %d｜剔除 %d" % (
                effective_total, success, real_failed, skipped_count, excluded))
            if result.get("cancelled"):
                remaining_refs = self.download_tasks.refs(("queued", "failed", "stopped"))
                self.status_var.set("批量已停止 · 待继续%d" % len(remaining_refs))
                self.current_book_var.set("批量下载已停止（队列已保存，可继续）")
                if remaining_refs:
                    self._append_log(
                        "\n[queue] 当前仍有 %d 本待下载/失败/停止任务；可点‘开始队列’或‘重试失败’继续。\n"
                        % len(remaining_refs))
            elif failed:
                self.status_var.set("批量完成 · 成功%d 失败%d 跳过%d" % (success, real_failed, skipped_count))
                self.current_book_var.set("批量下载完成：成功 %d 本，失败 %d 本，跳过 %d 本" % (
                    success, real_failed, skipped_count))
                self.progress_var.set(100)
                if items:
                    self._append_log("\n[batch] 失败清单（已保存；点击‘重试失败’自动断点续传）：\n")
                    for book, code in items:
                        title = self.batch_book_titles.get(str(book), "")
                        name = ("《%s》 / %s" % (title, book)) if title else str(book)
                        self._append_log("  - %s (code=%s)\n" % (name, code))
                    self._append_log("[batch] 待续传队列：%s\n" % self._batch_retry_path(result.get("out_root")))
            else:
                self._save_batch_retry_refs([], result.get("out_root"))
                self.status_var.set("批量完成 · %d/%d" % (success, total))
                self.current_book_var.set("批量下载完成：全部 %d 本成功" % total)
                self.progress_var.set(100)

            # 批量统计同时写入日志，并在完成时弹出一次摘要窗口。
            rate = (success * 100.0 / effective_total) if effective_total else 0.0
            queued_remaining = self.download_tasks.refs(("queued",))
            self._append_log("\n" + "=" * 72 + "\n")
            self._append_log("[batch] 下载统计：计划 %d 本｜实际执行 %d 本｜成功 %d 本｜失败 %d 本｜跳过 %d 本｜剔除 %d 本｜成功率 %.1f%%\n" % (
                total, effective_total, success, real_failed, skipped_count, excluded, rate))
            if failed and items:
                self._append_log("[batch] 异常/跳过书籍：\n")
                for book, code in items:
                    title = self.batch_book_titles.get(str(book), "")
                    name = ("《%s》 (bookId=%s)" % (title, book)) if title else ("bookId=%s" % book)
                    state_name = "跳过" if int(code or 0) == 125 else ("停止" if int(code or 0) == 130 else "失败")
                    self._append_log("  • %s，%s，code=%s\n" % (name, state_name, code))

            failed_real_ids = [str(book) for book, code in items if int(code or 0) not in (125, 130)]
            breakdown = self._failure_breakdown(failed_real_ids) if failed_real_ids else ""
            if breakdown:
                self._append_log("[batch] 失败原因：%s\n" % breakdown)
            if not result.get("cancelled"):
                self._notify_batch_done(
                    "批量下载完成", "成功 %d 本，失败 %d 本%s" % (
                        success, real_failed, ("（%s）" % breakdown) if breakdown else ""))
            if not result.get("cancelled") and not queued_remaining:
                try:
                    from tkinter import messagebox
                    summary = "批量下载完成\n\n计划：%d 本\n实际执行：%d 本\n成功：%d 本\n失败：%d 本\n跳过：%d 本\n剔除：%d 本\n成功率：%.1f%%" % (
                        total, effective_total, success, real_failed, skipped_count, excluded, rate)
                    if failed and items:
                        rows = []
                        for book, code in items[:12]:
                            title = self.batch_book_titles.get(str(book), "")
                            state_name = "跳过" if int(code or 0) == 125 else ("停止" if int(code or 0) == 130 else "失败")
                            if title:
                                rows.append("• 《%s》 (bookId=%s, %s, code=%s)" % (title, book, state_name, code))
                            else:
                                rows.append("• bookId=%s (%s, code=%s)" % (book, state_name, code))
                        if len(items) > 12:
                            rows.append("• ……另 %d 本" % (len(items) - 12))
                        summary += "\n\n异常/跳过列表：\n" + "\n".join(rows)
                        if breakdown:
                            summary += "\n\n失败原因：" + breakdown
                        summary += "\n\n可点击‘重试失败’从断点继续。"
                        messagebox.showwarning("批量下载统计", summary, parent=self.root)
                    else:
                        messagebox.showinfo("批量下载统计", summary, parent=self.root)
                except Exception:
                    pass

            self.batch_mode = False
            self.batch_active_refs = set()
            self.batch_excluded_ids.clear()
            self.removed_during_batch_ids.clear()
            self.remove_after_skip_ids.clear()
            self.current_book_id = ""
            self.active_download_book_id = ""
            if not result.get("cancelled") and queued_remaining:
                self._append_log("[queue] 下载期间新增了 %d 本待下载任务，当前批次结束后自动继续。\n" % len(queued_remaining))
                self.status_var.set("发现运行中追加任务 · 即将继续 %d 本" % len(queued_remaining))
                self.root.after(180, lambda: self._start_persistent_queue(source="运行中追加"))
            return

        self.batch_mode = False
        # v3.7：若仍有直接单本流程（主要用于兼容调用），状态也写回统一队列。
        if not result.get("list_only") and self.current_book_id:
            try:
                if result.get("cancelled"):
                    self.download_tasks.mark(self.current_book_id, "stopped", code=130, error="用户停止任务")
                elif result.get("code") == 0:
                    self.download_tasks.mark(self.current_book_id, "completed", code=0)
                else:
                    self.download_tasks.mark(
                        self.current_book_id, "failed", code=result.get("code"),
                        error=str(result.get("error") or "") or "下载失败（code=%s）" % result.get("code"))
                self._refresh_download_queue_ui()
            except Exception:
                pass
        # v3.0：自动探测单本虽然走单本 UI，但失败/停止时仍进入统一“重试失败”队列，
        # 避免从待下载队列消费后因异常而丢失。成功则从历史重试队列中移除该书。
        smart_ref = str(getattr(self, "smart_single_ref", "") or "").strip()
        if smart_ref and not result.get("list_only"):
            retry_refs = self._load_batch_retry_refs()
            if result.get("cancelled") or result.get("code") != 0:
                if smart_ref not in retry_refs:
                    retry_refs.append(smart_ref)
                self._save_batch_retry_refs(retry_refs)
                self._append_log("\n[smart] 自动探测单本未完成，已加入‘重试失败’：%s\n" % smart_ref)
            elif smart_ref in retry_refs:
                self._save_batch_retry_refs([x for x in retry_refs if x != smart_ref])
            self.smart_single_ref = ""
        if result.get("cancelled"):
            self.status_var.set("已停止，可断点续传")
            self.current_book_var.set("当前任务已停止，可稍后续传")
        elif result.get("code") == 0:
            self.status_var.set("目录读取完成" if result.get("list_only") else "下载完成")
            if result.get("list_only"):
                self.current_book_var.set("目录读取完成")
            else:
                shown = self.current_book_var.get()
                if shown.startswith("正在下载："):
                    self.current_book_var.set(shown.replace("正在下载：", "下载完成：", 1))
                else:
                    self.current_book_var.set("下载完成")
                self.progress_var.set(100)
        elif result.get("code") == 2:
            self.status_var.set("部分章节失败，可重试续传")
            self.current_book_var.set("当前书籍部分章节失败，可重试续传")
        elif "[无阅读权限]" in str(result.get("error") or ""):
            reason = str(result.get("error")).split("原因：", 1)[-1]
            self.status_var.set("无阅读权限，详见日志")
            self.current_book_var.set("无法下载完整内容：" + reason[:80])
        else:
            self.status_var.set("运行失败，请查看日志")
            self.current_book_var.set("当前书籍下载失败，请查看日志")
        self.current_book_id = ""

    # ── 事件处理器（由 app._poll_queue 分发）──
    def _evt_done(self, payload) -> None:
        self._job_done(payload)

    def _evt_batch_book_start(self, payload) -> None:
        self.batch_current = int(payload.get("current") or 0)
        self.batch_total = int(payload.get("total") or self.batch_total or 0)
        self.current_book_id = str(payload.get("book") or "").strip()
        known_title = self.batch_book_titles.get(self.current_book_id, "")
        self._reset_download_detail(self.current_book_id, known_title)
        if known_title:
            self.current_book_var.set("正在下载 [%d/%d]：《%s》" % (
                self.batch_current, self.batch_total, known_title))
        else:
            self.current_book_var.set("正在下载 [%d/%d]：bookId %s（正在读取书名）" % (
                self.batch_current, self.batch_total, self.current_book_id))
        self.status_var.set("批量 %d/%d · 准备中" % (self.batch_current, self.batch_total))
        pending = max(0, self.batch_total - self.batch_success - self.batch_failed - self.batch_excluded)
        self.batch_stats_var.set("批量统计：总计 %d｜成功 %d｜失败 %d｜剔除 %d｜待处理 %d" % (
            self.batch_total, self.batch_success, self.batch_failed, self.batch_excluded, pending))
        if self.batch_total:
            self.progress_var.set((self.batch_current - 1) * 100.0 / self.batch_total)

    def _evt_batch_book_excluded(self, payload) -> None:
        book_id = str((payload or {}).get("book") or "")
        current = int((payload or {}).get("current") or 0)
        total = int((payload or {}).get("total") or self.batch_total or 0)
        self.batch_excluded = max(self.batch_excluded, int((payload or {}).get("excluded") or 0))
        pending = max(0, self.batch_total - self.batch_success - self.batch_failed - self.batch_excluded)
        self.batch_stats_var.set("批量统计：总计 %d｜成功 %d｜失败/跳过 %d｜剔除 %d｜待处理 %d" % (
            self.batch_total, self.batch_success, self.batch_failed, self.batch_excluded, pending))
        self._append_log("[queue] 批次执行时检测到任务已被剔除：%s（%d/%d）。\n" % (book_id, current, total))
        self._refresh_download_queue_ui()

    def _evt_batch_book_done(self, payload) -> None:
        self.batch_current = int(payload.get("current") or self.batch_current)
        self.batch_success = int(payload.get("success") or 0)
        self.batch_failed = int(payload.get("failed") or 0)
        book_id = str(payload.get("book") or self.current_book_id or "").strip()
        code = int(payload.get("code") or 0)
        title = self.batch_book_titles.get(book_id, "")
        result_word = "已完成" if code == 0 else ("已跳过" if code == 125 else "失败")
        if code == 125:
            for row in self.download_detail_rows.values():
                if row.get("status") == "当前":
                    row["status"] = "已跳过"
            self._refresh_download_detail_tree()
        elif code not in (0, 125):
            for row in self.download_detail_rows.values():
                if row.get("status") == "当前":
                    row["status"] = "失败"
            self._refresh_download_detail_tree()
        if title:
            self.current_book_var.set("%s [%d/%d]：《%s》" % (
                result_word, self.batch_current, self.batch_total, title))
        elif book_id:
            self.current_book_var.set("%s [%d/%d]：bookId %s" % (
                result_word, self.batch_current, self.batch_total, book_id))
        if self.batch_total:
            self.progress_var.set(self.batch_current * 100.0 / self.batch_total)
        pending = max(0, self.batch_total - self.batch_success - self.batch_failed - self.batch_excluded)
        self.batch_stats_var.set("批量统计：总计 %d｜成功 %d｜失败/跳过 %d｜剔除 %d｜待处理 %d" % (
            self.batch_total, self.batch_success, self.batch_failed, self.batch_excluded, pending))
        self.status_var.set("批量 %d/%d · 成功%d 异常/跳过%d" % (
            self.batch_current, self.batch_total, self.batch_success, self.batch_failed))
        # v4.21：窗口标题显示进度（最小化时任务栏上也能看到），并估算剩余时间
        eta = self._batch_eta_text(pending)
        if eta:
            self.batch_stats_var.set(self.batch_stats_var.get() + "｜" + eta)
        self._set_title_progress("[%d/%d] " % (self.batch_current, self.batch_total))
        self.current_book_id = ""

    def _evt_catalog_result(self, payload) -> None:
        bid = str((payload or {}).get("book_id") or "")
        title = str((payload or {}).get("title") or bid)
        chapters = list((payload or {}).get("chapters") or [])
        try:
            if bid and title:
                self.download_tasks.update_title(bid, title)
                self._refresh_download_queue_ui()
        except Exception:
            pass
        self._append_log("[catalog] 《%s》目录读取完成，共 %d 章。\n" % (title, len(chapters)))
        for ch in chapters:
            self._append_log("  %3s. %s (%s 字)\n" % (
                ch.get("index") or "", ch.get("title") or "", ch.get("words") or 0))
        self._show_catalog_result_window(payload or {})

    def _evt_catalog_error(self, payload) -> None:
        self._append_log("[catalog] 目录读取失败 bookId=%s：%s\n" % (
            str((payload or {}).get("book_id") or ""), str((payload or {}).get("error") or "")))
        try:
            from tkinter import messagebox
            messagebox.showerror("读取目录失败", str((payload or {}).get("error") or "未知错误"), parent=self.root)
        except Exception:
            pass

    def _evt_catalog_done(self, payload) -> None:
        self._finish_aux_thread("catalog")
