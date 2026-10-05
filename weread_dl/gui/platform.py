# -*- coding: utf-8 -*-
"""Windows 平台细节：应用图标、任务栏身份、系统托盘。"""

from __future__ import annotations

import os
import sys

from ..config import HERE


APP_USER_MODEL_ID = "WeReadDownloader.Desktop"
APP_ICON_ICO = "app_icon.ico"
APP_ICON_PNG = "app_icon.png"


def _resource_path(name: str) -> str:
    """返回程序资源路径；兼容源码运行与 PyInstaller --onefile。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(str(base), name)
    return os.path.join(HERE, name)


def _set_windows_app_identity() -> None:
    """为 Windows 任务栏设置稳定 AppUserModelID，避免显示 Python/Tk 默认图标。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _apply_window_icon(root) -> None:
    """强制统一 Tk 主窗口的标题栏、Alt-Tab 与任务栏图标。

    v3.2 修正：Windows/Tk 的 ``winfo_id()`` 有时返回内部 client HWND，
    直接对它发送 WM_SETICON 不会改变真正标题栏图标。这里先用 GA_ROOT
    取得最外层顶级 HWND，再同时设置 WM_SETICON、GCLP_HICON 和
    GCLP_HICONSM。Tk 图标另外从 PNG 字节直接载入，避免中文路径导致
    Tcl/Tk 读取资源失败。
    """
    ico = _resource_path(APP_ICON_ICO)
    png = _resource_path(APP_ICON_PNG)

    # 1) Tk 层：直接从 PNG 字节加载，不依赖文件路径编码。
    try:
        if os.path.isfile(png):
            import base64
            import tkinter as _tk
            with open(png, "rb") as fp:
                encoded = base64.b64encode(fp.read()).decode("ascii")
            photo = _tk.PhotoImage(data=encoded, format="png")
            root.iconphoto(True, photo)
            root._app_icon_photo = photo  # 防止 PhotoImage 被垃圾回收
    except Exception:
        pass

    if os.name != "nt" or not os.path.isfile(ico):
        return

    # 2) Tk 的 Windows ICO 接口仍保留，作为第一层原生回退。
    try:
        root.iconbitmap(default=ico)
    except Exception:
        try:
            root.tk.call("wm", "iconbitmap", root._w, "-default", ico)
        except Exception:
            pass

    def _native_top_hwnd():
        """返回真正拥有标题栏的最外层 HWND，而不是 Tk client HWND。"""
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            child = wintypes.HWND(int(root.winfo_id()))
            GA_ROOT = 2
            top = user32.GetAncestor(child, GA_ROOT)
            return int(top or child.value or 0)
        except Exception:
            return 0

    def _force_native_icon() -> None:
        try:
            import ctypes
            from ctypes import wintypes

            # 窗口尚未映射时 HWND 可能还没完整建立，先刷新一次几何/窗口状态。
            try:
                root.update_idletasks()
            except Exception:
                pass

            hwnd = _native_top_hwnd()
            if not hwnd:
                return

            user32 = ctypes.windll.user32
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            ICON_SMALL = 0
            ICON_BIG = 1
            GCLP_HICON = -14
            GCLP_HICONSM = -34
            SM_CXICON, SM_CYICON = 11, 12
            SM_CXSMICON, SM_CYSMICON = 49, 50

            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                ctypes.c_int, ctypes.c_int, wintypes.UINT
            ]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.SendMessageW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t

            cx_big = int(user32.GetSystemMetrics(SM_CXICON)) or 32
            cy_big = int(user32.GetSystemMetrics(SM_CYICON)) or 32
            cx_small = int(user32.GetSystemMetrics(SM_CXSMICON)) or 16
            cy_small = int(user32.GetSystemMetrics(SM_CYSMICON)) or 16

            # 每个 root 只加载一次 HICON，后续 Map/延时校正复用，避免句柄泄漏。
            hbig = getattr(root, "_native_hicon_big", None)
            hsmall = getattr(root, "_native_hicon_small", None)
            if not hbig:
                hbig = user32.LoadImageW(None, ico, IMAGE_ICON,
                                         cx_big, cy_big, LR_LOADFROMFILE)
                if hbig:
                    root._native_hicon_big = hbig
            if not hsmall:
                hsmall = user32.LoadImageW(None, ico, IMAGE_ICON,
                                           cx_small, cy_small, LR_LOADFROMFILE)
                if hsmall:
                    root._native_hicon_small = hsmall

            if hbig:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, int(hbig))
            if hsmall:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, int(hsmall))

            # Windows 11 某些情况下标题栏会重新取窗口类图标；同步写入类图标。
            ptr_type = ctypes.c_ssize_t
            if ctypes.sizeof(ctypes.c_void_p) == 8:
                set_class = user32.SetClassLongPtrW
            else:
                set_class = user32.SetClassLongW
            set_class.argtypes = [wintypes.HWND, ctypes.c_int, ptr_type]
            set_class.restype = ptr_type
            if hbig:
                set_class(hwnd, GCLP_HICON, int(hbig))
            if hsmall:
                set_class(hwnd, GCLP_HICONSM, int(hsmall))

            # 触发非客户区重绘，让标题栏立即刷新小图标。
            RDW_INVALIDATE = 0x0001
            RDW_FRAME = 0x0400
            RDW_UPDATENOW = 0x0100
            try:
                user32.RedrawWindow(
                    wintypes.HWND(hwnd), None, None,
                    RDW_INVALIDATE | RDW_FRAME | RDW_UPDATENOW)
            except Exception:
                pass

            root._native_icon_hwnd = hwnd
        except Exception:
            pass

    # 3) 标题栏真正创建/映射后再校正。多次执行是为了规避 ttk/Windows
    #    主题初始化重新写回默认图标。
    try:
        root.after_idle(_force_native_icon)
        root.after(80, _force_native_icon)
        root.after(350, _force_native_icon)
        root.after(1200, _force_native_icon)
        if not getattr(root, "_app_icon_map_bound", False):
            root.bind("<Map>", lambda _event: root.after_idle(_force_native_icon), add="+")
            root._app_icon_map_bound = True
    except Exception:
        pass


