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
                '书名 ↑', '书名 ↓', '作者', '作者 ↑', '作者 ↓', '首次发现', '豆瓣评分 ↓', '豆瓣评分 ↑']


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


def build_tools(host, parent, before, panel=None):
    """本页筛选控件放进 panel（“筛选与设置”折叠面板）；选择相关按钮并入下载那一行（before）。"""
    from .flow_toolbar import FlowToolbar
    if panel is None:
        frame = FlowToolbar(parent)
        frame.pack(fill='x', before=before, pady=(0, 4))
        group_style = {}
    else:
        frame = panel
        group_style = {'style': 'Panel.TFrame'}
    search = frame.group(**group_style)
    ttk.Label(search, text='本页查找', style='Panel.TLabel' if panel is not None else 'TLabel').pack(side='left', padx=(6, 4))
    host.newbooks_keyword = tk.StringVar(master=host.root)
    entry = ttk.Entry(search, textvariable=host.newbooks_keyword, width=10)
    entry.pack(side='left')
    entry.bind('<Return>', lambda event: apply_local(host))
    host.newbooks_format = tk.StringVar(master=host.root, value='全部格式')
    saved_sort = host.ctx.settings.newbooks_sort
    host.newbooks_sort = tk.StringVar(master=host.root, value=saved_sort if saved_sort in SORT_CHOICES else '默认')
    for var, values, width in ((host.newbooks_format, ['全部格式', *config.SUPPORTED_EXTENSIONS], 8),
                               (host.newbooks_sort, SORT_CHOICES, 9)):
        combo = frame.add(ttk.Combobox(frame, textvariable=var, values=values, width=width, state='readonly'))
        combo.bind('<<ComboboxSelected>>', lambda event: apply_local(host))
    host.newbooks_sort_combo = combo
    from ..rating_filter import RATING_CHOICES
    host.newbooks_rating = tk.StringVar(master=host.root, value=RATING_CHOICES[0])
    rating = frame.add(ttk.Combobox(frame, textvariable=host.newbooks_rating, values=RATING_CHOICES, width=9, state='readonly'))
    rating.bind('<<ComboboxSelected>>', lambda event: apply_local(host))
    host.newbooks_rating_combo = rating
    host.newbooks_min_size, host.newbooks_max_size = tk.StringVar(master=host.root), tk.StringVar(master=host.root)
    host.newbooks_year_filter = tk.StringVar(master=host.root, value='全部')
    host.newbooks_hide_downloaded = tk.BooleanVar(master=host.root, value=False)
    frame.add(ttk.Checkbutton(frame, text='隐藏本地可用', variable=host.newbooks_hide_downloaded, command=lambda: apply_local(host),
                              style='Panel.TCheckbutton' if panel is not None else 'TCheckbutton'))
    host.newbooks_rule_only = tk.BooleanVar(master=host.root, value=bool(getattr(host.ctx.settings, 'newbooks_rule_only', False)))
    frame.add(ttk.Checkbutton(frame, text='只看符合规则', variable=host.newbooks_rule_only,
                              command=lambda: host.set_newbooks_rule_only(host.newbooks_rule_only.get()),
                              style='Panel.TCheckbutton' if panel is not None else 'TCheckbutton'))
    frame.add(action_button(frame, text='更多筛选', command=lambda: show_local_filters(host)))
    frame.add(action_button(frame, text='应用本页', icon='search', command=lambda: apply_local(host)))
    if panel is None:
        selection = FlowToolbar(parent)
        selection.pack(fill='x', before=host.newbooks_table.frame, pady=(0, 4))
    else:
        selection = before   # 与“开始下载 / 版本”同一行
    def make(text, command, **kwargs):
        return selection.add(action_button(selection, text=text, command=command, **kwargs))
    make('全选本页', lambda: host.newbooks_checks.select_all())
    select_menu = host.newbooks_selection_menu = tk.Menu(host.root, tearoff=False)
    select_menu.add_command(label='全选 PDF', command=lambda: select_format(host, 'pdf'))
    select_menu.add_command(label='全选 EPUB', command=lambda: select_format(host, 'epub'))
    def popup_selection():
        try:
            select_menu.tk_popup(select_button.winfo_rootx(), select_button.winfo_rooty()+select_button.winfo_height())
        finally:
            select_menu.grab_release()
    select_button = make('选择格式 ▾', popup_selection)
    host.newbooks_selection_var = tk.StringVar(master=host.root, value='本页已选 0 本')
    # 已选计数和只对勾选书目有效的按钮放一组：没勾选时整组收起，一行放得下
    group = host.newbooks_selected_tools = selection.group()
    ttk.Label(group, textvariable=host.newbooks_selection_var, style='Info.TLabel').pack(side='left', padx=(4, 6))
    host.newbooks_clear_button = action_button(group, text='取消选择', command=lambda: host.newbooks_checks.clear(), state='disabled')
    host.newbooks_clear_button.pack(side='left', padx=(0, 5))
    host.newbooks_detail_button = action_button(group, text='详情', command=host._newbooks_detail)
    host.newbooks_detail_button.pack(side='left', padx=(0, 5))
    action_button(group, text='暂存清单', command=lambda: host.stage_books(host._selected_newbooks())).pack(side='left')
    if panel is not None:
        selection.show(group, False)
    def changed():
        count = len(host.newbooks_table.selected())
        host.newbooks_selection_var.set('本页已选 %d 本' % count)
        host.newbooks_clear_button.configure(state='normal' if count else 'disabled')
        host.newbooks_download_actions.set_count(count)
        host.newbooks_detail_button.configure(state='normal' if count or host.newbooks_table.tree.focus() in host._newbooks_books else 'disabled')
        if panel is not None:
            selection.show(group, bool(count))
        selection.refresh()
    host.newbooks_checks = CheckSelection(host.newbooks_table, mode=lambda: host.ctx.settings.selection_click_mode, changed=changed)
    host._newbooks_raw_page = None
    host._newbooks_filter_id = 0
    host._newbooks_languages = list(host.ctx.settings.newbooks_filter.get('languages', []))


