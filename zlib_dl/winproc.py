# -*- coding: utf-8 -*-
"""子进程窗口控制：需要「静默运行」的进程不要弹出控制台窗口。

Windows 上 python.exe / 批处理都是控制台程序；父进程没有控制台（pythonw、打包后的 GUI）时，
它们会各自新开一个黑色窗口。凡是程序自己发起的、用户不需要看的子进程，都带上
`no_window_flags()`；用户主动打开外部程序（Sigil、calibre、资源管理器）不要用，保持原样。
"""
from __future__ import annotations

import os
import subprocess


def no_window_flags() -> dict:
    """传给 subprocess.Popen / subprocess.run 的“不弹控制台”参数；非 Windows 返回空字典。"""
    if os.name != "nt":
        return {}
    kwargs = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    try:
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE
        kwargs["startupinfo"] = startupinfo
    except AttributeError:  # 极老的 Python：只用 creationflags
        pass
    return kwargs
