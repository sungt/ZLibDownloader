# -*- coding: utf-8 -*-
"""「AI 提取的书名清单」表格：序号 / 书名 / 作者。

替代书单找书原来右侧的纯文本清单：带编号、可多选，双击或右键编辑，
删除 / 添加都先确认；行底色保持表格自身的 surface，只在选中与悬停时着色。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from .theme import PALETTE as P, FONT, on_theme_change


class BooklistBookTable:
    COLUMNS = (("no", "序号", 56), ("title", "书名", 320), ("author", "作者", 170))
    MIN_WIDTHS = {"title": 120, "author": 60, "no": 40}

    def __init__(self, parent, app, *, on_edit, on_delete, on_add, on_rematch=None):
        self.app = app
        self.on_edit = on_edit
        self.on_delete = on_delete
        self.on_add = on_add
        self.on_rematch = on_rematch
        self.frame = ttk.Frame(parent)
        self.tree = ttk.Treeview(self.frame, columns=[key for key, _, _ in self.COLUMNS],
                                 show="headings", selectmode="extended", height=8,
                                 style="BooklistBooks.Treeview")
        self._configure_style()
        for key, label, width in self.COLUMNS:
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=self.MIN_WIDTHS.get(key, 40),
                             stretch=key in ("title", "author"),
                             anchor="w" if key in ("title", "author") else "center")
        scroll = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self._rows = {}          # iid -> {"no", "title", "author"}
        self._hover = ""
        self.menu = tk.Menu(self.tree, tearoff=False)
        self.tree.bind("<Button-3>", self._context, add="+")
        self.tree.bind("<Shift-F10>", self._context_keyboard, add="+")
        self.tree.bind("<Double-1>", self._double_click, add="+")
        self.tree.bind("<Return>", lambda event: self._edit(self.tree.focus()), add="+")
        self.tree.bind("<Control-a>", self.select_all, add="+")
        self.tree.bind("<Control-A>", self.select_all, add="+")
        self.tree.bind("<Delete>", lambda event: self._delete(), add="+")
        self.tree.bind("<Control-c>", self._copy_selection, add="+")
        self.tree.bind("<Control-C>", self._copy_selection, add="+")
        self.tree.bind("<Motion>", self._on_motion, add="+")
        self.tree.bind("<Leave>", self._on_leave, add="+")
        self.tree.bind("<Destroy>", self._on_leave, add="+")
        on_theme_change(self._configure_rows)

    # —— 样式 ——

    def _configure_style(self):
        try:
            style = ttk.Style(self.tree)
            base = style.lookup("Treeview", "font")
            style.configure("BooklistBooks.Treeview", font=base)
            style.map("BooklistBooks.Treeview",
                      background=[("selected", P["selection"])],
                      foreground=[("selected", P["selection_fg"])])
            style.configure("BooklistBooks.Treeview.Heading",
                            background=style.lookup("Treeview.Heading", "background"),
                            foreground=style.lookup("Treeview.Heading", "foreground"),
                            font=style.lookup("Treeview.Heading", "font"),
                            padding=(10, 7), relief="flat")
        except (tk.TclError, ValueError):
            pass

    def _configure_rows(self):
        self._configure_style()
        try:
            self.tree.tag_configure("odd", background=P["surface_alt"])
            self.tree.tag_configure("hover", background=P["subtle_hover"])
            self.tree.tag_configure("low", foreground=P["muted"])
        except tk.TclError:
            pass

    def _on_motion(self, event=None):
        try:
            row = self.tree.identify_row(event.y) if event is not None else ""
        except (tk.TclError, AttributeError):
            return
        if row == self._hover:
            return
        self._clear_hover()
        if row and row in self._rows:
            self._hover = row
            try:
                self.tree.item(row, tags=tuple(self.tree.item(row, "tags")) + ("hover",))
            except tk.TclError:
                pass

    def _on_leave(self, event=None):
        self._clear_hover()

    def _clear_hover(self):
        row = getattr(self, "_hover", "")
        self._hover = ""
        if row and self.tree.exists(row):
            try:
                self.tree.item(row, tags=tuple(t for t in self.tree.item(row, "tags")
                                               if t != "hover"))
            except tk.TclError:
                pass

    # —— 数据 ——

    def grid(self, **kwargs):
        self.frame.grid(**kwargs)

    def winfo_exists(self):
        return self.tree.winfo_exists()

    def set_rows(self, rows):
        """rows: [{"title", "author", "low"}...]；序号由表格自己从 1 开始编。"""
        self._clear_hover()
        self.tree.delete(*self.tree.get_children())
        self._rows = {}
        for number, row in enumerate(rows, 1):
            iid = "bl-%d" % number
            tags = ["odd"] if number % 2 == 0 else []
            if row.get("low"):
                tags.append("low")
            self.tree.insert("", "end", iid=iid,
                             values=(number, row.get("title", ""), row.get("author", "")),
                             tags=tuple(tags))
            self._rows[iid] = {"no": number, "title": row.get("title", ""),
                               "author": row.get("author", "")}
        return len(rows)

    def rows(self):
        return [self._rows[iid] for iid in self.tree.get_children() if iid in self._rows]

    def row_info(self, iid):
        return self._rows.get(iid, {})

    def selected_rows(self):
        return [iid for iid in self.tree.selection() if iid in self._rows]

    def focused(self):
        return self.tree.focus()

    # —— 菜单与操作 ——

    def _copy(self, value, label):
        if not value:
            self.app.toast("没有可复制的内容", "warning")
            return
        self.app.root.clipboard_clear()
        self.app.root.clipboard_append(value)
        self.app.toast("已复制%s" % label, "success")

    def _targets(self, iid):
        chosen = self.selected_rows()
        return chosen or ([iid] if iid in self._rows else [])

    def _copy_selection(self, event=None):
        titles = [self._rows[iid]["title"] for iid in self._targets(self.focused())]
        if titles:
            self._copy("\n".join(titles), "书名")
            return "break"
        return None

    def _context_keyboard(self, event=None):
        return self._context(None, keyboard=True)

    def _context(self, event=None, *, keyboard: bool = False):
        iid = (self.tree.focus() or "") if keyboard else self.tree.identify_row(
            getattr(event, "y", 0))
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self.tree.focus(iid)
        info = self._rows.get(iid, {})
        targets = self._targets(iid)
        menu = self.menu
        menu.delete(0, "end")
        menu.add_command(label="复制书名", command=lambda: self._copy(
            "\n".join(self._rows[row]["title"] for row in targets), "书名"),
            state="normal" if targets else "disabled")
        menu.add_command(label="复制作者", command=lambda: self._copy(
            "\n".join(self._rows[row]["author"] for row in targets if self._rows[row]["author"]),
            "作者"), state="normal" if targets else "disabled")
        menu.add_command(label="复制整行", command=lambda: self._copy(
            "\t".join(str(value) for value in self.tree.item(iid, "values")), "整行"),
            state="normal" if info else "disabled")
        menu.add_command(label="复制全部书名", command=lambda: self._copy(
            "\n".join(row["title"] for row in self.rows() if row["title"]), "书名清单"))
        menu.add_separator()
        menu.add_command(label="编辑此行…", command=lambda: self._edit(iid),
                         state="normal" if info else "disabled")
        menu.add_command(label="重新匹配选中书名", command=self._rematch,
                         state="normal" if targets and self.on_rematch else "disabled")
        menu.add_separator()
        menu.add_command(label="添加书名…", command=self.on_add)
        menu.add_command(label="删除选中行", command=self._delete,
                         state="normal" if targets else "disabled")
        menu.add_separator()
        menu.add_command(label="全选（Ctrl+A）", command=self.select_all)
        menu.add_command(label="取消选择", command=self.clear_selection)
        try:
            x = getattr(event, "x_root", self.tree.winfo_rootx() + 40) if event else \
                self.tree.winfo_rootx() + 40
            y = getattr(event, "y_root", self.tree.winfo_rooty() + 40) if event else \
                self.tree.winfo_rooty() + 40
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
        return "break"

    def _double_click(self, event=None):
        if event is None:
            return None
        iid = self.tree.identify_row(event.y)
        return self._edit(iid) if iid else None

    def _edit(self, iid):
        if iid not in self._rows:
            return None
        self.on_edit(iid, dict(self._rows[iid]))
        return "break"

    def _delete(self):
        rows = self.selected_rows() or ([self.tree.focus()]
                                        if self.tree.focus() in self._rows else [])
        if not rows:
            self.app.toast("请先选择要删除的行", "warning")
            return "break"
        if not messagebox.askyesno(
                "删除书名", "确定从清单删除选中的 %d 条书名吗？" % len(rows),
                parent=self.app.root):
            return "break"
        self.on_delete(rows)
        return "break"

    def _rematch(self):
        rows = self.selected_rows() or ([self.tree.focus()]
                                        if self.tree.focus() in self._rows else [])
        items = [{"title": self._rows[iid]["title"], "author": self._rows[iid]["author"],
                  "text": self._rows[iid]["title"], "line": 0}
                 for iid in rows if self._rows[iid]["title"]]
        if not items or self.on_rematch is None:
            self.app.toast("请先选择要重新匹配的书名", "warning")
            return "break"
        self.on_rematch(items)
        return "break"

    def select_all(self, event=None):
        rows = [iid for iid in self.tree.get_children() if iid in self._rows]
        self.tree.selection_set(*rows)
        if rows:
            self.tree.focus(rows[-1])
        return "break"

    def clear_selection(self, event=None):
        self.tree.selection_remove(*self.tree.selection())
        return "break"