def show_local_filters(host):
    from .flow_toolbar import FlowToolbar
    previous = getattr(host, '_newbooks_local_dialog', None)
    if previous is not None and previous.winfo_exists():
        previous.deiconify()
        previous.lift()
        return
    dialog = host._newbooks_local_dialog = tk.Toplevel(host.root)
    dialog.title('最近收录：本页筛选')
    dialog.transient(host.root)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill='both', expand=True)
    body.columnconfigure(1, weight=1)
    for row, (text, var) in enumerate([('年份三态', host.newbooks_year_filter),
                                      ('最小 MiB', host.newbooks_min_size), ('最大 MiB', host.newbooks_max_size)]):
        ttk.Label(body, text=text).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=6)
        widget = ttk.Combobox(body, textvariable=var, values=list(YEAR_FILTER_LABELS), state='readonly') if row == 0 else ttk.Entry(body, textvariable=var)
        widget.grid(row=row, column=1, sticky='ew', pady=6)
    ttk.Label(body, text='这些条件只筛选已取回的当前页，不改变服务器总数。', style='Muted.TLabel',
              wraplength=420).grid(row=3, column=0, columnspan=2, sticky='w', pady=8)
    controls = FlowToolbar(body)
    controls.grid(row=4, column=0, columnspan=2, sticky='ew')
    def apply():
        apply_local(host)
        dialog.withdraw()
    controls.add(action_button(controls, text='清除本页筛选', command=lambda: clear_local_filters(host)))
    controls.add(action_button(controls, text='应用本页', role='primary', command=apply))
    controls.add(action_button(controls, text='关闭', command=dialog.withdraw))
    dialog.protocol('WM_DELETE_WINDOW', dialog.withdraw)
    dialog.bind('<Escape>', lambda event: dialog.withdraw())


def clear_local_filters(host, *, apply=True):
    for var in (host.newbooks_keyword, host.newbooks_min_size, host.newbooks_max_size):
        var.set('')
    host.newbooks_format.set('全部格式')
    host.newbooks_year_filter.set('全部')
    host.newbooks_hide_downloaded.set(False)
    if getattr(host, 'newbooks_rule_only', None) is not None and host.newbooks_rule_only.get():
        host.newbooks_rule_only.set(False)
        host.ctx.settings.newbooks_rule_only = False
    host.newbooks_sort.set('默认')
    from ..rating_filter import ANY_LABEL
    host.newbooks_rating.set(ANY_LABEL)
    if apply:
        apply_local(host)


