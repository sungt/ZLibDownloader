# -*- coding: utf-8 -*-
"""Tkinter 通用控件：数据表格、对话框、主题。

规则：本模块（以及 gui/ 下所有文件）不做任何网络请求，只与 AppContext 交互；
后台线程只往事件队列投递消息，由主线程处理。
"""

from __future__ import annotations

import os
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from ..models import Book, DownloadTask, TaskStatus, normalize_year
from ..netutil import human_size, human_speed
from ..services.douban import text_for
from .icons import button_icon
from .theme import (FONT, PALETTE as P, apply_palette, install_elements, install_toplevel_hook,
                    refresh_widgets, resolve_mode, on_theme_change)

BUTTON_STYLES = {"primary": "Primary.TButton", "accent": "Accent.TButton", "danger": "Danger.TButton",
                 "secondary": "TButton", "nav": "Nav.TButton", "nav_active": "NavActive.TButton",
                 "link": "Link.TButton"}
def button_color(role: str) -> str:
    """按钮图标颜色；每次从当前色板取，深浅主题切换后自动变化。"""
    return P[{"primary": "on_accent", "accent": "accent", "danger": "danger", "secondary": "text",
              "nav": "sidebar_text", "nav_active": "sidebar_brand", "link": "accent"}[role]]
BUTTON_SPECS = {
    "搜索": ("search", "primary"), "查询": ("search", "primary"), "下载选中": ("download", "primary"),
    "保存设置": ("save", "primary"), "添加账户": ("plus", "primary"), "添加": ("plus", "accent"),
    "确定": ("check", "primary"), "刷新今日新书": ("refresh", "primary"), "继续全部": ("play", "primary"),
    "加入下载队列": ("queue", "accent"), "解析并加入队列": ("queue", "accent"), "仍然重新下载": ("download", "primary"),
    "保存日志": ("save", "primary"), "重新登录": ("user", "accent"),
    "复制书名": ("copy", "secondary"), "复制作者": ("copy", "secondary"), "复制日志": ("copy", "secondary"),
    "打开详情": ("book", "secondary"), "打开网页": ("external", "secondary"),
    "打开下载目录": ("folder", "secondary"), "打开目录": ("folder", "secondary"),
    "打开数据目录": ("folder", "secondary"), "打开": ("folder", "secondary"), "浏览…": ("folder", "secondary"),
    "打开文件": ("book", "secondary"), "打开日志文件": ("file", "secondary"),
    "暂停全部": ("pause", "secondary"), "取消任务": ("close", "danger"),
    "全部：暂停": ("pause", "secondary"), "全部：继续": ("play", "secondary"),
    "删除任务": ("trash", "danger"), "删除账户": ("trash", "danger"),
    "删除历史记录": ("trash", "danger"), "清空历史": ("trash", "danger"),
    "清空已完成": ("trash", "secondary"), "清空日志": ("trash", "secondary"),
    "清除搜索缓存": ("trash", "secondary"), "清除封面缓存": ("trash", "secondary"),
    "重新下载失败项目": ("refresh", "accent"), "重新下载": ("download", "accent"),
    "刷新状态": ("refresh", "secondary"), "刷新全部": ("refresh", "secondary"), "刷新": ("refresh", "secondary"),
    "启用/禁用": ("power", "secondary"), "测试账户": ("check", "secondary"), "修改备注": ("edit", "secondary"),
    "检测域名": ("globe", "accent"), "恢复默认": ("refresh", "secondary"), "重置": ("refresh", "secondary"),
    "移除": ("minus", "secondary"), "↑ 上移": ("none", "secondary"), "↓ 下移": ("none", "secondary"),
    "上一页": ("left", "secondary"), "下一页": ("right", "secondary"),
    "只看简体中文": ("language", "secondary"), "只看繁体中文": ("language", "secondary"),
    "全部今日新书": ("book", "secondary"), "到搜索页": ("search", "accent"),
    "关闭": ("close", "secondary"), "取消": ("close", "secondary"),
    "取消选择": ("close", "secondary"),
    "显示列": ("settings", "secondary"),
    "置顶": ("up", "secondary"), "上移": ("up", "secondary"), "下移": ("down", "secondary"),
    "到顶部": ("up", "secondary"), "到底部": ("down", "secondary"), "更多操作": ("settings", "secondary"),
    "开始下载": ("download", "primary"), "去搜索": ("search", "accent"),
}

# 年份筛选：列表统一三选一，兼容“只看无年份”和“排除无年份”两种需求
YEAR_FILTER_LABELS = ("全部", "只看无年份", "只看有年份")
_YEAR_FILTER_STATES = {"只看无年份": "none", "只看有年份": "has"}


def year_filter_state(label: str) -> str:
    """把年份筛选文字转成数据层参数：""（全部）/ "none"（无年份）/ "has"（有年份）。"""
    return _YEAR_FILTER_STATES.get(label, "")


def set_button_role(button, role: str) -> None:
    button.configure(style=BUTTON_STYLES[role])
    if button._icon_name in ("", "none", None):
        # 没有合适语义图标的按钮只显示文字：以前一律补一个“✓”，满屏对勾反而看不出重点
        button._icon_photo = button._disabled_icon_photo = None
        button.configure(image="")
        button._semantic_role = role
        return
    photo = button_icon(button, button._icon_name, button_color(role))
    button._icon_photo = photo
    if photo is not None:
        disabled_photo = button_icon(button, button._icon_name, P["faint"])
        button._disabled_icon_photo = disabled_photo
        button.configure(image=(photo, "disabled", disabled_photo), compound="left")
    button._semantic_role = role


def action_button(parent, *, text="", role=None, icon=None, press_feedback=None, **kwargs):
    icon_name, default_role = BUTTON_SPECS.get(text, ("sort" if not text else "none", "secondary"))
    button = ttk.Button(parent, text=text, **kwargs)
    button._icon_name = icon or icon_name
    set_button_role(button, role or default_role)
    if press_feedback or (press_feedback is None and button._icon_name == 'refresh' and text.startswith('刷新')):
        from .button_motion import RefreshButtonMotion
        button._refresh_motion = RefreshButtonMotion(button, kwargs.get('command'))
    return button


def setup_theme(root: tk.Misc, settings=None) -> ttk.Style:
    style = ttk.Style(root)
    try:
        if "clam" in style.theme_names():
            style.theme_use("clam")
    except Exception:
        pass
    size = settings.font_size if settings is not None else 9
    root._zlib_table_scale = max(.8, float(root.tk.call('tk', 'scaling')) / (96 / 72)) * size / 10
    compact = settings is not None and settings.density == 'compact'
    changed = apply_palette(resolve_mode(getattr(settings, 'theme', 'light')))
    try:
        _configure_styles(root, style, size, compact)
    except Exception:
        pass
    try:
        install_elements(root, style)
    except Exception:
        pass
    install_toplevel_hook(root)
    if changed or not getattr(root, '_zlib_theme_applied', False):
        root._zlib_theme_applied = True
        refresh_buttons(root)
        refresh_widgets(root)
    current_row_font(root, size)
    if settings is not None:
        root._zlib_two_line_rows = settings.double_line_rows
        scale = float(root.tk.call('tk', 'scaling'))
        rowheight = int((size * 1.5 + (6 if compact else 12)) * scale)
        if settings.double_line_rows:
            rowheight *= 2
        style.configure('Treeview', rowheight=max(28, rowheight))
    return style


