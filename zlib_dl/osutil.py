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


def find_file_named(root: str, name: str, *, max_depth: int = 4, limit: int = 20000) -> str:
    """在 root 下（最多 max_depth 层）找文件名相同的文件（不区分大小写）；找不到返回空串。

    limit 限制检查的条目数，避免把整个磁盘扫一遍。
    """
    if not root or not name or not os.path.isdir(root):
        return ""
    wanted = name.casefold()
    base_depth = os.path.abspath(root).rstrip("\\/").count(os.sep)
    seen = 0
    for folder, dirs, files in os.walk(root):
        depth = os.path.abspath(folder).rstrip("\\/").count(os.sep) - base_depth
        if depth >= max_depth:
            dirs[:] = []
        for file_name in files:
            seen += 1
            if file_name.casefold() == wanted:
                return os.path.join(folder, file_name)
        seen += len(dirs)
        if seen > limit:
            break
    return ""
