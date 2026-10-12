# -*- coding: utf-8 -*-
"""输入框右键菜单：剪切 / 复制 / 粘贴 / 全选。

从 widgets.py 拆出（评审 §5.1）：这块逻辑自成一体，与表格、主题、对话框无关，
拆开后 widgets.py 更聚焦，测试也能直接导入而不用拖进整个界面模块。

背景：Tk 的 <<Paste>> 依赖真实键盘焦点，鼠标右键弹出菜单时焦点还在别处；
这里直接读写控件与剪贴板，所有输入框（含对话框里以后创建的）都能粘贴。
"""
from __future__ import annotations

import tkinter as tk

INPUT_WIDGET_CLASSES = ("TEntry", "Entry", "TSpinbox", "Spinbox", "TCombobox", "Text")


def _input_state(widget) -> str:
    try:
        return str(widget.cget("state") or "normal")
    except tk.TclError:
        return "disabled"


def _input_selection(widget) -> str:
    try:
        if widget.winfo_class() == "Text":
            return widget.get("sel.first", "sel.last")
        return widget.selection_get()
    except tk.TclError:
        return ""


def _input_delete_selection(widget) -> None:
    try:
        widget.delete("sel.first", "sel.last")
    except tk.TclError:
        pass


def input_paste(widget) -> bool:
    """把剪贴板内容插入输入框（有选区时替换）。返回是否插入。"""
    if _input_state(widget) in ("disabled", "readonly"):
        return False
    try:
        text = widget.clipboard_get()
    except tk.TclError:
        return False
    if not text:
        return False
    _input_delete_selection(widget)
    if widget.winfo_class() == "Text":
        widget.insert("insert", text)
        widget.see("insert")
    else:
        widget.insert("insert", text)
        try:
            widget.icursor("end")
        except tk.TclError:
            pass
    return True


def input_copy(widget) -> None:
    text = _input_selection(widget)
    if not text:
        return
    widget.clipboard_clear()
    widget.clipboard_append(text)


def input_cut(widget) -> None:
    if _input_state(widget) in ("disabled", "readonly"):
        return
    input_copy(widget)
    _input_delete_selection(widget)


def input_select_all(widget) -> None:
    if widget.winfo_class() == "Text":
        widget.tag_add("sel", "1.0", "end-1c")
        widget.mark_set("insert", "end-1c")
    else:
        widget.selection_range(0, "end")
        widget.icursor("end")


def build_input_menu(widget) -> tk.Menu:
    """输入框右键菜单；调用方负责弹出。测试可直接调用它再 invoke。"""
    state = _input_state(widget)
    disabled = state == "disabled"
    readonly = state == "readonly"
    has_selection = False if disabled else bool(_input_selection(widget))
    try:
        has_clipboard = bool(widget.clipboard_get())
    except tk.TclError:
        has_clipboard = False
    menu = tk.Menu(widget, tearoff=False)
    menu.add_command(label="剪切", command=lambda: input_cut(widget),
                     state="normal" if has_selection and not readonly else "disabled")
    menu.add_command(label="复制", command=lambda: input_copy(widget),
                     state="normal" if has_selection else "disabled")
    menu.add_command(label="粘贴", command=lambda: input_paste(widget),
                     state="normal" if has_clipboard and not readonly and not disabled else "disabled")
    menu.add_separator()
    menu.add_command(label="全选", command=lambda: input_select_all(widget),
                     state="disabled" if disabled else "normal")
    return menu


def install_input_context_menu(root) -> None:
    """给全程序（含以后弹出的对话框）的输入框加鼠标右键菜单。"""
    def show(event):
        if event.widget.winfo_class() not in INPUT_WIDGET_CLASSES:
            return None
        menu = build_input_menu(event.widget)
        event.widget._input_context_menu = menu   # 弹出期间必须持有引用
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    root.bind_all("<Button-3>", show, add="+")
