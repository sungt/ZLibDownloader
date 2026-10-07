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
