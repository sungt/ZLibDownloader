# -*- coding: utf-8 -*-
"""界面色板与自绘 ttk 元素（滚动条、复选框、单选框、下拉箭头）。

色彩取意“宣纸 + 黛青 + 赭石”：暖白纸面、墨色侧栏、黛青为主操作色、赭石为点缀。
所有界面颜色都应从 PALETTE 取值，不在各页面另写十六进制色。
深色模式通过 apply_palette() 就地替换 PALETTE，再由 refresh_widgets() 刷新已存在的控件。
"""

from __future__ import annotations

import base64
import io
import tkinter as tk

try:
    from PIL import Image, ImageDraw
except ImportError:  # 没有 Pillow 时退回 clam 自带元素
    Image = ImageDraw = None

FONT = "Microsoft YaHei UI"

LIGHT = {
    # 纸面与表面
    "bg": "#f4f1ea",            # 窗口底色（宣纸）
    "surface": "#fffdf8",       # 卡片、表格、输入框
    "surface_alt": "#f9f6ef",   # 斑马纹
    "subtle": "#ece6da",        # 表头、状态栏、标签页底
    "subtle_hover": "#e4dccd",
    "border": "#e0d8c9",
    "border_strong": "#cbbfa9",
    "border_button": "#dbd2c2",
    # 文字
    "ink": "#24211d",           # 标题
    "text": "#3b362f",          # 正文
    "muted": "#766d61",         # 说明文字
    "faint": "#a69c8d",         # 禁用
    # 黛青：主操作
    "accent": "#2f6b64",
    "accent_hover": "#295e58",
    "accent_pressed": "#204b46",
    "accent_soft": "#e3eeea",
    "accent_soft_hover": "#d4e6e1",
    "accent_soft_pressed": "#c3dcd5",
    "accent_border": "#b8d2cb",
    "selection": "#dcebe6",
    "selection_fg": "#183e3a",
    # 赭石：点缀
    "ochre": "#b2622c",
    "ochre_soft": "#f6e9dd",
    # 状态
    "danger": "#a6423a",
    "danger_soft": "#fbefec",
    "danger_hover": "#f6e0dc",
    "danger_pressed": "#efd0ca",
    "danger_border": "#e6c3bd",
    "success": "#3a7a4c",
    "warning": "#a66a18",
    # 剩余额度进度条：比状态色更柔和的绿/黄/红，避免大面积色块扎眼
    "quota_ok": "#7ea98b",
    "quota_low": "#cfae66",
    "quota_danger": "#c78c82",
    # 墨色侧栏
    "sidebar": "#1e2728",
    "sidebar_hover": "#293536",
    "sidebar_pressed": "#2f3d3e",
    "sidebar_active": "#33453f",
    "sidebar_text": "#b3bdba",
    "sidebar_muted": "#76857f",
    "sidebar_brand": "#f3ede1",
    "sidebar_line": "#2c3738",
    "on_accent": "#ffffff",     # 主按钮、勾选框上的文字/记号
    "cover_bg": "#ece6da",
}


# 深色：墨夜底、略提亮的黛青，正文用暖灰白，避免纯黑纯白的刺眼对比
DARK = {
    "bg": "#1a1c1b",
    "surface": "#222524",
    "surface_alt": "#252928",
    "subtle": "#2b2f2e",
    "subtle_hover": "#343938",
    "border": "#343938",
    "border_strong": "#4b524f",
    "border_button": "#3d4341",
    "ink": "#eee9df",
    "text": "#d8d2c6",
    "muted": "#9c968a",
    "faint": "#6a675f",
    "accent": "#62aa9f",
    "accent_hover": "#72b8ad",
    "accent_pressed": "#4f9187",
    "accent_soft": "#223b37",
    "accent_soft_hover": "#29463f",
    "accent_soft_pressed": "#30524b",
    "accent_border": "#3b5f58",
    "selection": "#2a4743",
    "selection_fg": "#e8f3f0",
    "ochre": "#c97b43",
    "ochre_soft": "#33291f",
    "danger": "#e0806f",
    "danger_soft": "#382321",
    "danger_hover": "#432926",
    "danger_pressed": "#4f2f2b",
    "danger_border": "#6a3d36",
    "success": "#7dbb8e",
    "warning": "#d9a455",
    # 剩余额度进度条：比状态色更柔和的绿/黄/红，避免大面积色块扎眼
    "quota_ok": "#6f9c80",
    "quota_low": "#bd9a55",
    "quota_danger": "#b17d6f",
    "sidebar": "#121514",
    "sidebar_hover": "#1b201f",
    "sidebar_pressed": "#212726",
    "sidebar_active": "#263532",
    "sidebar_text": "#a8b2af",
    "sidebar_muted": "#68746f",
    "sidebar_brand": "#f3ede1",
    "sidebar_line": "#222827",
    "on_accent": "#0f1f1c",
    "cover_bg": "#2b2f2e",
}

