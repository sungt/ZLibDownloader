"""结构化图书详情；版本下载显式采用当前选择，不隐藏回退行为。"""
import os
import tkinter as tk
from tkinter import ttk
from html.parser import HTMLParser
from ..models import Book
from ..netutil import human_size
from ..t2s import has_traditional, to_simplified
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


COVER_SIZE = (150, 212)
# 无封面时生成封面的底色：取自界面色板的沉稳色（黛青、赭石、墨绿、绛紫、靛蓝、褐）
COVER_COLORS = ("#2f6b64", "#9a5a2e", "#3d5a45", "#6b3f55", "#34506e", "#6e5a3c")


def cover_color(text: str) -> str:
    """按书名稳定地挑一种封面底色（同一本书每次打开颜色一致）。"""
    import hashlib
    digest = hashlib.md5((text or "").encode("utf-8")).digest()
    return COVER_COLORS[digest[0] % len(COVER_COLORS)]


def draw_generated_cover(canvas, title: str, author: str = "") -> None:
    """在画布上画一张“书名封面”：底色 + 书脊线 + 书名 + 作者。网站封面加载后会被替换。"""
    width, height = int(canvas.cget("width")), int(canvas.cget("height"))
    canvas.delete("all")
    color = cover_color(title)
    canvas.create_rectangle(0, 0, width, height, fill=color, outline="")
    canvas.create_rectangle(0, 0, 10, height, fill="#000000", outline="", stipple="gray25")
    canvas.create_line(18, 18, width - 14, 18, fill="#f3ede1", width=1)
    canvas.create_line(18, height - 18, width - 14, height - 18, fill="#f3ede1", width=1)
    text = (title or "无书名").strip()
    if len(text) > 30:
        text = text[:29] + "…"
    canvas.create_text(width // 2 + 4, height // 2 - 12, text=text, fill="#fbf7ee", width=width - 40,
                       font=("Microsoft YaHei UI", 12, "bold"), justify="center")
    if author:
        canvas.create_text(width // 2 + 4, height - 34, text=author[:18], fill="#e6dccb", width=width - 40,
                           font=("Microsoft YaHei UI", 9), justify="center")


