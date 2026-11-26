# -*- coding: utf-8 -*-
"""「图片找书」：书架照片 → AI 识别书名 → Z-Library 逐条匹配 → 勾选下载。

线程规则：图片压缩、AI HTTP、网站搜索全部在后台线程；Tk 控件只在主线程读写。
识别结果先放进可编辑的书名清单，用户确认后才逐条请求 Z-Library；
绝不把 AI 猜出来的书名直接当成下载结果，也不会自动下载。
"""

from __future__ import annotations

import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

from .. import vision as vision_core
from ..logs import log
from ..models import normalize_year
from ..netutil import human_size
from ..recognition_store import new_token, save_images, store_path
from .recognition_history import history_books, save_recognition, show_recognition_history, time_text
from .table_tools import CheckSelection
from .theme import PALETTE as P, FONT, on_theme_change
from .widgets import DataTable, action_button

# 每张照片一个标识色：同一张照片的书名行、清单段落与表行用同一颜色，
# 缩略图边框也跟随。深浅主题都取足够对比度的固定色。
VISION_IMAGE_COLORS = ("#2f6b64", "#b2622c", "#6a5a9c", "#9c4f6a",
                       "#3a7a4c", "#a66a18", "#4a6f9c", "#8a5a3c")
VISION_IMAGE_TINTS = ("#e3eeea", "#f6e9dd", "#ebe8f4", "#f5e6ec",
                      "#e4f0e7", "#f7eeda", "#e5edf6", "#f2e9e0")


def _vision_text_key(text: str) -> str:
    """书名清单去重用：繁简统一、忽略标点与作者分隔（与 title_match.normalize 一致）。"""
    from ..title_match import normalize
    return normalize(text)


def _vision_row_iid(key: str) -> str:
    import hashlib
    return "v-" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _vision_path_key(path: str) -> str:
    """照片来源标识：优先文件名 + 大小，避免路径变化时丢失已有结果。"""
    import hashlib
    try:
        stamp = "%s|%d" % (os.path.basename(str(path)), os.path.getsize(path))
    except OSError:
        stamp = os.path.basename(str(path))
    return hashlib.sha1(stamp.encode("utf-8", "replace")).hexdigest()[:12]


VISION_COLUMNS = [
    ("checked", "选择", 44), ("wanted", "照片书名", 180), ("result", "结果", 70),
    ("title", "网站书名", 210), ("author", "作者", 110), ("year", "年份", 56),
    ("extension", "格式", 70), ("size", "大小", 76), ("note", "说明", 180),
]

_IMAGE_TYPES = [("图片文件", "*.jpg *.jpeg *.png *.webp *.bmp *.gif *.tif *.tiff"),
                ("所有文件", "*.*")]


