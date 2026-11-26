# -*- coding: utf-8 -*-
"""「书单找书」：PDF / Word / Excel / TXT / 粘贴文本 → AI 抽取书名 → Z-Library 匹配。

复用图片找书的 AI 配置、可编辑书名清单表格、逐条匹配与下载队列；文件文本提取
和 AI 请求都在后台线程，Tk 控件只在主线程更新。识别结果先让用户核对，
不会自动下载，也不会把正文标题、作者、出版社、视频节目当作书目。
"""
from __future__ import annotations

import os
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

from .. import booklist_extract, vision as vision_core
from ..logs import log
from ..models import normalize_year
from ..netutil import human_size
from .recognition_history import history_books, save_recognition, show_recognition_history, time_text
from .table_tools import CheckSelection
from .theme import PALETTE as P
from .widgets import DataTable, action_button

BOOKLIST_COLUMNS = [
    ("checked", "选择", 44), ("index", "序号", 56), ("wanted", "书单书名", 180),
    ("result", "结果", 70), ("title", "网站书名", 210), ("author", "作者", 110),
    ("year", "年份", 56), ("extension", "格式", 70), ("size", "大小", 76),
    ("note", "来源 / 说明", 200),
]


def _row_iid(key: str) -> str:
    import hashlib
    return "bl-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _vision_key(text: str) -> str:
    """书名去重键（与 title_match.normalize 一致）。"""
    from ..title_match import normalize
    return normalize(text)


def _booklist_key(title: str, author: str = "") -> str:
    """匹配行的键：书名 + 作者。同名不同书（作者不同）要各占一行，不能相互覆盖。"""
    from ..title_match import normalize
    return normalize(title) + "\x1f" + normalize(author or "")


def _booklist_duration(seconds: float) -> str:
    """“已用 / 还需”时长：秒级向上取整，超过一分钟显示分钟。"""
    total = int(max(0.0, float(seconds or 0.0)) + 0.5)
    if total < 60:
        return "%d 秒" % total
    minutes, rest = divmod(total, 60)
    if minutes < 60:
        return "%d 分 %d 秒" % (minutes, rest) if rest else "%d 分钟" % minutes
    hours, minutes = divmod(minutes, 60)
    return "%d 小时 %d 分" % (hours, minutes) if minutes else "%d 小时" % hours


