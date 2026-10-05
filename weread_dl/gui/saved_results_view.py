# -*- coding: utf-8 -*-
"""GUI：“已保存结果”工作台。"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from ..sources.category import _category_cache_needs_refresh
from ..sources.douban import _douban_match_cache_stale, _douban_match_profile_label
from .platform import fit_geometry, fit_minsize, _apply_window_icon

class SavedResultsMixin:

    def _open_saved_results_window(self) -> None:
        """保存结果工作台：左侧结果库，右侧实时预览；可直接入队或更新来源。"""
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        try:
            if self._saved_results_window is not None and self._saved_results_window.winfo_exists():
                self._saved_results_window.lift()
                self._saved_results_window.focus_force()
                return
        except Exception:
            pass

        win = tk.Toplevel(self.root)
        self._saved_results_window = win
        win.title("已保存的榜单 / 书单结果")
        fit_geometry(win, "1380x720")
        fit_minsize(win, 980, 540)
        win.transient(self.root)
        _apply_window_icon(win)

        def close():
            self._saved_results_window = None
            self._saved_results_refresh = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)

        outer = ttk.Frame(win, padding=10)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)
        pane = ttk.Panedwindow(outer, orient="horizontal")
        pane.grid(row=0, column=0, sticky="nsew")

        # ---------- 左：保存结果列表 ---------------------------------
        left = ttk.LabelFrame(pane, text="已保存结果", padding=6)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        pane.add(left, weight=2)
        tree = ttk.Treeview(
            left, columns=("type", "time", "title", "count", "strategy"),
            show="headings", selectmode="extended")
        for key, label, width in (
            ("type", "类型", 135), ("time", "保存时间", 125), ("title", "名称", 245),
            ("count", "数量", 60), ("strategy", "匹配策略", 100)):
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=55, stretch=(key == "title"))
        lsb = ttk.Scrollbar(left, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=lsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        lsb.grid(row=0, column=1, sticky="ns")
        row_map: Dict[str, Dict[str, Any]] = {}

        # ---------- 右：选中保存结果的条目预览 ------------------------
        right = ttk.LabelFrame(pane, text="结果预览（右键可加入下载队列）", padding=6)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)
        pane.add(right, weight=3)
        preview_title_var = tk.StringVar(value="左键选择一个保存结果以预览")
        preview_meta_var = tk.StringVar(value="")
        ttk.Label(right, textvariable=preview_title_var,
                  font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="ew")
        ttk.Label(right, textvariable=preview_meta_var, wraplength=760).grid(
            row=1, column=0, sticky="ew", pady=(2, 6))
        preview_tree = ttk.Treeview(
            right, columns=("state", "title", "author", "bookid", "extra"),
            show="headings", selectmode="extended")
        for key, label, width in (
            ("state", "状态/序号", 105), ("title", "书名", 290), ("author", "作者", 210),
            ("bookid", "bookId", 105), ("extra", "附加信息", 130)):
            preview_tree.heading(key, text=label)
            preview_tree.column(key, width=width, minwidth=70, stretch=(key in ("title", "author")))
        psb = ttk.Scrollbar(right, orient="vertical", command=preview_tree.yview)
        preview_tree.configure(yscrollcommand=psb.set)
        preview_tree.grid(row=2, column=0, sticky="nsew")
        psb.grid(row=2, column=1, sticky="ns")
        preview_rows: Dict[str, Dict[str, Any]] = {}
        preview_obj: Dict[str, Any] = {}

        def refresh(preserve_path: str = ""):
            current_path = preserve_path
            if not current_path:
                sel = tree.selection()
                if sel:
                    current_path = str((row_map.get(sel[0]) or {}).get("path") or "")
            tree.delete(*tree.get_children(""))
            row_map.clear()
            select_iid = ""
            for i, row in enumerate(self.saved_results.list()):
                iid = "saved_%04d" % i
                row_map[iid] = row
                ts = int(row.get("saved_at") or 0)
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""
                mode = str((row.get("options") or {}).get("mode") or "")
                strategy = _douban_match_profile_label(mode) if mode else "—"
                tree.insert("", "end", iid=iid, values=(
                    row.get("type_label") or row.get("kind") or "", when,
                    row.get("title") or "", row.get("count") or 0, strategy))
                if current_path and str(row.get("path") or "") == current_path:
                    select_iid = iid
            if select_iid:
                tree.selection_set(select_iid)
                tree.focus(select_iid)
                tree.see(select_iid)
                load_preview(select_iid)
            elif tree.get_children(""):
                first = tree.get_children("")[0]
                tree.selection_set(first)
                tree.focus(first)
                load_preview(first)
            else:
                preview_tree.delete(*preview_tree.get_children(""))
                preview_rows.clear()
                preview_title_var.set("尚无保存结果")
                preview_meta_var.set("")

        def focused_saved_row() -> Dict[str, Any]:
            sel = tree.selection()
            iid = tree.focus() or (sel[0] if sel else "")
            return row_map.get(iid) or {}

        def load_saved_obj(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            path = str(row.get("path") or "")
            if not path:
                return None
            try:
                return self.saved_results.load(path)
            except Exception as exc:
                messagebox.showerror("打开失败", str(exc), parent=win)
                return None

        def load_preview(iid: str = ""):
            nonlocal preview_obj
            if not iid:
                row = focused_saved_row()
            else:
                row = row_map.get(iid) or {}
            obj = load_saved_obj(row)
            if obj is None:
                return
            preview_obj = obj
            preview_tree.delete(*preview_tree.get_children(""))
            preview_rows.clear()
            kind = str(obj.get("kind") or "")
            data = list(obj.get("data") or [])
            title = str(obj.get("title") or row.get("title") or "保存结果")
            url = str(obj.get("source_url") or "")
            preview_title_var.set("%s · %d 项" % (title, len(data)))
            preview_meta_var.set(url)
            for idx, item in enumerate(data, 1):
                iid2 = "pv_%05d" % idx
                preview_rows[iid2] = item
                if kind == "douban_match":
                    state = str(item.get("match_label") or item.get("match_status") or "")
                    book_title = str(item.get("weread_title") or item.get("title") or "")
                    author = str(item.get("weread_author") or item.get("author") or "")
                    bid = str(item.get("weread_book_id") or "")
                    score = item.get("match_score")
                    readability = str(item.get("readability_label") or "")
                    extra = (("%.1f" % float(score)) if score not in (None, "") else "")
                    if readability:
                        extra = (extra + " / " if extra else "") + readability
                else:
                    state = "#%s" % str(item.get("rank") or idx)
                    book_title = str(item.get("title") or "")
                    author = str(item.get("author") or "")
                    bid = str(item.get("book_id") or "")
                    extra = ""
                preview_tree.insert("", "end", iid=iid2, values=(state, book_title, author, bid, extra))

        def open_selected(_event=None):
            row = focused_saved_row()
            obj = load_saved_obj(row)
            if obj is None:
                return
            kind = str(obj.get("kind") or "")
            data = list(obj.get("data") or [])
            title = str(obj.get("title") or "已保存结果")
            url = str(obj.get("source_url") or "")
            meta = dict(obj.get("meta") if isinstance(obj.get("meta"), dict) else {})
            meta["open_origin"] = "saved"
            options = obj.get("options") if isinstance(obj.get("options"), dict) else {}
            if kind == "douban_match":
                if _douban_match_cache_stale(meta):
                    self._append_log("[results] 旧豆瓣缓存需要按 v4.16 精确书名优先规则重新匹配：%s。\n" % title)
                    self._start_douban_rematch(url, title, data, options, meta)
                else:
                    self._show_douban_match_selector(url, title, data, meta, match_options=options)
            elif kind == "weread_category":
                if _category_cache_needs_refresh(data, meta):
                    try:
                        self.saved_results.delete(str(row.get("path") or ""))
                    except Exception:
                        pass
                    refresh()
                    self._start_category_fetch(url, origin="saved_cache_upgrade")
                else:
                    self._show_category_selector(url, title, data, meta)
            else:
                messagebox.showwarning("不支持", "未知保存结果类型：%s" % kind, parent=win)

        def update_saved_result():
            row = focused_saved_row()
            obj = load_saved_obj(row)
            if obj is None:
                return
            kind = str(obj.get("kind") or "")
            url = str(obj.get("source_url") or "")
            title = str(obj.get("title") or row.get("title") or "保存结果")
            if not url:
                messagebox.showwarning("没有来源地址", "当前保存结果没有可更新的来源地址。", parent=win)
                return
            if kind == "douban_match":
                if self._aux_running("douban"):
                    messagebox.showinfo("正在更新", "已有豆瓣匹配任务正在后台运行。", parent=win)
                    return
                saved_options = obj.get("options") if isinstance(obj.get("options"), dict) else {}
                if saved_options:
                    self._apply_douban_match_options(saved_options)
                self._append_log("[results] 更新豆瓣保存结果：%s（沿用原匹配策略）。\n" % title)
                self._start_douban_fetch(url, origin="saved_update")
            elif kind == "weread_category":
                if self._aux_running("category"):
                    messagebox.showinfo("正在更新", "已有微信榜单/分类更新任务正在后台运行。", parent=win)
                    return
                self._append_log("[results] 更新微信榜单/分类保存结果：%s\n" % title)
                self._start_category_fetch(url, origin="saved_update")
            else:
                messagebox.showwarning("不支持", "未知保存结果类型：%s" % kind, parent=win)

        def delete_selected():
            sel = list(tree.selection())
            if not sel:
                return
            if not messagebox.askyesno("删除保存结果", "确认删除所选 %d 条保存结果吗？" % len(sel), parent=win):
                return
            removed = 0
            for iid in sel:
                row = row_map.get(iid) or {}
                if self.saved_results.delete(str(row.get("path") or "")):
                    removed += 1
            refresh()
            self._append_log("[results] 已删除 %d 条保存结果。\n" % removed)

        def selected_preview_rows() -> List[Dict[str, Any]]:
            rows = []
            for iid in preview_tree.selection():
                row = preview_rows.get(iid)
                if row:
                    rows.append(row)
            return rows

        def enqueue_preview_selection():
            rows = selected_preview_rows()
            if not rows:
                return
            kind = str(preview_obj.get("kind") or "")
            title_map: Dict[str, str] = {}
            refs: List[str] = []
            for row in rows:
                if kind == "douban_match":
                    bid = str(row.get("weread_book_id") or "").strip()
                    title = str(row.get("weread_title") or row.get("title") or "").strip()
                else:
                    bid = str(row.get("book_id") or "").strip()
                    title = str(row.get("title") or "").strip()
                if bid.isdigit():
                    refs.append(bid)
                    title_map[bid] = title
            refs = list(dict.fromkeys(refs))
            if not refs:
                messagebox.showinfo("没有可下载条目", "当前选择中没有有效的微信读书 bookId。", parent=win)
                return
            source_title = str(preview_obj.get("title") or "保存结果")
            added = self._enqueue_download_refs(refs, source="保存结果：%s" % source_title, title_map=title_map)
            messagebox.showinfo(
                "已加入下载队列",
                "选择 %d 本；新增 %d 本；重复/已存在 %d 本。\n当前保存结果窗口保持打开。" %
                (len(refs), len(added), max(0, len(refs) - len(added))), parent=win)

        def copy_preview_titles():
            rows = selected_preview_rows()
            if not rows:
                return
            kind = str(preview_obj.get("kind") or "")
            titles = []
            for row in rows:
                title = str((row.get("weread_title") if kind == "douban_match" else row.get("title")) or row.get("title") or "").strip()
                if title:
                    titles.append(title)
            if titles:
                self.root.clipboard_clear()
                self.root.clipboard_append("\n".join(titles))
                self.root.update_idletasks()

        def on_preview_right(event):
            iid = preview_tree.identify_row(event.y)
            if not iid:
                return "break"
            selected = set(preview_tree.selection())
            if iid not in selected:
                preview_tree.selection_set(iid)
            preview_tree.focus(iid)
            count = len(preview_tree.selection())
            try:
                preview_menu.entryconfigure(0, label="加入下载队列（%d 项）" % count)
                preview_menu.entryconfigure(1, label="复制书名（%d 项）" % count)
                preview_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    preview_menu.grab_release()
                except Exception:
                    pass
            return "break"

        preview_menu = tk.Menu(win, tearoff=0)
        preview_menu.add_command(label="加入下载队列", command=enqueue_preview_selection)
        preview_menu.add_command(label="复制书名", command=copy_preview_titles)
        preview_tree.bind("<Button-3>", on_preview_right)
        preview_tree.bind("<Shift-F10>", on_preview_right)
        preview_tree.bind("<Control-a>", lambda _e: (preview_tree.selection_set(preview_tree.get_children("")), "break")[1])
        preview_tree.bind("<Control-A>", lambda _e: (preview_tree.selection_set(preview_tree.get_children("")), "break")[1])

        def on_saved_right(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return "break"
            if iid not in set(tree.selection()):
                tree.selection_set(iid)
            tree.focus(iid)
            load_preview(iid)
            try:
                saved_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    saved_menu.grab_release()
                except Exception:
                    pass
            return "break"

        saved_menu = tk.Menu(win, tearoff=0)
        saved_menu.add_command(label="更新此书单 / 书榜", command=update_saved_result)
        saved_menu.add_command(label="打开完整结果", command=open_selected)
        saved_menu.add_separator()
        saved_menu.add_command(label="删除此保存结果", command=delete_selected)

        def on_saved_select(_event=None):
            iid = tree.focus() or (tree.selection()[0] if tree.selection() else "")
            if iid:
                load_preview(iid)

        tree.bind("<<TreeviewSelect>>", on_saved_select)
        tree.bind("<Double-1>", open_selected)
        tree.bind("<Button-3>", on_saved_right)
        tree.bind("<Shift-F10>", on_saved_right)
        tree.bind("<Control-a>", lambda _e: (tree.selection_set(tree.get_children("")), "break")[1])
        tree.bind("<Control-A>", lambda _e: (tree.selection_set(tree.get_children("")), "break")[1])

        tools = ttk.Frame(outer)
        tools.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(tools, text="左键选择保存结果即可在右侧预览；右键左侧可更新来源，右键右侧书目可加入下载队列。" ).pack(side="left")
        ttk.Button(tools, text="关闭", command=close).pack(side="right")
        ttk.Button(tools, text="删除所选", command=delete_selected).pack(side="right", padx=6)
        ttk.Button(tools, text="更新所选", command=update_saved_result).pack(side="right", padx=(0, 6))
        ttk.Button(tools, text="打开完整结果", command=open_selected).pack(side="right", padx=(0, 6))

        self._saved_results_refresh = refresh
        refresh()