def _configure_styles(root, style, size, compact):
    """全部 ttk 样式。颜色只从 theme.PALETTE 取。"""
    base = (FONT, size)
    bold = (FONT, size, "bold")
    small = (FONT, max(8, size - 1))
    try:
        root.configure(background=P["bg"])
    except Exception:
        pass
    # 经典 tk 控件（菜单、列表、文本、弹窗）也跟随色板
    for pattern, value in (
            ("*Toplevel.background", P["bg"]),
            ("*Menu.background", P["surface"]), ("*Menu.foreground", P["text"]),
            ("*Menu.activeBackground", P["selection"]), ("*Menu.activeForeground", P["selection_fg"]),
            ("*Menu.disabledForeground", P["faint"]), ("*Menu.selectColor", P["accent"]),
            ("*Menu.relief", "flat"), ("*Menu.borderWidth", 1), ("*Menu.activeBorderWidth", 0),
            ("*Menu.font", base),
            ("*Listbox.background", P["surface"]), ("*Listbox.foreground", P["text"]),
            ("*Listbox.selectBackground", P["selection"]), ("*Listbox.selectForeground", P["selection_fg"]),
            ("*Listbox.highlightThickness", 1), ("*Listbox.highlightColor", P["accent"]),
            ("*Listbox.highlightBackground", P["border"]), ("*Listbox.relief", "flat"),
            ("*Listbox.borderWidth", 0), ("*Listbox.activeStyle", "none"), ("*Listbox.font", base),
            ("*Text.background", P["surface"]), ("*Text.foreground", P["text"]),
            ("*Text.selectBackground", P["selection"]), ("*Text.selectForeground", P["selection_fg"]),
            ("*Text.insertBackground", P["accent"]), ("*Text.relief", "flat"), ("*Text.borderWidth", 0),
            ("*Text.highlightThickness", 1), ("*Text.highlightColor", P["accent_border"]),
            ("*Text.highlightBackground", P["border"]), ("*Text.padX", 8), ("*Text.padY", 6),
            ("*TCombobox*Listbox.background", P["surface"]),
            ("*TCombobox*Listbox.selectBackground", P["selection"]),
            ("*TCombobox*Listbox.selectForeground", P["selection_fg"]),
            ("*TCombobox*Listbox.font", base), ("*TCombobox*Listbox.highlightThickness", 0)):
        root.option_add(pattern, value)

    style.configure(".", font=base, background=P["bg"], foreground=P["text"],
                    bordercolor=P["border"], lightcolor=P["border"], darkcolor=P["border"],
                    troughcolor=P["subtle"], selectbackground=P["selection"],
                    selectforeground=P["selection_fg"], insertcolor=P["accent"],
                    focuscolor=P["accent_border"], fieldbackground=P["surface"])
    style.configure("TFrame", background=P["bg"])
    style.configure("TLabel", background=P["bg"], foreground=P["text"])
    style.configure("Muted.TLabel", foreground=P["muted"])
    style.configure("Hint.TLabel", foreground=P["muted"], font=small)
    style.configure("Info.TLabel", foreground=P["accent"], font=bold)
    style.configure("Error.TLabel", foreground=P["danger"])
    style.configure("Heading.TLabel", font=(FONT, size + 7, "bold"), foreground=P["ink"])
    style.configure("Display.TLabel", font=(FONT, size + 11, "bold"), foreground=P["ink"])

    # 卡片
    style.configure("Card.TFrame", background=P["surface"], relief="flat", borderwidth=0)
    style.configure("CardBorder.TFrame", background=P["border"], relief="flat", borderwidth=0)
    style.configure("Card.TLabel", background=P["surface"], foreground=P["text"])
    style.configure("CardValue.TLabel", background=P["surface"], font=(FONT, size + 10, "bold"),
                    foreground=P["ink"])
    style.configure("CardTitle.TLabel", background=P["surface"], foreground=P["muted"], font=base)
    style.configure("CardCaption.TLabel", background=P["surface"], foreground=P["faint"], font=small)
    style.configure("CardIcon.TLabel", background=P["accent_soft"])
    style.configure("CardAccent.TFrame", background=P["accent"])
    style.configure("CardHover.TFrame", background=P["accent_border"], relief="flat", borderwidth=0)
    style.configure("Hero.TFrame", background=P["surface"])
    style.configure("Greeting.TLabel", background=P["bg"], foreground=P["ink"], font=(FONT, size + 9, "bold"))
    style.configure("Subtle.TLabel", background=P["bg"], foreground=P["muted"], font=small)
    style.configure("Placeholder.TLabel", background=P["surface"], foreground=P["faint"], font=base)
    style.configure("Link.TLabel", background=P["bg"], foreground=P["accent"], font=base)
    style.configure("SectionTitle.TLabel", background=P["bg"], foreground=P["ink"], font=bold)
    style.configure("Step.TLabel", background=P["ochre_soft"], foreground=P["text"], font=base)
    style.configure("StepNum.TLabel", background=P["ochre"], foreground=P["surface"],
                    font=(FONT, max(8, size - 1), "bold"), padding=(6, 0), anchor="center")
    style.configure("StepDone.TLabel", background=P["ochre_soft"], foreground=P["faint"], font=base)
    style.configure("Onboard.TFrame", background=P["ochre_soft"])
    style.configure("Onboard.TLabel", background=P["ochre_soft"], foreground=P["text"], font=base)
    style.configure("OnboardTitle.TLabel", background=P["ochre_soft"], foreground=P["ochre"], font=bold)

    # 分组框
    style.configure("TLabelframe", background=P["bg"], bordercolor=P["bg"], lightcolor=P["bg"],
                    darkcolor=P["bg"], relief="flat", borderwidth=0, padding=(0, 4, 0, 0))
    style.configure("TLabelframe.Label", background=P["bg"], foreground=P["ink"], font=bold)

    # 输入
    for name in ("TEntry", "TCombobox", "TSpinbox"):
        style.configure(name, fieldbackground=P["surface"], foreground=P["text"], bordercolor=P["border_strong"],
                        lightcolor=P["surface"], darkcolor=P["surface"], insertcolor=P["accent"],
                        arrowcolor=P["muted"], selectbackground=P["selection"], selectforeground=P["selection_fg"])
        style.map(name,
                  bordercolor=[("focus", P["accent"]), ("hover", P["accent_border"]), ("disabled", P["border"])],
                  lightcolor=[("focus", P["accent_soft"])],
                  fieldbackground=[("readonly", P["surface"]), ("disabled", P["subtle"])],
                  foreground=[("disabled", P["faint"])],
                  arrowcolor=[("disabled", P["faint"]), ("active", P["accent"])],
                  selectbackground=[("readonly", P["surface"]), ("!focus", P["selection"])],
                  selectforeground=[("readonly", P["text"])])
    style.configure("TEntry", padding=(8, 6))
    style.configure("TSpinbox", padding=(8, 5), arrowsize=12, background=P["subtle"])
    style.map("TSpinbox", background=[("active", P["subtle_hover"])])

    for name in ("TCheckbutton", "TRadiobutton"):
        style.configure(name, background=P["bg"], foreground=P["text"], indicatorbackground=P["surface"],
                        indicatorforeground=P["accent"], indicatormargin=(0, 0, 6, 0), padding=(2, 3),
                        focuscolor=P["accent"], focusthickness=1)
        style.map(name, background=[("active", P["bg"])], foreground=[("disabled", P["faint"])],
                  indicatorbackground=[("selected", P["accent"]), ("pressed", P["accent_soft"])])

    # 标签页
    style.configure("TNotebook", background=P["bg"], bordercolor=P["border"], lightcolor=P["bg"],
                    darkcolor=P["bg"], tabmargins=(0, 0, 0, 0), padding=0)
    style.configure("TNotebook.Tab", background=P["bg"], foreground=P["muted"], padding=(16, 8),
                    bordercolor=P["bg"], lightcolor=P["bg"], darkcolor=P["bg"], font=base, focuscolor=P["accent"])
    style.map("TNotebook.Tab",
              background=[("selected", P["surface"]), ("active", P["subtle"])],
              foreground=[("selected", P["accent"]), ("active", P["ink"])],
              bordercolor=[("selected", P["border"])],
              lightcolor=[("selected", P["accent"])],
              font=[("selected", bold)])

    # 分段切换（队列视图等）：浅底胶囊，选中项为卡片白底 + 黛青字
    style.configure("Segment.TFrame", background=P["subtle"])
    style.configure("Segment.Toolbutton", background=P["subtle"], foreground=P["muted"], padding=(14, 5),
                    relief="flat", borderwidth=0, font=base, focuscolor=P["accent"], anchor="center")
    style.map("Segment.Toolbutton",
              background=[("selected", P["surface"]), ("active", P["subtle_hover"])],
              foreground=[("selected", P["accent"]), ("active", P["ink"])],
              font=[("selected", bold)])

    # 表格
    style.configure("Treeview", background=P["surface"], fieldbackground=P["surface"], foreground=P["text"],
                    bordercolor=P["border"], lightcolor=P["surface"], darkcolor=P["surface"],
                    borderwidth=1, relief="solid", font=base)
    style.map("Treeview", background=[("selected", P["selection"])],
              foreground=[("selected", P["selection_fg"])])
    style.configure("Treeview.Heading", font=(FONT, max(8, size - 1), "bold"), background=P["subtle"],
                    foreground=P["muted"], padding=(10, 7), relief="flat", bordercolor=P["border"],
                    lightcolor=P["subtle"], darkcolor=P["border"])
    style.map("Treeview.Heading", background=[("active", P["subtle_hover"])],
              foreground=[("active", P["ink"])])

    style.configure("TPanedwindow", background=P["bg"])
    style.configure("Sash", sashthickness=10, gripcount=0, background=P["bg"], lightcolor=P["bg"],
                    bordercolor=P["bg"])
    style.configure("TSeparator", background=P["border"])
    style.configure("Tooltip.TLabel", background=P["surface"], foreground=P["text"], relief="solid",
                    borderwidth=1, bordercolor=P["border_strong"], lightcolor=P["surface"], darkcolor=P["surface"])
    style.configure("Horizontal.TProgressbar", troughcolor=P["subtle"], background=P["accent"],
                    bordercolor=P["subtle"], lightcolor=P["accent"], darkcolor=P["accent"], thickness=6)

    # 状态栏
    style.configure("Status.TFrame", background=P["surface"])
    style.configure("StatusLine.TFrame", background=P["border"])
    style.configure("Status.TLabel", foreground=P["muted"], background=P["surface"], font=small)
    style.configure("StatusStrong.TLabel", foreground=P["ink"], background=P["surface"], font=(FONT, max(8, size - 1), "bold"))
    # 搜索页操作条：未勾选为卡片底，勾选后为浅黛青底
    for prefix, bg, border in (("Bar", P["surface"], P["border"]), ("BarActive", P["accent_soft"], P["accent_border"])):
        style.configure(prefix + ".TFrame", background=bg, bordercolor=border, lightcolor=bg, darkcolor=bg,
                        relief="solid", borderwidth=1)
        style.configure(prefix + "Inner.TFrame", background=bg, relief="flat", borderwidth=0)
        style.configure(prefix + ".TCheckbutton", background=bg)
        style.map(prefix + ".TCheckbutton", background=[("active", bg)])
        style.configure(prefix + "Count.TLabel", background=bg, foreground=P["accent"] if prefix == "BarActive" else P["muted"],
                        font=bold)
        style.configure(prefix + "Label.TLabel", background=bg, foreground=P["text"])
    # 图书详情
    style.configure("DetailTitle.TLabel", font=(FONT, size + 7, "bold"), foreground=P["ink"])
    style.configure("DetailAuthor.TLabel", font=(FONT, size + 2), foreground=P["accent"])
    style.configure("DetailKey.TLabel", foreground=P["faint"], font=small)
    style.configure("DetailValue.TLabel", foreground=P["text"])
    style.configure("Chip.TLabel", background=P["subtle"], foreground=P["text"], font=small)
    style.configure("ChipOk.TLabel", background=P["accent_soft"], foreground=P["accent"], font=small)
    style.configure("ChipWarn.TLabel", background=P["ochre_soft"], foreground=P["ochre"], font=small)
    # 折叠面板（最近收录“筛选与设置”等）：卡片底 + 细边框
    style.configure("Panel.TFrame", background=P["surface"], bordercolor=P["border"], lightcolor=P["surface"],
                    darkcolor=P["surface"], relief="solid", borderwidth=1)
    style.configure("Panel.TLabel", background=P["surface"], foreground=P["text"])
    style.configure("Panel.TCheckbutton", background=P["surface"])
    style.map("Panel.TCheckbutton", background=[("active", P["surface"])])
    style.configure("BarHint.TLabel", background=P["surface"], foreground=P["faint"], font=small)
    style.configure("Empty.TFrame", background=P["surface"])
    style.configure("Empty.TLabel", background=P["surface"], foreground=P["muted"], font=(FONT, size + 1))
    style.configure("Toast.TFrame", background=P["ink"])
    style.configure("Toast.TLabel", background=P["ink"], foreground=P["bg"], font=base)
    style.configure("ToastAction.TLabel", background=P["ink"], foreground=P["accent_border"], font=bold)
    for kind, key in (("Info", "accent"), ("Success", "success"), ("Warning", "warning"), ("Error", "danger")):
        style.configure("Toast%s.TFrame" % kind, background=P[key])
    style.configure("StatusSep.TLabel", foreground=P["border_strong"], background=P["surface"], font=small)
    style.configure("NavBadge.TLabel", foreground=P["sidebar_brand"], background=P["ochre"],
                    font=(FONT, max(7, size - 2), "bold"), padding=(6, 0), anchor="center")

    # 侧栏
    style.configure("Sidebar.TFrame", background=P["sidebar"])
    style.configure("SidebarLine.TFrame", background=P["sidebar_line"])
    # 侧栏滚动条：深色底上的低调滑块，只在导航项装不下时才出现。
    # 颜色要比 sidebar_hover 亮一档，否则在深色侧栏上几乎看不见（实测滑块几乎与底色相同）。
    style.configure("Sidebar.Vertical.TScrollbar", background=P["sidebar_muted"],
                    troughcolor=P["sidebar"], bordercolor=P["sidebar"], arrowcolor=P["sidebar_text"],
                    lightcolor=P["sidebar"], darkcolor=P["sidebar"], relief="flat", borderwidth=0,
                    arrowsize=0, width=10)
    style.map("Sidebar.Vertical.TScrollbar",
              background=[("active", P["sidebar_text"]), ("pressed", P["sidebar_brand"])])
    style.configure("Brand.TLabel", background=P["sidebar"], foreground=P["sidebar_brand"],
                    font=("Segoe UI Semibold", size + 6))
    style.configure("Sidebar.TLabel", background=P["sidebar"], foreground=P["sidebar_muted"], font=small)
    style.configure("SidebarSection.TLabel", background=P["sidebar"], foreground=P["sidebar_muted"],
                    font=(FONT, max(7, size - 2)))

    # 按钮：底色、文字、边框、悬停、按下
    palettes = {
        "secondary": (P["surface"], P["text"], P["border_button"], P["subtle"], P["subtle_hover"]),
        "primary": (P["accent"], P["on_accent"], P["accent"], P["accent_hover"], P["accent_pressed"]),
        "accent": (P["accent_soft"], P["accent"], P["accent_border"], P["accent_soft_hover"], P["accent_soft_pressed"]),
        "danger": (P["danger_soft"], P["danger"], P["danger_border"], P["danger_hover"], P["danger_pressed"]),
        "nav": (P["sidebar"], P["sidebar_text"], P["sidebar"], P["sidebar_hover"], P["sidebar_pressed"]),
        "nav_active": (P["sidebar_active"], P["sidebar_brand"], P["sidebar_active"], P["sidebar_active"], P["sidebar_pressed"]),
    }
    for role, (bg, fg, border, hover, pressed) in palettes.items():
        name = BUTTON_STYLES[role]
        nav = role.startswith("nav")
        style.configure(name, background=bg, foreground=fg, bordercolor=border, lightcolor=bg,
                        darkcolor=bg, relief="flat" if nav else "solid", borderwidth=1, padding=(12, 6), width=0,
                        focuscolor=P["sidebar_brand"] if nav else P["accent"], focusthickness=1,
                        font=(FONT, size, "bold" if role in ("primary", "nav_active") else "normal"))
        style.map(name,
                  background=[("disabled", P["subtle"] if not nav else bg), ("pressed", pressed), ("active", hover)],
                  lightcolor=[("disabled", P["subtle"] if not nav else bg), ("pressed", pressed), ("active", hover)],
                  darkcolor=[("disabled", P["subtle"] if not nav else bg), ("pressed", pressed), ("active", hover)],
                  foreground=[("disabled", P["faint"]), ("active", P["on_accent"] if role == "primary" else
                                                         P["sidebar_brand"] if nav else fg)],
                  bordercolor=[("disabled", P["border"] if not nav else bg),
                               ("focus", P["sidebar_brand"] if nav else P["accent"]),
                               ("active", P["border_strong"] if role == "secondary" else border)])
    for name in ("Nav.TButton", "NavActive.TButton"):
        style.configure(name, anchor="w", padding=(14, 5 if compact else 7))
    # 文字链接式按钮：用于“更多统计”这类次要开关，不和主要操作抢视觉
    style.configure("Link.TButton", background=P["bg"], foreground=P["accent"], bordercolor=P["bg"],
                    lightcolor=P["bg"], darkcolor=P["bg"], relief="flat", borderwidth=0, padding=(6, 2),
                    font=base, focuscolor=P["accent"], focusthickness=1)
    style.map("Link.TButton", background=[("active", P["accent_soft"]), ("pressed", P["accent_soft_hover"])],
              lightcolor=[("active", P["accent_soft"])], darkcolor=[("active", P["accent_soft"])],
              bordercolor=[("active", P["accent_soft"])],
              foreground=[("disabled", P["faint"]), ("active", P["accent_hover"])])


