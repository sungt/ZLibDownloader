"""刷新按钮的下压、凹陷、回弹反馈；主线程 after 驱动，不延迟业务请求。"""
from tkinter import ttk

from .theme import PALETTE as P


class RefreshButtonMotion:
    FRAMES = (
        # 颜色写色板键名，播放时取当前主题的值
        (0, 3, 'accent_pressed', 'sunken'),
        (75, 3, 'accent_pressed', 'sunken'),
        (115, 2, 'accent_pressed', 'sunken'),
        (150, 0, 'accent', 'raised'),
        (190, -2, 'accent_hover', 'raised'),
        (230, -1, 'accent_hover', 'raised'),
        (270, 1, 'accent', 'raised'),
        (315, 0, None, 'raised'),
    )

    def __init__(self, button, command):
        self.button, self.command = button, command
        self.style = ttk.Style(button)
        self.base = button.cget('style') or 'TButton'
        self.name = 'Refresh%d.%s' % (id(button), self.base)
        self.jobs = []
        self.active = False
        self.phase = 'rest'
        self.color = self.style.lookup(self.base, 'background') or P['accent']
        self.primary = getattr(button, '_semantic_role', '') == 'primary'
        button.configure(style=self.name, command=self.invoke)
        button.bind('<ButtonPress-1>', self.press, add='+')
        button.bind('<ButtonRelease-1>', self.release, add='+')
        button.bind('<Destroy>', self.destroy, add='+')
        self.frame(0, None, 'raised')

    def frame(self, offset, color, relief):
        if not self.button.winfo_exists():
            return
        if offset == 0 and relief == 'raised' and color is None:
            # 静止：与同类按钮完全一致，只在按下/回弹过程中显示立体感
            for option in ('background', 'relief', 'borderwidth', 'lightcolor', 'darkcolor', 'padding', 'bordercolor'):
                value = self.style.lookup(self.base, option)
                if value not in ('', None):
                    self.style.configure(self.name, **{option: value})
            mapping = self.style.map(self.base)
            self.style.map(self.name, **{key: value for key, value in mapping.items()})
            self.style.map(self.name, relief=[])
            self.phase = 'rest'
            return
        sunken = relief == 'sunken'
        color = P.get(color, color) if color else None
        background = (color or self.color) if self.primary else (
            P['accent_soft_pressed'] if sunken else P['surface'] if offset < 0 else self.color)
        light = P['accent_pressed'] if sunken else P['accent_border']
        dark = P['accent_border'] if sunken else P['accent_pressed']
        self.style.configure(self.name, background=background, relief=relief,
            borderwidth=2, lightcolor=light, darkcolor=dark,
            padding=(12 + offset, 6 + offset, 12 - offset, 6 - offset))
        self.style.map(self.name,
            background=[('disabled', P['subtle']), ('!disabled', background)],
            relief=[('!disabled', relief)],
            lightcolor=[('!disabled', light)],
            darkcolor=[('!disabled', dark)])
        self.phase = 'pressed' if sunken else 'rebound' if offset < 0 else 'rest'

    def recolor(self):
        """主题切换后重新读取基础样式颜色。"""
        self.color = self.style.lookup(self.base, 'background') or P['accent']
        if not self.active:
            self.frame(0, None, 'raised')

    def press(self, event=None):
        if not self.active and not self.button.instate(['disabled']):
            self.frame(3, 'accent_pressed', 'sunken')

    def release(self, event=None):
        # 原生 Button 类绑定将在本回调之后决定是否 invoke；拖出按钮不执行请求。
        if not self.active:
            self.jobs.append(self.button.after_idle(self.reset_if_idle))

    def reset_if_idle(self):
        if not self.active:
            self.jobs.clear()
            self.frame(0, None, 'raised')

    def invoke(self):
        if self.active or self.button.instate(['disabled']):
            return
        self.active = True
        self.index = 0
        _, offset, color, relief = self.FRAMES[0]
        self.frame(offset, color, relief)
        self.jobs.append(self.button.after(self.FRAMES[1][0], self.advance))
        if self.command is not None:
            return self.command()

    def advance(self):
        # 分帧安排下一帧，避免列表更新较慢时多个过期帧在同一次 update 中全部跳完。
        self.index += 1
        moment, offset, color, relief = self.FRAMES[self.index]
        self.frame(offset, color, relief)
        if self.index + 1 < len(self.FRAMES):
            delay = self.FRAMES[self.index + 1][0] - moment
            self.jobs.append(self.button.after(delay, self.advance))
        else:
            self.jobs.append(self.button.after(20, self.finish))

    def finish(self):
        self.active = False
        self.jobs.clear()
        self.frame(0, None, 'raised')

    def destroy(self, event=None):
        for job in self.jobs:
            try:
                self.button.after_cancel(job)
            except Exception:
                pass
        self.jobs.clear()
