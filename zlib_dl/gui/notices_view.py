# -*- coding: utf-8 -*-
"""通知中心页面：下载完成 / 失败 / 额度 / 收录的集中时间线。

背景（评审 §4.10）：完成提示在标题栏一闪而过、失败只有队列里一行、额度耗尽要自己去账户页看，
用户在“我刚才那批下载到底怎么样了”时没有一处能一次看完。这里把通知集中成一张可筛选、
可跳转的表，并在侧栏给未读角标；通知只存在内存里，重启即清空。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ..notices import KINDS
from .widgets import DataTable, action_button

KIND_FILTERS = ("全部",) + tuple(KINDS.values())


class NoticesMixin:
    def _build_notices_page(self, parent) -> None:
        header = ttk.Frame(parent)
        header.pack(fill="x", pady=(0, 8))
        ttk.Label(header, text="通知中心", style="Heading.TLabel").pack(side="left")
        self.notices_hint = tk.StringVar(master=self.root, value="")
        ttk.Label(header, textvariable=self.notices_hint, style="Muted.TLabel").pack(side="left", padx=12)
        action_button(header, text="全部标为已读", icon="check", command=self.notices_mark_read).pack(side="right", padx=4)
        action_button(header, text="清空", icon="trash", command=self.notices_clear).pack(side="right", padx=4)

        filters = ttk.Frame(parent)
        filters.pack(fill="x", pady=(0, 8))
        ttk.Label(filters, text="类型：").pack(side="left")
        self.notices_filter = tk.StringVar(master=self.root, value="全部")
        combo = ttk.Combobox(filters, textvariable=self.notices_filter, values=list(KIND_FILTERS),
                             width=8, state="readonly")
        combo.pack(side="left", padx=4)
        combo.bind("<<ComboboxSelected>>", lambda event: self.refresh_notices())
        action_button(filters, text="刷新", icon="refresh", command=self.refresh_notices).pack(side="left", padx=4)
        ttk.Label(filters, text="双击一条通知可跳到相关页面（完成→下载历史、失败→下载队列、额度→账户管理）。",
                  style="Muted.TLabel").pack(side="left", padx=10)

        self.notices_table = DataTable(parent, columns=[
            ("time", "时间", 140), ("kind", "类型", 60), ("title", "标题", 280), ("detail", "详情", 420),
            ("state", "状态", 70)], height=18, on_double_click=self.notices_open)
        self.notices_table.frame.pack(fill="both", expand=True)
        self.notices_table.configure_layout(["time", "kind", "title", "detail", "state"],
                                            saved=self.ctx.settings.table_layouts.get("notices"),
                                            on_change=lambda layout: self._save_table_layout("notices", layout))
        self.notices_table.set_empty_state("还没有通知。\n下载完成、失败、额度不足与发现新书都会记录在这里。",
                                           action_text="去搜索", command=lambda: self.show_page("search"), icon="search")
        self._notice_records = {}

    def _on_show_notices(self) -> None:
        self.refresh_notices()

    def refresh_notices(self) -> None:
        center = getattr(self.ctx, "notices", None)
        if center is None:
            return
        label = self.notices_filter.get()
        wanted = ""
        for kind, text in KINDS.items():
            if text == label:
                wanted = kind
                break
        notices = center.items(kind=wanted)
        table = self.notices_table
        selected = (table.selected() or [""])[0]
        table.clear()
        self._notice_records = {}
        for index, notice in enumerate(notices):
            iid = "notice-%d-%d" % (index, int(notice.at * 1000))
            self._notice_records[iid] = notice
            table.add((notice.time_text(), notice.kind_label, notice.title, notice.detail,
                       "未读" if not notice.read else "已读"),
                      iid=iid, tags=(("odd",) if index % 2 else ()))
        total = center.count()
        unread = center.unread()
        self.notices_hint.set("共 %d 条，未读 %d 条（本次运行内有效）" % (total, unread))
        if selected and table.exists(selected):
            table.tree.selection_set(selected)
        table.show_view(("notices", wanted))   # 换了类型筛选就回到顶部
        self._update_notice_badge()

    def notices_mark_read(self) -> None:
        center = getattr(self.ctx, "notices", None)
        if center is None:
            return
        changed = center.mark_all_read()
        self.refresh_notices()
        if not changed:
            self.toast("没有未读通知", "info")

    def notices_clear(self) -> None:
        center = getattr(self.ctx, "notices", None)
        if center is None:
            return
        from tkinter import messagebox
        if not center.count():
            self.toast("通知中心已经是空的", "info")
            return
        if not messagebox.askyesno("清空通知", "清空全部 %d 条通知？此操作不可撤销。" % center.count(),
                                   parent=self.root):
            return
        center.clear()
        self.refresh_notices()

    def notices_open(self, event=None):
        """双击通知：跳到相关页面；有 task_id 时尽量选中队列里对应那一行。"""
        row = (self.notices_table.selected() or [""])[0]
        notice = self._notice_records.get(row)
        if notice is None:
            return "break"
        if not notice.read:
            notice.read = True
            center = getattr(self.ctx, "notices", None)
            if center is not None and center.unread() > 0:
                # 只把这一个标为已读：直接改对象后重算未读数
                with center._lock:  # noqa: SLF001 - 同模块内部状态，保持未读数一致
                    center._unread = max(0, center._unread - 1)
            self.refresh_notices()
        if notice.page:
            self.show_page(notice.page)
            if notice.task_id and notice.page == "queue":
                self._select_queue_task(notice.task_id)
        return "break"

    def _select_queue_task(self, task_id: str) -> None:
        table = getattr(self, "queue_table", None)
        iid = getattr(self, "_task_rows", {}).get(task_id)
        if table is None or not iid or not table.exists(iid):
            return
        table.tree.selection_set(iid)
        table.tree.focus(iid)
        try:
            table.tree.see(iid)
        except tk.TclError:
            pass
