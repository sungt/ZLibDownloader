"""最近收录的组合语言、页内过滤与统一复选工具。"""
import tkinter as tk
from dataclasses import replace
from tkinter import ttk, messagebox
from .. import config
from .widgets import action_button, book_download_status
from .table_tools import CheckSelection


def build_tools(host, parent, before):
    frame = ttk.Frame(parent)
    frame.pack(fill='x', before=before, pady=(0, 6))
    ttk.Label(frame, text='本页查找：').pack(side='left')
    host.newbooks_keyword = tk.StringVar(master=host.root)
    entry = ttk.Entry(frame, textvariable=host.newbooks_keyword, width=12)
    entry.pack(side='left')
    entry.bind('<Return>', lambda e: apply_local(host))
    host.newbooks_format = tk.StringVar(master=host.root, value='全部格式')
    host.newbooks_sort = tk.StringVar(master=host.root, value='默认')
    for var, values, width in ((host.newbooks_format, ['全部格式', 'EPUB', 'PDF', 'MOBI', 'AZW3', 'TXT'], 8),
        (host.newbooks_sort, ['默认', '大小 ↓', '大小 ↑', '格式', '书名'], 7)):
        combo = ttk.Combobox(frame, textvariable=var, values=values, width=width, state='readonly')
        combo.pack(side='left', padx=3)
        combo.bind('<<ComboboxSelected>>', lambda e: apply_local(host))
    ttk.Label(frame, text='MiB：').pack(side='left', padx=4)
    host.newbooks_min_size, host.newbooks_max_size = tk.StringVar(master=host.root), tk.StringVar(master=host.root)
    for var in (host.newbooks_min_size, host.newbooks_max_size):
        entry = ttk.Entry(frame, textvariable=var, width=4)
        entry.pack(side='left', padx=2)
        entry.bind('<Return>', lambda e: apply_local(host))
    host.newbooks_hide_downloaded = tk.BooleanVar(master=host.root, value=False)
    ttk.Checkbutton(frame, text='隐藏本地已有', variable=host.newbooks_hide_downloaded, command=lambda: apply_local(host)).pack(side='left', padx=4)
    action_button(frame, text='应用本页', icon='search', command=lambda: apply_local(host)).pack(side='left')
    selection = ttk.Frame(parent)
    selection.pack(fill='x', before=host.newbooks_table.frame, pady=(0, 6))
    for text, command in [('全选本页', lambda: host.newbooks_checks.select_all()),
        ('取消选择', lambda: host.newbooks_checks.clear()), ('全选 PDF', lambda: select_format(host, 'pdf')),
        ('全选 EPUB', lambda: select_format(host, 'epub'))]:
        action_button(selection, text=text, command=command).pack(side='left', padx=2)
    host.newbooks_selection_var = tk.StringVar(master=host.root, value='已选 0 本')
    ttk.Label(selection, textvariable=host.newbooks_selection_var).pack(side='left', padx=8)
    def changed():
        count = len(host.newbooks_table.selected())
        host.newbooks_selection_var.set('已选 %d 本' % count)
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
    hide = host.newbooks_hide_downloaded.get()
    host._newbooks_filter_id += 1
    generation = host._newbooks_filter_id
    selected = list(host.newbooks_table.selected())
    def work():
        books = [b for b in page.books if (not keyword or keyword in (b.title + ' ' + b.author).casefold())
            and (fmt == '全部格式' or b.extension.upper() == fmt) and (not low or b.filesize >= low)
            and (not high or 0 < b.filesize <= high)]
        if hide:
            books = [b for b in books if not book_download_status(b, host.ctx.db, host.ctx.downloads.queue).startswith('✓')]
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
        ('只看繁体中文', lambda: host._quick_language(config.LANGUAGE_ZH_HANT), True)]:
        menu.add_command(label=text, command=callback, state='normal' if enabled else 'disabled')
    menu.post(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
    host.newbooks_more = menu
