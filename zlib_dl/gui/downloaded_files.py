# -*- coding: utf-8 -*-
"""已下载文件明细：列出本地书库里与某本书相关的全部版本与格式。

背景：列表里的“✓ 已下载其他版本”只说明本机有相关文件，却看不到具体是哪几个、放在哪里。
本窗口把同一次上传的各个格式和同书名同作者的其它上传列在一起，双击一行即可在资源管理器定位。
只读，不联网、不改记录。
"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import ttk
from typing import Any, Dict, List, Optional

from ..logs import log
from ..netutil import human_size
from .file_menu import bind_file_clipboard_keys, popup_file_menu
from .widgets import DataTable, action_button

DOWNLOADED_FILE_COLUMNS = [
    ("state", "状态", 84),
    ("version", "版本", 104),
    ("title", "书名", 210),
    ("author", "作者", 110),
    ("extension", "格式", 60),
    ("size", "大小", 80),
    ("downloaded_at", "下载时间", 140),
    ("account", "账号", 100),
    ("path", "文件路径", 340),
]


def version_label(book, record: Dict[str, Any]) -> str:
    """这条记录与当前书目的关系：当前版本 / 同书其它文件 / 其它版本。"""
    same_id = str(record.get("book_id") or "") == str(getattr(book, "id", "") or "")
    same_hash = str(record.get("book_hash") or "") == str(getattr(book, "hash", "") or "")
    if same_id and same_hash:
        return "当前版本"
    if same_id:
        return "同书其它文件"
    return "其它版本"


def show_downloaded_files(host, book, records: Optional[List[Dict[str, Any]]] = None) -> tk.Toplevel:
    """打开“已下载文件明细”窗口；records 省略时按 book_id 与书名/作者查询本地书库。"""
    if records is None:
        records = host.ctx.db.downloads_for_book(book.id, book.title, book.author)
    records = list(records)
    available = sum(1 for record in records if os.path.isfile(record.get("file_path") or ""))
    dialog = tk.Toplevel(host.root)
    dialog.title("已下载的文件 - " + (book.title or book.id))
    dialog.transient(host.root)
    dialog.minsize(680, 380)
    if not host._restore_dialog_geometry(dialog, getattr(host.ctx.settings, "downloaded_files_geometry", "")):
        dialog.geometry("980x520")

    header = ttk.Frame(dialog, padding=(14, 12, 14, 4))
    header.pack(fill="x")
    ttk.Label(header, text="《%s》已下载 %d 个文件" % (book.title or book.id, len(records)),
              style="Heading.TLabel", wraplength=900, justify="left").pack(anchor="w")
    summary = tk.StringVar(master=dialog, value=(
        "本地可用 %d 个，文件缺失 %d 个；双击一行打开所在目录并选中文件。" % (available, len(records) - available)
        if records else "没有找到这本书的已下载文件记录。"))
    ttk.Label(header, textvariable=summary, style="Muted.TLabel", wraplength=900,
              justify="left").pack(anchor="w", pady=(4, 0))

    table = DataTable(dialog, columns=DOWNLOADED_FILE_COLUMNS, height=12, show_tree=False)
    table.frame.pack(fill="both", expand=True, padx=14, pady=(6, 0))
    table.configure_layout([key for key, _, _ in DOWNLOADED_FILE_COLUMNS],
                           saved=host.ctx.settings.table_layouts.get("downloaded_files"),
                           on_change=lambda layout: host._save_table_layout("downloaded_files", layout))
    mapping: Dict[str, Dict[str, Any]] = {}
    for index, record in enumerate(records):
        iid = "df-%s" % (record.get("id") or index)
        mapping[iid] = record
        path = record.get("file_path") or ""
        exists = os.path.isfile(path)
        table.add((
            "本地可用" if exists else "文件缺失",
            version_label(book, record),
            record.get("title") or "",
            record.get("author") or "",
            (record.get("extension") or "").upper(),
            human_size(int(record.get("filesize") or 0)),
            record.get("downloaded_at") or "",
            record.get("account_name") or record.get("account_id") or "",
            path,
        ), iid=iid, tags=(("downloaded",) if exists else ("download_missing",)))
    if not records:
        table.set_empty_state("没有找到这本书的已下载文件。\n在列表里重新下载或修复书库路径后，这里会显示明细。",
                              action_text="打开下载目录", icon="folder",
                              command=lambda: host.open_directory(host.ctx.settings.download_dir))

    def selected_record() -> Optional[Dict[str, Any]]:
        selection = table.selected()
        return mapping.get(selection[0]) if selection else None

    def open_file(event=None):
        record = selected_record()
        if record is not None:
            host.open_path(record.get("file_path") or "")

    def reveal(event=None):
        record = selected_record()
        if record is None:
            return
        path = record.get("file_path") or ""
        if not os.path.isfile(path):
            host.toast("文件已被移动或删除：%s" % (path or "（无路径）"), "warning")
            return
        host.reveal_file(path)

    def copy_path():
        record = selected_record()
        if record is None:
            return
        host.root.clipboard_clear()
        host.root.clipboard_append(record.get("file_path") or "")
        host.toast("已复制文件路径", "success")

    table.tree.bind("<Double-1>", reveal)
    menu = tk.Menu(table.tree, tearoff=False)

    def selected_paths() -> List[str]:
        return [mapping[row].get("file_path") or "" for row in table.selected() if row in mapping]

    def show_menu(event=None):
        """右键/Shift+F10：先按右键所指行定选中，再弹出文件操作菜单。"""
        if event is not None:
            iid = table.tree.identify_row(event.y)
            if iid:
                table.tree.focus(iid)
                if iid not in table.tree.selection():
                    table.tree.selection_set(iid)
        return popup_file_menu(host, table.tree, menu, selected_paths(), open_file=open_file,
                               open_folder=reveal, copy_path=copy_path, event=event)

    table.tree.bind("<Button-3>", show_menu)
    table.tree.bind("<Shift-F10>", lambda event: show_menu())
    bind_file_clipboard_keys(host, table.tree, selected_paths)
    controls = ttk.Frame(dialog, padding=(14, 10, 14, 12))
    controls.pack(fill="x")
    action_button(controls, text="打开文件", icon="book", command=open_file).pack(side="left", padx=3)
    action_button(controls, text="打开所在目录并选中文件", icon="folder", command=reveal).pack(side="left", padx=3)
    action_button(controls, text="复制路径", icon="copy", command=copy_path).pack(side="left", padx=3)
    action_button(controls, text="关闭", command=dialog.destroy).pack(side="right")

    # 记忆弹窗尺寸与位置：拖动/缩放时记录，关闭（含随主程序退出）时写回设置
    geometry_state = {"value": ""}

    def remember_geometry(event):
        if event.widget is dialog:
            geometry_state["value"] = dialog.geometry()

    def save_geometry():
        value = geometry_state["value"]
        if value and value != getattr(host.ctx.settings, "downloaded_files_geometry", ""):
            host.ctx.settings.downloaded_files_geometry = value
            try:
                host.ctx.config_manager.save(host.ctx.settings)
            except OSError as exc:
                log.warning("保存“已下载的文件”窗口尺寸失败：%s", exc)

    def close():
        save_geometry()
        dialog.destroy()

    dialog.bind("<Configure>", remember_geometry, add="+")
    dialog.protocol("WM_DELETE_WINDOW", close)
    dialog.bind("<Destroy>", lambda event: save_geometry() if event.widget is dialog else None, add="+")
    dialog.bind("<Escape>", lambda event: close())
    host._downloaded_files_dialog = {"dialog": dialog, "table": table, "records": mapping,
                                     "reveal": reveal, "open": open_file, "copy_path": copy_path,
                                     "menu": menu, "show_menu": show_menu}
    return dialog
