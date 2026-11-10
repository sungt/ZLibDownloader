# -*- coding: utf-8 -*-
"""书目右键菜单及封面预览，所有 Tk 操作在主线程执行。"""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import ttk
from urllib.parse import urlencode

from ..logs import log
from ..models import Book, TaskStatus
from .icons import button_icon
from .theme import PALETTE
from .widgets import book_download_status, book_status_title, book_status_tags, find_book_download_record


class CoverPreview:
    # 悬浮多久后显示大图；测试可临时改小以避免依赖真实计时。
    HOVER_DELAY_MS = 300

    def __init__(self, app, table, books):
        self.app, self.tree, self.books = app, table.tree, books
        self.window = self.photo = self.after_id = None
        self.iid = ""
        self._tree_size = (0, 0)
        self.tree.bind("<Motion>", self.motion, add="+")
        for event in ("<Leave>", "<ButtonPress>", "<KeyPress>", "<MouseWheel>", "<Unmap>", "<Destroy>"):
            self.tree.bind(event, self.hide, add="+")
        # 只在表格尺寸真正变化时隐藏：布局期间重复到达的同尺寸 <Configure> 不应误关预览。
        self.tree.bind("<Configure>", self._on_configure, add="+")

    def _on_configure(self, event):
        size = (int(event.width), int(event.height))
        if size != self._tree_size:
            self._tree_size = size
            self.hide()

    def hide(self, event=None):
        if self.after_id:
            self.tree.after_cancel(self.after_id)
            self.after_id = None
        if self.window:
            self.window.destroy()
            self.window = None
        self.photo = None
        self.iid = ""

    def motion(self, event):
        iid = self.tree.identify_row(event.y)
        if self.tree.identify_column(event.x) != "#0" or not iid or not self.tree.bbox(iid):
            self.hide()
            return
        if self.iid == iid and (self.window or self.after_id):
            return
        self.hide()
        self.iid = iid
        self.after_id = self.tree.after(self.HOVER_DELAY_MS, lambda: self.show(iid, event.x_root, event.y_root))

    def show(self, iid, x, y):
        self.after_id = None
        if self.app._closing or not self.tree.winfo_ismapped() or iid != self.iid:
            return
        path = self.app._cover_paths.get(iid)
        book = self.books().get(iid)
        if not path or book is None:
            return
        try:
            from PIL import Image, ImageTk
            with Image.open(path) as source:
                cover = source.copy()
            scale = min(220 / cover.width, 300 / cover.height)
            size = (max(1, round(cover.width * scale)), max(1, round(cover.height * scale)))
            cover = cover.resize(size, getattr(Image, "Resampling", Image).LANCZOS)
            self.photo = ImageTk.PhotoImage(cover, master=self.app.root)
            popup = self.window = tk.Toplevel(self.app.root)
            popup.overrideredirect(True)
            popup.attributes("-topmost", True)
            border = ttk.Frame(popup, padding=1, style="CardBorder.TFrame")
            border.pack()
            frame = ttk.Frame(border, padding=8, style="Card.TFrame")
            frame.pack()
            ttk.Label(frame, image=self.photo, style="Card.TLabel").pack()
            ttk.Label(frame, text=book.title, wraplength=220, justify="center", style="Card.TLabel").pack(pady=(6, 0))
            popup.update_idletasks()
            width, height = popup.winfo_reqwidth(), popup.winfo_reqheight()
            left = x + 18
            if left + width > popup.winfo_screenwidth():
                left = x - width - 18
            top = min(y + 12, popup.winfo_screenheight() - height - 12)
            popup.geometry("+%d+%d" % (max(0, left), max(0, top)))
        except Exception:
            self.hide()


