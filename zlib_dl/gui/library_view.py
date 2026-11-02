"""本地书库独立于下载事件历史；文件状态、收藏、标签和阅读进度。"""
import os
import tkinter as tk
from tkinter import ttk, messagebox
from .. import config
from ..logs import log
from ..models import Book
from ..netutil import human_size
from ..services.douban import text_for
from .pager import PagerBar
from .widgets import DataTable, action_button, YEAR_FILTER_LABELS, year_filter_state
from .table_tools import CheckSelection, deletion_rows
from ..services.rename import apply_rename, describe, plan_rename
from .library_catalog import CatalogMixin, ORIGINS
from ..epub_quality import FILTER_CHOICES as QUALITY_CHOICES, summary as quality_summary


class LibraryMixin(CatalogMixin):
    @staticmethod
    def library_book(record):
        return Book(id=str(record['book_id']), hash=record['book_hash'], title=record['title'], author=record['author'],
            extension=record['extension'], language=record['language'], filesize=record['filesize'], cover=record['cover'],
            year=record.get('year') or '', publisher=record.get('publisher') or '', isbn=record.get('isbn') or '')
    def _build_library_page(self, parent):
        from .flow_toolbar import FlowToolbar, FilterSummary
        from .widgets import placeholder
        self.library_query = tk.StringVar(master=self.root)
        self.library_tag = tk.StringVar(master=self.root)
        self.library_origin = tk.StringVar(master=self.root, value='全部来源')
        self.library_format = tk.StringVar(master=self.root, value='全部格式')
        self.library_read = tk.StringVar(master=self.root, value='全部阅读状态')
        self.library_favorite = tk.BooleanVar(master=self.root, value=False)
        self.library_year_filter = tk.StringVar(master=self.root, value='全部')
        self.library_group_field = tk.StringVar(master=self.root)
        self.library_group_value = tk.StringVar(master=self.root)
        self.library_isbn = tk.StringVar(master=self.root)
        self.library_year_from = tk.StringVar(master=self.root)
        self.library_year_to = tk.StringVar(master=self.root)
        self.library_size_from = tk.StringVar(master=self.root)
        self.library_size_to = tk.StringVar(master=self.root)
        refresh = lambda event=None: self.refresh_library(1)

        # 第一行：标题、查找、格式、查询、筛选面板开关、导入与管理（与“最近收录”同一套两行布局）
        header = self.library_header = FlowToolbar(parent)
        header.pack(fill='x', pady=(0, 6))
        header.add(ttk.Label(header, text='本地书库', style='Heading.TLabel'))
        entry = header.add(ttk.Entry(header, textvariable=self.library_query, width=22))
        entry.bind('<Return>', refresh)
        placeholder(entry, self.library_query, '书名 / 作者 / ISBN，回车查询')
        fmt = header.add(ttk.Combobox(header, textvariable=self.library_format,
                                      values=['全部格式', *config.SUPPORTED_EXTENSIONS], width=9, state='readonly'))
        fmt.bind('<<ComboboxSelected>>', refresh)
        header.add(action_button(header, text='查询', icon='search', role='primary', command=refresh))
        self.library_tools_var = tk.StringVar(master=self.root, value='筛选 ▾')
        header.add(action_button(header, textvariable=self.library_tools_var, icon='sort', command=self._toggle_library_tools))
        manage = header.add(action_button(header, text='导入与管理', icon='folder', command=lambda: self._library_manage_menu(manage)))
        # “撤销标签修改”只在有可撤销的修改时出现
        self.library_undo_group = header.group()
        self.library_undo_button = action_button(self.library_undo_group, text='撤销标签修改', icon='refresh',
                                                 command=self.undo_library_edit, state='disabled')
        self.library_undo_button.pack(side='left')
        header.show(self.library_undo_group, False)

        # 折叠面板：其余筛选条件
        panel = self.library_tools_panel = FlowToolbar(parent, style='Panel.TFrame', padding=(10, 6))
        read = panel.add(ttk.Combobox(panel, textvariable=self.library_read, values=['全部阅读状态', '未读', '在读', '已读'],
                                      width=12, state='readonly'))
        read.bind('<<ComboboxSelected>>', refresh)
        panel.add(ttk.Checkbutton(panel, text='仅收藏', variable=self.library_favorite, style='Panel.TCheckbutton', command=refresh))
        from ..rating_filter import RATING_CHOICES
        self.library_rating = tk.StringVar(master=self.root, value=RATING_CHOICES[0])
        rating = panel.add(ttk.Combobox(panel, textvariable=self.library_rating, values=RATING_CHOICES, width=9, state='readonly'))
        rating.bind('<<ComboboxSelected>>', refresh)
        year_group = panel.group(style='Panel.TFrame')
        ttk.Label(year_group, text='年份：', style='Panel.TLabel').pack(side='left')
        year = ttk.Combobox(year_group, textvariable=self.library_year_filter, values=list(YEAR_FILTER_LABELS), width=10, state='readonly')
        year.pack(side='left')
        year.bind('<<ComboboxSelected>>', refresh)
        tag_group = panel.group(style='Panel.TFrame')
        ttk.Label(tag_group, text='标签：', style='Panel.TLabel').pack(side='left')
        tag_entry = ttk.Entry(tag_group, textvariable=self.library_tag, width=10)
        tag_entry.pack(side='left')
        tag_entry.bind('<Return>', refresh)
        source = panel.add(ttk.Combobox(panel, textvariable=self.library_origin, values=list(ORIGINS), width=10, state='readonly'))
        source.bind('<<ComboboxSelected>>', refresh)
        self.library_quality = tk.StringVar(master=self.root, value=QUALITY_CHOICES[0])
        quality = panel.add(ttk.Combobox(panel, textvariable=self.library_quality, values=QUALITY_CHOICES, width=10, state='readonly'))
        quality.bind('<<ComboboxSelected>>', refresh)
        panel.add(action_button(panel, text='高级筛选', icon='search', command=self.library_advanced_filters))
        panel.add(action_button(panel, text='显示列', command=lambda: self.library_table.show_columns_menu()))

        # 第二行：对所选书目的操作
        actions = self.library_actions_bar = FlowToolbar(parent)
        actions.pack(fill='x', pady=(0, 5))
        self.library_action_buttons = {}
        for label, callback, icon in [('预览', self.library_preview, 'book'), ('打开文件', self.library_open, 'book'),
                                     ('修复路径', self.library_relink, 'folder'), ('收藏 / 取消', self.library_toggle_favorite, 'check'),
                                     ('标签与阅读', self.library_edit, 'edit'), ('按模板重排', self.library_rename_by_template, 'edit'),
                                     ('更多操作', self.library_more_menu, 'settings')]:
            self.library_action_buttons[label] = actions.add(action_button(actions, text=label, icon=icon, command=callback))
        self.library_filter_summary = FilterSummary(parent, command=self.reset_library_filters)
        self.library_filter_summary.pack(fill='x', pady=(0, 5))
        self.library_table = DataTable(parent, [('checked', '选择', 44), ('status', '本地状态', 100), ('title', '书名', 280),
            ('author', '作者', 120), ('douban_rating', '豆瓣评分', 72), ('year', '年份', 56), ('extension', '格式', 60), ('quality', '底本', 120), ('size', '大小', 80), ('read', '阅读', 64), ('tags', '标签', 120),
            ('path', '文件路径', 340), ('publisher', '出版社', 160), ('origin', '来源', 100), ('added', '登记时间', 160)], height=18, on_double_click=self.library_double_click)
        self.library_table.frame.pack(fill='both', expand=True)
        self.library_table.tree.bind('<Delete>', self._library_delete_selected)
        self.library_table.set_empty_state('书库里没有符合条件的书。\n可下载图书或导入已有电子书。',
                                           action_text='去搜索', command=lambda: self.show_page('search'), icon='search')
        self.library_table.configure_layout(['checked', 'status', 'title', 'year', 'extension', 'quality', 'read', 'tags'])
        # 点表头按列排序（服务端排序 + 按页保存）；豆瓣评分按本地评分缓存排序后再分页
        self.library_table.enable_sort(self._sort_library_column,
                                       sortable=('title', 'author', 'douban_rating', 'year', 'extension', 'size', 'read'))
        self._library_sort = self.table_sort_state('library')
        self.library_table.set_sort_indicator(*self._library_sort)
        self._library_records = {}
        self.library_checks = CheckSelection(self.library_table, mode=lambda: self.ctx.settings.selection_click_mode,
                                             changed=self.sync_library_actions)
        self._library_page = 1
        self._library_request = 0
        self.library_status = tk.StringVar(master=self.root)
        self.library_pager = PagerBar(parent, on_page=self.refresh_library, on_size=self._library_size_changed,
                                      sizes=config.PAGE_SIZE_CHOICES['library'], size=self.page_size('library'),
                                      status_var=self.library_status, status_wraplength=470,
                                      extra=(('全选本页', self.library_checks.select_all, None),
                                             ('取消选择', self.library_checks.clear, None)))
        self.library_pager.frame.pack(side='bottom', before=self.library_table.frame, fill='x', pady=8)
        # 兼容旧属性名（测试与其它模块直接引用）
        self.library_prev, self.library_next = self.library_pager.prev, self.library_pager.next
        self.library_page_var = self.library_pager.page_var

    def _library_size_changed(self, size) -> None:
        if int(size) == self.page_size('library'):
            return
        self.set_page_size('library', size)
        self.refresh_library(1)

    def _on_show_library(self):
        self.refresh_library()

    def _sort_library_column(self, key):
        """点表头：同列再点一下换方向；新列默认升序，文件大小与年份先看大的。"""
        current, descending = getattr(self, '_library_sort', ('', False))
        if key == current:
            descending = not descending
        else:
            descending = key in ('size', 'year', 'douban_rating')
        self._library_sort = (key, descending)
        self._save_table_sort('library', key, descending)
        self.library_table.set_sort_indicator(key, descending)
        self.refresh_library(1)

    def jump_library_page(self):
        self.library_pager.jump()

    def library_filter_values(self):
        fmt, state = self.library_format.get(), self.library_read.get()
        return dict(query=self.library_query.get().strip(), extension='' if fmt == '全部格式' else fmt,
            read_state='' if state == '全部阅读状态' else state, favorite=self.library_favorite.get(),
            year_state=year_filter_state(self.library_year_filter.get()),
            isbn=self.library_isbn.get().strip(),
            year_from=self.library_year_from.get().strip(), year_to=self.library_year_to.get().strip(),
            group_field=self.library_group_field.get(), group_value=self.library_group_value.get(),
            min_size=self._parse_size(self.library_size_from.get()), max_size=self._parse_size(self.library_size_to.get()),
            tag=self.library_tag.get().strip(), origin=ORIGINS[self.library_origin.get()],
            quality='' if self.library_quality.get() == QUALITY_CHOICES[0] else self.library_quality.get())

    def refresh_library(self, page=None):
        filters = self.library_filter_values()
        page = max(1, page or self._library_page)
        self._library_request += 1
        request = self._library_request
        selected = self.library_table.selected()
        sort, descending = getattr(self, '_library_sort', ('', False))
        limit = self.page_size('library')
        from ..rating_filter import threshold
        minimum = threshold(self.library_rating.get()) if hasattr(self, 'library_rating') else 0.0
        hidden = [0]
        def work():
            if minimum or sort == 'douban_rating':
                # 豆瓣评分不在书库表里：取出全部符合条件的记录，按评分缓存筛选/排序后再分页
                from ..rating_filter import filter_items, passes, ratings_from_db, sort_items
                from ..services.douban import rating_key
                everything, _ = self.ctx.db.library(**filters, limit=10 ** 7, offset=0,
                                                    sort='' if sort == 'douban_rating' else sort, descending=descending)
                ratings = ratings_from_db(self.ctx.db, [(r['title'], r['author']) for r in everything])
                rating_of = lambda r: ratings.get(rating_key(r['title'], r['author']), (False, None))
                everything, hidden[0] = filter_items(everything, minimum, rating_of)
                if sort == 'douban_rating':
                    everything = sort_items(everything, rating_of, descending=descending)
                count = len(everything)
                records = everything[(page - 1) * limit:page * limit]
            else:
                records, count = self.ctx.db.library(**filters, limit=limit, offset=(page - 1) * limit,
                                                      sort=sort, descending=descending)
            for record in records:
                record['exists'] = os.path.isfile(record['file_path'])
            return records, count
        def done(result):
            if request != self._library_request:
                return
            records, count = result
            pages = max(1, (count + limit - 1) // limit)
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
                    record['extension'].upper(), quality_summary(record.get('quality') or ''),
                    human_size(record['filesize']), record['read_state'], record['tags'], record['file_path'], record.get('publisher') or '',
                    '本地导入' if record.get('origin') == 'local' else '网站下载', record.get('added_at') or record['downloaded_at']), iid=iid,
                    tags=('downloaded',) if record['exists'] else ('download_missing',))
            self.library_table.tree.selection_set([i for i in selected if self.library_table.exists(i)])
            self.library_checks.sync()
            # 翻页 / 换条件 / 换排序 → 顶部；编辑、检查底本后的原页重载 → 原位置
            self.library_table.show_view(('library', page, tuple(sorted(filters.items())), sort, descending,
                                          limit, minimum))
            self.library_status.set('共 %d 本 · 第 %d / %d 页 · 本页缺失 %d；“修复路径”可重新定位' % (
                count, page, pages, sum(not r['exists'] for r in records)) + '；Del 回收文件并移除记录')
            self.library_pager.set_page(page, pages)
            names = {'query': '查找', 'extension': '格式', 'read_state': '阅读', 'isbn': 'ISBN',
                     'year_from': '出版年起', 'year_to': '出版年止', 'min_size': '最小字节', 'max_size': '最大字节'}
            parts = ['%s %s' % (label, filters[key]) for key, label in names.items() if filters.get(key)]
            if filters.get('tag'):
                parts.append('精确标签 '+filters['tag'])
            if filters.get('origin'):
                parts.append('来源 '+('本地导入' if filters['origin'] == 'local' else '网站下载'))
            if filters.get('favorite'):
                parts.append('仅收藏')
            if filters.get('quality'):
                parts.append('底本 ' + filters['quality'])
            if minimum:
                parts.append('%s%s' % (self.library_rating.get(), '（另有 %d 本评分不达标未显示）' % hidden[0] if hidden[0] else ''))
            if filters.get('year_state'):
                parts.append('只看无年份' if filters['year_state'] == 'none' else '只看有年份')
            if filters.get('group_field'):
                labels = {'author': '作者', 'publisher': '出版社', 'year': '年份', 'extension': '格式'}
                parts.append('精确分组 %s：%s' % (labels[filters['group_field']], filters['group_value'] or '未填写'))
            self.library_filter_summary.set(parts)
            if not records:
                if parts:
                    self.library_table.set_empty_state('没有符合当前筛选的图书。', action_text='清除筛选', command=self.reset_library_filters)
                else:
                    self.library_table.set_empty_state('下载完成或导入的电子书会收入书库。', action_text='去搜索', command=lambda: self.show_page('search'))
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
        scale = self._ui_scale
        width, height = min(round(620*scale), dialog.winfo_screenwidth()-64), min(round(560*scale), dialog.winfo_screenheight()-72)
        dialog.minsize(min(round(520*scale), width), min(round(380*scale), height))
        if not self._restore_dialog_geometry(dialog, getattr(self.ctx.settings, 'library_groups_geometry', '')):
            dialog.geometry('%dx%d' % (width, height))
        ttk.Label(dialog, text='按作者、出版年、出版社或格式汇总书库；双击一组查看该组书目。',
                  style='Muted.TLabel', padding=(14, 12, 14, 4), wraplength=max(300, width-28),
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
            self.set_library_group(field, value)
            dialog.destroy()
            self.refresh_library(1)

        def clear_group():
            self.reset_library_filters(refresh=False)
            dialog.destroy()
            self.refresh_library(1)

        combo.bind('<<ComboboxSelected>>', refresh)
        table.tree.bind('<Double-1>', lambda event: apply_group())
        buttons = ttk.Frame(dialog, padding=(14, 0, 14, 12))
        buttons.pack(side='bottom', fill='x', before=table.frame)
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

    def set_library_group(self, field, value):
        self.reset_library_filters(refresh=False)
        self.library_group_field.set(field)
        self.library_group_value.set(value)
        if field == 'year':
            if value:
                self.library_year_from.set(value)
                self.library_year_to.set(value)
            else:
                self.library_year_filter.set('只看无年份')
        elif field == 'extension' and value:
            self.library_format.set(value.upper())

    def reset_library_filters(self, *, refresh=True):
        for var in (self.library_query, self.library_year_from, self.library_year_to,
                    self.library_isbn, self.library_size_from, self.library_size_to,
                    self.library_group_field, self.library_group_value, self.library_tag):
            var.set('')
        self.library_origin.set('全部来源')
        self.library_year_filter.set('全部')
        self.library_format.set('全部格式')
        self.library_read.set('全部阅读状态')
        self.library_favorite.set(False)
        if hasattr(self, 'library_quality'):
            self.library_quality.set(QUALITY_CHOICES[0])
        if hasattr(self, 'library_rating'):
            from ..rating_filter import ANY_LABEL
            self.library_rating.set(ANY_LABEL)
        if refresh:
            self.refresh_library(1)

    def library_rating_active(self) -> bool:
        from ..rating_filter import threshold
        return bool(threshold(self.library_rating.get()) or getattr(self, '_library_sort', ('', False))[0] == 'douban_rating')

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
        from .library_edit import show_editor
        return show_editor(self, self.selected_library())

    def undo_library_edit(self):
        edits = getattr(self, '_library_annotation_undo', [])
        if not edits:
            return
        count = self.ctx.db.undo_library_annotations(edits)
        self._library_annotation_undo = []
        self.set_library_undo(False)
        self.refresh_library()
        self.toast('已撤销 %d 本的标签与阅读状态修改；后续已修改的记录保持原样' % count, 'success')

    QUALITY_BATCH = 300

    def library_check_quality(self, records, *, quiet=False) -> int:
        """后台检查所选 EPUB 的底本质量；全部完成后刷新书库并提示。"""
        records = [r for r in records if str(r.get('extension') or '').lower() == 'epub'
                   and os.path.isfile(r.get('file_path') or '')][:self.QUALITY_BATCH]
        if not records:
            if not quiet:
                self.toast('所选书目里没有本地可用的 EPUB', 'warning')
            return 0
        pending = {'left': len(records), 'good': 0}

        def finished(path, result):
            self.post_to_ui('_library_quality_done', (pending, result))
        for record in records:
            self.ctx.downloads.start_quality_check(record['file_path'], record_id=int(record['id']), on_done=finished)
        if not quiet:
            self.toast('正在检查 %d 本 EPUB 的底本质量…' % len(records), 'info')
        return len(records)

    def _library_quality_done(self, data):
        from ..epub_quality import GOOD_BASE
        pending, result = data
        pending['left'] -= 1
        if GOOD_BASE in (result.get('labels') or []):
            pending['good'] += 1
        if pending['left'] <= 0:
            self.refresh_library()
            self.toast('底本质量检查完成：其中 %d 本适合精排' % pending['good'], 'success')

    def library_check_unchecked(self):
        def work():
            records, _ = self.ctx.db.library(quality='未检查', extension='epub', limit=self.QUALITY_BATCH, offset=0)
            return records
        def done(records):
            if not self.library_check_quality(records, quiet=True):
                self.toast('没有需要检查的 EPUB（都已检查过，或文件不在本地）', 'info')
            else:
                self.toast('正在检查 %d 本未检查过的 EPUB…' % len([r for r in records if os.path.isfile(r.get('file_path') or '')]), 'info')
        self.run_async(work, on_done=done, name='底本质量检查', silent_error=True)

    def library_quality_detail(self, record):
        from ..epub_quality import detail_lines
        title = record.get('title') or ''
        messagebox.showinfo('底本质量：%s' % title[:30], '\n'.join(detail_lines(record.get('quality') or '')), parent=self.root)

    def set_library_undo(self, enabled: bool) -> None:
        """“撤销标签修改”：有可撤销的修改才出现在第一行。"""
        self.library_undo_button.configure(state='normal' if enabled else 'disabled')
        self.library_header.show(self.library_undo_group, bool(enabled))

    def _toggle_library_tools(self, show=None):
        """展开 / 收起书库的筛选面板（第一行工具栏下方）。"""
        panel = self.library_tools_panel
        visible = bool(panel.winfo_manager())
        show = (not visible) if show is None else bool(show)
        if show and not visible:
            panel.pack(fill='x', pady=(0, 6), after=self.library_header)
        elif not show and visible:
            panel.pack_forget()
        self.library_tools_var.set('筛选 ▴' if show else '筛选 ▾')

    def _library_manage_menu(self, button):
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label='导入本地电子书…', command=self.library_import_local)
        menu.add_command(label='查询 / 扫描文件状态', command=lambda: self.refresh_library(1))
        menu.add_separator()
        menu.add_command(label='标签与智能分类…', command=self.library_categories)
        menu.add_command(label='作品、版次与文件…', command=self.library_relations)
        menu.add_command(label='分组浏览（作者/年份/出版社/格式）', command=self.library_browse_groups)
        menu.add_command(label='批量修复文件路径…', command=self.library_batch_paths)
        menu.add_command(label='书库维护记录 / 撤销…', command=self.library_maintenance)
        menu.add_separator()
        menu.add_command(label='检查所有未检查的 EPUB 底本质量', command=self.library_check_unchecked)
        self.library_manage = menu
        try:
            menu.tk_popup(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
        finally:
            menu.grab_release()

    def library_more_menu(self):
        records = self.selected_library()
        menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label='打开所在目录', command=lambda: self.open_directory(os.path.dirname(records[0]['file_path'])) if records else None, state='normal' if len(records) == 1 else 'disabled')
        kindle = self.kindle_menu_entry([r.get('file_path') or '' for r in records])
        if kindle:
            kindle_label, kindle_state, kindle_paths = kindle
            menu.add_command(label=kindle_label, state=kindle_state,
                             command=lambda: self.send_downloaded_to_kindle(kindle_paths))
        from .external_tools_view import add_tools_menu
        add_tools_menu(self, menu, [r.get('file_path') or '' for r in records])
        menu.add_command(label='删除书库记录（保留文件）', command=lambda: self.library_delete(False), state='normal' if records else 'disabled')
        menu.add_command(label='移入回收站（保留缺失记录）', command=lambda: self.library_delete(True), state='normal' if records else 'disabled')
        menu.add_command(label='导出选中书单', command=lambda: self.export_book_list([self.library_book(r) for r in records]), state='normal' if records else 'disabled')
        epubs = [r for r in records if str(r.get('extension') or '').lower() == 'epub' and os.path.isfile(r.get('file_path') or '')]
        menu.add_command(label='检查底本质量（%d 本 EPUB）' % len(epubs) if epubs else '检查底本质量（所选 EPUB）',
                         command=lambda: self.library_check_quality(epubs), state='normal' if epubs else 'disabled')
        menu.add_command(label='底本质量详情…', command=lambda: self.library_quality_detail(records[0]),
                         state='normal' if len(records) == 1 else 'disabled')
        menu.add_command(label='内置预览（EPUB）', command=self.library_preview,
                         state='normal' if len(records) == 1 else 'disabled')
        menu.add_command(label='封面墙（当前页）', command=self.library_cover_grid,
                         state='normal' if self.library_table.tree.get_children() else 'disabled')
        menu.add_command(label='分组浏览（作者/年份/出版社/格式）', command=self.library_browse_groups)
        menu.add_command(label='批量修复文件路径…', command=self.library_batch_paths)
        menu.add_command(label='作品、版次与文件…', command=self.library_relations)
        menu.add_command(label='标签与智能分类…', command=self.library_categories)
        menu.add_command(label='书库维护记录 / 撤销…', command=self.library_maintenance)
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