THEMES = {"light": LIGHT, "dark": DARK}
THEME_LABELS = {"light": "浅色", "dark": "深色", "system": "跟随系统"}

# 所有模块都引用这同一个字典；切换主题时就地替换内容
PALETTE = dict(LIGHT)
P = PALETTE
_current = {"mode": "light"}


def system_prefers_dark() -> bool:
    """读取 Windows“应用模式”设置；非 Windows 或读取失败时按浅色处理。"""
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize")
        try:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        finally:
            winreg.CloseKey(key)
        return int(value) == 0
    except Exception:
        return False


def resolve_mode(setting: str) -> str:
    if setting == "system":
        return "dark" if system_prefers_dark() else "light"
    return setting if setting in THEMES else "light"


def current_mode() -> str:
    return _current["mode"]


def apply_palette(mode: str) -> bool:
    """切换色板；返回是否真的发生了变化。"""
    mode = mode if mode in THEMES else "light"
    changed = mode != _current["mode"]
    PALETTE.clear()
    PALETTE.update(THEMES[mode])
    _current["mode"] = mode
    return changed


def _photo(root, image):
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    return tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")


def _rgba(color, alpha=255):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4)) + (alpha,)


class _Painter:
    """4 倍超采样绘制，缩小后边缘平滑。"""

    def __init__(self, width, height, factor=4):
        self.factor = factor
        self.size = (width, height)
        self.image = Image.new("RGBA", (width * factor, height * factor), (0, 0, 0, 0))
        self.draw = ImageDraw.Draw(self.image)

    def s(self, value):
        return round(value * self.factor)

    def rounded(self, box, radius, fill=None, outline=None, width=1):
        self.draw.rounded_rectangle(tuple(self.s(v) for v in box), radius=self.s(radius),
                                    fill=_rgba(fill) if fill else None,
                                    outline=_rgba(outline) if outline else None,
                                    width=self.s(width) if outline else 0)

    def ellipse(self, box, fill=None, outline=None, width=1):
        self.draw.ellipse(tuple(self.s(v) for v in box), fill=_rgba(fill) if fill else None,
                          outline=_rgba(outline) if outline else None, width=self.s(width) if outline else 0)

    def line(self, points, color, width):
        self.draw.line([(self.s(x), self.s(y)) for x, y in points], fill=_rgba(color),
                       width=self.s(width), joint="curve")

    def done(self):
        resampling = getattr(Image, "Resampling", Image)
        return self.image.resize(self.size, resampling.LANCZOS)


def _check_images(root, unit):
    n = max(14, round(16 * unit))
    gap = round(7 * unit)  # 指示器与文字之间的透明间距
    images = {}
    for state in ("off", "off_hover", "on", "on_hover", "disabled", "disabled_on", "mixed"):
        p = _Painter(n + gap, n)
        box = (1, 1, n - 1, n - 1)
        if state in ("on", "on_hover", "mixed", "disabled_on"):
            fill = {"on": P["accent"], "on_hover": P["accent_hover"], "mixed": P["accent"],
                    "disabled_on": P["faint"]}[state]
            p.rounded(box, n * .22, fill=fill)
            if state == "mixed":
                p.line([(n * .28, n / 2), (n * .72, n / 2)], P["on_accent"], max(1.6, n * .12))
            else:
                p.line([(n * .26, n * .52), (n * .43, n * .69), (n * .75, n * .33)], P["on_accent"], max(1.6, n * .12))
        else:
            outline = {"off": P["border_strong"], "off_hover": P["accent"], "disabled": P["border"]}[state]
            p.rounded(box, n * .22, fill=P["surface"] if state != "disabled" else P["subtle"],
                      outline=outline, width=max(1, unit))
        images[state] = _photo(root, p.done())
    return images


