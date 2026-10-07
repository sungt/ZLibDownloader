"""结构化图书详情；版本下载显式采用当前选择，不隐藏回退行为。"""
import tkinter as tk
from tkinter import ttk
from html.parser import HTMLParser
from ..models import Book
from ..netutil import human_size
from .widgets import action_button, language_label


def plain_description(text):
    class Reader(HTMLParser):
        def __init__(self):
            super().__init__()
            self.parts = []
        def handle_data(self, data):
            self.parts.append(data)
        def handle_starttag(self, tag, attrs):
            if tag in ('p', 'br', 'div', 'li'):
                self.parts.append('\n')
    reader = Reader()
    reader.feed(text or '')
    return ''.join(reader.parts).strip() or '网站未提供简介。'


def show_detail(host, book):
    dialog = tk.Toplevel(host.root)
    dialog.title('图书详情 - ' + (book.title or book.id))
    dialog.transient(host.root)
    dialog.geometry('900x650')
    dialog.minsize(680, 480)
    header = ttk.Frame(dialog, padding=16)
    header.pack(fill='x')
    cover = ttk.Label(header, text='封面', width=18, anchor='center')
    cover.pack(side='left', padx=(0, 16), fill='y')
    text_frame = ttk.Frame(header)
    text_frame.pack(side='left', fill='x', expand=True)
    title = tk.StringVar(master=dialog, value=book.title)
    title_label = ttk.Label(text_frame, textvariable=title, font=('Microsoft YaHei UI', 14, 'bold'), wraplength=650, justify='left')
    title_label.pack(anchor='w')
    metadata = tk.StringVar(master=dialog)
    metadata_label = ttk.Label(text_frame, textvariable=metadata, wraplength=650, justify='left')
    metadata_label.pack(anchor='w', pady=(12, 0))
    status = tk.StringVar(master=dialog, value='正在获取详情；当前显示搜索结果中的基本信息')
    ttk.Label(dialog, textvariable=status, padding=(16, 4), style="Muted.TLabel", wraplength=850).pack(anchor='w')
    body = ttk.Frame(dialog, padding=(16, 4))
    body.pack(fill='both', expand=True)
    description = tk.Text(body, wrap='word', font=('Microsoft YaHei UI', host.ctx.settings.font_size), height=10, state='disabled')
    scroll = ttk.Scrollbar(body, command=description.yview)
    description.configure(yscrollcommand=scroll.set)
    description.pack(side='left', fill='both', expand=True)
    scroll.pack(side='right', fill='y')
    versions = [book]
    selected = tk.StringVar(master=dialog)
    format_row = ttk.Frame(dialog, padding=(16, 8))
    format_row.pack(fill='x')
    ttk.Label(format_row, text='当前版本：').pack(side='left')
    combo = ttk.Combobox(format_row, textvariable=selected, state='readonly', width=55)
    combo.pack(side='left', fill='x', expand=True, padx=6)
    def label(b):
        return '%s · %s · ID %s / %s' % (b.extension.upper() or '格式待解析', human_size(b.filesize) if b.filesize else '大小未知', b.id, b.hash)
    def current():
        index = combo.current()
        return versions[index if 0 <= index < len(versions) else 0]
    local_menu = tk.Menu(dialog, tearoff=False)
    def show_local_menu(event):
        selected_book = current()
        path = host._book_saved_path(None, '', selected_book)
        local_menu.delete(0, 'end')
        local_menu.add_command(label='打开所在目录并选中文件',
            command=lambda: host.reveal_file(path), state='normal' if path else 'disabled')
        local_menu.add_command(label='打开书目链接', command=lambda: host.open_book_page(selected_book))
        local_menu.add_command(label='打开豆瓣链接', command=lambda: host.open_douban_page(selected_book))
        local_menu.add_command(label='复制书名', command=lambda: host._copy_book_titles([selected_book]))
        try:
            local_menu.tk_popup(event.x_root, event.y_root)
        finally:
            local_menu.grab_release()
        return 'break'
    for widget in (title_label, metadata_label, cover, description):
        widget.bind('<Button-3>', show_local_menu)
    def render(full):
        versions[0] = full
        title.set(full.title)
        metadata.set('作者：%s\n出版社：%s · 出版年：%s · 语言：%s\nISBN：%s\n%s' % (
            full.author or '未提供', full.publisher or '未提供', full.year or '未提供', language_label(full), full.isbn or '未提供',
            ' · '.join(v for v in [full.series, full.edition, ('页数 ' + full.pages) if full.pages else ''] if v)))
        description.configure(state='normal')
        description.delete('1.0', 'end')
        description.insert('1.0', plain_description(full.description))
        description.configure(state='disabled')
        combo.configure(values=[label(b) for b in versions])
        combo.current(0)
    render(book)
    def load_formats():
        status.set('正在获取其它版本…')
        def work():
            return host.ctx.search.client_for().formats(book.id, book.hash)
        def done(found):
            if not dialog.winfo_exists():
                return
            known = {(b.id, b.hash, b.extension.lower()) for b in versions}
            for version in found:
                if (version.id, version.hash, version.extension.lower()) not in known:
                    version = Book(id=version.id, hash=version.hash, extension=version.extension,
                        filesize=version.filesize, title=versions[0].title, author=versions[0].author,
                        language=versions[0].language, cover=versions[0].cover)
                    versions.append(version)
                    known.add((version.id, version.hash, version.extension.lower()))
            combo.configure(values=[label(b) for b in versions])
            status.set('共 %d 个版本；下载按钮将采用当前选中的版本' % len(versions))
        def failed(exc):
            if dialog.winfo_exists():
                status.set('版本请求失败：%s；仍可操作当前基本书目' % exc)
        host.run_async(work, on_done=done, on_error=failed, name='图书版本', silent_error=True)
    action_button(format_row, text='查找其它版本', icon='refresh', command=load_formats).pack(side='left', padx=4)
    controls = ttk.Frame(dialog, padding=(16, 8, 16, 16))
    controls.pack(fill='x')
    def enqueue(planned):
        added = host.add_books_to_queue([current()], source='search', download_mode='selected', planned=planned)
        if added:
            dialog.destroy()
            if not planned:
                host.show_page('queue')
    for text, callback, role, icon in [('下载此版本', lambda: enqueue(False), 'primary', 'download'),
        ('加入待开始队列', lambda: enqueue(True), 'accent', 'queue'),
        ('打开网页', lambda: host.open_book_page(current()), 'secondary', 'external'),
        ('关注作者', lambda: host.save_search_preset(author=current().author), 'secondary', 'user')]:
        action_button(controls, text=text, command=callback, role=role, icon=icon).pack(side='left', padx=3)
    action_button(controls, text='关闭', command=dialog.destroy).pack(side='right')
    def work():
        try:
            full = host.ctx.search.client_for().book(book.id, book.hash)
            if not isinstance(full, Book):
                raise ValueError('详情响应无效')
            for name in ('id', 'hash', 'title', 'author', 'language', 'extension', 'filesize', 'cover', 'href'):
                if not getattr(full, name):
                    setattr(full, name, getattr(book, name))
            return full, ''
        except Exception as exc:
            return book, '详情请求失败：%s；已保留搜索结果基本信息' % exc
    def done(result):
        if not dialog.winfo_exists():
            return
        full, error = result
        render(full)
        status.set(error or '详情已更新；网站未提供的信息显示“未提供”')
        if full.cover:
            def cover_done(path):
                if path and dialog.winfo_exists():
                    try:
                        from PIL import Image, ImageTk
                        with Image.open(path) as image:
                            image = image.copy()
                        image.thumbnail((140, 180))
                        cover.image = ImageTk.PhotoImage(image, master=dialog)
                        cover.configure(image=cover.image, text='')
                    except Exception:
                        pass
            host.run_async(lambda: host.ctx.covers.get(full.cover), on_done=cover_done, name='详情封面', silent_error=True)
    host.run_async(work, on_done=done, name='图书详情', silent_error=True)
    host._detail_dialog = {'dialog': dialog, 'versions': versions, 'combo': combo, 'status': status, 'current': current, 'load_formats': load_formats,
                          'local_menu': local_menu, 'show_local_menu': show_local_menu}
    return dialog
