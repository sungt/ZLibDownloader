"""最近收录的组合语言、页内过滤与统一复选工具。"""
import tkinter as tk
from dataclasses import replace
from tkinter import ttk, messagebox
from .. import config
from ..logs import log
from ..models import normalize_year
from .widgets import action_button, book_download_status, YEAR_FILTER_LABELS, year_filter_state
from .table_tools import CheckSelection

# 本页排序选项；带 ↑/↓ 的是显式方向，其余默认升序。保留旧版的“格式/作者”以兼容已保存的选择。
SORT_CHOICES = ['默认', '大小 ↓', '大小 ↑', '年份 ↓', '年份 ↑', '格式', '格式 ↑', '格式 ↓',
                '书名 ↑', '书名 ↓', '作者', '作者 ↑', '作者 ↓', '首次发现']


def set_sort(host, choice):
    """切换本页排序：记住选择并重新应用本页筛选。"""
    if choice not in SORT_CHOICES:
        choice = '默认'
    host.newbooks_sort.set(choice)
    if choice != getattr(host.ctx.settings, 'newbooks_sort', '默认'):
        host.ctx.settings.newbooks_sort = choice
        try:
            host.ctx.config_manager.save(host.ctx.settings)
        except OSError as exc:
            log.warning('保存收录排序设置失败：%s', exc)
    apply_local(host)


def build_tools(host, parent, before):
    frame = ttk.Frame(parent)
    frame.pack(fill='x', before=before, pady=(0, 6))
    ttk.Label(frame, text='本页查找：').pack(side='left')
    host.newbooks_keyword = tk.StringVar(master=host.root)
    entry = ttk.Entry(frame, textvariable=host.newbooks_keyword, width=10)
    entry.pack(side='left')
    entry.bind('<Return>', lambda e: apply_local(host))
    host.newbooks_format = tk.StringVar(master=host.root, value='全部格式')
    saved_sort = getattr(host.ctx.settings, 'newbooks_sort', '默认')
    host.newbooks_sort = tk.StringVar(master=host.root, value=saved_sort if saved_sort in SORT_CHOICES else '默认')
    for var, values, width in ((host.newbooks_format, ['全部格式', 'EPUB', 'PDF', 'MOBI', 'AZW3', 'TXT'], 7),
                               (host.newbooks_sort, SORT_CHOICES, 8)):
        combo = ttk.Combobox(frame, textvariable=var, values=values, width=width, state='readonly')
        combo.pack(side='left', padx=3)
        combo.bind('<<ComboboxSelected>>', lambda e: apply_local(host))
    host.newbooks_sort_combo = combo
    ttk.Label(frame, text='MiB：').pack(side='left', padx=4)
    host.newbooks_min_size, host.newbooks_max_size = tk.StringVar(master=host.root), tk.StringVar(master=host.root)
    for var in (host.newbooks_min_size, host.newbooks_max_size):
        entry = ttk.Entry(frame, textvariable=var, width=3)
        entry.pack(side='left', padx=2)
        entry.bind('<Return>', lambda e: apply_local(host))
    host.newbooks_hide_downloaded = tk.BooleanVar(master=host.root, value=False)
    ttk.Checkbutton(frame, text='隐藏本地已有', variable=host.newbooks_hide_downloaded, command=lambda: apply_local(host)).pack(side='left', padx=4)
    ttk.Label(frame, text='年份：').pack(side='left', padx=(8, 0))
    host.newbooks_year_filter = tk.StringVar(master=host.root, value='全部')
    newbooks_year = ttk.Combobox(frame, textvariable=host.newbooks_year_filter, values=list(YEAR_FILTER_LABELS),
                                 width=10, state='readonly')
    newbooks_year.pack(side='left', padx=3)
    newbooks_year.bind('<<ComboboxSelected>>', lambda e: apply_local(host))
    action_button(frame, text='应用本页', icon='search', command=lambda: apply_local(host)).pack(side='left')
    selection = ttk.Frame(parent)
    selection.pack(fill='x', before=host.newbooks_table.frame, pady=(0, 6))
    def make(text, command, **kwargs):
        button = action_button(selection, text=text, command=command, **kwargs)
        button.pack(side='left', padx=2)
        return button
    make('全选本页', lambda: host.newbooks_checks.select_all())
    # 没有勾选时保持灰色，避免多次无意义点击
    host.newbooks_clear_button = make('取消选择', lambda: host.newbooks_checks.clear(), state='disabled')
    make('全选 PDF', lambda: select_format(host, 'pdf'))
    make('全选 EPUB', lambda: select_format(host, 'epub'))
    host.newbooks_selection_var = tk.StringVar(master=host.root, value='已选 0 本')
    ttk.Label(selection, textvariable=host.newbooks_selection_var).pack(side='left', padx=8)
    def changed():
        count = len(host.newbooks_table.selected())
        host.newbooks_selection_var.set('已选 %d 本' % count)
        host.newbooks_clear_button.configure(state='normal' if count else 'disabled')
        host.newbooks_download_button.configure(text='立即下载 %d 本' % count, state='normal' if count else 'disabled')
        host.newbooks_plan_button.configure(state='normal' if count else 'disabled')
    host.newbooks_checks = CheckSelection(host.newbooks_table, mode=lambda: host.ctx.settings.selection_click_mode, changed=changed)
    host._newbooks_raw_page = None
    host._newbooks_filter_id = 0
    host._newbooks_languages = list(host.ctx.settings.newbooks_filter.get('languages', []))