def _radio_images(root, unit):
    n = max(14, round(16 * unit))
    gap = round(7 * unit)
    images = {}
    for state in ("off", "off_hover", "on", "disabled"):
        p = _Painter(n + gap, n)
        box = (1, 1, n - 1, n - 1)
        if state == "on":
            p.ellipse(box, fill=P["accent"])
            r = n * .2
            p.ellipse((n / 2 - r, n / 2 - r, n / 2 + r, n / 2 + r), fill=P["on_accent"])
        else:
            p.ellipse(box, fill=P["surface"] if state != "disabled" else P["subtle"],
                      outline={"off": P["border_strong"], "off_hover": P["accent"], "disabled": P["border"]}[state],
                      width=max(1, unit))
        images[state] = _photo(root, p.done())
    return images


def _arrow_images(root, unit):
    w, h = max(10, round(12 * unit)), max(8, round(8 * unit))
    images = {}
    for state, color in (("normal", P["muted"]), ("active", P["accent"]), ("disabled", P["faint"])):
        p = _Painter(w, h)
        p.line([(w * .18, h * .3), (w * .5, h * .72), (w * .82, h * .3)], color, max(1.4, 1.6 * unit))
        images[state] = _photo(root, p.done())
    return images


def _thumb_images(root, unit, orient):
    thick = max(8, round(10 * unit))
    length = thick * 3
    images = {}
    for state, color in (("normal", P["border"]), ("active", P["border_strong"]), ("pressed", P["accent"])):
        w, h = (thick, length) if orient == "v" else (length, thick)
        p = _Painter(w, h)
        inset = max(2, thick * .22)
        box = (inset, inset, w - inset, h - inset)
        p.rounded(box, (thick - inset * 2) / 2, fill=color)
        images[state] = _photo(root, p.done())
    trough = Image.new("RGBA", (thick, thick), _rgba(P["bg"]))
    images["trough"] = _photo(root, trough)
    return images, thick


def _build_images(root, unit):
    images = {"check": _check_images(root, unit), "radio": _radio_images(root, unit),
              "arrow": _arrow_images(root, unit)}
    for orient in ("v", "h"):
        images["thumb_" + orient], images["thick_" + orient] = _thumb_images(root, unit, orient)
    return images


def _repaint(old, new):
    """把新图片内容拷进已注册到 ttk 元素的旧图片，元素本身无需重建。"""
    for key, value in new.items():
        if isinstance(value, dict):
            _repaint(old[key], value)
        elif isinstance(value, tk.PhotoImage):
            target = old[key]
            target.blank()
            target.tk.call(target, "copy", value, "-compositingrule", "set")