class VisionMixin:
    VISION_STATUS = {"found": "一致", "guess": "请核对", "missing": "未找到", "error": "出错"}

    # —— 页面 ——

    def _build_vision_page(self, parent) -> None:
        from .flow_toolbar import FlowToolbar

        ttk.Label(parent, text="图片找书", style="Heading.TLabel").pack(anchor="w", pady=(0, 4))
        ttk.Label(parent, text=(
            "选择书架 / 书脊照片（可多选），AI 识别书名；确认或改正清单后，逐本到 Z-Library 检索。"
            "一致的自动勾选、相近的标为「请核对」。未登录也能搜索，实际下载仍需自己的账户和额度。"),
            style="Muted.TLabel", wraplength=920, justify="left").pack(anchor="w", pady=(0, 8))

        toolbar = self.vision_toolbar = FlowToolbar(parent)
        toolbar.pack(fill="x", pady=(0, 8))
        self.vision_status_var = tk.StringVar(master=self.root, value="尚未选择图片")
        state: Dict[str, Any] = {
            "paths": [], "rotate": 0, "detected": [], "mapping": {}, "cancel": threading.Event(),
            "recognize_id": 0, "match_id": 0, "running": False,
            "done": 0, "total": 0, "temp_files": [], "photo": None,
            # 每张照片独立记录识别结果、是否参与识别、来源颜色，便于删除 / 分组 / 聚焦。
            "results": {},             # path -> [DetectedBook]
            "book_sources": {},       # normalize(书名) -> path
            "row_sources": {},        # 表行 iid -> path
            "excluded": set(),        # 用户取消勾选、不参与识别的照片
            "focus_path": "",         # 当前聚焦的照片（高亮它的识别结果）
            "recognized_paths": [], "matched_keys": set(), "row_iids": {},
            "history_id": 0,            # 本次识别写进识别历史的记录 id（匹配后再补写一次）
            "clear_snapshot": None,     # 「清空」前的完整状态，供「撤销」恢复
        }
        self._vision_state = state

        # 有识别结果后，两个添加入口改名成「继续添加」，并先询问保留还是清空。
        self.vision_add_var = tk.StringVar(master=self.root, value="选择图片…")
        self.vision_paste_var = tk.StringVar(master=self.root, value="粘贴剪贴板图片")
        self.vision_add_button = toolbar.add(action_button(toolbar, textvariable=self.vision_add_var,
                                                           icon="folder",
                                                           command=self.vision_choose_images))
        self.vision_paste_button = toolbar.add(action_button(toolbar, textvariable=self.vision_paste_var,
                                                             icon="copy",
                                                             command=self.vision_paste_image))
        toolbar.add(action_button(toolbar, text="旋转 90°", icon="refresh",
                                  command=self.vision_rotate))
        toolbar.add(action_button(toolbar, text="全选图片", icon="check",
                                  command=lambda: self._vision_bulk_recognition(True)))
        toolbar.add(action_button(toolbar, text="全不选", icon="close",
                                  command=lambda: self._vision_bulk_recognition(False)))
        toolbar.add(action_button(toolbar, text="删除选中结果", icon="trash",
                                  command=self._vision_delete_selected_results))
        toolbar.add(action_button(toolbar, text="清空", icon="close", command=self.vision_clear))
        toolbar.add(action_button(toolbar, text="恢复清空", icon="refresh",
                                  command=self.vision_restore))
        toolbar.add(action_button(toolbar, text="识别历史", icon="history",
                                  command=self.vision_open_history))
        self.vision_recognize_button = toolbar.add(action_button(
            toolbar, text="AI 识别书名", icon="sparkle", role="primary",
            command=self.vision_recognize))
        self.vision_match_button = toolbar.add(action_button(
            toolbar, text="开始匹配", icon="search", role="accent", command=self.vision_start_match))
        self.vision_stop_button = toolbar.add(action_button(toolbar, text="停止", icon="pause",
                                                            command=self.vision_stop, state="disabled"))
        toolbar.add(action_button(toolbar, text="下载勾选", icon="download",
                                  command=lambda: self.vision_enqueue(False)))
        toolbar.add(action_button(toolbar, text="加入待开始队列", icon="queue",
                                  command=lambda: self.vision_enqueue(True)))
        toolbar.add(action_button(toolbar, text="暂存勾选", icon="queue",
                                  command=self.vision_stage))
        toolbar.add(action_button(toolbar, text="复制清单", icon="copy", command=self.vision_copy_list))
        toolbar.add(action_button(toolbar, text="作为书名清单打开", icon="book",
                                  command=self.vision_open_title_list))
        toolbar.add(action_button(toolbar, text="测试 AI 连接", icon="globe",
                                  command=self.vision_test_connection))
        toolbar.add(action_button(toolbar, text="AI 设置", icon="settings",
                                  command=self.vision_open_settings))
        # 快捷切换 AI 配置：与设置页共享同一套 profiles / 切换动作。
        self.vision_profile_var = tk.StringVar(master=self.root,
                                               value=self.ctx.settings.vision_profile_name)
        self.vision_profile_combo = ttk.Combobox(
            toolbar, textvariable=self.vision_profile_var, width=18, state="readonly",
            values=[item["name"] for item in self.ctx.settings.vision_profiles])
        toolbar.add(self.vision_profile_combo)
        self.vision_profile_combo.bind("<<ComboboxSelected>>", self.switch_vision_profile)

        # 左右分栏：分隔条可拖动；多张缩略图同时显示，点击任一张放大。
        body = self.vision_body_panes = ttk.PanedWindow(parent, orient="horizontal")
        body.pack(fill="both", expand=True)
        left = self.vision_preview_frame = ttk.LabelFrame(body, text="照片预览", padding=8,
                                                          style="VisionPane.TLabelframe")
        body.add(left, weight=0)
        preview_box = ttk.Frame(left, style="VisionSurface.TFrame")
        preview_box.pack(fill="both", expand=True)
        self.vision_preview_canvas = tk.Canvas(preview_box, width=300, height=320, highlightthickness=0,
                                               borderwidth=0, cursor="hand2",
                                               background=P["surface"])
        self.vision_preview_canvas._zlib_vision_canvas = True
        preview_scroll = ttk.Scrollbar(preview_box, orient="vertical",
                                        command=self.vision_preview_canvas.yview)
        self.vision_preview_canvas.configure(yscrollcommand=preview_scroll.set)
        self.vision_preview_canvas.pack(side="left", fill="both", expand=True)
        preview_scroll.pack(side="right", fill="y")
        self.vision_preview_hint = tk.StringVar(master=self.root, value="支持 JPG / PNG / WebP 等；宽幅书架照会自动切分")
        # 说明文字不能写死 wraplength：预览栏被拖宽 / 窗口放大后应按新宽度重新折行。
        self._vision_wrap_labels = []
        for variable in (self.vision_preview_hint, None):
            label = ttk.Label(
                left, textvariable=variable, style="VisionNote.TLabel", justify="left",
                text=("每张缩略图左上角勾选框决定「AI 识别书名」时是否识别该张（可只选一张或几张）；"
                      "右上角 × 删除该张；点图片本身放大并聚焦它对应的识别结果。"
                      "清单与结果表按照片分组、用不同颜色标出，聚焦的照片颜色更醒目。")
                if variable is None else "")
            label.pack(fill="x", pady=(6, 0))
            self._vision_wrap_labels.append(label)
            label.bind("<Configure>", self._vision_fit_wraplabels, add="+")
        left.bind("<Configure>", self._vision_fit_wraplabels, add="+")

        # 右侧上下分栏：书名清单（含补充说明） / Z-Library 匹配结果，可拖动高度。
        right = self.vision_right_panes = ttk.PanedWindow(body, orient="vertical")
        body.add(right, weight=1)
        top = ttk.Frame(right)
        right.add(top, weight=1)
        top.rowconfigure(1, weight=1)
        top.columnconfigure(0, weight=1)
        label_row = ttk.Frame(top)
        label_row.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ttk.Label(label_row, text="识别出的书名清单（每行一本，可直接修改或补充；可写「书名 / 作者」）",
                  style="Info.TLabel").pack(side="left")
        self.vision_count_var = tk.StringVar(master=self.root, value="0 本")
        ttk.Label(label_row, textvariable=self.vision_count_var, style="Muted.TLabel").pack(side="right")
        text_frame = ttk.Frame(top)
        text_frame.grid(row=1, column=0, sticky="nsew")
        text_frame.columnconfigure(0, weight=1)
        text_frame.rowconfigure(0, weight=1)
        # 隐藏的 tk.Text 仍是纯书名清单的数据模型（复制 / 匹配 / 手工编辑 / 旧调用共用），
        # 可见控件换成带序号、书名、作者、匹配结果、来源照片的表格。
        self.vision_text = tk.Text(text_frame, height=7, wrap="none", undo=False)
        from .vision_book_table import VisionBookTable
        self.vision_book_table = VisionBookTable(
            text_frame, self, on_edit=self._vision_edit_book_row,
            on_delete=self._vision_delete_book_rows, on_add=self._vision_add_book_row)
        self.vision_book_table.grid(row=0, column=0, sticky="nsew")
        self._vision_configure_text_tags()
        on_theme_change(self._vision_configure_text_tags)
        on_theme_change(self._vision_configure_table_tags)
        self.vision_hint_var = tk.StringVar(master=self.root, value="补充说明（可选，例如：只识别中间一排 / 这是牛津通识读本系列）")
        self.vision_hint_entry = ttk.Entry(top, textvariable=self.vision_hint_var)
        self.vision_hint_entry.grid(row=2, column=0, sticky="ew", pady=5)

        bottom = ttk.Frame(right)
        right.add(bottom, weight=2)
        bottom.rowconfigure(1, weight=1)
        bottom.columnconfigure(0, weight=1)
        ttk.Label(bottom, text="Z-Library 匹配结果", style="Info.TLabel").grid(
            row=0, column=0, sticky="w", pady=(6, 2))
        table = self.vision_table = DataTable(bottom, VISION_COLUMNS, height=9, show_tree=False)
        table.frame.grid(row=1, column=0, sticky="nsew")
        table.set_empty_state("选择照片并识别后，点「开始匹配」查看网站资源。\n"
                              "已有结果时可直接「继续添加图片」再拍一张，保留或清空由你决定。",
                              action_text="选择图片", command=self.vision_choose_images, icon="folder")
        state["checks"] = CheckSelection(table, mode=lambda: self.ctx.settings.selection_click_mode)
        self.bind_book_table_actions(table, lambda: state["mapping"], source="manual")
        # 没有匹配结果的书名不在 mapping 里，通用书目菜单会直接返回；补一个专用右键菜单，
        # 让「未找到 / 等待 / 出错」的行也能复制书名、打开豆瓣、按书名搜索。
        table.tree.bind("<Button-3>", self._vision_result_context, add="+")
        table.tree.bind("<Shift-F10>", self._vision_result_context, add="+")
        self._vision_result_hover = ""
        table.tree.bind("<Motion>", self._vision_result_motion, add="+")
        table.tree.bind("<Leave>", self._vision_result_leave, add="+")
        table.tree.bind("<Destroy>", self._vision_result_leave, add="+")
        self._bind_vision_table_selection(table.tree)
        self._bind_vision_table_selection(self.vision_book_table.tree)
        status_label = ttk.Label(parent, textvariable=self.vision_status_var,
                                 style="Muted.TLabel", justify="left")
        status_label.pack(anchor="w", fill="x", pady=(8, 0))
        self._vision_status_label = status_label
        status_label.bind("<Configure>", self._vision_status_fit, add="+")
        state["_panes_restore"] = self.root.after(80, self._vision_restore_panes)
        body.bind("<ButtonRelease-1>", self._vision_save_panes, add="+")
        right.bind("<ButtonRelease-1>", self._vision_save_panes, add="+")
        parent.bind("<Configure>", self._vision_fit_panes, add="+")
        parent.bind("<Configure>", self._vision_status_fit, add="+")
        from .vision_photo_preview import VisionPhotoPreview
        state["preview"] = VisionPhotoPreview(
            self, self.vision_preview_canvas, self._vision_paths)
        state["hover"] = state["preview"]     # 兼容旧测试 / 调用名
        self._vision_configure_table_tags()
        on_theme_change(self._vision_configure_table_tags)

    # —— 每张照片的颜色 / 分组 ——

    def _vision_image_index(self, path: str) -> int:
        try:
            return self._vision_paths().index(path)
        except (ValueError, AttributeError):
            return 0

    def _vision_image_palette(self, path: str):
        index = self._vision_image_index(path) % len(VISION_IMAGE_COLORS)
        return VISION_IMAGE_COLORS[index], VISION_IMAGE_TINTS[index]

    def _vision_tag(self, path: str, *, focus: bool = False) -> str:
        return "vision_%s_%s" % ("focus" if focus else "group",
                                 _vision_path_key(path))

    def _vision_configure_text_tags(self) -> None:
        """为每张照片登记清单文字色 / 分组标题 / 聚焦高亮（主题切换后重配）。"""
        text = getattr(self, "vision_text", None)
        if text is None or not text.winfo_exists():
            return
        dark = P["bg"].lstrip("#")
        dark = sum(int(dark[i:i + 2], 16) for i in (0, 2, 4)) < 360
        for path in self._vision_paths():
            color, tint = self._vision_image_palette(path)
            text.tag_configure(self._vision_tag(path), foreground=color)
            text.tag_configure(self._vision_tag(path, focus=True),
                               background=tint if not dark else P["accent_soft"],
                               foreground=color,
                               font=(FONT, self._vision_font_size, "bold"))
        text.tag_configure("vision_header", foreground=P["muted"],
                           font=(FONT, max(8, self._vision_font_size - 1), "bold"))

    @property
    def _vision_font_size(self) -> int:
        try:
            return int(self.ctx.settings.font_size)
        except (TypeError, ValueError, AttributeError):
            return 9

    def _vision_configure_table_tags(self) -> None:
        """两张表各自的行底色 + 各自不同的「选中行」颜色。

        普通行（未选中、未聚焦、鼠标不在上面）保持表格自身的白色 surface；
        只有选中 / 聚焦 / 悬停才着色，避免每行都铺一层彩色底。
        """
        dark = sum(int(P["bg"].lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)) < 360
        books = getattr(self, "vision_book_table", None)
        results = getattr(self, "vision_table", None)
        if books is not None and books.winfo_exists():
            books._configure_selection_style()
        if results is not None and results.tree.winfo_exists():
            self._vision_configure_result_style(results.tree, dark)
        for name, warm in (("vision_book_table", True), ("vision_table", False)):
            tree = getattr(getattr(self, name, None), "tree", None)
            if tree is None or not tree.winfo_exists():
                continue
            focus_bg = (P["ochre_soft"] if warm else P["accent_soft_hover"])
            if dark:
                focus_bg = P["accent_border"]
            for path in self._vision_paths():
                color, _tint = self._vision_image_palette(path)
                # 分组标签只标来源文字色，不铺底色；底色留给选中 / 聚焦 / 悬停。
                tree.tag_configure(self._vision_tag(path), foreground=color)
                for tag in (self._vision_tag(path) + "_focus",
                            self._vision_tag(path, focus=True)):
                    tree.tag_configure(tag, foreground=color, background=focus_bg,
                                       font=(FONT, self._vision_font_size, "bold"))
            tree.tag_configure("odd", background=P["surface_alt"])
            tree.tag_configure("hover", background=P["subtle_hover"] if not dark
                               else P["accent_soft"])

    # —— 两张表共用的选择 / 删除操作 ——

    def _bind_vision_table_selection(self, tree):
        """Ctrl/Shift 多选取 Treeview 默认行为；显式补 Ctrl+A 与 Delete。"""
        if getattr(tree, "_zlib_vision_select", False):
            return
        tree._zlib_vision_select = True
        tree.bind("<Control-a>", self._vision_select_all_rows, add="+")
        tree.bind("<Control-A>", self._vision_select_all_rows, add="+")
        tree.bind("<Delete>", self._vision_delete_key, add="+")

    def _vision_select_all_rows(self, event=None, *, tree=None):
        tree = tree or (getattr(event, "widget", None) if event is not None else None)
        if tree is None or not tree.winfo_exists():
            return "break"
        rows = tree.get_children()
        tree.selection_set(*rows)
        if rows:
            tree.focus(rows[-1])
        if tree is self.vision_table.tree:
            self._vision_state["checks"].sync()
        return "break"

    def _vision_delete_key(self, event=None):
        tree = getattr(event, "widget", None) if event is not None else None
        if tree is self.vision_book_table.tree:
            return self.vision_book_table._delete(tree.focus())
        return self._vision_delete_selected_results()

    def _vision_clear_selection(self, *, books: bool = False, results: bool = False, event=None):
        if books:
            tree = self._vision_book_table_tree()
            tree.selection_remove(*tree.selection())
        if results:
            tree = self.vision_table.tree
            tree.selection_remove(*tree.selection())
            self._vision_state["checks"].sync()
        return "break"

    def _vision_book_table_tree(self):
        return self.vision_book_table.tree

    def _vision_select_result_status(self, status, *, books: bool = False):
        wanted = (status,) if isinstance(status, str) else tuple(status)
        tree = self._vision_book_table_tree() if books else self.vision_table.tree
        column = "status" if books else "result"
        rows = [iid for iid in tree.get_children() if str(tree.set(iid, column)) in wanted]
        tree.selection_set(*rows)
        if rows:
            tree.focus(rows[-1])
        if not books:
            self._vision_state["checks"].sync()
        return "break"

    def _vision_append_selection_commands(self, menu, *, books: bool):
        """每次重建右键菜单时追加；菜单 delete(0, end) 后仍会保留这些命令。"""
        tree = self._vision_book_table_tree() if books else self.vision_table.tree
        menu.add_separator()
        menu.add_command(label="全选（Ctrl+A）",
                         command=lambda: self._vision_select_all_rows(tree=tree))
        menu.add_command(label="取消选择",
                         command=lambda: self._vision_clear_selection(
                             books=books, results=not books))
        menu.add_separator()
        for label, status in (("选中已匹配一致", "一致"), ("选中需核对", "请核对"),
                              ("选中未找到", ("未找到", "出错", "等待", "待匹配"))):
            menu.add_command(label=label,
                             command=lambda s=status: self._vision_select_result_status(
                                 s, books=books))
        menu.add_separator()

    def _extend_book_menu(self, menu, table):
        """book_actions 的通用书目菜单钩子：仅图片找书结果表追加批量选择。"""
        if table is self.vision_table:
            self._vision_append_selection_commands(menu, books=False)

    def _vision_result_motion(self, event=None):
        """匹配结果表：鼠标所在行悬停着色，离开后恢复白色底。"""
        tree = getattr(getattr(self, "vision_table", None), "tree", None)
        if tree is None or not tree.winfo_exists():
            return
        try:
            row = tree.identify_row(event.y) if event is not None else ""
        except (tk.TclError, AttributeError):
            return
        if row == self._vision_result_hover:
            return
        self._vision_result_clear_hover()
        if row and tree.exists(row):
            self._vision_result_hover = row
            tree.item(row, tags=tuple(tree.item(row, "tags")) + ("hover",))

    def _vision_result_leave(self, event=None):
        self._vision_result_clear_hover()

    def _vision_result_clear_hover(self):
        tree = getattr(getattr(self, "vision_table", None), "tree", None)
        row = getattr(self, "_vision_result_hover", "")
        self._vision_result_hover = ""
        if tree is not None and row and tree.exists(row):
            try:
                tree.item(row, tags=tuple(t for t in tree.item(row, "tags")
                                          if t != "hover"))
            except tk.TclError:
                pass

    @staticmethod
    def _vision_configure_result_style(tree, dark: bool) -> None:
        """匹配结果表：独立的冷色选中样式（书名清单用暖色）。"""
        try:
            style = ttk.Style(tree)
            style.configure("VisionResults.Treeview",
                            font=style.lookup("Treeview", "font"))
            style.map("VisionResults.Treeview",
                      background=[("selected", P["selection"])],
                      foreground=[("selected", P["selection_fg"])])
            style.configure("VisionResults.Treeview.Heading",
                            background=style.lookup("Treeview.Heading", "background"),
                            foreground=style.lookup("Treeview.Heading", "foreground"),
                            font=style.lookup("Treeview.Heading", "font"),
                            padding=(10, 7), relief="flat")
            tree.configure(style="VisionResults.Treeview")
        except (tk.TclError, ValueError):
            pass

    def _vision_preview_info(self, path: str) -> Dict[str, Any]:
        """预览组件查询单张图片的显示状态（不持有业务数据）。"""
        state = self._vision_state
        color, tint = self._vision_image_palette(path)
        return {"selected": path not in state["excluded"],
                "recognized": path in state["results"],
                "count": len(state["results"].get(path, ())),
                "focused": state["focus_path"] == path,
                "color": color, "tint": tint}

    # —— 可拖动分栏 ——

    def _vision_restore_panes(self) -> None:
        """恢复上次左栏宽度和上下分栏比例；窗口尚未显示时先排一个 after。"""
        width = int(self.ctx.settings.vision_preview_width)
        ratio = float(self.ctx.settings.vision_top_ratio)

        def apply():
            try:
                total = max(1, self.vision_body_panes.winfo_width())
                # 窗口还没真正映射时 winfo_width() 可能是 1，此时别把分隔条压到最右
                # （否则右侧两个窗格宽度变 0，整个页面看起来「消失」）。
                if total <= 1:
                    self.root.after(80, apply)
                    return
                target = max(180, min(width, total - 360))
                self.vision_body_panes.sashpos(0, target)
                height = self.vision_right_panes.winfo_height()
                # 上下分栏同样要等右侧窗格真正有高度再设 sash，否则会被压成 0，
                # 导致上方书名表格 / 下方匹配表其中一个完全不显示。
                if height <= 1:
                    self.root.after(80, apply)
                    return
                self.vision_right_panes.sashpos(0, max(90, int(height * ratio)))
            except (tk.TclError, ValueError):
                pass
        self.root.after_idle(apply)

    def _vision_status_fit(self, event=None) -> None:
        """页脚状态文字按整个页面宽度折行，不写死 920。"""
        label = getattr(self, "_vision_status_label", None)
        if label is None or not label.winfo_exists():
            return
        try:
            page = label.master
            # 页脚是 pack(fill='x')，控件自身 winfo_width 可能为 1（还没拿到几何）；
            # 用父容器宽度兜底，避免一直退回写死的最小 240。
            container = max(label.winfo_width(), page.winfo_width())
            width = max(240, container - 4)
            if label.cget("wraplength") != width:
                label.configure(wraplength=width)
        except (tk.TclError, ValueError):
            pass

    def _vision_fit_wraplabels(self, event=None) -> None:
        """按预览栏当前宽度给说明文字设置折行宽度（随窗口 / 分隔条自适应）。"""
        labels = getattr(self, "_vision_wrap_labels", ())
        if not labels:
            return
        owner = labels[0].master if labels else None
        width = None
        if owner is not None:
            try:
                width = max(120, owner.winfo_width() - 20)
            except (tk.TclError, AttributeError):
                width = None
        for label in labels:
            try:
                if not label.winfo_exists():
                    continue
                target = width or max(120, label.winfo_width() - 4)
                if label.cget("wraplength") != target:
                    label.configure(wraplength=target)
            except (tk.TclError, ValueError):
                continue

    def _vision_fit_panes(self, event=None) -> None:
        """主窗口缩小时保证左右两块都还看得见。"""
        panes = getattr(self, "vision_body_panes", None)
        if panes is None or not panes.winfo_exists():
            return
        try:
            total = panes.winfo_width()
            if total > 500 and panes.sashpos(0) > total - 340:
                panes.sashpos(0, max(180, total - 340))
        except (tk.TclError, ValueError):
            pass

    def _vision_save_panes(self, event=None) -> None:
        """拖动结束把布局写进 Settings（轻量 JSON 写，不重建界面）。"""
        try:
            width = int(self.vision_body_panes.sashpos(0))
            height = max(1, int(self.vision_right_panes.winfo_height()))
            ratio = max(0.20, min(0.80, self.vision_right_panes.sashpos(0) / height))
        except (tk.TclError, ValueError, ZeroDivisionError, AttributeError):
            return
        if (abs(width - self.ctx.settings.vision_preview_width) < 3
                and abs(ratio - self.ctx.settings.vision_top_ratio) < 0.01):
            return
        self.ctx.settings.vision_preview_width = max(180, min(700, width))
        self.ctx.settings.vision_top_ratio = ratio
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存图片找书分栏布局失败：%s", exc)

    # —— 图片与预览 ——

    def _vision_paths(self) -> List[str]:
        return list(self._vision_state["paths"])

    def _vision_busy(self) -> bool:
        return bool(self._vision_state["running"])

    def _vision_set_busy(self, busy: bool) -> None:
        state = self._vision_state
        state["running"] = busy
        for name in ("vision_recognize_button", "vision_match_button", "vision_add_button"):
            button = getattr(self, name, None)
            if button is not None and button.winfo_exists():
                button.configure(state="disabled" if busy else "normal")
        if self.vision_stop_button.winfo_exists():
            self.vision_stop_button.configure(state="normal" if busy else "disabled")

    def _vision_has_results(self) -> bool:
        """是否已有需要保留/清空的识别结果（清单或匹配表）。"""
        state = self._vision_state
        return bool(state.get("detected") or self.vision_text.get("1.0", "end-1c").strip()
                    or self.vision_table.tree.get_children())

    def _vision_ask_add_mode(self, source: str) -> str:
        """已有识别结果时询问如何处理：keep / clear / cancel。

        用自建窗口而不是 askyesnocancel，才能明确写出「保留目前图片及结果并继续添加」
        与「清空已识别结果，只用新图片」两种含义。
        """
        state = self._vision_state
        dialog = tk.Toplevel(self.root)
        dialog.title("继续添加图片")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        frame = ttk.Frame(dialog, padding=(18, 14))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="已有一张或多张图片及识别结果，如何处理？",
                  style="Heading.TLabel").pack(anchor="w", pady=(0, 8))
        ttk.Label(frame, text="当前：%d 张图片、%d 条书名、%d 条匹配结果。\n%s" % (
            len(state["paths"]), len(state.get("detected", ())),
            len(self.vision_table.tree.get_children()), source),
            style="Muted.TLabel", wraplength=430, justify="left").pack(anchor="w", pady=(0, 12))
        result = {"value": "cancel"}

        def choose(value):
            result["value"] = value
            dialog.destroy()

        buttons = ttk.Frame(frame, padding=(0, 4))
        buttons.pack(fill="x")
        action_button(buttons, text="保留并继续添加", icon="plus", role="primary",
                      command=lambda: choose("keep")).pack(fill="x", pady=3)
        action_button(buttons, text="清空已识别，只用新图片", icon="close", role="danger",
                      command=lambda: choose("clear")).pack(fill="x", pady=3)
        action_button(buttons, text="取消本次添加", command=lambda: choose("cancel")).pack(fill="x", pady=3)
        dialog.update_idletasks()
        x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - dialog.winfo_reqwidth()) // 2)
        y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - dialog.winfo_reqheight()) // 3)
        dialog.geometry("+%d+%d" % (x, y))
        dialog.grab_set()
        self.root.wait_window(dialog)
        return str(result["value"])

    def vision_choose_images(self) -> None:
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        mode = self._vision_ask_add_mode("新图片来自文件选择。") if self._vision_has_results() else "keep"
        if mode == "cancel":
            return
        paths = filedialog.askopenfilenames(parent=self.root, title="选择书架 / 书脊照片（可多选）",
                                            filetypes=_IMAGE_TYPES)
        self._vision_add_paths(paths, mode=mode)

    def vision_paste_image(self, *, image=None, auto_recognize: bool = False) -> None:
        """工具栏按钮 / Ctrl+V 共用；image 由 Ctrl+V 传入时不再重复读剪贴板。"""
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        if image is None:
            image = vision_core.clipboard_image()
        if image is None:
            self.toast("剪贴板里没有图片；也可先保存图片再点「选择图片」", "warning")
            return
        mode = self._vision_ask_add_mode("新图片来自剪贴板。") if self._vision_has_results() else "keep"
        if mode == "cancel":
            return
        try:
            path = vision_core.save_clipboard_image(self.ctx.paths.cache_dir, image)
        except Exception as exc:  # noqa: BLE001
            self.toast("保存剪贴板图片失败：%s" % exc, "warning")
            return
        self._vision_state["temp_files"].append(path)
        self._vision_add_paths([path], mode=mode, auto_recognize=auto_recognize)
        self.toast("已粘贴剪贴板图片" + ("，正在识别新增图片…" if auto_recognize else
                                  "，可点「AI 识别书名」只识别新图片"), "success")

    def _vision_add_paths(self, paths, *, mode: str = "keep", auto_recognize: bool = False) -> None:
        """统一处理文件选择 / 剪贴板 / Ctrl+V 添加；mode=clear 时先清掉旧结果。

        auto_recognize=True 供 Ctrl+V：如果现有清单里已有书，粘贴后直接识别新图片并把
        书名追加进去，避免用户还要先决定「保留」再点一次识别按钮。
        """
        state = self._vision_state
        selected = [os.path.abspath(str(path)) for path in (paths or ()) if path and os.path.isfile(path)]
        if not selected:
            if paths:
                self.toast("所选文件不存在或不是可读图片", "warning")
            return
        had_results = self._vision_has_results()
        if mode == "clear":
            # 用户已在「保留 / 清空」对话框里确认过，这里不再二次询问。
            self.vision_clear(confirmed=True, message="已清空旧结果；新图片已加入。")
        added = []
        for path in selected:
            if path in state["paths"]:
                continue
            if len(state["paths"]) >= vision_core.MAX_IMAGES:
                self.toast("一次最多处理 %d 张图片；超出的图片未加入" % vision_core.MAX_IMAGES, "warning")
                break
            state["paths"].append(path)
            added.append(path)
        if not added:
            self.toast("这些图片已经在当前列表里了", "info")
            self._vision_refresh_preview()
            return
        self._vision_sync_add_buttons()
        self.vision_status_var.set("%s共 %d 张图片，新增 %d 张；点「AI 识别书名」只识别新增图片。" % (
            "已保留现有结果；" if mode == "keep" and had_results else "",
            len(state["paths"]), len(added)))
        self._vision_refresh_preview()
        # 继续添加且已有结果时，Ctrl+V 自动识别新增图片；文件选择/按钮仍由用户点识别，
        # 以便先旋转或写补充说明。保留与清空两条路径都只识别本次新增的图片。
        if auto_recognize and added:
            self.vision_recognize()

    def vision_rotate(self) -> None:
        state = self._vision_state
        state["rotate"] = (int(state["rotate"]) + 90) % 360
        self.vision_status_var.set("照片将顺时针旋转 %d° 后识别" % state["rotate"])
        self._vision_refresh_preview()

    def _vision_refresh_preview(self) -> None:
        """重画全部缩略图；解码结果缓存，窗口 resize 后仍能立刻贴回照片。"""
        state = self._vision_state
        preview = state.get("preview")
        if preview is None:
            return
        paths, rotate = self._vision_paths(), int(state["rotate"])
        self._vision_rotate = rotate
        self._vision_configure_text_tags()
        self._vision_configure_table_tags()
        preview.set_images(paths, rotate=rotate, force=True)
        if not paths:
            self.vision_preview_hint.set("尚未选择图片；宽幅书架照会自动切分成左右两半识别")
            return
        selected = len([p for p in paths if p not in state["excluded"]])
        pending = len([p for p in paths if p not in state["results"]])
        self.vision_preview_hint.set(
            "共 %d 张同时显示；已选 %d 张待识别（取消勾选可跳过）；未识别 %d 张；点图片放大并聚焦结果"
            % (len(paths), selected, pending))

    # —— 单张图片的勾选 / 删除 / 聚焦 ——

    def _vision_toggle_recognition(self, path: str) -> None:
        state = self._vision_state
        if path not in state["paths"] or self._vision_busy():
            return
        if path in state["excluded"]:
            state["excluded"].discard(path)
        else:
            state["excluded"].add(path)
        self._vision_refresh_preview()
        self.toast("已%s「图片 %d」的识别" % (
            "启用" if path not in state["excluded"] else "跳过",
            self._vision_image_index(path) + 1), "info")

    def _vision_bulk_recognition(self, enabled: bool) -> None:
        state = self._vision_state
        if self._vision_busy():
            return
        state["excluded"] = set() if enabled else set(state["paths"])
        self._vision_refresh_preview()
        self.toast("已%s全部图片" % ("选中" if enabled else "取消选中"), "info")

    def _vision_focus_image(self, path: str) -> None:
        state = self._vision_state
        if path == state.get("focus_path"):
            return
        state["focus_path"] = path or ""
        self._vision_refresh_preview()
        self._vision_apply_focus()

    def _vision_apply_focus(self) -> None:
        """聚焦某张照片：清单与结果表里该照片对应的行换成醒目高亮。"""
        text = getattr(self, "vision_text", None)
        focus = self._vision_state.get("focus_path", "")
        if text is not None and text.winfo_exists():
            for tag in text.tag_names():
                if tag.startswith("vision_focus_"):
                    text.tag_remove(tag, "1.0", "end")
            if focus:
                tag = self._vision_tag(focus, focus=True)
                group_tag = self._vision_tag(focus)
                if group_tag in text.tag_names():
                    ranges = list(text.tag_ranges(group_tag))
                    for start, end in zip(ranges[::2], ranges[1::2]):
                        text.tag_add(tag, start, end)
        tree = getattr(getattr(self, "vision_table", None), "tree", None)
        if tree is not None and tree.winfo_exists():
            for iid, path in self._vision_state["row_sources"].items():
                if not tree.exists(iid):
                    continue
                tags = [t for t in tree.item(iid, "tags")
                        if not t.startswith("vision_")]
                # 单张图片默认不聚焦：只有点了缩略图才高亮，避免首行常带底色。
                if focus and path == focus and len(self._vision_paths()) > 1:
                    tags.append(self._vision_tag(path, focus=True))
                else:
                    tags.append(self._vision_tag(path))
                tree.item(iid, tags=tuple(tags))
        self._vision_sync_book_table()

    def _vision_delete_image(self, path: str) -> None:
        """删除单张图片（一张或多张时都可用），只移除属于它的识别结果与匹配结果。"""
        state = self._vision_state
        if path not in state["paths"] or self._vision_busy():
            return
        from tkinter import messagebox
        label = "图片 %d" % (self._vision_image_index(path) + 1)
        if state["results"].get(path) and not messagebox.askyesno(
                "删除图片", "删除「%s」及它识别出的 %d 本书名？其它图片与结果会保留。" % (
                    label, len(state["results"][path])), parent=self.root):
            return
        state["paths"].remove(path)
        state["excluded"].discard(path)
        state["recognized_paths"] = [p for p in state["recognized_paths"] if p != path]
        if path in state["temp_files"]:
            state["temp_files"].remove(path)
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        books = state["results"].pop(path, [])
        titles = {_vision_text_key(vision_core.books_as_text([book])) for book in books}
        state["detected"] = [book for book in state["detected"]
                             if _vision_text_key(vision_core.books_as_text([book])) not in titles]
        for key, source in list(state["book_sources"].items()):
            if source == path:
                state["book_sources"].pop(key, None)
                state["matched_keys"].discard(key)
        for iid, source in list(state["row_sources"].items()):
            if source == path:
                state["row_sources"].pop(iid, None)
                state["mapping"].pop(iid, None)
                if self.vision_table.exists(iid):
                    self.vision_table.delete(iid)
        if state["focus_path"] == path:
            state["focus_path"] = ""
        self._vision_rebuild_text(keep_manual=False)
        self._vision_configure_text_tags()
        self._vision_configure_table_tags()
        self._vision_apply_focus()
        state["checks"].sync()
        self._vision_refresh_preview()
        self._vision_sync_add_buttons()
        self.vision_status_var.set("已删除%s；其余 %d 张图片与识别结果保留。" % (
            label, len(state["paths"])))
        self.toast("已删除%s" % label, "success")

    def _vision_delete_selected_results(self, *, confirmed: bool = False) -> None:
        """删除结果表里勾选行对应的书名（清单、匹配表同步移除）。"""
        state = self._vision_state
        rows = [iid for iid in self.vision_table.selected() if self.vision_table.exists(iid)]
        if not rows:
            self.toast("请先在匹配结果表里勾选要删除的行", "warning")
            return
        from tkinter import messagebox
        if not confirmed and not messagebox.askyesno(
                "删除选中结果", "确定删除选中的 %d 条书名及匹配结果吗？" % len(rows),
                parent=self.root):
            return
        titles = set()
        for iid in rows:
            values = self.vision_table.tree.item(iid, "values")
            wanted = values[1] if len(values) > 1 else ""
            titles.add(_vision_text_key(wanted))
            state["row_sources"].pop(iid, None)
            state["mapping"].pop(iid, None)
            self.vision_table.delete(iid)
        state["detected"] = [book for book in state["detected"]
                             if _vision_text_key(vision_core.books_as_text([book])) not in titles]
        for path, books in list(state["results"].items()):
            kept = [book for book in books
                    if _vision_text_key(vision_core.books_as_text([book])) not in titles]
            if kept:
                state["results"][path] = kept
            else:
                state["results"].pop(path, None)
                state["recognized_paths"] = [p for p in state["recognized_paths"] if p != path]
        for key in [key for key, source in list(state["book_sources"].items())
                    if _vision_text_key(key) in titles or key in titles]:
            state["book_sources"].pop(key, None)
            state["matched_keys"].discard(key)
        self._vision_rebuild_text()
        self._vision_apply_focus()
        state["checks"].sync()
        self._vision_refresh_preview()
        self.toast("已删除勾选的 %d 条识别结果" % len(rows), "success")

    # —— 清空 / 恢复 ——

    _VISION_CLEAR_FIELDS = (
        "paths", "detected", "results", "book_sources", "row_sources",
        "row_iids", "recognized_paths", "matched_keys", "mapping",
    )

    def _vision_snapshot(self):
        """把清空前的所有状态（含清单文字、匹配表行、勾选状态）完整复制一份。"""
        import copy
        state = self._vision_state
        snap = {key: copy.deepcopy(state[key]) for key in self._VISION_CLEAR_FIELDS}
        snap.update({
            "excluded": set(state["excluded"]),
            "focus_path": state["focus_path"],
            "rotate": state["rotate"],
            "text": self.vision_text.get("1.0", "end-1c"),
            "hint": self.vision_hint_var.get(),
            "result_rows": [],
            "result_checked": [iid for iid in self.vision_table.tree.get_children()
                               if iid in self.vision_table.tree.selection()],
        })
        for iid in self.vision_table.tree.get_children():
            snap["result_rows"].append({
                "iid": iid,
                "values": self.vision_table.tree.item(iid, "values"),
                "tags": self.vision_table.tree.item(iid, "tags"),
            })
        return snap

    def vision_clear(self, *, message: str = "已清空；可以重新选择图片",
                     confirmed: bool = False) -> None:
        """清空图片与识别结果；先确认，清空后提供「撤销」恢复。

        confirmed=True 供「继续添加 → 清空已识别」内部调用（用户已经在对话框里确认过，
        不重复弹窗、也不做撤销快照，因为紧接着就会加入新图片）。
        """
        state = self._vision_state
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        if not self._vision_has_results() and not state["paths"]:
            self.toast("当前没有需要清空的内容", "info")
            return
        from tkinter import messagebox
        if not confirmed and not messagebox.askyesno(
                "清空图片找书", "确定清空所有照片、识别出的书名清单和 Z-Library 匹配结果吗？\n"
                "清空后仍可通过提示条上的「撤销」恢复。", parent=self.root):
            return
        snapshot = None if confirmed else self._vision_snapshot()
        state["cancel"].set()
        state["paths"] = []
        state["detected"] = []
        state["results"] = {}
        state["book_sources"] = {}
        state["row_sources"] = {}
        state["excluded"] = set()
        state["focus_path"] = ""
        state["recognized_paths"] = []
        state["matched_keys"] = set()
        state["row_iids"] = {}
        state["rotate"] = 0
        state["recognize_id"] += 1
        state["match_id"] += 1
        self.vision_text.delete("1.0", "end")
        for tag in [t for t in self.vision_text.tag_names() if t.startswith("vision_")]:
            self.vision_text.tag_delete(tag)
        self.vision_hint_var.set("")
        self.vision_count_var.set("0 本")
        if hasattr(self, "vision_book_table"):
            self.vision_book_table.set_rows([])
        self.vision_table.clear()
        state["mapping"].clear()
        state["checks"].sync()
        preview = state.get("preview")
        if preview is not None:
            preview.hide()
            preview.set_images([], rotate=0, force=True)
        self.vision_preview_hint.set("尚未选择图片；宽幅书架照会自动切分成左右两半识别")
        self._vision_sync_add_buttons()
        self.vision_status_var.set(message)
        self._vision_set_busy(False)
        if snapshot is not None:
            state["clear_snapshot"] = snapshot
            self.toast("已清空；点这里可恢复", "success",
                       action=("撤销", self.vision_restore))

    def vision_restore(self) -> None:
        """「撤销」：恢复清空前的图片、清单、匹配表与勾选状态。"""
        state = self._vision_state
        snap = state.get("clear_snapshot")
        if not snap:
            self.toast("没有可恢复的内容", "info")
            return
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        import copy
        for key in self._VISION_CLEAR_FIELDS:
            state[key] = copy.deepcopy(snap[key])
        state["excluded"] = set(snap["excluded"])
        state["focus_path"] = snap["focus_path"]
        state["rotate"] = snap["rotate"]
        state["clear_snapshot"] = None
        state["recognize_id"] += 1
        state["match_id"] += 1
        self.vision_text.delete("1.0", "end")
        self.vision_text.insert("1.0", snap["text"])
        self.vision_hint_var.set(snap["hint"])
        self._vision_configure_text_tags()
        self._vision_configure_table_tags()
        table = self.vision_table
        table.clear()
        for row in snap["result_rows"]:
            values = row["values"]
            # 表格第一列是勾选标记，add() 会自己补上，这里去掉。
            if values and str(values[0]) in ("☑", "☐"):
                values = values[1:]
            table.add(values, iid=row["iid"], tags=tuple(row["tags"] or ()))
        checked = [iid for iid in snap["result_checked"] if table.exists(iid)]
        if checked:
            table.tree.selection_set(*checked)
        state["checks"].sync()
        self._vision_sync_book_table()
        self._vision_apply_focus()
        self._vision_refresh_preview()
        self._vision_sync_add_buttons()
        self.vision_status_var.set("已恢复清空前的 %d 张图片与 %d 条结果。" % (
            len(state["paths"]), len(state["detected"])))
        self.toast("已恢复清空前的内容", "success")

    def _vision_sync_add_buttons(self) -> None:
        """已有识别结果时，两个添加入口变成明确的「继续添加」。"""
        more = self._vision_has_results()
        self.vision_add_var.set("继续添加图片…" if more else "选择图片…")
        self.vision_paste_var.set("继续粘贴图片" if more else "粘贴剪贴板图片")

    # —— AI 识别 ——

    def vision_recognize(self) -> None:
        """逐张识别「已勾选且未识别」的照片，每张的结果单独保存、分组显示。"""
        state = self._vision_state
        all_paths = self._vision_paths()
        known = set(state.get("recognized_paths", ()))
        paths = [p for p in all_paths if p not in known and p not in state["excluded"]]
        if not paths:
            self.toast("没有需要识别的图片：可勾选未识别的照片，或继续添加图片", "info")
            return
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        if not self.ctx.vision.has_api_key():
            self.toast("请先到「设置 → AI 识别」填写 API Key，或点「AI 设置」", "warning")
            self.vision_status_var.set("未配置 API Key；DeepSeek 官方与中转站都使用 OpenAI 兼容格式")
            return
        state["cancel"] = threading.Event()
        cancel = state["cancel"]
        state["recognize_id"] += 1
        request_id = state["recognize_id"]
        rotate, hint = int(state["rotate"]), self.vision_hint_var.get().strip()
        self._vision_set_busy(True)
        self.vision_status_var.set("正在逐张识别 %d 张照片（可只识别勾选的）；已有 %d 条结果会保留…" % (
            len(paths), len(state["detected"])))

        def work():
            """一张一张调用视觉服务，失败不影响其它张；返回 [(path, books)]。"""
            results = []
            for path in paths:
                if cancel.is_set():
                    break
                books = self.ctx.vision.recognize([path], rotate=rotate,
                                                  extra_hint=hint, cancel=cancel)
                results.append((path, list(books or [])))
            return results

        def done(groups):
            if request_id != self._vision_state["recognize_id"]:
                return
            self._vision_set_busy(False)
            added = 0
            global_known = {_vision_text_key(vision_core.books_as_text([book]))
                            for book in state["detected"]}
            for path, books in groups:
                if cancel.is_set() and path not in state["results"]:
                    continue
                uniq = []
                for book in list(books):
                    key = _vision_text_key(vision_core.books_as_text([book]))
                    if key and key not in global_known:
                        global_known.add(key)
                        uniq.append(book)
                state["results"][path] = uniq
                if path not in state["recognized_paths"]:
                    state["recognized_paths"].append(path)
                added += self._vision_assign_books(path, uniq)
            self._vision_rebuild_text()
            self._vision_configure_text_tags()
            self._vision_configure_table_tags()
            self._vision_apply_focus()
            self._vision_refresh_preview()
            self.vision_status_var.set("识别完成：本次新增 %d 本书名；清单与结果表按图片分组着色。" % added)
            if added:
                self._vision_save_history()
            if added and self.ctx.settings.vision_auto_match and not cancel.is_set():
                self.vision_start_match(incremental=True)

        def failed(exc):
            if request_id != self._vision_state["recognize_id"]:
                return
            self._vision_set_busy(False)
            message = "已取消" if cancel.is_set() else str(exc)
            self.vision_status_var.set("AI 识别失败：%s（已识别的结果未改动）" % message)
            if not cancel.is_set():
                self.toast("AI 识别失败：%s" % message, "warning")

        self.run_async(work, on_done=done, on_error=failed, name="AI 识别书名", silent_error=True)

    def _vision_assign_books(self, path: str, books) -> int:
        """把某张照片的书名登记到去重索引，返回新增本数。"""
        state = self._vision_state
        known = {_vision_text_key(vision_core.books_as_text([book]))
                 for book in state["detected"]}
        added = 0
        for book in list(books or []):
            text = vision_core.books_as_text([book])
            key = _vision_text_key(text)
            if not key:
                continue
            from ..title_match import normalize
            # 来源索引按“书名”登记：清单行解析出来的是书名，这样来源照片列才对得上。
            state["book_sources"].setdefault(normalize(book.title), path)
            if key in known:
                continue
            known.add(key)
            state["detected"].append(book)
            added += 1
        return added

    def _vision_show_books(self, books, *, append: bool = False) -> int:
        """兼容旧调用 / 手工注入：把书名归到当前照片（单张时就是第一张）。"""
        state = self._vision_state
        paths = self._vision_paths()
        path = paths[-1] if paths else ""
        if not append:
            state["detected"] = []
            state["results"] = {}
            state["book_sources"] = {}
        fresh = list(books or [])
        if path:
            existing = state["results"].setdefault(path, [])
            known_titles = {_vision_text_key(vision_core.books_as_text([book])) for book in existing}
            existing.extend(book for book in fresh
                            if _vision_text_key(vision_core.books_as_text([book])) not in known_titles)
            if path not in state["recognized_paths"]:
                state["recognized_paths"].append(path)
        else:
            # 无图片（单测 / 手工清单）：仍把结果挂在虚拟来源上，保证清单可见。
            state["results"].setdefault("", []).extend(fresh)
            path = ""
        added = self._vision_assign_books(path, fresh)
        self._vision_rebuild_text()
        self._vision_configure_text_tags()
        self._vision_configure_table_tags()
        self._vision_apply_focus()
        self._vision_refresh_preview()
        low = sum(1 for book in state["detected"] if book.confidence == "low")
        self.vision_count_var.set("%d 本%s" % (len(state["detected"]),
                                               "（其中 %d 本置信度低）" % low if low else ""))
        self._vision_sync_add_buttons()
        self.toast("AI 本次新增 %d 本书名，请核对清单" % added, "success")
        return added

    # —— 识别历史（自动保存，可随时载回）——

    def _vision_history_rows(self) -> List[Dict[str, str]]:
        """当前识别结果 → 可存的行（书名 / 作者 / 置信度 / 来源照片）。"""
        from ..title_match import normalize
        state = self._vision_state
        rows = []
        for book in state.get("detected", ()):
            path = state.get("book_sources", {}).get(normalize(book.title), "")
            rows.append({"title": book.title, "author": book.author,
                         "confidence": book.confidence,
                         "source": book.source or (os.path.basename(path) if path else ""),
                         "path": path})
        return rows

    def _vision_match_rows(self):
        """匹配结果表的快照：行值 + 标签 + 书目 + 勾选 + 来自第几张照片。"""
        from ..data_tools import public_book
        table = self.vision_table
        state = self._vision_state
        paths = self._vision_paths()
        rows = []
        for iid in table.tree.get_children():
            values = list(table.tree.item(iid, "values"))
            if values and str(values[0]) in ("☑", "☐"):
                values = values[1:]
            book = state["mapping"].get(iid)
            try:
                payload = public_book(book) if book is not None else None
            except AttributeError:
                payload = None
            path = state["row_sources"].get(iid, "")
            rows.append({"iid": iid, "values": values,
                         "tags": list(table.tree.item(iid, "tags") or ()),
                         "book": payload, "checked": iid in table.tree.selection(),
                         "image": paths.index(path) if path in paths else -1})
        return rows

    def _vision_history_payload(self):
        """历史里“完整还原”所需的部分：照片副本、清单原文、匹配结果。"""
        state = self._vision_state
        paths = self._vision_paths()
        token = new_token()
        entries = save_images(self.ctx.paths, token, paths)
        for entry in entries:
            index = int(entry.get("index", -1))
            source = paths[index] if 0 <= index < len(paths) else ""
            entry["books"] = [book.as_dict() for book in state["results"].get(source, [])]
        return {"token": token if entries else "",
                "images": entries,
                "loose": [book.as_dict() for book in state["results"].get("", [])],
                "text": self.vision_text.get("1.0", "end-1c"),
                "rows": self._vision_match_rows(),
                "rotate": int(state["rotate"]),
                "photos": len(paths)}

    def _vision_save_history(self) -> int:
        """识别完成后自动存一条历史：照片副本 + 书名清单 + 原文 + 匹配结果。"""
        rows = self._vision_history_rows()
        if not rows:
            return 0
        names = [os.path.basename(path) for path in self._vision_paths() if path]
        title = "%d 张照片：%s%s" % (len(names), names[0], " 等" if len(names) > 1 else "") \
            if names else "识别结果"
        record_id = save_recognition(self, "image", rows, title=title, source="；".join(names),
                                     payload=self._vision_history_payload())
        if record_id:
            self._vision_state["history_id"] = record_id
        return record_id

    def _vision_touch_history(self) -> None:
        """匹配结束再补写同一条历史，把匹配结果表也存进去。"""
        state = self._vision_state
        record_id = int(state.get("history_id") or 0)
        if not record_id:
            return
        try:
            self.ctx.db.update_recognition(record_id, payload=self._vision_history_payload())
        except Exception as exc:  # noqa: BLE001 - 历史更新失败不影响匹配结果
            log.warning("更新识别历史失败：%s", exc)

    def vision_open_history(self):
        """打开识别历史；加载会替换当前清单，追加则合并到现有清单。"""
        return show_recognition_history(self, "image", on_load=self._vision_load_history,
                                        on_append=lambda record: self._vision_load_history(record, append=True))

    def _vision_load_history(self, record, *, append: bool = False) -> None:
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        books = history_books(record)
        if not books:
            self.toast("这条历史记录里没有书名", "warning")
            return
        payload = record.get("payload") or {}
        state = self._vision_state
        if not append and self._vision_has_results() and not messagebox.askyesno(
                "加载识别历史",
                "从历史记录加载会替换当前的照片、识别清单与匹配表，继续吗？",
                parent=self.root):
            return
        state["history_id"] = 0
        if not append:
            state["detected"] = []
            state["results"] = {}
            state["book_sources"] = {}
            state["recognized_paths"] = []
            state["matched_keys"] = set()
            state["row_iids"] = {}
            state["row_sources"] = {}
            state["paths"] = []
            state["excluded"] = set()
            state["mapping"].clear()
            self.vision_table.clear()
            self._vision_restore_images(payload)
        known = {_vision_text_key(vision_core.books_as_text([book]))
                 for book in state["results"].get("", [])}
        fresh = [book for book in books
                 if _vision_text_key(vision_core.books_as_text([book])) not in known]
        if fresh:
            state["results"].setdefault("", []).extend(fresh)
            self._vision_assign_books("", fresh)
        restored_rows = 0
        missing = 0
        if not append:
            state["rotate"] = int(payload.get("rotate") or 0) % 360
            text = str(payload.get("text") or "")
            if text.strip() and (state["paths"] or not payload.get("images")):
                # 照片恢复成功才用当时的原文（含分组标题）；副本过期时按现有内容重建，
                # 否则会出现「图片 1」分组却没有照片。
                self.vision_text.delete("1.0", "end")
                self.vision_text.insert("1.0", text)
            else:
                self._vision_rebuild_text()
            self._vision_configure_text_tags()
            self._vision_configure_table_tags()
            self._vision_sync_book_table()
            restored_rows = self._vision_restore_matches(payload.get("rows") or ())
            missing = max(0, int(payload.get("photos") or 0) - len(state["paths"]))
        else:
            self._vision_rebuild_text(keep_manual=True)
            self._vision_configure_text_tags()
            self._vision_configure_table_tags()
        self._vision_apply_focus()
        self._vision_refresh_preview()
        self._vision_sync_add_buttons()
        self.vision_status_var.set(
            "%s识别历史：%s（%s）%d 本%s%s%s；可核对后点「开始匹配」。" % (
                "已追加" if append else "已加载", record.get("title") or "未命名",
                time_text(record.get("created_at")), len(books),
                "，%d 张照片" % len(state["paths"]) if state["paths"] else "",
                "，%d 条匹配结果" % restored_rows if restored_rows else "",
                "（%d 张照片副本已过期）" % missing if missing else ""))
        self.toast("已从识别历史恢复 %d 本书名%s" % (
            len(books), "、%d 条匹配结果" % restored_rows if restored_rows else ""),
            "success")

    def _vision_restore_images(self, payload) -> int:
        """把历史里的照片副本放回预览；返回恢复的张数。"""
        from ..title_match import normalize
        state = self._vision_state
        restored = 0
        for entry in payload.get("images") or ():
            stored = store_path(self.ctx.paths, entry.get("file"))
            if not stored or not os.path.isfile(stored):
                continue
            state["paths"].append(stored)
            state["recognized_paths"].append(stored)
            group = []
            for item in entry.get("books") or ():
                title = str(item.get("title") or "").strip()
                if not title:
                    continue
                book = vision_core.DetectedBook(
                    title=title, author=str(item.get("author") or ""),
                    confidence=str(item.get("confidence") or "medium"),
                    source=str(item.get("source") or entry.get("name") or ""))
                group.append(book)
                state["book_sources"][normalize(title)] = stored
                state["detected"].append(book)
            state["results"][stored] = group
            restored += 1
        for item in payload.get("loose") or ():
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            book = vision_core.DetectedBook(
                title=title, author=str(item.get("author") or ""),
                confidence=str(item.get("confidence") or "medium"),
                source=str(item.get("source") or ""))
            state["results"].setdefault("", []).append(book)
            state["detected"].append(book)
        return restored

    def _vision_restore_matches(self, rows) -> int:
        """把历史里的匹配结果表整表放回去（含勾选与可再次入队的书目）。"""
        from ..models import Book
        from ..title_match import normalize, parse_title_list
        table = self.vision_table
        state = self._vision_state
        paths = self._vision_paths()
        table.clear()
        state["mapping"].clear()
        state["matched_keys"].clear()
        state["row_iids"].clear()
        state["row_sources"].clear()
        restored = 0
        for row in rows or ():
            values = list(row.get("values") or ())
            if len(values) < 2:
                continue
            iid = str(row.get("iid") or "")
            if not iid:
                parsed = parse_title_list(str(values[0]))
                if not parsed:
                    continue
                iid = _vision_row_iid(normalize(parsed[0]["title"]))
            table.add(tuple(values), iid=iid, tags=tuple(row.get("tags") or ()))
            parsed = parse_title_list(str(values[0]))
            if parsed:
                key = normalize(parsed[0]["title"])
                state["matched_keys"].add(key)
                state["row_iids"][key] = iid
            index = int(row.get("image", -1))
            if 0 <= index < len(paths):
                state["row_sources"][iid] = paths[index]
            book = row.get("book")
            if isinstance(book, dict) and book.get("id"):
                try:
                    state["mapping"][iid] = Book.from_dict(book)
                except (TypeError, ValueError):
                    pass
            if row.get("checked") and table.exists(iid):
                table.tree.selection_add(iid)
            restored += 1
        state["checks"].sync()
        state.update(total=restored, done=restored)
        return restored

    def _vision_book_text(self) -> str:
        """清单的纯书名内容（以可编辑文本为准，去掉分组标题）。

        用户在清单里增删 / 改正的书名会被「开始匹配」「复制清单」「作为书名清单打开」
        直接采用；分组标题只是视觉分隔，不参与网站检索。
        """
        text = getattr(self, "vision_text", None)
        if text is None or not text.winfo_exists():
            return ""
        lines = []
        for line in text.get("1.0", "end-1c").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("──"):
                continue
            lines.append(line.rstrip())
        return "\n".join(lines)

    def _vision_rebuild_text(self, *, keep_manual: bool = True) -> None:
        """按图片顺序重建清单：每组一行「── 图片 N（颜色） ──」+ 该组书名。

        单张图片不显示分隔标题，保持原来的简洁；多张时用分隔线 + 颜色区分来源。
        keep_manual=False 供删除图片使用：被删图片的书名不重新变成「手动补充」。
        """
        state = self._vision_state
        paths = self._vision_paths()
        multi = len(paths) > 1
        manual = self._vision_manual_text() if keep_manual else []
        lines = []
        if multi:
            for index, path in enumerate(paths, 1):
                books = state["results"].get(path, [])
                lines.append("── 图片 %d：%d 本 ──" % (index, len(books)))
                for book in books:
                    lines.append(vision_core.books_as_text([book]))
        else:
            path = paths[0] if paths else ""
            books = state["results"].get(path)
            if books is None:
                # 有照片时只取这张照片的书名；没有照片时才取“无来源”那一组。
                books = [] if paths else state["results"].get("", [])
            for book in books:
                lines.append(vision_core.books_as_text([book]))
        spare = state["results"].get("", []) if paths else []
        if spare:
            # 从识别历史加载（或手工补充）的书名没有对应照片：单独成组，不串进图片分组。
            lines.append("── 历史记录：%d 本 ──" % len(spare))
            lines.extend(vision_core.books_as_text([book]) for book in spare)
        # 手工输入的书名（不在任何 results 里）仍保留在末尾。
        extra = [line for line in manual if line not in lines]
        if extra:
            if multi:
                lines.append("── 手动补充 ──")
            lines.extend(extra)
        text = self.vision_text
        text.configure(state="normal")
        text.delete("1.0", "end")
        for tag in [t for t in text.tag_names() if t.startswith("vision_")]:
            text.tag_remove(tag, "1.0", "end")
        if lines:
            text.insert("1.0", "\n".join(lines))
        text.configure(state="normal")
        # 先配置标签，再按行打上颜色。
        self._vision_configure_text_tags()
        line_no = 1
        if multi:
            for index, path in enumerate(paths, 1):
                header = "%d.0" % line_no
                text.tag_add("vision_header", header, "%d.end" % line_no)
                text.tag_add(self._vision_tag(path), header, "%d.end" % line_no)
                line_no += 1
                for _book in state["results"].get(path, []):
                    text.tag_add(self._vision_tag(path), "%d.0" % line_no, "%d.end" % line_no)
                    line_no += 1
        else:
            path = paths[0] if paths else ""
            for _book in state["results"].get(path, state["results"].get("", [])):
                if path:
                    text.tag_add(self._vision_tag(path), "%d.0" % line_no, "%d.end" % line_no)
                line_no += 1
        self._vision_sync_book_table()
        low = sum(1 for book in state["detected"] if book.confidence == "low")
        self.vision_count_var.set("%d 本%s" % (len(state["detected"]),
                                               "（其中 %d 本置信度低）" % low if low else ""))
        self._vision_sync_add_buttons()
        self._vision_apply_focus()

    # —— 书名清单表格（序号 / 书名 / 作者 / 匹配结果 / 来源照片）——

    def _vision_book_list_rows(self):
        """把隐藏清单的每一行映射成表格行，附来源照片与匹配状态。

        分组标题「── 图片 N ──」显示成分隔行；普通行拆出「书名 / 作者」，
        「匹配结果」取下方 Z-Library 结果表的同名行结果。
        """
        from ..title_match import normalize, parse_title_list
        state = self._vision_state
        paths = self._vision_paths()
        multi = len(paths) > 1
        focus = state.get("focus_path", "")
        status_by_key = {}
        for iid in self.vision_table.tree.get_children():
            wanted = self.vision_table.tree.set(iid, "wanted")
            parsed = parse_title_list(wanted)
            if parsed:
                status_by_key[normalize(parsed[0]["title"])] = (
                    self.vision_table.tree.set(iid, "result"))
        rows = []
        current_path = ""
        number = 0
        for raw in self.vision_text.get("1.0", "end-1c").splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("──"):
                # 分组标题：作为一条不可编辑的分隔行，仍显示来源照片的区隔。
                import re as _re
                found = _re.search(r"图片\s*(\d+)", line)
                group_path = ""
                if found and paths:
                    group_index = int(found.group(1)) - 1
                    if 0 <= group_index < len(paths):
                        group_path = paths[group_index]
                rows.append({"no": "", "title": line, "author": "",
                             "status": "", "photo": "", "path": group_path,
                             "header": True})
                current_path = group_path
                continue
            match = parse_title_list(line)
            item = match[0] if match else {"title": line, "author": ""}
            key = normalize(item["title"])
            path = state["book_sources"].get(key, "") or (current_path if multi else "")
            label = ("图片 %d" % (self._vision_image_index(path) + 1)) if path else "手动 / 历史"
            number += 1
            rows.append({"no": number, "title": item["title"], "author": item["author"],
                         "status": status_by_key.get(key, "待匹配"),
                         "photo": label, "path": path,
                         "tag": self._vision_tag(path) if path else "",
                         "focus": bool(focus and path == focus), "header": False})
        return rows

    def _vision_sync_book_table(self):
        table = getattr(self, "vision_book_table", None)
        if table is None or not table.winfo_exists():
            return
        self._vision_configure_table_tags()
        rows = self._vision_book_list_rows()
        display = []
        for row in rows:
            if row.get("header"):
                display.append({"no": "", "title": row["title"], "author": "",
                                "status": "", "photo": "", "path": row.get("path", ""),
                                "tag": "vision_header", "focus": False})
            else:
                display.append(row)
        table.set_rows(display)

    def _vision_edit_book_row(self, iid, info):
        """双击 / 右键「编辑此行」：改书名与作者，写回隐藏清单后重画表格。"""
        from .widgets import ask_string
        value = info.get("title", "")
        if info.get("author"):
            value += " / " + info["author"]
        updated = ask_string(self.root, "编辑书名", "书名 / 作者（用 / 分隔）：", initial=value)
        if updated is None:
            return
        self._vision_replace_line(info.get("title", ""), info.get("author", ""), updated)

    def _vision_replace_line(self, old_title, old_author, new_line):
        from ..title_match import normalize, parse_title_list
        state = self._vision_state
        old = (old_title + (" / " + old_author if old_author else "")).strip()
        lines = self.vision_text.get("1.0", "end-1c").splitlines()
        replaced = False
        for index, line in enumerate(lines):
            if line.strip() == old:
                lines[index] = new_line.strip()
                replaced = True
                break
        if replaced:
            self.vision_text.delete("1.0", "end")
            self.vision_text.insert("1.0", "\n".join(lines))
            old_key = normalize(old_title)
            source = state["book_sources"].pop(old_key, "")
            parsed = parse_title_list(new_line)
            if parsed:
                state["book_sources"].setdefault(normalize(parsed[0]["title"]), source)
            # 旧书名的匹配结果作废，新书名下次匹配时会重新查。
            old_iid = _vision_row_iid(old_key)
            if self.vision_table.exists(old_iid):
                self.vision_table.delete(old_iid)
            state["matched_keys"].discard(old_key)
            state["row_sources"].pop(old_iid, None)
            state["mapping"].pop(old_iid, None)
        self._vision_configure_text_tags()
        self._vision_sync_book_table()
        self._vision_apply_focus()
        state["checks"].sync()

    def _vision_add_book_row(self):
        """手动补充照片里没认出的书名，并只把新增项加入匹配结果表。

        只改隐藏 Text / 可见表格是不够的：后续识别或刷新会按 results 重建清单，
        手工行会消失；这里同时登记 detected / book_sources，再增量匹配新书名。
        """
        from .widgets import ask_string
        from ..title_match import normalize, parse_title_list
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        value = ask_string(self.root, "添加书名", "书名 / 作者（用 / 分隔，可一次多行）：")
        if value is None or not value.strip():
            return
        parsed = parse_title_list(value)
        if not parsed:
            self.toast("没有可添加的书名", "warning")
            return
        state = self._vision_state
        paths = self._vision_paths()
        source_path = state.get("focus_path") or (paths[0] if paths else "")
        existing = {_vision_text_key(line) for line in
                    self.vision_text.get("1.0", "end-1c").splitlines() if line.strip()}
        lines = [line.strip() for line in
                 self.vision_text.get("1.0", "end-1c").splitlines() if line.strip()]
        additions = []
        for item in parsed:
            line = str(item["text"]).strip()
            key = _vision_text_key(line)
            if not key or key in existing:
                continue
            existing.add(key)
            lines.append(line)
            book = vision_core.DetectedBook(title=str(item["title"]).strip(),
                                            author=str(item["author"]).strip(),
                                            confidence="high", source="manual")
            state["detected"].append(book)
            if source_path:
                state["book_sources"].setdefault(normalize(item["title"]), source_path)
            additions.append({"title": book.title, "author": book.author, "text": line,
                              "line": 0, "path": source_path})
        if not additions:
            self.toast("这些书名已经在清单里了", "info")
            return
        self.vision_text.delete("1.0", "end")
        self.vision_text.insert("1.0", "\n".join(lines))
        self._vision_configure_text_tags()
        self._vision_sync_book_table()
        self._vision_apply_focus()
        self._vision_sync_add_buttons()
        self.vision_count_var.set("%d 本" % len(self._vision_items()))
        self.toast("已添加 %d 本，正在自动匹配…" % len(additions), "success")
        self.vision_start_match(items=additions, force=True)

    def _vision_delete_book_rows(self, iids):
        """右键删除表格行：隐藏清单、results、detected、匹配表一起同步移除。"""
        from ..title_match import normalize, parse_title_list
        if self._vision_busy():
            return
        table = self.vision_book_table
        wanted = []
        for iid in iids:
            info = table.row_info(iid)
            if info.get("title"):
                wanted.append(info["title"] + (" / " + info["author"] if info["author"] else ""))
        if not wanted:
            return
        keys = {_vision_text_key(line) for line in wanted}
        state = self._vision_state
        # 分组标题只在对应组还有书时保留。
        kept = []
        pending_header = ""
        for line in self.vision_text.get("1.0", "end-1c").splitlines():
            stripped = line.strip()
            if stripped.startswith("──"):
                pending_header = stripped
                continue
            if _vision_text_key(stripped) in keys or not stripped:
                continue
            if pending_header:
                kept.append(pending_header)
                pending_header = ""
            kept.append(stripped)
        self.vision_text.delete("1.0", "end")
        self.vision_text.insert("1.0", "\n".join(kept))
        state["detected"] = [b for b in state["detected"]
                             if _vision_text_key(vision_core.books_as_text([b])) not in keys]
        for path, books in list(state["results"].items()):
            left = [b for b in books
                    if _vision_text_key(vision_core.books_as_text([b])) not in keys]
            if left:
                state["results"][path] = left
            else:
                state["results"].pop(path, None)
                state["recognized_paths"] = [p for p in state["recognized_paths"] if p != path]
        for wanted_text in wanted:
            parsed = parse_title_list(wanted_text)
            if parsed:
                key = normalize(parsed[0]["title"])
                state["book_sources"].pop(key, None)
                state["matched_keys"].discard(key)
                iid = _vision_row_iid(key)
                if self.vision_table.exists(iid):
                    self.vision_table.delete(iid)
                state["row_sources"].pop(iid, None)
                state["mapping"].pop(iid, None)
        self._vision_configure_text_tags()
        self._vision_sync_book_table()
        self._vision_apply_focus()
        state["checks"].sync()
        self._vision_sync_add_buttons()
        self.toast("已删除 %d 条书名" % len(wanted), "success")

    def _vision_manual_text(self) -> List[str]:
        """当前清单里不由任何图片 results 提供的行（用户手工补充）。"""
        state = self._vision_state
        known = {}
        for path, books in state["results"].items():
            for book in books:
                known[_vision_text_key(vision_core.books_as_text([book]))] = path
        current = self.vision_text.get("1.0", "end-1c").splitlines()
        return [line.strip() for line in current
                if line.strip() and not line.strip().startswith("──")
                and _vision_text_key(line) not in known]

    def vision_copy_list(self) -> None:
        text = self._vision_book_text()
        if not text:
            self.toast("书名清单还是空的", "warning")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.toast("已复制书名清单（不含分组标题）", "success")

    def vision_open_title_list(self) -> None:
        """把识别结果交给已有的「按书名清单批量匹配」窗口，便于单独编辑 / 暂存。"""
        self.import_title_list(initial_text=self._vision_book_text())

    # —— Z-Library 逐条匹配 ——

    def _vision_items(self):
        """把可编辑清单（含手工增删）转成匹配条目，并附上来源照片路径。"""
        from ..title_match import normalize, parse_title_list
        state = self._vision_state
        items = parse_title_list(self._vision_book_text())
        for item in items:
            key = normalize(item["title"])
            item["path"] = state["book_sources"].get(key, "")
        return items

    def vision_start_match(self, *, incremental: bool = False,
                           items: Optional[List[Dict[str, Any]]] = None,
                           force: bool = False) -> None:
        """按清单匹配；incremental=True 时保留已有结果，只查新增书名。

        items/force 供「右键重新匹配」使用：只重查指定的书名（可含已匹配、
        用户改正过的），每条先删掉旧结果行，不重跑整张清单。
        """
        from ..title_match import normalize

        state = self._vision_state
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        selected = items is not None
        items = list(items) if items is not None else self._vision_items()
        if not items:
            self.toast("书名清单为空；请先 AI 识别或手动输入书名", "warning")
            return
        table = self.vision_table
        row_iids = state["row_iids"]
        if selected or force:
            # 只清理被重新匹配的这些行，其它结果原样保留。
            for item in items:
                key = normalize(item["title"])
                iid = _vision_row_iid(key)
                if table.exists(iid):
                    table.delete(iid)
                state["matched_keys"].discard(key)
                state["row_sources"].pop(iid, None)
                state["mapping"].pop(iid, None)
                state["row_iids"].pop(key, None)
                row_iids.pop(key, None)
        elif incremental:
            items = [item for item in items
                     if normalize(item["title"]) not in state["matched_keys"]]
            if not items:
                self.vision_status_var.set("新增书名已经在匹配结果里；没有需要重复查找的条目。")
                return
        else:
            table.clear()
            state["mapping"].clear()
            state["row_sources"].clear()
            state["matched_keys"] = set()
            row_iids.clear()
        self._vision_configure_table_tags()
        state["cancel"] = threading.Event()
        cancel = state["cancel"]
        state["match_id"] += 1
        match_id = state["match_id"]
        for item in items:
            key = normalize(item["title"])
            iid = _vision_row_iid(key)
            row_iids[key] = iid
            state["matched_keys"].add(key)
            state["row_sources"][iid] = item.get("path", "")
            wanted = item["title"] + (" / " + item["author"] if item["author"] else "")
            # 分组标题行：多张图片时在每组第一行前插入可识别的浅色分隔线。
            tag = (self._vision_tag(item["path"]) if item.get("path") else ())
            values = (wanted, "等待", "", "", "", "", "", "")
            if table.exists(iid):
                table.set(iid, values)
                if tag:
                    table.tree.item(iid, tags=(tag,))
            else:
                table.add(values, iid=iid, tags=(tag,) if tag else ())
        self._vision_apply_focus()
        state["checks"].sync()
        state.update(total=len(items), done=0, found=0)
        self._vision_set_busy(True)
        self.vision_status_var.set("%s正在逐本查找 0 / %d…（每条之间稍作间隔，避免给网站压力）" % (
            "重新匹配：" if selected else "继续添加：" if incremental else "", len(items)))
        preference = ["EPUB"] + list(self.ctx.settings.format_preference or [])

        def work():
            from ..title_match import match_titles
            return match_titles(items, lambda title: self.ctx.search.search(title, page=1).books,
                                group=lambda found: self.ctx.search.group_versions(found, preference),
                                cancel=cancel,
                                progress=lambda index, item: self.post_to_ui(
                                    "_vision_progress", (match_id, _vision_row_iid(normalize(item["title"])), item)))

        def finished(results):
            if match_id != self._vision_state["match_id"]:
                return
            self._vision_set_busy(False)
            count = lambda *kinds: sum(1 for result in results if result["status"] in kinds)
            self.vision_status_var.set("%s%s完成 %d / %d：一致 %d 本（已勾选），请核对 %d 本，未找到或出错 %d 条。"
                                       % ("已停止，" if cancel.is_set() else "",
                                          "重新匹配" if selected else "", state["done"], state["total"],
                                          count("found"), count("guess"), count("missing", "error")))
            state["checks"].sync()
            self._vision_sync_book_table()
            self._vision_touch_history()

        def failed(exc):
            if match_id != self._vision_state["match_id"]:
                return
            self._vision_set_busy(False)
            self.vision_status_var.set("匹配中断：%s" % exc)

        self.run_async(work, on_done=finished, on_error=failed,
                       name="图片找书匹配", silent_error=True)

    def _vision_progress(self, payload) -> None:
        """后台每匹配完一条，通过事件队列回到主线程更新一行。"""
        state = getattr(self, "_vision_state", None)
        if not state or not self.vision_table.frame.winfo_exists():
            return
        match_id, iid, item = payload
        if match_id != state["match_id"]:
            return
        table = self.vision_table
        book = item.get("book")
        values = (item["title"] + (" / " + item["author"] if item.get("author") else ""),
                  self.VISION_STATUS.get(item["status"], item["status"]))
        if book is not None:
            versions = item.get("versions") or [book]
            extension = book.display_extension + (" +%d" % (len(versions) - 1) if len(versions) > 1 else "")
            values += (book.title, book.author, normalize_year(book.year), extension,
                       book.filesize_string or human_size(book.filesize), item.get("note", ""))
            state["mapping"][iid] = book
        else:
            values += ("", "", "", "", "", item.get("note", ""))
        if table.exists(iid):
            table.set(iid, values)
            path = state["row_sources"].get(iid, "")
            focused = bool(state["focus_path"] and path == state["focus_path"]
                           and len(self._vision_paths()) > 1)
            group_tag = ((self._vision_tag(path, focus=focused),) if path else ())
            table.tree.item(iid, tags=group_tag)
            if item["status"] == "found":
                state["found"] += 1
                table.tree.selection_add(iid)
                state["checks"].sync()
        state["done"] += 1
        self.vision_status_var.set("正在逐本查找 %d / %d…" % (state["done"], state["total"]))
        self._vision_sync_book_table()

    def vision_stop(self) -> None:
        state = self._vision_state
        state["cancel"].set()
        self.vision_status_var.set("正在停止；已完成的匹配结果会保留。")

    def _vision_selected_books(self):
        state = self._vision_state
        return [state["mapping"][iid] for iid in self.vision_table.selected() if iid in state["mapping"]]

    def vision_enqueue(self, planned: bool) -> None:
        books = self._vision_selected_books()
        if not books:
            self.toast("请先勾选匹配结果里的书目；「请核对」的行需确认后再下载", "warning")
            return
        added = self.add_books_to_queue(books, source="manual", parent=self.root, planned=planned)
        self.vision_status_var.set("本次新增 %d 本%s；下载队列可查看进度。" %
                                   (added, "到待开始队列" if planned else "到下载队列"))

    def vision_stage(self) -> None:
        books = self._vision_selected_books()
        if not books:
            self.toast("请先勾选匹配结果里的书目", "warning")
            return
        self.stage_books(books)
        self.toast("已暂存 %d 本到跨页清单" % len(books), "success")

    # —— 配置与退出 ——

    def vision_test_connection(self) -> None:
        if not self.ctx.vision.has_api_key():
            self.toast("请先填写 API Key，再测试连接", "warning")
            return
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        self.vision_status_var.set("正在测试 AI 接口（只发一条文字消息，不上传图片）…")

        def done(message):
            self.vision_status_var.set(message)
            self.toast(message, "success")

        def failed(exc):
            message = "AI 连接测试失败：%s" % exc
            self.vision_status_var.set(message)
            self.toast(message, "warning")

        self.run_async(self.ctx.vision.test_connection, on_done=done, on_error=failed,
                       name="测试 AI 连接", silent_error=True)

    # —— 匹配结果表右键（含没有匹配结果的书名）——

    def _vision_selected_match_items(self):
        """从结果表勾选行（或右键行）取当前显示的书名 / 作者，供重新匹配使用。"""
        from ..title_match import normalize, parse_title_list
        tree = self.vision_table.tree
        rows = [iid for iid in tree.selection() if tree.exists(iid)]
        if not rows:
            focus = tree.focus()
            rows = [focus] if focus and tree.exists(focus) else []
        items, seen = [], set()
        for iid in rows:
            # 按列名取，避免「等待」阶段 add() 与 set() 的列数差异导致错位。
            wanted = tree.set(iid, "wanted")
            parsed = parse_title_list(wanted)
            if not parsed:
                continue
            title = parsed[0]["title"]
            key = normalize(title)
            if not key or key in seen:
                continue
            seen.add(key)
            items.append({"title": title, "author": parsed[0]["author"],
                          "text": wanted, "line": 0,
                          "path": self._vision_state["row_sources"].get(iid, "")})
        return items

    def _vision_rematch_selected(self):
        """「重新匹配」：只重查右键 / 勾选行当前的书名，用户改正后随时可再查。"""
        items = self._vision_selected_match_items()
        if not items:
            self.toast("请先勾选或指向要重新匹配的行", "warning")
            return
        self.vision_start_match(items=items, force=True)

    def _vision_edit_and_rematch(self):
        """右键「编辑书名后重新匹配」：改完立即只重查这一条，并同步清单。"""
        from .widgets import ask_string
        items = self._vision_selected_match_items()
        if not items:
            self.toast("请先指向要编辑的行", "warning")
            return
        item = items[0]
        initial = item["title"] + (" / " + item["author"] if item["author"] else "")
        updated = ask_string(self.root, "编辑书名并重新匹配",
                             "书名 / 作者（用 / 分隔）：", initial=initial)
        if updated is None or not updated.strip():
            return
        from ..title_match import normalize, parse_title_list
        parsed = parse_title_list(updated.strip())
        if not parsed:
            self.toast("书名不能为空", "warning")
            return
        new_title = parsed[0]["title"]
        new_author = parsed[0]["author"]
        old_key = normalize(item["title"])
        # 同步隐藏清单里的书名（存在才改；不在则追加），保证「开始匹配」也用新书名。
        lines = self.vision_text.get("1.0", "end-1c").splitlines()
        found = False
        for index, line in enumerate(lines):
            check = parse_title_list(line)
            if check and normalize(check[0]["title"]) == old_key:
                lines[index] = updated.strip()
                found = True
                break
        if not found:
            lines.append(updated.strip())
        self.vision_text.delete("1.0", "end")
        self.vision_text.insert("1.0", "\n".join(lines))
        state = self._vision_state
        source = state["book_sources"].pop(old_key, "")
        state["book_sources"].setdefault(normalize(new_title), source)
        # 清掉旧行，再用新书名重新检索这一条。
        old_iid = _vision_row_iid(old_key)
        if self.vision_table.exists(old_iid):
            self.vision_table.delete(old_iid)
        state["matched_keys"].discard(old_key)
        state["row_sources"].pop(old_iid, None)
        state["mapping"].pop(old_iid, None)
        state["row_iids"].pop(old_key, None)
        self._vision_configure_text_tags()
        self._vision_sync_book_table()
        self.vision_start_match(items=[{"title": new_title, "author": new_author,
                                        "text": updated.strip(), "line": 0,
                                        "path": source}], force=True)

    def _vision_result_context(self, event=None):
        """结果表右键：有 Book 的行沿用通用菜单，没匹配结果的行给书名级菜单。"""
        tree = self.vision_table.tree
        if event is not None and getattr(event, "type", "") == "3":
            if tree.identify_region(event.x, event.y) in ("heading", "separator"):
                return None
            iid = tree.identify_row(event.y)
        else:
            iid = tree.focus()
        if not iid:
            return None
        state = self._vision_state
        if iid in state["mapping"]:
            return None          # 通用书目菜单已经处理（详见 _book_context_menu）
        if iid not in tree.selection():
            tree.selection_set(iid)
        tree.focus(iid)
        values = tree.item(iid, "values")
        wanted = tree.set(iid, "wanted")
        if not wanted and len(values) > 1:
            wanted = values[1]
        from ..title_match import parse_title_list
        parsed = parse_title_list(wanted)
        title = parsed[0]["title"] if parsed else wanted
        author = parsed[0]["author"] if parsed else ""
        from ..models import Book
        book = Book(title=title, author=author)
        menu = getattr(self.vision_table, "vision_menu", None)
        if menu is None:
            menu = self.vision_table.vision_menu = tk.Menu(tree, tearoff=False)
        menu.delete(0, "end")
        self._vision_append_selection_commands(menu, books=False)

        def copy(value, label):
            if not value:
                self.toast("没有可复制的内容", "warning")
                return
            self.root.clipboard_clear()
            self.root.clipboard_append(value)
            self.toast("已复制%s" % label, "success")

        menu.add_command(label="复制书名", command=lambda: copy(title, "书名"),
                         state="normal" if title else "disabled")
        menu.add_command(label="复制照片书名", command=lambda: copy(wanted, "照片书名"),
                         state="normal" if wanted else "disabled")
        menu.add_command(label="复制作者", command=lambda: copy(author, "作者"),
                         state="normal" if author else "disabled")
        menu.add_command(label="复制整行", command=lambda: copy(
            "\t".join(str(v) for v in values), "整行"))
        menu.add_separator()
        menu.add_command(label="打开豆瓣链接", command=lambda: self.open_douban_page(book),
                         state="normal" if title else "disabled")
        menu.add_command(label="按书名搜索", command=lambda: self.search_by_book_title(book),
                         state="normal" if title else "disabled")
        menu.add_separator()
        menu.add_command(label="重新匹配选中书名", command=self._vision_rematch_selected,
                         state="normal" if title and not self._vision_busy() else "disabled")
        menu.add_command(label="编辑书名后重新匹配…",
                         command=self._vision_edit_and_rematch,
                         state="normal" if title and not self._vision_busy() else "disabled")
        menu.add_separator()
        menu.add_command(label="删除选中结果", command=self._vision_delete_selected_results)
        menu.add_command(label="取消选择", command=lambda: tree.selection_remove(
            *tree.selection()))
        try:
            x = getattr(event, "x_root", tree.winfo_rootx() + 40)
            y = getattr(event, "y_root", tree.winfo_rooty() + 40)
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()
        return "break"

    @staticmethod
    def _select_settings_tab(host, title: str) -> None:
        notebook = getattr(host, "settings_notebook", None)
        if notebook is None:
            return
        for tab_id in notebook.tabs():
            if notebook.tab(tab_id, "text") == title:
                notebook.select(tab_id)
                return

    def vision_open_settings(self) -> None:
        self.show_page("settings")
        self._select_settings_tab(self, "AI 识别")

    def vision_close(self) -> None:
        """程序退出：停止后台匹配、丢弃图片引用、清理剪贴板临时图片。"""
        state = getattr(self, "_vision_state", None)
        if state is None:
            return
        state["cancel"].set()
        state["recognize_id"] += 1
        state["match_id"] += 1
        state["photo"] = None
        preview = state.get("preview") or state.get("hover")
        if preview is not None:
            preview.close()
        restore = state.pop("_panes_restore", None)
        if restore:
            try:
                self.root.after_cancel(restore)
            except (tk.TclError, ValueError):
                pass
        for path in list(state.get("temp_files", ())):
            try:
                if os.path.isfile(path):
                    os.remove(path)
            except OSError:
                pass
        state["temp_files"] = []
