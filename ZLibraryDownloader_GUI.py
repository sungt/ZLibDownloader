#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Z-Library 图书管理与下载工具 — GUI 入口。

只处理用户有权访问和下载的内容；多账户用于统一管理自己的合法账户。
参考 heartleo/zlib 的 EAPI / 域名检测 / 下载重试逻辑（见 docs/ZLIB_ANALYSIS.md）。
"""

from zlib_dl.gui import launch_gui

if __name__ == "__main__":
    raise SystemExit(launch_gui())
