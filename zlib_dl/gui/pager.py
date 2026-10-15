# -*- coding: utf-8 -*-
"""统一分页条：上一页 / 下一页 / 跳页 / 每页条数。

搜索、最近收录、下载历史、本地书库共用同一套控件与顺序。翻页、跳页与
每页条数的回调由各页面提供；“每页条数”的选项都来自
config.PAGE_SIZE_CHOICES（搜索 / 收录走服务器分页，单页上限 50）。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from .widgets import action_button


class PagerBar:
    def __init__(self, parent, *, on_page, on_jump=None, on_size=None, sizes=(50, 100, 200),
                 size=100, status_var=None, status_wraplength=470, extra=()):
        self.on_page = on_page
        self.on_jump = on_jump
        self.on_size = on_size
        self.frame = ttk.Frame(parent)
        self.prev = action_button(self.frame, text="上一页", command=lambda: self._step(-1), state="disabled")
        self.prev.pack(side="left")
        self.next = action_button(self.frame, text="下一页", command=lambda: self._step(1), state="disabled")
        self.next.pack(side="left", padx=3)
        self.page_var = tk.StringVar(master=self.frame, value="1")
        entry = ttk.Entry(self.frame, textvariable=self.page_var, width=4)
        entry.pack(side="left", padx=(6, 2))
        entry.bind("<Return>", lambda event: self.jump())
        self.jump_button = action_button(self.frame, text="跳页", icon="right", command=self.jump)
        self.jump_button.pack(side="left")
        for text, command, icon in extra:
            action_button(self.frame, text=text, icon=icon, command=command).pack(side="left", padx=3)
        self.size_var = tk.StringVar(master=self.frame, value=str(size))
        self.size_box = None
        if on_size is not None:
            ttk.Label(self.frame, text="每页", style="Muted.TLabel").pack(side="left", padx=(12, 2))
            self.size_box = ttk.Combobox(self.frame, textvariable=self.size_var, state="readonly", width=5,
                                         values=[str(value) for value in sizes])
            self.size_box.pack(side="left")
            self.size_box.bind("<<ComboboxSelected>>", self._size_selected)
        self.status_label = None
        if status_var is not None:
            self.status_label = ttk.Label(self.frame, textvariable=status_var, style="Muted.TLabel",
                                          wraplength=status_wraplength)
            self.status_label.pack(side="left", padx=10)

    # —— 读取与状态 ——

    def page(self) -> int:
        try:
            return max(1, int(self.page_var.get()))
        except (TypeError, ValueError):
            return 1

    def size(self) -> int:
        try:
            return int(self.size_var.get())
        except (TypeError, ValueError):
            return 50

    def set_page(self, page, total_pages) -> None:
        """按当前页 / 总页数启停按钮，并把当前页回填到跳页输入框。"""
        try:
            total = max(1, int(total_pages))
        except (TypeError, ValueError):
            total = 1
        try:
            current = max(1, min(total, int(page)))
        except (TypeError, ValueError):
            current = 1
        self.page_var.set(str(current))
        self.prev.configure(state="normal" if current > 1 else "disabled")
        self.next.configure(state="normal" if current < total else "disabled")

    # —— 交互 ——

    def _step(self, delta: int) -> None:
        self.on_page(max(1, self.page() + delta))

    def jump(self) -> None:
        try:
            page = int(self.page_var.get().strip())
        except (TypeError, ValueError):
            page = 0
        if page < 1:
            messagebox.showinfo("跳页", "请输入正整数页码", parent=self.frame)
            return
        if self.on_jump is not None:
            self.on_jump(page)
        else:
            self.on_page(page)

    def _size_selected(self, event=None) -> None:
        if self.on_size is not None:
            self.on_size(self.size())
