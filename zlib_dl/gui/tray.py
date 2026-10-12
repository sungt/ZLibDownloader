# -*- coding: utf-8 -*-
"""系统托盘：最小化/关闭收进托盘，托盘气泡提示（纯 ctypes Shell_NotifyIcon，不引入新依赖）。

- 托盘图标：单击或双击恢复主窗口；右键菜单由 Tk 主线程显示（见 app.py）；
- 气泡通知：新书提醒、下载完成等提示浮出在托盘处；
- Explorer 重启（TaskbarCreated）后自动重新添加图标；
- 非 Windows 或系统接口失败时静默降级为空操作，绝不抛异常、不阻塞界面。

线程规则：托盘消息循环在自己的后台线程里，窗口与图标都由该线程创建和管理；
事件（show / menu / balloon_click）与命令（notify / tooltip / quit）通过线程安全队列
与 Tk 主线程交换。测试通过 TrayIcon(backend_factory=...) 注入假后端检查行为。
"""
from __future__ import annotations

import ctypes
import os
import queue
import threading
from ctypes import wintypes
from typing import Any, Callable, List, Optional, Tuple

from ..config import APP_NAME
from ..logs import log
from . import icon_file

# —— Shell_NotifyIcon 常量 ——
NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
NIIF_INFO, NIIF_NOSOUND = 0x1, 0x10
IMAGE_ICON = 1
LR_LOADFROMFILE, LR_DEFAULTSIZE = 0x10, 0x40
IDI_APPLICATION = 32512
WM_APP = 0x8000
WM_DESTROY = 0x0002
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_CONTEXTMENU = 0x007B
NIN_SELECT = 0x0400
NIN_KEYSELECT = 0x0401
NIN_BALLOONUSERCLICK = 0x0405
PM_REMOVE = 0x0001
QS_ALLINPUT = 0x04FF
MWMO_INPUTAVAILABLE = 0x0004
ERROR_CLASS_ALREADY_EXISTS = 1410

# 托盘 → Tk 主线程的事件
EVENT_SHOW = "show"
EVENT_MENU = "menu"
EVENT_BALLOON_CLICK = "balloon_click"


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8)]


class NOTIFYICONDATAW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT), ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128), ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256), ("uTimeout", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", _GUID), ("hBalloonIcon", wintypes.HICON)]


# Windows 专用函数指针类型；非 Windows 下退化为 CFUNCTYPE，保证模块可以被导入
_WINFUNCTYPE = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
_WNDPROC = _WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]


def _is_windows() -> bool:
    return os.name == "nt"


def _create_backend(tray: "TrayIcon"):
    """创建真实托盘后端；非 Windows 返回 None。测试可替换此函数或用 backend_factory 注入。"""
    if not _is_windows():
        return None
    return _Win32Tray(tray)


def newbook_notice(count: int, titles, *, max_titles: int = 3) -> Tuple[str, str]:
    """新书气泡的 (标题, 内容)：最多列出前几本书名。"""
    try:
        count = max(0, int(count))
    except (TypeError, ValueError):
        count = 0
    names: List[str] = []
    for item in titles or ():
        name = str(item or "").strip()
        if name:
            names.append(name)
        if len(names) >= max_titles:
            break
    heading = "最近收录：发现 %d 本新书" % count
    if not names:
        body = "打开“最近收录”查看详情。"
    else:
        body = "、".join(names)
        if count > len(names):
            body += " 等"
    return heading, body[:255]


def play_notice_sound() -> bool:
    """播放系统提示音；返回是否成功（非 Windows 失败，由调用方决定回退）。"""
    if not _is_windows():
        return False
    try:
        import winsound
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
        return True
    except Exception:  # noqa: BLE001 - 没有声音不能影响提示
        return False


