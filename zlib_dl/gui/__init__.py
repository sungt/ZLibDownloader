# -*- coding: utf-8 -*-
"""Tkinter 界面包。内核（本包之外）不 import tkinter。"""

from __future__ import annotations

import os
import sys


def icon_file(name: str) -> str:
    """程序图标文件：打包后位于运行目录（_internal），源码运行时位于项目根目录。

    ZLibrary 使用自己的 zlib_icon.*；与微信读书版共用的 app_icon.* 不再改动，找不到新图标时才退回。
    """
    base = getattr(sys, "_MEIPASS", "") or os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    for candidate in (name, name.replace("zlib_icon", "app_icon")):
        path = os.path.join(base, candidate)
        if os.path.exists(path):
            return path
    return ""


def apply_window_icon(window) -> None:
    """窗口图标：Windows 上按 DPI 原生加载 .ico 的精确尺寸（对话框沿用 iconbitmap 默认图标）；其它系统用高清 .png。"""
    ico = icon_file("zlib_icon.ico")
    if ico and os.name == "nt":
        try:
            window.iconbitmap(default=ico)   # default：之后新开的对话框也用这个图标
        except Exception:
            pass
    if ico and os.name == "nt":
        # Tk 只提供 16/32 两档图标，任务栏缩放后发糊：改用系统按当前 DPI 精确尺寸加载
        from .winicon import install
        if install(window, ico):
            return
    png = icon_file("zlib_icon.png")
    if png:
        try:
            import tkinter as tk
            from PIL import Image, ImageTk
            images = []
            with Image.open(png) as source:
                for size in (256, 64, 48, 32, 16):
                    images.append(ImageTk.PhotoImage(source.resize((size, size), Image.Resampling.LANCZOS), master=window))
            window.iconphoto(True, *images)
            window._zlib_icon_images = images   # 持有引用，避免被回收
        except Exception:
            pass


def launch_gui(paths=None, *, context=None) -> int:
    """启动桌面界面。返回进程退出码。"""
    import tkinter as tk
    from tkinter import messagebox

    from ..context import AppContext
    from ..storage import AppPaths
    from ..instance import InstanceLock
    from .app import ZLibraryApp

    instance = InstanceLock((paths or (context.paths if context else AppPaths())).root)
    try:
        if not instance.acquire():
            return 0
    except OSError as exc:
        print("无法取得数据目录实例锁：%s" % exc, file=sys.stderr)
        return 1
    try:
        if os.name == 'nt':
            try:
                import ctypes
                ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
            except Exception:
                pass
        root = tk.Tk()
    except Exception as exc:  # 没有图形环境
        print("无法启动图形界面：%s" % exc, file=sys.stderr)
        instance.close()
        return 1

    apply_window_icon(root)

    try:
        ctx = context or AppContext(paths=paths)
    except Exception as exc:  # noqa: BLE001
        messagebox.showerror("启动失败", "初始化失败：%s" % exc)
        root.destroy()
        instance.close()
        return 1

    crash_log = _install_crash_logging(ctx)
    try:
        app = ZLibraryApp(root, ctx)
        app.instance_lock = instance
        root.mainloop()
    except Exception as exc:
        messagebox.showerror('启动失败', '界面初始化失败：%s' % exc, parent=root)
        return 1
    finally:
        instance.close()
        try:
            ctx.close()
        except Exception:
            pass
        try:
            root.destroy()
        except tk.TclError:
            pass
        _close_crash_logging(crash_log)
    return 0


def _install_crash_logging(ctx):
    """无控制台（pythonw / 打包 EXE）时也留下崩溃线索：
    - faulthandler：解释器或 Tk 本身崩溃时把各线程调用栈写入 logs/crash.log；
    - threading.excepthook：后台线程未捕获的异常写入常规日志，而不是悄悄消失。
    """
    import faulthandler
    import threading
    from ..logs import log

    handle = None
    try:
        logs_dir = ctx.paths.logs_dir
        os.makedirs(logs_dir, exist_ok=True)
        path = os.path.join(logs_dir, "crash.log")
        if os.path.exists(path) and os.path.getsize(path) > 1024 * 1024:
            os.replace(path, path + ".1")
        handle = open(path, "a", encoding="utf-8")
        faulthandler.enable(file=handle, all_threads=True)
    except Exception as exc:  # noqa: BLE001 - 崩溃记录不可用不能影响启动
        log.debug("崩溃记录未启用：%s", exc)
        handle = None

    previous = threading.excepthook

    def hook(args):
        if args.exc_type is SystemExit:
            return
        log.error("后台线程 %s 未捕获异常：%s", getattr(args.thread, "name", "?"), args.exc_value,
                  exc_info=(args.exc_type, args.exc_value, args.exc_traceback))
        if previous not in (None, threading.__excepthook__):
            previous(args)

    threading.excepthook = hook
    return handle


def _close_crash_logging(handle):
    import faulthandler
    if handle is None:
        return
    try:
        faulthandler.disable()
        handle.close()
    except Exception:
        pass
