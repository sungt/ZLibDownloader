# -*- coding: utf-8 -*-
"""Tkinter 界面包。内核（本包之外）不 import tkinter。"""

from __future__ import annotations

import os
import sys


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

    icon = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                        "app_icon.ico")
    if os.path.exists(icon):
        try:
            root.iconbitmap(icon)
        except Exception:
            pass

    try:
        ctx = context or AppContext(paths=paths)
    except Exception as exc:  # noqa: BLE001
        messagebox.showerror("启动失败", "初始化失败：%s" % exc)
        root.destroy()
        instance.close()
        return 1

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
    return 0
