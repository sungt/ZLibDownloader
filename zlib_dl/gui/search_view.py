# -*- coding: utf-8 -*-
"""搜索页面：关键词搜索、语言/排序筛选、分页、多选操作、图书详情。"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk
from typing import List

from .. import config
from ..logs import log
from ..models import Book, SearchPage, normalize_year
from .pager import PagerBar
from .widgets import action_button, BOOK_COLUMNS, DataTable, book_download_status, book_iid, book_row, year_filter_state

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
        self.search_group_var = tk.BooleanVar(master=self.root, value=self.ctx.settings.search_group_versions)
        ttk.Checkbutton(toolbar, text="合并同书版本", variable=self.search_group_var,
                        command=self._toggle_search_grouping).pack(side="left", padx=4)
        self.search_only_undownloaded = tk.BooleanVar(master=self.root,
                                                      value=bool(self.ctx.settings.search_only_undownloaded))
        ttk.Checkbutton(toolbar, text='只看未下载', variable=self.search_only_undownloaded,
                        command=self._toggle_search_only_undownloaded).pack(side='left', padx=4)
        self._search_groups = {}
        self._last_search_page = None
        self.build_advanced_search(parent)
        filters = self.search_filters_frame = ttk.Frame(parent)
        filters.pack(fill="x", pady=(4, 8))
        ttk.Label(filters, text="语言：").pack(side="left")
        self.search_language_var = tk.StringVar(master=self.root, value=config.LANGUAGE_LABELS[config.LANGUAGE_ALL])
        combo = ttk.Combobox(filters, textvariable=self.search_language_var, width=8, state="readonly",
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
        order = ttk.Combobox(filters, textvariable=self.search_server_order_var, values=['相关性', '最新收录'], width=7, state='readonly')
        order.pack(side='left')
        order.bind('<<ComboboxSelected>>', lambda e: self.do_search(1))
        action_button(filters, text="显示列", command=lambda: self.search_table.show_columns_menu()).pack(side="right")
        # 下载模式与筛选条件放在同一行，属于“这一批怎么下”的设置
        self.search_download_mode_var = tk.StringVar(master=self.root, value=config.DOWNLOAD_MODES[self.ctx.settings.download_mode])
        ttk.Combobox(filters, textvariable=self.search_download_mode_var, values=list(config.DOWNLOAD_MODES.values()),
                     width=15, state='readonly').pack(side='right', padx=(0, 10))
        ttk.Label(filters, text="下载模式：").pack(side="right")

        # 操作条：未勾选时只有选择工具和提示；勾选后变为浅黛青底并出现下载操作
        bar = self.search_action_bar = ttk.Frame(parent, style="Bar.TFrame", padding=(10, 6))
        bar.pack(fill="x", pady=(0, 8))
        self.search_all_var = tk.IntVar(master=self.root, value=0)
        self.search_all_check = ttk.Checkbutton(bar, text="全选本页", variable=self.search_all_var,
                                                command=self._toggle_all_search_books, style="Bar.TCheckbutton")
        self.search_all_check.pack(side="left", padx=(0, 10))
        self.search_selection_var = tk.StringVar(master=self.root, value="已选 0 本")
        self.search_selection_label = ttk.Label(bar, textvariable=self.search_selection_var, style="BarCount.TLabel")
        self.search_selection_label.pack(side="left", padx=(0, 12))
        self.search_selected_actions = ttk.Frame(bar, style="BarInner.TFrame")
        self.search_download_button = action_button(self.search_selected_actions, text="立即下载 0 本", icon='download',
                                                    role='primary', command=self.download_selected_books)
        self.search_download_button.pack(side="left", padx=(0, 4))
        self.search_plan_button = action_button(self.search_selected_actions, text="加入待开始队列", icon='queue', role='accent',
                                                command=lambda: self.download_selected_books(start_only=False))
        self.search_plan_button.pack(side="left", padx=4)
        self.search_copy_button = action_button(self.search_selected_actions, text="复制", icon='copy',
                                                command=self.copy_search_selection)
        self.search_copy_button.pack(side="left", padx=4)
        self.search_clear_button = action_button(self.search_selected_actions, text="取消选择", command=self.clear_search_selection)
        self.search_clear_button.pack(side="left", padx=4)
        self.search_format_tools = ttk.Frame(bar, style="BarInner.TFrame")
        action_button(self.search_format_tools, text="全选 PDF", icon="file", underline=3, command=lambda: self.select_search_format("pdf")).pack(side="left", padx=(0, 4))
        action_button(self.search_format_tools, text="全选 EPUB", icon="book", underline=3, command=lambda: self.select_search_format("epub")).pack(side="left", padx=4)
        self.search_idle_hint = ttk.Label(bar, text="勾选后可下载 · 空格勾选当前行", style="BarHint.TLabel")
        self._book_basket = {}
        self.basket_count_var = tk.StringVar(master=self.root, value='跨页清单 0 本')
        action_button(bar, textvariable=self.basket_count_var, icon='queue', command=self.show_book_basket).pack(side='right')
        self.search_more_button = action_button(bar, text='更多操作', icon='settings', command=self.search_more_menu)
        self.search_more_button.pack(side='right', padx=4)

        self.search_table = DataTable(parent, columns=[('checked', '选择', 44), *BOOK_COLUMNS], height=17, on_double_click=self._search_double_click)
        self.search_table.frame.pack(fill="both", expand=True)
        self.search_table.set_empty_state("输入书名、作者或 ISBN，按回车开始搜索。\nCtrl+F 可随时回到搜索框。",
                                          action_text="输入关键词", command=lambda: self.search_entry.focus_set(), icon="search")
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
        self.search_status_var = tk.StringVar(master=self.root, value="输入书名 / 作者 / ISBN；空间不足时可在设置收窄侧栏")
        self.search_pager = PagerBar(parent, on_page=self.do_search, on_jump=self._search_jump_to,
                                     on_size=self._search_size_changed,
                                     sizes=config.PAGE_SIZE_CHOICES['search'], size=self.page_size('search'),
                                     status_var=self.search_status_var, status_wraplength=500)
        self.search_pager.frame.pack(side="bottom", before=self.search_table.frame, fill="x", pady=(8, 0))
        # 兼容旧属性名（测试与其它模块直接引用）
        self.search_prev, self.search_next = self.search_pager.prev, self.search_pager.next
        self.search_jump_var = self.search_pager.page_var
        self._sync_search_selection()

    def _search_jump_to(self, page: int) -> None:
        if page < 1 or (self._search_total_pages and page > self._search_total_pages):
            messagebox.showinfo('跳页', '请输入当前结果范围内的页码', parent=self.root)
            return
        self.do_search(page)

    def _search_size_changed(self, size) -> None:
        if int(size) == self.page_size('search'):
            return
        self.set_page_size('search', size)
        if self._search_total_pages or self._search_books:
            self.do_search(1)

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
            kwargs = dict(page=page, language_filter=language, force=force, limit=self.page_size('search'), **options)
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
        self._last_search_page = page
        filtered = self.filter_page_size(list(page.books), self._search_size_bounds)
        hidden_downloaded = 0
        if self.search_only_undownloaded.get():
            filtered, hidden_downloaded = self._drop_downloaded_books(filtered)
        if self.search_group_var.get():
            preference = ["EPUB"] + list(self.ctx.settings.format_preference or [])
            groups = self.ctx.search.group_versions(filtered, preference)
        else:
            groups = [[book] for book in filtered]
        books = [group[0] for group in groups]
        self._search_groups = {book_iid("s", group[0]): group for group in groups if len(group) > 1}
        self._search_original_books = books
        self._search_page = page.page
        self._search_total_pages = page.total_pages
        self.search_table.clear()
        self._search_books.clear()
        self.search_pager.set_page(page.page, page.total_pages)
        cover_pairs = []
        for index, book in enumerate(books):
            iid = book_iid("s", book)
            self._search_books[iid] = book
            row = self._search_row(iid, book)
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
        if len(filtered) != len(page.books):
            self.search_status_var.set(self.search_status_var.get() + '（本页大小筛选：%d / %d）' % (len(filtered), len(page.books)))
        if self.search_only_undownloaded.get():
            self.search_status_var.set(self.search_status_var.get() + '（只看未下载：已隐藏 %d 本已下载）' % hidden_downloaded)
        if len(books) != len(filtered):
            self.search_status_var.set(self.search_status_var.get() + '（%d 个文件合并为 %d 本）' % (len(filtered), len(books)))
        if year_filter_state(self.search_year_filter.get()):
            self.search_status_var.set(self.search_status_var.get() + '（%s：本页 %d / %d）'
                                       % (self.search_year_filter.get(), len(filtered), len(page.books)))
        if not books:
            self.search_status_var.set('暂无符合条件的结果；可清除高级条件、调整语言或更换关键词')
            log.info("搜索「%s」第 %d 页没有结果", page.query, page.page)
        self.load_covers(cover_pairs, search_request_id=self._search_request_id)
        self._refresh_book_download_markers()
        self.backfill_years_from(filtered)
        log.info("搜索：%s（第 %d 页，%d 条）", page.query, page.page, len(books))

    # —— 同书多版本：每行显示首选版本，格式列标出其余版本数，右键可换版本 ——

    def _search_row(self, iid, book):
        row = list(book_row(book))
        group = self._search_groups.get(iid)
        if group and len(group) > 1:
            row[6] = "%s +%d" % (row[6], len(group) - 1)
        return row

    def _toggle_search_grouping(self) -> None:
        try:
            self.ctx.settings = self.ctx.config_manager.update(search_group_versions=bool(self.search_group_var.get()))
        except OSError as exc:
            log.warning("保存“合并同书版本”失败：%s", exc)
        if self._last_search_page is not None:
            self._show_search_results(self._last_search_page)

    def _toggle_search_only_undownloaded(self) -> None:
        try:
            self.ctx.settings = self.ctx.config_manager.update(
                search_only_undownloaded=bool(self.search_only_undownloaded.get()))
        except OSError as exc:
            log.warning("保存“只看未下载”失败：%s", exc)
        if self._last_search_page is not None:
            self._show_search_results(self._last_search_page)

    def _drop_downloaded_books(self, books: List[Book]):
        """只看未下载：跳过已有下载记录（含文件缺失）与待修复记录的书，返回（保留的书, 隐藏数量）。"""
        kept, hidden = [], 0
        for book in books:
            marker = book_download_status(book, self.ctx.db, self.ctx.downloads.queue)
            if marker.startswith('✓') or '文件缺失' in marker or '记录待修复' in marker:
                hidden += 1
            else:
                kept.append(book)
        return kept, hidden

    def _toggle_search_year_filter(self):
        """年份筛选改变后重筛当前页；“只看无年份”会忽略已填年份范围并重新请求。"""
        state = year_filter_state(self.search_year_filter.get())
        has_range = bool(self._search_advanced['year_from'].get().strip() or self._search_advanced['year_to'].get().strip())
        if state == 'none' and has_range and self._last_search_page is not None:
            self.do_search(1)
        elif self._last_search_page is not None:
            self._show_search_results(self._last_search_page)

    def choose_search_version(self, iid: str, book) -> None:
        """把某一行换成同组的另一个版本：删除旧行、在原位置插入新行，保持“行 ID = 书目 ID”。"""
        group = self._search_groups.get(iid)
        tree = self.search_table.tree
        if not group or book not in group or not tree.exists(iid):
            return
        if book is group[0]:
            return
        index = tree.index(iid)
        was_selected = iid in tree.selection()
        old = group[0]
        tree.delete(iid)
        self._search_books.pop(iid, None)
        self._search_groups.pop(iid, None)
        new_group = [book] + [item for item in group if item is not book]
        new_iid = book_iid("s", book)
        self._search_groups[new_iid] = new_group
        self._search_books[new_iid] = book
        self._search_original_books = [book if item is old else item for item in self._search_original_books]
        self.search_table.add(("☐", *self._search_row(new_iid, book)), iid=new_iid, text="书")
        tree.move(new_iid, "", index)
        if was_selected:
            tree.selection_add(new_iid)
        tree.focus(new_iid)
        self._apply_search_sort()
        self._sync_search_selection()
        self.load_covers([(book.cover, new_iid)], search_request_id=self._search_request_id)
        self._refresh_book_download_markers()

    def show_version_picker(self, iid: str) -> None:
        group = self._search_groups.get(iid)
        if not group:
            return
        from ..netutil import human_size
        from .widgets import DataTable, language_label
        dialog = tk.Toplevel(self.root)
        dialog.title("选择版本")
        dialog.transient(self.root)
        dialog.geometry("820x360")
        ttk.Label(dialog, text="「%s」共有 %d 个文件。选择后，这一行改为下载所选版本。" % (group[0].title, len(group)),
                  padding=(16, 14, 16, 8), wraplength=780).pack(anchor="w")
        table = DataTable(dialog, columns=[("extension", "格式", 70), ("size", "大小", 90), ("publisher", "出版社", 200),
                                           ("year", "年份", 60), ("language", "语言", 100), ("book_id", "Book ID", 100)],
                          height=8, show_tree=False)
        table.frame.pack(fill="both", expand=True, padx=16)
        rows = {}
        for index, book in enumerate(group):
            row_id = "v-%d" % index
            rows[row_id] = book
            table.add((book.display_extension, book.filesize_string or human_size(book.filesize), book.publisher,
                       normalize_year(book.year), language_label(book), book.id), iid=row_id, tags=("odd",) if index % 2 else ())
        table.tree.selection_set("v-0")
        table.tree.focus("v-0")
        self._version_dialog = dialog

        def apply(event=None):
            chosen = table.selected()
            if chosen:
                self.choose_search_version(iid, rows[chosen[0]])
            dialog.destroy()
        table.tree.bind("<Double-1>", apply)
        controls = ttk.Frame(dialog, padding=16)
        controls.pack(fill="x")
        action_button(controls, text="使用所选版本", icon="check", role="primary", command=apply).pack(side="right")
        action_button(controls, text="取消", command=dialog.destroy).pack(side="right", padx=8)
        dialog.bind("<Escape>", lambda event: dialog.destroy())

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

    def copy_search_selection(self) -> None:
        """浮动操作条上的“复制”：把勾选行按当前可见列复制为制表符文本。"""
        rows = self.search_table.tree.selection()
        if not rows:
            self.toast('请先勾选要复制的书目', 'warning')
            return
        self.search_table.copy_selection()
        self.toast('已复制 %d 行制表符文本，可直接粘贴到 Excel' % len(rows), 'success')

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
            self.search_copy_button.configure(state='normal' if count else 'disabled')
            self.search_clear_button.configure(text='取消选择 %d 本' % count, state='normal' if count else 'disabled')
            self._show_search_action_bar(count)

    def _show_search_action_bar(self, count: int) -> None:
        active = count > 0
        if getattr(self, '_search_bar_active', None) == active:
            return
        self._search_bar_active = active
        prefix = "BarActive" if active else "Bar"
        self.search_action_bar.configure(style=prefix + ".TFrame")
        self.search_selected_actions.configure(style=prefix + "Inner.TFrame")
        self.search_all_check.configure(style=prefix + ".TCheckbutton")
        self.search_selection_label.configure(style=prefix + "Count.TLabel")
        self.search_format_tools.configure(style=prefix + "Inner.TFrame")
        if active:
            # 勾选后，按格式全选移入“更多操作”，把位置让给下载操作
            self.search_idle_hint.pack_forget()
            self.search_format_tools.pack_forget()
            self.search_selected_actions.pack(side="left", after=self.search_selection_label)
        else:
            self.search_selected_actions.pack_forget()
            self.search_format_tools.pack(side="left", after=self.search_selection_label)
            self.search_idle_hint.pack(side="left", after=self.search_format_tools, padx=(8, 0))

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
            self.toast("请先勾选要下载的图书，可使用“全选本页”批量选择。", 'warning')
            return
        added = self.add_books_to_queue(books, source="search", planned=not start_only)
        if added and start_only:
            self.show_page("queue")

    def copy_book_field(self, field: str) -> None:
        books = self._selected_search_books()
        if not books:
            self.toast("请先选择图书", 'warning')
            return
        text = "\n".join(getattr(book, field, "") for book in books)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        log.info("已复制 %d 条%s到剪贴板", len(books), "书名" if field == "title" else "作者")

    def open_selected_detail(self) -> None:
        books = self._selected_search_books()
        if not books:
            self.toast("请先选择一本图书", 'warning')
            return
        self.show_book_detail_dialog(books[0])

    def open_selected_page(self) -> None:
        books = self._selected_search_books()
        if not books:
            self.toast("请先选择图书", 'warning')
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