def refresh_buttons(root) -> None:
    """主题切换后重绘所有按钮图标（图标按颜色缓存，换色即换图）。"""
    stack = [root]
    while stack:
        widget = stack.pop()
        try:
            stack.extend(widget.winfo_children())
        except tk.TclError:
            continue
        role = getattr(widget, '_semantic_role', None)
        if role is None or not hasattr(widget, '_icon_name'):
            continue
        try:
            motion = getattr(widget, '_refresh_motion', None)
            set_button_role(widget, role)
            if motion is not None:
                widget.configure(style=motion.name)
                motion.recolor()
        except tk.TclError:
            continue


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


class _Tree(ttk.Treeview):
    """记住“当前点击的行”，其它代码改写该行 tags 时自动保留高亮标记。"""

    _zlib_current = ""

    def item(self, item, option=None, **kw):
        if "tags" in kw and item == self._zlib_current and self._zlib_current:
            tags = kw["tags"]
            tags = (tags,) if isinstance(tags, str) else tuple(tags or ())
            if CURRENT_TAG not in tags:
                kw["tags"] = (CURRENT_TAG,) + tags
        return super().item(item, option, **kw)


CURRENT_TAG = "current"
CURRENT_FONT = "ZlibCurrentRow"


def current_row_font(master, size=None) -> str:
    """当前行使用的粗体（具名字体：字号设置改变时随之更新，已有表格无需重配）。"""
    from tkinter import font as tkfont
    root = master.winfo_toplevel()
    if size is None:
        try:
            size = tkfont.nametofont(CURRENT_FONT, root=root).cget("size")
        except tk.TclError:
            size = 9
    try:
        tkfont.nametofont(CURRENT_FONT, root=root).configure(family=FONT, size=size, weight="bold")
    except tk.TclError:
        # 必须保留引用：Font 对象被回收时 Tk 会删除这个具名字体
        root._zlib_current_font = tkfont.Font(root=root, name=CURRENT_FONT, family=FONT, size=size, weight="bold")
    return CURRENT_FONT