class _WindowsTrayIcon:
    """零第三方依赖的 Windows 系统托盘图标。

    托盘线程只投递事件到 GUI 队列，不直接操作 Tk；这样避免跨线程 Tk 调用。
    """
    def __init__(self, event_queue, icon_path: str) -> None:
        self.event_queue = event_queue
        self.icon_path = icon_path
        self.thread = None
        self.hwnd = None
        self._ready = __import__("threading").Event()

    def start(self) -> bool:
        if os.name != "nt" or not os.path.isfile(self.icon_path):
            return False
        if self.thread and self.thread.is_alive():
            return True
        self.thread = __import__("threading").Thread(
            target=self._run, name="WeReadTray", daemon=True)
        self.thread.start()
        self._ready.wait(1.5)
        return bool(self.hwnd)

    def notify(self, title: str, text: str) -> None:
        """托盘气泡提示（v4.21）。在托盘线程里执行，这里只投递消息。"""
        if os.name != "nt" or not self.hwnd:
            return
        self._balloon = (str(title)[:60], str(text)[:250])
        try:
            import ctypes
            ctypes.windll.user32.PostMessageW(self.hwnd, 0x0400 + 39, 0, 0)
        except Exception:
            pass

    def stop(self) -> None:
        if os.name != "nt":
            return
        hwnd = self.hwnd
        if hwnd:
            try:
                import ctypes
                ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
        t = self.thread
        if t and t.is_alive() and t is not __import__("threading").current_thread():
            t.join(timeout=1.0)

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32

        # 64 位 Python 必须显式声明这些返回值，否则 HWND/HICON 可能被截断。
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        WM_DESTROY = 0x0002
        WM_CLOSE = 0x0010
        WM_USER = 0x0400
        WM_TRAY = WM_USER + 38
        WM_LBUTTONDBLCLK = 0x0203
        WM_LBUTTONUP = 0x0202
        WM_RBUTTONUP = 0x0205
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        LR_DEFAULTSIZE = 0x0040
        NIM_ADD = 0x00000000
        NIM_DELETE = 0x00000002
        NIF_MESSAGE = 0x00000001
        NIF_ICON = 0x00000002
        NIF_TIP = 0x00000004
        NIF_INFO = 0x00000010
        MF_STRING = 0x00000000
        MF_SEPARATOR = 0x00000800
        TPM_RIGHTBUTTON = 0x0002
        TPM_RETURNCMD = 0x0100
        TPM_NONOTIFY = 0x0080
        ID_SHOW = 1001
        ID_EXIT = 1002

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(
            LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD),
                ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256),
                ("uTimeoutOrVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", GUID),
                ("hBalloonIcon", wintypes.HICON),
            ]

        nid = None
        hicon = None
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = "WeReadDownloaderTrayWindow"

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_USER + 39:
                balloon = getattr(self, "_balloon", None)
                if balloon and nid is not None:
                    try:
                        nid.uFlags = NIF_INFO
                        nid.szInfoTitle = balloon[0]
                        nid.szInfo = balloon[1]
                        nid.dwInfoFlags = 0x00000001          # NIIF_INFO
                        shell32.Shell_NotifyIconW(0x00000001, ctypes.byref(nid))   # NIM_MODIFY
                    except Exception:
                        pass
                return 0
            if msg == WM_TRAY:
                event = int(lparam) & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.event_queue.put(("tray_show", None))
                    return 0
                if event == WM_RBUTTONUP:
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    menu = user32.CreatePopupMenu()
                    if menu:
                        user32.AppendMenuW(menu, MF_STRING, ID_SHOW, "显示主窗口")
                        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                        user32.AppendMenuW(menu, MF_STRING, ID_EXIT, "退出")
                        user32.SetForegroundWindow(hwnd)
                        cmd = user32.TrackPopupMenu(
                            menu,
                            TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                            pt.x, pt.y, 0, hwnd, None)
                        user32.DestroyMenu(menu)
                        if cmd == ID_SHOW:
                            self.event_queue.put(("tray_show", None))
                        elif cmd == ID_EXIT:
                            self.event_queue.put(("tray_exit", None))
                    return 0
            elif msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        wnd_proc_cb = WNDPROC(wnd_proc)  # 必须持有引用直到消息循环结束
        wc = WNDCLASSW()
        wc.lpfnWndProc = wnd_proc_cb
        wc.hInstance = hinstance
        wc.lpszClassName = class_name

        try:
            user32.RegisterClassW(ctypes.byref(wc))
            hwnd = user32.CreateWindowExW(
                0, class_name, "WeReadDownloaderTray", 0,
                0, 0, 0, 0, None, None, hinstance, None)
            if not hwnd:
                return
            self.hwnd = hwnd

            hicon = user32.LoadImageW(
                None, self.icon_path, IMAGE_ICON, 0, 0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if not hicon:
                return

            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAY
            nid.hIcon = hicon
            nid.szTip = "微信读书 EPUB 下载器"
            if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                return

            self._ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if nid is not None:
                try:
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                except Exception:
                    pass
            if hicon:
                try:
                    user32.DestroyIcon(hicon)
                except Exception:
                    pass
            self.hwnd = None
            self._ready.set()


# ══════════════════════════════════════════════════════════════════════
# v4.19.1：窗口尺寸适配屏幕（1366×768 笔记本也能看到底部的按钮）
# ══════════════════════════════════════════════════════════════════════
def screen_work_area(win):
    """返回可用工作区 (x, y, w, h)：Windows 上去掉任务栏；其它系统用整个屏幕并预留标题栏。"""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            rect = wintypes.RECT()
            if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0):  # SPI_GETWORKAREA
                scale = 1.0
                try:
                    # 工作区是物理像素；Tk 坐标在 DPI 感知后也是物理像素
                    scale = 1.0
                except Exception:
                    pass
                w, h = int((rect.right - rect.left) * scale), int((rect.bottom - rect.top) * scale)
                if w > 200 and h > 200:
                    return rect.left, rect.top, w, h - 32          # 再扣掉窗口标题栏
        except Exception:
            pass
    try:
        return 0, 0, int(win.winfo_screenwidth()), int(win.winfo_screenheight()) - 72
    except Exception:
        return 0, 0, 1366, 696


