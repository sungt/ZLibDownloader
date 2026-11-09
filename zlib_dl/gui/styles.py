# -*- coding: utf-8 -*-
"""按钮角色、ttk 样式与主题安装（从 widgets.py 拆出）。"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .icons import button_icon
from .theme import FONT, PALETTE as P, apply_palette, install_elements, install_toplevel_hook, refresh_widgets, resolve_mode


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
    # 图片找书左栏：LabelFrame / 画布 / 说明文字同用 surface，不留一块突兀的窗口底色。
    style.configure("VisionSurface.TFrame", background=P["surface"])
    style.configure("VisionPane.TLabelframe", background=P["surface"],
                    bordercolor=P["border"], lightcolor=P["surface"], darkcolor=P["surface"])
    style.configure("VisionPane.TLabelframe.Label", background=P["surface"],
                    foreground=P["ink"], font=bold)
    style.configure("VisionNote.TLabel", foreground=P["muted"], background=P["surface"])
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
    # 分页条的跳页输入：比表单里的 Spinbox 窄一圈，给上下小箭头留出位置。
    # 输入框的 -font 默认是 TkTextFont（不跟设置里的字号变），所以按“按钮行高 - 输入框行高”
    # 补垂直内边距，让它和同一行的分页按钮一样高；量不到字体就用默认字号下的 8。
    pad_y = 8
    try:
        import tkinter.font as tkfont
        pad_y = max(3, int(round(7 + (tkfont.Font(root=root, family=FONT, size=size).metrics("linespace")
                                     - tkfont.nametofont("TkTextFont", root=root).metrics("linespace")) / 2.0)))
    except Exception:  # noqa: BLE001 - 量字体失败只影响观感，不能挡住主题安装
        pad_y = 8
    style.configure("Pager.TSpinbox", padding=(4, pad_y), arrowsize=15, background=P["subtle"])
    style.map("Pager.TSpinbox", background=[("active", P["subtle_hover"])])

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
    # 首次启动向导左侧步骤条：未到 / 当前 / 已完成
    style.configure("WizardStep.TLabel", background=P["sidebar"], foreground=P["sidebar_muted"],
                    font=(FONT, size), padding=(14, 9))
    style.configure("WizardStepActive.TLabel", background=P["sidebar_active"], foreground=P["sidebar_brand"],
                    font=(FONT, size, "bold"), padding=(14, 9))
    style.configure("WizardStepDone.TLabel", background=P["sidebar"], foreground=P["sidebar_text"],
                    font=(FONT, size), padding=(14, 9))
    style.configure("WizardTitle.TLabel", background=P["sidebar"], foreground=P["sidebar_brand"],
                    font=(FONT, size + 2, "bold"), padding=(14, 16, 14, 10))
    style.configure("WizardFooter.TFrame", background=P["surface_alt"])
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