def select_format(host, fmt):
    host.newbooks_table.tree.selection_set([iid for iid, b in host._newbooks_books.items() if b.extension.lower() == fmt])
    host.newbooks_checks.sync()


def apply_local(host):
    page = host._newbooks_raw_page
    if page is None:
        return
    import math
    try:
        low, high = [float(var.get() or 0) * 1024 * 1024 for var in (host.newbooks_min_size, host.newbooks_max_size)]
        if any(v < 0 or not math.isfinite(v) for v in (low, high)) or high and low > high:
            raise ValueError()
    except ValueError:
        messagebox.showinfo('本页大小', '请输入有效的 MiB 范围', parent=host.root)
        return
    keyword, fmt, sort = host.newbooks_keyword.get().strip().casefold(), host.newbooks_format.get(), host.newbooks_sort.get()
    if sort not in SORT_CHOICES:
        sort = '默认'
        host.newbooks_sort.set(sort)
    if sort != getattr(host.ctx.settings, 'newbooks_sort', '默认'):
        host.ctx.settings.newbooks_sort = sort
        try:
            host.ctx.config_manager.save(host.ctx.settings)
        except OSError as exc:
            log.warning('保存收录排序设置失败：%s', exc)
    hide = host.newbooks_hide_downloaded.get()
    state = year_filter_state(host.newbooks_year_filter.get())
    host._newbooks_filter_id += 1
    generation = host._newbooks_filter_id
    selected = list(host.newbooks_table.selected())
    def work():
        books = [b for b in page.books if (not keyword or keyword in (b.title + ' ' + b.author).casefold())
            and (fmt == '全部格式' or b.extension.upper() == fmt) and (not low or b.filesize >= low)
            and (not high or 0 < b.filesize <= high)]
        if hide:
            books = [b for b in books if not book_download_status(b, host.ctx.db, host.ctx.downloads.queue).startswith('✓')]
        if state == 'none':
            books = [b for b in books if not normalize_year(b.year)]
        elif state == 'has':
            books = [b for b in books if normalize_year(b.year)]
        if sort == '首次发现':
            def first_seen(book):
                arrival = host.ctx.newbooks.arrival(book.id)
                if not arrival:
                    return (1, 0.0, 0.0)
                return (0, -float(arrival[0]), -float(arrival[1]))
            return sorted(books, key=first_seen)
        return host.ctx.search.sort_books(books, sort.split()[0], reverse=sort.endswith('↓'))
    def done(books):
        if generation != host._newbooks_filter_id or page is not host._newbooks_raw_page:
            return
        host._render_newbooks(replace(page, books=books))
        host.newbooks_table.tree.selection_set([iid for iid in selected if host.newbooks_table.exists(iid)])
        host.newbooks_checks.sync()
        host.newbooks_status_var.set(host.newbooks_status_var.get() + '（本页筛选 %d / %d）' % (len(books), len(page.books)))
    host.run_async(work, on_done=done, name='收录本页筛选', silent_error=True)


def choose_languages(host):
    dialog = tk.Toplevel(host.root)
    dialog.title('组合收录语言')
    dialog.transient(host.root)
    initial = host._newbooks_languages or [config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT]
    variables = {code: tk.BooleanVar(master=dialog, value=code in initial) for code in config.LANGUAGE_API_NAMES}
    for i, (code, var) in enumerate(variables.items()):
        ttk.Checkbutton(dialog, text=config.LANGUAGE_LABELS[code], variable=var).grid(row=i // 3, column=i % 3, sticky='w', padx=14, pady=8)
    def apply():
        codes = [code for code, var in variables.items() if var.get()]
        if not codes:
            messagebox.showinfo('语言', '至少选择一种语言', parent=dialog)
            return
        host._newbooks_languages = codes
        host.newbooks_language_var.set('组合语言')
        dialog.destroy()
        host.refresh_newbooks(force=False)
    action_button(dialog, text='应用组合', role='primary', icon='check', command=apply).grid(row=4, column=0, columnspan=2, pady=12)
    action_button(dialog, text='取消', command=dialog.destroy).grid(row=4, column=2, pady=12)
    dialog.grab_set()
    host._language_dialog = {'dialog': dialog, 'variables': variables, 'apply': apply}


def more_menu(host, button):
    menu = tk.Menu(host.root, tearoff=False)
    books = host._selected_newbooks()
    for text, callback, enabled in [('打开详情', host._newbooks_detail, bool(books or host.newbooks_table.tree.focus())),
        ('复制书名', lambda: host._copy_book_titles(books), bool(books)),
        ('暂存到跨页清单', lambda: host.stage_books(books), bool(books)),
        ('保存搜索与收录条件', host.save_search_preset, True),
        ('只看简体中文', lambda: host._quick_language(config.LANGUAGE_ZH_HANS), True),
        ('只看繁体中文', lambda: host._quick_language(config.LANGUAGE_ZH_HANT), True),
        ('封面墙', host.newbooks_cover_grid, bool(host.newbooks_table.tree.get_children())),
        ('刷新记录', lambda: host.show_refresh_log(), True)]:
        menu.add_command(label=text, command=callback, state='normal' if enabled else 'disabled')
    menu.post(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
    host.newbooks_more = menu