def fit_geometry(win, geometry: str, default: str = "1180x760") -> str:
    """把 'WxH' 或 'WxH+X+Y' 收进屏幕可用区域；位置超出屏幕时重新居中。返回实际使用的几何字符串。"""
    import re
    m = re.match(r"^(\d+)x(\d+)(?:([+-]-?\d+)([+-]-?\d+))?$", str(geometry or "").strip())
    if not m:
        m = re.match(r"^(\d+)x(\d+)$", default)
    ax, ay, aw, ah = screen_work_area(win)
    w, h = min(int(m.group(1)), aw), min(int(m.group(2)), ah)
    if m.lastindex and m.lastindex >= 4 and m.group(3):
        x, y = int(m.group(3).replace("+-", "-")), int(m.group(4).replace("+-", "-"))
    else:
        x, y = ax + (aw - w) // 2, ay + (ah - h) // 2
    if x < ax or x + w > ax + aw:
        x = ax + max(0, (aw - w) // 2)
    if y < ay or y + h > ay + ah:
        y = ay + max(0, (ah - h) // 2)
    geo = "%dx%d+%d+%d" % (w, h, x, y)
    try:
        win.geometry(geo)
    except Exception:
        pass
    return geo


def fit_minsize(win, width: int, height: int) -> None:
    """最小尺寸不能超过屏幕可用区域，否则窗口根本放不下。"""
    _x, _y, aw, ah = screen_work_area(win)
    try:
        win.minsize(min(width, aw), min(height, ah))
    except Exception:
        pass


def flash_taskbar(root) -> None:
    """窗口不在前台时闪烁任务栏按钮，直到用户切回来（v4.21）。"""
    if os.name != "nt":
        return
    try:
        if root.focus_displayof() is not None:
            return                          # 窗口已在前台，无需提醒
    except Exception:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        class FLASHWINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HWND), ("dwFlags", wintypes.DWORD),
                        ("uCount", wintypes.UINT), ("dwTimeout", wintypes.DWORD)]
        hwnd = ctypes.windll.user32.GetParent(root.winfo_id()) or root.winfo_id()
        info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd, 0x00000003 | 0x0000000C, 0, 0)  # ALL | TIMERNOFG
        ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
    except Exception:
        pass


