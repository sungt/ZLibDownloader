# -*- coding: utf-8 -*-
"""快捷键帮助浮层（F1 或 ?）：分组列出全部键盘操作，Esc 关闭。

数据放在 SHORTCUT_GROUPS 里，界面只负责渲染；测试可以直接断言数据与窗口内容一致。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

SHORTCUT_GROUPS = (
    ("全局", (
        ("Ctrl+K", "命令面板：跳页面、执行动作、搜索已下载的书"),
        ("Ctrl+V", "（不在输入框时）识别剪贴板：图片转到图片找书；链接、ISBN、书名清单走批量功能，单行文字直接搜索"),
        ("Ctrl+F", "跳到搜索输入框"),
        ("Ctrl+1…9 / Alt+1…9", "切换左侧页面（第 1…9 个）"),
        ("Ctrl+, / Alt+,", "打开设置页"),
        ("Alt+S / Alt+Q", "搜索页 / 下载队列（Alt+H 历史、Alt+L 书库、Alt+N 通知、Alt+A 账户）"),
        ("Ctrl+Enter", "搜索页下载勾选；最近收录页加入收录"),
        ("F5", "刷新当前页"),
        ("F1 或 ?", "打开 / 关闭本帮助"),
        ("Ctrl+Q", "退出程序"),
    )),
    ("列表与表格", (
        ("Space", "勾选 / 取消当前行"),
        ("Enter", "打开当前行详情、本地预览或失败原因，不改变勾选"),
        ("Shift+点击 / Shift+方向键", "范围选择"),
        ("Ctrl+A", "全选本页"),
        ("Ctrl+C", "按当前可见列复制选中行（制表符文本，可粘贴 Excel）"),
        ("Ctrl+Shift+C / Ctrl+X", "复制 / 剪切选中书目的本地文件，到资源管理器目标文件夹里 Ctrl+V 粘贴"),
        ("Shift+F10", "打开右键菜单"),
        ("Delete", "队列移出任务；历史仅删记录；书库回收文件并移除记录"),
        ("双击表头分隔线", "按表头与内容自适应列宽"),
        ("拖动表头", "调整列宽，或把列拖到想要的位置"),
        ("Esc", "关闭浮层 / 取消选择"),
    )),
    ("下载队列", (
        ("拖动未开始任务", "调整下载顺序，规则与上移 / 下移一致"),
        ("双击失败任务", "设置双击为“打开”后，可查看完整错误原文"),
        ("右键失败任务", "重试、重新登录、检测域名、复制错误、全选同类失败"),
        ("Alt+P / Alt+E", "搜索页：全选 PDF / 全选 EPUB"),
    )),
)


def show_shortcuts_dialog(app):
    """打开（或置顶）快捷键浮层；返回 Toplevel，便于测试断言。"""
    existing = getattr(app, "shortcuts_window", None)
    if existing is not None:
        try:
            if existing.winfo_exists():
                existing.deiconify()
                existing.lift()
                existing.focus_force()
                return existing
        except tk.TclError:
            pass
    window = tk.Toplevel(app.root)
    window.withdraw()
    app.shortcuts_window = window
    window.title("快捷键帮助")
    window.transient(app.root)
    window.resizable(False, False)
    window.protocol("WM_DELETE_WINDOW", window.destroy)
    body = ttk.Frame(window, padding=18)
    body.pack(fill="both", expand=True)
    header = ttk.Frame(body)
    header.pack(fill="x")
    ttk.Label(header, text="快捷键", style="Heading.TLabel").pack(side="left")
    ttk.Label(header, text="按 F1、? 或 Esc 关闭", style="Muted.TLabel").pack(side="right", pady=(8, 0))
    window.shortcut_rows = []
    for title, rows in SHORTCUT_GROUPS:
        ttk.Label(body, text=title, style="Info.TLabel").pack(anchor="w", pady=(12, 2))
        for keys, action in rows:
            row = ttk.Frame(body)
            row.pack(fill="x", anchor="w", pady=1)
            ttk.Label(row, text=keys, style="Info.TLabel", width=20, anchor="w").pack(side="left")
            ttk.Label(row, text=action, style="TLabel").pack(side="left")
            window.shortcut_rows.append((keys, action))
    footer = ttk.Frame(body)
    footer.pack(fill="x", pady=(14, 0))
    ttk.Button(footer, text="关闭", command=window.destroy).pack(side="right")
    ttk.Label(footer, text="鼠标悬停状态栏或按钮可查看文字提示；状态不只用颜色表示。",
              style="Muted.TLabel").pack(side="left")
    for sequence in ("<Escape>", "<F1>", "<question>"):
        window.bind(sequence, lambda event: window.destroy())
    window.update_idletasks()
    parent = app.root
    x = parent.winfo_rootx() + max(0, (parent.winfo_width() - window.winfo_reqwidth()) // 2)
    y = parent.winfo_rooty() + max(0, (parent.winfo_height() - window.winfo_reqheight()) // 4)
    window.geometry("+%d+%d" % (x, y))
    window.deiconify()
    window.focus_force()
    return window
