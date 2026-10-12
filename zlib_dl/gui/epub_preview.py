# -*- coding: utf-8 -*-
"""EPUB 本地预览窗口：封面、元数据、目录与章节正文，支持书内搜索。

背景（评审 §4.1）：双击书库文件只能调系统默认阅读器；没装阅读器或默认程序绑错时，
用户只想“先看一眼”却要先离开程序。这里用只读解析给出封面、简介、目录和正文，
不改变文件、不联网。

线程规则：解析与读图都在后台线程（run_async），界面线程只做渲染；
大书只读目录（不读正文），点开某一章时才加载该章文本。
"""
from __future__ import annotations

import io
import os
import tkinter as tk
from tkinter import ttk

from ..logs import log
from .widgets import DataTable, action_button


class EpubPreviewMixin:
    def _build_epub_preview_dialog(self, path: str, title: str = "") -> None:
        """打开 EPUB 预览窗口；path 是本地文件。"""
        from ..epub_reader import load_preview
        dialog = tk.Toplevel(self.root)
        dialog.title("预览 - " + (title or os.path.basename(path)))
        dialog.transient(self.root)
        dialog.minsize(820, 520)
        if not self._restore_dialog_geometry(dialog, getattr(self.ctx.settings, "epub_preview_geometry", "")):
            dialog.geometry("1000x680")

        header = ttk.Frame(dialog, padding=(14, 12, 14, 6))
        header.pack(fill="x")
        self.preview_title = tk.StringVar(master=dialog, value=title or os.path.basename(path))
        ttk.Label(header, textvariable=self.preview_title, style="Heading.TLabel").pack(anchor="w")
        self.preview_meta = tk.StringVar(master=dialog, value="正在解析…")
        ttk.Label(header, textvariable=self.preview_meta, style="Muted.TLabel", wraplength=900,
                  justify="left").pack(anchor="w", pady=(4, 0))

        body = ttk.PanedWindow(dialog, orient="horizontal")
        body.pack(fill="both", expand=True, padx=14, pady=(0, 6))

        left = ttk.Frame(body)
        cover_label = ttk.Label(left, text="封面加载中…", anchor="center", width=26)
        cover_label.pack(fill="x", pady=(0, 8))
        ttk.Label(left, text="目录", style="Heading.TLabel").pack(anchor="w")
        self.preview_toc = DataTable(left, columns=[("no", "#", 40), ("chapter", "章节", 240)], height=16,
                                     show_tree=False)
        self.preview_toc.frame.pack(fill="both", expand=True)
        body.add(left, weight=0)

        right = ttk.Frame(body)
        search_row = ttk.Frame(right)
        search_row.pack(fill="x", pady=(0, 6))
        self.preview_query = tk.StringVar(master=dialog)
        entry = ttk.Entry(search_row, textvariable=self.preview_query, width=28)
        entry.pack(side="left")
        entry.bind("<Return>", lambda event: self._epub_search())
        action_button(search_row, text="书内搜索", icon="search", command=self._epub_search).pack(side="left", padx=4)
        action_button(search_row, text="清除", command=self._epub_clear_search).pack(side="left")
        self.preview_status = tk.StringVar(master=dialog, value="")
        ttk.Label(search_row, textvariable=self.preview_status, style="Muted.TLabel").pack(side="left", padx=8)
        text_frame = ttk.Frame(right)
        text_frame.pack(fill="both", expand=True)
        self.preview_text = tk.Text(text_frame, wrap="word", padx=10, pady=8, height=24,
                                    relief="flat", borderwidth=0)
        scrollbar = ttk.Scrollbar(text_frame, orient="vertical", command=self.preview_text.yview)
        self.preview_text.configure(yscrollcommand=scrollbar.set)
        self.preview_text.pack(side="left", fill="both", expand=True)
        scrollbar.pack(side="right", fill="y")
        self.preview_text.insert("1.0", "正在解析 EPUB…")
        self.preview_text.configure(state="disabled")
        body.add(right, weight=1)

        footer = ttk.Frame(dialog, padding=(14, 6, 14, 12))
        footer.pack(fill="x")
        self.preview_hint = tk.StringVar(master=dialog, value="")
        ttk.Label(footer, textvariable=self.preview_hint, style="Muted.TLabel").pack(side="left")
        action_button(footer, text="打开所在目录", icon="folder",
                      command=lambda: self.open_directory(os.path.dirname(path))).pack(side="right", padx=4)
        action_button(footer, text="用系统程序打开", icon="external",
                      command=lambda: self.open_path(path)).pack(side="right", padx=4)

        # 尺寸/位置记忆，与其它弹窗一致
        geometry_state = {"value": ""}

        def remember_geometry(event):
            if event.widget is dialog:
                geometry_state["value"] = dialog.geometry()

        def save_geometry():
            value = geometry_state["value"]
            if value and value != getattr(self.ctx.settings, "epub_preview_geometry", ""):
                self.ctx.settings.epub_preview_geometry = value
                try:
                    self.ctx.config_manager.save(self.ctx.settings)
                except OSError as exc:
                    log.warning("保存预览窗口尺寸失败：%s", exc)

        def close():
            save_geometry()
            dialog.destroy()

        dialog.bind("<Configure>", remember_geometry, add="+")
        dialog.bind("<Destroy>", lambda event: save_geometry() if event.widget is dialog else None, add="+")
        dialog.protocol("WM_DELETE_WINDOW", close)
        dialog.bind("<Escape>", lambda event: close())

        self._epub_preview_state = {"dialog": dialog, "path": path, "preview": None,
                                    "texts": {}, "cover": None, "cover_label": cover_label}

        def work():
            return load_preview(path, with_text=False)

        def done(preview):
            if not dialog.winfo_exists():
                return
            self._epub_preview_state["preview"] = preview
            self._epub_fill_preview(preview)

        def failed(exc):
            if dialog.winfo_exists():
                self.preview_meta.set("无法预览：%s" % exc)
                self._set_preview_text("这个文件无法作为 EPUB 预览。\n\n%s\n\n仍可用“用系统程序打开”。" % exc)

        self.run_async(work, on_done=done, on_error=failed, name="解析 EPUB")

    def _epub_fill_preview(self, preview) -> None:
        state = self._epub_preview_state
        state["preview"] = preview
        self.preview_title.set(preview.title or os.path.basename(preview.path))
        parts = [part for part in (preview.author, preview.publisher, preview.language) if part]
        meta = " · ".join(parts) if parts else "网站元数据缺失"
        meta += " · %d 章" % preview.chapter_count
        self.preview_meta.set(meta)
        table = self.preview_toc
        table.clear()
        for chapter in preview.chapters:
            table.add((str(chapter.index + 1), chapter.label), iid="ch-%d" % chapter.index)
        if not preview.chapters:
            table.set_empty_state("这个 EPUB 没有可读的正文条目。")
            self._set_preview_text("没有找到正文。\n\n%s" % (preview.description or ""))
        else:
            self._load_epub_chapter(0)
        self.preview_toc.tree.bind("<<TreeviewSelect>>", lambda event: self._epub_toc_selected())
        self._epub_load_cover()
        self.preview_hint.set("双击左侧章节切换正文；选中文字可用 Ctrl+C 复制。")

    def _epub_toc_selected(self) -> None:
        rows = self.preview_toc.tree.selection()
        if not rows:
            return
        try:
            index = int(str(rows[0]).split("-")[1])
        except (IndexError, ValueError):
            return
        self._load_epub_chapter(index)

    def _load_epub_chapter(self, index: int) -> None:
        state = self._epub_preview_state
        preview = state.get("preview")
        if preview is None:
            return
        chapter = next((item for item in preview.chapters if item.index == index), None)
        if chapter is None:
            return
        cached = state["texts"].get(index)
        if cached is not None:
            self._set_preview_text(cached)
            return
        self._set_preview_text("正在读取「%s」…" % chapter.label)

        def work():
            from ..epub_reader import load_preview
            full = load_preview(preview.path, with_text=True)
            return full.chapter_text(index) or "（这一章没有可显示的文本。）"

        def done(text):
            state["texts"][index] = text
            current = self.preview_toc.tree.selection()
            if current and current[0] == "ch-%d" % index:
                self._set_preview_text(text)

        self.run_async(work, on_done=done, on_error=lambda exc: self._set_preview_text("读取章节失败：%s" % exc),
                       name="读取章节", silent_error=True)

    def _set_preview_text(self, text: str) -> None:
        widget = self.preview_text
        widget.configure(state="normal")
        widget.delete("1.0", "end")
        widget.insert("1.0", text)
        widget.configure(state="disabled")
        widget.tag_remove("hit", "1.0", "end")

    def _epub_search(self) -> None:
        state = self._epub_preview_state
        preview = state.get("preview")
        if preview is None:
            return
        keyword = self.preview_query.get().strip()
        if not keyword:
            self.preview_status.set("请输入要查找的内容")
            return
        hits = []
        for chapter in preview.chapters:
            text = state["texts"].get(chapter.index)
            if text is None:
                continue
            for line_number, line in enumerate(text.split("\n"), start=1):
                if keyword.lower() in line.lower():
                    hits.append((chapter.index, line_number, line.strip()))
        if not hits:
            self.preview_status.set("已读章节中没有找到“%s”；翻到其它章节后再搜一次" % keyword)
            return
        chapter_index, line_number, line = hits[0]
        self.preview_toc.tree.selection_set("ch-%d" % chapter_index)
        self._load_epub_chapter(chapter_index)
        self._highlight_preview_keyword(keyword)
        self.preview_status.set("找到 %d 处，已跳到第 %d 章第 %d 行" % (len(hits), chapter_index + 1, line_number))

    def _highlight_preview_keyword(self, keyword: str) -> None:
        widget = self.preview_text
        widget.tag_configure("hit", background="#ffe9a8")
        start = "1.0"
        while True:
            position = widget.search(keyword, start, stopindex="end", nocase=True)
            if not position:
                break
            end = "%s+%dc" % (position, len(keyword))
            widget.tag_add("hit", position, end)
            start = end
        widget.see("hit.first" if widget.tag_ranges("hit") else "1.0")

    def _epub_clear_search(self) -> None:
        self.preview_query.set("")
        self.preview_status.set("")
        self.preview_text.tag_remove("hit", "1.0", "end")

    def _epub_load_cover(self) -> None:
        state = self._epub_preview_state
        preview = state.get("preview")
        if preview is None or not preview.cover_name:
            return

        def work():
            from ..epub_reader import read_cover_bytes
            return read_cover_bytes(preview)

        def done(data):
            if not data:
                return
            try:
                from PIL import Image, ImageTk
                image = Image.open(io.BytesIO(data))
                image.thumbnail((220, 320))
                photo = ImageTk.PhotoImage(image)
            except Exception as exc:  # noqa: BLE001 - 封面只是装饰
                log.debug("封面无法显示：%s", exc)
                return
            # 必须保留引用，否则被回收后 Tk 里也随之删除
            state["cover"] = photo
            label = state.get("cover_label")
            if label is not None and label.winfo_exists():
                label.configure(image=photo, text="")

        self.run_async(work, on_done=done, name="读取封面", silent_error=True)

    def preview_epub(self, path: str, title: str = "") -> None:
        """入口：校验扩展名后打开预览窗口。"""
        if not path or not os.path.isfile(path):
            self.toast("文件不存在，无法预览", "warning")
            return
        if os.path.splitext(path)[1].lower() != ".epub":
            self.toast("只有 EPUB 支持内置预览，其它格式请用系统程序打开", "info")
            return
        self._build_epub_preview_dialog(path, title)