class BooklistMixin:
    BOOKLIST_STATUS = {"found": "一致", "guess": "请核对", "missing": "未找到", "error": "出错"}

    def _build_booklist_page(self, parent) -> None:
        ttk.Label(parent, text="书单找书", style="Heading.TLabel").pack(anchor="w", pady=(0, 4))
        ttk.Label(parent, text=(
            "选择书单 / 阅读记录（PDF、Word、Excel、TXT 等），或直接粘贴一段荐书文字；"
            "AI 只从原文证据里抽取书名。核对清单后再逐本到 Z-Library 检索，不会自动下载。"),
            style="Muted.TLabel", wraplength=920, justify="left").pack(anchor="w", pady=(0, 8))

        from .flow_toolbar import FlowToolbar
        toolbar = FlowToolbar(parent)
        toolbar.pack(fill="x", pady=(0, 8))
        self.booklist_status_var = tk.StringVar(master=self.root, value="尚未选择书单或文本")
        state: Dict[str, Any] = {
            "documents": [], "text": "", "books": [], "mapping": {}, "cancel": threading.Event(),
            "recognize_id": 0, "match_id": 0, "running": False,
            "done": 0, "total": 0, "found": 0, "matched_keys": set(), "row_iids": {},
            "history_id": 0,   # 本次识别写进识别历史的记录 id（匹配后再补写一次）
        }
        self._booklist_state = state

        self.booklist_add_button = toolbar.add(action_button(
            toolbar, text="选择书单文件…", icon="folder", command=self.booklist_choose_files))
        toolbar.add(action_button(toolbar, text="粘贴剪贴板文本", icon="copy",
                                 command=self.booklist_paste_text))
        toolbar.add(action_button(toolbar, text="清空", icon="close",
                                 command=self.booklist_clear))
        toolbar.add(action_button(toolbar, text="识别历史", icon="history",
                                 command=self.booklist_open_history))
        self.booklist_recognize_button = toolbar.add(action_button(
            toolbar, text="AI 提取书名", icon="sparkle", role="primary",
            command=self.booklist_recognize))
        self.booklist_match_button = toolbar.add(action_button(
            toolbar, text="开始匹配", icon="search", role="accent",
            command=lambda: self.booklist_start_match()))
        self.booklist_stop_button = toolbar.add(action_button(
            toolbar, text="停止", icon="pause", command=self.booklist_stop, state="disabled"))
        toolbar.add(action_button(toolbar, text="复制清单", icon="copy",
                                 command=self.booklist_copy_list))
        toolbar.add(action_button(toolbar, text="下载勾选", icon="download",
                                 command=lambda: self.booklist_enqueue(False)))
        toolbar.add(action_button(toolbar, text="加入待开始队列", icon="queue",
                                 command=lambda: self.booklist_enqueue(True)))
        toolbar.add(action_button(toolbar, text="暂存勾选", icon="queue",
                                 command=self.booklist_stage))
        toolbar.add(action_button(toolbar, text="AI 设置", icon="settings",
                                 command=self.vision_open_settings))

        body = ttk.PanedWindow(parent, orient="vertical")
        body.pack(fill="both", expand=True)
        top = ttk.Frame(body)
        body.add(top, weight=1)
        top.rowconfigure(0, weight=1)
        top.columnconfigure(0, weight=1)
        # ① 原始书单与 ② AI 提取的书名清单左右并列，方便对照核对。
        side = self.booklist_side_panes = ttk.PanedWindow(top, orient="horizontal")
        side.grid(row=0, column=0, sticky="nsew")
        left = ttk.Frame(side)
        side.add(left, weight=3)
        right = ttk.Frame(side)
        side.add(right, weight=2)
        left.rowconfigure(2, weight=1)
        left.columnconfigure(0, weight=1)
        right.rowconfigure(1, weight=1)
        right.columnconfigure(0, weight=1)
        input_row = ttk.Frame(left)
        input_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(input_row, text="① 原始书单 / 阅读记录（可直接编辑；分行、编号、书名号都会保留）",
                  style="Info.TLabel").pack(side="left")
        self.booklist_hint_var = tk.StringVar(
            master=self.root, value="补充说明（可选，例如：只提取竖排书名 / 忽略视频节目 / 保留古籍）")
        ttk.Entry(left, textvariable=self.booklist_hint_var).grid(
            row=1, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        self.booklist_text = tk.Text(left, height=8, wrap="word", undo=True)
        self.booklist_text.grid(row=2, column=0, sticky="nsew")
        self.booklist_text.bind("<<Modified>>", self._booklist_text_modified, add="+")
        text_scroll = ttk.Scrollbar(left, orient="vertical", command=self.booklist_text.yview)
        self.booklist_text.configure(yscrollcommand=text_scroll.set)
        text_scroll.grid(row=2, column=1, sticky="ns")

        books_head = ttk.Frame(right)
        books_head.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(books_head, text="② AI 提取的书名清单",
                  style="Info.TLabel").pack(side="left")
        self.booklist_count_var = tk.StringVar(master=self.root, value="0 本")
        ttk.Label(books_head, textvariable=self.booklist_count_var,
                  style="Muted.TLabel").pack(side="right")
        # 表格显示（序号 / 书名 / 作者）；隐藏的 Text 仍是纯数据模型，
        # 匹配、复制、清空与旧接口都继续读它，不会因为换成表格而丢数据。
        self.booklist_books_text = tk.Text(right, height=1, wrap="none", undo=True)
        from .booklist_table import BooklistBookTable
        self.booklist_book_table = BooklistBookTable(
            right, self, on_edit=self._booklist_edit_row,
            on_delete=self._booklist_delete_rows, on_add=self._booklist_add_row,
            on_rematch=self._booklist_rematch_rows)
        self.booklist_book_table.grid(row=1, column=0, columnspan=2, sticky="nsew")
        side.bind("<ButtonRelease-1>", self._booklist_save_panes, add="+")
        self.booklist_pane_job = self.root.after_idle(self._booklist_restore_panes)
        # 匹配结果单独放在页面下部，保持与「图片找书」相近的操作手感。
        bottom = ttk.Frame(body)
        body.add(bottom, weight=2)
        bottom.rowconfigure(1, weight=1)
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, text="Z-Library 匹配结果", style="Info.TLabel").grid(
            row=0, column=0, sticky="w", pady=(6, 2))
        table = self.booklist_table = DataTable(bottom, BOOKLIST_COLUMNS, height=7, show_tree=False)
        table.frame.grid(row=1, column=0, sticky="nsew")
        table.set_empty_state("选择书单 / 粘贴文本后点「AI 提取书名」，再核对清单并点「开始匹配」。",
                              action_text="选择书单文件", command=self.booklist_choose_files, icon="folder")
        state["checks"] = CheckSelection(table, mode=lambda: self.ctx.settings.selection_click_mode)
        self.bind_book_table_actions(table, lambda: state["mapping"], source="manual")
        status = ttk.Label(parent, textvariable=self.booklist_status_var,
                           style="Muted.TLabel", wraplength=920, justify="left")
        status.pack(anchor="w", fill="x", pady=(8, 0))
        parent.bind("<Configure>", lambda event: status.configure(
            wraplength=max(240, event.width - 4)), add="+")

    # —— 输入 ——

    def _booklist_save_panes(self, event=None) -> None:
        """拖动分隔条后记住左右宽度比例（重启后恢复）。"""
        panes = getattr(self, "booklist_side_panes", None)
        if panes is None or not panes.winfo_exists():
            return
        try:
            total = max(1, panes.winfo_width())
            ratio = max(0.25, min(0.75, panes.sashpos(0) / total))
        except (tk.TclError, ValueError, ZeroDivisionError):
            return
        if abs(ratio - float(getattr(self.ctx.settings, "booklist_text_ratio", 0.56))) < 0.01:
            return
        self.ctx.settings.booklist_text_ratio = ratio
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存书单找书分栏宽度失败：%s", exc)

    def _booklist_restore_panes(self, attempts: int = 4) -> None:
        """等页面真正映射后再设分隔条位置；最多重试几次，避免在后台无限轮询。"""
        panes = getattr(self, "booklist_side_panes", None)
        if panes is None or not panes.winfo_exists():
            return
        try:
            total = panes.winfo_width()
            if total <= 1:
                if attempts > 0:
                    self.booklist_pane_job = self.root.after(
                        80, lambda: self._booklist_restore_panes(attempts - 1))
                return
            ratio = float(getattr(self.ctx.settings, "booklist_text_ratio", 0.56))
            panes.sashpos(0, max(260, min(total - 300, int(total * ratio))))
        except (tk.TclError, ValueError):
            pass

    def _booklist_text_modified(self, event=None):
        text = getattr(self, "booklist_text", None)
        if text is None or not text.winfo_exists():
            return
        try:
            if text.edit_modified():
                self._booklist_state["documents"] = []
                text.edit_modified(False)
        except tk.TclError:
            pass

    def booklist_choose_files(self) -> None:
        if self._booklist_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        paths = filedialog.askopenfilenames(
            parent=self.root, title="选择书单 / 阅读记录（可多选）",
            filetypes=booklist_extract.file_dialog_types())
        if not paths:
            return
        self._booklist_add_documents(paths)

    def booklist_paste_text(self) -> None:
        if self._booklist_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        try:
            value = self.root.clipboard_get()
        except tk.TclError:
            value = ""
        if not value or not value.strip():
            self.toast("剪贴板里没有文字；图片请到「图片找书」", "warning")
            return
        self._booklist_set_text(value, label="粘贴书单", replace=True)
        self.booklist_status_var.set("已粘贴 %d 字；可点「AI 提取书名」" % len(value))
        self.toast("已粘贴书单文本", "success")

    def _booklist_set_text(self, text: str, *, label: str, replace: bool) -> None:
        widget = self.booklist_text
        if replace:
            widget.delete("1.0", "end")
        elif widget.get("1.0", "end-1c").strip():
            widget.insert("end", "\n\n")
        widget.insert("end", "── %s ──\n%s" % (label, text.strip()))
        widget.edit_modified(False)
        self._booklist_state["text"] = widget.get("1.0", "end-1c")
        self._booklist_state["documents"] = []

    def _booklist_add_documents(self, paths) -> None:
        documents, errors = [], []
        for path in paths or ():
            try:
                documents.append(booklist_extract.build_document(path))
            except booklist_extract.BooklistError as exc:
                errors.append(str(exc))
        if not documents:
            self.toast(errors[0] if errors else "没有可读取的书单文件", "warning")
            return
        widget = self.booklist_text
        existing = widget.get("1.0", "end-1c").strip()
        if existing:
            widget.insert("end", "\n\n")
        for document in documents:
            widget.insert("end", "%s\n" % ("── %s ──" % document.label))
            widget.insert("end", document.text[:booklist_extract.MAX_DOCUMENT_CHARS] + "\n\n")
        widget.edit_modified(False)
        state = self._booklist_state
        state["text"] = widget.get("1.0", "end-1c")
        state["documents"] = documents
        self.booklist_status_var.set(
            "已载入 %d 个文件（%s），共 %d 字、%d 段；点「AI 提取书名」。%s" % (
                len(documents), "、".join(d.source_kind for d in documents),
                sum(d.char_count for d in documents), sum(len(d.chunks) for d in documents),
                "；%d 个文件未读取：%s" % (len(errors), errors[0]) if errors else ""))
        self.toast("已载入 %d 个书单文件" % len(documents), "success")

    def booklist_clear(self) -> None:
        state = getattr(self, "_booklist_state", None)
        if state is None or self._booklist_busy():
            return
        state["cancel"].set()
        state["documents"] = []
        state["text"] = ""
        state["books"] = []
        state["mapping"].clear()
        state["matched_keys"].clear()
        state["row_iids"].clear()
        state["recognize_id"] += 1
        state["match_id"] += 1
        self.booklist_text.delete("1.0", "end")
        self.booklist_books_text.delete("1.0", "end")
        if hasattr(self, "booklist_book_table"):
            self.booklist_book_table.set_rows([])
        self.booklist_table.clear()
        state["checks"].sync()
        self.booklist_count_var.set("0 本")
        self.booklist_status_var.set("已清空；可重新选择书单或粘贴文本")
        self._booklist_set_busy(False)

    def _booklist_busy(self) -> bool:
        return bool(self._booklist_state["running"])

    def _booklist_set_busy(self, busy: bool) -> None:
        self._booklist_state["running"] = busy
        widgets = [getattr(self, name, None) for name in
                   ("booklist_add_button", "booklist_recognize_button", "booklist_match_button")]
        for button in widgets:
            if button is not None and button.winfo_exists():
                button.configure(state="disabled" if busy else "normal")
        if self.booklist_stop_button.winfo_exists():
            self.booklist_stop_button.configure(state="normal" if busy else "disabled")

    # —— AI 抽取 ——

    def _booklist_documents(self):
        state = self._booklist_state
        if state.get("documents"):
            return list(state["documents"])
        text = self.booklist_text.get("1.0", "end-1c")
        return [booklist_extract.build_document(pasted_text=text, label="粘贴书单")]

    def booklist_recognize(self) -> None:
        state = self._booklist_state
        if self._booklist_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        if not self._booklist_service().has_api_key():
            # 没有密钥也能先用本地候选把书名列出来，不会重头再输一次。
            if self._booklist_local_only(message="未配置 AI API Key；已先列出本地预抽的书名，"
                                                 "可在「设置 → AI 识别」填 Key 后重试 AI 补全。"):
                self.toast("未配置 API Key，已用本地预抽列出书名", "warning")
            else:
                self.toast("请先到「设置 → AI 识别」填写 API Key", "warning")
            return
        try:
            documents = self._booklist_documents()
        except booklist_extract.BooklistError as exc:
            self.toast(str(exc), "warning")
            self.booklist_status_var.set(str(exc))
            return
        total_chunks = sum(len(d.chunks) for d in documents)
        state["cancel"] = threading.Event()
        cancel = state["cancel"]
        state["recognize_id"] += 1
        request_id = state["recognize_id"]
        hint = self.booklist_hint_var.get().strip()
        self._booklist_set_busy(True)
        self.booklist_status_var.set("正在由 AI 抽取书目：%d 个来源、%d 段，已提取 0 本…" % (
            len(documents), total_chunks))
        done_chunks = [0]

        def work():
            found = []
            service = self._booklist_service()

            def progress(part, total, added, error):
                done_chunks[0] += 1
                label = "；本段失败：%s" % error if error else ""
                self.post_to_ui("_booklist_extract_progress", (
                    request_id, done_chunks[0], total_chunks, len(found) + added, label))
            for document in documents:
                if cancel.is_set():
                    break
                found.extend(service.recognize_document(
                    document, extra_hint=hint, cancel=cancel, progress=progress))
            return found

        def done(books):
            if request_id != self._booklist_state["recognize_id"]:
                return
            self._booklist_set_busy(False)
            stats = getattr(self._booklist_service(), "last_stats", {})
            stats = dict(stats) if isinstance(stats, dict) else {}
            self._booklist_show_books(books, append=False)
            self._booklist_save_history(books, documents)
            count = len(self._booklist_books_text().splitlines())
            extra = ""
            if stats:
                extra = "（本地预抽 %d 条，AI 输出 %d 本，补全 %d 本，排除 %d 条非书目）" % (
                    stats.get("candidates", 0), stats.get("ai_books", 0),
                    stats.get("supplemented", 0), stats.get("rejected", 0))
            self.booklist_status_var.set(
                "AI 提取完成：%d 本不重复书名%s，请核对 / 修改清单后点「开始匹配」。%s" % (
                    count, extra, "（已停止，已完成的段落保留）" if cancel.is_set() else ""))
            if stats.get("supplemented", 0) and stats.get("ai_books", 0) <= max(
                    1, stats.get("candidates", 0) // 2):
                # 模型明显少给：告知已用原文候选补全，避免用户以为漏书。
                self.toast("AI 只返回 %d 本，已用原文候选补全 %d 本；请核对清单" % (
                    stats.get("ai_books", 0), stats.get("supplemented", 0)), "info")
            if count and self.ctx.settings.vision_auto_match and not cancel.is_set():
                self.booklist_start_match()

        def failed(exc):
            if request_id != self._booklist_state["recognize_id"]:
                return
            self._booklist_set_busy(False)
            message = "已取消" if cancel.is_set() else str(exc)
            self.booklist_status_var.set("AI 提取失败：%s（原书单未改动）" % message)
            if not cancel.is_set():
                self.toast("AI 提取失败：%s" % message, "warning")

        self.run_async(work, on_done=done, on_error=failed, name="AI 提取书单", silent_error=True)

    def _booklist_local_only(self, *, message: str = "") -> bool:
        """只用本地候选列书名（不调用 AI）：API 不可用时的兜底，也便于核对召回。"""
        try:
            documents = self._booklist_documents()
        except booklist_extract.BooklistError as exc:
            if message:
                self.booklist_status_var.set(str(exc))
            return False
        books, total = [], 0
        for document in documents:
            candidates = document.candidates or booklist_extract.extract_title_candidates(document.text)
            total += len(candidates)
            for candidate in candidates:
                books.append(vision_core.DetectedBook(
                    title=candidate.title, author=candidate.author,
                    confidence=candidate.confidence, source=document.label))
        added = self._booklist_show_books(books, append=False)
        self._booklist_save_history(books, documents)
        self.booklist_status_var.set((message + "\n" if message else "") +
                                     "本地预抽 %d 条，去重后 %d 本；未调用 AI，请核对清单。"
                                     % (total, added))
        return bool(added)

    def _booklist_extract_progress(self, payload) -> None:
        state = getattr(self, "_booklist_state", None)
        if not state:
            return
        request_id, done, total, count, message = payload
        if request_id != state["recognize_id"]:
            return
        self.booklist_status_var.set("正在由 AI 抽取书目：已完成 %d / %d 段，已提取 %d 本…%s" % (
            done, total, count, message))

    def _booklist_service(self):
        service = getattr(self.ctx, "booklist_ai", None)
        if service is None:
            from ..booklist_ai import BooklistAIService
            service = BooklistAIService(self.ctx.vision)
            self.ctx.booklist_ai = service
        return service

    def _booklist_books_text(self) -> str:
        return self.booklist_books_text.get("1.0", "end-1c")

    def _booklist_show_books(self, books, *, append: bool = False) -> int:
        state = self._booklist_state
        from ..title_match import parse_title_list
        existing = self._booklist_books_text()
        lines = [line.strip() for line in existing.splitlines() if line.strip()] if append else []
        # 同名不同书（作者不同）要分别留下；只按书名去重会白丢书。
        known = set()
        for line in lines:
            parsed = parse_title_list(line)
            known.add(_booklist_key(parsed[0]["title"], parsed[0]["author"]) if parsed
                      else _booklist_key(line))
        added = 0
        for book in books or ():
            if not isinstance(book, vision_core.DetectedBook) or not book.title.strip():
                continue
            key = _booklist_key(book.title, book.author)
            if not key or key in known:
                continue
            known.add(key)
            line = book.title.strip()
            if book.author:
                line += " / " + book.author.strip()
            lines.append(line)
            state["books"].append(book)
            added += 1
        self.booklist_books_text.delete("1.0", "end")
        self.booklist_books_text.insert("1.0", "\n".join(lines))
        self._booklist_sync_table()
        self.booklist_count_var.set("%d 本%s" % (
            len(lines), "（其中 %d 本置信度低）" % sum(
                1 for b in state["books"] if b.confidence == "low")
            if any(b.confidence == "low" for b in state["books"]) else ""))
        return added

    # —— ② 表格：序号 / 书名 / 作者 ——

    def _booklist_table_rows(self):
        """把隐藏 Text 的每行拆成表格行；低置信度书名用浅色。"""
        from ..title_match import parse_title_list
        state = self._booklist_state
        low = {_vision_key(book.title) for book in state.get("books", ())
               if getattr(book, "confidence", "") == "low"}
        rows = []
        for raw in self._booklist_books_text().splitlines():
            line = raw.strip()
            if not line:
                continue
            parsed = parse_title_list(line)
            item = parsed[0] if parsed else {"title": line, "author": ""}
            rows.append({"title": item["title"], "author": item["author"],
                         "low": _vision_key(item["title"]) in low})
        return rows

    def _booklist_sync_table(self) -> None:
        table = getattr(self, "booklist_book_table", None)
        if table is None or not table.winfo_exists():
            return
        table.set_rows(self._booklist_table_rows())

    # —— 识别历史（每次识别完成自动保存，之后可载回）——

    def _booklist_history_title(self, documents) -> str:
        """历史记录的显示名：文件名；多份时写「等 N 份」。"""
        labels = []
        for document in documents or ():
            label = str(getattr(document, "label", "") or "").strip()
            if label and label not in labels:
                labels.append(label)
        if not labels:
            return "粘贴文本"
        return labels[0] + (" 等 %d 份" % len(labels) if len(labels) > 1 else "")

    def _booklist_match_rows(self):
        """匹配结果表的快照：行值 + 对应书目（可直接再入队）+ 勾选状态。"""
        from ..data_tools import public_book
        table = self.booklist_table
        mapping = self._booklist_state["mapping"]
        rows = []
        for iid in table.tree.get_children():
            values = list(table.tree.item(iid, "values"))
            if values and str(values[0]) in ("☑", "☐"):
                values = values[1:]
            book = mapping.get(iid)
            try:
                payload = public_book(book) if book is not None else None
            except AttributeError:
                payload = None
            rows.append({"values": values, "book": payload,
                         "checked": iid in table.tree.selection()})
        return rows

    def _booklist_history_payload(self):
        """历史记录里“完整还原”所需的部分：左侧原文、右侧清单、下方匹配结果。"""
        text = self.booklist_text.get("1.0", "end-1c")
        return {"text": text[:400000],
                "books_text": self._booklist_books_text(),
                "rows": self._booklist_match_rows()}

    def _booklist_save_history(self, books, documents=None) -> int:
        """识别（AI 或本地候选）完成后存一条历史：书名清单 + 原文 + 匹配结果。"""
        if not books:
            return 0
        documents = documents if documents is not None else self._booklist_state.get("documents") or []
        labels = [str(getattr(document, "label", "") or "") for document in documents]
        record_id = save_recognition(self, "booklist", books,
                                     title=self._booklist_history_title(documents),
                                     source="；".join(label for label in labels if label),
                                     payload=self._booklist_history_payload())
        if record_id:
            self._booklist_state["history_id"] = record_id
        return record_id

    def _booklist_touch_history(self) -> None:
        """匹配结束再补写同一条历史，把匹配结果表也存进去。"""
        state = self._booklist_state
        record_id = int(state.get("history_id") or 0)
        if not record_id:
            return
        try:
            self.ctx.db.update_recognition(record_id, payload=self._booklist_history_payload())
        except Exception as exc:  # noqa: BLE001 - 历史更新失败不影响匹配结果
            log.warning("更新识别历史失败：%s", exc)

    def booklist_open_history(self):
        """打开识别历史：加载替换当前清单，追加合并到现有清单。"""
        return show_recognition_history(self, "booklist", on_load=self._booklist_load_history,
                                        on_append=lambda record: self._booklist_load_history(record, append=True))

    def _booklist_restore_matches(self, rows) -> int:
        """把历史里的匹配结果表整表放回去（含勾选与可再次入队的书目）。"""
        from ..models import Book
        from ..title_match import parse_title_list
        table = self.booklist_table
        state = self._booklist_state
        table.clear()
        state["mapping"].clear()
        state["matched_keys"].clear()
        state["row_iids"].clear()
        restored = 0
        for row in rows or ():
            values = list(row.get("values") or ())
            if len(values) < 2:
                continue
            wanted = str(values[1])
            parsed = parse_title_list(wanted)
            title = parsed[0]["title"] if parsed else wanted
            author = parsed[0]["author"] if parsed else ""
            key = _booklist_key(title, author)
            iid = _row_iid(key)
            table.add(tuple(values), iid=iid)
            state["row_iids"][key] = iid
            state["matched_keys"].add(key)
            book = row.get("book")
            if isinstance(book, dict) and book.get("id"):
                try:
                    state["mapping"][iid] = Book.from_dict(book)
                except (TypeError, ValueError):
                    pass
            if row.get("checked") and table.exists(iid):
                table.tree.selection_add(iid)
            restored += 1
        state["checks"].sync()
        state.update(total=restored, done=restored)
        return restored

    def _booklist_clear_matches(self) -> None:
        """清掉下方匹配结果表（清单保留），用于从历史记录重新载入清单。"""
        state = self._booklist_state
        state["match_id"] += 1
        state["mapping"].clear()
        state["matched_keys"].clear()
        state["row_iids"].clear()
        self.booklist_table.clear()
        state["checks"].sync()

    def _booklist_load_history(self, record, *, append: bool = False) -> None:
        if self._booklist_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        books = history_books(record)
        if not books:
            self.toast("这条历史记录里没有书名", "warning")
            return
        state = self._booklist_state
        if not append and self._booklist_books_text().strip() and not messagebox.askyesno(
                "加载识别历史",
                "从历史记录加载会替换当前的书名清单与匹配结果，继续吗？", parent=self.root):
            return
        payload = record.get("payload") or {}
        state["history_id"] = 0
        if not append:
            self._booklist_clear_matches()
        added = self._booklist_show_books(books, append=append)
        restored_rows = 0
        if not append:
            text = str(payload.get("text") or "")
            if text:
                # 左侧原文照原样放回，之后还能用「AI 提取书名」重跑。
                self.booklist_text.delete("1.0", "end")
                self.booklist_text.insert("1.0", text)
                self._booklist_state["documents"] = []
            books_text = str(payload.get("books_text") or "")
            if books_text.strip():
                # 右侧清单也按当时的样子恢复（含用户手改过的行）。
                self.booklist_books_text.delete("1.0", "end")
                self.booklist_books_text.insert("1.0", books_text)
                self._booklist_sync_table()
                added = len([line for line in books_text.splitlines() if line.strip()])
                self.booklist_count_var.set("%d 本" % added)
            restored_rows = self._booklist_restore_matches(payload.get("rows") or ())
        self.booklist_status_var.set(
            "%s识别历史：%s（%s）%d 本%s；核对后可点「开始匹配」。" % (
                "已追加" if append else "已加载", record.get("title") or "未命名",
                time_text(record.get("created_at")), len(books),
                "，已恢复原文与 %d 条匹配结果" % restored_rows if restored_rows else ""))
        self.toast("已从识别历史载入 %d 本书名%s" % (
            added, "、%d 条匹配结果" % restored_rows if restored_rows else ""), "success")

    def _booklist_set_lines(self, lines) -> None:
        """写回清单（去空行、去重）并刷新表格与计数。"""
        from ..title_match import normalize
        kept, seen = [], set()
        for line in lines:
            value = str(line or "").strip()
            key = normalize(value)
            if not value or not key or key in seen:
                continue
            seen.add(key)
            kept.append(value)
        self.booklist_books_text.delete("1.0", "end")
        self.booklist_books_text.insert("1.0", "\n".join(kept))
        self._booklist_sync_table()
        self.booklist_count_var.set("%d 本" % len(kept))

    def _booklist_edit_row(self, iid, info):
        """双击 / 右键编辑：改书名与作者后写回清单与匹配条目。"""
        from .widgets import ask_string
        from ..title_match import parse_title_list
        old_title, old_author = info.get("title", ""), info.get("author", "")
        initial = old_title + (" / " + old_author if old_author else "")
        updated = ask_string(self.root, "编辑书名", "书名 / 作者（用 / 分隔）：", initial=initial)
        if updated is None or not updated.strip():
            return
        old_key = _booklist_key(old_title, old_author)
        lines, replaced = [], False
        for line in self._booklist_books_text().splitlines():
            parsed = parse_title_list(line)
            if parsed and not replaced and _booklist_key(parsed[0]["title"], parsed[0]["author"]) == old_key:
                lines.append(updated.strip())
                replaced = True
            else:
                lines.append(line)
        if not replaced:
            lines.append(updated.strip())
        self._booklist_set_lines(lines)
        # 旧书名的匹配行作废；新书名可在右键「重新匹配选中书名」里重查。
        state = self._booklist_state
        old_iid = _row_iid(old_key)
        if self.booklist_table.exists(old_iid):
            self.booklist_table.delete(old_iid)
        state["matched_keys"].discard(old_key)
        state["row_iids"].pop(old_key, None)
        state["mapping"].pop(old_iid, None)
        self.booklist_status_var.set("已修改 1 条书名；可用右键「重新匹配选中书名」重查这一条。")

    def _booklist_delete_rows(self, iids):
        """删除表格选中行：清单与匹配结果同步移除。"""
        from ..title_match import parse_title_list
        table = self.booklist_book_table
        remove = set()
        for iid in iids:
            info = table.row_info(iid)
            if info.get("title"):
                remove.add(_booklist_key(info["title"], info.get("author", "")))
        if not remove:
            return
        lines = []
        for line in self._booklist_books_text().splitlines():
            parsed = parse_title_list(line)
            if parsed and _booklist_key(parsed[0]["title"], parsed[0]["author"]) in remove:
                continue
            lines.append(line)
        self._booklist_set_lines(lines)
        state = self._booklist_state
        for key in remove:
            iid = _row_iid(key)
            if self.booklist_table.exists(iid):
                self.booklist_table.delete(iid)
            state["matched_keys"].discard(key)
            state["row_iids"].pop(key, None)
            state["mapping"].pop(iid, None)
        state["checks"].sync()
        self.booklist_status_var.set("已从清单删除 %d 条书名。" % len(remove))
        self.toast("已删除 %d 条书名" % len(remove), "success")

    def _booklist_add_row(self):
        """手动补充书名（一行或多行），写回清单后可立即只匹配新增项。"""
        from .widgets import ask_string
        from ..title_match import parse_title_list
        value = ask_string(self.root, "添加书名", "书名 / 作者（用 / 分隔，可一次多行）：")
        if value is None or not value.strip():
            return
        before = {line.strip() for line in self._booklist_books_text().splitlines() if line.strip()}
        lines = [line.strip() for line in self._booklist_books_text().splitlines() if line.strip()]
        additions = []
        for raw in value.splitlines():
            line = raw.strip()
            if not line or line in before:
                continue
            before.add(line)
            lines.append(line)
            parsed = parse_title_list(line)
            if parsed:
                additions.append({"title": parsed[0]["title"], "author": parsed[0]["author"],
                                  "text": line, "line": 0})
        if not additions:
            self.toast("这些书名已经在清单里了", "info")
            return
        self._booklist_set_lines(lines)
        self.booklist_status_var.set("已添加 %d 本，正在自动匹配…" % len(additions))
        self.booklist_start_match(items=additions, force=True)

    def _booklist_rematch_rows(self, items):
        self.booklist_start_match(items=items, force=True)

    def booklist_copy_list(self) -> None:
        text = self._booklist_books_text()
        if not text.strip():
            self.toast("书名清单还是空的", "warning")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.toast("已复制 %d 本书名" % len(text.splitlines()), "success")

    # —— Z-Library 匹配 / 入队 ——

    def _booklist_items(self):
        from ..title_match import parse_title_list
        # 不截断：1104 本的阅读记录也要整份入队（旧版在这里静默只取前 200 条）。
        return parse_title_list(self._booklist_books_text())

    def _booklist_finished(self) -> Dict[str, str]:
        """已经有结果的行：书名 + 作者去重键 → 结果文字（用于停止后续跑，跳过查过的）。"""
        state = self._booklist_state
        table = self.booklist_table
        finished: Dict[str, str] = {}
        for key, iid in list(state["row_iids"].items()):
            if not table.exists(iid):
                continue
            status = str(table.tree.set(iid, "result"))
            if status and status != "等待":
                finished[key] = status
        return finished

    def _booklist_renumber(self) -> int:
        """按当前顺序重排匹配结果的序号，返回已用到的最大序号。"""
        table = self.booklist_table
        number = 0
        for iid in table.tree.get_children():
            number += 1
            table.tree.set(iid, "index", str(number))
        return number

    def booklist_start_match(self, *, items=None, force: bool = False) -> None:
        state = self._booklist_state
        if self._booklist_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        selected = items is not None
        items = list(items) if items is not None else self._booklist_items()
        if not items:
            self.toast("书名清单为空；请先 AI 提取或手动输入书名", "warning")
            return
        table = self.booklist_table
        resumed = 0
        if selected or force:
            for item in items:
                key = _booklist_key(item["title"], item.get("author"))
                iid = _row_iid(key)
                if table.exists(iid):
                    table.delete(iid)
                state["matched_keys"].discard(key)
                state["row_iids"].pop(key, None)
                state["mapping"].pop(iid, None)
        else:
            # 上千本的书单要跑很久：中途停止 / 关页后再点「开始匹配」，只补没查过的，
            # 不从头重来；要重查已有结果用右键「重新匹配选中书名」。
            current = {_booklist_key(item["title"], item.get("author")) for item in items}
            for key, iid in list(state["row_iids"].items()):
                if key in current:
                    continue
                # 清单里已删掉的书名，连带旧匹配行一起清掉。
                if table.exists(iid):
                    table.delete(iid)
                state["matched_keys"].discard(key)
                state["row_iids"].pop(key, None)
                state["mapping"].pop(iid, None)
            already = self._booklist_finished()
            pending = [item for item in items
                       if _booklist_key(item["title"], item.get("author")) not in already]
            resumed = len(items) - len(pending)
            if not pending:
                self.toast("清单里的 %d 本都已有结果" % len(items), "info")
                self.booklist_status_var.set(
                    "清单里的 %d 本都已有匹配结果；要重查请右键「重新匹配选中书名」。" % len(items))
                return
            items = pending
            if not resumed:
                table.clear()
                state["mapping"].clear()
                state["matched_keys"].clear()
                state["row_iids"].clear()
        state["cancel"] = threading.Event()
        cancel = state["cancel"]
        state["match_id"] += 1
        match_id = state["match_id"]
        number = self._booklist_renumber()
        for item in items:
            key = _booklist_key(item["title"], item.get("author"))
            iid = _row_iid(key)
            state["row_iids"][key] = iid
            state["matched_keys"].add(key)
            wanted = item["title"] + (" / " + item["author"] if item["author"] else "")
            number += 1
            values = (str(number), wanted, "等待", "", "", "", "", "", "")
            if table.exists(iid):
                table.set(iid, values)
            else:
                # DataTable 的“选择”列由 set() 自动补，所以传其他列的值（9 列）。
                table.add(values, iid=iid)
        state["checks"].sync()
        state.update(total=len(items), done=0, found=0, started=time.monotonic())
        self._booklist_set_busy(True)
        self.booklist_status_var.set("正在逐本查找 0 / %d 本%s…（逐条检索，可随时停止）" % (
            len(items), "（已跳过 %d 本查过的）" % resumed if resumed else ""))
        preference = ["EPUB"] + list(self.ctx.settings.format_preference or [])

        def work():
            from ..title_match import match_titles
            return match_titles(items, lambda title: self.ctx.search.search(title, page=1).books,
                                group=lambda found: self.ctx.search.group_versions(found, preference),
                                cancel=cancel,
                                progress=lambda index, item: self.post_to_ui(
                                    "_booklist_progress",
                                    (match_id, _row_iid(_booklist_key(item["title"], item.get("author"))),
                                     item)))

        def finished(results):
            if match_id != self._booklist_state["match_id"]:
                return
            self._booklist_set_busy(False)
            count = lambda *kinds: sum(1 for r in results if r["status"] in kinds)
            extra = "；共 %d 本，%d 本是之前查过的" % (
                len(self._booklist_items()), resumed) if resumed else ""
            self.booklist_status_var.set(
                "%s完成 %d / %d：一致 %d 本（已勾选），请核对 %d 本，未找到或出错 %d 条%s。" % (
                    "已停止，" if cancel.is_set() else "", state["done"], state["total"],
                    count("found"), count("guess"), count("missing", "error"), extra))
            state["checks"].sync()
            self.booklist_table.refresh_layout()
            self._booklist_touch_history()

        def failed(exc):
            if match_id != self._booklist_state["match_id"]:
                return
            self._booklist_set_busy(False)
            self.booklist_status_var.set("匹配中断：%s" % exc)

        self.run_async(work, on_done=finished, on_error=failed,
                       name="书单找书匹配", silent_error=True)

    def _on_show_booklist(self) -> None:
        """进入本页时按当前窗口重新对齐表格行数：表格看满，不在底部留空白。"""
        table = getattr(self, "booklist_table", None)
        if table is not None and table.frame.winfo_exists():
            table.refresh_layout()

    def _booklist_progress(self, payload) -> None:
        state = getattr(self, "_booklist_state", None)
        if not state or not self.booklist_table.frame.winfo_exists():
            return
        match_id, iid, item = payload
        if match_id != state["match_id"]:
            return
        table = self.booklist_table
        book = item.get("book")
        number = str(table.tree.set(iid, "index")) if table.exists(iid) else ""
        values = (number,
                  item["title"] + (" / " + item["author"] if item.get("author") else ""),
                  self.BOOKLIST_STATUS.get(item["status"], item["status"]))
        if book is not None:
            versions = item.get("versions") or [book]
            extension = book.display_extension + (" +%d" % (len(versions) - 1) if len(versions) > 1 else "")
            values += (book.title, book.author, normalize_year(book.year), extension,
                       book.filesize_string or human_size(book.filesize), item.get("note", ""))
            state["mapping"][iid] = book
        else:
            values += ("", "", "", "", "", item.get("note", ""))
        if table.exists(iid):
            table.set(iid, values)
            tags = {"found": ("completed",), "guess": ("paused",),
                    "missing": ("cancelled",), "error": ("failed",)}
            table.tree.item(iid, tags=tags.get(item["status"], ()))
            if item["status"] == "found":
                state["found"] += 1
                table.tree.selection_add(iid)
                # 只改本行的勾选标记：上千本时逐行全表 sync() 会抢主线程。
                table.tree.set(iid, "checked", "☑")
        state["done"] += 1
        done, total = state["done"], state["total"]
        if done % 25 == 0:
            # 跑上千本时窗口大概已经拖过了：定期按当前高度重新对齐行数，不要让底部留白。
            table.refresh_layout()
        started = float(state.get("started") or 0.0)
        elapsed = max(0.0, time.monotonic() - started) if started else 0.0
        if elapsed and done % 5 == 0 and done < total:
            remain = elapsed / done * (total - done)
            self.booklist_status_var.set("正在逐本查找 %d / %d 本…（已用 %s，预计还需 %s）" % (
                done, total, _booklist_duration(elapsed), _booklist_duration(remain)))
        else:
            self.booklist_status_var.set("正在逐本查找 %d / %d 本…" % (done, total))

    def booklist_stop(self) -> None:
        self._booklist_state["cancel"].set()
        self.booklist_status_var.set("正在停止；已完成的结果会保留。")

    def _booklist_selected_books(self):
        state = self._booklist_state
        return [state["mapping"][iid] for iid in self.booklist_table.selected()
                if iid in state["mapping"]]

    def booklist_enqueue(self, planned: bool) -> None:
        books = self._booklist_selected_books()
        if not books:
            self.toast("请先勾选匹配结果里的书目；「请核对」需确认后再下载", "warning")
            return
        added = self.add_books_to_queue(books, source="manual", parent=self.root, planned=planned)
        self.booklist_status_var.set("本次新增 %d 本%s；下载队列可查看进度。" % (
            added, "到待开始队列" if planned else "到下载队列"))

    def booklist_stage(self) -> None:
        books = self._booklist_selected_books()
        if not books:
            self.toast("请先勾选匹配结果里的书目", "warning")
            return
        self.stage_books(books)
        self.toast("已暂存 %d 本到跨页清单" % len(books), "success")

    def booklist_close(self) -> None:
        state = getattr(self, "_booklist_state", None)
        if state is None:
            return
        state["cancel"].set()
        state["recognize_id"] += 1
        state["match_id"] += 1
        state["documents"] = []
        job = getattr(self, "booklist_pane_job", None)
        if job is not None:
            try:
                self.root.after_cancel(job)
            except (tk.TclError, ValueError):
                pass
        self.booklist_pane_job = None