class _Win32Tray:
    """在后台线程里创建隐藏窗口、添加图标并处理托盘消息。"""

    CALLBACK_MESSAGE = WM_APP + 1
    WAKE_MESSAGE = WM_APP + 2

    def __init__(self, tray: "TrayIcon") -> None:
        self.tray = tray
        self.hwnd = 0
        self.hicon = 0
        self.nid: Optional[NOTIFYICONDATAW] = None
        self._quitting = False
        self._taskbar_created = 0
        self._class_name = "ZLibraryTray_%d_%d" % (os.getpid(), id(self))
        self._wndproc = _WNDPROC(self._on_message)   # 必须持有引用，否则回调被回收
        self._user32 = ctypes.WinDLL("user32", use_last_error=True)
        self._shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._prepare_prototypes()

    def _prepare_prototypes(self) -> None:
        user, shell, kernel = self._user32, self._shell32, self._kernel32
        user.DefWindowProcW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user.DefWindowProcW.restype = ctypes.c_ssize_t
        user.RegisterClassW.argtypes = (ctypes.POINTER(WNDCLASSW),)
        user.RegisterClassW.restype = wintypes.ATOM
        user.CreateWindowExW.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                         ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                         wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p)
        user.CreateWindowExW.restype = wintypes.HWND
        user.DestroyWindow.argtypes = (wintypes.HWND,)
        user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        user.PostQuitMessage.argtypes = (ctypes.c_int,)
        user.RegisterWindowMessageW.argtypes = (wintypes.LPCWSTR,)
        user.RegisterWindowMessageW.restype = wintypes.UINT
        user.LoadImageW.argtypes = (wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                                    ctypes.c_int, ctypes.c_int, wintypes.UINT)
        user.LoadImageW.restype = wintypes.HANDLE
        user.LoadIconW.argtypes = (wintypes.HINSTANCE, ctypes.c_void_p)
        user.LoadIconW.restype = wintypes.HICON
        kernel.GetModuleHandleW.argtypes = (wintypes.LPCWSTR,)
        kernel.GetModuleHandleW.restype = wintypes.HMODULE
        shell.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
        shell.Shell_NotifyIconW.restype = wintypes.BOOL

    # —— 托盘线程主流程 ——

    def run(self) -> None:
        try:
            if not self._create_window():
                return
            self._load_icon()
            if not self._add_icon():
                return
            self.tray.available = True
            self.tray._ready.set()
            self._drain_commands()   # 启动前排队的气泡/提示
            self._message_loop()
        finally:
            self._remove_icon()
            if self.hwnd:
                try:
                    self._user32.DestroyWindow(self.hwnd)
                except Exception:  # noqa: BLE001
                    pass
                self.hwnd = 0
            self.tray.available = False
            self.tray._ready.set()

    def _create_window(self) -> bool:
        instance = self._kernel32.GetModuleHandleW(None)
        window_class = WNDCLASSW()
        window_class.lpfnWndProc = self._wndproc
        window_class.hInstance = instance
        window_class.lpszClassName = self._class_name
        if not self._user32.RegisterClassW(ctypes.byref(window_class)):
            if ctypes.get_last_error() != ERROR_CLASS_ALREADY_EXISTS:
                log.debug("托盘窗口类注册失败：%s", ctypes.WinError())
                return False
        self.hwnd = self._user32.CreateWindowExW(0, self._class_name, self._class_name, 0, 0, 0, 0, 0,
                                                 None, None, instance, None)
        if not self.hwnd:
            log.debug("托盘隐藏窗口创建失败：%s", ctypes.WinError())
            return False
        self._taskbar_created = self._user32.RegisterWindowMessageW("TaskbarCreated")
        self.tray._hwnd = self.hwnd
        self.tray._wake = lambda: self._user32.PostMessageW(self.hwnd, self.WAKE_MESSAGE, 0, 0)
        return True

    def _load_icon(self) -> None:
        path = self.tray.icon_path
        if path and os.path.exists(path):
            self.hicon = self._user32.LoadImageW(None, path, IMAGE_ICON, 0, 0,
                                                 LR_LOADFROMFILE | LR_DEFAULTSIZE) or 0
        if not self.hicon:
            self.hicon = self._user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0

    def _message_loop(self) -> None:
        msg = wintypes.MSG()
        user = self._user32
        while not self._quitting:
            if user.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                if msg.message == 0x0012:   # WM_QUIT
                    break
                user.TranslateMessage(ctypes.byref(msg))
                user.DispatchMessageW(ctypes.byref(msg))
                continue
            self._drain_commands()
            # 没有消息时短暂等待；命令队列由 _send 唤醒，这里的超时只是兜底
            user.MsgWaitForMultipleObjectsEx(0, None, 200, QS_ALLINPUT, MWMO_INPUTAVAILABLE)

    def _drain_commands(self) -> None:
        while True:
            try:
                command = self.tray._commands.get_nowait()
            except queue.Empty:
                return
            try:
                if command[0] == "notify":
                    self._balloon(command[1], command[2], command[3], command[4])
                elif command[0] == "tooltip":
                    self._set_tooltip(command[1])
                elif command[0] == "quit":
                    self._quitting = True
            except Exception as exc:  # noqa: BLE001 - 单条命令失败不能拖垮托盘线程
                log.debug("托盘命令执行失败：%s", exc)

    # —— 图标与气泡 ——

    def _add_icon(self) -> bool:
        data = self._new_data(NIF_MESSAGE | NIF_ICON | NIF_TIP)
        data.uCallbackMessage = self.CALLBACK_MESSAGE
        if not self._shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(data)):
            log.debug("托盘图标添加失败：%s", ctypes.WinError())
            return False
        self.nid = data
        return True

    def _remove_icon(self) -> None:
        data, self.nid = self.nid, None
        if data is not None:
            try:
                self._shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(data))
            except Exception:  # noqa: BLE001
                pass

    def _new_data(self, flags: int = 0) -> NOTIFYICONDATAW:
        data = NOTIFYICONDATAW()
        data.cbSize = ctypes.sizeof(data)
        data.hWnd = self.hwnd
        data.uID = 1
        data.uFlags = flags
        data.hIcon = self.hicon
        data.szTip = self.tray.tooltip
        return data

    def _balloon(self, title: str, text: str, timeout: int, sound: bool) -> None:
        data = self._new_data(NIF_ICON | NIF_TIP | NIF_INFO)
        data.szInfoTitle = str(title)[:63]
        data.szInfo = str(text)[:255]
        data.uTimeout = max(1000, min(60000, int(timeout or 10000)))
        data.dwInfoFlags = NIIF_INFO if sound else (NIIF_INFO | NIIF_NOSOUND)
        self._shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(data))

    def _set_tooltip(self, text: str) -> None:
        self.tray.tooltip = str(text)[:127]
        if self.nid is None:
            return
        self.nid.szTip = self.tray.tooltip
        self.nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        self._shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(self.nid))

    # —— 窗口消息 ——

    def _on_message(self, hwnd, message, wparam, lparam):
        try:
            if message == self.CALLBACK_MESSAGE:
                event = int(lparam) & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK, NIN_SELECT, NIN_KEYSELECT):
                    self.tray.events.put(EVENT_SHOW)
                elif event in (WM_RBUTTONUP, WM_CONTEXTMENU):
                    self.tray.events.put(EVENT_MENU)
                elif event == NIN_BALLOONUSERCLICK:
                    self.tray.events.put(EVENT_BALLOON_CLICK)
                return 0
            if message == self.WAKE_MESSAGE:
                return 0
            if message == WM_DESTROY:
                self._user32.PostQuitMessage(0)
                return 0
            if self._taskbar_created and message == self._taskbar_created:
                self._remove_icon()
                self._add_icon()   # Explorer 重启后重新挂上图标
                return 0
            return self._user32.DefWindowProcW(hwnd, message, wparam, lparam)
        except Exception as exc:  # noqa: BLE001 - ctypes 回调里绝不能抛异常
            log.debug("托盘消息处理失败：%s", exc)
            return 0


