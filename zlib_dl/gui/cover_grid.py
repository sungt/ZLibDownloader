# -*- coding: utf-8 -*-
"""封面网格视图：把当前书目列表（搜索 / 收录 / 书库）以封面墙展示，双击打开详情。

背景（评审 §4.2）：封面已经缓存在本地（cache.CoverCache），但只有列表 + 悬浮大图，
挑书时看封面比看文字快得多。这里复用同一份缓存，不额外联网下载。

线程规则：封面读取在后台线程池，主线程只创建 PhotoImage 并贴到 Canvas。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Any, Dict, List, Tuple

from ..logs import log
from .widgets import action_button

try:
    from PIL import Image, ImageTk
    HAVE_PIL = True
except Exception:  # 没有 Pillow 时只提示，不影响列表
    HAVE_PIL = False

TILE_WIDTH = 132
TILE_HEIGHT = 190
TILE_PAD = 10
MAX_TILES = 300          # 一次最多渲染这么多张，避免大列表卡界面


class CoverGridMixin:
    def show_cover_grid(self, table_name: str, books: List[Tuple[str, Any]], title: str) -> None:
        """books 是 [(iid, Book), ...]；Book 至少要有 cover 与 title。"""
        if not HAVE_PIL:
            self.toast("缺少 Pillow，无法显示封面网格", "warning")
            return
        entries = [(iid, book) for iid, book in books if book is not None][:MAX_TILES]
        if not entries:
            self.toast("当前列表没有可显示封面的书", "info")
            return
        dialog = tk.Toplevel(self.root)
        dialog.title("封面墙 - " + title)
        dialog.transient(self.root)
        dialog.minsize(720, 460)
        if not self._restore_dialog_geometry(dialog, getattr(self.ctx.settings, "cover_grid_geometry", "")):
            dialog.geometry("980x680")

        header = ttk.Frame(dialog, padding=(14, 12, 14, 6))
        header.pack(fill="x")
        ttk.Label(header, text=title, style="Heading.TLabel").pack(side="left")
        self.grid_status = tk.StringVar(master=dialog, value="正在加载封面…")
        ttk.Label(header, textvariable=self.grid_status, style="Muted.TLabel").pack(side="left", padx=12)
        action_button(header, text="关闭", command=dialog.destroy).pack(side="right")

        outer = ttk.Frame(dialog)
        outer.pack(fill="both", expand=True, padx=10, pady=(0, 10))
        canvas = tk.Canvas(outer, highlightthickness=0, borderwidth=0)
        scrollbar = ttk.Scrollbar(outer, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        canvas.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        inner = ttk.Frame(canvas)
        window = canvas.create_window(0, 0, anchor="nw", window=inner)

        state: Dict[str, Any] = {"refs": {}, "items": {}, "columns": 0, "cells": []}
        grid_status = self.grid_status  # 每个弹窗使用自己的状态，允许同时打开多个封面墙。

        def reflow(width):
            tile_width = max(TILE_WIDTH, round(132 * getattr(self, '_ui_scale', 1))) + TILE_PAD + 8
            columns = max(1, int(width) // tile_width)
            if columns == state["columns"]:
                return
            position = canvas.yview()[0]
            state["columns"] = columns
            for index, cell in enumerate(state["cells"]):
                row, column = divmod(index, columns)
                cell.grid_configure(row=row, column=column)
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.yview_moveto(position)

        def on_inner_configure(event=None):
            canvas.configure(scrollregion=canvas.bbox("all"))
            _sync_scrollbar()

        def on_canvas_configure(event):
            canvas.itemconfigure(window, width=event.width)
            reflow(event.width)
            _sync_scrollbar()

        def _sync_scrollbar():
            need = inner.winfo_reqheight() > canvas.winfo_height()
            if need and not scrollbar.winfo_ismapped():
                scrollbar.pack(side="right", fill="y")
            elif not need and scrollbar.winfo_ismapped():
                scrollbar.pack_forget()

        def on_wheel(event):
            if not canvas.winfo_exists():
                return
            if inner.winfo_reqheight() <= canvas.winfo_height():
                return
            delta = -1 if getattr(event, "delta", 0) > 0 else 1
            if getattr(event, "num", None) == 4:
                delta = -1
            elif getattr(event, "num", None) == 5:
                delta = 1
            canvas.yview_scroll(delta, "units")
            return "break"

        inner.bind("<Configure>", on_inner_configure, add="+")
        canvas.bind("<Configure>", on_canvas_configure, add="+")
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            canvas.bind(sequence, on_wheel, add="+")
            inner.bind(sequence, on_wheel, add="+")

        # 初始列数使用期望宽度；收到 Configure 后按画布实际宽度重排。
        columns = max(1, 900 // (TILE_WIDTH + TILE_PAD + 8))
        tiles: List[Tuple[str, tk.Label, tk.Label]] = []
        for index, (iid, book) in enumerate(entries):
            row, column = divmod(index, columns)
            cell = ttk.Frame(inner, padding=4)
            state["cells"].append(cell)
            cell.grid(row=row, column=column, padx=TILE_PAD // 2, pady=TILE_PAD // 2, sticky="n")
            placeholder = tk.Label(cell, text="无封面", width=16, height=8, anchor="center",
                                   relief="solid", borderwidth=1)
            placeholder.pack()
            name = str(getattr(book, "title", "") or getattr(book, "id", ""))
            caption = ttk.Label(cell, text=_shorten(name, 16), wraplength=TILE_WIDTH, justify="center",
                                style="Muted.TLabel")
            caption.pack(pady=(4, 0))
            tiles.append((iid, placeholder, caption))
            for widget in (placeholder, caption):
                widget.configure(cursor="hand2")
                widget.bind("<Button-1>", lambda event, key=iid: _select(key))
                widget.bind("<Double-Button-1>", lambda event, key=iid: _open(key))
                # 供测试与键盘操作调用：Tk 的 event_generate 不接受 Double 修饰符
                widget._zlib_open = lambda key=iid: _open(key)
                widget._zlib_select = lambda key=iid: _select(key)
        state["items"] = {iid: book for iid, book in entries}
        state["selected"] = ""

        def _select(iid: str) -> None:
            state["selected"] = iid
            for key, placeholder, _caption in tiles:
                try:
                    placeholder.configure(highlightthickness=2 if key == iid else 0,
                                          highlightbackground="#2f6f7e", highlightcolor="#2f6f7e")
                except tk.TclError:
                    pass

        def _open(iid: str) -> None:
            book = state["items"].get(iid)
            if book is not None:
                self.show_book_detail_dialog(book)

        def work():
            loaded = []
            for iid, book in entries:
                cover = str(getattr(book, "cover", "") or "")
                if not cover:
                    continue
                try:
                    path = self.ctx.covers.get(cover)
                except Exception as exc:  # noqa: BLE001 - 单张失败不影响其它
                    log.debug("封面下载失败：%s", exc)
                    continue
                if path:
                    loaded.append((iid, path))
            return loaded

        def done(loaded):
            if not dialog.winfo_exists():
                return
            applied = 0
            for iid, path in loaded or []:
                target = next((placeholder for key, placeholder, _c in tiles if key == iid), None)
                if target is None:
                    continue
                try:
                    with Image.open(path) as source:
                        image = source.copy()
                    image.thumbnail((TILE_WIDTH, TILE_HEIGHT))
                    photo = ImageTk.PhotoImage(image, master=dialog)
                except Exception as exc:  # noqa: BLE001
                    log.debug("封面缩略图失败：%s", exc)
                    continue
                state["refs"][iid] = photo      # 必须保留引用
                if target.winfo_exists():
                    target.configure(image=photo, text="", width=0, height=0)
                    applied += 1
            grid_status.set("共 %d 本，%d 本有封面；单击选中、双击打开详情" % (len(entries), applied))

        self.run_async(work, on_done=done, name="加载封面", silent_error=True)

        geometry_state = {"value": ""}

        def remember_geometry(event):
            if event.widget is dialog:
                geometry_state["value"] = dialog.geometry()

        def save_geometry():
            value = geometry_state["value"]
            if value and value != getattr(self.ctx.settings, "cover_grid_geometry", ""):
                self.ctx.settings.cover_grid_geometry = value
                try:
                    self.ctx.config_manager.save(self.ctx.settings)
                except OSError as exc:
                    log.warning("保存封面墙尺寸失败：%s", exc)

        def close():
            save_geometry()
            dialog.destroy()

        dialog.bind("<Configure>", remember_geometry, add="+")
        dialog.bind("<Destroy>", lambda event: save_geometry() if event.widget is dialog else None, add="+")
        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.bind("<Escape>", lambda event: close())
        self._cover_grid_state = state


def _shorten(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"
