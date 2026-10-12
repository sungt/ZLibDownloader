"""本地书库独立于下载事件历史；文件状态、收藏、标签和阅读进度。"""
import os
import tkinter as tk
from tkinter import ttk, messagebox
from ..logs import log
from ..models import Book
from ..netutil import human_size
from ..services.douban import text_for
from .widgets import DataTable, action_button, YEAR_FILTER_LABELS, year_filter_state
from .table_tools import CheckSelection, deletion_rows


class LibraryMixin:
    @staticmethod
    def library_book(record):
        return Book(id=str(record['book_id']), hash=record['book_hash'], title=record['title'], author=record['author'],
            extension=record['extension'], language=record['language'], filesize=record['filesize'], cover=record['cover'],
            year=record.get('year') or '')
    def _build_library_page(self, parent):
        header = ttk.Frame(parent)
        header.pack(fill='x', pady=(0, 10))
        ttk.Label(header, text='本地书库', style='Heading.TLabel').pack(side='left')
        ttk.Label(header, text='保留每个已下载版本；清空历史不会清空书库', style="Muted.TLabel").pack(side='left', padx=14)
        self.library_query = tk.StringVar(master=self.root)
        self.library_format = tk.StringVar(master=self.root, value='全部格式')
        self.library_read = tk.StringVar(master=self.root, value='全部阅读状态')
        self.library_favorite = tk.BooleanVar(master=self.root, value=False)
        self.library_year_filter = tk.StringVar(master=self.root, value='全部')
        filters = ttk.Frame(parent)
        filters.pack(fill='x', pady=(0, 8))
        entry = ttk.Entry(filters, textvariable=self.library_query, width=20)
        entry.pack(side='left')
        entry.bind('<Return>', lambda e: self.refresh_library(1))
        for var, values, width in ((self.library_format, ['全部格式', 'EPUB', 'PDF', 'MOBI', 'AZW3', 'TXT'], 9),
            (self.library_read, ['全部阅读状态', '未读', '在读', '已读'], 12)):
            combo = ttk.Combobox(filters, textvariable=var, values=values, width=width, state='readonly')
            combo.pack(side='left', padx=4)
            combo.bind('<<ComboboxSelected>>', lambda e: self.refresh_library(1))
        ttk.Checkbutton(filters, text='仅收藏', variable=self.library_favorite, command=lambda: self.refresh_library(1)).pack(side='left', padx=4)
        ttk.Label(filters, text='年份：').pack(side='left', padx=(8, 0))
        library_year = ttk.Combobox(filters, textvariable=self.library_year_filter, values=list(YEAR_FILTER_LABELS),
                                    width=10, state='readonly')
        library_year.pack(side='left', padx=3)
        library_year.bind('<<ComboboxSelected>>', lambda e: self.refresh_library(1))
        action_button(filters, text='查询 / 扫描', icon='refresh', command=lambda: self.refresh_library(1)).pack(side='left', padx=4)
        actions = ttk.Frame(parent)
        actions.pack(fill='x', pady=(0, 8))
        self.library_action_buttons = {}
        for label, callback, icon in [('打开文件', self.library_open, 'book'), ('修复路径', self.library_relink, 'folder'),
            ('收藏 / 取消', self.library_toggle_favorite, 'check'), ('标签与阅读', self.library_edit, 'edit'),
            ('更多操作', self.library_more_menu, 'settings')]:
            button = action_button(actions, text=label, icon=icon, command=callback)
            button.pack(side='left', padx=3)
            self.library_action_buttons[label] = button
        self.library_table = DataTable(parent, [('checked', '选择', 44), ('status', '本地状态', 100), ('title', '书名', 280),
            ('author', '作者', 120), ('douban_rating', '豆瓣评分', 72), ('year', '年份', 56), ('extension', '格式', 60), ('size', '大小', 80), ('read', '阅读', 64), ('tags', '标签', 120),
            ('path', '文件路径', 340)], height=18, on_double_click=self.library_double_click)
        self.library_table.frame.pack(fill='both', expand=True)
        self.library_table.tree.bind('<Delete>', self._library_delete_selected)
        self.library_table.set_empty_state('书库里没有符合条件的书。\n下载完成的书会自动收入书库。',
                                           action_text='去搜索', command=lambda: self.show_page('search'), icon='search')
        self.library_table.configure_layout(['checked', 'status', 'title', 'year', 'extension', 'read', 'tags'])
        self._library_records = {}
        self.library_checks = CheckSelection(self.library_table, changed=self.sync_library_actions)
        self._library_page = 1
        self._library_request = 0
        footer = ttk.Frame(parent)
        footer.pack(side='bottom', before=self.library_table.frame, fill='x', pady=8)
        self.library_prev = action_button(footer, text='上一页', command=lambda: self.refresh_library(self._library_page - 1))
        self.library_prev.pack(side='left')
        self.library_next = action_button(footer, text='下一页', command=lambda: self.refresh_library(self._library_page + 1))
        self.library_next.pack(side='left', padx=3)
        for label, callback in [('全选本页', self.library_checks.select_all), ('取消选择', self.library_checks.clear)]:
            action_button(footer, text=label, command=callback).pack(side='left', padx=3)
        self.library_status = tk.StringVar(master=self.root)
        ttk.Label(footer, textvariable=self.library_status, wraplength=470).pack(side='left', padx=10)

    def _on_show_library(self):
        self.refresh_library()

    def refresh_library(self, page=None):
        fmt, state = self.library_format.get(), self.library_read.get()
        filters = dict(query=self.library_query.get().strip(), extension='' if fmt == '全部格式' else fmt,
            read_state='' if state == '全部阅读状态' else state, favorite=self.library_favorite.get(),
            year_state=year_filter_state(self.library_year_filter.get()))
        page = max(1, page or self._library_page)
        self._library_request += 1
        request = self._library_request
        selected = self.library_table.selected()
        def work():
            records, count = self.ctx.db.library(**filters, limit=100, offset=(page - 1) * 100)
            for record in records:
                record['exists'] = os.path.isfile(record['file_path'])
            return records, count
        def done(result):
            if request != self._library_request:
                return
            records, count = result
            pages = max(1, (count + 99) // 100)
            if page > pages:
                self.refresh_library(pages)
                return
            self._library_page = page
            self.library_table.clear()
            self._library_records.clear()
            for i, record in enumerate(records):
                iid = 'lib-' + str(record['id'])
                self._library_records[iid] = record
                self.library_table.add(('本地可用' if record['exists'] else '文件缺失',
                    ('★ ' if record['favorite'] else '') + record['title'], record['author'], text_for(record['title'], record['author']), record.get('year') or '',
                    record['extension'].upper(),
                    human_size(record['filesize']), record['read_state'], record['tags'], record['file_path']), iid=iid,
                    tags=('downloaded',) if record['exists'] else ('download_missing',))
            self.library_table.tree.selection_set([i for i in selected if self.library_table.exists(i)])
            self.library_checks.sync()
            self.library_status.set('共 %d 本 · 第 %d / %d 页 · 本页缺失 %d；“修复路径”可重新定位' % (
                count, page, pages, sum(not r['exists'] for r in records)))
            self.library_prev.configure(state='normal' if page > 1 else 'disabled')
            self.library_next.configure(state='normal' if page < pages else 'disabled')
            self.load_covers([(r['cover'], 'lib-' + str(r['id'])) for r in records if r['cover']])
        self.run_async(work, on_done=done, name='扫描本地书库')

    def selected_library(self):
        return [self._library_records[i] for i in self.library_table.selected() if i in self._library_records]

    def sync_library_actions(self):
        count = len(self.selected_library())
        for label, button in self.library_action_buttons.items():
            enabled = count == 1 if label in ('打开文件', '修复路径') else count > 0 if label in ('收藏 / 取消', '标签与阅读') else True
            button.configure(state='normal' if enabled else 'disabled')

    def library_double_click(self, event):
        tree = self.library_table.tree
        if tree.identify_column(event.x) != '#1':
            record = self._library_records.get(tree.identify_row(event.y))
            if record:
                self.open_path(record['file_path'])
        return 'break'

    def library_open(self):
        records = self.selected_library()
        if records:
            self.open_path(records[0]['file_path'])

    def library_relink(self):
        records = self.selected_library()
        if len(records) != 1:
            self.toast('请勾选一本缺失的书目', 'warning')
            return
        self._relink_downloaded_book(self.library_book(records[0]))
        self.refresh_library()

    def library_toggle_favorite(self):
        for record in self.selected_library():
            self.ctx.db.update_library(record['id'], favorite=not record['favorite'])
        self.refresh_library()

    def library_edit(self):
        records = self.selected_library()
        if not records:
            return
        dialog = tk.Toplevel(self.root)
        dialog.title('批量标签与阅读状态')
        dialog.transient(self.root)
        tags = tk.StringVar(master=dialog, value=records[0]['tags'] if len(records) == 1 else '')
        state = tk.StringVar(master=dialog, value=records[0]['read_state'] if len(records) == 1 else '未读')
        ttk.Label(dialog, text='标签（逗号分隔），适用于已勾选 %d 本：' % len(records), padding=12).pack()
        ttk.Entry(dialog, textvariable=tags, width=45).pack(padx=12)
        ttk.Combobox(dialog, textvariable=state, values=['未读', '在读', '已读'], state='readonly').pack(pady=10)
        def save():
            for record in records:
                self.ctx.db.update_library(record['id'], tags=tags.get().strip(), read_state=state.get())
            dialog.destroy()
            self.refresh_library()
        action_button(dialog, text='保存', icon='save', role='primary', command=save).pack(pady=12)

    def library_more_menu(self):
        records = self.selected_library()
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label='打开所在目录', command=lambda: self.open_directory(os.path.dirname(records[0]['file_path'])) if records else None, state='normal' if len(records) == 1 else 'disabled')
        menu.add_command(label='删除书库记录（保留文件）', command=lambda: self.library_delete(False), state='normal' if records else 'disabled')
        menu.add_command(label='移入回收站（保留缺失记录）', command=lambda: self.library_delete(True), state='normal' if records else 'disabled')
        menu.add_command(label='导出选中书单', command=lambda: self.export_book_list([self.library_book(r) for r in records]), state='normal' if records else 'disabled')
        x, y = self.root.winfo_pointerxy()
        menu.post(x, y)
        self.library_more = menu

    def library_delete(self, files):
        records = self.selected_library()
        if not records:
            return
        prompt = '把勾选的 %d 个本地文件移入 Windows 回收站？书库记录将保留为文件缺失。' if files else '删除勾选的 %d 条书库记录？本地文件和下载历史均保留。'
        if not messagebox.askyesno('书库操作', prompt % len(records), parent=self.root):
            return
        if files:
            from ..data_tools import recycle_files
            recycle_files([r['file_path'] for r in records if os.path.isfile(r['file_path'])])
        else:
            for record in records:
                self.ctx.db.delete_download(record['book_id'], record['book_hash'], record['extension'])
        self.refresh_library()
        self._refresh_book_download_markers()

    def _library_delete_selected(self, event=None):
        """书库按 Del：删除勾选行；未勾选时删除点击（焦点）行。

        只删记录（文件已缺失）不弹确认；要真的把存在的文件移进回收站时，
        默认弹一次确认——“点一行 + Del”很容易误触，电子书重新下载需要消耗额度。
        可在“设置 → 界面”关掉确认，恢复旧版的一次性删除。
        """
        records = [self._library_records[iid] for iid in deletion_rows(self.library_table)
                   if iid in self._library_records]
        if not records:
            return 'break'
        files = [r['file_path'] for r in records if r.get('file_path') and os.path.isfile(r['file_path'])]
        if files and getattr(self.ctx.settings, 'confirm_delete_files', True):
            if not messagebox.askyesno(
                    '删除书库文件',
                    '把勾选的 %d 个文件移入回收站，并删除对应书库记录？\n\n'
                    '文件可从回收站恢复，但重新下载需要重新消耗账户额度。\n'
                    '（可在“设置 → 界面”关闭此确认）' % len(files), parent=self.root):
                return 'break'
        if files:
            from ..data_tools import recycle_files
            try:
                recycle_files(files)
            except Exception as exc:  # noqa: BLE001
                log.warning('移入回收站失败：%s', exc)
                messagebox.showerror('删除文件', '文件未能移入回收站：%s' % exc, parent=self.root)
                return 'break'
        failures = []
        for record in records:
            try:
                self.ctx.db.delete_download(record['book_id'], record['book_hash'], record['extension'])
            except Exception as exc:  # noqa: BLE001
                log.warning('删除书库记录失败：%s', exc)
                failures.append(record)
        self.refresh_library()
        self._refresh_book_download_markers()
        self._refresh_home_recent()
        if failures:
            messagebox.showerror('删除书库记录', '%d 条记录未能删除，请检查数据目录权限后重试。' % len(failures),
                                 parent=self.root)
        return 'break'
