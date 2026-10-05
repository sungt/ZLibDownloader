# -*- coding: utf-8 -*-
"""GUI：已下载书库（v4.22）——重复下载提示、书库浏览窗口。"""

from __future__ import annotations

import csv
import os
from typing import Any, Dict, Iterable, List

from ..epub import _epub_matches_book
from ..library import describe, format_time
from ..presets import presets_label
from .platform import fit_geometry, fit_minsize, _apply_window_icon


class LibraryMixin:

    # ── 查询 ──
    def _library_hits(self, book_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
        """其中已在书库里的书 {bookId: 记录}。书库不可用时返回空（不提示、不阻断）。"""
        ids = [str(x) for x in book_ids if str(x or "").strip()]
        known = getattr(self, "downloaded_library_ids", set()) or set()
        ids = [x for x in ids if x in known]
        lib = getattr(self, "downloaded_library", None)
        if not ids or lib is None:
            return {}
        try:
            return lib.lookup(ids)
        except Exception as exc:
            self._append_log("[书库] 查询失败：%s\n" % exc)
            return {}

    def _library_epub_path(self, book_id: str) -> str:
        """书库记录里仍然存在的成品；都不在了就到记录的输出目录里按 bookId 标识找。"""
        lib = getattr(self, "downloaded_library", None)
        if lib is None or str(book_id) not in (getattr(self, "downloaded_library_ids", set()) or set()):
            return ""
        try:
            rec = lib.get(book_id) or {}
        except Exception:
            return ""
        for p in rec.get("epub_paths") or []:
            if p and os.path.isfile(p):
                return p
        out_dir = str(rec.get("out_dir") or "")
        if out_dir and os.path.isdir(out_dir):
            title = str(rec.get("title") or "")
            names = [n for n in os.listdir(out_dir) if n.lower().endswith(".epub")]
            names.sort(key=lambda n: (not (title and n.startswith(title[:20])), n))
            for name in names:
                cand = os.path.join(out_dir, name)
                if _epub_matches_book(cand, str(book_id)):
                    return cand
        return ""

    # ── 重复下载提示 ──
    def _ask_download_again(self, hits: Dict[str, Dict[str, Any]], total: int, source: str = "") -> str:
        """返回 "skip"（跳过已下载的）/ "all"（仍然下载）/ "cancel"。"""
        tk, ttk = self.tk, self.ttk
        parent = self.root
        try:
            focus = self.root.focus_get()
            if focus is not None:
                parent = focus.winfo_toplevel()
        except Exception:
            pass
        n = len(hits)
        others = max(0, int(total) - n)
        win = tk.Toplevel(parent)
        win.title("已下载过 - WeReadDownloader")
        win.transient(parent)
        _apply_window_icon(win)
        self._download_again_dialog = win
        result = {"v": "cancel"}
        frm = ttk.Frame(win, padding=14)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(1, weight=1)
        head = ("这本书此前已经下载过：" if n == 1 and total == 1 else
                "要加入的 %d 本书中，有 %d 本此前已经下载过：" % (total, n))
        ttk.Label(frm, text=head).grid(row=0, column=0, columnspan=2, sticky="w")
        box = tk.Listbox(frm, height=min(12, max(3, n)), width=78, activestyle="none")
        sb = ttk.Scrollbar(frm, orient="vertical", command=box.yview)
        box.configure(yscrollcommand=sb.set)
        box.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        sb.grid(row=1, column=1, sticky="ns", pady=(6, 0))
        for rec in list(hits.values())[:500]:
            box.insert("end", describe(rec))
        if n > 500:
            box.insert("end", "……另有 %d 本" % (n - 500))
        ttk.Label(frm, text="重新下载会覆盖输出目录里的同名 EPUB。", foreground="#666").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))

        def done(v):
            result["v"] = v
            win.destroy()
        self._download_again_choose = done
        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="取消", command=lambda: done("cancel")).pack(side="right")
        ttk.Button(btns, text="仍然下载" if n == total else "全部仍然下载",
                   command=lambda: done("all")).pack(side="right", padx=(0, 6))
        skip_text = ("跳过" if n == total else "跳过已下载的，只加入其余 %d 本" % others)
        skip_btn = ttk.Button(btns, text=skip_text, command=lambda: done("skip"))
        skip_btn.pack(side="right", padx=(0, 6))
        win.bind("<Return>", lambda _e: done("skip"))
        win.bind("<Escape>", lambda _e: done("cancel"))
        win.protocol("WM_DELETE_WINDOW", lambda: done("cancel"))
        try:
            win.update_idletasks()
            x = parent.winfo_rootx() + (parent.winfo_width() - win.winfo_width()) // 2
            y = parent.winfo_rooty() + (parent.winfo_height() - win.winfo_height()) // 3
            win.geometry("+%d+%d" % (max(0, x), max(0, y)))
            win.lift()
            skip_btn.focus_set()
            win.grab_set()
        except Exception:
            pass
        self.root.wait_window(win)
        return result["v"]

    # ── 书库窗口 ──
    def _open_library_window(self) -> None:
        tk, ttk = self.tk, self.ttk
        from tkinter import filedialog, messagebox
        lib = getattr(self, "downloaded_library", None)
        if lib is None:
            messagebox.showwarning("已下载书库", "已下载书库无法打开（详见日志）。")
            return
        old = getattr(self, "_library_window", None)
        try:
            if old is not None and old.winfo_exists():
                old.deiconify()
                old.lift()
                return
        except Exception:
            pass
        win = tk.Toplevel(self.root)
        win.title("已下载书库 - WeReadDownloader")
        fit_geometry(win, "1100x640")
        fit_minsize(win, 820, 460)
        win.transient(self.root)
        _apply_window_icon(win)
        self._library_window = win
        frm = ttk.Frame(win, padding=10)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(1, weight=1)

        top = ttk.Frame(frm)
        top.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(top, text="搜索（书名/作者/bookId）：").pack(side="left")
        search_var = tk.StringVar(value="")
        ent = ttk.Entry(top, textvariable=search_var, width=32)
        ent.pack(side="left")
        count_var = tk.StringVar(value="")
        ttk.Label(top, textvariable=count_var, foreground="#555").pack(side="left", padx=(12, 0))

        cols = (("title", "书名", 280), ("author", "作者", 140), ("bookid", "bookId", 120),
                ("fmt", "格式", 120), ("count", "次数", 50), ("first", "首次下载", 130),
                ("last", "最近下载", 130), ("file", "文件", 70))
        tree = ttk.Treeview(frm, columns=[c[0] for c in cols], show="headings", selectmode="extended")
        # 时间、次数等列按实际字体量宽度（Windows 高 DPI 下固定像素会把“2026-10-05 07:15”截掉）
        try:
            import tkinter.font as tkfont
            f = tkfont.nametofont("TkDefaultFont")
            pad = f.measure("00")
            fixed = {"first": f.measure("2026-10-05 22:30") + pad, "last": f.measure("2026-10-05 22:30") + pad,
                     "bookid": f.measure("3300000000000") + pad, "count": f.measure("次数") + pad,
                     "file": f.measure("文件") + pad, "fmt": f.measure("多看+Kindle") + pad}
            cols = tuple((k, l, max(w, fixed.get(k, 0))) for k, l, w in cols)
        except Exception:
            pass
        for key, label, width in cols:
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=(width if key in ("first", "last", "count", "file") else 40),
                        stretch=(key in ("title", "author")),
                        anchor=("center" if key in ("count", "file") else "w"))
        sb = ttk.Scrollbar(frm, orient="vertical", command=tree.yview)
        xsb = ttk.Scrollbar(frm, orient="horizontal", command=tree.xview)
        tree.configure(yscrollcommand=sb.set, xscrollcommand=xsb.set)
        tree.grid(row=1, column=0, sticky="nsew")
        sb.grid(row=1, column=1, sticky="ns")
        xsb.grid(row=2, column=0, sticky="ew")       # 窗口窄于各列总宽时可横向滚动
        # 打开时尽量把窗口放宽到能完整显示所有列（不超过屏幕）
        try:
            need = sum(w for _k, _l, w in cols) + 80
            win.update_idletasks()
            if need > win.winfo_width():
                win.geometry("%dx%d" % (min(need, win.winfo_screenwidth() - 40), win.winfo_height()))
        except Exception:
            pass
        recs: Dict[str, Dict[str, Any]] = {}
        self._library_tree = tree

        def refresh(*_a):
            for iid in tree.get_children(""):
                tree.delete(iid)
            recs.clear()
            try:
                rows = lib.search(search_var.get())
                total = lib.count()
            except Exception as exc:
                count_var.set("读取失败：%s" % exc)
                return
            for rec in rows:
                iid = "lib_%s" % rec["book_id"]
                recs[iid] = rec
                has_file = any(os.path.isfile(p) for p in rec.get("epub_paths") or [])
                tree.insert("", "end", iid=iid, values=(
                    rec.get("title") or "（未知书名）", rec.get("author") or "", rec["book_id"],
                    presets_label(rec.get("presets")) if rec.get("presets") else "",
                    rec.get("count") or 1, format_time(rec.get("first_time")),
                    format_time(rec.get("last_time")), "✓" if has_file else ""))
            count_var.set(("共 %d 本" % total) if len(rows) == total else ("显示 %d / %d 本" % (len(rows), total)))
        self._library_refresh = refresh
        search_var.trace_add("write", refresh)

        def selected() -> List[Dict[str, Any]]:
            return [recs[i] for i in tree.selection() if i in recs]

        def open_folder(_e=None):
            sel = selected()
            if not sel:
                return
            path = self._library_epub_path(sel[0]["book_id"])
            if path:
                from .queue_view import reveal_in_file_manager
                reveal_in_file_manager(path)
            else:
                messagebox.showinfo("找不到文件", "《%s》的 EPUB 已不在原来的位置（可能被移动或删除）。"
                                    % (sel[0].get("title") or sel[0]["book_id"]), parent=win)

        def requeue():
            sel = selected()
            if not sel:
                messagebox.showinfo("未选择", "请先选择要重新下载的书。", parent=win)
                return
            refs = [r["book_id"] for r in sel]
            title_map = {r["book_id"]: r.get("title") or "" for r in sel}
            added = self._enqueue_download_refs(refs, source="已下载书库重新下载", title_map=title_map,
                                                reactivate_completed=True, check_downloaded=False)
            self._append_log("[书库] 已重新加入下载队列 %d 本。\n" % len(added))
            messagebox.showinfo("已加入", "已重新加入下载队列：%d 本。" % len(added), parent=win)

        def remove():
            sel = selected()
            if not sel:
                return
            if not messagebox.askyesno(
                    "删除记录", "从书库删除所选 %d 条记录？\n只删除记录，不删除 EPUB 文件；删除后再下载这些书不会提示。"
                    % len(sel), parent=win):
                return
            ids = [r["book_id"] for r in sel]
            try:
                lib.remove(ids)
            except Exception as exc:
                messagebox.showerror("删除失败", str(exc), parent=win)
                return
            self.downloaded_library_ids.difference_update(ids)
            self._append_log("[书库] 已删除 %d 条记录。\n" % len(ids))
            refresh()
            self._refresh_download_queue_ui()

        def export_csv():
            path = filedialog.asksaveasfilename(
                parent=win, title="导出已下载书库", defaultextension=".csv",
                initialfile="已下载书库.csv", filetypes=[("CSV 表格", "*.csv")])
            if not path:
                return
            try:
                with open(path, "w", encoding="utf-8-sig", newline="") as fp:
                    w = csv.writer(fp)
                    w.writerow(["书名", "作者", "bookId", "格式", "下载次数", "首次下载", "最近下载", "文件"])
                    for rec in lib.search(""):
                        w.writerow([rec.get("title"), rec.get("author"), rec["book_id"],
                                    presets_label(rec.get("presets")) if rec.get("presets") else "",
                                    rec.get("count"), format_time(rec.get("first_time")),
                                    format_time(rec.get("last_time")), "; ".join(rec.get("epub_paths") or [])])
            except OSError as exc:
                messagebox.showerror("导出失败", str(exc), parent=win)
                return
            self._append_log("[书库] 已导出：%s\n" % path)

        # 说明文字单独一行：和按钮挤在一行时，窄窗口/高 DPI 下按钮会被压缩、文字显示不全
        ttk.Label(frm, text="每本下载成功的书都记在这里，不受“清空历史/清空队列”影响；再次加入下载时会提示。",
                  foreground="#555").grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        tools = ttk.Frame(frm)
        tools.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Button(tools, text="关闭", command=win.destroy).pack(side="right")
        ttk.Button(tools, text="导出 CSV…", command=export_csv).pack(side="right", padx=(0, 6))
        ttk.Button(tools, text="删除记录", command=remove).pack(side="right", padx=(0, 6))
        ttk.Button(tools, text="重新下载", command=requeue).pack(side="right", padx=(0, 6))
        ttk.Button(tools, text="打开所在文件夹", command=open_folder).pack(side="right", padx=(0, 6))
        tree.bind("<Double-1>", open_folder)
        tree.bind("<Delete>", lambda _e: remove())
        win.bind("<Escape>", lambda _e: win.destroy())
        refresh()
        ent.focus_set()