class DataTable:
    """带滚动条与斑马纹的 Treeview 封装；#0 列用于封面/图标。"""

    def __init__(self, parent: tk.Misc, columns: Sequence[Tuple[str, str, int]],
                 *, height: int = 12, selectmode: str = "extended",
                 on_double_click: Optional[Callable] = None,
                 on_right_click: Optional[Callable] = None,
                 show_tree: bool = True, tree_width: int = 48) -> None:
        self.frame = ttk.Frame(parent)
        self._tree_width = tree_width
        self.columns = list(columns)
        self._layout_callback = None
        self._sort_callback = None
        self._sort_key = ""
        self._sort_descending = False
        self._sort_titles = {}
        self._default_display = []
        self._default_widths = {}
        self._manual_widths = False
        self._resize = None
        self._separator_click = None
        self._reorder = None
        self._fit_job = None
        keys = [c[0] for c in self.columns]
        self.tree = _Tree(self.frame, columns=keys, show=("tree headings" if show_tree else "headings"),
                                 selectmode=selectmode, height=height)
        if show_tree:
            self.tree.heading("#0", text="")
            self.tree.column("#0", width=max(64, tree_width), minwidth=min(44, tree_width), stretch=False, anchor="center")
        for key, title, width in self.columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=80 if key == 'title' else 40, stretch=False)
        self._default_display = list(keys)
        self._column_order = list(keys)
        self._required_columns = [key for key in ('checked', 'title') if key in keys]
        self._default_widths = {key: width for key, _, width in self.columns}
        self.vbar = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview)
        self.hbar = ttk.Scrollbar(self.frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=self.vbar.set, xscrollcommand=self._xscroll)
        # 行高对齐：表格高度总是整数行，剩下不足一行的空隙留在表格下方（第 2 行占位），
        # 不再出现“最后一行被水平滚动条压住半截”的情况；水平滚动条只在列确实放不下时出现。
        self.tree.grid(row=0, column=0, sticky="new")
        self.vbar.grid(row=0, column=1, sticky="ns")
        self.hbar.grid(row=1, column=0, sticky="ew")
        self.hbar.grid_remove()
        self.frame.rowconfigure(0, weight=0)
        self.frame.rowconfigure(2, weight=1)
        self.frame.columnconfigure(0, weight=1)
        self._snap_job = None
        self.frame.bind("<Configure>", self._schedule_snap, add="+")
        self.apply_theme()
        on_theme_change(self.apply_theme)
        if on_double_click is not None:
            def _double(event, callback=on_double_click):
                # 列宽自适应优先于业务双击：否则业务的 'break' 会吃掉分隔线双击
                if self._autofit_column(event) == 'break':
                    return 'break'
                checks = getattr(self, 'checks', None)
                if checks is not None and checks.consume_double_click(event) == 'break':
                    return 'break'
                return callback(event)
            self.tree.bind("<Double-1>", _double)
        if on_right_click is not None:
            self.tree.bind("<Button-3>", on_right_click)
        self._bind_rest()

    def apply_theme(self):
        """表格行状态色；主题切换时重新设定（含封面占位图）。"""
        self._recolor_placeholders()
        # “当前点击的行”：必须最先配置——同一属性多个标签冲突时，先配置的标签优先（实测 Tk 8.6）。
        # 背景用赭石浅色；选中（勾选）时背景会被选中色覆盖，所以另加粗体，勾选的多行里也能认出点的是哪一行。
        self.tree.tag_configure(CURRENT_TAG, background=P["ochre_soft"], foreground=P["ink"], font=current_row_font(self.tree))
        self.tree.tag_configure("odd", background=P["surface_alt"])
        self.tree.tag_configure("failed", foreground=P["danger"])
        self.tree.tag_configure("completed", foreground=P["success"])
        self.tree.tag_configure("paused", foreground=P["warning"])
        self.tree.tag_configure("cancelled", foreground=P["faint"])
        self.tree.tag_configure("disabled", foreground=P["faint"])
        self.tree.tag_configure("downloaded", foreground=P["success"])
        self.tree.tag_configure("download_missing", foreground=P["warning"])
        self.tree.tag_configure("queued", foreground=P["accent"])
        self.tree.tag_configure("record_pending", foreground=P["warning"])
        # 正在下载的任务用黛青粗体，在一长串“等待”“完成”里一眼能找到
        self.tree.tag_configure("downloading", foreground=P["accent"], font=current_row_font(self.tree))

    def _recolor_placeholders(self):
        try:
            cache = getattr(self.tree.winfo_toplevel(), "_zlib_icon_cache", {}) or {}
            olds = {str(photo) for key, photo in cache.items()
                    if isinstance(key, tuple) and key and key[0] == "cover_placeholder"}
            if not olds:
                return
            current = cover_placeholder(self.tree)
            for iid in self.tree.get_children():
                image = self.tree.item(iid, "image")
                if image and str(image[0]) in olds and str(image[0]) != str(current):
                    self.tree.item(iid, image=current)
        except tk.TclError:
            pass

    def _mark_current(self, event=None):
        """把焦点行（最后点击或用方向键移到的行）标为当前行。"""
        tree = self.tree
        try:
            iid = tree.focus()
            previous = tree._zlib_current
            if iid == previous:
                return
            tree._zlib_current = ""
            if previous and tree.exists(previous):
                tree.item(previous, tags=tuple(t for t in tree.item(previous, "tags") if t != CURRENT_TAG))
            if iid and tree.exists(iid):
                tree._zlib_current = iid
                tree.item(iid, tags=tuple(t for t in tree.item(iid, "tags") if t != CURRENT_TAG))
        except tk.TclError:
            pass

    def _bind_rest(self):
        for sequence in ("<ButtonRelease-1>", "<<TreeviewSelect>>", "<KeyRelease-Up>", "<KeyRelease-Down>",
                         "<KeyRelease-Home>", "<KeyRelease-End>", "<KeyRelease-Prior>", "<KeyRelease-Next>"):
            self.tree.bind(sequence, self._mark_current, add="+")
        self.tree.bind('<ButtonPress-1>', self._resize_begin, add='+')
        self.tree.bind('<B1-Motion>', self._resize_move, add='+')
        self.tree.bind('<ButtonRelease-1>', self._resize_end, add='+')
        self.tree.bind('<ButtonPress-1>', self._reorder_begin, add='+')
        self.tree.bind('<B1-Motion>', self._reorder_move, add='+')
        self.tree.bind('<ButtonRelease-1>', self._reorder_end, add='+')
        self.tree.bind('<Configure>', self._schedule_fit_title, add='+')
        self.tree.bind('<Destroy>', self._cancel_fit_title, add='+')
        self.tree.bind('<Control-c>', self.copy_selection, add='+')
        self.tree.bind('<Control-C>', self.copy_selection, add='+')
        from .table_tools import CellTooltip
        self.tooltip = CellTooltip(self.tree)

    def configure_layout(self, default_columns, *, saved=None, on_change=None, column_widths=None):
        keys = [c[0] for c in self.columns]
        self._default_display = [key for key in default_columns if key in keys]
        self._column_order = self._default_display + [key for key in keys if key not in self._default_display]
        self._required_columns = [key for key in ("checked", "title") if key in keys]
        widths = {"title": 240, "author": 116, "publisher": 150, "language": 100,
                  "extension": 76, "size": 80, "status": 82 if "progress" in keys else 126,
                  "checked": 52, "progress": 60, "speed": 76, "error": 132,
                  "time": 146, "account": 100, "year": 50, "douban_rating": 72}
        widths.update(column_widths or {})   # 各列表可单独指定默认列宽
        self._default_widths = {key: widths.get(key, width) for key, _, width in self.columns}
        saved = saved if isinstance(saved, dict) else {}
        raw_columns = saved.get("columns")
        visible = [key for key in raw_columns if isinstance(key, str) and key in keys] if isinstance(raw_columns, list) else self._default_display
        visible = list(dict.fromkeys(visible))
        if isinstance(raw_columns, list):
            visible = self._add_new_default_columns(visible, saved.get("known"), keys)
        for key in self._required_columns:
            if key not in visible:
                visible.insert(0, key)
        if "checked" in visible:
            visible = ["checked"] + [key for key in visible if key != "checked"]
        self._apply_column_order(visible)
        saved_widths = saved.get("widths") if isinstance(saved.get("widths"), dict) else {}
        self._manual_widths = bool(saved.get('manual_widths', bool(saved_widths)))
        self._column_scale = self._scale_factor()
        previous_scale = saved.get('scale', self._column_scale)
        try:
            ratio = self._column_scale / max(.5, float(previous_scale))
        except (TypeError, ValueError):
            ratio = 1.0
        for key, _, _ in self.columns:
            minimum = round((80 if key == 'title' else 40) * self._column_scale)
            try:
                width = int(saved_widths[key] * ratio) if self._manual_widths and key in saved_widths else round(self._default_widths[key] * self._column_scale)
                width = max(minimum, min(4096, width))
            except (TypeError, ValueError, OverflowError):
                width = max(minimum, round(self._default_widths[key] * self._column_scale))
            self.tree.column(key, width=width, minwidth=minimum, stretch=False)
        self.tree.column('#0', width=self._tree_width, minwidth=self._tree_width, stretch=False)
        self._layout_callback = on_change
        self._schedule_fit_title()

    # 保存布局之后才新增的列（v1.3.1 “年份”、v1.3.6 收录页“首次发现”、首页收录页“下载状态”）：
    # 旧布局里没有记录，首次显示一次，之后尊重用户选择
    ADDED_COLUMNS = ("year", "first_seen", "completed_at", "douban_rating", "status")

    def _add_new_default_columns(self, visible, known, keys):
        if isinstance(known, list):
            known = set(known)
        else:
            known = set(keys) - set(self.ADDED_COLUMNS)
        for key in self._default_display:
            if key in visible or key in known:
                continue
            position = self._default_display.index(key)
            before = [k for k in self._default_display[:position] if k in visible]
            index = visible.index(before[-1]) + 1 if before else len(visible)
            visible.insert(index, key)
        return visible

    def layout(self):
        return {"columns": list(self.tree.cget("displaycolumns")),
                "rev": int(getattr(self, "layout_rev", 1)),
                "known": [key for key, _, _ in self.columns],
                'manual_widths': self._manual_widths,
                'scale': getattr(self, '_column_scale', self._scale_factor()),
                "widths": {key: int(self.tree.column(key, "width")) for key, _, _ in self.columns}}

    def enable_sort(self, callback: Callable[[str], None], *, sortable=None) -> None:
        """点表头触发排序：callback(列名) 由页面负责改查询条件并刷新列表。

        默认除“选择”列外都可排序；列名到标题的映射在这里留一份，用于显示 ↓/↑。
        """
        keys = [key for key, _, _ in self.columns if key != 'checked']
        if sortable is not None:
            allowed = set(sortable)
            keys = [key for key in keys if key in allowed]
        self._sort_callback = callback
        self._sort_titles = {key: title for key, title, _ in self.columns}
        for key in keys:
            self.tree.heading(key, command=lambda column=key: self._heading_sort(column))

    def _heading_sort(self, key: str) -> None:
        if self._sort_callback is not None:
            self._sort_callback(key)

    def set_sort_indicator(self, key: str = "", descending: bool = False) -> None:
        """排序列表头显示 ↓/↑（与搜索页、收录页一致），其余列恢复原标题。"""
        self._sort_key, self._sort_descending = str(key or ""), bool(descending)
        for column_key, title in (self._sort_titles or {}).items():
            text = sort_heading(column_key, title, self._sort_descending) if column_key == self._sort_key else title
            try:
                self.tree.heading(column_key, text=text)
            except tk.TclError:
                pass

    def _save_layout(self):
        if self._layout_callback:
            self._layout_callback(self.layout())

    def _xscroll(self, first, last):
        """水平滚动条自动显隐：所有列都装得下时收起，省出一行给内容。"""
        self.hbar.set(first, last)
        try:
            needed = float(first) > 0.0005 or float(last) < 0.9995
        except (TypeError, ValueError):
            needed = True
        shown = bool(self.hbar.winfo_manager())
        if needed != shown:
            if needed:
                self.hbar.grid()
            else:
                self.hbar.grid_remove()
            self._schedule_snap()

    def _schedule_snap(self, event=None):
        if self._snap_job is None:
            try:
                self._snap_job = self.frame.after_idle(self._snap_rows)
            except tk.TclError:
                self._snap_job = None

    def _row_height(self) -> int:
        style = ttk.Style(self.tree)
        name = str(self.tree.cget("style") or "Treeview")
        for candidate in (name, "Treeview"):
            try:
                value = int(float(style.lookup(candidate, "rowheight") or 0))
            except (TypeError, ValueError, tk.TclError):
                value = 0
            if value > 0:
                return value
        return 20

    def _snap_rows(self):
        """按表格区域的实际高度换算可完整显示的行数，避免末行被截断。"""
        self._snap_job = None
        try:
            available = int(self.frame.winfo_height())
            if available <= 1 or not self.frame.winfo_ismapped():
                return
            if self.hbar.winfo_manager():
                available -= max(int(self.hbar.winfo_height()), int(self.hbar.winfo_reqheight()))
            row = self._row_height()
            current = int(self.tree.cget("height"))
            overhead = max(0, int(self.tree.winfo_reqheight()) - current * row)
            rows = max(1, (available - overhead) // row)
            if rows != current:
                at_bottom = self.tree.yview()[1] >= 0.999 and self.tree.yview()[0] > 0
                self.tree.configure(height=rows)
                if at_bottom:   # 原来停在底部（如队列进入时滚到最新任务）就继续贴底
                    self.tree.update_idletasks()
                    self.tree.yview_moveto(1.0)
        except (tk.TclError, ValueError):
            pass

    def _cancel_fit_title(self, event=None):
        if event is not None and getattr(event, "widget", None) is self.tree:
            self._tree_destroyed = True   # 销毁过程中还可能来 <Configure>：之后不再排定
        if self._fit_job is not None:
            try:
                self.tree.after_cancel(self._fit_job)
            except tk.TclError:
                pass
            self._fit_job = None

    def _schedule_fit_title(self, event=None):
        self._cancel_fit_title()
        if getattr(self, "_tree_destroyed", False):
            return
        scale_changed = abs(self._scale_factor() - getattr(self, '_column_scale', self._scale_factor())) > .01
        if not self._manual_widths or scale_changed:
            self._fit_job = self.tree.after_idle(self._fit_title)

    def _scale_factor(self):
        return max(.5, float(getattr(self.tree._root(), '_zlib_table_scale', 1.0)))

    def _fit_title(self):
        self._fit_job = None
        scale = self._scale_factor()
        previous = getattr(self, '_column_scale', scale)
        if abs(scale - previous) > .01:
            for key, _, _ in self.columns:
                minimum = round((80 if key == 'title' else 40) * scale)
                width = round(self.tree.column(key, 'width') * scale / previous) if self._manual_widths else round(self._default_widths[key] * scale)
                self.tree.column(key, width=max(minimum, width), minwidth=minimum)
            self._column_scale = scale
        if self._manual_widths or not self.tree.winfo_ismapped():
            return
        visible = self.tree.cget('displaycolumns')
        if visible == ('#all',):
            visible = self.tree['columns']
        if not visible:
            return
        # 有“书名”列时由它吸收剩余宽度；没有书名的表（账户、诊断等）由最后一列补满，
        # 不再在表格右侧留下一大块空白表头
        stretch = 'title' if 'title' in visible else visible[-1]
        self._ensure_heading_widths(visible)
        used = sum(self.tree.column(key, 'width') for key in visible if key != stretch)
        if 'tree' in [str(part) for part in self.tree.cget('show')]:
            used += self.tree.column('#0', 'width')
        if stretch == 'title':
            minimum = round(80 * scale)
        else:
            minimum = round(self._default_widths.get(stretch, 40) * scale)
        self.tree.column(stretch, width=max(minimum, self.tree.winfo_width() - used - 4))

    HEADING_PADDING = 22   # 表头左右内边距（Treeview.Heading padding 10）+ 2 像素余量

    def _ensure_heading_widths(self, visible):
        """未手动调过列宽时，每列至少放得下表头文字（以前“年份”“格式”“进度”在窄列里被截成半个字）。"""
        if self._manual_widths:
            return
        try:
            from tkinter.font import Font
            font = Font(master=self.tree, font=ttk.Style(self.tree).lookup('Treeview.Heading', 'font') or 'TkDefaultFont')
        except tk.TclError:
            return
        for key in visible:
            if key == 'title':
                continue
            try:
                text = str(self.tree.heading(key, 'text') or '').rstrip(' ▲▼↑↓')
            except tk.TclError:
                continue
            need = font.measure(text) + self.HEADING_PADDING
            if int(self.tree.column(key, 'width')) < need:
                self.tree.column(key, width=need)

    def _resize_begin(self, event):
        if self.tree.identify_region(event.x, event.y) != 'separator':
            return
        column = self.tree.identify_column(event.x)
        if not column:
            return
        key = '#0' if column == '#0' else self.tree.column(column, 'id')
        self._manual_widths = True
        self._cancel_fit_title()
        self._resize = (key, event.x, self.tree.column(key, 'width'))
        self.tree.configure(cursor='sb_h_double_arrow')
        return 'break'

    def _resize_move(self, event):
        if self._resize is None:
            return
        key, start_x, width = self._resize
        minimum = self.tree.column(key, 'minwidth')
        self.tree.column(key, width=max(minimum, min(4096, width + event.x - start_x)), stretch=False)
        return 'break'

    def _resize_end(self, event):
        if self._resize is None:
            return
        self._resize_move(event)
        key, start_x, start_width = self._resize
        self._resize = None
        self.tree.configure(cursor='')
        # 双击分隔线自适应列宽：Tk 的 <Double> 绑定会把快速第二次按下变成双击事件、
        # 吞掉拖动/排序等 ButtonPress 绑定，所以这里自己按时间与位移判断第二次点击。
        now = time.monotonic()
        previous = self._separator_click
        self._separator_click = (key, now)
        if event.x == start_x and previous and previous[0] == key \
                and now - previous[1] <= self.DOUBLE_CLICK_SECONDS:
            self._fit_column(key)
        self._save_layout()
        return 'break'

    # —— 双击表头分隔线：按表头与内容自适应列宽 ——
    # 只量当前可见的前 1000 行，避免队列里几万条记录时卡住；测宽加内边距，窄列不窄于 minwidth。

    COLUMN_FIT_ROWS = 1000
    COLUMN_FIT_PADDING = 28
    DOUBLE_CLICK_SECONDS = 0.55

    def _content_width(self, key: str) -> int:
        """估算某列需要多宽才放得下表头和内容。"""
        from tkinter.font import Font
        font = Font(master=self.tree, font=ttk.Style(self.tree).lookup('Treeview', 'font'))
        rows = self.tree.get_children()[:self.COLUMN_FIT_ROWS]
        if key == '#0':
            try:
                heading = self.tree.heading('#0', 'text') or ''
            except tk.TclError:
                heading = ''
            texts = [self.tree.item(iid, 'text') or '' for iid in rows]
        else:
            try:
                heading = self.tree.heading(key, 'text') or ''
            except tk.TclError:
                heading = ''
            texts = [self.tree.set(iid, key) or '' for iid in rows]
        longest = font.measure(str(heading))
        for text in texts:
            for line in str(text).splitlines() or ['']:
                longest = max(longest, font.measure(line))
        minimum = self.tree.column(key, 'minwidth')
        return max(minimum, min(4096, longest + self.COLUMN_FIT_PADDING))

    def _fit_column(self, key: str) -> None:
        """把某列宽度调到刚好放下表头和内容（双击分隔线）。"""
        try:
            width = self._content_width(key)
        except tk.TclError:
            return
        self._manual_widths = True
        self._cancel_fit_title()
        self.tree.column(key, width=width, stretch=False)
        self._save_layout()

    def _autofit_column(self, event):
        """双击分隔线时从事件取列；有业务双击的表格由包装器优先调用。"""
        if self.tree.identify_region(event.x, event.y) != 'separator':
            return None
        column = self.tree.identify_column(event.x)
        if not column:
            return None
        key = '#0' if column == '#0' else self.tree.column(column, 'id')
        self._fit_column(key)
        return 'break'

    def copy_selection(self, event=None):
        """Ctrl+C：把选中行按当前可见列复制为制表符文本（可直接粘贴进 Excel）。"""
        rows = self.tree.selection()
        if not rows:
            focused = self.tree.focus()
            rows = (focused,) if focused else ()
        if not rows:
            return 'break'
        visible = self.tree.cget('displaycolumns')
        if visible in (('#all',), '#all') or not visible:
            visible = self.tree['columns']
        lines = []
        for iid in rows:
            if not self.tree.exists(iid):
                continue
            cells = []
            for key in visible:
                try:
                    value = self.tree.set(iid, key)
                except tk.TclError:
                    value = ''
                cells.append(' '.join(str(value).split()))   # 换行/制表符压成空格，保证 TSV 结构
            lines.append('\t'.join(cells))
        if not lines:
            return 'break'
        self.tree.clipboard_clear()
        self.tree.clipboard_append('\n'.join(lines))
        return 'break'

    # —— 拖动表头调整列的位置：所有窗口的列表共用 ——
    # 拖动过程中实时换位（指针压到哪一列就换到哪一列）；没拖动够距离的按下仍算点击，
    # 表头的排序 / 全选照常触发。“选择”列固定在最左，封面图片列（#0）不参与。

    REORDER_THRESHOLD = 8   # 像素：小于它视为点击，不改列序

    def _visible_columns(self):
        """当前显示的列，按显示顺序返回；-displaycolumns 为 #all 时返回全部列。"""
        visible = self.tree.cget('displaycolumns')
        if visible in (('#all',), '#all') or not visible:
            return [key for key, _, _ in self.columns]
        keys = set(self.tree['columns'])
        return [key for key in visible if key in keys]

    def _reorder_begin(self, event):
        self._reorder = None
        if self.tree.identify_region(event.x, event.y) != 'heading':
            return None
        column = self.tree.identify_column(event.x)
        if not column or column == '#0':
            return None
        key = self.tree.column(column, 'id')
        if key not in self._visible_columns():
            return None
        # “选择”列固定最左：不能移动，但也要记录拖动，免得拖它时被当成点击全选
        self._reorder = {'key': key, 'x': event.x, 'moved': False, 'locked': key == 'checked'}
        return None

    def _reorder_move(self, event):
        drag = self._reorder
        if drag is None:
            return None
        if not drag['moved']:
            if abs(event.x - drag['x']) < self.REORDER_THRESHOLD:
                return None
            drag['moved'] = True
            if not drag['locked']:
                self.tree.configure(cursor='hand2')
        if drag['locked']:
            return 'break'      # 锁定的列只记录拖动，不换位
        return self._move_column(drag['key'], event.x)

    def _move_column(self, key, x):
        visible = self._visible_columns()
        if key not in visible or len(visible) < 2:
            return 'break'
        column = self.tree.identify_column(x)
        if column and column != '#0':
            hover = self.tree.column(column, 'id')
            if hover == key or hover not in visible:
                return 'break'
            target = visible.index(hover)
        elif x >= self.tree.winfo_width() - 2:
            target = len(visible) - 1       # 拖到最右侧空白处＝放到最后
        else:
            return 'break'
        if visible[0] == 'checked' and target == 0:
            target = 1                      # “选择”列固定最左
        source = visible.index(key)
        if source == target:
            return 'break'
        visible.insert(target, visible.pop(source))
        self._apply_column_order(visible)
        return 'break'

    def _apply_column_order(self, visible):
        self.tree.configure(displaycolumns=visible)
        # “显示列”菜单与保存都走 _column_order：可见列换成新顺序，隐藏列保持原来的相对位置
        shown = set(visible)
        pending = iter(visible)
        self._column_order = [next(pending, key) if key in shown else key for key in self._column_order]

    def _reorder_end(self, event):
        drag = self._reorder
        if drag is None:
            return None
        self._reorder = None
        self.tree.configure(cursor='')
        if not drag['moved']:
            return None      # 没真拖动：让表头点击照常排序 / 全选
        self._save_layout()
        return 'break'       # 拖动换过列序：这次释放不再触发排序

    def _toggle_column(self, key):
        visible = set(self._visible_columns())
        if key in visible:
            visible.remove(key)
        else:
            visible.add(key)
        visible.update(self._required_columns)
        self.tree.configure(displaycolumns=[column for column in self._column_order if column in visible])
        self._schedule_fit_title()
        self._save_layout()

    def show_all_columns(self):
        """列选择器的“全选列”：把所有列都显示出来。"""
        self.tree.configure(displaycolumns=list(self._column_order))
        self._schedule_fit_title()
        self._save_layout()

    def hide_all_columns(self):
        """列选择器的“全不选列”：只保留“选择/书名”等必选列。"""
        self.tree.configure(displaycolumns=list(self._required_columns))
        self._schedule_fit_title()
        self._save_layout()

    def move_column(self, key, delta):
        """把可见列上移 / 下移一格；“选择”列固定最左，封面 #0 列不在列序里。"""
        visible = self._visible_columns()
        if key not in visible or not delta:
            return
        index = visible.index(key)
        if visible[:1] == ["checked"] and index == 0:
            return
        first = 1 if visible[:1] == ["checked"] else 0
        target = max(first, min(len(visible) - 1, index + int(delta)))
        if target == index:
            return
        visible.insert(target, visible.pop(index))
        self._apply_column_order(visible)
        self._save_layout()

    def reset_columns(self):
        self._manual_widths = False
        self._column_order = self._default_display + [key for key in self._column_order
                                                      if key not in self._default_display]
        self.tree.configure(displaycolumns=self._default_display)
        for key, width in self._default_widths.items():
            self.tree.column(key, width=width)
        self._fit_title()
        self._save_layout()

    def adjust_column_widths(self):
        dialog = tk.Toplevel(self.tree)
        dialog.title('调整列宽')
        dialog.transient(self.tree.winfo_toplevel())
        dialog.geometry('460x480')
        ttk.Label(dialog, text='单位：像素。也可拖动表头分隔线调整宽度；拖动表头本身可调整列的位置。',
                  wraplength=420, padding=12).pack(fill='x')
        panel = ScrollablePanel(dialog)
        panel.pack(fill='both', expand=True)
        variables = {}
        for row, (key, title, _) in enumerate(self.columns):
            ttk.Label(panel.content, text=title).grid(row=row, column=0, sticky='w', padx=8, pady=4)
            variables[key] = tk.StringVar(master=dialog, value=str(self.tree.column(key, 'width')))
            ttk.Spinbox(panel.content, from_=80 if key == 'title' else 40, to=4096,
                        textvariable=variables[key], width=12).grid(row=row, column=1, padx=8, pady=4)
        def apply():
            try:
                widths = {key: int(value.get()) for key, value in variables.items()}
                if any(not (80 if key == 'title' else 40) <= width <= 4096 for key, width in widths.items()):
                    raise ValueError()
            except ValueError:
                messagebox.showinfo('列宽', '请输入 40–4096 的整数，书名列至少 80 像素。', parent=dialog)
                return
            self._manual_widths = True
            self._cancel_fit_title()
            for key, width in widths.items():
                self.tree.column(key, width=width, stretch=False)
            self._save_layout()
            dialog.destroy()
        controls = ttk.Frame(dialog, padding=12)
        controls.pack(fill='x')
        action_button(controls, text='应用列宽', role='primary', command=apply).pack(side='left')
        action_button(controls, text='取消', command=dialog.destroy).pack(side='right')
        self._width_dialog = dialog

    def show_columns_menu(self, event=None):
        if not self._default_display:
            return
        menu = getattr(self, "columns_menu", None)
        if menu is None:
            menu = self.columns_menu = tk.Menu(self.tree, tearoff=False)
        menu.delete(0, "end")
        visible = set(self._visible_columns())
        self._column_vars = {}
        for key, title, _ in self.columns:
            variable = self._column_vars[key] = tk.BooleanVar(master=self.tree, value=key in visible)
            menu.add_checkbutton(label=title, variable=variable,
                                 state="disabled" if key in self._required_columns else "normal",
                                 command=lambda column=key: self._toggle_column(column))
        menu.add_separator()
        menu.add_command(label="全选列", command=self.show_all_columns)
        menu.add_command(label="全不选列（保留必选列）", command=self.hide_all_columns)
        order_menu = self.columns_order_menu = tk.Menu(menu, tearoff=False)
        titles = {key: title for key, title, _ in self.columns}
        for key in self._visible_columns():
            submenu = tk.Menu(order_menu, tearoff=False)
            submenu.add_command(label="上移", command=lambda column=key: self.move_column(column, -1))
            submenu.add_command(label="下移", command=lambda column=key: self.move_column(column, 1))
            order_menu.add_cascade(label=titles.get(key, key), menu=submenu)
        menu.add_cascade(label="调整列顺序", menu=order_menu)
        menu.add_separator()
        menu.add_command(label='调整列宽…', command=self.adjust_column_widths)
        menu.add_command(label="恢复默认列与列宽", command=self.reset_columns)
        x = event.x_root if event else self.tree.winfo_rootx() + max(0, self.tree.winfo_width() - 180)
        y = event.y_root if event else self.tree.winfo_rooty() + 20
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
        return "break"

    # —— 常用操作 ——

    # —— 空状态：表格没有数据时在中间显示一句说明，可附一个按钮 ——

    def set_empty_state(self, message: str, *, action_text: str = "", command=None, icon: str = "") -> None:
        key = (message, action_text if command else "", icon)
        self._empty_message = message
        self._empty_action = (action_text, command, icon) if action_text and command else None
        old = getattr(self, "_empty_widget", None)
        if old is not None and getattr(self, "_empty_key", None) == key:
            # 文字没变（每次刷新列表都会调用）：沿用同一个提示面板，只换按钮回调
            button = getattr(old, "action_button", None)
            if button is not None and command is not None:
                button.configure(command=command)
        else:
            if old is not None:
                # 以前只把引用置空，旧提示面板仍留在表格上：有数据时也压着一块“还没有任务”
                try:
                    old.destroy()
                except tk.TclError:
                    pass
            self._empty_widget = None
        self._empty_key = key
        if not getattr(self, "_empty_bound", False):   # 只绑一次：每次换提示都追加绑定会越积越多
            self._empty_bound = True
            self.tree.bind("<Map>", lambda event: self._update_empty(), add="+")
        self._update_empty()

    def _build_empty(self):
        panel = ttk.Frame(self.frame, style="Empty.TFrame", padding=(24, 18))
        ttk.Label(panel, text=self._empty_message, style="Empty.TLabel", justify="center",
                  wraplength=420).pack()
        if self._empty_action:
            text, command, icon = self._empty_action
            panel.action_button = action_button(panel, text=text, icon=icon or None, role="accent", command=command)
            panel.action_button.pack(pady=(12, 0))
        return panel

    def _update_empty(self) -> None:
        if getattr(self, "_empty_message", None) is None:
            return
        try:
            empty = not self.tree.get_children()
            if empty:
                if self._empty_widget is None:
                    self._empty_widget = self._build_empty()
                self._empty_widget.place(in_=self.tree, relx=0.5, rely=0.45, anchor="center")
                self._empty_widget.lift()
            elif self._empty_widget is not None:
                self._empty_widget.place_forget()
        except tk.TclError:
            pass

    def clear(self) -> None:
        hidden = [iid for iid in getattr(self, "_detached", ()) if self.tree.exists(iid)]
        self.tree.delete(*self.tree.get_children(), *hidden)
        self._detached = set()
        self.tree._zlib_current = ""
        self._update_empty()

    def hide_row(self, iid: str) -> None:
        """暂时收起一行（本页筛选用）：取消选中，clear() 时一并删除，place_row() 放回。"""
        if self.tree.exists(iid):
            self.tree.selection_remove(iid)
            self.tree.detach(iid)
            if not hasattr(self, "_detached"):
                self._detached = set()
            self._detached.add(iid)

    def place_row(self, iid: str, index: int) -> None:
        if self.tree.exists(iid):
            self.tree.move(iid, "", index)
            getattr(self, "_detached", set()).discard(iid)

    def _shows_status(self) -> bool:
        visible = self.tree.cget('displaycolumns')
        if visible in (('#all',), '#all') or not visible:
            visible = self.tree['columns']
        return 'status' in visible

    def title_text(self, text):
        # 有“下载状态”列时书名保持干净，状态只在状态列与行颜色中表示；
        # 没有状态列的表格（如“今日完成”“已下载的文件”弹窗）保留 ✓ / ! / → 前缀，状态仍有文字提示。
        if text[:2] in STATUS_PREFIXES and self._shows_status():
            text = text[2:]
        if not getattr(self.tree.winfo_toplevel(), '_zlib_two_line_rows', False) or '\n' in text:
            return text
        from tkinter.font import Font
        font = Font(master=self.tree, font=ttk.Style(self.tree).lookup('Treeview', 'font'))
        available = max(80, self.tree.column('title', 'width') - 16)
        cut = 0
        for index in range(1, len(text)):
            if font.measure(text[:index + 1]) > available:
                cut = index
                break
        return text[:cut] + '\n' + text[cut:] if cut else text

    def _format_values(self, values):
        values = list(values)
        if self.columns[0][0] == 'checked' and len(values) == len(self.columns) - 1:
            values = ['☐', *values]
        for index, (key, _, _) in enumerate(self.columns):
            if key == 'title' and index < len(values):
                values[index] = self.title_text(str(values[index]))
        return values

    # 旧代码在封面列写“书”“新”占位字；现在换成统一的书脊小图，封面下载后再替换
    PLACEHOLDER_TEXTS = ("书", "新")

    def _title_of(self, values) -> str:
        for index, (key, _, _) in enumerate(self.columns):
            if key == 'title' and index < len(values):
                return str(values[index]).replace('\n', '')
        return ''

    def add(self, values: Sequence, *, iid: Optional[str] = None, image=None, tags=(), text: str = "") -> str:
        formatted = self._format_values(values)
        if text in self.PLACEHOLDER_TEXTS and image is None:
            # 封面没到之前用“按书名生成的彩色小封面”占位：一列灰框看不出区别，彩色首字一眼能分开
            image = title_cover(self.tree, self._title_of(formatted)) or cover_placeholder(self.tree)
            text = "" if image is not None else text
        kwargs = {"iid": iid, "values": formatted, "tags": tags, "text": text}
        if image is not None:
            kwargs["image"] = image
        item = self.tree.insert("", "end", **kwargs)
        if getattr(self, "_empty_widget", None) is not None:
            self._update_empty()
        return item

    def set(self, iid: str, values: Sequence) -> None:
        if self.tree.exists(iid):
            if self.columns[0][0] == 'checked' and len(values) == len(self.columns) - 1:
                values = ['☑' if iid in self.tree.selection() else '☐', *values]
            self.tree.item(iid, values=self._format_values(values))

    def delete(self, iid: str) -> None:
        if self.tree.exists(iid):
            self.tree.delete(iid)
            self._update_empty()

    def exists(self, iid: str) -> bool:
        return bool(self.tree.exists(iid))

    def selected(self) -> List[str]:
        return list(self.tree.selection())

    def selected_index(self, iid: str) -> int:
        return self.tree.index(iid)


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


# —— 输入框右键菜单已拆到 input_menu.py（评审 §5.1）——
# 旧调用方（本模块与其它界面代码）继续从这里导入，行为不变。
from .input_menu import (INPUT_WIDGET_CLASSES, build_input_menu, input_copy, input_cut,
                         input_paste, input_select_all, install_input_context_menu)


def format_completed_at(task: DownloadTask) -> str:
    """队列“完成时间”：本年显示 MM-DD HH:MM，跟年显示 YYYY-MM-DD；未完成的任务为空。

    旧任务记录没有 completed_at 时退回到最后更新时间，至少能看出大致的完成时间。
    """
    stamp = task.completed_at
    if not stamp and task.status in (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value):
        stamp = task.updated_at
    if not stamp:
        return ""
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return stamp
    if moment.year == datetime.now().year:
        return moment.strftime("%m-%d %H:%M")
    return moment.strftime("%Y-%m-%d")


def failure_label(task: DownloadTask) -> str:
    """失败任务在状态列显示的短原因（4 个字以内）；完整说明仍在“错误信息”列。"""
    kind = str(getattr(task, "error_kind", "") or "")
    error = str(task.error or "")
    if "下载链接" in error:
        return "无下载链"
    labels = {"quota": "额度用完", "auth": "账户失效", "domain": "域名失效", "incomplete": "下载不全",
              "cancelled": "已取消"}
    if kind in labels:
        return labels[kind]
    if kind == "local":
        return "磁盘已满" if "空间" in error else "本地出错"
    if kind == "network":
        return "网站故障" if any(word in error for word in ("网站端", "HTTP", "Cloudflare", "服务器")) else "网络失败"
    if any(word in error for word in ("格式不符", "内容", "不是有效")):
        return "文件有误"
    return "失败"


def quota_recovery_text(now=None) -> str:
    """额度按本地日期重置：说明次日 0:00 恢复以及还要多久。"""
    from datetime import datetime, timedelta
    now = now or datetime.now()
    left = int((datetime(now.year, now.month, now.day) + timedelta(days=1) - now).total_seconds())
    hours, minutes = divmod(max(60, left) // 60, 60)
    span = ("%d 小时 %d 分" % (hours, minutes)) if hours else ("%d 分钟" % minutes)
    return "今日额度已用完：次日 0:00 恢复（约 %s 后），届时自动继续" % span


def task_status_text(task: DownloadTask) -> str:
    if not task.status:
        return ""
    try:
        status = TaskStatus(task.status)
    except ValueError:
        return task.status
    if status == TaskStatus.FAILED:
        return failure_label(task)
    if status == TaskStatus.COMPLETED and "结构有损" in str(task.error or ""):
        return "有损已存"   # 与网站 MD5 一致但文件本身有损：已保存，提醒换版本
    return status.label


def format_task_row(task: DownloadTask) -> Tuple:
    size = task.filesize or task.total
    size_text = human_size(size) or (task.extension or "").upper()
    progress_text = "%.0f%%" % (task.progress * 100) if task.total else ("%.1f MB" % (task.downloaded / 1048576) if task.downloaded else "-")
    speed_text = human_speed(task.speed)
    downloaded = human_size(task.downloaded) if task.downloaded else ""
    return (
        task_status_text(task),
        task.title or task.book_id,
        task.author,
        text_for(task.title or "", task.author or ""),
        normalize_year(getattr(task, "year", "")),
        (task.extension or "").upper(),
        size_text,
        task.account_name,
        progress_text,
        speed_text,
        downloaded,
        format_completed_at(task),
        quota_recovery_text() if task.status == TaskStatus.WAITING_QUOTA.value else task.error,
    )


# —— 队列进度条：行首图片列显示，按 2% 分档缓存，随主题换色 ——

def _progress_color(task: DownloadTask) -> str:
    status = task.status
    if status == TaskStatus.COMPLETED.value or status == TaskStatus.RECORD_PENDING.value:
        return P["success"]
    if status == TaskStatus.FAILED.value:
        return P["danger"]
    if status == TaskStatus.PAUSED.value:
        return P["warning"]
    if status == TaskStatus.DOWNLOADING.value:
        return P["accent"]
    return P["faint"]


def task_progress_ratio(task: DownloadTask) -> float:
    if task.status in (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value):
        return 1.0
    return task.progress


# 生成封面的底色：与界面的东方配色同一系（黛青、赭石、绛红、松绿…），深浅主题下都清楚
TITLE_COVER_COLORS = ("#3E6B6A", "#9A6A3A", "#8E4B45", "#4F6A8F", "#6E5A87", "#5E7A4A", "#7A6248", "#45707F")
_COVER_SKIP = set(" \t\u3000《》〈〉「」『』【】[]()（）<>\"'“”‘’·•-—_:：,，.。!！?？#*~")
_COVER_FONT = {}


# 窄列排序时用短标题，保证 ↑/↓ 不被截掉（“豆瓣评分”列只有 72 像素）
SHORT_SORT_TITLES = {"douban_rating": "评分"}


def sort_heading(key: str, title: str, descending: bool) -> str:
    return "%s %s" % (SHORT_SORT_TITLES.get(key, title), "↓" if descending else "↑")


def cover_initial(title: str) -> str:
    """生成封面上显示的字：书名第一个有意义的字符（跳过书名号、括号、标点），拉丁字母大写。"""
    for char in str(title or ""):
        if char in _COVER_SKIP or char.isspace():
            continue
        return char.upper()
    return ""


def cover_color(initial: str) -> str:
    import zlib
    return TITLE_COVER_COLORS[zlib.crc32(initial.encode("utf-8")) % len(TITLE_COVER_COLORS)] if initial else TITLE_COVER_COLORS[0]


def _cover_font(size: int):
    """找一个能显示中文的字体（Windows 雅黑/黑体，Linux Noto CJK）；找不到返回 None。"""
    if size in _COVER_FONT:
        return _COVER_FONT[size]
    font = None
    try:
        from PIL import ImageFont
        windir = os.environ.get("WINDIR", r"C:\Windows")
        candidates = [os.path.join(windir, "Fonts", name) for name in ("msyhbd.ttc", "msyh.ttc", "simhei.ttf", "simsun.ttc")]
        candidates += ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                       "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", "/System/Library/Fonts/PingFang.ttc"]
        for path in candidates:
            if os.path.exists(path):
                try:
                    font = ImageFont.truetype(path, size)
                    break
                except OSError:
                    continue
    except ImportError:
        font = None
    _COVER_FONT[size] = font
    return font


def title_cover(master, title: str):
    """按书名生成的小封面：彩色底 + 深色书脊 + 首字。同一首字同一颜色，图片按首字缓存复用。"""
    initial = cover_initial(title)
    if not initial:
        return None
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    width, height = max(16, round(18 * unit)), max(20, round(24 * unit))
    key = ("title_cover", initial, width, height)
    cache = getattr(root, "_zlib_icon_cache", None)
    if cache is None:
        cache = root._zlib_icon_cache = {}
    if key in cache:
        return cache[key]
    color = cover_color(initial)
    rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    factor = 4
    W, H = width * factor, height * factor
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, W - 1, H - 1), radius=2 * factor, fill=rgb + (255,))
    spine = round(W * 0.16)
    draw.rectangle((0, 2 * factor, spine, H - 2 * factor), fill=tuple(int(c * 0.72) for c in rgb) + (255,))
    font = _cover_font(round(H * 0.5))
    ink = (250, 246, 238, 255)
    if font is not None:
        try:
            box = draw.textbbox((0, 0), initial, font=font)
            x = spine + (W - spine - (box[2] - box[0])) / 2 - box[0]
            y = (H - (box[3] - box[1])) / 2 - box[1]
            draw.text((x, y), initial, font=font, fill=ink)
        except Exception:  # noqa: BLE001 - 字体缺字时只画色块
            font = None
    if font is None:
        for ratio in (0.38, 0.52):
            y = round(H * ratio)
            draw.line([(spine + 3 * factor, y), (W - 3 * factor, y)], fill=ink, width=factor)
    import base64
    import io
    resampling = getattr(Image, "Resampling", Image)
    image = canvas.resize((width, height), resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    photo = tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")
    cache[key] = photo
    return photo


def cover_placeholder(master):
    """没有封面时的占位缩略图：浅色书本外框 + 书脊，随主题换色；没有 Pillow 时返回 None。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    width, height = max(16, round(18 * unit)), max(20, round(24 * unit))
    key = ("cover_placeholder", P["cover_bg"], P["border_strong"], width, height)
    cache = getattr(root, "_zlib_icon_cache", None)
    if cache is None:
        cache = root._zlib_icon_cache = {}
    if key in cache:
        return cache[key]

    def rgba(value):
        value = value.lstrip("#")
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4)) + (255,)
    factor = 4
    canvas = Image.new("RGBA", (width * factor, height * factor), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    line = max(1, round(1.2 * unit)) * factor
    draw.rounded_rectangle((0, 0, width * factor - 1, height * factor - 1), radius=2 * factor,
                           fill=rgba(P["cover_bg"]), outline=rgba(P["border_strong"]), width=line)
    spine = round(width * factor * 0.28)
    draw.line([(spine, line), (spine, height * factor - line)], fill=rgba(P["border_strong"]), width=line)
    for ratio in (0.38, 0.52):
        y = round(height * factor * ratio)
        draw.line([(spine + 2 * factor, y), (width * factor - 3 * factor, y)], fill=rgba(P["border_strong"]), width=line)
    import base64
    import io
    resampling = getattr(Image, "Resampling", Image)
    image = canvas.resize((width, height), resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    photo = tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")
    cache[key] = photo
    return photo


def progress_image(master, ratio: float, color: str):
    """圆角进度条图片；没有 Pillow 时返回 None（只显示文字进度）。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    width, height = max(40, round(50 * unit)), max(6, round(7 * unit))
    step = max(0, min(50, int(round(ratio * 50))))
    key = ("progress", step, color, P["subtle"], width, height)
    cache = getattr(root, "_zlib_icon_cache", None)
    if cache is None:
        cache = root._zlib_icon_cache = {}
    if key in cache:
        return cache[key]
    factor = 4
    pad = round(6 * unit)  # 左右留白，避免贴着列边
    canvas = Image.new("RGBA", ((width + pad * 2) * factor, height * factor), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    radius = height * factor // 2

    def rgba(value):
        value = value.lstrip("#")
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4)) + (255,)

    left, right = pad * factor, (pad + width) * factor
    draw.rounded_rectangle((left, 0, right - 1, height * factor - 1), radius=radius, fill=rgba(P["subtle"]))
    filled = round((right - left) * step / 50)
    if filled > 0:
        draw.rounded_rectangle((left, 0, left + max(filled, radius * 2) - 1, height * factor - 1),
                               radius=radius, fill=rgba(color))
    import base64
    import io
    resampling = getattr(Image, "Resampling", Image)
    image = canvas.resize((width + pad * 2, height), resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    photo = tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")
    cache[key] = photo
    return photo


def progress_column_width(master) -> int:
    """图片列宽 = Treeview 缩进（图片从缩进之后开始画）+ 进度条图片宽度。"""
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    try:
        indent = int(float(ttk.Style(root).lookup("Treeview", "indent") or 20))
    except (TypeError, ValueError):
        indent = 20
    try:
        from tkinter.font import Font
        text = Font(master=root, font=ttk.Style(root).lookup("Treeview", "font") or "TkDefaultFont").measure("100%")
    except tk.TclError:
        text = round(34 * unit)
    # 进度条后面紧跟百分比文字：原来单独的“进度”列可以默认收起，给书名腾出宽度
    return indent + max(40, round(50 * unit)) + round(6 * unit) * 2 + text + 6


def task_progress_text(task: DownloadTask) -> str:
    """行首进度条旁的百分比：已完成的整条已经说明问题，不再重复“100%”。"""
    if task.status == TaskStatus.COMPLETED.value or not task.total:
        return ""
    return "%.0f%%" % (task.progress * 100)


def apply_task_row(table: "DataTable", iid: str, task: DownloadTask, *, add: bool = False) -> None:
    """统一写入队列行：文字、状态色与行首进度条一起更新。"""
    values = format_task_row(task)
    if add or not table.exists(iid):
        table.add(values, iid=iid, tags=task_tags(task))
    else:
        table.set(iid, values)
        table.tree.item(iid, tags=task_tags(task))
    if 'tree' in [str(part) for part in table.tree.cget('show')]:
        photo = progress_image(table.tree, task_progress_ratio(task), _progress_color(task))
        if photo is not None:
            table.tree.item(iid, image=photo, text=task_progress_text(task))


def task_tags(task: DownloadTask) -> Tuple[str]:
    try:
        status = TaskStatus(task.status)
    except ValueError:
        return ()
    if status == TaskStatus.COMPLETED and "结构有损" in str(task.error or ""):
        return ("record_pending",)   # 黄褐色：已保存但需要留意
    return {
        TaskStatus.FAILED: ("failed",),
        TaskStatus.COMPLETED: ("completed",),
        TaskStatus.PAUSED: ("paused",),
        TaskStatus.CANCELLED: ("cancelled",),
        TaskStatus.SKIPPED: ("cancelled",),
        TaskStatus.RECORD_PENDING: ("record_pending",),
        TaskStatus.DOWNLOADING: ("downloading",),
    }.get(status, ())


def format_quota(record) -> Tuple[str, str]:
    today = str(record.downloads_today or 0)
    if record.downloads_remaining < 0:
        remaining = "未知"
    else:
        remaining = str(record.downloads_remaining)
    return today, remaining


def language_label(book: Book) -> str:
    from ..config import LANGUAGE_LABELS

    if not book.language:
        return "未提供"
    code = book.language_classified or ""
    if code in LANGUAGE_LABELS:
        return LANGUAGE_LABELS[code]
    return book.language or ""


def find_book_download_record(book: Book, db):
    if db is None:
        return None
    return (db.find_download(book.id, book.hash, book.extension.strip().lstrip("."), exact=True)
            or db.find_download(book.id, book.hash, exact=True)
            or db.find_download(book.id, book.hash)
            or db.find_related_download(book.title, book.author))


def book_download_status(book: Book, db=None, queue=None) -> str:
    status = ""
    if queue is not None and queue.find_active_book(book) is not None:
        return "已在队列"
    if queue is not None:
        key = queue._book_key(book.id, book.hash, book.extension)
        for task in queue.all():
            if task.status == TaskStatus.RECORD_PENDING.value and key == queue._book_key(task.book_id, task.book_hash, task.extension):
                return "已保存，记录待修复" if os.path.isfile(task.file_path) else "已保存，文件缺失"
    if db is not None:
        try:
            record = find_book_download_record(book, db)
            if record is not None:
                exact_version = (str(record.get("book_id")) == str(book.id)
                                 and str(record.get("book_hash") or "") == str(book.hash or ""))
                exists = os.path.isfile(record.get("file_path") or "")
                if not exists:
                    status = "曾下载，文件缺失" if exact_version else "其他版本文件缺失"
                elif not exact_version:
                    status = "✓ 已下载其他版本"
                else:
                    status = "✓ 已下载"
                    if (record.get("extension") or "").lower() != book.extension.strip().lstrip(".").lower():
                        status += "（%s）" % (record.get("extension") or "其他格式").upper()
        except Exception:
            status = ""
    return status


STATUS_PREFIXES = ("✓ ", "! ", "→ ")


def book_status_title(book: Book, status: str) -> str:
    prefix = "✓ " if status.startswith("✓") else "! " if "文件缺失" in status else "→ " if status == "已在队列" else ""
    return prefix + book.title


def book_status_tags(status: str) -> tuple:
    if status.startswith("✓"):
        return ("downloaded",)
    if "记录待修复" in status:
        return ("record_pending",)
    if "文件缺失" in status:
        return ("download_missing",)
    return ("queued",) if status == "已在队列" else ()


def book_row(book: Book, db=None, queue=None) -> Tuple:
    status = book_download_status(book, db, queue)
    return (
        book_status_title(book, status),
        book.author,
        text_for(book.title, book.author) or getattr(book, "douban_rating", ""),
        book.publisher,
        normalize_year(book.year),
        language_label(book),
        book.display_extension,
        book.filesize_string or human_size(book.filesize),
        book.id,
        book.hash,
        status,
        site_rating(book),
    )


def site_rating(book: Book) -> str:
    """网站自己的兴趣/质量评分（interestScore / qualityScore）。

    与豆瓣评分是两回事：这里只显示网站接口给的值，没有就留空，
    不要拿豆瓣评分回填，否则用户会以为是同一份数据。
    """
    interest = str(getattr(book, "rating", "") or "").strip()
    quality = str(getattr(book, "quality", "") or "").strip()
    if interest and quality:
        return "%s / %s" % (interest, quality)
    return interest or quality


BOOK_COLUMNS = [
    ("title", "书名", 240),
    ("author", "作者", 130),
    ("douban_rating", "豆瓣评分", 72),
    ("publisher", "出版社", 130),
    ("year", "年份", 56),
    ("language", "语言", 100),
    ("extension", "格式", 56),
    ("size", "大小", 76),
    ("book_id", "Book ID", 84),
    ("hash", "Hash", 64),
    ("status", "下载状态", 70),
    # 网站自己的评分（兴趣分 / 质量分）：默认不在可见列里，需要时用右键“显示列”打开
    ("site_rating", "站内评分", 92),
]


def book_iid(prefix: str, book: Book) -> str:
    return "%s-%s-%s" % (prefix, book.id, book.hash or "0")
