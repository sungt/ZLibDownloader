"""可折叠搜索条件、跨页书单、命名搜索和导入导出入口。"""
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog
from .. import config
from ..models import normalize_year
from .widgets import action_button, DataTable, book_iid, book_row, BOOK_COLUMNS, YEAR_FILTER_LABELS, year_filter_state


class SearchToolsMixin:
    def build_advanced_search(self, parent=None):
        from .flow_toolbar import FlowToolbar
        from .search_state import AVAILABILITY_LABELS
        if not hasattr(self, '_search_advanced'):
            self._search_advanced = {key: tk.StringVar(master=self.root) for key in
                ('title', 'author', 'isbn', 'year_from', 'year_to', 'extension', 'min_size', 'max_size')}
            self.search_year_filter = tk.StringVar(master=self.root, value='全部')
            self.search_advanced_dialog = None
        if parent is not None:
            return  # 启动时只建立条件状态；用户首次打开时再创建窗口。
        dialog = self.search_advanced_dialog = tk.Toplevel(self.root)
        dialog.withdraw()
        dialog.title('高级搜索条件')
        dialog.transient(self.root)
        scale = getattr(self, '_ui_scale', 1)
        width = min(round(900 * scale), self.root.winfo_screenwidth() - 80)
        height = min(round(510 * scale), self.root.winfo_screenheight() - 100)
        dialog.geometry('%dx%d' % (width, height))
        dialog.minsize(min(round(760*scale), width), min(round(480*scale), height))
        dialog.protocol('WM_DELETE_WINDOW', dialog.withdraw)
        dialog.bind('<Escape>', lambda event: dialog.withdraw())
        self.search_advanced_frame = ttk.LabelFrame(dialog, text='服务器条件；大小和年份三态只筛选当前页', padding=12)
        self.search_advanced_frame.pack(fill='both', expand=True, padx=12, pady=12)
        labels = [('title', '书名'), ('author', '作者'), ('isbn', 'ISBN'), ('extension', '格式'),
                  ('year_from', '出版年起'), ('year_to', '出版年止'), ('min_size', '本页最小 MiB'), ('max_size', '本页最大 MiB')]
        for index, (key, label) in enumerate(labels):
            row, col = divmod(index, 2)
            ttk.Label(self.search_advanced_frame, text=label + '：').grid(row=row, column=col*2, sticky='w', padx=(0, 8), pady=5)
            if key == 'extension':
                entry = ttk.Combobox(self.search_advanced_frame, textvariable=self._search_advanced[key],
                                     values=['', *config.SUPPORTED_EXTENSIONS], width=12, state='readonly')
            else:
                entry = ttk.Entry(self.search_advanced_frame, textvariable=self._search_advanced[key], width=14)
            entry.grid(row=row, column=col*2+1, sticky='ew', padx=(0, 14), pady=5)
            entry.bind('<Return>', lambda event: self.apply_advanced_search())
            self.search_advanced_frame.columnconfigure(col*2+1, weight=1)
        local = FlowToolbar(dialog)
        local.pack(fill='x', padx=12, pady=(0, 8))
        for text, var, values, width in [
            ('本页年份：', self.search_year_filter, list(YEAR_FILTER_LABELS), 12),
            ('隐藏方式：', self.search_availability_var, list(AVAILABILITY_LABELS.values()), 15),
            ('次级排序：', self.search_secondary_var, ['书名', '大小'], 8)]:
            group = local.group()
            ttk.Label(group, text=text).pack(side='left')
            combo = ttk.Combobox(group, textvariable=var, values=values, width=width, state='readonly')
            combo.pack(side='left')
        controls = FlowToolbar(dialog)
        controls.pack(fill='x', padx=12, pady=(0, 12))
        self.search_advanced_clear = controls.add(action_button(controls, text='清空条件', icon='close', command=self.clear_advanced_search))
        controls.add(action_button(controls, text='应用并搜索', icon='search', role='primary', command=self.apply_advanced_search))
        controls.add(action_button(controls, text='关闭', command=dialog.withdraw))
        self.search_force_check = controls.add(ttk.Checkbutton(controls, text='强制刷新缓存', variable=self.search_force_var))

    def apply_advanced_search(self):
        try:
            self.search_conditions()
        except (ValueError, OverflowError) as exc:
            messagebox.showinfo('搜索条件', str(exc), parent=self.search_advanced_dialog)
            return
        self._toggle_search_only_undownloaded()
        self.search_advanced_dialog.withdraw()
        self.do_search(1)

    def clear_advanced_search(self, *, notify=True):
        for var in self._search_advanced.values():
            var.set('')
        self.search_year_filter.set(YEAR_FILTER_LABELS[0])
        if notify:
            self.toast('已清空高级筛选条件，应用并搜索后生效')

    def toggle_advanced_search(self):
        dialog = self.search_advanced_dialog
        if dialog is None or not dialog.winfo_exists():
            self.build_advanced_search()
            dialog = self.search_advanced_dialog
        if dialog.state() == 'withdrawn':
            dialog.deiconify()
            dialog.lift()
        else:
            dialog.withdraw()

    def snapshot_search(self):
        from .search_state import snapshot
        return snapshot(self)

    def apply_saved_search(self, preset):
        from .search_state import restore
        restore(self, preset)

    def refresh_search_filter_summary(self):
        if not hasattr(self, 'search_pager'):
            return
        from .search_state import summary
        state = self.snapshot_search()
        parts = summary(state)
        applied = getattr(self, '_applied_search_state', None)
        keys = ('query', 'language', 'advanced', 'year_filter', 'server_order')
        pending = bool(applied and any(state.get(key) != applied.get(key) for key in keys))
        self.search_filter_summary.set(parts or (['条件已修改，搜索后生效'] if pending else []))
        if pending:
            self.search_filter_summary.value.set('条件已修改，搜索后生效：' + (' · '.join(parts) or '已清除额外筛选'))
        if not parts:
            self.search_filter_summary.clear.configure(state='disabled')
        self.search_filters_frame.refresh()

    def reset_search_filters(self):
        self.cancel_search_wait()
        self._last_search_retry = None
        self._last_search_retry_state = None
        self.search_filters_frame.show(self.search_retry_button, False)
        query = self.search_var.get()
        self.apply_saved_search({'query': query})
        self._search_size_bounds = (0, 0)
        if query.strip():
            self.do_search(1)
        else:
            self.search_table.clear()
            self._search_books.clear()
            self._last_search_page = None
            self._applied_search_state = None
            self._search_original_books = []
            self._search_groups.clear()
            self._search_page, self._search_total_pages = 1, 0
            self.search_pager.set_page(1, 0)
            self.search_status_var.set('已清除筛选；输入书名、作者或 ISBN 开始搜索。')
            self._sync_search_selection()
            self.refresh_search_filter_summary()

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
        self.search_pager.jump()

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
            ('图片找书：AI 识别书架照片', lambda: self.show_page('vision'), True),
            ('按书名清单批量匹配…', self.import_title_list, True),
            ('关注当前搜索（有新书时提醒）', self.follow_current_search, True),
            ('管理关注…', self.show_watches, True),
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

    def load_book_basket(self):
        from .book_basket import load_basket
        return load_basket(self)

    def stage_books(self, books):
        from .book_basket import save_basket
        if not books:
            self.toast('请先勾选要暂存的书目', 'warning')
            return
        before = len(self._book_basket)
        save_basket(self, [*self._book_basket.values(), *books])
        self.toast('清单已自动保存：新增 %d 本，共 %d 本' % (len(self._book_basket)-before, len(self._book_basket)), 'success')

    def show_book_basket(self):
        from .book_basket import show_basket
        return show_basket(self)

    def save_search_preset(self, author=''):
        name = simpledialog.askstring('保存常用搜索', '名称（可填作者名或筛选用途）：', parent=self.root,
                                      initialvalue=author or self.search_var.get())
        if not name:
            return
        preset = self.snapshot_search()
        if author:
            preset.update(query=author, advanced={key: '' for key in self._search_advanced}, year_filter='全部')
        preset.update(name=name.strip(), newbooks=dict(self.ctx.settings.newbooks_filter))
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
        preview = tk.StringVar(master=dialog)
        ttk.Label(dialog, textvariable=preview, wraplength=620, padding=(14, 0, 14, 8), style='Muted.TLabel').pack(fill='x')
        def show_summary(event=None):
            if listing.curselection():
                from .search_state import summary
                preset = presets[listing.curselection()[0]]
                preview.set('关键词：%s；%s；服务器排序：%s' % (preset.get('query', ''), ' · '.join(summary(preset)) or '无额外筛选', preset.get('server_order', '相关性')))
        listing.bind('<<ListboxSelect>>', show_summary)
        def use(offline=False, newbooks=False):
            if not listing.curselection():
                return
            preset = presets[listing.curselection()[0]]
            dialog.destroy()
            if newbooks:
                self.apply_newbook_preset(preset.get('newbooks', {}), offline=offline)
                return
            self.apply_saved_search(preset)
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
