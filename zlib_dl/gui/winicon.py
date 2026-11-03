# -*- coding: utf-8 -*-
"""Windows 原生窗口图标：按当前 DPI 取 .ico 中的精确尺寸，避免任务栏、标题栏图标被拉伸发糊。

Tk 的 iconbitmap/iconphoto 只给窗口 16、32 两档图标（iconphoto 甚至会退回第一张 256 图），
任务栏实际需要 24/30/36/48 像素等，由系统临时缩放，看起来就糊。这里绕过 Tk：
1. 打包运行时，大图标直接从 exe 内嵌图标资源加载（系统可按任务栏实际尺寸重新取对应那一帧）；
2. 小图标及源码运行时，从 .ico 按 GetSystemMetricsForDpi 的精确尺寸加载（.ico 内含 16–256 各档）；
3. 窗口移到不同缩放比例的显示器时重新设置。

事件回调里不做重活（v1.29.1）：主窗口的 <Configure> 在拖动、缩放、从托盘恢复时每秒可来几十次，
Windows 上这些事件是在系统的移动 / 缩放模态循环里、Tk 处理 WM_SIZE 等消息的过程中同步送来的。
旧版在回调里直接 update_idletasks() 并调用 Win32 接口，等于在 Tk 处理消息的半途重入它的空闲队列，
这是 Tk 在 Windows 上“主循环里 access violation、没有 Python 调用栈”的典型诱因。
现在回调只做一次很轻的 DPI 比较；真要换图标，排到空闲时由主循环执行，并合并重复请求。
"""
from __future__ import annotations

import ctypes
import os
import sys

WM_SETICON = 0x0080
ICON_SMALL, ICON_BIG = 0, 1
IMAGE_ICON = 1
LR_LOADFROMFILE = 0x0010
LR_SHARED = 0x8000
SM_CXICON, SM_CXSMICON = 11, 49
RT_GROUP_ICON = 14


class _Api:
    """独立的 WinDLL 实例：设置 argtypes 不影响程序其它地方对 user32 的调用。"""

    def __init__(self):
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.GetParent = user32.GetParent
        self.GetParent.argtypes = [wintypes.HWND]
        self.GetParent.restype = wintypes.HWND
        self.GetSystemMetrics = user32.GetSystemMetrics
        self.GetSystemMetrics.argtypes = [ctypes.c_int]
        self.GetSystemMetrics.restype = ctypes.c_int
        self.GetDpiForWindow = getattr(user32, "GetDpiForWindow", None)          # Win10 1607+
        if self.GetDpiForWindow is not None:
            self.GetDpiForWindow.argtypes = [wintypes.HWND]
            self.GetDpiForWindow.restype = wintypes.UINT
        self.GetSystemMetricsForDpi = getattr(user32, "GetSystemMetricsForDpi", None)
        if self.GetSystemMetricsForDpi is not None:
            self.GetSystemMetricsForDpi.argtypes = [ctypes.c_int, wintypes.UINT]
            self.GetSystemMetricsForDpi.restype = ctypes.c_int
        self.LoadImageW = user32.LoadImageW
        self.LoadImageW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p, wintypes.UINT,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT]
        self.LoadImageW.restype = wintypes.HANDLE
        self.SendMessageW = user32.SendMessageW
        self.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        self.SendMessageW.restype = wintypes.LPARAM
        self.GetModuleHandleW = kernel32.GetModuleHandleW
        self.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self.GetModuleHandleW.restype = wintypes.HMODULE
        self.EnumResourceNamesW = kernel32.EnumResourceNamesW
        self.ENUMRESNAMEPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMODULE, ctypes.c_void_p,
                                                  ctypes.c_void_p, ctypes.c_void_p)
        self.EnumResourceNamesW.argtypes = [wintypes.HMODULE, ctypes.c_void_p, self.ENUMRESNAMEPROC, ctypes.c_void_p]
        self.EnumResourceNamesW.restype = wintypes.BOOL


_API = None


def _api():
    global _API
    if _API is None:
        _API = _Api()
    return _API


def _hwnd(window, api) -> int:
    """Tk 顶层窗口的真正 Win32 句柄是 winfo_id 的父窗口（wrapper）。"""
    inner = window.winfo_id()
    return api.GetParent(inner) or inner


def _icon_sizes(api, hwnd):
    dpi = 96
    if api.GetDpiForWindow is not None:
        dpi = api.GetDpiForWindow(hwnd) or 96
    if api.GetSystemMetricsForDpi is not None:
        big = api.GetSystemMetricsForDpi(SM_CXICON, dpi)
        small = api.GetSystemMetricsForDpi(SM_CXSMICON, dpi)
    else:
        big, small = api.GetSystemMetrics(SM_CXICON), api.GetSystemMetrics(SM_CXSMICON)
    return dpi, big or 32, small or 16


