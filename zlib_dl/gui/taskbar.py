# -*- coding: utf-8 -*-
"""Windows 任务栏下载进度（ITaskbarList3）。

纯 ctypes 实现，不引入新依赖。非 Windows 或任何一步失败都静默降级为无操作，
绝不抛异常、绝不阻塞界面；测试通过替换 _create_backend 检查下发内容。
"""
from __future__ import annotations

import ctypes
import os
from ctypes import wintypes

# ITaskbarList3::SetProgressState 的取值
TBPFLAG_NOPROGRESS = 0x0
TBPFLAG_INDETERMINATE = 0x1
TBPFLAG_NORMAL = 0x2
TBPFLAG_ERROR = 0x4
TBPFLAG_PAUSED = 0x8

_STATES = {
    "idle": TBPFLAG_NOPROGRESS,
    "indeterminate": TBPFLAG_INDETERMINATE,
    "normal": TBPFLAG_NORMAL,
    "error": TBPFLAG_ERROR,
    "paused": TBPFLAG_PAUSED,
}

_RPC_E_CHANGED_MODE = -2147417850  # 0x80010106：线程已按其它模式初始化，可继续使用


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort),
                ("Data4", ctypes.c_ubyte * 8)]


def _guid(data1, data2, data3, data4):
    return _GUID(data1, data2, data3, (ctypes.c_ubyte * 8)(*data4))


# {56FDF344-FD6D-11d0-958A-006097C9A090} / {EA1AFB91-9E28-4B86-90E9-9E9F8A5EEA84}
_CLSID_TASKBAR_LIST = _guid(0x56FDF344, 0xFD6D, 0x11D0, (0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90))
_IID_ITASKBAR_LIST3 = _guid(0xEA1AFB91, 0x9E28, 0x4B86, (0x90, 0xE9, 0x9E, 0x9F, 0x8A, 0x5E, 0xEA, 0x84))


class _ComBackend:
    """ITaskbarList3 的最小封装：只用到 SetProgressValue / SetProgressState。"""

    def __init__(self, ptr, vtable) -> None:
        self._ptr = ptr
        self._vtable = vtable  # 保持虚表引用存活
        self._set_value = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.HWND, ctypes.c_ulonglong, ctypes.c_ulonglong)(vtable[9])
        self._set_state = ctypes.WINFUNCTYPE(
            ctypes.c_long, ctypes.c_void_p, wintypes.HWND, ctypes.c_int)(vtable[10])
        self._release = ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])

    def set_value(self, hwnd: int, completed: int, total: int) -> None:
        self._set_value(self._ptr, hwnd, completed, total)

    def set_state(self, hwnd: int, state: int) -> None:
        self._set_state(self._ptr, hwnd, state)

    def release(self) -> None:
        try:
            self._release(self._ptr)
        except Exception:  # noqa: BLE001
            pass


def _create_backend():
    """创建真实 COM 后端；非 Windows 或失败返回 None。测试可替换此函数。"""
    if os.name != "nt":
        return None
    try:
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
        ole32.CoInitializeEx.restype = ctypes.c_long
        ole32.CoCreateInstance.argtypes = [ctypes.POINTER(_GUID), ctypes.c_void_p, wintypes.DWORD,
                                           ctypes.POINTER(_GUID), ctypes.POINTER(ctypes.c_void_p)]
        ole32.CoCreateInstance.restype = ctypes.c_long
        if ole32.CoInitializeEx(None, 2) not in (0, 1, _RPC_E_CHANGED_MODE):  # 2 = APARTMENTTHREADED
            return None
        ptr = ctypes.c_void_p()
        if ole32.CoCreateInstance(ctypes.byref(_CLSID_TASKBAR_LIST), None, 1,
                                  ctypes.byref(_IID_ITASKBAR_LIST3), ctypes.byref(ptr)) != 0 or not ptr:
            return None
        vtable = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        init = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtable[3])  # HrInit
        if init(ptr) != 0:
            return None
        return _ComBackend(ptr, vtable)
    except Exception:  # noqa: BLE001 - 任务栏进度只是锦上添花
        return None


def _root_hwnd(window) -> int:
    """Tk 窗口句柄 → 顶层窗口句柄；任务栏进度需要真实 HWND。"""
    hwnd = int(window.winfo_id())
    try:
        root = ctypes.windll.user32.GetAncestor(wintypes.HWND(hwnd), 2)  # GA_ROOT
        return int(root or hwnd)
    except Exception:  # noqa: BLE001
        return hwnd


class TaskbarProgress:
    """绑定一个 Tk 窗口的任务栏进度；所有方法永不抛异常。"""

    def __init__(self, window) -> None:
        self.window = window
        self._hwnd = 0
        self._backend = None
        self._failed = False
        self._last = None

    def _ensure(self) -> None:
        if self._backend is not None or self._failed:
            return
        try:
            self._hwnd = _root_hwnd(self.window)
            self._backend = _create_backend()
        except Exception:  # noqa: BLE001
            self._backend = None
        if self._backend is None:
            self._failed = True

    def set(self, completed: int, total: int, state: str = "normal") -> None:
        self._ensure()
        if self._backend is None:
            return
        try:
            key = (int(completed), int(total), state)
            if key == self._last:
                return
            self._last = key
            flag = _STATES.get(state, TBPFLAG_NORMAL)
            if state == "idle" or total <= 0:
                self._backend.set_state(self._hwnd, flag)
                return
            self._backend.set_state(self._hwnd, flag)
            self._backend.set_value(self._hwnd, max(0, int(completed)), max(1, int(total)))
        except Exception:  # noqa: BLE001 - 失败后不再尝试，避免反复报错
            self._backend = None
            self._failed = True

    def clear(self) -> None:
        self._last = None
        self.set(0, 0, "idle")

    def close(self) -> None:
        backend, self._backend = self._backend, None
        self._failed = True
        if backend is not None:
            try:
                backend.release()
            except Exception:  # noqa: BLE001
                pass
