# -*- coding: utf-8 -*-
"""DataTable：所有列表共用的表格（列布局、排序、空状态、复制等）（从 widgets.py 拆出）。"""

from __future__ import annotations

import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Callable, List, Optional, Sequence, Tuple

from .theme import PALETTE as P, on_theme_change

from .cover_images import cover_placeholder, sort_heading, title_cover
from .styles import CURRENT_TAG, action_button, current_row_font
from .ui_parts import ScrollablePanel

class _Tree(ttk.Treeview):
    """记住“当前点击的行”，其它代码改写该行 tags 时自动保留高亮标记。"""

    _zlib_current = ""

    def item(self, item, option=None, **kw):
        if "tags" in kw and item == self._zlib_current and self._zlib_current:
            tags = kw["tags"]
            tags = (tags,) if isinstance(tags, str) else tuple(tags or ())
            if CURRENT_TAG not in tags:
                kw["tags"] = (CURRENT_TAG,) + tags
        return super().item(item, option, **kw)


class DataTable:
    """带滚动条与斑马纹的 Treeview 封装；#0 列用于封面/图标。"""

    def __init__(self, parent: tk.Misc, columns: Sequence[Tuple[str, str, int]],
                 *, height: int = 12, selectmode: str = "extended",
                 on_double_click: Optional[Callable] = None,
                 on_right_click: Optional[Callable] = None,
                 show_tree: bool = True, tree_width: int = 48) -> None:
        self.frame = ttk.Frame(parent)
        self._tree_width = tree_width
        self.columns = list(columns)
        self._layout_callback = None
        self._sort_callback = None
        self._sort_key = ""
        self._sort_descending = False
        self._sort_titles = {}
        self._default_display = []
        self._default_widths = {}
        self._manual_widths = False
        self._resize = None
        self._separator_click = None
        self._reorder = None
        self._fit_job = None
        self._view_key = None   # 当前显示的是哪一批内容（页码 + 条件）；变了就滚回顶部，见 show_view
        keys = [c[0] for c in self.columns]
        self.tree = _Tree(self.frame, columns=keys, show=("tree headings" if show_tree else "headings"),
                                 selectmode=selectmode, height=height)
        if show_tree:
            self.tree.heading("#0", text="")
            self.tree.column("#0", width=max(64, tree_width), minwidth=min(44, tree_width), stretch=False, anchor="center")
        for key, title, width in self.columns:
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=80 if key == 'title' else 40, stretch=False)
        self._default_display = list(keys)
        self._column_order = list(keys)
        self._required_columns = [key for key in ('checked', 'title') if key in keys]
        self._default_widths = {key: width for key, _, width in self.columns}
        self.vbar = ttk.Scrollbar(self.frame, orient="vertical", command=self.tree.yview)
        self.hbar = ttk.Scrollbar(self.frame, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=self.vbar.set, xscrollcommand=self._xscroll)
        # 行高对齐：表格高度总是整数行，剩下不足一行的空隙留在表格下方（第 2 行占位），
        # 不再出现“最后一行被水平滚动条压住半截”的情况；水平滚动条只在列确实放不下时出现。
        self.tree.grid(row=0, column=0, sticky="new")
        self.vbar.grid(row=0, column=1, sticky="ns")
        self.hbar.grid(row=1, column=0, sticky="ew")
        self.hbar.grid_remove()
        self.frame.rowconfigure(0, weight=0)
        self.frame.rowconfigure(2, weight=1)
        self.frame.columnconfigure(0, weight=1)
        self._snap_job = None
        self.frame.bind("<Configure>", self._schedule_snap, add="+")
        # 页面被 pack/切回来时也会错过 Configure，重新显示时再算一次，避免底部留白。
        self.frame.bind("<Map>", self._schedule_snap, add="+")
        self.frame.bind("<Destroy>", self._cancel_snap, add="+")
        self.apply_theme()
        on_theme_change(self.apply_theme)
        if on_double_click is not None:
            def _double(event, callback=on_double_click):
                # 列宽自适应优先于业务双击：否则业务的 'break' 会吃掉分隔线双击
                if self._autofit_column(event) == 'break':
                    return 'break'
                checks = getattr(self, 'checks', None)
                if checks is not None and checks.consume_double_click(event) == 'break':
                    return 'break'
                return callback(event)
            self.tree.bind("<Double-1>", _double)
        if on_right_click is not None:
            self.tree.bind("<Button-3>", on_right_click)
        self._bind_rest()

    def apply_theme(self):
        """表格行状态色；主题切换时重新设定（含封面占位图）。"""
        self._recolor_placeholders()
        # “当前点击的行”：必须最先配置——同一属性多个标签冲突时，先配置的标签优先（实测 Tk 8.6）。
        # 背景用赭石浅色；选中（勾选）时背景会被选中色覆盖，所以另加粗体，勾选的多行里也能认出点的是哪一行。
        self.tree.tag_configure(CURRENT_TAG, background=P["ochre_soft"], foreground=P["ink"], font=current_row_font(self.tree))
        self.tree.tag_configure("odd", background=P["surface_alt"])
        self.tree.tag_configure("failed", foreground=P["danger"])
        self.tree.tag_configure("completed", foreground=P["success"])
        self.tree.tag_configure("paused", foreground=P["warning"])
        self.tree.tag_configure("cancelled", foreground=P["faint"])
        self.tree.tag_configure("disabled", foreground=P["faint"])
        self.tree.tag_configure("downloaded", foreground=P["success"])
        self.tree.tag_configure("download_missing", foreground=P["warning"])
        self.tree.tag_configure("queued", foreground=P["accent"])
        self.tree.tag_configure("record_pending", foreground=P["warning"])
        self.tree.tag_configure("rule_match", foreground=P["ochre"])   # 符合收录规则（见 newbook_rules_view）
        # 正在下载的任务用黛青粗体，在一长串“等待”“完成”里一眼能找到
        self.tree.tag_configure("downloading", foreground=P["accent"], font=current_row_font(self.tree))

    def _recolor_placeholders(self):
        try:
            cache = getattr(self.tree.winfo_toplevel(), "_zlib_icon_cache", {}) or {}
            olds = {str(photo) for key, photo in cache.items()
                    if isinstance(key, tuple) and key and key[0] == "cover_placeholder"}
            if not olds:
                return
            current = cover_placeholder(self.tree)
            for iid in self.tree.get_children():
                image = self.tree.item(iid, "image")
                if image and str(image[0]) in olds and str(image[0]) != str(current):
                    self.tree.item(iid, image=current)
        except tk.TclError:
            pass

    def _mark_current(self, event=None):
        """把焦点行（最后点击或用方向键移到的行）标为当前行。"""
        tree = self.tree
        try:
            iid = tree.focus()
            previous = tree._zlib_current
            if iid == previous:
                return
            tree._zlib_current = ""
            if previous and tree.exists(previous):
                tree.item(previous, tags=tuple(t for t in tree.item(previous, "tags") if t != CURRENT_TAG))
            if iid and tree.exists(iid):
                tree._zlib_current = iid
                tree.item(iid, tags=tuple(t for t in tree.item(iid, "tags") if t != CURRENT_TAG))
        except tk.TclError:
            pass

    def _bind_rest(self):
        for sequence in ("<ButtonRelease-1>", "<<TreeviewSelect>>", "<KeyRelease-Up>", "<KeyRelease-Down>",
                         "<KeyRelease-Home>", "<KeyRelease-End>", "<KeyRelease-Prior>", "<KeyRelease-Next>"):
            self.tree.bind(sequence, self._mark_current, add="+")
        self.tree.bind('<ButtonPress-1>', self._resize_begin, add='+')
        self.tree.bind('<B1-Motion>', self._resize_move, add='+')
        self.tree.bind('<ButtonRelease-1>', self._resize_end, add='+')
        self.tree.bind('<ButtonPress-1>', self._reorder_begin, add='+')
        self.tree.bind('<B1-Motion>', self._reorder_move, add='+')
        self.tree.bind('<ButtonRelease-1>', self._reorder_end, add='+')
        self.tree.bind('<Configure>', self._schedule_fit_title, add='+')
        self.tree.bind('<Destroy>', self._cancel_fit_title, add='+')
        self.tree.bind('<Control-c>', self.copy_selection, add='+')
        self.tree.bind('<Control-C>', self.copy_selection, add='+')
        from .table_tools import CellTooltip
        self.tooltip = CellTooltip(self.tree)

    def configure_layout(self, default_columns, *, saved=None, on_change=None, column_widths=None):
        keys = [c[0] for c in self.columns]
        self._default_display = [key for key in default_columns if key in keys]
        self._column_order = self._default_display + [key for key in keys if key not in self._default_display]
        self._required_columns = [key for key in ("checked", "title") if key in keys]
        widths = {"title": 240, "author": 116, "publisher": 150, "language": 100,
                  "extension": 76, "size": 80, "status": 82 if "progress" in keys else 126,
                  "checked": 52, "progress": 60, "speed": 76, "error": 132,
                  "time": 146, "account": 100, "year": 50, "douban_rating": 72}
        widths.update(column_widths or {})   # 各列表可单独指定默认列宽
        self._default_widths = {key: widths.get(key, width) for key, _, width in self.columns}
        saved = saved if isinstance(saved, dict) else {}
        raw_columns = saved.get("columns")
        visible = [key for key in raw_columns if isinstance(key, str) and key in keys] if isinstance(raw_columns, list) else self._default_display
        visible = list(dict.fromkeys(visible))
        if isinstance(raw_columns, list):
            visible = self._add_new_default_columns(visible, saved.get("known"), keys)
        for key in self._required_columns:
            if key not in visible:
                visible.insert(0, key)
        if "checked" in visible:
            visible = ["checked"] + [key for key in visible if key != "checked"]
        self._apply_column_order(visible)
        saved_widths = saved.get("widths") if isinstance(saved.get("widths"), dict) else {}
        self._manual_widths = bool(saved.get('manual_widths', bool(saved_widths)))
        self._column_scale = self._scale_factor()
        previous_scale = saved.get('scale', self._column_scale)
        try:
            ratio = self._column_scale / max(.5, float(previous_scale))
        except (TypeError, ValueError):
            ratio = 1.0
        for key, _, _ in self.columns:
            minimum = round((80 if key == 'title' else 40) * self._column_scale)
            try:
                width = int(saved_widths[key] * ratio) if self._manual_widths and key in saved_widths else round(self._default_widths[key] * self._column_scale)
                width = max(minimum, min(4096, width))
            except (TypeError, ValueError, OverflowError):
                width = max(minimum, round(self._default_widths[key] * self._column_scale))
            self.tree.column(key, width=width, minwidth=minimum, stretch=False)
        self.tree.column('#0', width=self._tree_width, minwidth=self._tree_width, stretch=False)
        self._layout_callback = on_change
        self._schedule_fit_title()

    # 保存布局之后才新增的列（v1.3.1 “年份”、v1.3.6 收录页“首次发现”、首页收录页“下载状态”）：
    # 旧布局里没有记录，首次显示一次，之后尊重用户选择
    ADDED_COLUMNS = ("year", "first_seen", "completed_at", "douban_rating", "status", "quality")

    def _add_new_default_columns(self, visible, known, keys):
        if isinstance(known, list):
            known = set(known)
        else:
            known = set(keys) - set(self.ADDED_COLUMNS)
        for key in self._default_display:
            if key in visible or key in known:
                continue
            position = self._default_display.index(key)
            before = [k for k in self._default_display[:position] if k in visible]
            index = visible.index(before[-1]) + 1 if before else len(visible)
            visible.insert(index, key)
        return visible

    def layout(self):
        return {"columns": list(self.tree.cget("displaycolumns")),
                "rev": int(getattr(self, "layout_rev", 1)),
                "known": [key for key, _, _ in self.columns],
                'manual_widths': self._manual_widths,
                'scale': getattr(self, '_column_scale', self._scale_factor()),
                "widths": {key: int(self.tree.column(key, "width")) for key, _, _ in self.columns}}

    def enable_sort(self, callback: Callable[[str], None], *, sortable=None) -> None:
        """点表头触发排序：callback(列名) 由页面负责改查询条件并刷新列表。

        默认除“选择”列外都可排序；列名到标题的映射在这里留一份，用于显示 ↓/↑。
        """
        keys = [key for key, _, _ in self.columns if key != 'checked']
        if sortable is not None:
            allowed = set(sortable)
            keys = [key for key in keys if key in allowed]
        self._sort_callback = callback
        self._sort_titles = {key: title for key, title, _ in self.columns}
        for key in keys:
            self.tree.heading(key, command=lambda column=key: self._heading_sort(column))

    def _heading_sort(self, key: str) -> None:
        if self._sort_callback is not None:
            self._sort_callback(key)

    def set_sort_indicator(self, key: str = "", descending: bool = False) -> None:
        """排序列表头显示 ↓/↑（与搜索页、收录页一致），其余列恢复原标题。"""
        self._sort_key, self._sort_descending = str(key or ""), bool(descending)
        for column_key, title in (self._sort_titles or {}).items():
            text = sort_heading(column_key, title, self._sort_descending) if column_key == self._sort_key else title
            try:
                self.tree.heading(column_key, text=text)
            except tk.TclError:
                pass

    def _save_layout(self):
        if self._layout_callback:
            self._layout_callback(self.layout())

    def _xscroll(self, first, last):
        """水平滚动条自动显隐：所有列都装得下时收起，省出一行给内容。"""
        self.hbar.set(first, last)
        try:
            needed = float(first) > 0.0005 or float(last) < 0.9995
        except (TypeError, ValueError):
            needed = True
        shown = bool(self.hbar.winfo_manager())
        if needed != shown:
            if needed:
                self.hbar.grid()
            else:
                self.hbar.grid_remove()
            self._schedule_snap()

    def _schedule_snap(self, event=None):
        if self._snap_job is None:
            try:
                self._snap_job = self.frame.after_idle(self._snap_rows)
            except tk.TclError:
                self._snap_job = None

    def refresh_layout(self) -> None:
        """容器尺寸变了却没收到 <Configure>（切页、分栏拖动、批量加行）时手动对齐行数。"""
        self._schedule_snap()

    def _cancel_snap(self, event=None) -> None:
        """窗口销毁时取消待执行的对齐，避免 Tcl 报 invalid command name。"""
        if event is not None and getattr(event, "widget", None) is not self.frame:
            return
        if self._snap_job is not None:
            try:
                self.frame.after_cancel(self._snap_job)
            except tk.TclError:
                pass
            self._snap_job = None

    def _row_height(self) -> int:
        style = ttk.Style(self.tree)
        name = str(self.tree.cget("style") or "Treeview")
        for candidate in (name, "Treeview"):
            try:
                value = int(float(style.lookup(candidate, "rowheight") or 0))
            except (TypeError, ValueError, tk.TclError):
                value = 0
            if value > 0:
                return value
        return 20

    def _snap_rows(self):
        """按表格区域的实际高度换算可完整显示的行数，避免末行被截断。"""
        self._snap_job = None
        try:
            available = int(self.frame.winfo_height())
            if available <= 1 or not self.frame.winfo_ismapped():
                return
            if self.hbar.winfo_manager():
                available -= max(int(self.hbar.winfo_height()), int(self.hbar.winfo_reqheight()))
            row = self._row_height()
            current = int(self.tree.cget("height"))
            overhead = max(0, int(self.tree.winfo_reqheight()) - current * row)
            rows = max(1, (available - overhead) // row)
            if rows != current:
                at_bottom = self.tree.yview()[1] >= 0.999 and self.tree.yview()[0] > 0
                self.tree.configure(height=rows)
                if at_bottom:   # 原来停在底部（如队列进入时滚到最新任务）就继续贴底
                    self.tree.update_idletasks()
                    self.tree.yview_moveto(1.0)
        except (tk.TclError, ValueError):
            pass

    def _cancel_fit_title(self, event=None):
        if event is not None and getattr(event, "widget", None) is self.tree:
            self._tree_destroyed = True   # 销毁过程中还可能来 <Configure>：之后不再排定
        if self._fit_job is not None:
            try:
                self.tree.after_cancel(self._fit_job)
            except tk.TclError:
                pass
            self._fit_job = None

    def _schedule_fit_title(self, event=None):
        self._cancel_fit_title()
        if getattr(self, "_tree_destroyed", False):
            return
        scale_changed = abs(self._scale_factor() - getattr(self, '_column_scale', self._scale_factor())) > .01
        if not self._manual_widths or scale_changed:
            self._fit_job = self.tree.after_idle(self._fit_title)

    def _scale_factor(self):
        return max(.5, float(getattr(self.tree._root(), '_zlib_table_scale', 1.0)))

    def _fit_title(self):
        self._fit_job = None
        scale = self._scale_factor()
        previous = getattr(self, '_column_scale', scale)
        if abs(scale - previous) > .01:
            for key, _, _ in self.columns:
                minimum = round((80 if key == 'title' else 40) * scale)
                width = round(self.tree.column(key, 'width') * scale / previous) if self._manual_widths else round(self._default_widths[key] * scale)
                self.tree.column(key, width=max(minimum, width), minwidth=minimum)
            self._column_scale = scale
        if self._manual_widths or not self.tree.winfo_ismapped():
            return
        visible = self.tree.cget('displaycolumns')
        if visible == ('#all',):
            visible = self.tree['columns']
        if not visible:
            return
        # 有“书名”列时由它吸收剩余宽度；没有书名的表（账户、诊断等）由最后一列补满，
        # 不再在表格右侧留下一大块空白表头
        stretch = 'title' if 'title' in visible else visible[-1]
        self._ensure_heading_widths(visible)
        used = sum(self.tree.column(key, 'width') for key in visible if key != stretch)
        if 'tree' in [str(part) for part in self.tree.cget('show')]:
            used += self.tree.column('#0', 'width')
        if stretch == 'title':
            minimum = round(80 * scale)
        else:
            minimum = round(self._default_widths.get(stretch, 40) * scale)
        self.tree.column(stretch, width=max(minimum, self.tree.winfo_width() - used - 4))

    HEADING_PADDING = 22   # 表头左右内边距（Treeview.Heading padding 10）+ 2 像素余量

    def _ensure_heading_widths(self, visible):
        """未手动调过列宽时，每列至少放得下表头文字（以前“年份”“格式”“进度”在窄列里被截成半个字）。"""
        if self._manual_widths:
            return
        try:
            from tkinter.font import Font
            font = Font(master=self.tree, font=ttk.Style(self.tree).lookup('Treeview.Heading', 'font') or 'TkDefaultFont')
        except tk.TclError:
            return
        for key in visible:
            if key == 'title':
                continue
            try:
                text = str(self.tree.heading(key, 'text') or '').rstrip(' ▲▼↑↓')
            except tk.TclError:
                continue
            need = font.measure(text) + self.HEADING_PADDING
            if int(self.tree.column(key, 'width')) < need:
                self.tree.column(key, width=need)

    def _resize_begin(self, event):
        if self.tree.identify_region(event.x, event.y) != 'separator':
            return
        column = self.tree.identify_column(event.x)
        if not column:
            return
        key = '#0' if column == '#0' else self.tree.column(column, 'id')
        self._manual_widths = True
        self._cancel_fit_title()
        self._resize = (key, event.x, self.tree.column(key, 'width'))
        self.tree.configure(cursor='sb_h_double_arrow')
        return 'break'

    def _resize_move(self, event):
        if self._resize is None:
            return
        key, start_x, width = self._resize
        minimum = self.tree.column(key, 'minwidth')
        self.tree.column(key, width=max(minimum, min(4096, width + event.x - start_x)), stretch=False)
        return 'break'

    def _resize_end(self, event):
        if self._resize is None:
            return
        self._resize_move(event)
        key, start_x, start_width = self._resize
        self._resize = None
        self.tree.configure(cursor='')
        # 双击分隔线自适应列宽：Tk 的 <Double> 绑定会把快速第二次按下变成双击事件、
        # 吞掉拖动/排序等 ButtonPress 绑定，所以这里自己按时间与位移判断第二次点击。
        now = time.monotonic()
        previous = self._separator_click
        self._separator_click = (key, now)
        if event.x == start_x and previous and previous[0] == key \
                and now - previous[1] <= self.DOUBLE_CLICK_SECONDS:
            self._fit_column(key)
        self._save_layout()
        return 'break'

    # —— 双击表头分隔线：按表头与内容自适应列宽 ——
    # 只量当前可见的前 1000 行，避免队列里几万条记录时卡住；测宽加内边距，窄列不窄于 minwidth。

    COLUMN_FIT_ROWS = 1000
    COLUMN_FIT_PADDING = 28
    DOUBLE_CLICK_SECONDS = 0.55

    def _content_width(self, key: str) -> int:
        """估算某列需要多宽才放得下表头和内容。"""
        from tkinter.font import Font
        font = Font(master=self.tree, font=ttk.Style(self.tree).lookup('Treeview', 'font'))
        rows = self.tree.get_children()[:self.COLUMN_FIT_ROWS]
        if key == '#0':
            try:
                heading = self.tree.heading('#0', 'text') or ''
            except tk.TclError:
                heading = ''
            texts = [self.tree.item(iid, 'text') or '' for iid in rows]
        else:
            try:
                heading = self.tree.heading(key, 'text') or ''
            except tk.TclError:
                heading = ''
            texts = [self.tree.set(iid, key) or '' for iid in rows]
        longest = font.measure(str(heading))
        for text in texts:
            for line in str(text).splitlines() or ['']:
                longest = max(longest, font.measure(line))
        minimum = self.tree.column(key, 'minwidth')
        return max(minimum, min(4096, longest + self.COLUMN_FIT_PADDING))

    def _fit_column(self, key: str) -> None:
        """把某列宽度调到刚好放下表头和内容（双击分隔线）。"""
        try:
            width = self._content_width(key)
        except tk.TclError:
            return
        self._manual_widths = True
        self._cancel_fit_title()
        self.tree.column(key, width=width, stretch=False)
        self._save_layout()

    def _autofit_column(self, event):
        """双击分隔线时从事件取列；有业务双击的表格由包装器优先调用。"""
        if self.tree.identify_region(event.x, event.y) != 'separator':
            return None
        column = self.tree.identify_column(event.x)
        if not column:
            return None
        key = '#0' if column == '#0' else self.tree.column(column, 'id')
        self._fit_column(key)
        return 'break'

    def copy_selection(self, event=None):
        """Ctrl+C：把选中行按当前可见列复制为制表符文本（可直接粘贴进 Excel）。"""
        rows = self.tree.selection()
        if not rows:
            focused = self.tree.focus()
            rows = (focused,) if focused else ()
        if not rows:
            return 'break'
        visible = self.tree.cget('displaycolumns')
        if visible in (('#all',), '#all') or not visible:
            visible = self.tree['columns']
        lines = []
        for iid in rows:
            if not self.tree.exists(iid):
                continue
            cells = []
            for key in visible:
                try:
                    value = self.tree.set(iid, key)
                except tk.TclError:
                    value = ''
                cells.append(' '.join(str(value).split()))   # 换行/制表符压成空格，保证 TSV 结构
            lines.append('\t'.join(cells))
        if not lines:
            return 'break'
        self.tree.clipboard_clear()
        self.tree.clipboard_append('\n'.join(lines))
        return 'break'

    # —— 拖动表头调整列的位置：所有窗口的列表共用 ——
    # 拖动过程中实时换位（指针压到哪一列就换到哪一列）；没拖动够距离的按下仍算点击，
    # 表头的排序 / 全选照常触发。“选择”列固定在最左，封面图片列（#0）不参与。

    REORDER_THRESHOLD = 8   # 像素：小于它视为点击，不改列序

    def _visible_columns(self):
        """当前显示的列，按显示顺序返回；-displaycolumns 为 #all 时返回全部列。"""
        visible = self.tree.cget('displaycolumns')
        if visible in (('#all',), '#all') or not visible:
            return [key for key, _, _ in self.columns]
        keys = set(self.tree['columns'])
        return [key for key in visible if key in keys]

    def _reorder_begin(self, event):
        self._reorder = None
        if self.tree.identify_region(event.x, event.y) != 'heading':
            return None
        column = self.tree.identify_column(event.x)
        if not column or column == '#0':
            return None
        key = self.tree.column(column, 'id')
        if key not in self._visible_columns():
            return None
        # “选择”列固定最左：不能移动，但也要记录拖动，免得拖它时被当成点击全选
        self._reorder = {'key': key, 'x': event.x, 'moved': False, 'locked': key == 'checked'}
        return None

    def _reorder_move(self, event):
        drag = self._reorder
        if drag is None:
            return None
        if not drag['moved']:
            if abs(event.x - drag['x']) < self.REORDER_THRESHOLD:
                return None
            drag['moved'] = True
            if not drag['locked']:
                self.tree.configure(cursor='hand2')
        if drag['locked']:
            return 'break'      # 锁定的列只记录拖动，不换位
        return self._move_column(drag['key'], event.x)

    def _move_column(self, key, x):
        visible = self._visible_columns()
        if key not in visible or len(visible) < 2:
            return 'break'
        column = self.tree.identify_column(x)
        if column and column != '#0':
            hover = self.tree.column(column, 'id')
            if hover == key or hover not in visible:
                return 'break'
            target = visible.index(hover)
        elif x >= self.tree.winfo_width() - 2:
            target = len(visible) - 1       # 拖到最右侧空白处＝放到最后
        else:
            return 'break'
        if visible[0] == 'checked' and target == 0:
            target = 1                      # “选择”列固定最左
        source = visible.index(key)
        if source == target:
            return 'break'
        visible.insert(target, visible.pop(source))
        self._apply_column_order(visible)
        return 'break'

    def _apply_column_order(self, visible):
        self.tree.configure(displaycolumns=visible)
        # “显示列”菜单与保存都走 _column_order：可见列换成新顺序，隐藏列保持原来的相对位置
        shown = set(visible)
        pending = iter(visible)
        self._column_order = [next(pending, key) if key in shown else key for key in self._column_order]

    def _reorder_end(self, event):
        drag = self._reorder
        if drag is None:
            return None
        self._reorder = None
        self.tree.configure(cursor='')
        if not drag['moved']:
            return None      # 没真拖动：让表头点击照常排序 / 全选
        self._save_layout()
        return 'break'       # 拖动换过列序：这次释放不再触发排序

    def _toggle_column(self, key):
        visible = set(self._visible_columns())
        if key in visible:
            visible.remove(key)
        else:
            visible.add(key)
        visible.update(self._required_columns)
        self.tree.configure(displaycolumns=[column for column in self._column_order if column in visible])
        self._schedule_fit_title()
        self._save_layout()

    def show_all_columns(self):
        """列选择器的“全选列”：把所有列都显示出来。"""
        self.tree.configure(displaycolumns=list(self._column_order))
        self._schedule_fit_title()
        self._save_layout()

    def hide_all_columns(self):
        """列选择器的“全不选列”：只保留“选择/书名”等必选列。"""
        self.tree.configure(displaycolumns=list(self._required_columns))
        self._schedule_fit_title()
        self._save_layout()

    def move_column(self, key, delta):
        """把可见列上移 / 下移一格；“选择”列固定最左，封面 #0 列不在列序里。"""
        visible = self._visible_columns()
        if key not in visible or not delta:
            return
        index = visible.index(key)
        if visible[:1] == ["checked"] and index == 0:
            return
        first = 1 if visible[:1] == ["checked"] else 0
        target = max(first, min(len(visible) - 1, index + int(delta)))
        if target == index:
            return
        visible.insert(target, visible.pop(index))
        self._apply_column_order(visible)
        self._save_layout()

    def reset_columns(self):
        self._manual_widths = False
        self._column_order = self._default_display + [key for key in self._column_order
                                                      if key not in self._default_display]
        self.tree.configure(displaycolumns=self._default_display)
        for key, width in self._default_widths.items():
            self.tree.column(key, width=width)
        self._fit_title()
        self._save_layout()

    def adjust_column_widths(self):
        dialog = tk.Toplevel(self.tree)
        dialog.title('调整列宽')
        dialog.transient(self.tree.winfo_toplevel())
        dialog.geometry('460x480')
        ttk.Label(dialog, text='单位：像素。也可拖动表头分隔线调整宽度；拖动表头本身可调整列的位置。',
                  wraplength=420, padding=12).pack(fill='x')
        panel = ScrollablePanel(dialog)
        panel.pack(fill='both', expand=True)
        variables = {}
        for row, (key, title, _) in enumerate(self.columns):
            ttk.Label(panel.content, text=title).grid(row=row, column=0, sticky='w', padx=8, pady=4)
            variables[key] = tk.StringVar(master=dialog, value=str(self.tree.column(key, 'width')))
            ttk.Spinbox(panel.content, from_=80 if key == 'title' else 40, to=4096,
                        textvariable=variables[key], width=12).grid(row=row, column=1, padx=8, pady=4)
        def apply():
            try:
                widths = {key: int(value.get()) for key, value in variables.items()}
                if any(not (80 if key == 'title' else 40) <= width <= 4096 for key, width in widths.items()):
                    raise ValueError()
            except ValueError:
                messagebox.showinfo('列宽', '请输入 40–4096 的整数，书名列至少 80 像素。', parent=dialog)
                return
            self._manual_widths = True
            self._cancel_fit_title()
            for key, width in widths.items():
                self.tree.column(key, width=width, stretch=False)
            self._save_layout()
            dialog.destroy()
        controls = ttk.Frame(dialog, padding=12)
        controls.pack(fill='x')
        action_button(controls, text='应用列宽', role='primary', command=apply).pack(side='left')
        action_button(controls, text='取消', command=dialog.destroy).pack(side='right')
        self._width_dialog = dialog

    def show_columns_menu(self, event=None):
        if not self._default_display:
            return
        menu = getattr(self, "columns_menu", None)
        if menu is None:
            menu = self.columns_menu = tk.Menu(self.tree, tearoff=False)
        menu.delete(0, "end")
        visible = set(self._visible_columns())
        self._column_vars = {}
        for key, title, _ in self.columns:
            variable = self._column_vars[key] = tk.BooleanVar(master=self.tree, value=key in visible)
            menu.add_checkbutton(label=title, variable=variable,
                                 state="disabled" if key in self._required_columns else "normal",
                                 command=lambda column=key: self._toggle_column(column))
        menu.add_separator()
        menu.add_command(label="全选列", command=self.show_all_columns)
        menu.add_command(label="全不选列（保留必选列）", command=self.hide_all_columns)
        order_menu = self.columns_order_menu = tk.Menu(menu, tearoff=False)
        titles = {key: title for key, title, _ in self.columns}
        for key in self._visible_columns():
            submenu = tk.Menu(order_menu, tearoff=False)
            submenu.add_command(label="上移", command=lambda column=key: self.move_column(column, -1))
            submenu.add_command(label="下移", command=lambda column=key: self.move_column(column, 1))
            order_menu.add_cascade(label=titles.get(key, key), menu=submenu)
        menu.add_cascade(label="调整列顺序", menu=order_menu)
        menu.add_separator()
        menu.add_command(label='调整列宽…', command=self.adjust_column_widths)
        menu.add_command(label="恢复默认列与列宽", command=self.reset_columns)
        x = event.x_root if event else self.tree.winfo_rootx() + max(0, self.tree.winfo_width() - 180)
        y = event.y_root if event else self.tree.winfo_rooty() + 20
        try:
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
        return "break"

    # —— 常用操作 ——

    # —— 空状态：表格没有数据时在中间显示一句说明，可附一个按钮 ——

    def set_empty_state(self, message: str, *, action_text: str = "", command=None, icon: str = "") -> None:
        key = (message, action_text if command else "", icon)
        self._empty_message = message
        self._empty_action = (action_text, command, icon) if action_text and command else None
        old = getattr(self, "_empty_widget", None)
        if old is not None and getattr(self, "_empty_key", None) == key:
            # 文字没变（每次刷新列表都会调用）：沿用同一个提示面板，只换按钮回调
            button = getattr(old, "action_button", None)
            if button is not None and command is not None:
                button.configure(command=command)
        else:
            if old is not None:
                # 以前只把引用置空，旧提示面板仍留在表格上：有数据时也压着一块“还没有任务”
                try:
                    old.destroy()
                except tk.TclError:
                    pass
            self._empty_widget = None
        self._empty_key = key
        if not getattr(self, "_empty_bound", False):   # 只绑一次：每次换提示都追加绑定会越积越多
            self._empty_bound = True
            self.tree.bind("<Map>", lambda event: self._update_empty(), add="+")
        self._update_empty()

    def _build_empty(self):
        panel = ttk.Frame(self.frame, style="Empty.TFrame", padding=(24, 18))
        ttk.Label(panel, text=self._empty_message, style="Empty.TLabel", justify="center",
                  wraplength=420).pack()
        if self._empty_action:
            text, command, icon = self._empty_action
            panel.action_button = action_button(panel, text=text, icon=icon or None, role="accent", command=command)
            panel.action_button.pack(pady=(12, 0))
        return panel

    def _update_empty(self) -> None:
        if getattr(self, "_empty_message", None) is None:
            return
        try:
            empty = not self.tree.get_children()
            if empty:
                if self._empty_widget is None:
                    self._empty_widget = self._build_empty()
                self._empty_widget.place(in_=self.tree, relx=0.5, rely=0.45, anchor="center")
                self._empty_widget.lift()
            elif self._empty_widget is not None:
                self._empty_widget.place_forget()
        except tk.TclError:
            pass

    def scroll_to_top(self) -> None:
        """把列表滚回第一行。"""
        try:
            self.tree.yview_moveto(0.0)
        except tk.TclError:
            pass

    def show_view(self, key) -> bool:
        """列表内容填好后调用：换了一批内容（翻页、跳页、改每页条数、换查询 / 筛选 / 排序）就滚回顶部，
        返回 True；同一页只是刷新（下载完成、评分到达、编辑后重载）则保持原来的位置，返回 False。"""
        changed = key != self._view_key
        self._view_key = key
        if changed:
            self.scroll_to_top()
        return changed

    def clear(self) -> None:
        hidden = [iid for iid in getattr(self, "_detached", ()) if self.tree.exists(iid)]
        self.tree.delete(*self.tree.get_children(), *hidden)
        self._detached = set()
        self.tree._zlib_current = ""
        self._update_empty()
        self._schedule_snap()

    def hide_row(self, iid: str) -> None:
        """暂时收起一行（本页筛选用）：取消选中，clear() 时一并删除，place_row() 放回。"""
        if self.tree.exists(iid):
            self.tree.selection_remove(iid)
            self.tree.detach(iid)
            if not hasattr(self, "_detached"):
                self._detached = set()
            self._detached.add(iid)

    def place_row(self, iid: str, index: int) -> None:
        if self.tree.exists(iid):
            self.tree.move(iid, "", index)
            getattr(self, "_detached", set()).discard(iid)

    def _shows_status(self) -> bool:
        visible = self.tree.cget('displaycolumns')
        if visible in (('#all',), '#all') or not visible:
            visible = self.tree['columns']
        return 'status' in visible

    def title_text(self, text):
        # 有“下载状态”列时书名保持干净，状态只在状态列与行颜色中表示；
        # 没有状态列的表格（如“今日完成”“已下载的文件”弹窗）保留 ✓ / ! / → 前缀，状态仍有文字提示。
        if text[:2] in STATUS_PREFIXES and self._shows_status():
            text = text[2:]
        if not getattr(self.tree.winfo_toplevel(), '_zlib_two_line_rows', False) or '\n' in text:
            return text
        from tkinter.font import Font
        font = Font(master=self.tree, font=ttk.Style(self.tree).lookup('Treeview', 'font'))
        available = max(80, self.tree.column('title', 'width') - 16)
        cut = 0
        for index in range(1, len(text)):
            if font.measure(text[:index + 1]) > available:
                cut = index
                break
        return text[:cut] + '\n' + text[cut:] if cut else text

    def _format_values(self, values):
        values = list(values)
        if self.columns[0][0] == 'checked' and len(values) == len(self.columns) - 1:
            values = ['☐', *values]
        for index, (key, _, _) in enumerate(self.columns):
            if key == 'title' and index < len(values):
                values[index] = self.title_text(str(values[index]))
        return values

    # 旧代码在封面列写“书”“新”占位字；现在换成统一的书脊小图，封面下载后再替换
    PLACEHOLDER_TEXTS = ("书", "新")

    def _title_of(self, values) -> str:
        for index, (key, _, _) in enumerate(self.columns):
            if key == 'title' and index < len(values):
                return str(values[index]).replace('\n', '')
        return ''

    def add(self, values: Sequence, *, iid: Optional[str] = None, image=None, tags=(), text: str = "") -> str:
        formatted = self._format_values(values)
        if text in self.PLACEHOLDER_TEXTS and image is None:
            # 封面没到之前用“按书名生成的彩色小封面”占位：一列灰框看不出区别，彩色首字一眼能分开
            image = title_cover(self.tree, self._title_of(formatted)) or cover_placeholder(self.tree)
            text = "" if image is not None else text
        kwargs = {"iid": iid, "values": formatted, "tags": tags, "text": text}
        if image is not None:
            kwargs["image"] = image
        item = self.tree.insert("", "end", **kwargs)
        if getattr(self, "_empty_widget", None) is not None:
            self._update_empty()
        return item

    def set(self, iid: str, values: Sequence) -> None:
        if self.tree.exists(iid):
            if self.columns[0][0] == 'checked' and len(values) == len(self.columns) - 1:
                values = ['☑' if iid in self.tree.selection() else '☐', *values]
            self.tree.item(iid, values=self._format_values(values))

    def delete(self, iid: str) -> None:
        if self.tree.exists(iid):
            self.tree.delete(iid)
            self._update_empty()
            self._schedule_snap()

    def exists(self, iid: str) -> bool:
        return bool(self.tree.exists(iid))

    def selected(self) -> List[str]:
        return list(self.tree.selection())

    def selected_index(self, iid: str) -> int:
        return self.tree.index(iid)


STATUS_PREFIXES = ("✓ ", "! ", "→ ")
