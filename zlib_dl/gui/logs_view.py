# -*- coding: utf-8 -*-
"""日志页面：分级着色、过滤、复制/保存/清空。"""

from __future__ import annotations

import tkinter as tk
from collections import deque
from tkinter import filedialog, messagebox, ttk

from ..logs import log
from .widgets import action_button

_LEVEL_FILTERS = ["全部", "DEBUG", "INFO", "WARNING", "ERROR"]
_LEVEL_ORDER = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40}
_CATEGORY_FILTERS = ["全部", "刷新记录"]
# “刷新记录”只看与最近收录刷新相关的日志（开始/触发、成功/失败、离线读缓存和首次发现诊断）。
_CATEGORY_MARKERS = ("最近收录", "新书：", "收录刷新", "收录缓存", "首次发现时间")
_MAX_LINES = 6000


def matches_category(text: str, category: str) -> bool:
    if category != "刷新记录":
        return True
    folded = text.casefold()
    return any(marker.casefold() in folded for marker in _CATEGORY_MARKERS)


class LogsMixin:
    def _build_logs_page(self, parent) -> None:
        toolbar = ttk.Frame(parent)
        toolbar.pack(fill="x", pady=(0, 4))
        ttk.Label(toolbar, text="日志", style="Heading.TLabel").pack(side="left", padx=(0, 12))
        ttk.Label(toolbar, text="级别：").pack(side="left")
        self.log_level_var = tk.StringVar(master=self.root, value="全部")
        self._log_entries = deque(maxlen=_MAX_LINES)
        self.log_level_combo = ttk.Combobox(toolbar, textvariable=self.log_level_var, width=10, state="readonly",
                                           values=_LEVEL_FILTERS)
        self.log_level_combo.pack(side="left")
        self.log_level_combo.bind("<<ComboboxSelected>>", lambda event: self._render_logs())
        action_button(toolbar, text="复制日志", command=self.copy_logs).pack(side="left", padx=6)
        action_button(toolbar, text="保存日志", command=self.save_logs).pack(side="left", padx=2)
        action_button(toolbar, text="清空日志", command=self.clear_logs).pack(side="left", padx=2)
        action_button(toolbar, text="打开日志文件", command=lambda: self.open_path(self.ctx.paths.log_path)).pack(side="left", padx=2)
        filters = ttk.Frame(parent)
        filters.pack(fill='x', pady=(4, 8))
        ttk.Label(filters, text='类型：').pack(side='left')
        self.log_category_var = tk.StringVar(master=self.root, value='全部')
        self.log_category_combo = ttk.Combobox(filters, textvariable=self.log_category_var, width=8, state='readonly',
                                               values=_CATEGORY_FILTERS)
        self.log_category_combo.pack(side='left', padx=(0, 10))
        self.log_category_combo.bind('<<ComboboxSelected>>', lambda event: self._render_logs())
        ttk.Label(filters, text='搜索日志：').pack(side='left')
        self.log_query = tk.StringVar(master=self.root)
        entry = ttk.Entry(filters, textvariable=self.log_query, width=18)
        entry.pack(side='left')
        entry.bind('<Return>', lambda e: self._render_logs())
        ttk.Label(filters, text='任务 ID：').pack(side='left', padx=(12, 0))
        self.log_task = tk.StringVar(master=self.root)
        self.log_task_combo = ttk.Combobox(filters, textvariable=self.log_task, width=16)
        self.log_task_combo.pack(side='left')
        self.log_task_combo.bind('<<ComboboxSelected>>', lambda e: self._render_logs())
        self.log_task_combo.bind('<Return>', lambda e: self._render_logs())
        action_button(filters, text='筛选', icon='search', command=self._render_logs).pack(side='left', padx=4)
        action_button(filters, text='脱敏诊断', icon='file', command=self.preview_diagnostics).pack(side='left', padx=4)

        frame = ttk.Frame(parent)
        frame.pack(fill="both", expand=True)
        self.log_text = tk.Text(frame, wrap="none", font=("Consolas", 10), state="disabled", spacing1=2, spacing3=2)
        vbar = ttk.Scrollbar(frame, orient="vertical", command=self.log_text.yview)
        hbar = ttk.Scrollbar(frame, orient="horizontal", command=self.log_text.xview)
        self.log_text.configure(yscrollcommand=vbar.set, xscrollcommand=hbar.set)
        self.log_text.grid(row=0, column=0, sticky="nsew")
        vbar.grid(row=0, column=1, sticky="ns")
        hbar.grid(row=1, column=0, sticky="ew")
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)
        from .theme import on_theme_change
        self._apply_log_colors()
        on_theme_change(self._apply_log_colors)

    def _apply_log_colors(self) -> None:
        from .theme import PALETTE as P
        self.log_text.tag_configure("DEBUG", foreground=P["faint"])
        self.log_text.tag_configure("INFO", foreground=P["text"])
        self.log_text.tag_configure("WARNING", foreground=P["warning"])
        self.log_text.tag_configure("ERROR", foreground=P["danger"])
        self.log_text.tag_configure("CRITICAL", foreground=P["danger"], background=P["danger_soft"])

    # —— 事件（由主事件泵调用）——

    def _evt_log(self, payload) -> None:
        text = payload.get("text", "") if isinstance(payload, dict) else str(payload)
        level = payload.get("level", "INFO") if isinstance(payload, dict) else "INFO"
        self._log_entries.append((level, text))
        self._append_visible_log(level, text)

    def _append_visible_log(self, level, text) -> None:
        if not matches_category(text, self.log_category_var.get()):
            return
        if self.log_query.get().casefold() not in text.casefold() or self.log_task.get().strip() not in text:
            return
        wanted = self.log_level_var.get()
        if wanted != "全部" and _LEVEL_ORDER.get(level, 20) < _LEVEL_ORDER.get(wanted, 0):
            return
        self.log_text.configure(state="normal")
        try:
            self.log_text.insert("end", text, level)
            if text and not text.endswith("\n"):
                self.log_text.insert("end", "\n")
            line_count = int(self.log_text.index("end-1c").split(".")[0])
            if line_count > _MAX_LINES:
                self.log_text.delete("1.0", "%d.0" % (line_count - _MAX_LINES + 1))
            self.log_text.see("end")
        finally:
            self.log_text.configure(state="disabled")

    def _render_logs(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        for level, text in self._log_entries:
            self._append_visible_log(level, text)

    # —— 操作 ——

    def _on_show_logs(self):
        self.log_task_combo.configure(values=['', *[t.id for t in self.ctx.downloads.queue.all()]])

    def copy_logs(self) -> None:
        text = self.log_text.get("1.0", "end-1c")
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        log.info("已复制日志到剪贴板（%d 字符）", len(text))

    def save_logs(self) -> None:
        path = filedialog.asksaveasfilename(parent=self.root, defaultextension=".log",
                                            filetypes=[("日志文件", "*.log"), ("文本文件", "*.txt")],
                                            initialfile="zlibrary.log")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(self.log_text.get("1.0", "end-1c"))
            self.toast("日志已保存到：%s" % path, "success")
        except OSError as exc:
            messagebox.showerror("保存日志", str(exc), parent=self.root)

    def clear_logs(self) -> None:
        self._log_entries.clear()
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