class BookActionsMixin:
    def open_douban_page(self, book):
        query = (book.title or '').strip() or (book.isbn or '').strip()
        if not query:
            from tkinter import messagebox
            messagebox.showwarning('打开豆瓣链接', '这本书没有书名或 ISBN，无法在豆瓣检索。', parent=self.root)
            return
        self.open_url('https://search.douban.com/book/subject_search?' +
                      urlencode({'search_text': query, 'cat': '1001'}))

    def search_by_book_title(self, book) -> None:
        """按书名到搜索页重新搜索。

        书名只放进搜索框，并清掉会与关键词合并或过滤结果的高级条件（书名/作者/ISBN、
        年份、格式、大小范围），保证搜的就是这本书；语言与服务器排序保持用户当前选择。
        """
        title = (book.title or '').strip()
        if not title:
            self.toast('这本书没有书名，无法按书名搜索。', 'warning')
            return
        self.search_var.set(title)
        self.clear_advanced_search(notify=False)
        self.show_page('search')
        self.do_search(1)
        log.info('按书名搜索：%s', title)

    def show_downloaded_files(self, book, *, records=None):
        """打开“已下载文件明细”：列出这本书相关的全部本地文件，可逐条定位。"""
        from .downloaded_files import show_downloaded_files
        return show_downloaded_files(self, book, records=records)

    @staticmethod
    def _book_from_record(record):
        return Book(id=record.book_id, hash=record.book_hash, title=record.title, author=record.author,
                    extension=record.extension, language=record.language, year=getattr(record, 'year', '') or '',
                    publisher=getattr(record, 'publisher', '') or '')

    def _install_book_actions(self):
        self._cover_previews = []
        self._book_tables = [
            (self.search_table, lambda: self._search_books, "search"),
            (self.newbooks_table, lambda: self._newbooks_books, "newbooks"),
            (self.home_new_table, lambda: self._home_new_books, "newbooks"),
            (self.home_recent_table,
             # 用渲染时缓存的记录，避免悬浮/右键时在界面线程查 1000 条历史。
             lambda: {iid: self._book_from_record(e)
                      for iid, e in getattr(self, "_home_recent_entries", {}).items()}, "history"),
            (self.history_table,
             lambda: {iid: self._book_from_record(e) for iid, e in self._history_entries.items()}, "history"),
            (self.queue_table,
             lambda: {"task-" + t.id: self._book_from_record(t) for t in self.ctx.downloads.queue.all()}, "search"),
            (self.library_table, lambda: {iid: self.library_book(r) for iid, r in self._library_records.items()}, 'history'),
        ]
        for table, books, source in self._book_tables:
            self.bind_book_table_actions(table, books, source)
            self._cover_previews.append(CoverPreview(self, table, books))

    def bind_book_table_actions(self, table, books, source='search'):
        table.tree.bind('<Button-3>', lambda event: self._book_context_menu(event, table, books, source))
        table.tree.bind('<Shift-F10>', lambda event: self._keyboard_book_menu(table, books, source))
        table.double_click_action = lambda: self.ctx.settings.double_click_action
        table.tree.bind('<Return>', lambda event: self._open_book_row(table, books, source, event))
        # 复制 / 剪切所选书目的本地文件到系统剪贴板（Ctrl+C 仍是复制表格文字）
        table.tree.bind('<Control-Shift-KeyPress-C>', lambda event: self._clipboard_rows(table, books, cut=False))
        table.tree.bind('<Control-x>', lambda event: self._clipboard_rows(table, books, cut=True))
        table.tree.bind('<Control-X>', lambda event: self._clipboard_rows(table, books, cut=True))

    def _open_book_row(self, table, books, source, event=None):
        if event is not None and getattr(event, 'state', 0) & 4:
            return None  # Ctrl+Enter 继续交给全局下载快捷键。
        iid = table.tree.focus() or next(iter(table.selected()), '')
        book = books().get(iid)
        if book is None:
            self.toast('请先定位或勾选一本书', 'warning')
            return 'break'
        if table is self.queue_table:
            task = self.ctx.downloads.queue.get(iid.removeprefix('task-'))
            if task is not None and task.status == TaskStatus.FAILED.value and task.error:
                self.show_task_error_details([task.id])
                return 'break'
        if source == 'history' or table is self.queue_table:
            path = self._book_saved_path(table, iid, book)
            if path:
                if path.lower().endswith('.epub'):
                    self.preview_epub(path, book.title)
                else:
                    self.open_path(path)
                return 'break'
        self.show_book_detail_dialog(book)
        return 'break'

    def _book_saved_path(self, table, iid, book):
        if table is getattr(self, 'queue_table', None):
            task = self.ctx.downloads.queue.get(iid.removeprefix('task-'))
            if task and task.status in (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value) and task.file_path:
                return task.file_path
        if table is getattr(self, 'history_table', None):
            entry = self._history_entries.get(iid)
            if entry and entry.file_path:
                return entry.file_path
        if table is getattr(self, 'home_recent_table', None) and iid.startswith('hr-'):
            try:
                entry = self.ctx.db.history_entry(int(iid[3:]))
            except ValueError:
                entry = None
            if entry and entry.file_path:
                return entry.file_path
        if table is getattr(self, 'library_table', None):
            record = self._library_records.get(iid)
            if record and record.get('file_path'):
                return record['file_path']
        record = find_book_download_record(book, self.ctx.db)
        if record and record.get('file_path'):
            return record['file_path']
        for task in self.ctx.downloads.queue.all():
            if (str(task.book_id), str(task.book_hash)) == (str(book.id), str(book.hash)) and task.file_path and task.status in (
                    TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value):
                return task.file_path
        return ''

    def reveal_downloaded_book(self, book, *, table=None, iid=''):
        path = self._book_saved_path(table, iid, book)
        if not path:
            self.toast('这本书没有可用的本地下载记录。', 'warning')
            return
        self.reveal_file(path)

    def find_send_to_kindle(self) -> str:
        """本机 Send to Kindle 应用路径；未安装返回空串（按进程缓存）。"""
        from ..kindle import find_send_to_kindle
        return find_send_to_kindle()

    def kindle_menu_entry(self, paths):
        """“发送到 Kindle”菜单项：返回（文案, 状态, 待发送路径）；未安装返回 None。

        状态只由本地文件决定：格式受支持才可点；本机没装应用时整项不出现。
        """
        from ..kindle import supported_file
        if not self.find_send_to_kindle():
            return None
        local = [path for path in paths if path and os.path.isfile(path)]
        sendable = [path for path in local if supported_file(path)]
        if sendable:
            return '发送到 Kindle', 'normal', local
        if local:
            return '发送到 Kindle（格式不支持）', 'disabled', local
        return '发送到 Kindle', 'disabled', local

    def send_downloaded_to_kindle(self, paths) -> bool:
        """把本地已下载文件交给 Send to Kindle；没有可发送文件或未安装时用提示说明。"""
        from ..kindle import send_to_kindle
        ok, message = send_to_kindle(paths)
        self.toast(message, 'success' if ok else 'warning')
        if ok:
            log.info('发送到 Kindle：%s', message)
        return ok

    def copy_files_to_clipboard(self, paths, *, cut: bool = False) -> bool:
        """把本地文件放进系统剪贴板，之后在资源管理器的目标文件夹里 Ctrl+V 粘贴（复制或移动）。"""
        from ..file_clipboard import set_files
        try:
            hwnd = int(self.root.wm_frame(), 16)   # Windows 上是顶层窗口句柄
        except (tk.TclError, ValueError, TypeError):
            hwnd = 0
        ok, message = set_files(paths, cut=cut, hwnd=hwnd)
        if ok and cut:
            message += "；移动后书库记录会显示“文件缺失”，可在书库用“修复路径”指向新位置"
        self.toast(message, 'success' if ok else 'warning')
        if ok:
            log.info('%s文件到剪贴板：%d 个', '剪切' if cut else '复制', len(paths))
        return ok

    def _clipboard_rows(self, table, books_for_rows, *, cut: bool):
        """快捷键：所选行（没有选中时用焦点行）的本地文件放进剪贴板。"""
        rows = list(table.tree.selection()) or ([table.tree.focus()] if table.tree.focus() else [])
        if not rows:
            self.toast('请先选择书目', 'warning')
            return 'break'
        self.copy_files_to_clipboard(self._saved_paths_for_rows(table, rows, books_for_rows()), cut=cut)
        return 'break'

    def _saved_paths_for_rows(self, table, rows, books):
        """所选行已存在的本地文件路径（用于“发送到 Kindle”等文件操作）。"""
        paths = []
        for row in rows:
            book = books.get(row)
            if book is None:
                continue
            path = self._book_saved_path(table, row, book)
            if path and os.path.isfile(path):
                paths.append(path)
        return paths

    def _keyboard_book_menu(self, table, getter, source):
        from types import SimpleNamespace
        iid = table.tree.focus() or (table.selected()[0] if table.selected() else '')
        if not iid:
            return 'break'
        table.tree.see(iid)
        box = table.tree.bbox(iid)
        if box:
            x, y, width, height = box
            event = SimpleNamespace(x=x + 10, y=y + height // 2, x_root=table.tree.winfo_rootx() + x + 20,
                y_root=table.tree.winfo_rooty() + y + height)
            return self._book_context_menu(event, table, getter, source)
        return 'break'

    def _clear_book_selection(self, table):
        table.tree.selection_remove(*table.tree.selection())
        if hasattr(table, 'checks'):
            table.checks.sync()
        if table is self.search_table:
            self._sync_search_selection()

    def _book_context_menu(self, event, table, books_for_rows, source):
        for preview in self._cover_previews:
            preview.hide()
        tree = table.tree
        if tree.identify_region(event.x, event.y) in ("heading", "separator"):
            return table.show_columns_menu(event)
        iid = tree.identify_row(event.y)
        books = books_for_rows()
        if iid not in books:
            return
        if iid not in tree.selection():
            chosen_rows = [iid]
        else:
            chosen_rows = tree.selection()
        tree.focus(iid)
        if table is self.search_table:
            self._sync_search_selection()
        selected = set(chosen_rows)
        chosen = [books[row] for row in tree.get_children() if row in selected and row in books]
        clicked = books[iid]
        menu = getattr(table, "book_menu", None)
        if menu is None:
            menu = table.book_menu = tk.Menu(tree, tearoff=False)
        menu.delete(0, "end")

        def command(text, icon, callback, *, state='normal', accelerator=''):
            photo = button_icon(tree, icon, PALETTE["text"])
            kwargs = {"image": photo, "compound": "left"} if photo else {}
            if accelerator:
                kwargs["accelerator"] = accelerator
            menu.add_command(label=text, command=callback, state=state, **kwargs)

        if table is self.queue_table:
            ids = [row.removeprefix('task-') for row in chosen_rows]
            jumpable = [i for i in ids if self.ctx.downloads.can_jump(i)]
            command('插队优先下载' + ('（%d 项）' % len(jumpable) if len(jumpable) > 1 else ''), 'up',
                    lambda: self.jump_queue_tasks(jumpable), state='normal' if jumpable else 'disabled')
            command('从队列移出', 'minus', lambda: self.remove_selected_tasks(ids))
        else:
            downloadable = all(not str(book.id).startswith("local:") for book in chosen)
            command("开始下载（留在此页）", "download", lambda: self.add_books_to_queue(chosen, source=source),
                    state="normal" if downloadable else "disabled")
            command('加入待开始队列', 'queue', lambda: self.add_books_to_queue(chosen, source=source, planned=True),
                    state="normal" if downloadable else "disabled")
        command('暂存到跨页清单', 'queue', lambda: self.stage_books(chosen))
        command("打开详情…", "book", lambda: self.show_book_detail_dialog(clicked))
        command("打开书目链接", "external", lambda: self.open_book_page(clicked),
                state="disabled" if str(clicked.id).startswith("local:") else "normal")
        command('打开豆瓣链接', 'external', lambda: self.open_douban_page(clicked))
        command('按书名搜索', 'search', lambda: self.search_by_book_title(clicked),
                state='normal' if (clicked.title or '').strip() else 'disabled')
        command('对比同书版本…', 'book', lambda: self.compare_book_versions(clicked),
                state='normal' if (clicked.title or '').strip() and not str(clicked.id).startswith('local:') else 'disabled')
        command('关注作者（有新书时提醒）', 'bell', lambda: self.follow_author(clicked),
                state='normal' if (clicked.author or '').strip() else 'disabled')
        command("复制书名", "copy", lambda: self._copy_book_titles(chosen))
        command("复制作者", "copy", lambda: self._copy_book_authors(chosen))
        command("复制书目链接", "copy", lambda: self._copy_book_links(chosen))
        menu.add_separator()
        command("取消选择", "close", lambda: self._clear_book_selection(table))
        menu.add_separator()
        related = self.ctx.db.downloads_for_book(clicked.id, clicked.title, clicked.author)
        command('查看已下载的文件（%d 个）…' % len(related), 'file',
                lambda: self.show_downloaded_files(clicked, records=related),
                state='normal' if related else 'disabled')
        path = self._book_saved_path(table, iid, clicked)
        local = bool(path) and os.path.isfile(path)
        command('打开', 'book', lambda: self.open_path(path), state='normal' if local else 'disabled')
        command('打开方式…', 'external', lambda: self.open_with_dialog(path),
                state='normal' if local else 'disabled')
        command('打开所在目录并选中文件', 'folder',
                lambda: self.reveal_file(path), state='normal' if path else 'disabled')
        local_paths = self._saved_paths_for_rows(table, chosen_rows, books)
        count = '（%d 个）' % len(local_paths) if len(local_paths) > 1 else ''
        file_state = 'normal' if local_paths else 'disabled'
        command('复制文件' + count, 'copy', lambda: self.copy_files_to_clipboard(local_paths),
                state=file_state, accelerator='Ctrl+Shift+C')
        command('剪切文件' + count, 'cut', lambda: self.copy_files_to_clipboard(local_paths, cut=True),
                state=file_state, accelerator='Ctrl+X')
        from .external_tools_view import add_tools_menu
        add_tools_menu(self, menu, local_paths)
        kindle = self.kindle_menu_entry(self._saved_paths_for_rows(table, chosen_rows, books))
        if kindle:
            kindle_label, kindle_state, kindle_paths = kindle
            command(kindle_label, 'external',
                    lambda: self.send_downloaded_to_kindle(kindle_paths), state=kindle_state)
        command("重新定位已下载文件", "folder", lambda: self._relink_downloaded_book(clicked))
        group = getattr(self, '_search_groups', {}).get(iid) if table is self.search_table else None
        if group:
            menu.add_separator()
            command('选择其他版本（共 %d 个文件）…' % len(group), 'book', lambda: self.show_version_picker(iid))
        if table is self.queue_table:
            ids = [row[len('task-'):] for row in chosen_rows]
            failed = self.failed_task_ids(ids)
            menu.add_separator()
            for label, callback in [('暂停所指任务', lambda: [self.ctx.downloads.pause(i) for i in ids]),
                ('开始 / 继续所指任务', lambda: [self.ctx.downloads.resume(i) for i in ids]),
                ('重试所指失败任务', lambda: self.ctx.downloads.retry_failed(ids)),
                ('置顶未开始任务', lambda: self.ctx.downloads.reorder(ids, 'top'))]:
                menu.add_command(label=label, command=callback)
            clicked_task = self.ctx.downloads.queue.get(iid[len('task-'):]) if iid.startswith('task-') else None
            account_id = getattr(clicked_task, 'account_id', '') or ''
            account = self.ctx.accounts.get(account_id) if account_id else None
            if failed:
                same = self.same_failure_ids(clicked_task)
                command('全选同类失败（%d 项）…' % len(same), 'check',
                        lambda: self.select_same_failures(clicked_task),
                        state='normal' if len(same) > 1 else 'disabled')
                command('重新登录所选任务账户…', 'user', lambda: self.relogin_account(account_id),
                        state='normal' if account is not None else 'disabled')
                command('检测域名', 'globe', lambda: self.check_domains_dialog())
            command('查看错误详情…', 'search', lambda: self.show_task_error_details(ids),
                    state='normal' if failed else 'disabled')
            command('复制错误信息', 'copy', lambda: self.copy_failed_task_errors(ids),
                    state='normal' if failed else 'disabled')
        extend = getattr(self, "_extend_book_menu", None)
        if extend is not None:
            extend(menu, table)
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    def compare_book_versions(self, book):
        from .version_compare import compare_versions_of
        compare_versions_of(self, book)

    def _copy_book_titles(self, books):
        self._copy_book_field(books, "title")

    def _copy_book_field(self, books, field):
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(str(getattr(book, field, "") or "") for book in books))

    def _copy_book_authors(self, books):
        self._copy_book_field(books, "author")

    def _copy_book_links(self, books):
        """复制书目链接（Z-Library 详情页）；没有链接时不写剪贴板。"""
        links = [url for url in (self.book_url(book) for book in books) if url]
        if not links:
            self.toast("这些书没有可复制的书目链接。", "warning")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(links))

    def _refresh_book_download_markers(self):
        """合并短时间内的多次刷新请求：批量入队/完成时不再为每个任务各起一次全表查询。"""
        if getattr(self, "_closing", False):
            return
        self._schedule_douban_ratings()
        if getattr(self, "_marker_after", None) is not None:
            return
        try:
            self._marker_after = self.root.after(120, self._run_marker_refresh)
        except tk.TclError:
            self._marker_after = None

    def _run_marker_refresh(self):
        self._marker_after = None
        self._marker_request_id = getattr(self, "_marker_request_id", 0) + 1
        request_id = self._marker_request_id
        rows = []
        for table, getter in ((self.search_table, lambda: self._search_books),
                              (self.newbooks_table, lambda: self._newbooks_books),
                              (self.home_new_table, lambda: self._home_new_books)):
            for iid, book in getter().items():
                if not table.exists(iid):
                    continue
                rows.append((table, getter, iid, book))

        if not rows:
            return

        def work():
            return [book_download_status(book, self.ctx.db, self.ctx.downloads.queue) for _, _, _, book in rows]

        def done(markers):
            if request_id != self._marker_request_id:
                return
            for (table, getter, iid, book), marker in zip(rows, markers):
                if getter().get(iid) is not book or not table.exists(iid):
                    continue
                table.tree.set(iid, "title", table.title_text(book_status_title(book, marker)))
                # 收录列表：还没下载、也不在队列的书，若符合收录规则，在“下载状态”列标出“◆ 规则名”
                rule_text = self.rule_status(book) if (not marker and table is self.newbooks_table) else ""
                if "status" in table.tree["columns"]:
                    table.tree.set(iid, "status", marker or rule_text)
                tags = tuple(tag for tag in table.tree.item(iid, "tags")
                             if tag not in ("downloaded", "download_missing", "queued", "rule_match"))
                table.tree.item(iid, tags=tags + book_status_tags(marker) + (("rule_match",) if rule_text else ()))

        self.run_async(work, on_done=done, name="刷新文件状态", silent_error=True)

    def _relink_downloaded_book(self, book):
        from tkinter import filedialog
        import os
        from ..file_validation import validate_download

        record = find_book_download_record(book, self.ctx.db)
        if record is None:
            self.toast("这本书没有下载记录", 'warning')
            return
        extension = (record.get("extension") or "").strip().lstrip(".").lower()
        path = filedialog.askopenfilename(title="选择已移动的原文件：%s" % book.title, parent=self.root,
                                         filetypes=[(extension.upper() or "书籍", "*." + extension if extension else "*.*"),
                                                    ("所有文件", "*.*")])
        if not path:
            return

        def work():
            if extension and os.path.splitext(path)[1].lower() != "." + extension:
                raise ValueError("选中文件的格式与下载记录不一致")
            size = os.path.getsize(path)
            if record.get("filesize") and size != record["filesize"]:
                raise ValueError("选中文件大小与记录不一致，请选择原来下载的文件")
            if str(book.id).startswith('local:'):
                from ..services.library_files import fingerprint
                info = fingerprint(path)
                if record.get('content_sha256') and info['sha256'] != record['content_sha256']:
                    raise ValueError('选中文件内容与原文件指纹不一致')
            else:
                validate_download(path, path)
            self.ctx.db.relink_download(record["id"], path)

        def done(_):
            self._refresh_book_download_markers()
            self.refresh_history()
            self.refresh_library()
            self.toast("文件位置已更新", 'success')

        self.run_async(work, on_done=done, name="重新定位文件")
