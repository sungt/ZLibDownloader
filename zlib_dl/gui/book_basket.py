"""跨页清单与命名书单。公开书目保存在本地数据库，修改后立即落盘。"""
import tkinter as tk
from tkinter import ttk, simpledialog, messagebox
from .widgets import DataTable, BOOK_COLUMNS, book_iid, book_row, action_button
from .table_tools import CheckSelection
from .flow_toolbar import FlowToolbar
from .download_controls import DownloadControls, should_open_queue


def load_basket(host):
    try:
        books = host.ctx.db.load_book_list('__basket__')
    except (ValueError, TypeError) as exc:
        from ..logs import log
        log.warning('读取跨页清单失败：%s；原记录保留', exc)
        books = []
    return {(b.id, b.hash, b.extension.lower()): b for b in books}


def save_basket(host, books):
    basket = {(b.id, b.hash, b.extension.lower()): b for b in books}
    host.ctx.db.save_book_list('__basket__', list(basket.values()))
    host._book_basket = basket
    host.basket_count_var.set('跨页清单 %d 本' % len(basket))
    host._sync_search_selection()
    refresh = getattr(host, '_basket_refresh', None)
    dialog = getattr(host, '_basket_dialog', None)
    if refresh and dialog is not None and dialog.winfo_exists():
        refresh()


def show_basket(host):
    previous = getattr(host, '_basket_dialog', None)
    if previous is not None and previous.winfo_exists():
        previous.deiconify()
        previous.lift()
        return previous
    dialog = tk.Toplevel(host.root)
    host._basket_dialog = dialog
    dialog.title('跨页选书清单')
    dialog.transient(host.root)
    dialog.geometry('900x600')
    dialog.minsize(680, 420)
    ttk.Label(dialog, text='清单自动保存，重启后继续选书；本页勾选需点击“暂存清单”加入。',
              padding=(12, 10), wraplength=650).pack(anchor='w')
    header = FlowToolbar(dialog)
    header.pack(fill='x', padx=12, pady=(0, 6))
    list_name = tk.StringVar(master=dialog)
    names = header.add(ttk.Combobox(header, textvariable=list_name, values=host.ctx.db.book_list_names(),
                                   width=18, state='readonly'))
    mapping = {}
    table = DataTable(dialog, [('checked', '选择', 44), *BOOK_COLUMNS], height=15,
                      on_double_click=lambda event: open_detail())
    table.configure_layout(['checked', 'title', 'author', 'year', 'extension', 'size'],
        saved=host.ctx.settings.table_layouts.get('basket'),
        on_change=lambda layout: host._save_table_layout('basket', layout))
    table.frame.pack(fill='both', expand=True, padx=12)
    host.bind_book_table_actions(table, lambda: mapping)
    host.douban_loader.register(table, lambda: mapping)

    def selected():
        return [mapping[iid] for iid in table.selected() if iid in mapping]

    def open_detail():
        book = mapping.get(table.tree.focus())
        if book:
            host.show_book_detail_dialog(book)

    def render():
        checked = table.selected()
        table.clear()
        mapping.clear()
        for book in host._book_basket.values():
            iid = book_iid('basket', book)
            mapping[iid] = book
            table.add(book_row(book), iid=iid)
        table.tree.selection_set([i for i in checked if i in mapping])
        table.set_empty_state('跨页清单为空；在搜索或最近收录中勾选后点击“暂存清单”。')
        controls.set_count(len(selected()))
        checks.sync()
        names.configure(values=host.ctx.db.book_list_names())

    def save_named():
        if not host._book_basket:
            host.toast('清单为空，请先暂存书目', 'warning')
            return
        name = simpledialog.askstring('保存书单', '书单名称：', parent=dialog)
        if not name or not name.strip():
            return
        name = name.strip()
        if name == '__basket__':
            host.toast('请使用其他书单名称', 'warning')
            return
        if name in host.ctx.db.book_list_names() and not messagebox.askyesno(
                '替换书单', '书单“%s”已存在，替换其书目？' % name, parent=dialog):
            return
        host.ctx.db.save_book_list(name, list(host._book_basket.values()))
        names.configure(values=host.ctx.db.book_list_names())
        list_name.set(name)
        host.toast('书单已保存：' + name, 'success')

    def load_named():
        if list_name.get():
            books = host.ctx.db.load_book_list(list_name.get())
            save_basket(host, [*host._book_basket.values(), *books])
            host.toast('已将书单加入当前清单，重复版本已合并', 'success')

    def delete_named():
        name = list_name.get()
        if name and messagebox.askyesno('删除书单', '删除命名书单“%s”？当前跨页清单保留。' % name, parent=dialog):
            host.ctx.db.delete_book_list(name)
            list_name.set('')
            names.configure(values=host.ctx.db.book_list_names())

    for label, callback in [('保存为书单', save_named), ('加入所选书单', load_named), ('删除所选书单', delete_named)]:
        header.add(action_button(header, text=label, command=callback))
    footer = FlowToolbar(dialog)
    footer.pack(side='bottom', before=table.frame, fill='x', padx=12, pady=10)
    def enqueue(planned, jump):
        added = host.add_books_to_queue(selected(), source='search', planned=planned)
        if added:
            checks.clear()
            if not planned and should_open_queue(host, jump):
                dialog.destroy()
                host.show_page('queue')
    controls = footer.add(DownloadControls(footer, host, enqueue, enabled=False))
    checks = CheckSelection(table, mode=lambda: host.ctx.settings.selection_click_mode,
                            changed=lambda: controls.set_count(len(selected())))
    footer.add(action_button(footer, text='全选清单', command=checks.select_all))
    def remove():
        keys = {(b.id, b.hash, b.extension.lower()) for b in selected()}
        save_basket(host, [b for key, b in host._book_basket.items() if key not in keys])
    footer.add(action_button(footer, text='移除勾选', command=remove))
    footer.add(action_button(footer, text='清空清单', role='danger', command=lambda: save_basket(host, [])))
    footer.add(action_button(footer, text='导出清单', command=lambda: host.export_book_list(list(host._book_basket.values()))))
    footer.add(action_button(footer, text='关闭', command=dialog.destroy))
    host._basket_refresh = render
    host._basket_table = table
    host._basket_name_var = list_name
    render()
    dialog.bind('<Escape>', lambda event: dialog.destroy())
    return dialog
