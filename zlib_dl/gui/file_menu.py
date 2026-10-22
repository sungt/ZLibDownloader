# -*- coding: utf-8 -*-
"""文件列表弹窗共用的右键菜单：打开文件 / 打开方式 / 打开所在目录 / 复制路径 / 复制或剪切文件 / 发送到 Kindle。

主页面书目列表的菜单在 book_actions.py（条目更多）；这里给“已下载的文件”
“今日完成”这类只管本地文件的弹窗复用同一组操作，并统一一个规则：
本机装了 Amazon Send to Kindle（zlib_dl.kindle）才显示“发送到 Kindle”。
"""
from __future__ import annotations

import tkinter as tk
from typing import Callable, Optional, Sequence


def popup_file_menu(host, tree, menu: tk.Menu, paths: Sequence[str], *, open_file: Callable,
                    open_folder: Callable, open_folder_label: str = "打开所在目录并选中文件",
                    copy_path: Optional[Callable] = None, event=None) -> str:
    """按当前路径重建菜单并弹出；event 为空（Shift+F10）时在焦点行附近弹出。"""
    paths = [str(path or "") for path in paths]
    state = "normal" if any(paths) else "disabled"
    first_path = next((path for path in paths if path), "")
    menu.delete(0, "end")
    menu.add_command(label="打开文件", command=open_file, state=state)
    menu.add_command(label="打开方式…", command=lambda: host.open_with_dialog(first_path), state=state)
    menu.add_command(label=open_folder_label, command=open_folder, state=state)
    if copy_path is not None:
        menu.add_command(label="复制路径", command=copy_path, state=state)
    if hasattr(host, "copy_files_to_clipboard"):
        local = [path for path in paths if path]
        count = "（%d 个）" % len(local) if len(local) > 1 else ""
        menu.add_command(label="复制文件" + count, state=state, accelerator="Ctrl+Shift+C",
                         command=lambda: host.copy_files_to_clipboard(local))
        menu.add_command(label="剪切文件" + count, state=state, accelerator="Ctrl+X",
                         command=lambda: host.copy_files_to_clipboard(local, cut=True))
    entry = host.kindle_menu_entry(paths)
    if entry:
        label, item_state, kindle_paths = entry
        menu.add_command(label=label, state=item_state,
                         command=lambda: host.send_downloaded_to_kindle(kindle_paths))
    if event is not None:
        menu.tk_popup(event.x_root, event.y_root)
    else:
        box = tree.bbox(tree.focus() or "")
        x = tree.winfo_rootx() + (box[0] + 12 if box else 12)
        y = tree.winfo_rooty() + ((box[1] + box[3] + 4) if box else 12)
        menu.tk_popup(x, y)
    return "break"


def bind_file_clipboard_keys(host, tree, selected_paths: Callable) -> None:
    """Ctrl+Shift+C 复制、Ctrl+X 剪切所选行的文件（Ctrl+C 仍是复制表格文字）。"""
    def put(cut):
        host.copy_files_to_clipboard([path for path in selected_paths() if path], cut=cut)
        return "break"
    tree.bind("<Control-Shift-KeyPress-C>", lambda event: put(False))
    tree.bind("<Control-x>", lambda event: put(True))
    tree.bind("<Control-X>", lambda event: put(True))