class TrayIcon:
    """托盘图标：start() 后由后台线程维护；事件放在 self.events 里由 Tk 主线程轮询。"""

    def __init__(self, *, icon_path: str = "", tooltip: str = "",
                 backend_factory: Optional[Callable[["TrayIcon"], Any]] = None) -> None:
        self.events: "queue.Queue[str]" = queue.Queue()
        self._commands: "queue.Queue[tuple]" = queue.Queue()
        self.icon_path = icon_path or icon_file("zlib_icon.ico")
        self.tooltip = (tooltip or APP_NAME)[:127]
        self.available = False
        self._ready = threading.Event()
        self._backend_factory = backend_factory or _create_backend
        self._thread: Optional[threading.Thread] = None
        self._stopped = False
        self._hwnd = 0
        self._wake: Optional[Callable[[], None]] = None

    def start(self) -> bool:
        """启动托盘线程并等待图标挂上；失败/非 Windows 返回 False。"""
        if self._thread is not None or self._stopped or not _is_windows():
            return False
        self._thread = threading.Thread(target=self._thread_main, name="zlib-tray", daemon=True)
        self._thread.start()
        self._ready.wait(3.0)
        return self.available

    def _thread_main(self) -> None:
        try:
            backend = self._backend_factory(self)
        except Exception as exc:  # noqa: BLE001
            log.debug("托盘后端创建失败：%s", exc)
            self._ready.set()
            return
        try:
            if backend is not None:
                backend.run()
        except Exception as exc:  # noqa: BLE001
            log.debug("托盘线程退出：%s", exc)
        finally:
            self.available = False
            self._hwnd = 0
            self._wake = None
            self._ready.set()

    def poll(self) -> List[str]:
        """取出托盘事件（show / menu / balloon_click）；由 Tk 主线程调用。"""
        items: List[str] = []
        while True:
            try:
                items.append(self.events.get_nowait())
            except queue.Empty:
                return items

    def notify(self, title: str, text: str, *, timeout: int = 10000, sound: bool = False) -> None:
        """在托盘处弹气泡；不阻塞，失败静默。"""
        self._send(("notify", str(title), str(text), int(timeout), bool(sound)))

    def set_tooltip(self, text: str) -> None:
        text = str(text)[:127]
        if text == self.tooltip:
            return
        self.tooltip = text
        self._send(("tooltip", text))

    def stop(self) -> None:
        """移除图标并结束托盘线程；重复调用安全。"""
        if self._stopped:
            return
        self._stopped = True
        self._send(("quit",))
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self.available = False

    def _send(self, command: tuple) -> None:
        self._commands.put(command)
        wake = self._wake
        if wake is not None:
            try:
                wake()
            except Exception:  # noqa: BLE001 - 唤醒失败由消息循环超时兜底
                pass
