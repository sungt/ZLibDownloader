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
from tkinter import filedialog, ttk
from typing import Any, Dict, List

from .. import vision as vision_core
from ..logs import log
from ..models import normalize_year
from ..netutil import human_size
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
        left = self.vision_preview_frame = ttk.LabelFrame(body, text="照片预览", padding=8)
        body.add(left, weight=0)
        preview_box = ttk.Frame(left)
        preview_box.pack(fill="both", expand=True)
        self.vision_preview_canvas = tk.Canvas(preview_box, width=300, height=320, highlightthickness=0,
                                               borderwidth=0, cursor="hand2")
        preview_scroll = ttk.Scrollbar(preview_box, orient="vertical",
                                        command=self.vision_preview_canvas.yview)
        self.vision_preview_canvas.configure(yscrollcommand=preview_scroll.set)
        self.vision_preview_canvas.pack(side="left", fill="both", expand=True)
        preview_scroll.pack(side="right", fill="y")
        self.vision_preview_hint = tk.StringVar(master=self.root, value="支持 JPG / PNG / WebP 等；宽幅书架照会自动切分")
        ttk.Label(left, textvariable=self.vision_preview_hint, style="Muted.TLabel",
                  wraplength=240, justify="left").pack(fill="x", pady=(6, 0))
        ttk.Label(left, text=(
            "每张缩略图左上角勾选框决定「AI 识别书名」时是否识别该张（可只选一张或几张）；"
            "右上角 × 删除该张；点图片本身放大并聚焦它对应的识别结果。"
            "清单与结果表按照片分组、用不同颜色标出，聚焦的照片颜色更醒目。"),
            style="Muted.TLabel", wraplength=240, justify="left").pack(fill="x", pady=(6, 0))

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
        self.vision_text = tk.Text(text_frame, height=7, wrap="none", undo=False)
        self.vision_text.grid(row=0, column=0, sticky="nsew")
        text_scroll = ttk.Scrollbar(text_frame, orient="vertical", command=self.vision_text.yview)
        text_scroll.grid(row=0, column=1, sticky="ns")
        self.vision_text.configure(yscrollcommand=text_scroll.set)
        self._vision_configure_text_tags()
        on_theme_change(self._vision_configure_text_tags)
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
        ttk.Label(parent, textvariable=self.vision_status_var, style="Muted.TLabel",
                  wraplength=920, justify="left").pack(anchor="w", fill="x", pady=(8, 0))
        state["_panes_restore"] = self.root.after(80, self._vision_restore_panes)
        body.bind("<ButtonRelease-1>", self._vision_save_panes, add="+")
        right.bind("<ButtonRelease-1>", self._vision_save_panes, add="+")
        parent.bind("<Configure>", self._vision_fit_panes, add="+")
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
        """结果表：同一张照片的书目行用同一种浅色底 + 彩色左边框感，聚焦行更亮。"""
        tree = getattr(getattr(self, "vision_table", None), "tree", None)
        if tree is None or not tree.winfo_exists():
            return
        dark = sum(int(P["bg"].lstrip("#")[i:i + 2], 16) for i in (0, 2, 4)) < 360
        for path in self._vision_paths():
            color, tint = self._vision_image_palette(path)
            tree.tag_configure(self._vision_tag(path), foreground=color,
                               background=tint if not dark else P["accent_soft"])
            tree.tag_configure(self._vision_tag(path, focus=True), foreground=color,
                               background=P["accent_soft_hover"] if not dark else P["accent_border"],
                               font=(FONT, self._vision_font_size, "bold"))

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
                self.vision_body_panes.sashpos(0, max(180, min(width, total - 360)))
                height = max(1, self.vision_right_panes.winfo_height())
                self.vision_right_panes.sashpos(0, max(90, int(height * ratio)))
            except (tk.TclError, ValueError):
                pass
        self.root.after_idle(apply)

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
            self.vision_clear(message="已清空旧结果；新图片已加入。")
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
        if text is not None and text.winfo_exists():
            for tag in text.tag_names():
                if tag.startswith("vision_focus_"):
                    text.tag_remove(tag, "1.0", "end")
            focus = self._vision_state.get("focus_path")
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
                        if t not in (self._vision_tag(path), self._vision_tag(path, focus=True))]
                tags.append(self._vision_tag(path, focus=bool(
                    self._vision_state["focus_path"] and path == self._vision_state["focus_path"])))
                tree.item(iid, tags=tuple(tags))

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

    def _vision_delete_selected_results(self) -> None:
        """删除结果表里勾选行对应的书名（清单、匹配表同步移除）。"""
        state = self._vision_state
        rows = [iid for iid in self.vision_table.selected() if self.vision_table.exists(iid)]
        if not rows:
            self.toast("请先在匹配结果表里勾选要删除的行", "warning")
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

    def vision_clear(self, *, message: str = "已清空；可以重新选择图片") -> None:
        state = self._vision_state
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
        self.vision_count_var.set("0 本")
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
            title_key = normalize(text)
            state["book_sources"].setdefault(title_key, path)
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
            books = state["results"].get(path, state["results"].get("", []))
            for book in books:
                lines.append(vision_core.books_as_text([book]))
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
        low = sum(1 for book in state["detected"] if book.confidence == "low")
        self.vision_count_var.set("%d 本%s" % (len(state["detected"]),
                                               "（其中 %d 本置信度低）" % low if low else ""))
        self._vision_sync_add_buttons()
        self._vision_apply_focus()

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

    def vision_start_match(self, *, incremental: bool = False) -> None:
        """按清单匹配；incremental=True 时保留已有结果，只查新增书名。"""
        from ..title_match import normalize

        state = self._vision_state
        if self._vision_busy():
            self.toast("正在处理当前任务，请先停止", "warning")
            return
        items = self._vision_items()
        if not items:
            self.toast("书名清单为空；请先 AI 识别或手动输入书名", "warning")
            return
        table = self.vision_table
        row_iids = state["row_iids"]
        if incremental:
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
            values = (wanted, "等待", "", "", "", "", "", "", "")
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
            "继续添加：" if incremental else "", len(items)))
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
            self.vision_status_var.set("%s完成 %d / %d：一致 %d 本（已勾选），请核对 %d 本，未找到或出错 %d 条。"
                                       % ("已停止，" if cancel.is_set() else "", state["done"], state["total"],
                                          count("found"), count("guess"), count("missing", "error")))
            state["checks"].sync()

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
            focused = bool(state["focus_path"] and path == state["focus_path"])
            group_tag = ((self._vision_tag(path, focus=focused),) if path else ())
            table.tree.item(iid, tags=group_tag)
            if item["status"] == "found":
                state["found"] += 1
                table.tree.selection_add(iid)
                state["checks"].sync()
        state["done"] += 1
        self.vision_status_var.set("正在逐本查找 %d / %d…" % (state["done"], state["total"]))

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
