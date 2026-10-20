"""统一下载入口：只有一个“开始下载 N 本”主按钮，点击后留在当前页面开始下载。

以前主按钮旁还有“下载选项 ▾”（加入待开始 / 留在本页 / 打开队列），两个按钮挤在一起、
而且默认会跳到下载队列，打断继续挑书。现在合并为一个按钮：
- 单击：立即开始下载，留在本页，底部提示一次“已开始下载 N 本”（提示里可以直接去队列）；
- 右键（或 Shift+F10 / 菜单键）：低频操作“加入待开始队列（暂不下载）”。
"""
import tkinter as tk
from tkinter import ttk
from .widgets import action_button


class DownloadControls(ttk.Frame):
    MENU_PLANNED, MENU_START = 0, 1

    def __init__(self, parent, host, command, *, count=True, enabled=True, **kwargs):
        super().__init__(parent, **kwargs)
        self.host, self.command, self.with_count = host, command, count
        self.start = action_button(self, text='开始下载 0 本' if count else '下载此版本',
                                   icon='download', role='primary', command=lambda: command(False, False))
        self.start.pack(side='left')
        # 兼容旧代码：仍提供 more 属性，但它就是主按钮本身，不再单独显示。
        self.more = self.start
        self.menu = tk.Menu(self, tearoff=False)
        self.menu.add_command(label='加入待开始队列（暂不下载）', command=lambda: command(True, False))
        self.menu.add_command(label='开始下载', command=lambda: command(False, False))
        for sequence in ('<Button-3>', '<Shift-F10>', '<App>'):
            try:
                self.start.bind(sequence, lambda event: self.popup(event))
            except tk.TclError:   # 部分平台没有 <App> 键名
                pass
        self.set_count(0, enabled=enabled)

    def set_count(self, count, *, enabled=None):
        active = count > 0 if enabled is None else enabled
        if self.with_count:
            self.start.configure(text='开始下载 %d 本' % count)
        self.start.configure(state='normal' if active else 'disabled')
        for index in (self.MENU_PLANNED, self.MENU_START):
            self.menu.entryconfigure(index, state='normal' if active else 'disabled')
        refresh = getattr(self.master, 'refresh', None)
        if refresh:
            refresh()

    def popup(self, event=None):
        if str(self.start.cget('state')) == 'disabled':
            return 'break'
        try:
            if event is not None and getattr(event, 'x_root', 0):
                x, y = event.x_root, event.y_root
            else:
                x, y = self.start.winfo_rootx(), self.start.winfo_rooty() + self.start.winfo_height()
            self.menu.tk_popup(x, y)
        finally:
            self.menu.grab_release()
        return 'break'


def should_open_queue(host, jump):
    """开始下载后是否切到下载队列：只有调用方明确要求（jump=True）时才切换，默认留在本页。"""
    return jump is True
