# -*- coding: utf-8 -*-
"""与操作系统打交道的小工具。Windows 行为与原先完全一致；其它系统用系统自带的打开命令。"""
from __future__ import annotations

import os
import subprocess
import sys


def open_with_default(path: str) -> None:
    """用系统默认程序打开文件或文件夹；失败时抛出 OSError。"""
    starter = getattr(os, "startfile", None)
    if starter is not None:
        starter(path)
        return
    command = "open" if sys.platform == "darwin" else "xdg-open"
    try:
        subprocess.Popen([command, path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except FileNotFoundError as exc:
        raise OSError("系统没有可用的默认打开程序（%s）" % command) from exc


def open_with_choice(path: str) -> None:
    """弹出系统“打开方式”对话框选择程序（Windows）；其它平台退回默认程序。"""
    starter = getattr(os, "startfile", None)
    if starter is not None:
        try:
            # “openas” 是 Windows Shell 的标准动词：列出可用程序让用户选择。
            starter(path, "openas")
            return
        except OSError:
            # 少数系统不接受 openas：改用 shell32 的标准入口，仍然弹选择程序的对话框。
            rundll32 = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "rundll32.exe")
            subprocess.Popen([rundll32, "shell32.dll,OpenAs_RunDLL", path])
            return
    open_with_default(path)