class Tooltip:
    """鼠标悬停 0.6 秒显示的说明（v4.21）。"""

    def __init__(self, widget, text: str, delay_ms: int = 600) -> None:
        self.widget, self.text, self.delay = widget, text, delay_ms
        self._after = None
        self._tip = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _event=None) -> None:
        self._cancel()
        self._after = self.widget.after(self.delay, self._show)

    def _cancel(self) -> None:
        if self._after:
            try:
                self.widget.after_cancel(self._after)
            except Exception:
                pass
            self._after = None

    def _show(self) -> None:
        import tkinter as tk
        if self._tip is not None or not self.text:
            return
        try:
            x = self.widget.winfo_rootx() + 12
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
            tip = tk.Toplevel(self.widget)
            tip.wm_overrideredirect(True)
            tip.wm_geometry("+%d+%d" % (x, y))
            tk.Label(tip, text=self.text, justify="left", background="#ffffe8", relief="solid",
                     borderwidth=1, wraplength=420, padx=6, pady=4).pack()
            self._tip = tip
        except Exception:
            self._tip = None

    def _hide(self, _event=None) -> None:
        self._cancel()
        if self._tip is not None:
            try:
                self._tip.destroy()
            except Exception:
                pass
            self._tip = None


def tooltip(widget, text: str):
    try:
        return Tooltip(widget, text)
    except Exception:
        return None

