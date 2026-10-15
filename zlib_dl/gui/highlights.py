# -*- coding: utf-8 -*-
"""“本次更新亮点”：升级后的第一次启动弹出一次，之后可从“关于”或命令面板再看。

亮点文案与更新记录分开维护：这里只放用户最该知道的 3–5 条，
完整内容仍在 docs/更新记录.txt。版本没有配置亮点时静默跳过。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .. import config
from .widgets import action_button

RELEASE_HIGHLIGHTS = {
    "1.18.1": [
        "修复：深色切回浅色后，侧栏空白区被刷成白色。",
    ],
    "1.18.0": [
        "首次启动向导：三步选好下载目录、添加账户、试搜一本书。",
        "下载完成通知可点击：直接打开文件所在目录并选中它。",
        "升级后的第一次启动弹出“本次更新亮点”，可在“关于”页或 Ctrl+K 命令面板随时再看。",
        "下载历史、通知中心、首页“今日完成”等空状态都带一个主操作按钮，一步开始下一步。",
    ],
    "1.17.0": [
        "“显示列”菜单新增全选列 / 全不选列与调整列顺序（逐列上移 / 下移）。",
        "返回搜索、最近收录、队列、历史、书库时回到离开时的滚动位置。",
        "各列表右键统一提供打开详情、复制书名 / 作者 / 书目链接。",
        "搜索、收录、历史、书库共用分页条，并可自选每页条数。",
    ],
}


def highlights_for(version=None, *, table=None):
    """返回该版本的亮点列表；没有配置时返回空列表。"""
    table = RELEASE_HIGHLIGHTS if table is None else table
    return list((table or {}).get(str(version or "").strip(), ()))


def show_release_highlights(app, version: str = ""):
    """弹出亮点窗口并把版本记为“已看过”；没有亮点时不做任何事。"""
    version = str(version or config.APP_VERSION)
    items = highlights_for(version)
    if not items:
        return None
    try:
        app.ctx.update_settings(seen_version=version)
    except Exception:  # noqa: BLE001 - 记忆失败最多下次再弹一次
        pass
    window = tk.Toplevel(app.root)
    window.title("本次更新亮点")
    window.transient(app.root)
    window.resizable(False, False)
    body = ttk.Frame(window, padding=18)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="%s v%s 更新亮点" % (config.APP_NAME, version), style="Heading.TLabel").pack(anchor="w")
    ttk.Label(body, text="本次启动只提示一次；完整改动见“更新记录”。", style="Muted.TLabel").pack(anchor="w", pady=(4, 10))
    for item in items:
        ttk.Label(body, text="•  " + item, wraplength=540, justify="left").pack(anchor="w", pady=3)
    buttons = ttk.Frame(body)
    buttons.pack(fill="x", pady=(14, 0))
    action_button(buttons, text="查看完整更新记录", icon="book",
                  command=lambda: app.open_help("更新记录.txt")).pack(side="left")
    action_button(buttons, text="知道了", icon="check", role="accent",
                  command=window.destroy).pack(side="right")
    window.bind("<Escape>", lambda event: window.destroy())
    try:
        window.update_idletasks()
        x = app.root.winfo_rootx() + max(0, (app.root.winfo_width() - window.winfo_reqwidth()) // 2)
        y = app.root.winfo_rooty() + max(0, (app.root.winfo_height() - window.winfo_reqheight()) // 3)
        window.geometry("+%d+%d" % (x, y))
    except tk.TclError:
        pass
    app._highlights_window = window
    return window
