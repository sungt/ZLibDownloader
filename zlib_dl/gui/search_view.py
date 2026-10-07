# -*- coding: utf-8 -*-
"""搜索页面：关键词搜索、语言/排序筛选、分页、多选操作、图书详情。"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import Dict, List, Optional

from .. import config
from ..logs import log
from ..models import Book, SearchPage
from .widgets import action_button, BOOK_COLUMNS, DataTable, book_iid, book_row

_LANGUAGE_LABEL_TO_CODE = {label: code for code, label in config.LANGUAGE_LABELS.items()}
_SORT_COLUMNS = {"title": "书名", "author": "作者", "publisher": "出版社", "year": "年份",
                 "language": "语言", "extension": "格式", "size": "大小", "book_id": "Book ID", "hash": "Hash"}
_SORT_CHOICES = ["默认", *_SORT_COLUMNS.values()]


class SearchMixin:
    # —— 页面 ——

    def _build_search_page(self, parent) -> None:
        from .table_tools import CheckSelection
        toolbar = ttk.Frame(parent)
        toolbar.pack(fill="x", pady=(0, 6))
        ttk.Label(toolbar, text="搜索", style="Heading.TLabel").pack(side="left", padx=(0, 10))
        self.search_var = tk.StringVar(master=self.root)
        self.search_entry = entry = ttk.Combobox(toolbar, textvariable=self.search_var,
            values=self.ctx.settings.recent_searches, width=30)
        entry.pack(side="left", fill="x", expand=True, padx=(0, 6))
        entry.bind("<Return>", lambda event: self.do_search(1))
        action_button(toolbar, text="搜索", command=lambda: self.do_search(1)).pack(side="left", padx=2)
        action_button(toolbar, text="高级筛选", icon="settings", command=self.toggle_advanced_search).pack(side="left", padx=2)
        self.search_cancel_button = action_button(toolbar, text="取消搜索", icon="close", command=self.cancel_search_wait)
        self.search_retry_button = action_button(toolbar, text='重试该页', icon='refresh', command=self.retry_search_page)
        self._last_search_retry = None
        self.search_force_var = tk.BooleanVar(master=self.root, value=False)
        self.search_force_check = ttk.Checkbutton(toolbar, text="强制刷新", variable=self.search_force_var)
        self.search_force_check.pack(side="left", padx=4)
        self.build_advanced_search(parent)
        filters = self.search_filters_frame = ttk.Frame(parent)
        filters.pack(fill="x", pady=(4, 8))
        ttk.Label(filters, text="语言：").pack(side="left")
        self.search_language_var = tk.StringVar(master=self.root, value=config.LANGUAGE_LABELS[config.LANGUAGE_ALL])
        combo = ttk.Combobox(filters, textvariable=self.search_language_var, width=10, state="readonly",
            values=list(config.LANGUAGE_LABELS.values()))
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", self._on_search_language_changed)
        ttk.Label(filters, text="本页排序：").pack(side="left", padx=(10, 0))
        self.search_sort_var = tk.StringVar(master=self.root, value="默认")
        self.search_sort_combo = ttk.Combobox(filters, textvariable=self.search_sort_var, width=6, state="readonly", values=_SORT_CHOICES)
        self.search_sort_combo.pack(side="left")
        self.search_sort_combo.bind("<<ComboboxSelected>>", self._on_search_sort_changed)
        self._search_sort_descending = False
        self.search_sort_direction_var = tk.StringVar(master=self.root, value="升序 ↑")
        self.search_sort_direction_button = action_button(filters, textvariable=self.search_sort_direction_var,
            width=7, command=self._toggle_search_sort_direction, state="disabled")
        self.search_sort_direction_button.pack(side="left", padx=3)
        self.search_secondary_var = tk.StringVar(master=self.root, value="书名")
        secondary = ttk.Combobox(filters, textvariable=self.search_secondary_var, values=['书名', '大小'], width=5, state='readonly')
        secondary.pack(side='left')
        secondary.bind('<<ComboboxSelected>>', lambda e: self._apply_search_sort())
        ttk.Label(filters, text="服务器：").pack(side="left", padx=(8, 0))
        self.search_server_order_var = tk.StringVar(master=self.root, value='相关性')
        order = ttk.Combobox(filters, textvariable=self.search_server_order_var, values=['相关性', '最新收录'], width=8, state='readonly')
        order.pack(side='left')
        order.bind('<<ComboboxSelected>>', lambda e: self.do_search(1))
        action_button(filters, text="显示列", command=lambda: self.search_table.show_columns_menu()).pack(side="right")
        selection = ttk.Frame(parent)
        selection.pack(fill="x", pady=(0, 8))
        self.search_all_var = tk.IntVar(master=self.root, value=0)
        self.search_all_check = ttk.Checkbutton(selection, text="全选本页", variable=self.search_all_var, command=self._toggle_all_search_books)
        self.search_all_check.pack(side="left", padx=(0, 6))
        self.search_clear_button = action_button(selection, text="取消选择", command=self.clear_search_selection)
        self.search_clear_button.pack(side="left", padx=2)
        action_button(selection, text="全选 PDF", icon="file", command=lambda: self.select_search_format("pdf")).pack(side="left", padx=2)
        action_button(selection, text="全选 EPUB", icon="book", command=lambda: self.select_search_format("epub")).pack(side="left", padx=2)
        self.search_selection_var = tk.StringVar(master=self.root, value="已选 0 本")
        ttk.Label(selection, textvariable=self.search_selection_var, style="Info.TLabel").pack(side="left", padx=8)
        self._book_basket = {}
        self.basket_count_var = tk.StringVar(master=self.root, value='跨页清单 0 本')
        action_button(selection, textvariable=self.basket_count_var, icon='queue', command=self.show_book_basket).pack(side='right')
        actions = ttk.Frame(parent)
        actions.pack(fill="x", pady=(0, 8))
        self.search_download_button = action_button(actions, text="立即下载 0 本", icon='download', role='primary', command=self.download_selected_books)
        self.search_download_button.pack(side="left", padx=2)
        self.search_plan_button = action_button(actions, text="加入待开始队列", icon='queue', role='accent', command=lambda: self.download_selected_books(start_only=False))
        self.search_plan_button.pack(side="left", padx=2)
        self.search_more_button = action_button(actions, text='更多操作', icon='settings', command=self.search_more_menu)
        self.search_more_button.pack(side='left', padx=2)
        ttk.Label(actions, text="下载模式：").pack(side="left", padx=(10, 0))
        self.search_download_mode_var = tk.StringVar(master=self.root, value=config.DOWNLOAD_MODES[self.ctx.settings.download_mode])
        ttk.Combobox(actions, textvariable=self.search_download_mode_var, values=list(config.DOWNLOAD_MODES.values()), width=18, state='readonly').pack(side='left')
        self.search_table = DataTable(parent, columns=[('checked', '选择', 44), *BOOK_COLUMNS], height=17, on_double_click=self._search_double_click)
        self.search_table.frame.pack(fill="both", expand=True)
        self._search_page = 1
        self._search_request_id = 0
        self._search_pending_id = None
        self._search_total_pages = 0
        self._search_books = {}
        self._search_original_books = []
        self._search_size_bounds = (0, 0)
        self.search_checks = CheckSelection(self.search_table, mode=lambda: self.ctx.settings.selection_click_mode, changed=self._sync_search_selection)
        for column in _SORT_COLUMNS:
            self.search_table.tree.heading(column, command=lambda key=column: self._sort_search_column(key))
        footer = ttk.Frame(parent)
        footer.pack(side="bottom", before=self.search_table.frame, fill="x", pady=(8, 0))
        self.search_prev = action_button(footer, text="上一页", command=lambda: self.do_search(max(1, self._search_page - 1)), state='disabled')
        self.search_prev.pack(side='left')
        self.search_next = action_button(footer, text="下一页", command=lambda: self.do_search(self._search_page + 1), state='disabled')
        self.search_next.pack(side='left', padx=3)
        self.search_jump_var = tk.StringVar(master=self.root, value='1')
        jump = ttk.Entry(footer, textvariable=self.search_jump_var, width=4)
        jump.pack(side='left', padx=(6, 2))
        jump.bind('<Return>', lambda e: self.jump_search_page())
        action_button(footer, text='跳页', icon='right', command=self.jump_search_page).pack(side='left')
        self.search_status_var = tk.StringVar(master=self.root, value="输入书名 / 作者 / ISBN；空间不足时可在设置收窄侧栏")
        ttk.Label(footer, textvariable=self.search_status_var, style="Muted.TLabel", wraplength=500).pack(side='left', padx=10)
        self._sync_search_selection()

    # —— 搜索 ——

    def do_search(self, page: int = 1, *, offline=False) -> None:
        try:
            query, options, bounds = self.search_conditions()
        except (ValueError, OverflowError) as exc:
            messagebox.showinfo('搜索条件', str(exc) or '请输入有效的年份和大小', parent=self.root)
            return
        if not query and not any(options.get(k) for k in ('year_from', 'year_to', 'extensions')):
            self.search_status_var.set('请输入书名 / 作者 / ISBN，或展开高级筛选设置年份、格式')
            self.search_entry.focus_set()
            return
        language = _LANGUAGE_LABEL_TO_CODE.get(self.search_language_var.get(), config.LANGUAGE_ALL)
        force = bool(self.search_force_var.get())
        self._search_request_id += 1
        request_id = self._search_request_id
        self._search_pending_id = request_id
        self._last_search_retry = (page, offline)
        self.search_retry_button.pack_forget()
        self._search_size_bounds = bounds
        self._last_search_requested_page = page
        self.search_cancel_button.pack(side='left', padx=2, before=self.search_force_check)
        self.search_status_var.set('正在请求第 %d 页；下方保留上次结果…' % page)
        self.search_prev.configure(state='disabled')
        self.search_next.configure(state='disabled')
        input_value = self.search_var.get().strip()
        def work():
            kwargs = dict(page=page, language_filter=language, force=force, **options)
            if offline:
                kwargs['offline'] = True
            return self.ctx.search.search(query, **kwargs)
        def done(result):
            if request_id != self._search_request_id:
                return
            self._finish_search_wait(request_id)
            if input_value != self.search_var.get().strip():
                self.search_status_var.set('关键词已更改，请重新搜索')
                return
            self._show_search_results(result)
            if query:
                recent = [query] + [v for v in self.ctx.settings.recent_searches if v != query]
                self.ctx.settings.recent_searches = recent[:30]
                self.search_entry.configure(values=recent[:30])
                self.ctx.config_manager.save(self.ctx.settings)
        def failed(exc):
            if request_id != self._search_request_id:
                return
            self._finish_search_wait(request_id)
            self.search_status_var.set('第 %d 页失败：%s；可重试该页，原结果仍保留' % (page, exc))
            self.search_retry_button.pack(side='left', padx=2, before=self.search_force_check)
            self.search_prev.configure(state='normal' if self._search_page > 1 else 'disabled')
            self.search_next.configure(state='normal' if self._search_total_pages > self._search_page else 'disabled')
        self.run_async(work, on_done=done, on_error=failed, name='搜索', silent_error=True)

    def _finish_search_wait(self, request_id) -> None:
        if self._search_pending_id == request_id:
            self._search_pending_id = None
            self.search_cancel_button.pack_forget()

    def retry_search_page(self):
        if self._last_search_retry:
            page, offline = self._last_search_retry
            self.do_search(page, offline=offline)

    def cancel_search_wait(self) -> None:
        if self._search_pending_id is None:
            return
        cancelled_id = self._search_pending_id
        self._search_request_id += 1
        self._finish_search_wait(cancelled_id)
        self.search_status_var.set("已取消搜索，可重新搜索")

    def _on_search_language_changed(self, event=None) -> None:
        if self.search_var.get().strip():
            self.do_search(1)

    def _show_search_results(self, page: SearchPage) -> None:
        books = self.filter_page_size(list(page.books), self._search_size_bounds)
        self._search_original_books = books
        self._search_page = page.page
        self._search_total_pages = page.total_pages
        self.search_table.clear()
        self._search_books.clear()
        self.search_jump_var.set(str(page.page))
        self.search_prev.configure(state='normal' if page.page > 1 else 'disabled')
        self.search_next.configure(state='normal' if page.total_pages > page.page else 'disabled')
        cover_pairs = []
        for index, book in enumerate(books):
            iid = book_iid("s", book)
            self._search_books[iid] = book
            row = book_row(book)
            tags = (("odd",) if index % 2 else ())
            self.search_table.add(("☐", *row), iid=iid, tags=tags, text="书")
            cover_pairs.append((book.cover, iid))
        self._apply_search_sort()
        self._sync_search_selection()
        cache_hint = "（来自缓存）" if page.from_cache else ""
        total_hint = "共 %s 条 / %s 页" % (page.total_items or "?", page.total_pages or "?")
        language = _LANGUAGE_LABEL_TO_CODE.get(self.search_language_var.get(), config.LANGUAGE_ALL)
        if language in (config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT):
            total_hint = "中文共 %s 条 / %s 页（本页再判简繁）" % (page.total_items or "?", page.total_pages or "?")
        elif language == config.LANGUAGE_OTHER:
            total_hint = "全部语言共 %s 条 / %s 页（本页筛选其他语言）" % (page.total_items or "?", page.total_pages or "?")
        self.search_status_var.set("找到 %d 本 %s%s，当前第 %d 页" % (len(books), total_hint, cache_hint, page.page))
        if len(books) != len(page.books):
            self.search_status_var.set(self.search_status_var.get() + '（本页大小筛选：%d / %d）' % (len(books), len(page.books)))
        if not books:
            self.search_status_var.set('暂无符合条件的结果；可清除高级条件、调整语言或更换关键词')
            log.info("搜索「%s」第 %d 页没有结果", page.query, page.page)
        self.load_covers(cover_pairs, search_request_id=self._search_request_id)
        self._refresh_book_download_markers()
        log.info("搜索：%s（第 %d 页，%d 条）", page.query, page.page, len(books))

    # —— 当前页排序：移动现有行，保留选中项与封面 ——

    def _on_search_sort_changed(self, event=None) -> None:
        self._search_sort_descending = self.search_sort_var.get() in ("大小", "年份")
        self._apply_search_sort()

    def _toggle_search_sort_direction(self) -> None:
        if self.search_sort_var.get() == "默认":
            return
        self._search_sort_descending = not self._search_sort_descending
        self._apply_search_sort()

    def _sort_search_column(self, column: str) -> None:
        label = _SORT_COLUMNS[column]
        if self.search_sort_var.get() == label:
            self._search_sort_descending = not self._search_sort_descending
        else:
            self.search_sort_var.set(label)
            self._search_sort_descending = column in ("size", "year")
        self._apply_search_sort()

    def _apply_search_sort(self) -> None:
        label = self.search_sort_var.get()
        active = label != "默认"
        descending = self._search_sort_descending
        self.search_sort_direction_var.set("降序 ↓" if descending else "升序 ↑")
        self.search_sort_direction_button.configure(state="normal" if active else "disabled")
        for column, title in _SORT_COLUMNS.items():
            arrow = (" ↓" if descending else " ↑") if active and label == title else ""
            self.search_table.tree.heading(column, text=title + arrow)
        books = self.ctx.search.sort_books(self._search_original_books, label, reverse=descending, secondary='size' if self.search_secondary_var.get() == '大小' else 'title')
        for index, book in enumerate(books):
            iid = book_iid("s", book)
            if self.search_table.exists(iid):
                self.search_table.tree.move(iid, "", index)
                tags = tuple(tag for tag in self.search_table.tree.item(iid, "tags") if tag != "odd")
                self.search_table.tree.item(iid, tags=tags + (("odd",) if index % 2 else ()))

    # —— 选择与操作 ——

    def _on_show_search(self) -> None:
        self._refresh_book_download_markers()

    def clear_search_selection(self) -> None:
        tree = self.search_table.tree
        tree.selection_remove(*tree.selection())
        self._sync_search_selection()

    def select_search_format(self, extension: str) -> None:
        tree = self.search_table.tree
        rows = [iid for iid in tree.get_children() if
                self._search_books[iid].extension.strip().lstrip(".").lower() == extension.lower()]
        tree.selection_set(rows)
        self._sync_search_selection()

    def _sync_search_selection(self, event=None) -> None:
        tree = self.search_table.tree
        rows = tree.get_children()
        selected = set(tree.selection())
        for iid in rows:
            tree.set(iid, "checked", "☑" if iid in selected else "☐")
        count = len(selected)
        all_checked = bool(rows) and count == len(rows)
        partial = bool(count) and not all_checked
        self.search_all_var.set(1 if all_checked else 0)
        self.search_all_check.state(["alternate" if partial else "!alternate",
                                     "!disabled" if rows else "disabled"])
        tree.heading("checked", text="☑" if all_checked else "▣" if partial else "☐")
        self.search_selection_var.set("已选 %d 本" % count)
        if hasattr(self, 'search_download_button'):
            self.search_download_button.configure(text='立即下载 %d 本' % count, state='normal' if count else 'disabled')
            self.search_plan_button.configure(state='normal' if count else 'disabled')
            self.search_clear_button.configure(text='取消选择 %d 本' % count, state='normal' if count else 'disabled')

    def _toggle_search_book(self, iid: str) -> None:
        tree = self.search_table.tree
        if iid in tree.selection():
            tree.selection_remove(iid)
        else:
            tree.selection_add(iid)
        tree.focus(iid)
        self._sync_search_selection()

    def _search_selection_click(self, event):
        return self.search_checks.click(event)

    def _search_selection_space(self, event=None):
        iid = self.search_table.tree.focus()
        if iid in self._search_books:
            self._toggle_search_book(iid)
        return "break"

    def _toggle_all_search_books(self) -> None:
        tree = self.search_table.tree
        rows = tree.get_children()
        if rows and len(tree.selection()) == len(rows):
            tree.selection_remove(*rows)
        else:
            tree.selection_set(rows)
        self._sync_search_selection()

    def _select_all_search_books(self, event=None):
        self.search_table.tree.selection_set(self.search_table.tree.get_children())
        self._sync_search_selection()
        return "break"

    def _selected_search_books(self) -> List[Book]:
        selected = set(self.search_table.selected())
        return [self._search_books[iid] for iid in self.search_table.tree.get_children()
                if iid in selected and iid in self._search_books]

    def download_selected_books(self, *, start_only: bool = True) -> None:
        books = self._selected_search_books()
        if not books:
            messagebox.showinfo("下载", "请先勾选要下载的图书，可使用“全选本页”批量选择。", parent=self.root)
            return
        added = self.add_books_to_queue(books, source="search", planned=not start_only)
        if added and start_only:
            self.show_page("queue")

    def copy_book_field(self, field: str) -> None:
        books = self._selected_search_books()
        if not books:
            messagebox.showinfo("复制", "请先选择图书", parent=self.root)
            return
        text = "\n".join(getattr(book, field, "") for book in books)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        log.info("已复制 %d 条%s到剪贴板", len(books), "书名" if field == "title" else "作者")

    def open_selected_detail(self) -> None:
        books = self._selected_search_books()
        if not books:
            messagebox.showinfo("详情", "请先选择一本图书", parent=self.root)
            return
        self.show_book_detail_dialog(books[0])

    def open_selected_page(self) -> None:
        books = self._selected_search_books()
        if not books:
            messagebox.showinfo("打开网页", "请先选择图书", parent=self.root)
            return
        self.open_book_page(books[0])

    def _search_double_click(self, event) -> None:
        if self.search_table.tree.identify_column(event.x) == "#1":
            return "break"  # 双击复选框不会误打开详情。
        iid = self.search_table.tree.identify_row(event.y)
        book = self._search_books.get(iid)
        if book is not None:
            self.show_book_detail_dialog(book)
            return "break"  # 不让 Tk 的双击默认行为清除其它勾选项。

    # —— 通用详情对话框（今日新书/首页复用）——

    def show_book_detail_dialog(self, book: Book):
        from .book_detail import show_detail
        return show_detail(self, book)
