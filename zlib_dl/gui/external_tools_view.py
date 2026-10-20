# -*- coding: utf-8 -*-
"""右键“外部工具”子菜单与管理对话框（规则见 zlib_dl/external_tools.py）。"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .. import external_tools
from ..logs import log
from .widgets import action_button


def add_tools_menu(host, menu: tk.Menu, paths) -> None:
    """在右键菜单里加“外部工具 ▸”：每个工具一项，最后是“管理外部工具…”。"""
    local = [path for path in paths if path and os.path.isfile(path)]
    old = getattr(menu, "_zlib_tools_menu", None)
    if old is not None:   # 右键菜单是复用的：旧子菜单先销毁，避免越积越多
        try:
            old.destroy()
        except tk.TclError:
            pass
    submenu = tk.Menu(menu, tearoff=False)
    tools = list(getattr(host.ctx.settings, "external_tools", []) or [])
    for tool in tools:
        usable = [path for path in local if external_tools.accepts(tool, path)]
        label = tool["name"] + ("（%s）" % tool["formats"].upper() if tool.get("formats") else "")
        submenu.add_command(label=label, state="normal" if usable else "disabled",
                            command=lambda t=tool: run(host, t, local))
    if tools:
        submenu.add_separator()
    submenu.add_command(label="管理外部工具…", command=lambda: manage_tools_dialog(host))
    menu.add_cascade(label="外部工具" + ("（%d）" % len(tools) if tools else ""), menu=submenu)
    menu._zlib_tools_menu = submenu   # 保留引用，菜单弹出期间不被回收


def run(host, tool, paths) -> bool:
    ok, message = external_tools.run_tool(tool, paths)
    (log.info if ok else log.warning)("外部工具「%s」：%s", tool.get("name"), message)
    host.toast(message, "success" if ok else "warning")
    return ok


def save_tools(host, tools) -> None:
    host.ctx.settings.external_tools = external_tools.normalize_tools(tools)
    try:
        host.ctx.config_manager.save(host.ctx.settings)
    except OSError as exc:
        log.warning("保存外部工具失败：%s", exc)


def manage_tools_dialog(host):
    previous = getattr(host, "_external_tools_dialog", None)
    if previous is not None and previous.winfo_exists():
        previous.deiconify()
        previous.lift()
        return previous
    dialog = host._external_tools_dialog = tk.Toplevel(host.root)
    dialog.title("外部工具")
    dialog.transient(host.root)
    scale = float(getattr(host, "_ui_scale", 1.0) or 1.0)
    dialog.geometry("%dx%d" % (int(640 * scale), int(400 * scale)))
    dialog.minsize(int(520 * scale), int(320 * scale))
    body = ttk.Frame(dialog, padding=14)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="在书库等列表的右键菜单“外部工具”里使用：把选中的本地文件交给程序或脚本，"
                         "或复制到工作目录。参数里的 {file} 会换成文件路径（另有 {dir} {name} {stem} {ext}）。",
              style="Muted.TLabel", wraplength=int(600 * scale), justify="left").pack(fill="x", pady=(0, 8))
    columns = ("name", "kind", "formats", "path")
    tree = ttk.Treeview(body, columns=columns, show="headings", height=7, selectmode="browse")
    for key, text, width in (("name", "名称", 130), ("kind", "类型", 110), ("formats", "格式", 70), ("path", "程序 / 目录", 300)):
        tree.heading(key, text=text)
        tree.column(key, width=int(width * scale), stretch=key == "path")
    tree.pack(fill="both", expand=True)
    tools = [dict(tool) for tool in getattr(host.ctx.settings, "external_tools", []) or []]

    def refill():
        tree.delete(*tree.get_children())
        for index, tool in enumerate(tools):
            tree.insert("", "end", iid=str(index), values=(tool["name"], external_tools.KINDS[tool["kind"]],
                                                          (tool.get("formats") or "全部").upper(), tool["path"]))

    def selected_index():
        chosen = tree.selection()
        return int(chosen[0]) if chosen else -1

    def edit(index=None, preset=None):
        tool = dict(preset or (tools[index] if index is not None and 0 <= index < len(tools) else
                                external_tools.presets()[-1]))
        result = edit_tool_dialog(dialog, tool, scale)
        if result is None:
            return
        others = [t["name"] for i, t in enumerate(tools) if i != index]
        if result["name"] in others:
            messagebox.showinfo("外部工具", "已有同名工具「%s」，请换个名称" % result["name"], parent=dialog)
            return
        if index is not None and 0 <= index < len(tools):
            tools[index] = result
        else:
            tools.append(result)
        save_tools(host, tools)
        refill()

    def remove():
        index = selected_index()
        if index < 0:
            return
        del tools[index]
        save_tools(host, tools)
        refill()

    def add_menu():
        menu = tk.Menu(dialog, tearoff=False)
        for preset in external_tools.presets():
            menu.add_command(label=preset["name"], command=lambda p=preset: edit(None, p))
        try:
            menu.tk_popup(add_button.winfo_rootx(), add_button.winfo_rooty() + add_button.winfo_height())
        finally:
            menu.grab_release()

    controls = ttk.Frame(body)
    controls.pack(fill="x", pady=(10, 0))
    add_button = action_button(controls, text="添加 ▾", icon="plus", role="primary", command=add_menu)
    add_button.pack(side="left")
    action_button(controls, text="编辑", icon="edit", command=lambda: edit(selected_index())).pack(side="left", padx=6)
    action_button(controls, text="删除", icon="minus", command=remove).pack(side="left")
    action_button(controls, text="关闭", command=dialog.destroy).pack(side="right")
    tree.bind("<Double-1>", lambda event: edit(selected_index()))
    dialog.bind("<Escape>", lambda event: dialog.destroy())
    dialog._zlib_tools = tools
    dialog._zlib_tree = tree
    dialog._zlib_edit = edit
    refill()
    return dialog


def edit_tool_dialog(parent, tool, scale=1.0):
    """编辑单个工具；确定返回规范化后的字典，取消返回 None。"""
    dialog = tk.Toplevel(parent)
    dialog.title("编辑外部工具")
    dialog.transient(parent)
    body = ttk.Frame(dialog, padding=14)
    body.pack(fill="both", expand=True)
    body.columnconfigure(1, weight=1)
    name = tk.StringVar(master=dialog, value=tool.get("name", ""))
    kind = tk.StringVar(master=dialog, value=external_tools.KINDS.get(tool.get("kind"), external_tools.KINDS["program"]))
    path = tk.StringVar(master=dialog, value=tool.get("path", ""))
    args = tk.StringVar(master=dialog, value=tool.get("args", '"{file}"'))
    formats = tk.StringVar(master=dialog, value=tool.get("formats", ""))
    rows = [("名称", ttk.Entry(body, textvariable=name, width=30)),
            ("类型", ttk.Combobox(body, textvariable=kind, values=list(external_tools.KINDS.values()), state="readonly", width=16))]
    for row, (label, widget) in enumerate(rows):
        ttk.Label(body, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=4)
        widget.grid(row=row, column=1, columnspan=2, sticky="ew", pady=4)
    path_label = ttk.Label(body, text="程序")
    path_label.grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
    ttk.Entry(body, textvariable=path, width=40).grid(row=2, column=1, sticky="ew", pady=4)

    def browse():
        if kind.get() == external_tools.KINDS["copy"]:
            chosen = filedialog.askdirectory(parent=dialog, initialdir=path.get() or None)
        else:
            chosen = filedialog.askopenfilename(parent=dialog, filetypes=[("程序或脚本", "*.exe *.bat *.cmd *.py *.ps1"), ("全部文件", "*.*")])
        if chosen:
            path.set(os.path.normpath(chosen))
    action_button(body, text="浏览…", icon="folder", command=browse).grid(row=2, column=2, padx=(6, 0))
    args_label = ttk.Label(body, text="参数")
    args_label.grid(row=3, column=0, sticky="w", padx=(0, 10), pady=4)
    args_entry = ttk.Entry(body, textvariable=args, width=40)
    args_entry.grid(row=3, column=1, columnspan=2, sticky="ew", pady=4)
    ttk.Label(body, text="格式").grid(row=4, column=0, sticky="w", padx=(0, 10), pady=4)
    ttk.Entry(body, textvariable=formats, width=20).grid(row=4, column=1, sticky="w", pady=4)
    ttk.Label(body, text="逗号分隔，如 epub,azw3；留空 = 全部格式", style="Muted.TLabel").grid(
        row=5, column=1, columnspan=2, sticky="w")

    def sync_kind(*_):
        copy = kind.get() == external_tools.KINDS["copy"]
        path_label.configure(text="目录" if copy else "程序")
        args_entry.configure(state="disabled" if copy else "normal")
    kind.trace_add("write", sync_kind)
    sync_kind()
    result = {}

    def ok():
        key = next(k for k, v in external_tools.KINDS.items() if v == kind.get())
        normalized = external_tools.normalize_tool({"name": name.get(), "kind": key, "path": path.get(),
                                                    "args": args.get(), "formats": formats.get()})
        if normalized is None:
            messagebox.showinfo("外部工具", "请填写名称和程序 / 目录", parent=dialog)
            return
        result.update(normalized)
        dialog.destroy()
    controls = ttk.Frame(body)
    controls.grid(row=6, column=0, columnspan=3, sticky="e", pady=(12, 0))
    action_button(controls, text="确定", icon="check", role="primary", command=ok).pack(side="right")
    action_button(controls, text="取消", command=dialog.destroy).pack(side="right", padx=8)
    dialog.bind("<Return>", lambda event: ok())
    dialog.bind("<Escape>", lambda event: dialog.destroy())
    dialog._zlib_vars = (name, kind, path, args, formats)
    dialog._zlib_ok = ok
    hook = getattr(parent, "_zlib_test_edit_hook", None)
    if hook is not None:   # 测试：不进入模态等待，直接填写并确认
        hook(dialog)
    else:
        dialog.grab_set()
        dialog.wait_window()
    return result or None
