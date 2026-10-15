# -*- coding: utf-8 -*-
"""侧栏导航容器：内容高于窗口时自动滚动，保证小窗口下所有入口都能点到。

背景：导航按钮按 pack(side='top') 依次排列，底部固定区（主题切换/退出）用 pack(side='bottom')，
窗口高度不足时 Tk 会把最后排的按钮压成 0 高度——1024×640 下“日志”“帮助与关于”会直接消失，
且没有任何提示。这里把导航项放进 Canvas，超出可视高度时显示滚动条。

线程规则：只做界面，不发起网络与磁盘请求。
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .theme import PALETTE as P

# 鼠标滚轮只在指针位于本容器内时生效，避免与设置页的 ScrollablePanel 抢事件。
_WHEEL_EVENTS = ("<MouseWheel>", "<Button-4>", "<Button-5>")


class NavPanel(ttk.Frame):
    """可滚动的侧栏。导航项放进 content，底部固定按钮放进 footer（始终可见）。"""

    def __init__(self, parent, *, width: int, padding=(10, 18, 10, 14)) -> None:
        super().__init__(parent, width=width, style="Sidebar.TFrame")
        self.pack_propagate(False)
        # footer 先 pack：pack 先分配的控件优先得到空间，否则 expand 的 canvas 会把底部挤没。
        self.footer = ttk.Frame(self, style="Sidebar.TFrame")
        self.footer.pack(side="bottom", fill="x")
        self.canvas = tk.Canvas(self, background=P["sidebar"], highlightthickness=0, borderwidth=0)
        # 侧栏底色不是窗口 bg，切主题时要按 sidebar 重刷（见 theme.refresh_widgets）
        self.canvas._zlib_sidebar_canvas = True
        self.bar = ttk.Scrollbar(self, orient="vertical", command=self.canvas.yview,
                                 style="Sidebar.Vertical.TScrollbar")
        self.canvas.configure(yscrollcommand=self._on_scroll)
        self.canvas.pack(side="left", fill="both", expand=True)
        # 导航项画在 canvas 里；footer 直接放进 NavPanel（side='bottom'），不受滚动影响。
        self.content = ttk.Frame(self.canvas, style="Sidebar.TFrame", padding=padding)
        self._window = self.canvas.create_window(0, 0, anchor="nw", window=self.content)
        self._scrollbar_visible = False
        self._content_height = 0
        self._viewport_height = 0
        self.content.bind("<Configure>", self._on_content_configure, add="+")
        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        for sequence in _WHEEL_EVENTS:
            self.canvas.bind(sequence, self._on_wheel, add="+")
            self.content.bind(sequence, self._on_wheel, add="+")

    # —— 尺寸 ——

    def _on_content_configure(self, event=None) -> None:
        self._content_height = self.content.winfo_reqheight()
        self.canvas.configure(scrollregion=(0, 0, self.canvas.winfo_width(), self._content_height))
        self._sync_scrollbar()

    def _on_canvas_configure(self, event=None) -> None:
        if event is not None:
            self._viewport_height = int(event.height)
            self.canvas.itemconfigure(self._window, width=int(event.width))
        self._sync_scrollbar()

    def _sync_scrollbar(self) -> None:
        """只在内容确实超出时显示滚动条；否则隐藏，避免无谓占用宽度。"""
        needed = self._content_height > self._viewport_height + 1
        if needed == self._scrollbar_visible:
            return
        self._scrollbar_visible = needed
        if needed:
            self.bar.pack(side="right", fill="y")
        else:
            self.bar.pack_forget()
            self.canvas.yview_moveto(0.0)

    def _on_scroll(self, first, last) -> None:
        """滚动条位置变化：同步滑块，并按需显示/隐藏（内容刚好装得下时不显示）。"""
        if float(first) <= 0.0 and float(last) >= 1.0:
            if self._scrollbar_visible:
                self._scrollbar_visible = False
                self.bar.pack_forget()
        elif not self._scrollbar_visible:
            self._scrollbar_visible = True
            self.bar.pack(side="right", fill="y")
        self.bar.set(first, last)

    # —— 滚轮 ——

    def _on_wheel(self, event) -> None:
        if not self._scrollbar_visible:
            return None
        delta = -1 if getattr(event, "delta", 0) > 0 or getattr(event, "num", 0) == 4 else 1
        self.canvas.yview_scroll(delta, "units")
        return "break"

    # —— 供外部使用 ——

    def ensure_visible(self, widget) -> None:
        """把某个导航项滚进可视区（用于程序化切换页面时）。"""
        if not self._scrollbar_visible:
            return
        try:
            top = widget.winfo_y()
            bottom = top + widget.winfo_height()
        except tk.TclError:
            return
        view = self.canvas.canvasy(0)
        height = self.canvas.winfo_height()
        if top < view:
            self.canvas.yview_moveto(max(0.0, top / max(1, self._content_height)))
        elif bottom > view + height:
            offset = (bottom - height) / max(1, self._content_height)
            self.canvas.yview_moveto(max(0.0, min(1.0, offset)))

    def apply_width(self, width: int) -> None:
        """侧栏宽度改变（收窄导航开关）时同步画布。"""
        self.configure(width=width)
        self.canvas.configure(width=max(1, width))