def _exe_icon(api, size):
    """打包后的 exe 内嵌图标（PyInstaller 写入的 RT_GROUP_ICON）。LR_SHARED 让系统能按需重新取帧。"""
    if not getattr(sys, "frozen", False):
        return None
    module = api.GetModuleHandleW(None)
    found = []

    def callback(hmodule, rtype, name, param):
        found.append(name if (name or 0) <= 0xFFFF else ctypes.wstring_at(name))
        return False   # 只要第一组

    try:
        api.EnumResourceNamesW(module, RT_GROUP_ICON, api.ENUMRESNAMEPROC(callback), None)
    except Exception:
        return None
    if not found or not found[0]:
        return None
    name = found[0]
    name = ctypes.c_wchar_p(name) if isinstance(name, str) else name
    return api.LoadImageW(module, name, IMAGE_ICON, size, size, LR_SHARED) or None


def _file_icon(api, path, size):
    return api.LoadImageW(None, path, IMAGE_ICON, size, size, LR_LOADFROMFILE) or None


def apply_native_icon(window, ico_path: str, *, force: bool = False, settle: bool = False) -> bool:
    """给 Tk 顶层窗口设置清晰的大/小图标；非 Windows 或失败时返回 False（保留 Tk 设置的图标）。

    settle=True 只在启动时（不在任何事件回调里）使用：先让 Tk 建好外层窗口再取句柄。
    """
    if os.name != "nt" or not ico_path:
        return False
    try:
        api = _api()
        if settle:
            window.update_idletasks()
        hwnd = _hwnd(window, api)
        dpi, big_size, small_size = _icon_sizes(api, hwnd)
        if not force and getattr(window, "_zlib_icon_dpi", None) == dpi:
            return True
        # 按尺寸缓存图标句柄，反复设置不泄漏；与 Tk 图片缓存（_zlib_icon_cache）分开存放
        cache = window.__dict__.setdefault("_zlib_native_icons", {})
        if ("big", big_size) not in cache:
            cache[("big", big_size)] = _exe_icon(api, big_size) or _file_icon(api, ico_path, big_size)
        if ("small", small_size) not in cache:
            cache[("small", small_size)] = _file_icon(api, ico_path, small_size)
        big, small = cache[("big", big_size)], cache[("small", small_size)]
        if not big and not small:
            return False
        if big:
            api.SendMessageW(hwnd, WM_SETICON, ICON_BIG, big)
        if small:
            api.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, small)
        window._zlib_icon_dpi = dpi   # 句柄由窗口使用，程序退出时系统回收
        return True
    except Exception:
        return False


def dpi_changed(window) -> bool:
    """窗口当前 DPI 是否与上次设置图标时不同（不刷新界面、不加载图标，只读一次 DPI）。"""
    try:
        api = _api()
        hwnd = _hwnd(window, api)
        dpi = (api.GetDpiForWindow(hwnd) if api.GetDpiForWindow is not None else 96) or 96
    except Exception:  # noqa: BLE001
        return False
    return getattr(window, "_zlib_icon_dpi", None) != dpi


def install(window, ico_path: str) -> bool:
    """设置图标，并在窗口显示、移到其它缩放比例的显示器时自动更新。"""
    if os.name != "nt" or not ico_path:
        return False
    ok = apply_native_icon(window, ico_path, force=True, settle=True)
    state = {"job": None, "force": False}

    def run():
        force, state["job"], state["force"] = state["force"], None, False
        apply_native_icon(window, ico_path, force=force)

    def schedule(force):
        """排到主循环空闲时执行，多次请求只执行一次；绝不在事件回调里直接调用。"""
        state["force"] = state["force"] or force
        if state["job"] is not None:
            return
        try:
            state["job"] = window.after_idle(run)
        except Exception:  # noqa: BLE001 - 窗口正在销毁
            state["job"] = None

    def on_map(event):
        if event.widget is window:
            schedule(True)

    def on_configure(event):
        if event.widget is not window:
            return
        # 只做一次很轻的 DPI 比较：没变（绝大多数移动 / 缩放）就什么都不做
        if dpi_changed(window):
            schedule(False)

    window.bind("<Map>", on_map, add="+")
    window.bind("<Configure>", on_configure, add="+")
    # 首次显示后再设一次：Tk 映射窗口时可能重设自己的图标；窗口先关掉就取消，避免 invalid command name
    job = window.after(300, lambda: apply_native_icon(window, ico_path, force=True))

    def cancel(event):
        if event.widget is window:
            for pending in (job, state["job"]):
                if pending is None:
                    continue
                try:
                    window.after_cancel(pending)
                except Exception:  # noqa: BLE001
                    pass
            state["job"] = None
    window.bind("<Destroy>", cancel, add="+")
    return ok
