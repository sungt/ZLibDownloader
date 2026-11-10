# -*- coding: utf-8 -*-
"""「识别出的书名清单」表格：序号 / 书名 / 作者 / 匹配结果 / 来源照片。

替代原来的纯文本清单作为可视化控件；每行仍属于某张照片，用颜色标签区分来源，
右键可复制书名、打开豆瓣、按书名搜索、编辑或删除该行。

列宽 / 列序逻辑与下方 Z-Library 匹配表（DataTable）对齐：拖动表头分隔线改列宽、
双击分隔线自适应、拖动表头换列序、右键表头打开列菜单，布局按本页持久化。
"""
from __future__ import annotations

import time
import tkinter as tk
from tkinter import messagebox, ttk

from ..logs import log
from ..models import Book
from .theme import PALETTE as P, FONT, on_theme_change


class VisionBookTable:
    COLUMNS = (("no", "序号", 50), ("title", "书名", 230), ("author", "作者", 130),
               ("status", "匹配结果", 96), ("photo", "来源照片", 92))
    LAYOUT_KEY = "vision_books"
    REQUIRED_COLUMNS = ("no", "title")
    MIN_WIDTHS = {"title": 80}
    DEFAULT_MIN_WIDTH = 40
    REORDER_THRESHOLD = 8
    DOUBLE_CLICK_SECONDS = 0.55
    COLUMN_FIT_PADDING = 28

    def __init__(self, parent, app, *, on_edit, on_delete, on_add):
        self.app = app
        self.on_edit = on_edit
        self.on_delete = on_delete
        self.on_add = on_add
        self.frame = ttk.Frame(parent)
        # 用独立的 Treeview 样式：书名清单选中行是「赭石暖色」，下方 Z-Library
        # 匹配结果表沿用全局「黛青冷色」，两个窗口的行选中一眼可分。
        self.tree = ttk.Treeview(self.frame, columns=[c[0] for c in self.COLUMNS],
                                 show="headings", selectmode="extended", height=4,
                                 style="VisionBooks.Treeview")
        self._configure_selection_style()
        for key, label, width in self.COLUMNS:
            self.tree.heading(key, text=label)
            self.tree.column(key, width=width, minwidth=self.MIN_WIDTHS.get(key, self.DEFAULT_MIN_WIDTH),
                             stretch=False,
                             anchor="w" if key in ("title", "author") else "center")
        bar = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview)
        self.hbar = ttk.Scrollbar(self.frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=bar.set, xscrollcommand=self._xscroll)
        self.tree.pack(side="left", fill="both", expand=True)
        bar.pack(side="right", fill="y")
        self.hbar.pack(side="bottom", fill="x")
        self.hbar.pack_forget()

        self.menu = tk.Menu(self.tree, tearoff=False)
        self.columns_menu = None
        self._rows = {}                 # iid -> {"title","author","status","photo","path","index"}
        self._resize = None
        self._reorder = None
        self._separator_click = None
        self._manual_widths = False
        self._default_display = [key for key, _, _ in self.COLUMNS]
        self._column_order = list(self._default_display)
        self._default_widths = {key: width for key, _, width in self.COLUMNS}
        self._layout_callback = None
        self._hover_row = ""

        self.tree.bind("<Button-3>", self._context, add="+")
        self.tree.bind("<Shift-F10>", self._context_keyboard, add="+")
        self.tree.bind("<Double-1>", self._double_click, add="+")
        self.tree.bind("<Control-c>", self._copy_selection, add="+")
        self.tree.bind("<Control-C>", self._copy_selection, add="+")
        self.tree.bind("<Return>", lambda event: self._edit_focused(), add="+")
        # Ctrl/Shift 多选是 Treeview(extended) 默认行为；Ctrl+A / Delete 统一由
        # VisionMixin._bind_vision_table_selection 绑定两张表，避免重复弹确认框。
        # 与 DataTable._bind_rest 相同的三个绑定：拖分隔线改列宽、拖表头换列序。
        self.tree.bind("<ButtonPress-1>", self._resize_begin, add="+")
        self.tree.bind("<B1-Motion>", self._resize_move, add="+")
        self.tree.bind("<ButtonRelease-1>", self._resize_end, add="+")
        self.tree.bind("<ButtonPress-1>", self._reorder_begin, add="+")
        self.tree.bind("<B1-Motion>", self._reorder_move, add="+")
        self.tree.bind("<ButtonRelease-1>", self._reorder_end, add="+")
        self._configure_rows()
        on_theme_change(self._configure_rows)
        self.tree.bind("<Motion>", self._on_motion, add="+")
        self.tree.bind("<Leave>", self._on_leave, add="+")
        self.tree.bind("<Destroy>", self._on_leave, add="+")
        self.configure_layout()

    def _configure_selection_style(self):
        """书名清单：赭石系选中色；匹配表：全局黛青选中色。"""
        try:
            style = ttk.Style(self.tree)
            base = style.lookup("Treeview", "font")
            style.configure("VisionBooks.Treeview", font=base)
            style.map("VisionBooks.Treeview",
                      background=[("selected", P["ochre_soft"])],
                      foreground=[("selected", P["ochre"])])
            # 表头沿用全局样式，只把选中色改掉；深浅主题切换后由 _configure_rows 重配。
            style.configure("VisionBooks.Treeview.Heading",
                            background=style.lookup("Treeview.Heading", "background"),
                            foreground=style.lookup("Treeview.Heading", "foreground"),
                            font=style.lookup("Treeview.Heading", "font"),
                            padding=(10, 7), relief="flat")
        except (tk.TclError, ValueError):
            pass

    def _configure_rows(self):
        self._configure_selection_style()
        try:
            self.tree.tag_configure("odd", background=P["surface_alt"])
            self.tree.tag_configure("hover", background=P["subtle_hover"])
            self.tree.tag_configure("vision_header", foreground=P["muted"],
                                    font=(FONT, 9, "bold"))
        except tk.TclError:
            pass

    def _on_motion(self, event=None):
        """鼠标悬停时临时标出所在行；离开行 / 离开表格立即恢复白色底。"""
        try:
            row = self.tree.identify_row(event.y) if event is not None else ""
        except (tk.TclError, AttributeError):
            return
        if row == self._hover_row:
            return
        self._clear_hover()
        if row and row in self._rows:
            self._hover_row = row
            self.tree.item(row, tags=tuple(self.tree.item(row, "tags")) + ("hover",))

    def _on_leave(self, event=None):
        self._clear_hover()

    def _clear_hover(self):
        row = getattr(self, "_hover_row", "")
        self._hover_row = ""
        if row and self.tree.exists(row):
            try:
                self.tree.item(row, tags=tuple(t for t in self.tree.item(row, "tags")
                                               if t != "hover"))
            except tk.TclError:
                pass

    def grid(self, **kwargs):
        self.frame.grid(**kwargs)

    def winfo_exists(self):
        return self.tree.winfo_exists()

    # —— 列布局（与 DataTable.configure_layout / _save_layout 对齐）——

    def configure_layout(self):
        """读回本页保存的列宽 / 列序；由 app._configure_table_layouts 调用。"""
        settings = getattr(self.app.ctx, "settings", None)
        saved = None
        if settings is not None:
            layouts = getattr(settings, "table_layouts", None) or {}
            raw = layouts.get(self.LAYOUT_KEY) if isinstance(layouts, dict) else None
            saved = raw if isinstance(raw, dict) else None
        raw_columns = (saved or {}).get("columns")
        keys = [key for key, _, _ in self.COLUMNS]
        visible = ([key for key in raw_columns if key in keys]
                   if isinstance(raw_columns, list) else list(self._default_display))
        visible = list(dict.fromkeys(visible))
        for key in self.REQUIRED_COLUMNS:
            if key not in visible:
                visible.insert(0, key)
        self._apply_column_order(visible)
        saved_widths = (saved or {}).get("widths")
        saved_widths = saved_widths if isinstance(saved_widths, dict) else {}
        self._manual_widths = bool((saved or {}).get("manual_widths", bool(saved_widths)))
        for key, _, default in self.COLUMNS:
            minimum = self.MIN_WIDTHS.get(key, self.DEFAULT_MIN_WIDTH)
            try:
                width = int(saved_widths[key]) if self._manual_widths and key in saved_widths else default
                width = max(minimum, min(4096, width))
            except (TypeError, ValueError, OverflowError):
                width = default
            self.tree.column(key, width=width, minwidth=minimum, stretch=False)
        self._layout_callback = self.app._save_table_layout

    def layout(self):
        return {"columns": list(self.tree.cget("displaycolumns")),
                "rev": 1,
                "known": [key for key, _, _ in self.COLUMNS],
                "manual_widths": self._manual_widths,
                "scale": 1.0,
                "widths": {key: int(self.tree.column(key, "width")) for key, _, _ in self.COLUMNS}}

    def _save_layout(self):
        if self._layout_callback:
            try:
                self._layout_callback(self.LAYOUT_KEY, self.layout())
            except (OSError, AttributeError, tk.TclError) as exc:
                log.warning("保存图片找书清单列布局失败：%s", exc)

    def _visible_columns(self):
        visible = self.tree.cget("displaycolumns")
        if visible in (("#all",), "#all") or not visible:
            return [key for key, _, _ in self.COLUMNS]
        keys = set(self.tree["columns"])
        return [key for key in visible if key in keys]

    def _apply_column_order(self, visible):
        self.tree.configure(displaycolumns=visible)
        shown = set(visible)
        pending = iter(visible)
        self._column_order = [next(pending, key) if key in shown else key
                              for key in self._column_order]

    def _xscroll(self, first, last):
        self.hbar.set(first, last)
        try:
            needed = float(first) > 0.0005 or float(last) < 0.9995
        except (TypeError, ValueError):
            needed = True
        shown = bool(self.hbar.winfo_manager())
        if needed != shown:
            if needed:
                self.hbar.pack(side="bottom", fill="x")
            else:
                self.hbar.pack_forget()

    # —— 拖动表头分隔线改列宽（与 DataTable._resize_* 同逻辑）——

    def _resize_begin(self, event):
        if self.tree.identify_region(event.x, event.y) != "separator":
            return None
        column = self.tree.identify_column(event.x)
        if not column or column == "#0":
            return None
        key = self.tree.column(column, "id")
        if key not in self._visible_columns():
            return None
        self._manual_widths = True
        self._resize = (key, event.x, self.tree.column(key, "width"))
        self.tree.configure(cursor="sb_h_double_arrow")
        return "break"

    def _resize_move(self, event):
        if self._resize is None:
            return None
        key, start_x, width = self._resize
        minimum = self.tree.column(key, "minwidth")
        self.tree.column(key, width=max(minimum, min(4096, width + event.x - start_x)),
                         stretch=False)
        return "break"

    def _resize_end(self, event):
        if self._resize is None:
            return None
        key, start_x, _width = self._resize
        self._resize_move(event)
        self._resize = None
        self.tree.configure(cursor="")
        now = time.monotonic()
        previous = self._separator_click
        self._separator_click = (key, now)
        if event.x == start_x and previous and previous[0] == key \
                and now - previous[1] <= self.DOUBLE_CLICK_SECONDS:
            self._fit_column(key)
        self._save_layout()
        return "break"

    def _content_width(self, key):
        from tkinter.font import Font
        font = Font(master=self.tree, font=ttk.Style(self.tree).lookup("Treeview", "font"))
        longest = font.measure(str(self.tree.heading(key, "text") or ""))
        for iid in self.tree.get_children()[:1000]:
            for line in str(self.tree.set(iid, key) or "").splitlines() or [""]:
                longest = max(longest, font.measure(line))
        return max(self.tree.column(key, "minwidth"),
                   min(4096, longest + self.COLUMN_FIT_PADDING))

    def _fit_column(self, key):
        try:
            width = self._content_width(key)
        except tk.TclError:
            return
        self._manual_widths = True
        self.tree.column(key, width=width, stretch=False)
        self._save_layout()

    # —— 拖动表头换列序（与 DataTable._reorder_* 同逻辑）——

    def _reorder_begin(self, event):
        self._reorder = None
        if self.tree.identify_region(event.x, event.y) != "heading":
            return None
        column = self.tree.identify_column(event.x)
        if not column or column == "#0":
            return None
        key = self.tree.column(column, "id")
        if key not in self._visible_columns():
            return None
        self._reorder = {"key": key, "x": event.x, "moved": False}
        return None

    def _reorder_move(self, event):
        drag = self._reorder
        if drag is None:
            return None
        if not drag["moved"]:
            if abs(event.x - drag["x"]) < self.REORDER_THRESHOLD:
                return None
            drag["moved"] = True
            self.tree.configure(cursor="hand2")
        return self._move_column(drag["key"], event.x)

    def _move_column(self, key, x):
        visible = self._visible_columns()
        if key not in visible or len(visible) < 2:
            return "break"
        column = self.tree.identify_column(x)
        if column and column != "#0":
            hover = self.tree.column(column, "id")
            if hover == key or hover not in visible:
                return "break"
            target = visible.index(hover)
        elif x >= self.tree.winfo_width() - 2:
            target = len(visible) - 1
        else:
            return "break"
        source = visible.index(key)
        if source == target:
            return "break"
        visible.insert(target, visible.pop(source))
        self._apply_column_order(visible)
        return "break"

    def _reorder_end(self, event):
        drag = self._reorder
        if drag is None:
            return None
        self._reorder = None
        self.tree.configure(cursor="")
        if not drag["moved"]:
            return None
        self._save_layout()
        return "break"

    def _toggle_column(self, key):
        visible = set(self._visible_columns())
        if key in visible:
            visible.discard(key)
        else:
            visible.add(key)
        visible.update(self.REQUIRED_COLUMNS)
        self._apply_column_order([key for key in self._column_order if key in visible])
        self._save_layout()

    def show_columns_menu(self, event=None):
        """右键表头：列显示 / 顺序 / 宽度（与下方匹配表的列菜单一致）。"""
        menu = self.columns_menu
        if menu is None:
            menu = self.columns_menu = tk.Menu(self.tree, tearoff=False)
        menu.delete(0, "end")
        visible = set(self._visible_columns())
        for key, title, _ in self.COLUMNS:
            variable = tk.BooleanVar(master=self.tree, value=key in visible)
            menu.add_checkbutton(label=title, variable=variable,
                                 state="disabled" if key in self.REQUIRED_COLUMNS else "normal",
                                 command=lambda column=key: self._toggle_column(column))
        menu.add_separator()
        menu.add_command(label="全选列", command=lambda: self._apply_column_order(
            list(self._column_order)) or self._save_layout())
        menu.add_command(label="全不选列（保留必选列）", command=lambda: self._apply_column_order(
            list(self.REQUIRED_COLUMNS)) or self._save_layout())
        order = tk.Menu(menu, tearoff=False)
        titles = {key: title for key, title, _ in self.COLUMNS}
        for index, key in enumerate(self._visible_columns()):
            submenu = tk.Menu(order, tearoff=False)
            submenu.add_command(label="上移", command=lambda k=key: self.move_column(k, -1))
            submenu.add_command(label="下移", command=lambda k=key: self.move_column(k, 1))
            order.add_cascade(label=titles.get(key, key), menu=submenu)
        menu.add_cascade(label="调整列顺序", menu=order)
        menu.add_separator()
        menu.add_command(label="调整列宽…", command=self.adjust_column_widths)
        menu.add_command(label="恢复默认列与列宽", command=self.reset_columns)
        x = getattr(event, "x_root", self.tree.winfo_rootx() + 40)
        y = getattr(event, "y_root", self.tree.winfo_rooty() + 20)
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
        return "break"

    def move_column(self, key, delta):
        visible = self._visible_columns()
        if key not in visible or not delta:
            return
        index = visible.index(key)
        target = max(0, min(len(visible) - 1, index + int(delta)))
        if target == index:
            return
        visible.insert(target, visible.pop(index))
        self._apply_column_order(visible)
        self._save_layout()

    def reset_columns(self):
        self._manual_widths = False
        self._apply_column_order(list(self._default_display))
        for key, width in self._default_widths.items():
            self.tree.column(key, width=width, stretch=False)
        self._save_layout()

    def adjust_column_widths(self):
        dialog = tk.Toplevel(self.tree)
        dialog.title("调整列宽")
        dialog.transient(self.tree.winfo_toplevel())
        dialog.geometry("420x320")
        ttk.Label(dialog, text="单位：像素。也可拖动表头分隔线调整宽度；拖动表头本身可调整列的位置。",
                  wraplength=380, padding=12).pack(fill="x")
        variables = {}
        for row, (key, title, _) in enumerate(self.COLUMNS):
            ttk.Label(dialog, text=title).grid(row=row, column=0, sticky="w", padx=8, pady=4)
            variables[key] = tk.StringVar(master=dialog, value=str(self.tree.column(key, "width")))
            ttk.Spinbox(dialog, from_=self.MIN_WIDTHS.get(key, self.DEFAULT_MIN_WIDTH), to=4096,
                        textvariable=variables[key], width=12).grid(row=row, column=1, padx=8, pady=4)

        def apply():
            try:
                widths = {key: int(value.get()) for key, value in variables.items()}
                if any(not self.MIN_WIDTHS.get(key, self.DEFAULT_MIN_WIDTH) <= width <= 4096
                       for key, width in widths.items()):
                    raise ValueError()
            except ValueError:
                messagebox.showinfo("列宽", "请输入 40–4096 的整数，书名列至少 80 像素。", parent=dialog)
                return
            self._manual_widths = True
            for key, width in widths.items():
                self.tree.column(key, width=width, stretch=False)
            self._save_layout()
            dialog.destroy()

        controls = ttk.Frame(dialog, padding=12)
        controls.pack(fill="x", side="bottom")
        ttk.Button(controls, text="取消", command=dialog.destroy).pack(side="right")
        ttk.Button(controls, text="应用", command=apply).pack(side="right", padx=6)
        dialog.grab_set()

    # —— 数据 ——

    def set_rows(self, rows):
        """rows: [{no,title,author,status,photo,path,index,tag,focus}]，按顺序整表替换。"""
        self._hover_row = ""
        self.tree.delete(*self.tree.get_children())
        self._rows = {}
        for number, row in enumerate(rows, 1):
            iid = "vb-%d" % number
            values = (row.get("no", number), row.get("title", ""), row.get("author", ""),
                      row.get("status", "待匹配"), row.get("photo", ""))
            tag = row.get("tag") or ""
            if row.get("focus") and tag:
                tag = tag + "_focus"
            # 彩色/聚焦标签排最后，避免斑马纹的 odd 背景盖掉它的高亮色。
            tags = ["odd"] if number % 2 == 0 else []
            if tag:
                tags.append(tag)
            self.tree.insert("", "end", iid=iid, values=values, tags=tuple(tags))
            self._rows[iid] = {"title": row.get("title", ""), "author": row.get("author", ""),
                               "status": row.get("status", ""), "photo": row.get("photo", ""),
                               "path": row.get("path", ""), "index": row.get("index", -1)}
        return len(rows)

    def row_info(self, iid):
        return self._rows.get(iid, {})

    def focused(self):
        return self.tree.focus()

    def selected(self):
        return list(self.tree.selection())

    # —— 右键菜单 ——

    def _copy(self, value, label):
        if not value:
            self.app.toast("没有可复制的内容", "warning")
            return
        self.app.root.clipboard_clear()
        self.app.root.clipboard_append(value)
        self.app.toast("已复制%s" % label, "success")

    def _targets(self, iid):
        chosen = [r for r in self.selected() if r in self._rows]
        return chosen or ([iid] if iid in self._rows else [])

    def _titles(self, iid):
        return [self._rows[r]["title"] for r in self._targets(iid) if self._rows[r]["title"]]

    def _authors(self, iid):
        return [self._rows[r]["author"] for r in self._targets(iid) if self._rows[r]["author"]]

    def _copy_selection(self, event=None):
        titles = self._titles(self.focused())
        if titles:
            self._copy("\n".join(titles), "书名")
            return "break"
        return None

    def _context_keyboard(self, event=None):
        return self._context(event, keyboard=True)

    def _context(self, event=None, *, keyboard: bool = False):
        if event is not None and not keyboard and \
                self.tree.identify_region(event.x, event.y) in ("heading", "separator"):
            return self.show_columns_menu(event)
        iid = (self.tree.focus() or "") if keyboard else self.tree.identify_row(
            getattr(event, "y", 0))
        if iid and iid not in self.tree.selection():
            self.tree.selection_set(iid)
        self.tree.focus(iid)
        info = self._rows.get(iid, {})
        title = info.get("title", "")
        menu = self.menu
        menu.delete(0, "end")
        menu.add_command(label="复制书名", command=lambda: self._copy(
            "\n".join(self._titles(iid)), "书名"),
            state="normal" if self._titles(iid) else "disabled")
        menu.add_command(label="复制作者", command=lambda: self._copy(
            "\n".join(self._authors(iid)), "作者"),
            state="normal" if self._authors(iid) else "disabled")
        menu.add_command(label="复制整行", command=lambda: self._copy(
            "\t".join(str(v) for v in self.tree.item(iid, "values")), "整行"),
            state="normal" if info else "disabled")
        menu.add_command(label="复制全部书名清单", command=lambda: self._copy(
            "\n".join(r["title"] for r in self._rows.values() if r["title"]), "书名清单"))
        menu.add_separator()
        menu.add_command(label="打开豆瓣链接", command=lambda: self.app.open_douban_page(
            Book(title=self._rows[iid]["title"], author=self._rows[iid]["author"])),
            state="normal" if title else "disabled")
        menu.add_command(label="按书名搜索", command=lambda: self.app.search_by_book_title(
            Book(title=self._rows[iid]["title"])),
            state="normal" if title else "disabled")
        menu.add_command(label="重新匹配此书名", command=self._rematch_rows,
                         state="normal" if title else "disabled")
        menu.add_separator()
        menu.add_command(label="编辑此行…", command=lambda: self._edit(iid),
                         state="normal" if info else "disabled")
        menu.add_command(label="删除此行", command=lambda: self._delete(iid),
                         state="normal" if info else "disabled")
        menu.add_command(label="添加书名…", command=self.on_add)
        menu.add_separator()
        append = getattr(self.app, "_vision_append_selection_commands", None)
        if append is not None:
            append(menu, books=True)
        else:
            menu.add_separator()
            menu.add_command(label="全选", command=self.select_all)
            menu.add_command(label="取消选择", command=self.clear_selection)
        try:
            x = getattr(event, "x_root", self.tree.winfo_rootx() + 40)
            y = getattr(event, "y_root", self.tree.winfo_rooty() + 40)
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
        return "break"

    def _rematch_rows(self):
        """「重新匹配此书名」：按当前表格里的书名/作者只重查勾选行。"""
        items, seen = [], set()
        from ..title_match import normalize
        rows = [iid for iid in self.selected() if iid in self._rows] or (
            [self.focused()] if self.focused() in self._rows else [])
        for iid in rows:
            info = self._rows[iid]
            title = (info.get("title") or "").strip()
            if not title:
                continue
            key = normalize(title)
            if key in seen:
                continue
            seen.add(key)
            items.append({"title": title, "author": info.get("author", ""),
                          "text": title + (" / " + info["author"] if info.get("author") else ""),
                          "line": 0, "path": info.get("path", "")})
        if not items:
            self.app.toast("请先勾选要重新匹配的书名", "warning")
            return
        self.app.vision_start_match(items=items, force=True)

    def _double_click(self, event=None):
        if event is None:
            return None
        if self.tree.identify_region(event.x, event.y) == "separator":
            return self._fit_column(self.tree.column(self.tree.identify_column(event.x), "id"))
        iid = self.tree.identify_row(event.y)
        if not iid:
            return None
        return self._edit(iid)

    def _edit_focused(self, event=None):
        iid = self.focused()
        if iid:
            return self._edit(iid)
        return None

    def _edit(self, iid):
        if iid not in self._rows:
            return None
        self.on_edit(iid, self._rows[iid])
        return "break"

    def _delete(self, iid):
        if iid not in self._rows:
            iid = ""
        chosen = [r for r in self.selected() if r in self._rows]
        rows = chosen or ([iid] if iid else [])
        if not rows:
            return "break"
        if not messagebox.askyesno(
                "删除书名", "确定删除选中的 %d 条书名及其匹配结果吗？" % len(rows),
                parent=self.app.root):
            return "break"
        self.on_delete(rows)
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

    def select_by_status(self, status, event=None):
        wanted = (status,) if isinstance(status, str) else tuple(status)
        rows = [iid for iid in self.tree.get_children()
                if iid in self._rows and str(self._rows[iid].get("status", "")) in wanted]
        self.tree.selection_set(*rows)
        if rows:
            self.tree.focus(rows[-1])
        return "break"