def filter_summary(host):
    from datetime import date
    parts = []
    years = (host.newbooks_year_from.get(), host.newbooks_year_to.get())
    if years != (str(date.today().year-1), str(date.today().year)):
        parts.append('出版年 %s–%s' % years)
    if host.newbooks_language_var.get() != '简繁中文':
        parts.append('语言 ' + host.newbooks_language_var.get())
    for label, var in [('本页查找', host.newbooks_keyword), ('最小 MiB', host.newbooks_min_size), ('最大 MiB', host.newbooks_max_size)]:
        if var.get().strip():
            parts.append(label + ' ' + var.get().strip())
    if host.newbooks_format.get() != '全部格式':
        parts.append('本页格式 ' + host.newbooks_format.get())
    if host.newbooks_year_filter.get() != '全部':
        parts.append('本页 ' + host.newbooks_year_filter.get())
    if host.newbooks_hide_downloaded.get():
        parts.append('本页隐藏本地可用')
    if getattr(host, 'newbooks_rule_only', None) is not None and host.newbooks_rule_only.get():
        parts.append('只看符合规则')
    from ..rating_filter import threshold
    if threshold(host.newbooks_rating.get()):
        hidden = getattr(host, '_newbooks_rating_hidden', 0)
        parts.append('本页 %s%s' % (host.newbooks_rating.get(), '（隐藏 %d 本）' % hidden if hidden else ''))
    host.newbooks_filter_summary.set(parts)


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
    rule_only = bool(getattr(host, 'newbooks_rule_only', None) is not None and host.newbooks_rule_only.get())
    from .. import newbook_rules
    rules = list(getattr(host.ctx.settings, 'newbook_rules', []) or [])
    state = year_filter_state(host.newbooks_year_filter.get())
    from ..rating_filter import book_rating, filter_items, threshold
    minimum = threshold(host.newbooks_rating.get())
    hidden = [0]
    host._newbooks_filter_id += 1
    generation = host._newbooks_filter_id
    selected = list(host.newbooks_table.selected())
    def work():
        books = [b for b in page.books if (not keyword or keyword in (b.title + ' ' + b.author).casefold())
            and (fmt == '全部格式' or b.extension.upper() == fmt) and (not low or b.filesize >= low)
            and (not high or 0 < b.filesize <= high)]
        if hide:
            books = [b for b in books if not book_download_status(b, host.ctx.db, host.ctx.downloads.queue).startswith('✓')]
        if rule_only:
            books = [b for b in books if newbook_rules.first_match(rules, b) is not None]
        if state == 'none':
            books = [b for b in books if not normalize_year(b.year)]
        elif state == 'has':
            books = [b for b in books if normalize_year(b.year)]
        # 豆瓣评分：已知不达标的去掉，还没查到的先留着（评分到了会自动重新筛选）
        books, hidden[0] = filter_items(books, minimum, book_rating)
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
        host._newbooks_rating_hidden = hidden[0]
        host._render_newbooks(replace(page, books=books))
        host.newbooks_table.tree.selection_set([iid for iid in selected if host.newbooks_table.exists(iid)])
        host.newbooks_checks.sync()
        host.newbooks_status_var.set('服务器 %s 条 / %s 页 · 本页 %d 个文件 → 筛选后 %d 本 · 第 %d 页%s' %
            (page.total_items if page.total_items else (0 if not page.books else '未知'), page.total_pages or 1,
             page.received_count or len(page.books), len(books), page.page, '（当天缓存）' if page.from_cache else ''))
        filter_summary(host)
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
        ('收录规则…', host.show_newbook_rules, True),
        ('封面墙', host.newbooks_cover_grid, bool(host.newbooks_table.tree.get_children())),
        ('刷新记录', lambda: host.show_refresh_log(), True)]:
        menu.add_command(label=text, command=callback, state='normal' if enabled else 'disabled')
    menu.post(button.winfo_rootx(), button.winfo_rooty() + button.winfo_height())
    host.newbooks_more = menu


def rating_active(host) -> bool:
    """本页用了豆瓣评分排序或筛选：评分陆续查到后需要重新应用。"""
    from ..rating_filter import threshold
    try:
        return bool(threshold(host.newbooks_rating.get()) or host.newbooks_sort.get().startswith('豆瓣评分'))
    except AttributeError:
        return False
