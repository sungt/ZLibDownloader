# -*- coding: utf-8 -*-
"""把文件放进 Windows 剪贴板（复制 / 剪切），之后在资源管理器的任意文件夹里 Ctrl+V 即可粘贴。

做法与资源管理器自己相同：
- CF_HDROP：DROPFILES 结构 + 以 \\0 分隔、\\0\\0 结尾的 UTF-16 路径列表；
- “Preferred DropEffect”：1 = 复制，2 = 移动（剪切）。资源管理器粘贴时据此决定复制还是移动。

只在 Windows 上可用；其它系统返回 (False, 说明)，不抛异常。
"""
from __future__ import annotations

import os
import struct
import time
from typing import Iterable, List, Tuple

IS_WINDOWS = os.name == "nt"
CF_HDROP = 15
DROPEFFECT_COPY = 1
DROPEFFECT_MOVE = 2
GMEM_MOVEABLE = 0x0002
_DROPFILES_SIZE = 20   # DWORD pFiles + POINT pt + BOOL fNC + BOOL fWide


def existing_files(paths: Iterable[str]) -> List[str]:
    """去重、转成绝对路径，只留下确实存在的文件（保持原顺序）。"""
    result, seen = [], set()
    for path in paths:
        path = os.path.abspath(str(path or "")) if path else ""
        key = os.path.normcase(path)
        if path and key not in seen and os.path.isfile(path):
            seen.add(key)
            result.append(path)
    return result


def build_hdrop(paths: Iterable[str]) -> bytes:
    """CF_HDROP 数据：DROPFILES 头 + 宽字符路径列表。"""
    header = struct.pack("<IiiII", _DROPFILES_SIZE, 0, 0, 0, 1)
    body = "".join(str(path) + "\0" for path in paths) + "\0"
    return header + body.encode("utf-16-le")


def build_drop_effect(cut: bool) -> bytes:
    return struct.pack("<I", DROPEFFECT_MOVE if cut else DROPEFFECT_COPY)


class _WinClipboard:
    """最小的 Win32 剪贴板封装（ctypes；显式声明参数类型，64 位句柄不被截断）。"""

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.OpenClipboard.argtypes = [wintypes.HWND]
        user32.OpenClipboard.restype = wintypes.BOOL
        user32.EmptyClipboard.restype = wintypes.BOOL
        user32.CloseClipboard.restype = wintypes.BOOL
        user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        user32.SetClipboardData.restype = wintypes.HANDLE
        user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        user32.RegisterClipboardFormatW.restype = wintypes.UINT
        kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
        kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
        self.user32, self.kernel32 = user32, kernel32

    def open(self, hwnd: int = 0) -> bool:
        return bool(self.user32.OpenClipboard(hwnd or None))

    def empty(self) -> bool:
        return bool(self.user32.EmptyClipboard())

    def close(self) -> None:
        self.user32.CloseClipboard()

    def register_format(self, name: str) -> int:
        return int(self.user32.RegisterClipboardFormatW(name))

    def set_data(self, fmt: int, data: bytes) -> bool:
        handle = self.kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        pointer = self.kernel32.GlobalLock(handle)
        if not pointer:
            self.kernel32.GlobalFree(handle)
            return False
        self.ctypes.memmove(pointer, data, len(data))
        self.kernel32.GlobalUnlock(handle)
        if not self.user32.SetClipboardData(fmt, handle):
            self.kernel32.GlobalFree(handle)   # 设置失败时内存仍归我们
            return False
        return True   # 成功后内存归剪贴板所有，不能再释放


def set_files(paths: Iterable[str], *, cut: bool = False, hwnd: int = 0, api=None) -> Tuple[bool, str]:
    """把文件放进剪贴板；返回 (是否成功, 给用户看的一句话)。

    hwnd 传本程序的窗口句柄：以空句柄打开剪贴板时，EmptyClipboard 会把所有者设为空，
    按 Win32 文档此后 SetClipboardData 可能失败。
    """
    files = existing_files(paths)
    verb = "剪切" if cut else "复制"
    if not files:
        return False, "所选书目没有本地文件，无法%s" % verb
    if api is None:
        if not IS_WINDOWS:
            return False, "复制 / 剪切文件只在 Windows 上可用"
        try:
            api = _WinClipboard()
        except (OSError, AttributeError) as exc:
            return False, "无法访问系统剪贴板：%s" % exc
    opened = False
    for _ in range(10):   # 剪贴板可能正被别的程序占用，稍等重试
        if api.open(hwnd):
            opened = True
            break
        time.sleep(0.05)
    if not opened:
        return False, "系统剪贴板正被其它程序占用，请稍后再试"
    try:
        api.empty()
        if not api.set_data(CF_HDROP, build_hdrop(files)):
            return False, "写入系统剪贴板失败"
        effect = api.register_format("Preferred DropEffect")
        if effect:
            api.set_data(effect, build_drop_effect(cut))
    finally:
        api.close()
    return True, "已%s %d 个文件，到目标文件夹里按 Ctrl+V 粘贴" % (verb, len(files))
