# -*- coding: utf-8 -*-
"""底部状态栏与侧栏队列角标。从主窗口拆出的独立组件。

vars 保留完整文字（兼容旧调用与测试），界面只显示精简的单行版本。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .theme import PALETTE as P
from ..netutil import human_size


class StatusBar:
    def __init__(self, app, parent, *, scale: float = 1.0) -> None:
        self.app = app
        root = app.root
        wrap = self.frame = ttk.Frame(parent, style="Status.TFrame")
        ttk.Frame(wrap, style="StatusLine.TFrame", height=1).pack(fill="x")
        line = ttk.Frame(wrap, padding=(22, 7, 22, 8), style="Status.TFrame")
        line.pack(fill="x")
        self.vars = {
            "accounts": tk.StringVar(master=root, value="当前可用账户：-/ -"),
            "remaining": tk.StringVar(master=root, value="今日剩余可下载：-"),
            "queue": tk.StringVar(master=root, value="下载队列：0"),
            "downloading": tk.StringVar(master=root, value="正在下载：0"),
            "completed": tk.StringVar(master=root, value="已完成：0"),
            "failed": tk.StringVar(master=root, value="失败：0"),
            "domain": tk.StringVar(master=root, value="当前 API 域名：-"),
            "network": tk.StringVar(master=root, value="网络状态：-"),
            "speed": tk.StringVar(master=root, value="下载速度：-"),
        }
        size = round(9 * scale)
        self.dot = tk.Canvas(line, width=size, height=size, highlightthickness=0, borderwidth=0)
        self.dot._zlib_keep_colors = True   # 主题刷新时不按普通 Canvas 改底色，由 paint_dot 负责
        self.dot.pack(side="left", padx=(0, 6))
        self.short = {key: tk.StringVar(master=root, value="-") for key in ("network", "account", "queue", "speed", "domain")}
        ttk.Label(line, textvariable=self.short["network"], style="Status.TLabel").pack(side="left")
        ttk.Label(line, text="｜", style="StatusSep.TLabel").pack(side="left", padx=8)
        self.account_label = ttk.Label(line, textvariable=self.short["account"], style="StatusStrong.TLabel")
        self.account_label.pack(side="left")
        ttk.Label(line, text="｜", style="StatusSep.TLabel").pack(side="left", padx=8)
        self.queue_label = ttk.Label(line, textvariable=self.short["queue"], style="Status.TLabel")
        self.queue_label.pack(side="left")
        ttk.Label(line, textvariable=self.short["domain"], style="Status.TLabel").pack(side="right")
        ttk.Label(line, text="｜", style="StatusSep.TLabel").pack(side="right", padx=8)
        self.speed_label = ttk.Label(line, textvariable=self.short["speed"], style="Status.TLabel")
        self.speed_label.pack(side="right")
        # 状态栏导航：点账户区去账户管理，点队列区/速度区去下载队列
        for widget, page in ((self.account_label, "accounts"), (self.queue_label, "queue"),
                             (self.speed_label, "queue")):
            widget.configure(cursor="hand2")
            widget.bind("<Button-1>", lambda event, key=page: app.show_page(key), add="+")
        self.badge = None
        self.badge_target = None
        self._last_ok = None
        self.paint_dot(None)
        from .theme import on_theme_change
        on_theme_change(self._recolor)

    def _recolor(self) -> None:
        self.paint_dot(self._last_ok)

    def attach_badge(self, nav_parent, target_button) -> None:
        self.badge = ttk.Label(nav_parent, style="NavBadge.TLabel")
        self.badge_target = target_button

    def paint_dot(self, ok) -> None:
        self._last_ok = ok
        size = int(self.dot.cget("width"))
        color = P["faint"] if ok is None else (P["success"] if ok else P["danger"])
        self.dot.configure(background=P["surface"])
        self.dot.delete("all")
        self.dot.create_oval(1, 1, size - 1, size - 1, fill=color, outline="")

    def update(self, stats) -> None:
        remaining = stats["remaining"]
        remaining = remaining if remaining is not None and remaining >= 0 else "未知"
        v = self.vars
        v["accounts"].set("当前可用账户：%d/%d" % (stats["accounts_usable"], stats["accounts_total"]))
        v["remaining"].set("今日剩余可下载：%s" % remaining)
        v["queue"].set("下载队列：%d" % stats["queue_total"])
        v["downloading"].set("正在下载：%d" % stats["downloading"])
        v["completed"].set("已完成：%d" % stats["completed"])
        v["failed"].set("失败：%d" % stats["failed"])
        v["domain"].set("当前 API 域名：%s" % (stats["domain"] or "-"))
        v["network"].set("网络状态：%s" % stats["network_text"])
        speed = float(stats.get("speed") or 0.0)
        speed_text = "%s/s" % (human_size(speed) or "0 B")
        v["speed"].set("下载速度：%s" % speed_text)
        s = self.short
        s["network"].set("网络：%s" % stats["network_text"])
        s["account"].set("账户 %d/%d · 今日剩余 %s" % (stats["accounts_usable"], stats["accounts_total"], remaining))
        s["queue"].set("队列 %d · 下载中 %d · 完成 %d · 失败 %d" % (
            stats["queue_total"], stats["downloading"], stats["completed"], stats["failed"]))
        s["speed"].set("速度 %s" % speed_text)
        s["domain"].set("API 域名：%s" % (stats["domain"] or "-").split("://", 1)[-1].rstrip("/"))
        self.paint_dot(stats["network_ok"])
        self.update_badge(stats)

    def update_badge(self, stats) -> None:
        """侧栏“下载队列”右侧的数字角标：显示进行中与等待中的任务数。"""
        if self.badge is None or self.badge_target is None:
            return
        active = stats["downloading"] + stats["waiting"] + stats.get("conditions", 0)
        if active > 0:
            self.badge.configure(text=str(active) if active < 100 else "99+")
            self.badge.place(in_=self.badge_target, relx=1.0, x=-8, rely=0.5, anchor="e")
            self.badge.lift()
        else:
            self.badge.place_forget()
