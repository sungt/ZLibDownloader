# -*- coding: utf-8 -*-
"""零散的界面部件：浮动提示、统计卡片、输入框占位提示、简单对话框、可滚动面板（从 widgets.py 拆出）。"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from tkinter import ttk
from typing import Dict, Optional, Tuple

from .icons import button_icon
from .theme import FONT, PALETTE as P

from .styles import action_button

class ScrollablePanel(ttk.Frame):
    """表单可滚动，底部保存入口由外层保留；滚轮只作用于本面板。"""
    def __init__(self, parent, *, padding=14):
        super().__init__(parent)
        self.canvas = tk.Canvas(self, background=P['bg'], highlightthickness=0)
        bar = ttk.Scrollbar(self, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=bar.set)
        bar.pack(side='right', fill='y')
        self.canvas.pack(side='left', fill='both', expand=True)
        self.content = ttk.Frame(self.canvas, padding=padding)
        self.window = self.canvas.create_window(0, 0, anchor='nw', window=self.content)
        self.content.bind('<Configure>', lambda e: self.canvas.configure(scrollregion=self.canvas.bbox('all')))
        self.canvas.bind('<Configure>', lambda e: self.canvas.itemconfigure(self.window, width=e.width))
        self.winfo_toplevel().bind('<MouseWheel>', self.scroll, add='+')

    def scroll(self, event):
        widget = event.widget
        if widget.winfo_class() in ('TCombobox', 'TSpinbox', 'Listbox'):
            return
        while widget is not None:
            if widget is self:
                self.canvas.yview_scroll(-int(event.delta / 120), 'units')
                return 'break'
            widget = getattr(widget, 'master', None)


class Toast:
    """主窗口底部居中的浮动提示：几秒后自动消失，不打断操作。

    只用于“请先选择…”、“已保存”这类无需决定的提示；需要用户阅读细节或做选择的仍用对话框。
    新提示替换旧提示，不会堆叠成一串。点击提示可立即关闭。
    """

    KINDS = {"info": "accent", "success": "success", "warning": "warning", "error": "danger"}

    def __init__(self, root):
        self.root = root
        self.frame = None
        self.job = None

    def show(self, message: str, kind: str = "info", duration: int = 0, action=None) -> None:
        """action=(文字, 回调)：在提示右侧放一个可点的链接（如“查看队列”），点后关闭提示。"""
        from ..logs import log
        log.info("提示：%s", message.replace("\n", " "))
        self.hide()
        frame = self.frame = ttk.Frame(self.root, style="Toast.TFrame", padding=0)
        ttk.Frame(frame, style="Toast%s.TFrame" % kind.capitalize() if kind in self.KINDS else "ToastInfo.TFrame",
                  width=4).pack(side="left", fill="y")
        label = ttk.Label(frame, text=message, style="Toast.TLabel", wraplength=520, justify="left",
                          padding=(12, 9, 16, 9))
        label.pack(side="left")
        self.action_label = None
        if action:
            text, callback = action
            link = self.action_label = ttk.Label(frame, text=text + " →", style="ToastAction.TLabel",
                                                 cursor="hand2", padding=(0, 9, 16, 9))
            link.pack(side="left")

            def run(event=None, callback=callback):
                self.hide()
                callback()
                return "break"
            link.bind("<Button-1>", run)
        for widget in (frame, label):
            widget.bind("<Button-1>", lambda event: self.hide())
        frame.place(relx=0.5, rely=1.0, y=-56, anchor="s")
        frame.lift()
        duration = duration or min(7000, 2600 + 45 * len(message) + (1800 if action else 0))
        self.job = self.root.after(duration, self.hide)

    def hide(self) -> None:
        if self.job is not None:
            try:
                self.root.after_cancel(self.job)
            except tk.TclError:
                pass
            self.job = None
        if self.frame is not None:
            try:
                self.frame.destroy()
            except tk.TclError:
                pass
            self.frame = None

    def text(self) -> str:
        """当前显示的提示文字（测试与无障碍读取用）；没有提示时为空字符串。"""
        if self.frame is None:
            return ""
        for child in self.frame.winfo_children():
            if child.winfo_class() == "TLabel":
                return str(child.cget("text"))
        return ""


def card(parent: tk.Misc, title: str, *, bar: bool = False, icon: str = "") -> Tuple[ttk.Frame, ttk.Label]:
    """首页统计卡片：返回 (frame, value_label)。

    版式：左上角浅黛青图标块 + 小标题，下面一行大号数字，再下面一行说明（frame.caption，
    由调用方填写，如“今日已用 6”）。bar=True 时在说明上方铺一条额度进度条画布（frame.bar_canvas）。
    内边距保持紧凑：1024×640 下卡片加其它区块要能留出表格空间。
    """
    frame = ttk.Frame(parent, style="CardBorder.TFrame", padding=1)
    inner = ttk.Frame(frame, style="Card.TFrame", padding=(14, 10, 14, 10))
    inner.pack(fill="both", expand=True)
    top = ttk.Frame(inner, style="Card.TFrame")
    top.pack(fill="x")
    if icon:
        photo = button_icon(inner, icon, P["accent"])
        chip = ttk.Label(top, image=photo, style="CardIcon.TLabel", padding=5)
        chip._zlib_icon = (icon, photo)
        chip.pack(side="left", padx=(0, 8))
        frame.icon_label = chip
    ttk.Label(top, text=title, style="CardTitle.TLabel").pack(side="left")
    value = ttk.Label(inner, text="-", style="CardValue.TLabel")
    value.pack(anchor="w", pady=(4, 0))
    if bar:
        unit = float(parent.winfo_toplevel().tk.call("tk", "scaling")) / (96 / 72)
        canvas = tk.Canvas(inner, height=max(4, round(5 * unit)), highlightthickness=0, bd=0, bg=P["surface"])
        canvas._zlib_keep_colors = True  # 背景由额度条自己按主题重画
        canvas.pack(fill="x", pady=(4, 0))
        frame.bar_canvas = canvas
    caption = ttk.Label(inner, text="", style="CardCaption.TLabel")
    caption.pack(anchor="w", pady=(3 if bar else 1, 0))
    frame.caption = caption
    return frame, value


def recolor_card_icons(root) -> None:
    """主题切换后重画卡片图标（图标按颜色缓存）。"""
    stack = [root]
    while stack:
        widget = stack.pop()
        try:
            stack.extend(widget.winfo_children())
        except tk.TclError:
            continue
        info = getattr(widget, "_zlib_icon", None)
        if info:
            photo = button_icon(widget, info[0], P["accent"])
            widget._zlib_icon = (info[0], photo)
            try:
                widget.configure(image=photo)
            except tk.TclError:
                pass


def friendly_time(stamp: str, *, now: Optional[datetime] = None) -> str:
    """列表里的时间更易读：今天 / 昨天 只显示时分，本年显示月-日 时:分，其它保留日期。"""
    try:
        moment = datetime.strptime(str(stamp)[:19], "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return str(stamp or "")
    now = now or datetime.now()
    days = (now.date() - moment.date()).days
    if days == 0:
        return "今天 " + moment.strftime("%H:%M")
    if days == 1:
        return "昨天 " + moment.strftime("%H:%M")
    if moment.year == now.year:
        return moment.strftime("%m-%d %H:%M")
    return moment.strftime("%Y-%m-%d")


def placeholder(entry, variable, text: str):
    """给输入框加灰色占位提示：有内容或获得焦点时隐藏；点提示文字也会聚焦输入框。"""
    hint = ttk.Label(entry, text=text, style="Placeholder.TLabel", cursor="xterm")

    def update(*_):
        try:
            if variable.get() or entry.focus_get() is entry:
                hint.place_forget()
            else:
                hint.place(x=10, rely=0.5, anchor="w")
        except (tk.TclError, KeyError):
            pass
    hint.bind("<Button-1>", lambda event: (entry.focus_set(), update()))
    entry.bind("<FocusIn>", update, add="+")
    entry.bind("<FocusOut>", update, add="+")
    variable.trace_add("write", update)
    pending = entry.after_idle(update)

    def cancel(event):
        # 输入框在空闲回调执行前就被销毁（对话框一闪而过、测试结束）：取消回调，
        # 否则 Tk 会报 invalid command name "…update"
        if event.widget is entry:
            try:
                entry.after_cancel(pending)
            except (tk.TclError, ValueError):
                pass
    entry.bind("<Destroy>", cancel, add="+")
    return hint


def ask_string(parent: tk.Misc, title: str, prompt: str, *, initial: str = "",
               show: Optional[str] = None) -> Optional[str]:
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.transient(parent)
    dialog.resizable(False, False)
    result: Dict[str, Optional[str]] = {"value": None}
    ttk.Label(dialog, text=prompt).grid(row=0, column=0, columnspan=2, sticky="w", padx=12, pady=(12, 4))
    var = tk.StringVar(master=dialog, value=initial)
    entry = ttk.Entry(dialog, textvariable=var, width=42, show=show)
    entry.grid(row=1, column=0, columnspan=2, sticky="ew", padx=12)
    entry.focus_set()

    def ok(event=None):
        result["value"] = var.get()
        dialog.destroy()

    def cancel(event=None):
        dialog.destroy()

    buttons = ttk.Frame(dialog)
    buttons.grid(row=2, column=0, columnspan=2, sticky="e", padx=12, pady=12)
    action_button(buttons, text="确定", command=ok).pack(side="right", padx=(6, 0))
    action_button(buttons, text="取消", command=cancel).pack(side="right")
    dialog.bind("<Return>", ok)
    dialog.bind("<Escape>", cancel)
    dialog.grab_set()
    dialog.wait_window()
    return result["value"]


def show_text_dialog(parent: tk.Misc, title: str, text: str, *, width: int = 90, height: int = 24) -> None:
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.transient(parent)
    frame = ttk.Frame(dialog, padding=8)
    frame.pack(fill="both", expand=True)
    widget = tk.Text(frame, width=width, height=height, wrap="word", font=(FONT, 9))
    scroll = ttk.Scrollbar(frame, orient="vertical", command=widget.yview)
    widget.configure(yscrollcommand=scroll.set)
    widget.grid(row=0, column=0, sticky="nsew")
    scroll.grid(row=0, column=1, sticky="ns")
    frame.rowconfigure(0, weight=1)
    frame.columnconfigure(0, weight=1)
    widget.insert("1.0", text)
    widget.configure(state="disabled")
    action_button(dialog, text="关闭", command=dialog.destroy).pack(pady=(0, 8))
    dialog.grab_set()


def show_busy(parent: tk.Misc, title: str, message: str) -> tk.Toplevel:
    dialog = tk.Toplevel(parent)
    dialog.title(title)
    dialog.transient(parent)
    dialog.resizable(False, False)
    ttk.Label(dialog, text=message, padding=(24, 18)).pack()
    progress = ttk.Progressbar(dialog, mode="indeterminate", length=260, style="Horizontal.TProgressbar")
    progress.pack(padx=24, pady=(0, 18))
    progress.start(12)
    try:
        dialog.grab_set()
    except Exception:
        pass
    return dialog
