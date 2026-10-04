# -*- coding: utf-8 -*-
"""GUI：书架面板。"""

from __future__ import annotations

import os
from typing import List

from ..shelf import fetch_user_bookshelf

class ShelfMixin:

    def _toggle_shelf(self) -> None:
        self.shelf_visible = not self.shelf_visible
        if self.shelf_visible:
            self.shelf_frame.grid()
            self.shelf_toggle_btn.configure(text="隐藏书架")
        else:
            self.shelf_frame.grid_remove()
            self.shelf_toggle_btn.configure(text="显示书架")

    # ---------------------------------------------------------- 用户书架
    def _load_shelf(self) -> None:
        """后台读取用户书架；不改变现有正文下载实现。"""
        from tkinter import messagebox
        if self._aux_running("shelf"):
            messagebox.showinfo("正在读取", "书架正在后台读取中，请稍候。")
            return
        cookie = self.cookie_var.get().strip()
        if not cookie or not os.path.isfile(cookie):
            messagebox.showwarning("缺少 Cookie", "请先选择有效的 Netscape Cookie 文件。")
            return
        self.shelf_btn.configure(state="disabled")
        self.shelf_status_var.set("正在后台读取书架…")
        self._append_log("\n[shelf] 正在后台读取用户书架；正文下载不会被暂停。\n")
        self._start_aux_thread("shelf", self._worker_load_shelf, args=(cookie,))

    def _worker_load_shelf(self, cookie: str) -> None:
        try:
            books, stats = fetch_user_bookshelf(cookie)
            self.queue.put(("shelf", {"books": books, "stats": stats}))
        except Exception as exc:
            self.queue.put(("shelf_error", str(exc)))
        finally:
            self.queue.put(("shelf_done", None))

    def _refresh_shelf_tree(self) -> None:
        if not hasattr(self, "shelf_tree"):
            return
        q = self.shelf_filter_var.get().strip().lower()
        self.shelf_tree.delete(*self.shelf_tree.get_children())
        self.shelf_item_map.clear()
        shown = 0
        for book in self.shelf_books:
            hay = " ".join([
                str(book.get("title") or ""), str(book.get("author") or ""),
                str(book.get("category") or ""), str(book.get("book_id") or ""),
                str(book.get("section") or ""),
            ]).lower()
            if q and q not in hay:
                continue
            title = str(book.get("title") or book.get("book_id") or "")
            if not book.get("supported", True):
                title += "  [当前下载器暂不支持]"
            iid = self.shelf_tree.insert(
                "", "end", text=title,
                values=(book.get("author") or "", book.get("section") or "",
                        book.get("category") or "", book.get("book_id") or ""),
            )
            self.shelf_item_map[iid] = book
            shown += 1
        if q:
            self.shelf_status_var.set("筛选显示 %d / %d 本" % (shown, len(self.shelf_books)))

    def _selected_shelf_book(self):
        iid = self.shelf_context_item
        if not iid:
            sel = self.shelf_tree.selection()
            iid = sel[0] if sel else ""
        return self.shelf_item_map.get(iid)

    def _on_shelf_right_click(self, event) -> None:
        iid = self.shelf_tree.identify_row(event.y)
        if not iid:
            return
        # 若右键点在已多选的项目上，保留整个选择集合；否则改为单选当前行。
        if iid not in self.shelf_tree.selection():
            self.shelf_tree.selection_set(iid)
        self.shelf_tree.focus(iid)
        self.shelf_context_item = iid
        try:
            self.shelf_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.shelf_menu.grab_release()

    def _on_shelf_double_click(self, event) -> None:
        iid = self.shelf_tree.identify_row(event.y)
        if not iid:
            return
        self.shelf_tree.selection_set(iid)
        self.shelf_context_item = iid
        # 双击只填入，不直接下载，避免误触；右键菜单明确执行下载。
        self._shelf_action("fill")

    def _shelf_action(self, action: str) -> None:
        from tkinter import messagebox
        book = self._selected_shelf_book()
        if not book:
            return
        book_id = str(book.get("book_id") or "")
        if action == "fill":
            self.book_var.set(book_id)
            self.status_var.set("已选择《%s》" % (book.get("title") or book_id))
            return
        if not book.get("supported", book_id.isdigit()):
            messagebox.showwarning(
                "暂不支持",
                "《%s》的 bookId=%s 不是数字书籍 ID。\n"
                "当前稳定正文下载流程暂不支持公众号合集/特殊资源。"
                % (book.get("title") or book_id, book_id),
            )
            return
        self.book_var.set(book_id)
        self._append_log("\n[shelf] 已选择《%s》（bookId=%s）\n" % (book.get("title") or book_id, book_id))
        if action == "download":
            self._enqueue_download_refs(
                [book_id], source="书架",
                title_map={book_id: str(book.get("title") or "")})
            if self._download_running():
                self._append_log("[shelf] 《%s》已追加到正在运行的下载队列。\n" % (book.get("title") or book_id))
            else:
                self._start_persistent_queue(source="书架")
        elif action == "list":
            self._start_job(True)

    def _batch_download_shelf_selection(self) -> None:
        from tkinter import messagebox
        sel = list(self.shelf_tree.selection()) if hasattr(self, "shelf_tree") else []
        if not sel:
            messagebox.showinfo("未选择书籍", "请在书架中用 Ctrl / Shift 选择一本或多本书。")
            return
        refs: List[str] = []
        unsupported: List[str] = []
        for iid in sel:
            book = self.shelf_item_map.get(iid) or {}
            book_id = str(book.get("book_id") or "").strip()
            if book.get("supported", book_id.isdigit()) and book_id.isdigit():
                refs.append(book_id)
            else:
                unsupported.append(str(book.get("title") or book_id or "未知项目"))
        refs = list(dict.fromkeys(refs))
        if not refs:
            messagebox.showwarning("没有可下载书籍", "所选项目都不是当前正文流程支持的数字 bookId。")
            return
        if unsupported:
            self._append_log("\n[batch] 已跳过 %d 个暂不支持的书架项目：%s\n" % (
                len(unsupported), "、".join(unsupported[:6]) + ("……" if len(unsupported) > 6 else "")))
        title_map = {
            str((self.shelf_item_map.get(iid) or {}).get("book_id") or ""):
            str((self.shelf_item_map.get(iid) or {}).get("title") or "")
            for iid in sel
        }
        self._enqueue_download_refs(refs, source="书架多选", title_map=title_map)
        if self._download_running():
            self._append_log("[shelf] 正在下载中，书架所选 %d 本已追加到队列；当前批次结束后自动继续。\n" % len(refs))
        else:
            self._start_persistent_queue(source="书架多选")

    # ── 事件处理器（由 app._poll_queue 分发）──
    def _evt_shelf(self, payload) -> None:
        self.shelf_books = payload.get("books") or []
        stats = payload.get("stats") or {}
        self._refresh_shelf_tree()
        source = stats.get("source") or "在线"
        cached = bool(stats.get("cached"))
        self.shelf_status_var.set("共 %d 本%s" % (
            len(self.shelf_books), "（缓存）" if cached else ""))
        self._append_log(
            "[shelf] 读取完成：电子书 %d，归档分组 %d，有声书/专辑 %d；共显示 %d 本。来源：%s。\n"
            % (stats.get("books", 0), stats.get("archive", 0),
               stats.get("albums", 0), len(self.shelf_books), source)
        )
        if cached:
            self._append_log(
                "[shelf] 在线同步失败，当前显示上一次成功读取的本地缓存；仍可右键下载。\n"
            )
        if stats.get("unsupported", 0):
            self._append_log(
                "[shelf] 其中 %d 项为公众号/特殊 ID，当前仅展示，不走普通 EPUB 下载。\n"
                % stats.get("unsupported", 0)
            )

    def _evt_shelf_error(self, payload) -> None:
        self.shelf_status_var.set("书架读取失败")
        self._append_log("[shelf] 读取失败：%s\n" % payload)
        try:
            from tkinter import messagebox
            messagebox.showerror("读取书架失败", str(payload))
        except Exception:
            pass

    def _evt_shelf_done(self, payload) -> None:
        self._finish_aux_thread("shelf")
        self.shelf_btn.configure(state="normal")
