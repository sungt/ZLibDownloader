# -*- coding: utf-8 -*-
"""Windows 原生窗口图标：按当前 DPI 取 .ico 中的精确尺寸，避免任务栏、标题栏图标被拉伸发糊。

Tk 的 iconbitmap/iconphoto 只给窗口 16、32 两档图标（iconphoto 甚至会退回第一张 256 图），
任务栏实际需要 24/30/36/48 像素等，由系统临时缩放，看起来就糊。这里绕过 Tk：
1. 打包运行时，大图标直接从 exe 内嵌图标资源加载（系统可按任务栏实际尺寸重新取对应那一帧）；
2. 小图标及源码运行时，从 .ico 按 GetSystemMetricsForDpi 的精确尺寸加载（.ico 内含 16–256 各档）；
3. 窗口移到不同缩放比例的显示器时重新设置。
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


def apply_native_icon(window, ico_path: str, *, force: bool = False) -> bool:
    """给 Tk 顶层窗口设置清晰的大/小图标；非 Windows 或失败时返回 False（保留 Tk 设置的图标）。"""
    if os.name != "nt" or not ico_path:
        return False
    try:
        api = _api()
        window.update_idletasks()
        hwnd = _hwnd(window, api)
        dpi, big_size, small_size = _icon_sizes(api, hwnd)
        if not force and getattr(window, "_zlib_icon_dpi", None) == dpi:
            return True
        cache = window.__dict__.setdefault("_zlib_icon_cache", {})   # 按尺寸缓存句柄，反复设置不泄漏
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


def install(window, ico_path: str) -> bool:
    """设置图标，并在窗口显示、移到其它缩放比例的显示器时自动更新。"""
    if os.name != "nt" or not ico_path:
        return False
    ok = apply_native_icon(window, ico_path, force=True)

    def on_map(event):
        if event.widget is window:
            apply_native_icon(window, ico_path, force=True)

    def on_configure(event):
        if event.widget is window:          # 只在 DPI 变化时重新加载
            apply_native_icon(window, ico_path)

    window.bind("<Map>", on_map, add="+")
    window.bind("<Configure>", on_configure, add="+")
    # 首次显示后再设一次：Tk 映射窗口时可能重设自己的图标；窗口先关掉就取消，避免 invalid command name
    job = window.after(300, lambda: apply_native_icon(window, ico_path, force=True))

    def cancel(event):
        if event.widget is window:
            try:
                window.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
    window.bind("<Destroy>", cancel, add="+")
    return ok
