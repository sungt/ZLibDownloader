# -*- coding: utf-8 -*-
"""测试期桌面行为：让 Tk 窗口不抢前台焦点（Windows）。

GUI 测试会创建大量 Tk 根窗口与对话框；默认每次显示都会把窗口提到前台，开发时正在做的
事会被打断。这里在测试进程内统一处理：

1. 给窗口加上 Windows 的 WS_EX_NOACTIVATE 扩展样式（窗口照常显示、照常可测量，
   但不会成为前台窗口、点它也不会激活）；
2. 窗口第一次映射时，如果它仍被系统提到了前台，就把前台还给原来的窗口
   （SetForegroundWindow），避免抢走正在写代码的编辑器焦点。

只作用于当前测试进程创建的窗口，不修改系统级行为、不拦截其它程序的窗口。
需要肉眼看界面时设 ZLIB_TEST_FOREGROUND=1（或 run_tests.py --foreground）。
非 Windows 平台什么都不做。
"""
from __future__ import annotations

import os

GWL_EXSTYLE = -20
WS_EX_NOACTIVATE = 0x08000000

_installed = False


def enabled() -> bool:
    """默认开启；ZLIB_TEST_FOREGROUND=1 时恢复普通窗口（便于人工观察）。"""
    if os.name != "nt":
        return False
    flag = str(os.environ.get("ZLIB_TEST_FOREGROUND", "")).strip().lower()
    return flag not in ("1", "true", "yes", "on")


def _user32():
    import ctypes
    return ctypes.windll.user32


def _foreground() -> int:
    try:
        return int(_user32().GetForegroundWindow() or 0)
    except Exception:  # noqa: BLE001
        return 0


def _handles(window):
    """Tk 控件的窗口句柄 + 顶层包装句柄（Tk 在 Windows 上多包了一层）。"""
    import ctypes
    handles = set()
    try:
        hwnd = int(window.winfo_id())
    except Exception:  # noqa: BLE001 - 窗口已销毁
        return handles
    handles.add(hwnd)
    try:
        parent = int(_user32().GetParent(ctypes.c_void_p(hwnd)) or 0)
        if parent:
            handles.add(parent)
    except Exception:  # noqa: BLE001
        pass
    return handles


def make_passive(window) -> None:
    """给窗口加上“不激活”样式；失败时静默（不影响测试本身）。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        user32 = _user32()
        get_style = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
        set_style = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
        for hwnd in _handles(window):
            style = get_style(ctypes.c_void_p(hwnd), GWL_EXSTYLE)
            if not style & WS_EX_NOACTIVATE:
                set_style(ctypes.c_void_p(hwnd), GWL_EXSTYLE, style | WS_EX_NOACTIVATE)
    except Exception:  # noqa: BLE001 - 样式设置失败只是还会抢焦点
        pass


def _settle(window, previous: int) -> int:
    """映射后再补一次样式；若前台被它抢走了就还给 previous。返回还给的句柄。"""
    make_passive(window)
    if not previous:
        return 0
    try:
        import ctypes
        if _foreground() in _handles(window):
            _user32().SetForegroundWindow(ctypes.c_void_p(previous))
            return previous
    except Exception:  # noqa: BLE001 - 还不了前台也不影响测试
        pass
    return 0


def install() -> bool:
    """给之后创建的所有 Tk / Toplevel 打上不抢焦点样式；返回是否启用。"""
    global _installed
    if _installed or not enabled():
        return False
    try:
        import tkinter as tk
    except Exception:  # noqa: BLE001 - 无 Tk 环境（纯核心测试）
        return False

    def guarded(cls):
        original = cls.__init__
        if getattr(original, "_zlib_passive", False):
            return

        def __init__(self, *args, _original=original, **kwargs):
            previous = _foreground()
            _original(self, *args, **kwargs)
            state = {"previous": previous}
            make_passive(self)

            def on_map(event=None):
                if event is not None and getattr(event, "widget", None) is not self:
                    return
                state["previous"] = _settle(self, state["previous"]) or state["previous"]

            def later():
                # 窗口可能在 idle 之前就被测试销毁：不要再触发 Tcl 回调噪音。
                try:
                    if self.winfo_exists():
                        on_map()
                except tk.TclError:
                    pass

            try:
                self.bind("<Map>", on_map, add="+")
                self.after_idle(later)
            except tk.TclError:
                pass

        __init__._zlib_passive = True
        cls.__init__ = __init__

    for cls in (tk.Tk, tk.Toplevel):
        guarded(cls)
    _installed = True
    return True
