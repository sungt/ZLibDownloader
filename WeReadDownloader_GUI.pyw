# -*- coding: utf-8 -*-
"""Windows 无控制台 GUI 启动器。

v3.6 起只保留一份实际源码（当前主程序 v4.16）：WeReadDownloader_GUI.py。
本文件仅负责调用 GUI，避免 .py/.pyw 两份 6000 行源码长期不同步。
"""
from WeReadDownloader_GUI import launch_gui

if __name__ == "__main__":
    launch_gui()
