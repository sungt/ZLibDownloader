# -*- coding: utf-8 -*-
"""GUI：统一下载队列表格、下载详情面板、历史记录、后台书名解析。"""

from __future__ import annotations

import os
import re
import sys
import time
from typing import Any, Dict, Iterable, List, Optional

from ..client import WeReadClient
from ..config import ROOT
from ..control import _clear_gui_thread_control, _set_gui_thread_control
from ..epub import _epub_matches_book
from ..inputs import _parse_batch_book_refs
from ..protocol import parse_book_ref, weread_book_detail_url, weread_e
from ..reader import extract_initial_state
from ..sources.category import _normalize_category_url
from ..sources.douban import _normalize_douban_booklist_url
from ..sources.search import _decode_json_string_fragment
from .platform import fit_geometry, fit_minsize, _apply_window_icon

class QueueViewMixin:

    def _schedule_queue_title_resolution(self, book_ids: Iterable[str]) -> None:
        """新加入队列但尚无书名时，后台解析 Reader 元数据；不阻断正在下载的任务。"""
        todo = []
        for raw in book_ids:
            bid = str(parse_book_ref(str(raw)) or str(raw)).strip()
            if not bid.isdigit():
                continue
            row = self.download_tasks.get(bid) or {}
            if str(row.get("title") or "").strip():
                continue
            todo.append(bid)
        if not todo:
            return
        with self.title_resolve_lock:
            self.title_resolve_pending.update(todo)
        if not self._aux_running("titles"):
            cookie = str(self.cookie_var.get() or "").strip()
            self._start_aux_thread("titles", self._worker_resolve_queue_titles, args=(cookie,))

    def _worker_resolve_queue_titles(self, cookie: str = "") -> None:
        _set_gui_thread_control(None, None, None)
        try:
            cookie = str(cookie or "").strip()
            client = WeReadClient(cookie if cookie and os.path.isfile(cookie) else None, None)
            while True:
                with self.title_resolve_lock:
                    if not self.title_resolve_pending:
                        break
                    bid = sorted(self.title_resolve_pending)[0]
                    self.title_resolve_pending.discard(bid)
                title = ""
                try:
                    reader_url = ROOT + "/web/reader/" + weread_e(bid)
                    page = client.get_text(reader_url, referer=ROOT + "/")
                    try:
                        state = extract_initial_state(page)
                        reader = state.get("reader", {}) if isinstance(state, dict) else {}
                        info = reader.get("bookInfo", {}) if isinstance(reader, dict) else {}
                        if isinstance(info, dict) and str(info.get("bookId") or "") == bid:
                            title = str(info.get("title") or "").strip()
                    except Exception:
                        pass
                    if not title:
                        # 页面结构变化时，从 bookInfo 附近做一次保守兜底。
                        m = re.search(r'"bookId"\s*:\s*"?%s"?.{0,1500}?"title"\s*:\s*"((?:\\.|[^"\\])*)"' % re.escape(bid), page, re.S)
                        if m:
                            title = _decode_json_string_fragment(m.group(1)).strip()
                except Exception as exc:
                    self.queue.put(("log", "[queue] 后台读取书名失败 bookId=%s：%s\n" % (bid, str(exc)[:120])))
                if title:
                    self.queue.put(("queue_title", {"book_id": bid, "title": title}))
                time.sleep(0.05)
        finally:
            _clear_gui_thread_control()
            self.queue.put(("title_resolver_done", None))

    def _toggle_download_detail(self) -> None:
        self.download_detail_visible = not bool(self.download_detail_visible)
        paned = self.queue_paned
        if self.download_detail_visible:
            if str(self.download_detail_frame) not in paned.panes():
                paned.insert(0, self.download_detail_frame, weight=0)
            self.download_detail_toggle_btn.configure(text="下载详情 ◂")
            self._refresh_download_detail_tree()
            # 等布局完成后恢复上次拖动的宽度
            self.root.after_idle(lambda: self._apply_download_detail_width(self.download_detail_width))
        else:
            self._remember_download_detail_width()
            if str(self.download_detail_frame) in paned.panes():
                paned.forget(self.download_detail_frame)
            self.download_detail_toggle_btn.configure(text="下载详情 ▸")
        self._save_settings()

    # v4.18.5：详情面板宽度（分隔条位置）
    DETAIL_MIN_WIDTH = 200
    QUEUE_MIN_WIDTH = 320

    def _apply_download_detail_width(self, width: int) -> None:
        paned = self.queue_paned
        if str(self.download_detail_frame) not in paned.panes():
            return
        paned.update_idletasks()
        total = paned.winfo_width()
        upper = max(self.DETAIL_MIN_WIDTH, total - self.QUEUE_MIN_WIDTH) if total > 1 else int(width)
        try:
            paned.sashpos(0, max(self.DETAIL_MIN_WIDTH, min(int(width), upper)))
        except Exception:
            pass

    def _remember_download_detail_width(self) -> None:
        paned = getattr(self, "queue_paned", None)
        if paned is None or str(self.download_detail_frame) not in paned.panes():
            return
        try:
            pos = int(paned.sashpos(0))
        except Exception:
            return
        if pos < self.DETAIL_MIN_WIDTH:        # 拖得太窄：弹回最小宽度
            self._apply_download_detail_width(self.DETAIL_MIN_WIDTH)
            pos = self.DETAIL_MIN_WIDTH
        if pos != self.download_detail_width:
            self.download_detail_width = pos
            self._save_settings()

    def _reset_download_detail(self, book_id: str = "", title: str = "") -> None:
        self.download_detail_rows.clear()
        self.download_detail_total = 0
        self.download_detail_book_id = str(book_id or "")
        label = str(title or "").strip()
        if label:
            self.download_detail_summary_var.set("当前：《%s》" % label)
        elif book_id:
            self.download_detail_summary_var.set("当前：bookId %s" % book_id)
        else:
            self.download_detail_summary_var.set("尚未开始下载")
        self._refresh_download_detail_tree()

    def _update_download_detail_chapter(self, index: int, total: int, title: str, status: str) -> None:
        try:
            index = int(index)
            total = int(total)
        except Exception:
            return
        if index <= 0:
            return
        self.download_detail_total = max(self.download_detail_total, total)
        self.download_detail_rows[index] = {
            "index": index, "total": total, "title": str(title or "").strip(), "status": str(status or "待处理")
        }
        self.download_detail_summary_var.set(
            "章节进度：%d/%d · %s" % (index, total, str(title or "")[:36]))
        # v4.21：只更新这一行（以前每个章节事件都整表重建，几百章的书界面会卡顿）；面板隐藏时不动表格
        if not getattr(self, "download_detail_visible", False):
            self._detail_tree_dirty = True
            return
        if getattr(self, "_detail_tree_dirty", False):
            self._detail_tree_dirty = False
            self._refresh_download_detail_tree(current_index=index)
            return
        self._update_detail_row(index)

    _DETAIL_FILTERS = {
        "当前": {"当前"},
        "已完成": {"已完成", "断点跳过"},
        "失败/跳过": {"失败", "已跳过"},
    }

    def _update_detail_row(self, index: int) -> None:
        import bisect
        tree = getattr(self, "download_detail_tree", None)
        if tree is None:
            return
        row = self.download_detail_rows.get(index) or {}
        st = str(row.get("status") or "")
        filt = str(self.download_detail_filter_var.get() or "全部")
        iid = "ch_%05d" % index
        visible = not (filt in self._DETAIL_FILTERS and st not in self._DETAIL_FILTERS[filt])
        try:
            if not visible:
                if tree.exists(iid):
                    tree.delete(iid)
                return
            values = (index, st, row.get("title") or "")
            if tree.exists(iid):
                tree.item(iid, values=values)
            else:
                existing = [int(c[3:]) for c in tree.get_children("")]
                pos = bisect.bisect_left(existing, index)
                tree.insert("", pos if pos < len(existing) else "end", iid=iid, values=values)
            if self.download_detail_follow_var.get():
                tree.selection_set(iid)
                tree.focus(iid)
                tree.see(iid)
        except Exception:
            pass

    def _refresh_download_detail_tree(self, current_index: Optional[int] = None) -> None:
        tree = getattr(self, "download_detail_tree", None)
        if tree is None:
            return
        filt = str(self.download_detail_filter_var.get() or "全部")
        try:
            tree.delete(*tree.get_children(""))
        except Exception:
            return
        status_map = {
            "当前": {"当前"},
            "已完成": {"已完成", "断点跳过"},
            "失败/跳过": {"失败", "已跳过"},
        }
        for idx in sorted(self.download_detail_rows):
            row = self.download_detail_rows[idx]
            st = str(row.get("status") or "")
            if filt in status_map and st not in status_map[filt]:
                continue
            iid = "ch_%05d" % idx
            tree.insert("", "end", iid=iid, values=(idx, st, row.get("title") or ""))
        if current_index and self.download_detail_follow_var.get():
            iid = "ch_%05d" % int(current_index)
            try:
                if tree.exists(iid):
                    tree.selection_set(iid)
                    tree.focus(iid)
                    tree.see(iid)
            except Exception:
                pass

    def _queue_context_right_click(self, event):
        tree = self.download_queue_tree
        iid = tree.identify_row(event.y)
        if not iid:
            return "break"
        selected = set(tree.selection())
        if iid not in selected:
            tree.selection_set(iid)
        else:
            tree.focus(iid)
        self._queue_menu_anchor = self.download_queue_item_map.get(iid, "")
        self._build_queue_context_menu()
        try:
            self.queue_context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.queue_context_menu.grab_release()
            except Exception:
                pass
        return "break"

    def _exclude_selected_queue_tasks(self) -> None:
        """下载进行中也可把待下载项剔除；当前运行项则请求跳过并在停止后删除。"""
        from tkinter import messagebox
        tree = getattr(self, "download_queue_tree", None)
        if tree is None:
            return
        ids = [self.download_queue_item_map.get(iid, "") for iid in tree.selection()]
        ids = [x for x in ids if x]
        if not ids:
            return
        running, removable = [], []
        active_bid = str(getattr(self, "active_download_book_id", "") or "")
        for bid in ids:
            status = str((self.download_tasks.get(bid) or {}).get("status") or "")
            if status == "running" or bid == active_bid:
                running.append(bid)
            else:
                removable.append(bid)
        # v4.19.1：多项或包含正在下载的书时先确认（以前 Ctrl+A 再剔除会立刻清空整个队列）
        if len(ids) > 1 or running:
            names = [str((self.download_tasks.get(b) or {}).get("title") or b) for b in ids[:5]]
            text = "从下载队列剔除 %d 本书？\n\n%s%s" % (
                len(ids), "\n".join("· %s" % n for n in names), "\n……" if len(ids) > 5 else "")
            if running:
                text += "\n\n其中正在下载的书会先停止（断点保留）。"
            text += "\n\n剔除后可按 Ctrl+Z 撤销。"
            if not messagebox.askyesno("确认剔除", text, parent=self.root):
                return
        if removable and self._download_running():
            self.batch_excluded_ids.update(removable)
        undo = self.download_tasks.snapshot(removable) if removable else []
        removed = self.download_tasks.remove(removable) if removable else 0
        if removed:
            self._queue_undo = undo
        if running:
            if not self.batch_mode:
                messagebox.showinfo("当前任务正在运行", "当前单本下载不能直接删除；可先点击停止。", parent=self.root)
            else:
                self.remove_after_skip_ids.update(running)
                self.skip_event.set()
                self._append_log("[queue] 已请求跳过并剔除当前下载项：%s\n" % "、".join(running))
        if removed:
            self._append_log("[queue] 已剔除 %d 项（在队列里按 Ctrl+Z 可撤销）。\n" % removed)
            try:
                self.status_var.set("已剔除 %d 项 · Ctrl+Z 撤销" % removed)
            except Exception:
                pass
        self._refresh_download_queue_ui()

    def _undo_queue_remove(self, _event=None):
        """撤销最近一次剔除（v4.19.1）。"""
        undo = getattr(self, "_queue_undo", None)
        self._queue_undo = None
        if not undo:
            return "break"
        restored = self.download_tasks.restore(undo)
        for _i, row in undo:
            self.batch_excluded_ids.discard(str(row.get("book_id")))
        if restored:
            self._append_log("[queue] 已撤销剔除，恢复 %d 项。\n" % restored)
            try:
                self.status_var.set("已恢复 %d 项" % restored)
            except Exception:
                pass
        self._refresh_download_queue_ui()
        return "break"

    def _delete_key_remove(self, _event=None):
        self._exclude_selected_queue_tasks()
        return "break"

    def _add_input_to_queue(self) -> None:
        """把主输入框中的单本/多本加入统一队列；分类页进入选书流程。"""
        from tkinter import messagebox
        raw = self.book_var.get().strip()
        if not raw:
            messagebox.showinfo("没有输入", "请先输入微信读书 bookId/Reader/榜单链接，或豆瓣图书书单链接。")
            return
        douban_url = _normalize_douban_booklist_url(raw)
        if douban_url:
            self._start_douban_fetch(douban_url)
            return
        category_url = _normalize_category_url(raw)
        if category_url:
            self._start_category_fetch(category_url)
            return
        refs, invalid = _parse_batch_book_refs(raw)
        if not refs:
            messagebox.showwarning("无法识别", "没有解析到有效的微信读书 bookId / Reader 链接。")
            return
        added = self._enqueue_download_refs(refs, source="单本输入")
        if added:
            self._append_log("[queue] 已从输入框加入 %d 本。\n" % len(added))
            self.status_var.set("已加入队列 %d 本" % len(added))
        else:
            self.status_var.set("这些书已在队列中")
        if invalid:
            self._append_log("[queue] 已忽略 %d 条无法识别的输入。\n" % len(invalid))

    def _open_history_window(self) -> None:
        """显示持久化下载历史，可将历史项目重新加入队列。"""
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        win = tk.Toplevel(self.root)
        win.title("下载历史 - WeReadDownloader")
        fit_geometry(win, "1050x620")
        fit_minsize(win, 820, 480)
        win.transient(self.root)
        _apply_window_icon(win)
        frm = ttk.Frame(win, padding=10)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(0, weight=1)
        tree = ttk.Treeview(
            frm, columns=("time", "status", "title", "bookid", "source", "detail"),
            show="headings", selectmode="extended")
        for key, label, width in (
            ("time", "时间", 145), ("status", "结果", 90), ("title", "书名", 280),
            ("bookid", "bookId", 130), ("source", "来源", 150), ("detail", "详情", 230)):
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=80, stretch=(key in ("title", "detail")))
        sb = ttk.Scrollbar(frm, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

        iid_map: Dict[str, Dict[str, Any]] = {}
        def refresh():
            for iid in tree.get_children(""):
                tree.delete(iid)
            iid_map.clear()
            rows = list(reversed(self.download_history.items))
            for i, row in enumerate(rows):
                iid = "hist_%05d" % i
                iid_map[iid] = row
                ts = int(row.get("time") or 0)
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""
                status = self._queue_status_text(str(row.get("status") or ""))
                detail = str(row.get("error") or "")
                if not detail and row.get("code") not in (None, 0):
                    detail = "code=%s" % row.get("code")
                tree.insert("", "end", iid=iid, values=(
                    when, status, str(row.get("title") or "（未知书名）"),
                    str(row.get("book_id") or ""), str(row.get("source") or ""), detail))

        def requeue_selected():
            sel = list(tree.selection())
            if not sel:
                messagebox.showinfo("未选择", "请先选择要重新加入下载队列的历史项目。", parent=win)
                return
            refs = []
            title_map = {}
            for iid in sel:
                row = iid_map.get(iid) or {}
                bid = str(row.get("book_id") or "")
                if bid:
                    refs.append(bid)
                    title_map[bid] = str(row.get("title") or "")
            self._enqueue_download_refs(
                refs, source="历史记录重新加入", title_map=title_map,
                reactivate_completed=True, check_downloaded=False)
            self._append_log("[history] 已从历史记录重新加入 %d 本。\n" % len(refs))
            messagebox.showinfo("已加入", "已重新加入下载队列：%d 本。" % len(refs), parent=win)

        def clear_history():
            if not messagebox.askyesno("清空历史", "确认清空全部下载历史吗？\n不会删除 EPUB 或下载队列。", parent=win):
                return
            self.download_history.clear()
            refresh()

        tools = ttk.Frame(frm)
        tools.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(tools, text="历史记录最多保留最近 %d 条" % self.download_history.max_items).pack(side="left")
        ttk.Button(tools, text="关闭", command=win.destroy).pack(side="right")
        ttk.Button(tools, text="清空历史", command=clear_history).pack(side="right", padx=6)
        ttk.Button(tools, text="重新加入队列", command=requeue_selected).pack(side="right")
        refresh()

    # ---------------------------------------------------- 统一持久化下载队列 v3.7
    @staticmethod
    def _queue_status_text(status: str) -> str:
        return {
            "queued": "⏳ 待下载",
            "running": "⬇ 下载中",
            "completed": "✓ 已完成",
            "failed": "✗ 失败",
            "stopped": "⏸ 已停止",
        }.get(str(status), str(status))

    # ── v4.21：增量刷新 + 筛选 ──
    _QUEUE_FILTERS = {
        "待下载": ("queued",), "下载中": ("running",), "失败/停止": ("failed", "stopped"), "已完成": ("completed",),
    }

    def _queue_filter_active(self) -> bool:
        try:
            return (self.queue_filter_var.get() not in ("", "全部")) or bool(self.queue_search_var.get().strip())
        except Exception:
            return False

    def _clear_queue_filter(self) -> None:
        self.queue_filter_var.set("全部")
        self.queue_search_var.set("")
        self._refresh_download_queue_ui()

    def _queue_row_values(self, row) -> tuple:
        from ..presets import presets_label
        title = str(row.get("title") or "") or "（尚未读取书名）"
        detail = str(row.get("last_error") or "")
        if not detail and row.get("last_code") not in (None, 0):
            detail = "code=%s" % row.get("last_code")
        preset = str(row.get("preset") or "")
        status = str(row.get("status") or "")
        status_text = self._queue_status_text(status)
        if status in ("queued", "failed", "stopped") and str(row.get("book_id") or "") in getattr(
                self, "downloaded_library_ids", ()):
            status_text += "·下过"          # v4.22：此前已下载成功过（在已下载书库里）
        return (status_text, title,
                str(row.get("book_id") or ""), presets_label(preset) if preset else "",
                str(row.get("source") or ""), detail)

    def _rebuild_queue_rows(self, tree) -> None:
        """只增删改变化的行（以前每次都整表重建，队列大时明显卡顿）。iid 固定为 dq_<bookId>。"""
        statuses = None
        text = ""
        try:
            statuses = self._QUEUE_FILTERS.get(self.queue_filter_var.get())
            text = self.queue_search_var.get().strip().lower()
        except Exception:
            pass
        rows = []
        for row in self.download_tasks.items:
            bid = str(row.get("book_id") or "")
            if not bid:
                continue
            if statuses and str(row.get("status") or "") not in statuses:
                continue
            if text and text not in str(row.get("title") or "").lower() and text not in bid:
                continue
            rows.append(row)
        want = ["dq_%s" % str(r.get("book_id")) for r in rows]
        want_set = set(want)
        for iid in tree.get_children(""):
            if iid not in want_set:
                tree.delete(iid)
        self.download_queue_item_map.clear()
        for index, (iid, row) in enumerate(zip(want, rows)):
            values = self._queue_row_values(row)
            self.download_queue_item_map[iid] = str(row.get("book_id"))
            if tree.exists(iid):
                if tuple(str(v) for v in tree.item(iid, "values")) != values:
                    tree.item(iid, values=values)
            else:
                tree.insert("", index, iid=iid, values=values)
        if list(tree.get_children("")) != want:
            for index, iid in enumerate(want):
                tree.move(iid, "", index)
        try:
            total = len(self.download_tasks.items)
            self.queue_filter_hint_var.set(
                "显示 %d / %d 项（筛选中不能拖动排序）" % (len(rows), total) if self._queue_filter_active() else "")
        except Exception:
            pass

    def _queue_double_click(self, event=None):
        """双击已完成的书：在文件夹中定位 EPUB；其它状态：打开微信读书网页。"""
        tree = self.download_queue_tree
        iid = tree.identify_row(event.y) if event is not None else tree.focus()
        bid = self.download_queue_item_map.get(iid, "")
        if not bid:
            return None
        # v4.21.2：双击“预设”列 → 设置这本（或所选几本）的输出格式
        if event is not None and tree.identify_column(event.x) == "#4":
            sel = self._selected_queue_book_ids()
            self._open_queue_preset_dialog(sel if bid in sel else [bid])
            return "break"
        row = self.download_tasks.get(bid) or {}
        if row.get("status") == "completed":
            path = self._find_task_epub(bid)
            if path:
                reveal_in_file_manager(path)
                return "break"
        return None

    def _refresh_download_queue_ui(self) -> None:
        """刷新队列表格与所有依赖队列数量的按钮/状态。"""
        self.batch_pending_refs = self.download_tasks.refs(("queued",))
        # v4.18.8：队列表格顺序 = 下载顺序；任何变动后都同步给正在运行的批量下载
        self._sync_batch_pending()
        tree = getattr(self, "download_queue_tree", None)
        drag = getattr(self, "_queue_drag", None)
        if tree is not None and drag and drag.get("moving"):
            self._queue_refresh_deferred = True      # 拖动中不重建表格，松开后再刷新
            tree = None
        if tree is not None:
            try:
                self._rebuild_queue_rows(tree)
            except Exception:
                pass
        counts = self.download_tasks.counts()
        status_text = "下载队列：待下载 %d｜下载中 %d｜失败/停止 %d｜已完成 %d｜总计 %d" % (
            counts.get("queued", 0), counts.get("running", 0),
            counts.get("failed", 0) + counts.get("stopped", 0),
            counts.get("completed", 0), counts.get("total", 0))
        try:
            self.download_queue_status_var.set(status_text)
        except Exception:
            pass
        self._update_batch_button_text()
        if self.clipboard_watch_var.get():
            queued = counts.get("queued", 0)
            self.clipboard_watch_status_var.set(
                "剪贴板：监听中" if not queued else "剪贴板：队列待下载 %d 本" % queued)

    def _enqueue_download_refs(self, refs: List[str], source: str,
                               title_map: Optional[Dict[str, str]] = None,
                               reactivate_completed: bool = False,
                               check_downloaded: bool = True) -> List[str]:
        """所有入口统一调用：加入持久队列并去重。

        v4.22：其中有已下载书库里的书（且不在待下载/下载中）时先提示：跳过它们 / 仍然下载 / 取消。
        """
        clean: List[str] = []
        seen = set()
        for ref in refs:
            raw = str(ref or "").strip()
            if not raw:
                continue
            bid = parse_book_ref(raw) or raw
            if not str(bid).isdigit() or str(bid) in seen:
                continue
            clean.append(str(bid))
            seen.add(str(bid))
        self._enqueue_skipped = set()          # 供 _start_batch / _start_single_job 判断用户是否跳过
        self._enqueue_cancelled = False
        if check_downloaded and clean:
            active = set(self.download_tasks.refs(("queued", "running")))
            hits = self._library_hits([x for x in clean if x not in active])
            if hits:
                choice = self._ask_download_again(hits, len(clean), source)
                if choice == "cancel":
                    self._enqueue_cancelled = True
                    self._enqueue_skipped = set(hits)
                    self._append_log("[书库] 已取消加入：其中 %d 本此前下载过。\n" % len(hits))
                    return []
                if choice == "skip":
                    self._enqueue_skipped = set(hits)
                    clean = [x for x in clean if x not in hits]
                    self._append_log("[书库] 已跳过 %d 本此前下载过的书。\n" % len(hits))
                    if not clean:
                        self._refresh_download_queue_ui()
                        return []
                else:
                    reactivate_completed = True
                    self._append_log("[书库] %d 本此前下载过，按选择仍然重新下载。\n" % len(hits))
        before = set(self.download_tasks.refs(("queued",)))
        # 用户显式勾选“全部重下”时，允许把已完成项目重新激活；
        # 否则剪贴板重复复制/重复加入不会让已完成书再次下载。
        reactivate_completed = bool(reactivate_completed or self.fresh_var.get())
        self.download_tasks.add_many(
            clean, title_map=title_map or {}, source=source,
            reactivate_completed=reactivate_completed)
        after = set(self.download_tasks.refs(("queued",)))
        newly_ready = [x for x in clean if x in after and x not in before]
        self._refresh_download_queue_ui()
        # v4.16：即使正文正在下载，新入队任务也后台解析书名，不再长期显示“尚未读取书名”。
        self._schedule_queue_title_resolution(clean)
        return newly_ready

    def _start_persistent_queue(self, source: str = "统一下载队列") -> None:
        """运行持久化队列中所有 queued 项。"""
        from tkinter import messagebox
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在运行", "请等待当前任务结束，或先点击‘停止’。")
            return
        refs = self.download_tasks.refs(("queued",))
        if not refs:
            messagebox.showinfo("队列为空", "当前没有处于“待下载”状态的任务。")
            return
        title_map = {
            str(row.get("book_id")): str(row.get("title") or "")
            for row in self.download_tasks.items if row.get("book_id") in refs
        }
        self._start_batch(refs, source=source, title_map=title_map, queue_managed=True)

    def _copy_selected_queue_titles(self) -> None:
        tree = getattr(self, "download_queue_tree", None)
        if tree is None:
            return
        titles = []
        for iid in tree.selection():
            bid = self.download_queue_item_map.get(iid, "")
            row = self.download_tasks.get(bid) or {}
            title = str(row.get("title") or bid).strip()
            if title:
                titles.append(title)
        if not titles:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(titles))
            self.root.update_idletasks()
        except Exception:
            pass

    def _remove_selected_queue_tasks(self) -> None:
        self._exclude_selected_queue_tasks()


    def _clear_completed_queue_tasks(self) -> None:
        n = self.download_tasks.clear_completed()
        self._refresh_download_queue_ui()
        if n:
            self._append_log("[queue] 已从任务队列清理 %d 个已完成项目。\n" % n)

    def _select_all_queue_tasks(self, _event=None):
        tree = getattr(self, "download_queue_tree", None)
        if tree is not None:
            tree.selection_set(tree.get_children(""))
            tree.focus(tree.get_children("")[0] if tree.get_children("") else "")
        return "break"

    def _clear_all_queue_tasks(self) -> None:
        from tkinter import messagebox
        if not self.download_tasks.items:
            return
        if not messagebox.askyesno("清空下载队列", "确认清空下载队列中的全部任务吗？\n不会删除已经生成的 EPUB、历史记录或保存结果。"):
            return
        removed, running_kept = self.download_tasks.clear_all()
        self._refresh_download_queue_ui()
        self._append_log("[queue] 已一键清空 %d 个任务。\n" % removed)
        if running_kept:
            messagebox.showinfo("当前下载保留", "已清空其它任务；当前正在下载的 %d 个任务被保留。" % running_kept)

    # ── 事件处理器（由 app._poll_queue 分发）──
    def _evt_task_status(self, payload) -> None:
        book_id = str((payload or {}).get("book") or "").strip()
        status = str((payload or {}).get("status") or "").strip()
        if book_id and status:
            try:
                self.download_tasks.mark(
                    book_id, status,
                    code=(payload or {}).get("code"),
                    error=str((payload or {}).get("error") or ""))
                if status in ("completed", "failed", "stopped"):
                    row = self.download_tasks.get(book_id) or {}
                    self.download_history.add(
                        book_id=book_id,
                        title=str(row.get("title") or self.batch_book_titles.get(book_id, "")),
                        source=str(row.get("source") or ""),
                        status=status,
                        code=(payload or {}).get("code"),
                        error=str((payload or {}).get("error") or ""))
            except Exception as e:
                self._append_log("[queue] 更新任务状态失败：%s\n" % e)
            if status == "stopped" and book_id in self.remove_after_skip_ids:
                try:
                    self.download_tasks.remove([book_id])
                    self.remove_after_skip_ids.discard(book_id)
                    self.removed_during_batch_ids.add(book_id)
                    self._append_log("[queue] 当前书已跳过并从队列剔除：%s\n" % book_id)
                except Exception as exc:
                    self._append_log("[queue] 跳过后剔除失败：%s\n" % exc)
            self._refresh_download_queue_ui()

    def _evt_queue_title(self, payload) -> None:
        bid = str((payload or {}).get("book_id") or "")
        title = str((payload or {}).get("title") or "").strip()
        if bid and title:
            try:
                self.download_tasks.update_title(bid, title)
                self.batch_book_titles[bid] = title
                self._refresh_download_queue_ui()
            except Exception as exc:
                self._append_log("[queue] 更新后台书名失败：%s\n" % exc)

    def _evt_title_resolver_done(self, payload) -> None:
        self._finish_aux_thread("titles")
        with self.title_resolve_lock:
            has_more_titles = bool(self.title_resolve_pending)
        if has_more_titles:
            cookie = str(self.cookie_var.get() or "").strip()
            self._start_aux_thread("titles", self._worker_resolve_queue_titles, args=(cookie,))

    # ── 下载队列右键菜单（v4.18.4）──
    MAX_OPEN_PAGES = 10

    def _selected_queue_book_ids(self) -> List[str]:
        tree = getattr(self, "download_queue_tree", None)
        if tree is None:
            return []
        out = []
        for iid in tree.selection():
            bid = self.download_queue_item_map.get(iid, "")
            if bid and bid not in out:
                out.append(bid)
        return out

    def _build_queue_context_menu(self) -> None:
        menu = self.queue_context_menu
        menu.delete(0, "end")
        ids = self._selected_queue_book_ids()
        n = len(ids)
        menu.add_command(label="从队列剔除（%d 项）" % n, command=self._exclude_selected_queue_tasks)
        menu.add_command(label="复制书名", command=self._copy_selected_queue_titles)
        menu.add_separator()
        menu.add_command(label="打开微信读书网页" + ("（%d 本）" % n if n > 1 else ""),
                         command=self._open_selected_queue_weread_pages,
                         state="normal" if n else "disabled")
        anchor = getattr(self, "_queue_menu_anchor", "") or (ids[0] if ids else "")
        row = self.download_tasks.get(anchor) or {}
        status = row.get("status")
        # v4.18.6：暂停/继续当前下载、插队
        running = bool(self.worker and self.worker.is_alive())
        is_current = running and bool(anchor) and anchor == str(self.current_book_id or "")
        if status == "running" or is_current:
            menu.add_separator()
            menu.add_command(label="继续当前下载" if self.paused else "暂停当前下载",
                             command=self._pause_resume_job)
        elif status in ("queued", "failed", "stopped") and anchor:
            menu.add_separator()
            if self._batch_running():
                menu.add_command(label="插队：立即下载此书（当前书暂停，之后从断点继续）",
                                 command=lambda b=anchor: self._queue_jump(b, True))
                menu.add_command(label="设为下一本下载",
                                 command=lambda b=anchor: self._queue_jump(b, False))
            elif running:
                menu.add_command(label="移到队首", command=lambda b=anchor: self._queue_jump(b, False))
            else:
                menu.add_command(label="立即开始下载此书", command=lambda b=anchor: self._queue_jump(b, True))
                menu.add_command(label="移到队首", command=lambda b=anchor: self._queue_jump(b, False))
        if status == "completed":
            menu.add_command(label="打开所在目录（选中 EPUB）",
                             command=lambda bid=anchor: self._open_queue_task_folder(bid))
            # v4.21：换个预设重新打包。保留了 .resume 工作区时只重新打包，不重新下载
            has_ws = self._queue_workspace_exists(anchor)
            menu.add_command(
                label="重新打包（工作区还在，不重下）" if has_ws else "重新下载并打包（未保留工作区）",
                command=lambda bid=anchor: self._queue_repack(bid),
                state="disabled" if running else "normal")
        if n:
            # v4.21：单本输出预设（覆盖“下载环境”里的全局预设）
            # v4.21.2：在一个小窗口里一次性勾选多种格式（以前的子菜单每点一次就关闭）
            from ..presets import presets_label
            current = str(row.get("preset") or "")
            menu.add_separator()
            menu.add_command(label="输出格式…（%s：%s）" % ("%d 本" % n if n > 1 else "本书",
                                                      presets_label(current) if current else "跟随全局"),
                             command=self._open_queue_preset_dialog)
        menu.add_separator()
        menu.add_command(label="导出队列为文本…", command=self._export_queue)
        menu.add_command(label="从文本导入到队列…", command=self._open_batch_dialog)

    def _open_queue_preset_dialog(self, book_ids=None) -> None:
        """给所选的书指定输出格式：可同时勾选多种（v4.21.2）。"""
        from ..presets import parse_presets, preset_choices, presets_label
        tk, ttk = self.tk, self.ttk
        ids = list(book_ids or self._selected_queue_book_ids())
        if not ids:
            return
        first = self.download_tasks.get(ids[0]) or {}
        current = str(first.get("preset") or "")
        win = tk.Toplevel(self.root)
        win.title("输出格式 - %s" % (("%d 本书" % len(ids)) if len(ids) > 1 else (first.get("title") or ids[0])))
        win.transient(self.root)
        win.resizable(False, False)
        self._queue_preset_dialog = win
        frm = ttk.Frame(win, padding=14)
        frm.pack(fill="both", expand=True)
        mode = tk.StringVar(value="custom" if current else "global")
        global_label = presets_label(self.output_preset_var.get()) or "多看"
        chosen = parse_presets(current or self.output_preset_var.get())
        vars_ = {k: tk.BooleanVar(value=k in chosen) for k, _l in preset_choices()}
        boxes = []
        self._queue_preset_dialog_state = (mode, vars_)

        def sync_state(*_a):
            state = "normal" if mode.get() == "custom" else "disabled"
            for b in boxes:
                b.configure(state=state)
        ttk.Radiobutton(frm, text="跟随全局设置（当前：%s）" % global_label, value="global",
                        variable=mode, command=sync_state).grid(row=0, column=0, columnspan=4, sticky="w")
        ttk.Radiobutton(frm, text="单独指定（可多选，下载一次生成多个 EPUB）：", value="custom",
                        variable=mode, command=sync_state).grid(row=1, column=0, columnspan=4, sticky="w", pady=(8, 4))
        for i, (key, label) in enumerate(preset_choices()):
            b = ttk.Checkbutton(frm, text=label, variable=vars_[key])
            b.grid(row=2, column=i, sticky="w", padx=(24 if i == 0 else 10, 0))
            boxes.append(b)
        sync_state()
        msg = tk.StringVar(value="")
        ttk.Label(frm, textvariable=msg, foreground="#b00020").grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))

        def ok(_e=None):
            if mode.get() == "global":
                value = ""
            else:
                keys = [k for k, _l in preset_choices() if vars_[k].get()]
                if not keys:
                    msg.set("至少勾选一种格式，或选“跟随全局设置”。")
                    return
                value = ",".join(keys)
            win.destroy()
            self._set_queue_preset(value, ids)
        self._queue_preset_dialog_ok = ok
        btns = ttk.Frame(frm)
        btns.grid(row=4, column=0, columnspan=4, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="取消", command=win.destroy).pack(side="right")
        ttk.Button(btns, text="确定", command=ok).pack(side="right", padx=(0, 6))
        win.bind("<Return>", ok)
        win.bind("<Escape>", lambda _e: win.destroy())
        try:
            win.update_idletasks()
            x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_width()) // 2
            y = self.root.winfo_rooty() + (self.root.winfo_height() - win.winfo_height()) // 3
            win.geometry("+%d+%d" % (max(0, x), max(0, y)))
            win.grab_set()
        except Exception:
            pass

    def _set_queue_preset(self, preset: str, book_ids=None) -> None:
        ids = list(book_ids or self._selected_queue_book_ids())
        if not ids:
            return
        changed = self.download_tasks.set_preset(ids, preset)
        if changed:
            from ..presets import presets_label
            self._append_log("[queue] %d 本改用输出预设：%s\n" % (changed, presets_label(preset) if preset else "跟随全局"))
            # 正在运行的批次：待下载清单里已生成的配置作废，按新预设重建
            with self._batch_lock:
                self._batch_pending = [(b, c) for b, c in self._batch_pending if b not in set(ids)]
        self._refresh_download_queue_ui()

    def _queue_workspace_exists(self, book_id: str) -> bool:
        out_dir = self.out_var.get().strip()
        return bool(out_dir and book_id and os.path.isdir(os.path.join(out_dir, ".resume-%s" % book_id)))

    def _queue_repack(self, book_id: str) -> None:
        self.download_tasks.mark(book_id, "queued")
        self._append_log("[queue] 重新打包：%s（%s）\n" % (
            book_id, "工作区还在，只重新打包" if self._queue_workspace_exists(book_id) else "需要重新下载"))
        self._queue_jump(book_id, True)

    def _export_queue(self) -> None:
        """把队列导出为文本（每行：微信读书链接 + 制表符 + 书名 + 状态），可再用“批量添加”导入。"""
        from tkinter import filedialog, messagebox
        if not self.download_tasks.items:
            messagebox.showinfo("队列为空", "下载队列里没有任务。", parent=self.root)
            return
        path = filedialog.asksaveasfilename(
            parent=self.root, title="导出下载队列", defaultextension=".txt",
            initialfile="下载队列.txt", filetypes=[("文本文件", "*.txt")])
        if not path:
            return
        lines = []
        for row in self.download_tasks.items:
            bid = str(row.get("book_id") or "")
            url = weread_book_detail_url(bid, str(row.get("ref") or "")) or bid
            lines.append("%s\t%s\t%s" % (url, str(row.get("title") or ""), self._queue_status_text(str(row.get("status") or ""))))
        try:
            with open(path, "w", encoding="utf-8-sig", newline="\r\n") as fp:
                fp.write("\n".join(lines) + "\n")
            self._append_log("[queue] 已导出 %d 项到 %s\n" % (len(lines), path))
        except OSError as exc:
            messagebox.showerror("导出失败", str(exc), parent=self.root)

    def _open_selected_queue_weread_pages(self) -> None:
        import webbrowser
        from tkinter import messagebox
        ids = self._selected_queue_book_ids()
        if len(ids) > self.MAX_OPEN_PAGES:
            if not messagebox.askyesno(
                    "打开网页", "选中了 %d 本，只打开前 %d 本的网页？" % (len(ids), self.MAX_OPEN_PAGES),
                    parent=self.root):
                return
            ids = ids[:self.MAX_OPEN_PAGES]
        for bid in ids:
            row = self.download_tasks.get(bid) or {}
            url = weread_book_detail_url(bid, str(row.get("ref") or ""))
            if url:
                webbrowser.open(url, new=2)

    def _find_task_epub(self, book_id: str) -> str:
        """已完成任务的 EPUB：优先用完成时记录的路径；没有记录（旧版完成）或文件被移动时，
        在输出目录里按 EPUB 内的 bookId 标识查找。找不到返回空串。"""
        row = self.download_tasks.get(book_id) or {}
        path = str(row.get("epub_path") or "")
        if path and os.path.isfile(path):
            return path
        path = self._library_epub_path(book_id)          # v4.22：书库里记录的成品路径
        if path:
            try:
                self.download_tasks.set_epub_path(book_id, path)
            except Exception:
                pass
            return path
        out_dir = self.out_var.get().strip()
        if not out_dir or not os.path.isdir(out_dir):
            return ""
        title = str(row.get("title") or "")
        names = [n for n in os.listdir(out_dir) if n.lower().endswith(".epub")]
        # 书名开头的文件优先检查，避免逐个打开整个目录的 EPUB
        names.sort(key=lambda n: (not (title and n.startswith(title[:20])), n))
        for name in names:
            candidate = os.path.join(out_dir, name)
            if _epub_matches_book(candidate, book_id):
                try:
                    self.download_tasks.set_epub_path(book_id, candidate)
                except Exception:
                    pass
                return candidate
        return ""

    def _open_queue_task_folder(self, book_id: str) -> None:
        from tkinter import messagebox
        path = self._find_task_epub(book_id)
        if path:
            reveal_in_file_manager(path)
            return
        out_dir = self.out_var.get().strip()
        messagebox.showinfo("未找到 EPUB",
                            "没有在输出目录里找到这本书的 EPUB（可能已被移动、改名或删除）。\n将打开输出目录。",
                            parent=self.root)
        if out_dir and os.path.isdir(out_dir):
            reveal_in_file_manager(out_dir)


    # ── 拖动排序（v4.18.8）──
    DRAG_THRESHOLD = 6          # 鼠标纵向移动超过 6 像素才算拖动，避免误触普通点击

    def _queue_drag_start(self, event) -> None:
        tree = self.download_queue_tree
        self._queue_drag = None
        if self._queue_filter_active():      # v4.21：筛选状态下只看到部分行，拖动排序会打乱隐藏的行
            return None
        if event.state & 0x0005:            # 按着 Shift / Ctrl：普通多选，不拖动
            return
        if tree.identify_region(event.x, event.y) not in ("cell", "tree"):
            return
        iid = tree.identify_row(event.y)
        if iid:
            self._queue_drag = {"iid": iid, "y": event.y, "moving": False, "block": [], "keep_sel": False}
            sel = tree.selection()
            if iid in sel and len(sel) > 1:
                # v4.19.1：按在已多选的行上时，阻止 Treeview 默认把选择收成一行，
                # 这样才能整块拖动；松开时如果没拖动，再按普通单击处理。
                self._queue_drag["keep_sel"] = True
                tree.focus(iid)
                return "break"
        return None

    def _queue_drag_motion(self, event):
        drag = getattr(self, "_queue_drag", None)
        if not drag:
            return None
        tree = self.download_queue_tree
        if not drag["moving"]:
            if abs(event.y - drag["y"]) < self.DRAG_THRESHOLD:
                return None
            sel = set(tree.selection())
            children = list(tree.get_children(""))
            # 拖动的是已选中的行：整块一起移动（保持相对顺序）；否则只移动这一行
            block = [c for c in children if c in sel] if drag["iid"] in sel else [drag["iid"]]
            drag.update(moving=True, block=block)
            tree.selection_set(block)
            try:
                tree.configure(cursor="sb_v_double_arrow")
            except Exception:
                pass
        children = list(tree.get_children(""))
        block = drag["block"]
        target = tree.identify_row(event.y)
        if not target:
            # 拖到最后一行下方：移到末尾；拖到表头上方：移到开头
            if children and event.y > 0:
                target, after = children[-1], True
            elif children:
                target, after = children[0], False
            else:
                return "break"
        else:
            after = children.index(target) > children.index(block[0])
        if target in block:
            return "break"
        rest = [c for c in children if c not in block]
        pos = rest.index(target) + (1 if after else 0)
        new_order = rest[:pos] + block + rest[pos:]
        if new_order != children:
            for index, c in enumerate(new_order):
                tree.move(c, "", index)
            tree.see(block[0])
        return "break"

    def _queue_drag_end(self, _event=None) -> None:
        drag = getattr(self, "_queue_drag", None)
        self._queue_drag = None
        tree = self.download_queue_tree
        try:
            tree.configure(cursor="")
        except Exception:
            pass
        if drag and not drag.get("moving") and drag.get("keep_sel"):
            try:
                tree.selection_set(drag["iid"])        # 没拖动：等同普通单击
            except Exception:
                pass
        if not drag or not drag.get("moving"):
            if getattr(self, "_queue_refresh_deferred", False):
                self._queue_refresh_deferred = False
                self._refresh_download_queue_ui()
            return
        order = [self.download_queue_item_map.get(c, "") for c in tree.get_children("")]
        before = [str(r.get("book_id")) for r in self.download_tasks.items]
        self.download_tasks.reorder([b for b in order if b])
        self._queue_refresh_deferred = False
        self._refresh_download_queue_ui()            # 同时把新顺序同步给正在运行的下载
        if [str(r.get("book_id")) for r in self.download_tasks.items] != before:
            moved = [self.download_queue_item_map.get(c, "") for c in tree.selection()]
            names = [str((self.download_tasks.get(b) or {}).get("title") or b) for b in moved if b]
            self._append_log("[queue] 已调整队列顺序：%s%s\n" % (
                "、".join("《%s》" % n for n in names[:3]), "等" if len(names) > 3 else ""))


def reveal_in_file_manager(path: str) -> None:
    """在文件管理器中打开：文件则打开所在文件夹并选中它，目录则直接打开。"""
    import subprocess
    path = os.path.normpath(path)
    is_file = os.path.isfile(path)
    if os.name == "nt":
        if is_file:
            subprocess.Popen(["explorer", "/select,", path])
        else:
            os.startfile(path)  # type: ignore[attr-defined]
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", path] if is_file else ["open", path])
    else:
        subprocess.Popen(["xdg-open", os.path.dirname(path) if is_file else path])