def show_detail(host, book):
    """图书详情。版式：左侧大封面，右侧书名、作者、两栏元数据与信息标签；
    中间是简介（含繁简切换）；底部固定为“版本选择 + 下载此版本”等操作。"""
    from .theme import PALETTE as P
    dialog = tk.Toplevel(host.root)
    dialog.title('图书详情 - ' + (book.title or book.id))
    dialog.transient(host.root)
    from .flow_toolbar import FlowToolbar
    from .download_controls import DownloadControls, should_open_queue
    scale = getattr(host, '_ui_scale', 1)
    available_w, available_h = host.root.winfo_screenwidth()-80, host.root.winfo_screenheight()-100
    dialog.geometry('%dx%d' % (min(round(900*scale), available_w), min(round(660*scale), available_h)))
    dialog.minsize(min(round(760*scale), available_w), min(round(500*scale), available_h))

    # —— 底部：操作按钮（先 pack，保证窗口变矮时不被挤掉）——
    controls = FlowToolbar(dialog)
    controls.pack(side='bottom', fill='x', padx=20, pady=(6, 14))
    format_row = ttk.Frame(dialog, padding=(20, 8, 20, 0))
    format_row.pack(side='bottom', fill='x')
    status_row = ttk.Frame(dialog, padding=(20, 2, 20, 0))
    status_row.pack(side='bottom', fill='x')
    status = tk.StringVar(master=dialog, value='正在获取详情；当前显示搜索结果中的基本信息')
    status_label = ttk.Label(status_row, textvariable=status, style="Muted.TLabel", wraplength=640)
    status_label.pack(side='left', anchor='w', fill='x', expand=True)
    ttk.Separator(dialog).pack(side='bottom', fill='x', padx=20, pady=(8, 0))

    # —— 顶部：封面 + 书名信息 ——
    header = ttk.Frame(dialog, padding=(20, 18, 20, 8))
    header.pack(fill='x')
    header.columnconfigure(1, weight=1)
    cover = tk.Canvas(header, width=COVER_SIZE[0], height=COVER_SIZE[1], highlightthickness=1,
                      highlightbackground=P["border"], bd=0, bg=P["cover_bg"])
    cover._zlib_keep_colors = True
    cover.grid(row=0, column=0, sticky='nw', padx=(0, 20))
    draw_generated_cover(cover, book.title, book.author)
    text_frame = ttk.Frame(header)
    text_frame.grid(row=0, column=1, sticky='nsew')
    title = tk.StringVar(master=dialog, value=book.title)
    title_label = ttk.Label(text_frame, textvariable=title, style='DetailTitle.TLabel', wraplength=520, justify='left')
    title_label.pack(anchor='w', fill='x')
    author_var = tk.StringVar(master=dialog)
    author_label = ttk.Label(text_frame, textvariable=author_var, style='DetailAuthor.TLabel', wraplength=520, justify='left')
    author_label.pack(anchor='w', fill='x', pady=(6, 0))
    # 完整元数据文字（复制、测试与旧代码沿用）；界面上按两栏键值显示
    metadata = tk.StringVar(master=dialog)
    facts = ttk.Frame(text_frame)
    facts.pack(anchor='w', fill='x', pady=(12, 0))
    fact_vars = {}
    for index, key in enumerate(('出版社', '出版年', '语言', 'ISBN', '丛书', '版次 / 页数')):
        row, column = divmod(index, 2)
        ttk.Label(facts, text=key, style='DetailKey.TLabel').grid(row=row, column=column * 2, sticky='nw', padx=(0, 10), pady=2)
        fact_vars[key] = tk.StringVar(master=dialog)
        ttk.Label(facts, textvariable=fact_vars[key], style='DetailValue.TLabel', wraplength=220,
                  justify='left').grid(row=row, column=column * 2 + 1, sticky='nw', padx=(0, 24), pady=2)
    facts.columnconfigure(1, minsize=200)
    facts.columnconfigure(3, weight=1)
    chips = ttk.Frame(text_frame)
    chips.pack(anchor='w', fill='x', pady=(12, 0))
    chip_vars = [tk.StringVar(master=dialog) for _ in range(4)]
    chip_labels = []
    for var in chip_vars:
        chip = ttk.Label(chips, textvariable=var, style='Chip.TLabel', padding=(8, 2))
        chip_labels.append(chip)
    metadata_label = title_label   # 兼容：右键菜单绑定

    def fit_wrap(event):
        # 换行宽度跟随实际可用宽度：固定宽度在高 DPI 下可能超出可用空间
        width = max(200, event.width - 8)
        for widget in (title_label, author_label):
            if int(str(widget.cget('wraplength')) or 0) != width:
                widget.configure(wraplength=width)
    text_frame.bind('<Configure>', fit_wrap, add='+')

    # —— 中部：简介 ——
    intro_bar = ttk.Frame(dialog, padding=(20, 6, 20, 4))
    intro_bar.pack(fill='x')
    ttk.Label(intro_bar, text='内容简介', style='SectionTitle.TLabel').pack(side='left')
    simplified = tk.BooleanVar(master=dialog, value=bool(getattr(host, '_detail_simplified', False)))
    convert_button = action_button(intro_bar, text='繁体转简体', icon='language', role='link')
    convert_button.pack(side='right')
    body = ttk.Frame(dialog, padding=(20, 0, 20, 0))
    body.pack(fill='both', expand=True)
    description = tk.Text(body, wrap='word', font=('Microsoft YaHei UI', host.ctx.settings.font_size + 1), height=6,
                          state='disabled', padx=12, pady=10, spacing2=4, spacing3=6)
    scroll = ttk.Scrollbar(body, command=description.yview)
    description.configure(yscrollcommand=scroll.set)
    description.pack(side='left', fill='both', expand=True)
    scroll.pack(side='right', fill='y')
    versions = [book]
    selected = tk.StringVar(master=dialog)
    ttk.Label(format_row, text='下载版本').pack(side='left')
    combo = ttk.Combobox(format_row, textvariable=selected, state='readonly', width=28)   # 自动拉伸；固定宽度过大会在高 DPI 下挤掉右侧按钮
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
        local_exists = bool(path) and os.path.isfile(path)
        local_menu.delete(0, 'end')
        local_menu.add_command(label='打开', command=lambda: host.open_path(path),
                               state='normal' if local_exists else 'disabled')
        local_menu.add_command(label='打开方式…', command=lambda: host.open_with_dialog(path),
                               state='normal' if local_exists else 'disabled')
        local_menu.add_command(label='打开所在目录并选中文件',
            command=lambda: host.reveal_file(path), state='normal' if path else 'disabled')
        kindle = host.kindle_menu_entry([path] if path else [])
        if kindle:
            kindle_label, kindle_state, kindle_paths = kindle
            local_menu.add_command(label=kindle_label, state=kindle_state,
                                   command=lambda: host.send_downloaded_to_kindle(kindle_paths))
        local_menu.add_command(label='打开书目链接', command=lambda: host.open_book_page(selected_book))
        local_menu.add_command(label='打开豆瓣链接', command=lambda: host.open_douban_page(selected_book))
        local_menu.add_command(label='按书名搜索', command=lambda: host.search_by_book_title(selected_book),
                               state='normal' if (selected_book.title or '').strip() else 'disabled')
        related = host.ctx.db.downloads_for_book(selected_book.id, selected_book.title, selected_book.author)
        local_menu.add_command(label='查看已下载的文件（%d 个）…' % len(related),
                               command=lambda: host.show_downloaded_files(selected_book, records=related),
                               state='normal' if related else 'disabled')
        local_menu.add_command(label='复制书名', command=lambda: host._copy_book_titles([selected_book]))
        local_menu.add_command(label='复制简介（当前显示）', command=copy_description)
        try:
            local_menu.tk_popup(event.x_root, event.y_root)
        finally:
            local_menu.grab_release()
        return 'break'
    for widget in (title_label, author_label, facts, cover, description):
        widget.bind('<Button-3>', show_local_menu)
    def shown(text):
        """当前显示用文字：开启“繁体转简体”时转换，书目数据本身不改。"""
        return to_simplified(text) if simplified.get() and text else text

    def render(full):
        versions[0] = full
        title.set(shown(full.title))
        dialog.title('图书详情 - ' + (shown(full.title) or full.id))
        metadata.set(shown('作者：%s\n出版社：%s · 出版年：%s · 语言：%s\nISBN：%s\n%s' % (
            full.author or '未提供', full.publisher or '未提供', full.year or '未提供', language_label(full), full.isbn or '未提供',
            ' · '.join(v for v in [full.series, full.edition, ('页数 ' + full.pages) if full.pages else ''] if v))))
        author_var.set(shown(full.author) or '作者未提供')
        values = {'出版社': full.publisher, '出版年': full.year, '语言': language_label(full), 'ISBN': full.isbn,
                  '丛书': full.series,
                  '版次 / 页数': ' · '.join(v for v in [full.edition, ('%s 页' % full.pages) if full.pages else ''] if v)}
        for key, var in fact_vars.items():
            var.set(shown(values.get(key) or '') or '—')
        if not cover_state['image']:
            draw_generated_cover(cover, shown(full.title), shown(full.author))
        description.configure(state='normal')
        description.delete('1.0', 'end')
        description.insert('1.0', shown(plain_description(full.description)))
        description.configure(state='disabled')
        combo.configure(values=[label(b) for b in versions])
        combo.current(0)
        render_chips(full)
        sync_convert_button()

    def render_chips(full):
        """格式 / 大小 / 豆瓣评分 / 本地状态：一眼看清这个版本值不值得下。"""
        texts = [(full.display_extension if hasattr(full, 'display_extension') else full.extension.upper()) or '',
                 human_size(full.filesize) if full.filesize else '']
        from ..services.douban import text_for
        rating = text_for(full.title, full.author)
        texts.append(('豆瓣 ' + rating) if rating and rating not in ('…', '...') else '')
        try:
            from .widgets import book_download_status
            texts.append(book_download_status(full, host.ctx.db, host.ctx.downloads.queue))
        except Exception:
            texts.append('')
        for chip, var, text in zip(chip_labels, chip_vars, texts):
            var.set(text)
            if text:
                chip.configure(style='ChipOk.TLabel' if text.startswith('✓') else
                               'ChipWarn.TLabel' if '缺失' in text else 'Chip.TLabel')
                chip.pack(side='left', padx=(0, 6))
            else:
                chip.pack_forget()

    def sync_convert_button():
        full = versions[0]
        original = '\n'.join([full.title or '', full.author or '', full.publisher or '', full.series or '',
                              plain_description(full.description)])
        if simplified.get():
            convert_button.configure(text='显示原文', state='normal')
        else:
            convert_button.configure(text='繁体转简体', state='normal' if has_traditional(original) else 'disabled')

    def toggle_simplified():
        simplified.set(not simplified.get())
        host._detail_simplified = simplified.get()   # 本次运行中后续打开的详情沿用
        index = combo.current()
        render(versions[0])
        if 0 <= index < len(versions):
            combo.current(index)

    def copy_description():
        text = description.get('1.0', 'end-1c')
        dialog.clipboard_clear()
        dialog.clipboard_append(text)
        if hasattr(host, 'toast'):
            host.toast('已复制简介（%d 字）' % len(text), 'success')

    convert_button.configure(command=toggle_simplified)
    cover_state = {'image': None}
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
    action_button(format_row, text='查找其它版本', icon='refresh', command=load_formats).pack(side='left', padx=(4, 0))
    def enqueue(planned, *, jump=None):
        added = host.add_books_to_queue([current()], source='search', download_mode='selected', planned=planned)
        if added:
            dialog.destroy()
            if not planned and should_open_queue(host, jump):
                host.show_page('queue')

    def copy_title():
        host._copy_book_titles([current()])
        if hasattr(host, 'toast'):
            host.toast('已复制书名', 'success')

    download_controls = controls.add(DownloadControls(controls, host, lambda planned, jump: enqueue(planned, jump=jump), count=False))
    for text, callback, role, icon in [
        ('打开网页', lambda: host.open_book_page(current()), 'secondary', 'external'),
        ('关注作者', lambda: host.follow_author(current()), 'secondary', 'bell'),
        ('复制书名', copy_title, 'secondary', 'copy'),
        ('关闭', dialog.destroy, 'secondary', 'close')]:
        controls.add(action_button(controls, text=text, command=callback, role=role, icon=icon))
    dialog.bind('<Control-Return>', lambda event: download_controls.start.invoke())
    dialog.bind('<Escape>', lambda event: dialog.destroy())
    dialog._download_controls = download_controls
    def work():
        try:
            client = host.ctx.search.client_for()
            # 统一入口：网页版书目抓页，旧书先走 EAPI、失败再回退抓页（见 client.book_detail）
            full = client.book_detail(book)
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
                        image.thumbnail(COVER_SIZE)
                        cover.image = cover_state['image'] = ImageTk.PhotoImage(image, master=dialog)
                        cover.delete('all')
                        cover.configure(width=image.width, height=image.height)
                        cover.create_image(0, 0, image=cover.image, anchor='nw')
                    except Exception:
                        pass
            host.run_async(lambda: host.ctx.covers.get(full.cover), on_done=cover_done, name='详情封面', silent_error=True)
    host.run_async(work, on_done=done, name='图书详情', silent_error=True)
    host._detail_dialog = {'dialog': dialog, 'versions': versions, 'combo': combo, 'status': status, 'current': current, 'load_formats': load_formats,
                          'local_menu': local_menu, 'show_local_menu': show_local_menu,
                          'convert': toggle_simplified, 'convert_button': convert_button, 'simplified': simplified,
                          'title': title, 'metadata': metadata, 'description': description,
                          'facts': fact_vars, 'chips': chip_vars, 'cover': cover}
    return dialog
