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
from ..services.rename import apply_rename, describe, plan_rename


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
        # 高级筛选（v1.10）：ISBN、出版年区间、文件大小区间；默认空 = 不过滤
        self.library_isbn = tk.StringVar(master=self.root)
        self.library_year_from = tk.StringVar(master=self.root)
        self.library_year_to = tk.StringVar(master=self.root)
        self.library_size_from = tk.StringVar(master=self.root)
        self.library_size_to = tk.StringVar(master=self.root)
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
        action_button(filters, text='高级筛选', icon='search', command=self.library_advanced_filters).pack(side='left', padx=4)
        actions = ttk.Frame(parent)
        actions.pack(fill='x', pady=(0, 8))
        self.library_action_buttons = {}
        for label, callback, icon in [('预览', self.library_preview, 'book'), ('打开文件', self.library_open, 'book'),
            ('修复路径', self.library_relink, 'folder'),
            ('收藏 / 取消', self.library_toggle_favorite, 'check'), ('标签与阅读', self.library_edit, 'edit'),
            ('按模板重排', self.library_rename_by_template, 'edit'), ('更多操作', self.library_more_menu, 'settings')]:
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
        # 点表头按列排序（服务端排序 + 按页保存）；豆瓣评分是联网补的临时值，不参与排序
        self.library_table.enable_sort(self._sort_library_column,
                                       sortable=('title', 'author', 'year', 'extension', 'size', 'read'))
        self._library_sort = self.table_sort_state('library')
        self.library_table.set_sort_indicator(*self._library_sort)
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
        self.library_page_var = tk.StringVar(master=self.root, value='1')
        ttk.Entry(footer, textvariable=self.library_page_var, width=4).pack(side='left', padx=3)
        action_button(footer, text='跳页', icon='right', command=self.jump_library_page).pack(side='left')
        for label, callback in [('全选本页', self.library_checks.select_all), ('取消选择', self.library_checks.clear)]:
            action_button(footer, text=label, command=callback).pack(side='left', padx=3)
        self.library_status = tk.StringVar(master=self.root)
        ttk.Label(footer, textvariable=self.library_status, wraplength=470).pack(side='left', padx=10)

    def _on_show_library(self):
        self.refresh_library()

    def _sort_library_column(self, key):
        """点表头：同列再点一下换方向；新列默认升序，文件大小与年份先看大的。"""
        current, descending = getattr(self, '_library_sort', ('', False))
        if key == current:
            descending = not descending
        else:
            descending = key in ('size', 'year')
        self._library_sort = (key, descending)
        self._save_table_sort('library', key, descending)
        self.library_table.set_sort_indicator(key, descending)
        self.refresh_library(1)

    def jump_library_page(self):
        try:
            page = int(self.library_page_var.get())
            if page < 1:
                raise ValueError()
        except ValueError:
            messagebox.showinfo('跳页', '请输入正整数页码', parent=self.root)
            return
        self.refresh_library(page)

    def refresh_library(self, page=None):
        fmt, state = self.library_format.get(), self.library_read.get()
        filters = dict(query=self.library_query.get().strip(), extension='' if fmt == '全部格式' else fmt,
            read_state='' if state == '全部阅读状态' else state, favorite=self.library_favorite.get(),
            year_state=year_filter_state(self.library_year_filter.get()),
            isbn=self.library_isbn.get().strip(),
            year_from=self.library_year_from.get().strip(), year_to=self.library_year_to.get().strip(),
            min_size=self._parse_size(self.library_size_from.get()), max_size=self._parse_size(self.library_size_to.get()))
        page = max(1, page or self._library_page)
        self._library_request += 1
        request = self._library_request
        selected = self.library_table.selected()
        sort, descending = getattr(self, '_library_sort', ('', False))
        def work():
            records, count = self.ctx.db.library(**filters, limit=100, offset=(page - 1) * 100,
                                                  sort=sort, descending=descending)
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
            self.library_page_var.set(str(page))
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
        """双击：EPUB 走内置预览，其它格式仍交给系统默认程序。"""
        tree = self.library_table.tree
        if tree.identify_column(event.x) != '#1':
            record = self._library_records.get(tree.identify_row(event.y))
            if record:
                path = record['file_path'] or ''
                if os.path.splitext(path)[1].lower() == '.epub' and os.path.isfile(path):
                    self.preview_epub(path, record.get('title') or '')
                else:
                    self.open_path(path)
        return 'break'

    def library_browse_groups(self):
        """按作者 / 出版年 / 出版社 / 格式分组浏览书库（评审 §4.3）。

        选中一组就把该组条件填回书库筛选并刷新；点“全部”恢复未筛选状态。
        """
        dialog = tk.Toplevel(self.root)
        dialog.title('分组浏览')
        dialog.transient(self.root)
        dialog.minsize(520, 380)
        if not self._restore_dialog_geometry(dialog, getattr(self.ctx.settings, 'library_groups_geometry', '')):
            dialog.geometry('620x560')
        ttk.Label(dialog, text='按作者、出版年、出版社或格式汇总书库；双击一组查看该组书目。',
                  style='Muted.TLabel', padding=(14, 12, 14, 4), wraplength=560,
                  justify='left').pack(anchor='w')
        selector = ttk.Frame(dialog, padding=(14, 0, 14, 6))
        selector.pack(fill='x')
        ttk.Label(selector, text='分组依据：').pack(side='left')
        field_labels = {'author': '作者', 'year': '出版年', 'publisher': '出版社', 'extension': '格式'}
        field_var = tk.StringVar(master=dialog, value='作者')
        combo = ttk.Combobox(selector, textvariable=field_var, values=list(field_labels.values()),
                             width=10, state='readonly')
        combo.pack(side='left', padx=4)
        status = tk.StringVar(master=dialog, value='')
        ttk.Label(selector, textvariable=status, style='Muted.TLabel').pack(side='left', padx=8)
        table = DataTable(dialog, columns=[('group', '分组', 260), ('total', '数量', 70),
                                           ('favorites', '收藏', 70)], height=14, show_tree=False)
        table.frame.pack(fill='both', expand=True, padx=14, pady=(0, 6))
        table.configure_layout(['group', 'total', 'favorites'],
                               saved=self.ctx.settings.table_layouts.get('library_groups'),
                               on_change=lambda layout: self._save_table_layout('library_groups', layout))
        groups = {}

        def label_for(value):
            return value if value else '（未填写）'

        def refresh(event=None):
            label = field_var.get()
            field = next(key for key, text in field_labels.items() if text == label)
            dialog.update_idletasks()
            try:
                rows = self.ctx.db.library_groups(field)
            except Exception as exc:  # noqa: BLE001
                status.set('读取分组失败：%s' % exc)
                return
            table.clear()
            groups.clear()
            total = 0
            for index, row in enumerate(rows):
                iid = 'grp-%d' % index
                groups[iid] = row
                total += row['total']
                table.add((label_for(row['group']), str(row['total']), str(row['favorites'])),
                          iid=iid, tags=(('odd',) if index % 2 else ()))
            if not rows:
                table.set_empty_state('书库还是空的。\n下载完成的书会自动收入书库。')
            status.set('共 %d 组、%d 本' % (len(rows), total))

        def apply_group():
            rows = table.tree.selection()
            if not rows:
                self.toast('请先选择一组', 'warning')
                return
            row = groups.get(rows[0])
            if row is None:
                return
            field = next(key for key, text in field_labels.items() if text == field_var.get())
            value = row['group']
            if field == 'author':
                self.library_query.set(value)
                self.library_format.set('全部格式')
            elif field == 'year':
                self.library_query.set('')
                if value:
                    self.library_year_from.set(value)
                    self.library_year_to.set(value)
                else:
                    self.library_year_filter.set('只看无年份')
            elif field == 'publisher':
                self.library_query.set(value)
            elif field == 'extension':
                self.library_query.set('')
                self.library_format.set(value.upper() if value else '全部格式')
            dialog.destroy()
            self.refresh_library(1)

        def clear_group():
            for var in (self.library_query, self.library_year_from, self.library_year_to,
                        self.library_isbn, self.library_size_from, self.library_size_to):
                var.set('')
            self.library_year_filter.set('全部')
            self.library_format.set('全部格式')
            dialog.destroy()
            self.refresh_library(1)

        combo.bind('<<ComboboxSelected>>', refresh)
        table.tree.bind('<Double-1>', lambda event: apply_group())
        buttons = ttk.Frame(dialog, padding=(14, 0, 14, 12))
        buttons.pack(fill='x')
        action_button(buttons, text='清除筛选', command=clear_group).pack(side='left')
        action_button(buttons, text='查看这一组', icon='check', command=apply_group).pack(side='right')
        refresh()

        geometry_state = {'value': ''}

        def remember_geometry(event):
            if event.widget is dialog:
                geometry_state['value'] = dialog.geometry()

        def save_geometry():
            value = geometry_state['value']
            if value and value != getattr(self.ctx.settings, 'library_groups_geometry', ''):
                self.ctx.settings.library_groups_geometry = value
                try:
                    self.ctx.config_manager.save(self.ctx.settings)
                except OSError as exc:
                    log.warning('保存分组浏览窗口尺寸失败：%s', exc)

        dialog.bind('<Configure>', remember_geometry, add='+')
        dialog.bind('<Destroy>', lambda event: save_geometry() if event.widget is dialog else None, add='+')
        dialog.bind('<Escape>', lambda event: dialog.destroy())

    def library_cover_grid(self):
        """把当前页书库记录做成封面墙（复用本地封面缓存，不额外联网）。"""
        books = [(iid, self.library_book(record)) for iid, record in self._library_records.items()]
        self.show_cover_grid('library_table', books, '本地书库')

    def library_preview(self):
        """内置预览选中的 EPUB（只读解析，不改文件、不联网）。"""
        records = self.selected_library()
        if not records:
            self.toast('请先选择一本书', 'warning')
            return
        record = records[0]
        self.preview_epub(record['file_path'], record.get('title') or '')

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

    @staticmethod
    def _parse_size(text):
        """把“2”“2M”“500K”“1.5G”转成字节；无法识别返回 0（=不过滤）。"""
        text = str(text or "").strip().lower().replace("字节", "").replace("b", "")
        if not text:
            return 0
        import re as _re
        match = _re.fullmatch(r"(\d+(?:\.\d+)?)\s*([kmg]?)", text)
        if not match:
            return 0
        scale = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}[match.group(2)]
        return int(float(match.group(1)) * scale)

    def library_advanced_filters(self):
        """ISBN / 出版年区间 / 文件大小区间的高级筛选。"""
        dialog = tk.Toplevel(self.root)
        dialog.title('高级筛选')
        dialog.transient(self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=16)
        body.pack(fill='both', expand=True)

        def add_row(row, label, first, second=None, hint=''):
            ttk.Label(body, text=label).grid(row=row, column=0, sticky='w', pady=5)
            entry = ttk.Entry(body, textvariable=first, width=18)
            entry.grid(row=row, column=1, sticky='w', pady=5)
            if second is not None:
                ttk.Label(body, text='～').grid(row=row, column=2, padx=4)
                ttk.Entry(body, textvariable=second, width=18).grid(row=row, column=3, sticky='w', pady=5)
            if hint:
                ttk.Label(body, text=hint, style='Muted.TLabel').grid(row=row, column=4, sticky='w', padx=(10, 0))
            return entry

        isbn_entry = add_row(0, 'ISBN', self.library_isbn, hint='可带或不带连字符')
        add_row(1, '出版年', self.library_year_from, self.library_year_to, hint='如 2000～2010')
        add_row(2, '文件大小', self.library_size_from, self.library_size_to, hint='如 1M～20M，留空不限')

        def apply_filters(event=None):
            for text, var in ((self.library_year_from.get(), self.library_year_from),
                              (self.library_year_to.get(), self.library_year_to)):
                if text.strip() and not text.strip().isdigit():
                    messagebox.showinfo('高级筛选', '出版年要填整数，例如 2005。', parent=dialog)
                    return
            dialog.destroy()
            self.refresh_library(1)

        def reset():
            for var in (self.library_isbn, self.library_year_from, self.library_year_to,
                        self.library_size_from, self.library_size_to):
                var.set('')
            dialog.destroy()
            self.refresh_library(1)

        buttons = ttk.Frame(body)
        buttons.grid(row=3, column=0, columnspan=5, sticky='e', pady=(14, 0))
        action_button(buttons, text='重置', command=reset).pack(side='left', padx=4)
        action_button(buttons, text='应用筛选', icon='check', command=apply_filters).pack(side='left', padx=4)
        dialog.bind('<Return>', apply_filters)
        dialog.bind('<Escape>', lambda event: dialog.destroy())
        isbn_entry.focus_set()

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
        menu.add_command(label='内置预览（EPUB）', command=self.library_preview,
                         state='normal' if len(records) == 1 else 'disabled')
        menu.add_command(label='封面墙（当前页）', command=self.library_cover_grid,
                         state='normal' if self.library_table.tree.get_children() else 'disabled')
        menu.add_command(label='分组浏览（作者/年份/出版社/格式）', command=self.library_browse_groups)
        menu.add_separator()
        menu.add_command(label='按当前命名模板重排文件…', command=self.library_rename_by_template)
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

    # —— 按命名模板重排已下载文件（§4.4） ——

    def library_rename_by_template(self):
        """按当前命名模板重排书库文件：先预览计划，确认后才移动。

        处理的是整个书库（不只是当前页/当前勾选）：改模板后旧文件不统一，
        要一次全排；页面上无法一次装下 5 万条，所以用后台线程取记录、弹窗预览。
        """
        template = (getattr(self.ctx.settings, 'filename_template', '') or '').strip()
        if not template:
            messagebox.showinfo('按模板重排', '还没有设置命名模板。\n请先到“设置 → 下载与格式”填写模板并保存。',
                                parent=self.root)
            return
        base_dir = self.ctx.settings.download_dir or ''
        if not base_dir:
            messagebox.showinfo('按模板重排', '还没有设置保存目录。', parent=self.root)
            return

        def work():
            records, _ = self.ctx.db.library(limit=1000000, offset=0)
            return plan_rename(records, base_dir=base_dir, template=template)

        def done(plan):
            self._show_rename_plan(plan)

        self.run_async(work, on_done=done, name='计算重排计划')

    def _show_rename_plan(self, plan):
        from ..naming import preview as template_preview
        dialog = tk.Toplevel(self.root)
        dialog.title('按模板重排文件')
        dialog.transient(self.root)
        dialog.minsize(760, 420)
        if not self._restore_dialog_geometry(dialog, getattr(self.ctx.settings, 'rename_plan_geometry', '')):
            dialog.geometry('980x600')
        ttk.Label(dialog, text='模板：%s' % plan.template, style='Heading.TLabel',
                  padding=(14, 12, 14, 2)).pack(anchor='w')
        ttk.Label(dialog, text='示例：%s' % template_preview(plan.template),
                  style='Muted.TLabel', padding=(14, 0, 14, 6)).pack(anchor='w')
        summary = '将移动 %d 个文件；已符合模板 %d 个；跳过 %d 个' % (
            len(plan.moves), len(plan.unchanged), len(plan.skipped))
        ttk.Label(dialog, text=summary, padding=(14, 0, 14, 6)).pack(anchor='w')
        table = DataTable(dialog, columns=[('state', '状态', 90), ('title', '书名', 200),
                                           ('before', '现在的位置', 300), ('after', '重排后', 300)], height=14)
        table.frame.pack(fill='both', expand=True, padx=14)
        table.configure_layout(['state', 'title', 'before', 'after'],
                               saved=self.ctx.settings.table_layouts.get('rename_plan'),
                               on_change=lambda layout: self._save_table_layout('rename_plan', layout))
        for index, item in enumerate(plan.items):
            if item.skipped:
                state = '跳过'
            elif item.changed:
                state = '移动' + ('（重名）' if item.conflict else '')
            else:
                state = '已符合'
            table.add((state, item.title, describe(item, base_dir=plan.base_dir),
                       describe(item, base_dir=plan.base_dir) if not item.changed else
                       os.path.relpath(item.target, plan.base_dir) if not item.target.startswith('..') else item.target),
                      tags=(('odd',) if index % 2 else ()))
        if not plan.items:
            table.set_empty_state('书库里没有可处理的记录。')

        footer = ttk.Frame(dialog, padding=(14, 8, 14, 12))
        footer.pack(fill='x')
        status = tk.StringVar(master=self.root, value='')
        ttk.Label(footer, textvariable=status, style='Muted.TLabel').pack(side='left')

        # 记住弹窗尺寸/位置：拖动或缩放时记录，关闭时写回设置（与“今日完成”一致）
        geometry_state = {'value': ''}

        def remember_geometry(event):
            if event.widget is dialog:
                geometry_state['value'] = dialog.geometry()

        def save_geometry():
            value = geometry_state['value']
            if value and value != getattr(self.ctx.settings, 'rename_plan_geometry', ''):
                self.ctx.settings.rename_plan_geometry = value
                try:
                    self.ctx.config_manager.save(self.ctx.settings)
                except OSError as exc:
                    log.warning('保存重排窗口尺寸失败：%s', exc)

        def close():
            save_geometry()
            dialog.destroy()

        dialog.bind('<Configure>', remember_geometry, add='+')
        dialog.bind('<Destroy>', lambda event: save_geometry() if event.widget is dialog else None, add='+')

        def execute():
            moves = plan.moves
            if not moves:
                messagebox.showinfo('按模板重排', '没有需要移动的文件。', parent=dialog)
                return
            if not messagebox.askyesno('按模板重排',
                                       '将移动 %d 个文件，并更新书库记录。\n重名会自动加序号，不会覆盖已有文件。\n\n继续？' % len(moves),
                                       parent=dialog):
                return
            confirm_button.configure(state='disabled')
            status.set('正在移动 %d 个文件…' % len(moves))

            def work():
                return apply_rename(plan, update_path=lambda record_id, path: self.ctx.db.relink_download(record_id, path))

            def done(result):
                dialog.destroy()
                self.refresh_library()
                self._refresh_home_recent()
                message = '已移动 %d 个文件' % result['moved']
                if result['skipped']:
                    message += '；跳过 %d 个' % result['skipped']
                if result['failed']:
                    message += '；%d 个失败（详见日志）' % result['failed']
                self.toast(message, 'warning' if result['failed'] else 'success')

            self.run_async(work, on_done=done, name='按模板重排文件')

        confirm_button = action_button(footer, text='开始重排', icon='check', command=execute)
        confirm_button.pack(side='right')
        action_button(footer, text='关闭', command=close).pack(side='right', padx=6)
        dialog.protocol('WM_DELETE_WINDOW', close)
        dialog.bind('<Escape>', lambda e: close())
