"""可折叠搜索条件、跨页书单、命名搜索和导入导出入口。"""
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
from .. import config
from ..models import normalize_year
from .widgets import action_button, DataTable, book_iid, book_row, BOOK_COLUMNS, YEAR_FILTER_LABELS, year_filter_state


class SearchToolsMixin:
    def build_advanced_search(self, parent):
        self.search_advanced_frame = ttk.LabelFrame(parent, text='高级条件', padding=8)
        self._search_advanced = {key: tk.StringVar(master=self.root) for key in
            ('title', 'author', 'isbn', 'year_from', 'year_to', 'extension', 'min_size', 'max_size')}
        labels = [('title', '书名'), ('author', '作者'), ('isbn', 'ISBN'), ('extension', '格式'),
                  ('year_from', '出版年起'), ('year_to', '出版年止'), ('min_size', '最小 MiB'), ('max_size', '最大 MiB')]
        for i, (key, label) in enumerate(labels):
            row, col = divmod(i, 4)
            ttk.Label(self.search_advanced_frame, text=label + '：').grid(row=row, column=col * 2, sticky='w', padx=3)
            if key == 'extension':
                entry = ttk.Combobox(self.search_advanced_frame, textvariable=self._search_advanced[key],
                    values=['', 'EPUB', 'PDF', 'MOBI', 'AZW3', 'TXT'], width=9, state='readonly')
            else:
                entry = ttk.Entry(self.search_advanced_frame, textvariable=self._search_advanced[key], width=11)
            entry.grid(row=row, column=col * 2 + 1, sticky='ew', padx=3, pady=3)
            entry.bind('<Return>', lambda e: self.do_search(1))
            self.search_advanced_frame.columnconfigure(col * 2 + 1, weight=1)
        self.search_year_filter = tk.StringVar(master=self.root, value='全部')
        ttk.Label(self.search_advanced_frame, text='年份筛选：').grid(row=2, column=0, sticky='w', padx=3, pady=(5, 0))
        year_combo = ttk.Combobox(self.search_advanced_frame, textvariable=self.search_year_filter,
                                  values=list(YEAR_FILTER_LABELS), width=10, state='readonly')
        year_combo.grid(row=2, column=1, sticky='ew', padx=3, pady=(5, 0))
        year_combo.bind('<<ComboboxSelected>>', lambda e: self._toggle_search_year_filter())
        ttk.Label(self.search_advanced_frame, text='书名 / 作者 / ISBN 合并为服务器关键词；大小仅筛选本页；只看无年份时不发送年份范围。',
                  style="Muted.TLabel").grid(row=2, column=2, columnspan=6, sticky='w', pady=(5, 0))
        self.search_advanced_clear = action_button(self.search_advanced_frame, text='清空条件', icon='close',
                                                   command=self.clear_advanced_search)
        self.search_advanced_clear.grid(row=2, column=8, sticky='e', padx=(8, 0), pady=(5, 0))

    def clear_advanced_search(self, *, notify=True):
        """一键清空高级筛选的全部输入（含年份筛选），不自动发起搜索。"""
        for var in self._search_advanced.values():
            var.set('')
        self.search_year_filter.set(YEAR_FILTER_LABELS[0])
        if notify:
            self.toast('已清空高级筛选条件')

    def toggle_advanced_search(self):
        frame = self.search_advanced_frame
        if frame.winfo_manager():
            frame.pack_forget()
        else:
            frame.pack(fill='x', before=self.search_filters_frame, pady=(4, 8))

    def search_conditions(self):
        values = {k: v.get().strip() for k, v in self._search_advanced.items()}
        no_year = year_filter_state(self.search_year_filter.get()) == 'none'
        options = {}
        for key in ('year_from', 'year_to'):
            if no_year:
                options[key] = 0   # 只看无年份：年份范围对服务端不再有意义
                continue
            options[key] = int(values[key]) if values[key] else 0
            if options[key] and not 1 <= options[key] <= 9999:
                raise ValueError('出版年份必须在 1 到 9999 之间')
        if options['year_from'] and options['year_to'] and options['year_from'] > options['year_to']:
            raise ValueError('起始出版年份不能大于结束年份')
        bounds = [float(values[key]) if values[key] else 0 for key in ('min_size', 'max_size')]
        import math
        if any(v < 0 or not math.isfinite(v) for v in bounds) or (bounds[1] and bounds[0] > bounds[1]):
            raise ValueError('请输入有效的大小范围（MiB）')
        options['extensions'] = [values['extension'].lower()] if values['extension'] else []
        options['order'] = 'date' if self.search_server_order_var.get() == '最新收录' else ''
        query = ' '.join(dict.fromkeys(v for v in [self.search_var.get().strip(), values['title'], values['author'], values['isbn']] if v))
        return query, options, tuple(int(v * 1024 * 1024) for v in bounds)

    def filter_page_size(self, books, bounds):
        low, high = bounds
        result = [b for b in books if (not low or b.filesize >= low) and (not high or (b.filesize > 0 and b.filesize <= high))]
        state = year_filter_state(self.search_year_filter.get())
        if state == 'none':
            result = [b for b in result if not normalize_year(b.year)]
        elif state == 'has':
            result = [b for b in result if normalize_year(b.year)]
        return result

    def jump_search_page(self):
        try:
            page = int(self.search_jump_var.get())
            if page < 1 or self._search_total_pages and page > self._search_total_pages:
                raise ValueError()
        except ValueError:
            messagebox.showinfo('跳页', '请输入当前结果范围内的页码', parent=self.root)
            return
        self.do_search(page)

    def search_more_menu(self):
        menu = tk.Menu(self.root, tearoff=False)
        books = self._selected_search_books()
        focus = self._search_books.get(self.search_table.tree.focus())
        single = focus or (books[0] if len(books) == 1 else None)
        for text, callback, enabled in (
            ('复制书名', lambda: self.copy_book_field('title'), bool(books)),
            ('复制作者', lambda: self.copy_book_field('author'), bool(books)),
            ('打开详情', lambda: self.show_book_detail_dialog(single), single is not None),
            ('打开网页', lambda: self.open_book_page(single), single is not None),
            ('封面墙', self.search_cover_grid, bool(self.search_table.tree.get_children())),
            ('暂存选中到跨页清单', lambda: self.stage_books(books), bool(books)),
            ('查看跨页清单', self.show_book_basket, bool(self._book_basket)),
            ('保存本次搜索', self.save_search_preset, True),
            ('常用搜索 / 作者', self.show_search_presets, True),
            ('离线查看当前条件', lambda: self.do_search(1, offline=True), True),
            ('导入书目链接', self.import_book_links, True),
            ('按 ISBN 批量查找', self.import_isbn_list, True),
        ):
            menu.add_command(label=text, command=callback, state='normal' if enabled else 'disabled')
        rows = bool(self.search_table.tree.get_children())
        menu.add_separator()
        menu.add_command(label='全选本页 PDF', command=lambda: self.select_search_format('pdf'), state='normal' if rows else 'disabled')
        menu.add_command(label='全选本页 EPUB', command=lambda: self.select_search_format('epub'), state='normal' if rows else 'disabled')
        self.search_more = menu
        menu.post(self.search_more_button.winfo_rootx(), self.search_more_button.winfo_rooty() + self.search_more_button.winfo_height())

    def search_cover_grid(self):
        """把当前页搜索结果做成封面墙（复用本地封面缓存，不额外联网）。"""
        books = [(iid, self._search_books.get(iid)) for iid in self.search_table.tree.get_children()]
        self.show_cover_grid('search_table', books, '搜索结果')

    def stage_books(self, books):
        for book in books:
            self._book_basket[(book.id, book.hash, book.extension.lower())] = book
        self.basket_count_var.set('跨页清单 %d 本' % len(self._book_basket))
        self._sync_search_selection()

    def show_book_basket(self):
        dialog = tk.Toplevel(self.root)
        dialog.title('跨页选书清单')
        dialog.transient(self.root)
        dialog.geometry('880x560')
        ttk.Label(dialog, text='仅包含明确暂存的版本；本页勾选不会自动跨页保留。', padding=12).pack(anchor='w')
        table = DataTable(dialog, [('checked', '选择', 44), *BOOK_COLUMNS], height=15)
        table.configure_layout(['checked', 'title', 'author', 'year', 'extension', 'size'],
            saved=self.ctx.settings.table_layouts.get('basket'),
            on_change=lambda layout: self._save_table_layout('basket', layout))
        table.frame.pack(fill='both', expand=True, padx=12)
        from .table_tools import CheckSelection
        checks = CheckSelection(table)
        mapping = {}
        self.bind_book_table_actions(table, lambda: mapping)
        for book in self._book_basket.values():
            iid = book_iid('basket', book)
            mapping[iid] = book
            table.add(book_row(book), iid=iid)
        self.douban_loader.register(table, lambda: mapping)
        def selected():
            return [mapping[iid] for iid in table.selected()]
        def remove():
            for book in selected():
                self._book_basket.pop((book.id, book.hash, book.extension.lower()), None)
                table.delete(book_iid('basket', book))
            self.basket_count_var.set('跨页清单 %d 本' % len(self._book_basket))
        def clear():
            self._book_basket.clear()
            table.clear()
            self.basket_count_var.set('跨页清单 0 本')
        buttons = ttk.Frame(dialog, padding=12)
        buttons.pack(fill='x')
        for label, callback, role in [('下载勾选', lambda: self.add_books_to_queue(selected(), source='search'), 'primary'),
            ('全选清单', checks.select_all, 'secondary'), ('移除勾选', remove, 'danger'), ('清空清单', clear, 'danger'),
            ('导出清单', lambda: self.export_book_list(list(self._book_basket.values())), 'secondary')]:
            action_button(buttons, text=label, command=callback, role=role).pack(side='left', padx=3)
        action_button(buttons, text='关闭', command=dialog.destroy).pack(side='right')
        self._basket_dialog = dialog

    def save_search_preset(self, author=''):
        name = simpledialog.askstring('保存常用搜索', '名称（可填作者名或筛选用途）：', parent=self.root,
                                      initialvalue=author or self.search_var.get())
        if not name:
            return
        preset = {'name': name.strip(), 'query': author or self.search_var.get(),
            'language': self.search_language_var.get(), 'advanced': {k: v.get() for k, v in self._search_advanced.items()},
            'newbooks': dict(self.ctx.settings.newbooks_filter)}
        self.ctx.settings.saved_searches = [p for p in self.ctx.settings.saved_searches if p.get('name') != name.strip()][-49:] + [preset]
        self.ctx.config_manager.save(self.ctx.settings)

    def show_search_presets(self):
        dialog = tk.Toplevel(self.root)
        dialog.title('常用搜索 / 关注作者与收录条件')
        dialog.transient(self.root)
        presets = list(self.ctx.settings.saved_searches)
        listing = tk.Listbox(dialog, width=62, height=12)
        listing.pack(fill='both', expand=True, padx=14, pady=14)
        for preset in presets:
            listing.insert('end', preset.get('name', '未命名'))
        def use(offline=False, newbooks=False):
            if not listing.curselection():
                return
            preset = presets[listing.curselection()[0]]
            dialog.destroy()
            if newbooks:
                self.apply_newbook_preset(preset.get('newbooks', {}), offline=offline)
                return
            self.search_var.set(preset.get('query', ''))
            self.search_language_var.set(preset.get('language', config.LANGUAGE_LABELS[config.LANGUAGE_ALL]))
            for k, var in self._search_advanced.items():
                var.set(preset.get('advanced', {}).get(k, ''))
            self.show_page('search')
            self.do_search(1, offline=offline)
        def remove():
            if listing.curselection():
                index = listing.curselection()[0]
                presets.pop(index)
                listing.delete(index)
                self.ctx.settings.saved_searches = presets
                self.ctx.config_manager.save(self.ctx.settings)
        controls = ttk.Frame(dialog, padding=12)
        controls.pack(fill='x')
        for text, callback in [('搜索', lambda: use()), ('离线查看', lambda: use(True)),
            ('使用收录条件', lambda: use(newbooks=True)), ('删除条件', remove)]:
            action_button(controls, text=text, command=callback).pack(side='left', padx=3)
        action_button(controls, text='关闭', command=dialog.destroy).pack(side='right')
