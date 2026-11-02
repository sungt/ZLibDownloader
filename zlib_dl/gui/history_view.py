# -*- coding: utf-8 -*-
"""下载历史页面：本地 SQLite 记录，支持筛选、打开、重新下载、删除。"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Dict, List

from ..logs import log
from .. import config
from ..models import Book, HistoryEntry
from ..netutil import human_size
from ..services.douban import text_for
from .pager import PagerBar
from .widgets import action_button, DataTable, friendly_time, YEAR_FILTER_LABELS, year_filter_state
from .table_tools import deletion_rows


class HistoryMixin:
    def _build_history_page(self, parent) -> None:
        from .flow_toolbar import FlowToolbar, FilterSummary
        header = FlowToolbar(parent)
        header.pack(fill='x', pady=(0, 6))
        header.add(ttk.Label(header, text='下载历史', style='Heading.TLabel'))
        header.add(action_button(header, text='显示列', command=lambda: self.history_table.show_columns_menu()))
        filters = FlowToolbar(parent)
        filters.pack(fill='x', pady=(0, 5))
        self.history_query_var = tk.StringVar(master=self.root)
        self.history_author_var = tk.StringVar(master=self.root)
        self.history_year_filter = tk.StringVar(master=self.root, value='全部')
        for label, var, width in [('书名/ID：', self.history_query_var, 18), ('作者：', self.history_author_var, 12)]:
            group = filters.group()
            ttk.Label(group, text=label).pack(side='left')
            entry = ttk.Entry(group, textvariable=var, width=width)
            entry.pack(side='left')
            entry.bind('<Return>', lambda event: self.refresh_history())
        year_group = filters.group()
        ttk.Label(year_group, text='年份：').pack(side='left')
        year = ttk.Combobox(year_group, textvariable=self.history_year_filter, values=list(YEAR_FILTER_LABELS), width=10, state='readonly')
        year.pack(side='left')
        year.bind('<<ComboboxSelected>>', lambda event: self.refresh_history())
        filters.add(action_button(filters, text='查询', command=self.refresh_history))
        filters.add(action_button(filters, text='重置', command=self._reset_history_filters))
        extra = FlowToolbar(parent)
        extra.pack(fill='x', pady=(0, 5))
        account = extra.group()
        ttk.Label(account, text='账户：').pack(side='left')
        self.history_account_var = tk.StringVar(master=self.root)
        self.history_account_combo = ttk.Combobox(account, textvariable=self.history_account_var, width=10)
        self.history_account_combo.pack(side='left')
        self.history_account_combo.bind('<Return>', lambda event: self.refresh_history())
        formats = extra.group()
        ttk.Label(formats, text='格式：').pack(side='left')
        self.history_format_var = tk.StringVar(master=self.root, value='全部')
        fmt = ttk.Combobox(formats, textvariable=self.history_format_var, values=['全部', *config.SUPPORTED_EXTENSIONS], width=7, state='readonly')
        fmt.pack(side='left')
        fmt.bind('<<ComboboxSelected>>', lambda event: self.refresh_history())
        dates = extra.group()
        ttk.Label(dates, text='下载日期：').pack(side='left')
        self.history_from_var, self.history_to_var = tk.StringVar(master=self.root), tk.StringVar(master=self.root)
        for index, var in enumerate((self.history_from_var, self.history_to_var)):
            if index:
                ttk.Label(dates, text='至').pack(side='left', padx=4)
            entry = ttk.Entry(dates, textvariable=var, width=11)
            entry.pack(side='left')
            entry.bind('<Return>', lambda event: self.refresh_history())
        actions = FlowToolbar(parent)
        actions.pack(fill='x', pady=(0, 5))
        self.history_action_buttons = {}
        for label, callback in [('预览', self._history_preview), ('打开文件', self._history_open_file),
                                ('打开目录', self._history_open_dir), ('重新下载', self._history_redownload),
                                ('删除历史记录', self._history_delete)]:
            self.history_action_buttons[label] = actions.add(action_button(actions, text=label, command=callback))
        actions.add(action_button(actions, text='清空历史', command=self._history_clear))
        actions.add(action_button(actions, text='导出历史', icon='save', command=self.export_history))
        self.history_filter_summary = FilterSummary(parent, command=self._reset_history_filters)
        self.history_filter_summary.pack(fill='x', pady=(0, 4))

        self.history_table = DataTable(parent, columns=[('checked', '选择', 44),
            ("time", "下载时间", 140), ("title", "书名", 240), ("author", "作者", 130),
            ("douban_rating", "豆瓣评分", 72), ("year", "年份", 56),
            ("extension", "格式", 60), ("size", "大小", 80), ("account", "账号", 110),
            ("path", "文件路径", 360),
        ], height=18, on_double_click=self._history_double_click)
        self.history_table.frame.pack(fill="both", expand=True)
        self.history_table.tree.bind("<Delete>", self._history_delete_shortcut)
        self.history_table.set_empty_state("没有符合条件的下载记录。\n每次下载完成都会记在这里。",
                                           action_text="去搜索", command=lambda: self.show_page("search"), icon="search")
        self.history_status_var = tk.StringVar(master=self.root, value="")
        # 点表头按列排序（服务端排序 + 按页保存）；不参与排序的列保持默认的“最新在前”
        self.history_table.enable_sort(self._sort_history_column,
                                       sortable=('time', 'title', 'author', 'year', 'extension', 'size', 'account'))
        self._history_sort = self.table_sort_state('history')
        self.history_table.set_sort_indicator(*self._history_sort)
        self._history_entries: Dict[str, HistoryEntry] = {}
        from .table_tools import CheckSelection
        self.history_checks = CheckSelection(self.history_table, mode=lambda: self.ctx.settings.selection_click_mode,
                                             changed=self.sync_history_actions)
        self._history_page = 1
        self._history_filters = None
        self.history_pager = PagerBar(parent, on_page=self.refresh_history, on_size=self._history_size_changed,
                                      sizes=config.PAGE_SIZE_CHOICES['history'], size=self.page_size('history'),
                                      status_var=self.history_status_var, status_wraplength=470,
                                      extra=(('全选本页', self.history_checks.select_all, None),
                                             ('取消选择', self.history_checks.clear, None)))
        self.history_pager.frame.pack(side='bottom', before=self.history_table.frame, fill='x', pady=4)
        # 兼容旧属性名（测试与其它模块直接引用）
        self.history_prev, self.history_next = self.history_pager.prev, self.history_pager.next
        self.history_page_var = self.history_pager.page_var

    def _history_size_changed(self, size) -> None:
        if int(size) == self.page_size('history'):
            return
        self.set_page_size('history', size)
        self.refresh_history(1)

    def _on_show_history(self) -> None:
        self.history_account_combo.configure(values=['', *[a.display_name for a in self.ctx.accounts.accounts()]])
        self.refresh_history()

    def _sort_history_column(self, key) -> None:
        """点表头：同列再点一下换方向；新列默认升序，时间/大小/年份先看大的。"""
        current, descending = getattr(self, '_history_sort', ('', False))
        if key == current:
            descending = not descending
        else:
            descending = key in ('time', 'size', 'year')
        self._history_sort = (key, descending)
        self._save_table_sort('history', key, descending)
        self.history_table.set_sort_indicator(key, descending)
        self.refresh_history(1)

    def _reset_history_filters(self) -> None:
        for var in (self.history_query_var, self.history_author_var, self.history_account_var,
                    self.history_from_var, self.history_to_var):
            var.set("")
        self.history_format_var.set("全部")
        self.history_year_filter.set("全部")
        self.refresh_history()

    def refresh_history(self, page=None) -> None:
        fmt = self.history_format_var.get()
        filters = dict(
            query=self.history_query_var.get().strip(),
            author=self.history_author_var.get().strip(),
            account=self.history_account_var.get().strip(),
            extension=("" if fmt == "全部" else fmt),
            date_from=self.history_from_var.get().strip(),
            date_to=self.history_to_var.get().strip(),
            year_state=year_filter_state(self.history_year_filter.get()),
        )
        if filters != self._history_filters:
            page = 1
        self._history_filters = filters
        # 日期校验在界面线程先做（只是格式检查），真正的查询放到后台：
        # 历史可能上万条，主线程查库会让切页卡顿。
        try:
            self.ctx.db.validate_history_dates(filters.get("date_from", ""), filters.get("date_to", ""))
        except ValueError as exc:
            messagebox.showinfo('历史日期', str(exc), parent=self.root)
            return
        self._history_request = getattr(self, "_history_request", 0) + 1
        request_id = self._history_request
        requested_page = int(page if page is not None else self._history_page)
        selected = self.history_table.selected()
        sort, descending = getattr(self, '_history_sort', ('', False))
        limit = self.page_size('history')

        def work():
            count = self.ctx.db.history_count(**filters)
            pages = max(1, (count + limit - 1) // limit)
            current = max(1, min(pages, requested_page))
            entries = self.ctx.db.history(**filters, limit=limit, offset=(current - 1) * limit,
                                           sort=sort, descending=descending)
            return count, pages, current, entries

        def done(result):
            if request_id != getattr(self, "_history_request", 0):
                return   # 用户已经改了筛选或翻到别页：丢弃过期结果
            count, pages, current, entries = result
            self._history_page = current
            key = ("history", current, tuple(sorted(filters.items())), sort, descending, limit)
            # 换了一页或换了条件：不还原旧位置，填好后回到顶部；同一页重载才还原
            # 位置在结果回来时再读：加载期间用户滚动过，以最新位置为准
            keep = self.history_table.tree.yview() if key == self.history_table._view_key else None
            self._fill_history_table(entries, count, pages, selected, keep)
            self.history_table.show_view(key)

        self.run_async(work, on_done=done, name='读取下载历史', silent_error=True)

    def _fill_history_table(self, entries, count, pages, selected, scroll) -> None:
        self.history_table.clear()
        self._history_entries.clear()
        for index, entry in enumerate(entries):
            iid = "h-%d" % entry.id
            self._history_entries[iid] = entry
            tags = ("odd",) if index % 2 else ()
            self.history_table.add((
                friendly_time(entry.downloaded_at), entry.title, entry.author, text_for(entry.title, entry.author), entry.year,
                (entry.extension or "").upper(), human_size(entry.filesize),
                entry.account_name or entry.account_id, entry.file_path,
            ), iid=iid, tags=tags)
        self.history_table.tree.selection_set([iid for iid in selected if self.history_table.exists(iid)])
        self.history_checks.sync()
        if scroll:
            self.history_table.tree.yview_moveto(scroll[0])
        self.history_status_var.set('共 %d 条 · 第 %d / %d 页 · 本页 %d 条；Del 仅删除记录，保留文件' % (count, self._history_page, pages, len(entries)))
        self.history_pager.set_page(self._history_page, pages)
        filters = self._history_filters or {}
        names = {'query': '书名/ID', 'author': '作者', 'account': '账户', 'extension': '格式', 'date_from': '下载起日', 'date_to': '下载止日'}
        parts = ['%s %s' % (label, filters[key]) for key, label in names.items() if filters.get(key)]
        if filters.get('year_state'):
            parts.append('只看无年份' if filters['year_state'] == 'none' else '只看有年份')
        self.history_filter_summary.set(parts)
        if not entries:
            if parts:
                self.history_table.set_empty_state('没有符合当前筛选的下载记录。', action_text='清除筛选', command=self._reset_history_filters)
            else:
                self.history_table.set_empty_state('下载完成后，会在这里保留记录。', action_text='去搜索', command=lambda: self.show_page('search'))

    def _history_size_changed(self, size) -> None:
        if int(size) == self.page_size('history'):
            return
        self.set_page_size('history', size)
        self.refresh_history(1)

    def jump_history_page(self):
        self.history_pager.jump()

    # —— 操作 ——

    def _selected_history(self) -> List[HistoryEntry]:
        return [self._history_entries[iid] for iid in self.history_table.selected() if iid in self._history_entries]

    def sync_history_actions(self):
        count = len(self._selected_history())
        for label, button in self.history_action_buttons.items():
            enabled = count == 1 if label in ('打开文件', '打开目录', '预览') else count > 0
            button.configure(state='normal' if enabled else 'disabled')

    def _history_preview(self) -> None:
        """内置预览选中的 EPUB（只读解析，不改文件、不联网）。"""
        entries = self._selected_history()
        if not entries:
            self.toast('请先选择一条记录', 'warning')
            return
        self.preview_epub(entries[0].file_path, entries[0].title or '')

    def _history_double_click(self, event):
        """双击：EPUB 走内置预览，其它格式仍交给系统默认程序。"""
        tree = self.history_table.tree
        if tree.identify_column(event.x) != '#1':
            entry = self._history_entries.get(tree.identify_row(event.y))
            if entry:
                path = entry.file_path or ''
                if os.path.splitext(path)[1].lower() == '.epub' and os.path.isfile(path):
                    self.preview_epub(path, entry.title or '')
                else:
                    self.open_path(path)
        return 'break'

    def _history_open_file(self) -> None:
        entries = self._selected_history()
        if not entries:
            self.toast("请先选择记录", 'warning')
            return
        self.open_path(entries[0].file_path)

    def _history_open_dir(self) -> None:
        entries = self._selected_history()
        if not entries:
            self.toast("请先选择记录", 'warning')
            return
        path = os.path.dirname(entries[0].file_path) if entries[0].file_path else self.ctx.settings.download_dir
        self.open_directory(path)

    def _history_redownload(self) -> None:
        entries = self._selected_history()
        if not entries:
            self.toast("请先选择记录", 'warning')
            return
        books = []
        for entry in entries:
            if not entry.book_id:
                continue
            books.append(Book(id=entry.book_id, hash=entry.book_hash, title=entry.title,
                              author=entry.author, language=entry.language, extension=entry.extension,
                              filesize=entry.filesize, publisher=entry.publisher, year=entry.year))
        if not books:
            messagebox.showwarning("重新下载", "选中的记录缺少 Book ID/Hash，无法重新下载。可先打开网页手动下载。",
                                   parent=self.root)
            return
        added = self.add_books_to_queue(books, source="history")
        if added:
            self.show_page("queue")

    def _history_delete(self) -> None:
        entries = self._selected_history()
        if not entries:
            self.toast("请先选择记录", 'warning')
            return
        if not messagebox.askyesno("删除记录", "确定删除选中的 %d 条历史记录吗？\n（只删除记录，不删除文件）" % len(entries),
                                   parent=self.root):
            return
        from .undo import offer_history_undo
        rows = self.ctx.db.history_rows([entry.id for entry in entries])
        for entry in entries:
            self.ctx.db.delete_history(entry.id)
        log.info("已删除 %d 条下载历史", len(entries))
        self.refresh_history()
        offer_history_undo(self, rows)

    def _history_delete_shortcut(self, event=None):
        """历史列表按 Del：删除勾选行；未勾选时删除点击（焦点）行。不弹确认。"""
        entries = [self._history_entries[iid] for iid in deletion_rows(self.history_table)
                   if iid in self._history_entries]
        if not entries:
            return "break"
        from .undo import offer_history_undo
        rows = self.ctx.db.history_rows([entry.id for entry in entries])
        for entry in entries:
            self.ctx.db.delete_history(entry.id)
        log.info("已删除 %d 条下载历史", len(entries))
        self.refresh_history()
        self._refresh_home_recent()
        offer_history_undo(self, rows)
        return "break"

    def _history_clear(self) -> None:
        if not messagebox.askyesno("清空历史", "确定清空全部下载历史吗？\n（本地已下载书库不受影响，仍用于重复检测）",
                                   parent=self.root):
            return
        self.ctx.db.clear_history()
        self.refresh_history()
