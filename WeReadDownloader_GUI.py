#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""微信读书 EPUB 下载器 — 入口。

无参数（或 --gui）：启动桌面 GUI；带参数：命令行下载，用法见 --help。
实际代码在 weread_dl/ 包内。
"""
import sys

from weread_dl.cli import run_cli
from weread_dl.gui.app import launch_gui

__all__ = ["launch_gui", "run_cli"]

if __name__ == "__main__":
    if len(sys.argv) == 1 or sys.argv[1:] == ["--gui"]:
        launch_gui()
    else:
        raise SystemExit(run_cli(sys.argv[1:]))