def install_elements(root, style) -> None:
    """用自绘图片替换 clam 的滚动条、复选/单选指示器和下拉箭头；主题切换时重绘。"""
    if Image is None:
        return
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    if getattr(root, "_zlib_theme_elements", False):
        _repaint(root._zlib_theme_images, _build_images(root, unit))
        return
    refs = root._zlib_theme_images = _build_images(root, unit)

    checks = refs["check"]
    style.element_create("Zlib.Checkbutton.indicator", "image", checks["off"],
                         ("disabled", "selected", checks["disabled_on"]),
                         ("disabled", checks["disabled"]),
                         ("alternate", checks["mixed"]),
                         ("selected", "active", checks["on_hover"]),
                         ("selected", checks["on"]),
                         ("active", checks["off_hover"]),
                         border=0, sticky="w")
    style.layout("TCheckbutton", [("Checkbutton.padding", {"sticky": "nswe", "children": [
        ("Zlib.Checkbutton.indicator", {"side": "left", "sticky": ""}),
        ("Checkbutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Checkbutton.label", {"sticky": "nswe"})]})]})])

    radios = refs["radio"]
    style.element_create("Zlib.Radiobutton.indicator", "image", radios["off"],
                         ("disabled", radios["disabled"]),
                         ("selected", radios["on"]),
                         ("active", radios["off_hover"]),
                         border=0, sticky="w")
    style.layout("TRadiobutton", [("Radiobutton.padding", {"sticky": "nswe", "children": [
        ("Zlib.Radiobutton.indicator", {"side": "left", "sticky": ""}),
        ("Radiobutton.focus", {"side": "left", "sticky": "w", "children": [
            ("Radiobutton.label", {"sticky": "nswe"})]})]})])

    arrows = refs["arrow"]
    style.element_create("Zlib.Combobox.downarrow", "image", arrows["normal"],
                         ("disabled", arrows["disabled"]), ("active", arrows["active"]),
                         ("pressed", arrows["active"]), border=0, sticky="")
    pad = round(10 * unit)
    style.layout("TCombobox", [("Combobox.field", {"sticky": "nswe", "children": [
        ("Zlib.Combobox.downarrow", {"side": "right", "sticky": "ns"}),
        ("Combobox.padding", {"sticky": "nswe", "children": [
            ("Combobox.textarea", {"sticky": "nswe"})]})]})])
    style.configure("TCombobox", arrowsize=0, postoffset=(0, 2, 0, 0))
    style.configure("TCombobox", padding=(8, 5, pad, 5))

    for orient, name in (("v", "Vertical"), ("h", "Horizontal")):
        thumbs, thick = refs["thumb_" + orient], refs["thick_" + orient]
        style.element_create("Zlib.%s.Scrollbar.trough" % name, "image", thumbs["trough"], border=0, sticky="nswe")
        style.element_create("Zlib.%s.Scrollbar.thumb" % name, "image", thumbs["normal"],
                             ("pressed", thumbs["pressed"]), ("active", thumbs["active"]),
                             border=(thick // 2 if orient == "v" else thick, thick if orient == "v" else thick // 2),
                             sticky="nswe")
        style.layout("%s.TScrollbar" % name, [("Zlib.%s.Scrollbar.trough" % name, {"sticky": "nswe", "children": [
            ("Zlib.%s.Scrollbar.thumb" % name, {"expand": "1", "sticky": "nswe"})]})])
        style.configure("%s.TScrollbar" % name, width=thick, arrowsize=thick)
    root._zlib_theme_elements = True


def brand_mark(parent, size: int) -> tk.Canvas:
    """侧栏品牌标记：赭石圆角方块内一个反白的“Z”。"""
    canvas = tk.Canvas(parent, width=size, height=size, highlightthickness=0, borderwidth=0,
                       background=P["sidebar"])
    canvas._zlib_brand_size = size
    _paint_brand(canvas)
    return canvas


def _paint_brand(canvas):
    size = canvas._zlib_brand_size
    canvas.delete("all")
    canvas.configure(background=P["sidebar"])
    if Image is not None:
        # 与程序图标同一造型（logo.py）
        from .logo import render
        canvas._photo = _photo(canvas, render(size, padding=0.0))
        canvas.create_image(0, 0, anchor="nw", image=canvas._photo)
    else:
        canvas.create_rectangle(0, 0, size, size, fill=P["ochre"], outline="")
        canvas.create_text(size / 2, size / 2, text="Z", fill=P["sidebar_brand"], font=(FONT, int(size * .4), "bold"))


# —— 主题切换：刷新已存在的经典 tk 控件与登记的回调 ——

_listeners = []


def on_theme_change(callback) -> None:
    """登记主题切换回调（例如表格状态色、日志颜色）；对象销毁后自动忽略。"""
    import weakref
    try:
        ref = weakref.WeakMethod(callback)
    except TypeError:
        ref = (lambda cb=callback: cb)
    _listeners.append(ref)


def _classic_colors(widget):
    cls = widget.winfo_class()
    if cls in ("Text", "Listbox"):
        options = dict(background=P["surface"], foreground=P["text"], selectbackground=P["selection"],
                       selectforeground=P["selection_fg"], highlightbackground=P["border"],
                       highlightcolor=P["accent_border"] if cls == "Text" else P["accent"])
        if cls == "Text":
            options["insertbackground"] = P["accent"]
        return options
    if cls == "Menu":
        return dict(background=P["surface"], foreground=P["text"], activebackground=P["selection"],
                    activeforeground=P["selection_fg"], disabledforeground=P["faint"], selectcolor=P["accent"])
    if cls in ("Toplevel", "Tk"):
        return dict(background=P["bg"])
    if cls == "Canvas":
        return dict(background=P["bg"])
    return None


def refresh_widgets(root) -> None:
    """切换主题后，逐个更新不受 ttk 样式控制的控件。"""
    stack = [root]
    while stack:
        widget = stack.pop()
        try:
            stack.extend(widget.winfo_children())
            if hasattr(widget, "_zlib_brand_size"):
                _paint_brand(widget)
                continue
            if getattr(widget, "_zlib_sidebar_canvas", False):
                widget.configure(background=P["sidebar"])
                continue
            if getattr(widget, "_zlib_vision_canvas", False):
                widget.configure(background=P["surface"])
                continue
            if getattr(widget, "_zlib_keep_colors", False):
                continue
            options = _classic_colors(widget)
            if options:
                widget.configure(**options)
            if widget.winfo_class() == "TCombobox":
                # 下拉列表是 Tcl 内部窗口，不在 Python 控件树中
                popdown = widget.tk.call("ttk::combobox::PopdownWindow", widget)
                listbox = "%s.f.l" % popdown
                widget.tk.call(listbox, "configure", "-background", P["surface"], "-foreground", P["text"],
                               "-selectbackground", P["selection"], "-selectforeground", P["selection_fg"])
        except tk.TclError:
            continue
    for ref in list(_listeners):
        callback = ref()
        if callback is None:
            _listeners.remove(ref)
            continue
        try:
            callback()
        except tk.TclError:
            _listeners.remove(ref)
    set_titlebar_dark(root, current_mode() == "dark")
    for widget in root.winfo_children():
        if isinstance(widget, tk.Toplevel):
            set_titlebar_dark(widget, current_mode() == "dark")


def set_titlebar_dark(window, dark: bool) -> None:
    """Windows 10 1809+ / 11：让系统标题栏跟随深色模式。其它平台忽略。"""
    import os
    if os.name != "nt":
        return
    try:
        import ctypes
        from ctypes import wintypes
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        set_attribute = ctypes.windll.dwmapi.DwmSetWindowAttribute
        set_attribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        for attribute in (20, 19):  # DWMWA_USE_IMMERSIVE_DARK_MODE（新旧两个编号）
            if set_attribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                break
        # 通知系统重绘窗口框架（不改变位置、尺寸和最大化状态）
        SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x1, 0x2, 0x4, 0x10, 0x20
        ctypes.windll.user32.SetWindowPos(hwnd, None, 0, 0, 0, 0,
                                          SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
    except Exception:
        pass


def install_toplevel_hook(root) -> None:
    """新开的对话框窗口也使用当前标题栏颜色。"""
    import os
    if os.name != "nt" or getattr(root, "_zlib_toplevel_hook", False):
        return
    root._zlib_toplevel_hook = True

    def mapped(event):
        widget = event.widget
        if isinstance(widget, tk.Toplevel) and not getattr(widget, "_zlib_titlebar_done", False):
            widget._zlib_titlebar_done = True
            if current_mode() == "dark":
                # 不在 <Map> 回调里直接刷新界面、调用 Win32：排到空闲时执行（见 winicon 模块说明）
                def apply(window=widget):
                    try:
                        if window.winfo_exists():
                            set_titlebar_dark(window, True)
                    except tk.TclError:
                        pass
                root.after_idle(apply)
    root.bind_class("Toplevel", "<Map>", mapped, add="+")
