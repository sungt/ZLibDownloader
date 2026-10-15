"""用户五项界面反馈的真实 Tk 手势、菜单范围和队列移出回归；全部使用隔离数据。"""
import ctypes
import os
import tempfile
import threading
import tkinter as tk
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib import test_queue as queue_fixture
from zlib_dl.models import Book, SearchPage, TaskStatus
from zlib_dl.gui.widgets import DataTable, action_button
from zlib_dl.shell import reveal_file


@unittest.skipUnless(gui_fixture.HAVE_TK, '需要 Windows Tk 桌面')
class FeedbackGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_rows = gui_fixture.GuiSmokeTest._wait_rows
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.app.show_page(page)
        self.root.geometry('1280x820')
        self.root.deiconify()
        self._pump(.12)

    def children(self, widget):
        for child in widget.winfo_children():
            yield child
            yield from self.children(child)

    def menu(self, table, iid):
        table.tree.see(iid)
        self._pump(.02)
        x, y, width, height = table.tree.bbox(iid, 'title')
        with mock.patch('tkinter.Menu.tk_popup'):
            table.tree.event_generate('<Button-3>', x=x + min(width // 2, 60), y=y + height // 2)
        return table.book_menu

    def labels(self, menu):
        return [menu.entrycget(index, 'label') for index in range(menu.index('end') + 1)
                if menu.type(index) == 'command']

    def invoke(self, menu, label):
        index = next(index for index in range(menu.index('end') + 1)
                     if menu.type(index) == 'command' and menu.entrycget(index, 'label') == label)
        menu.invoke(index)

    def drag(self, table, column, delta):
        tree = table.tree
        positions = [x for x in range(1, tree.winfo_width())
                     if tree.identify_region(x, 12) == 'separator'
                     and tree.column(tree.identify_column(x), 'id') == column]
        self.assertTrue(positions, '表头分隔线应在窗口内：' + column)
        x = positions[len(positions) // 2]
        tree.event_generate('<ButtonPress-1>', x=x, y=12)
        tree.event_generate('<B1-Motion>', x=x + delta, y=12, state=256)
        tree.event_generate('<ButtonRelease-1>', x=x + delta, y=12)
        self._pump(.04)

    def heading_x(self, tree, column, y=12):
        positions = [x for x in range(1, tree.winfo_width())
                     if tree.identify_region(x, y) == 'heading'
                     and tree.column(tree.identify_column(x), 'id') == column]
        self.assertTrue(positions, '表头应在窗口内：' + column)
        return positions[len(positions) // 2]

    def drag_heading(self, table, column, onto):
        """按住表头拖到另一列上：全程只发一次 B1-Motion，实时换位一次。"""
        tree = table.tree
        start, target = self.heading_x(tree, column), self.heading_x(tree, onto)
        tree.event_generate('<ButtonPress-1>', x=start, y=12)
        tree.event_generate('<B1-Motion>', x=target, y=12, state=256)
        tree.event_generate('<ButtonRelease-1>', x=target, y=12)
        self._pump(.05)

    def visible(self, table):
        columns = table.tree.cget('displaycolumns')
        if columns in (('#all',), '#all') or not columns:
            return [key for key, _, _ in table.columns]
        return list(columns)

    def task(self, number, *, completed=False):
        book = Book(id=str(number), hash='a' + str(number), title='书目' + str(number), author='作者', extension='epub')
        task = self.ctx.downloads.prepare_task(book)
        task.status = TaskStatus.COMPLETED.value if completed else TaskStatus.PLANNED.value
        if completed:
            task.file_path = str(Path(self._tmp.name) / ('书目%d.epub' % number))
            Path(task.file_path).write_bytes(b'owned fixture')
        self.ctx.downloads.queue.add(task)
        return task

    def test_refresh_has_sunken_rebound_and_single_business_call(self):
        self.show('newbooks')
        button = self.app.newbooks_refresh_button
        with mock.patch.object(self.app, 'refresh_newbooks') as refresh:
            motion = button._refresh_motion
            with mock.patch.object(motion, 'frame', wraps=motion.frame) as frames:
                button.invoke()
                button.invoke()
                self.assertEqual(motion.phase, 'pressed')
                self.assertEqual(motion.style.lookup(motion.name, 'relief'), 'sunken')
                refresh.assert_called_once_with(force=True)
                self._pump(.65)
                self.assertTrue(any(call.args[0] < 0 for call in frames.call_args_list))
            self.assertEqual(motion.phase, 'rest')
            self.assertFalse(motion.active)
            button.invoke()
            self.assertEqual(refresh.call_count, 2)

    def test_destroy_during_refresh_cancels_animation_callbacks(self):
        called = mock.Mock()
        errors = mock.Mock()
        self.root.report_callback_exception = errors
        button = action_button(self.root, text='刷新', command=called)
        button.pack()
        button.invoke()
        button.destroy()
        self._pump(.4)
        called.assert_called_once()
        errors.assert_not_called()

    def test_title_drag_is_stable_and_persisted_on_all_main_tables(self):
        self._pump(.25)
        pages = ['search', 'newbooks', 'home', 'home', 'history', 'queue', 'library']
        keys = ['search', 'newbooks', 'home_new', 'home_recent', 'history', 'queue', 'library']
        for page, key, (table, getter, source) in zip(pages, keys, self.app._book_tables):
            with self.subTest(page=page, key=key):
                self.show(page)
                before = table.tree.column('title', 'width')
                selected = table.selected()
                self.drag(table, 'title', -65)
                self.assertEqual(table.tree.column('title', 'width'), before - 65)
                self.drag(table, 'title', 110)
                after = before + 45
                self.assertEqual(table.tree.column('title', 'width'), after)
                self.assertEqual(table.selected(), selected)
                saved = self.ctx.settings.table_layouts[key]
                self.assertEqual(saved['widths']['title'], after)
                self.assertTrue(saved['manual_widths'])
                self.root.geometry('1480x820')
                self._pump(.04)
                self.assertEqual(table.tree.column('title', 'width'), after)

    def test_heading_drag_reorders_columns_on_all_main_tables_and_saves(self):
        """所有窗口的列表都能按住表头拖动调整列的位置，松手后按页面保存。"""
        self._pump(.25)
        pages = ['search', 'newbooks', 'home', 'home', 'history', 'queue', 'library']
        keys = ['search', 'newbooks', 'home_new', 'home_recent', 'history', 'queue', 'library']
        for page, key, (table, getter, source) in zip(pages, keys, self.app._book_tables):
            with self.subTest(page=page, key=key):
                self.show(page)
                before = self.visible(table)
                self.assertGreaterEqual(len(before), 4)
                prefix, moved, onto = before[0], before[1], before[2]
                self.drag_heading(table, moved, onto)
                after = self.visible(table)
                self.assertEqual(after[:3], [prefix, onto, moved], '拖动表头应交换这两列的位置')
                self.assertEqual(after[3:], before[3:], '其余列顺序不应受影响')
                saved = self.ctx.settings.table_layouts[key]
                self.assertEqual(saved['columns'][:3], [prefix, onto, moved], '列序应按页面保存')

    def test_heading_click_still_sorts_and_real_drag_does_not(self):
        """按表头排序 / 全选的手感不变：没拖动时释放照常触发，换过位置就不再触发。"""
        window = tk.Toplevel(self.root)
        window.geometry('900x320')
        window.deiconify()
        self._pump(.08)
        table = DataTable(window, columns=[('checked', '选择', 44), ('title', '书名', 200),
                                           ('author', '作者', 120), ('size', '大小', 80)], height=5)
        table.frame.pack(fill='both', expand=True)
        self._pump(.04)
        calls = []
        table.tree.heading('title', command=lambda: calls.append('title'))
        table.tree.heading('author', command=lambda: calls.append('author'))
        table.tree.heading('checked', command=lambda: calls.append('checked'))
        x = self.heading_x(table.tree, 'title')
        table.tree.event_generate('<ButtonPress-1>', x=x, y=12)
        table.tree.event_generate('<ButtonRelease-1>', x=x, y=12)
        self._pump(.03)
        self.assertEqual(calls, ['title'], '单击表头应照常排序')
        # 手抖几像素仍算点击，不会误换列序
        table.tree.event_generate('<ButtonPress-1>', x=x, y=12)
        table.tree.event_generate('<B1-Motion>', x=x + 4, y=12, state=256)
        table.tree.event_generate('<ButtonRelease-1>', x=x + 4, y=12)
        self._pump(.03)
        self.assertEqual(calls, ['title', 'title'])
        self.assertEqual(self.visible(table)[:4], ['checked', 'title', 'author', 'size'])
        # 真正拖动换位：这次释放不再排序
        self.drag_heading(table, 'title', 'author')
        self.assertEqual(calls, ['title', 'title'], '拖动换位后不应再触发排序')
        self.assertEqual(self.visible(table)[:3], ['checked', 'author', 'title'])
        # “选择”列不能换位；拖它不该被当成点击全选，单击仍可全选
        self.drag_heading(table, 'checked', 'title')
        self.assertEqual(calls, ['title', 'title'], '拖动“选择”列表头不应触发全选')
        self.assertEqual(self.visible(table)[:4], ['checked', 'author', 'title', 'size'])
        checked_x = self.heading_x(table.tree, 'checked')
        table.tree.event_generate('<ButtonPress-1>', x=checked_x, y=12)
        table.tree.event_generate('<ButtonRelease-1>', x=checked_x, y=12)
        self._pump(.03)
        self.assertEqual(calls, ['title', 'title', 'checked'], '单击“选择”列表头仍应全选')
        window.destroy()

    def test_checked_column_stays_first_and_order_survives_restart(self):
        window = tk.Toplevel(self.root)
        window.geometry('900x360')
        window.deiconify()
        self._pump(.08)
        columns = [('checked', '选择', 44), ('title', '书名', 160), ('author', '作者', 120), ('size', '大小', 80)]
        table = DataTable(window, columns=columns, height=5)
        table.frame.pack(fill='both', expand=True)
        self._pump(.04)
        self.drag_heading(table, 'checked', 'title')   # “选择”列不能被拖走
        self.assertEqual(self.visible(table), ['checked', 'title', 'author', 'size'])
        self.drag_heading(table, 'size', 'checked')    # 别的列只能落在“选择”列右边
        self.assertEqual(self.visible(table), ['checked', 'size', 'title', 'author'])
        saved = table.layout()
        again = DataTable(window, columns=columns, height=5)
        again.configure_layout([key for key, _, _ in columns], saved=saved)
        again.frame.pack(fill='both', expand=True)
        self._pump(.04)
        self.assertEqual(self.visible(again), ['checked', 'size', 'title', 'author'], '重启后应恢复自定义列序')
        # 没有 #0 图片列的弹窗列表（已下载的文件、刷新记录等）同样支持
        table.frame.pack_forget()
        again.frame.pack_forget()
        self._pump(.05)
        plain = DataTable(window, columns=[('state', '状态', 84), ('title', '书名', 210),
                                           ('size', '大小', 80), ('path', '文件路径', 240)],
                          height=4, show_tree=False)
        plain.frame.pack(fill='both', expand=True)
        self._pump(.04)
        self.drag_heading(plain, 'path', 'state')
        self.assertEqual(self.visible(plain)[:2], ['path', 'state'])
        window.destroy()

    def test_column_width_dialog_validates_and_restores_saved_width(self):
        self.show('search')
        table = self.app.search_table
        table.adjust_column_widths()
        dialog = table._width_dialog
        spins = [child for child in self.children(dialog) if child.winfo_class() == 'TSpinbox']
        title_index = [key for key, _, _ in table.columns].index('title')
        spin = spins[title_index]
        apply = next(child for child in self.children(dialog)
                     if child.winfo_class() == 'TButton' and child.cget('text') == '应用列宽')
        before = table.tree.column('title', 'width')
        spin.delete(0, 'end'); spin.insert(0, 'NaN')
        with mock.patch('tkinter.messagebox.showinfo') as invalid:
            apply.invoke()
            invalid.assert_called_once()
        self.assertEqual(table.tree.column('title', 'width'), before)
        spin.delete(0, 'end'); spin.insert(0, '180')
        apply.invoke()
        self._pump(.03)
        self.assertEqual(table.tree.column('title', 'width'), 180)
        saved = self.ctx.config_manager.load().table_layouts['search']
        other = DataTable(self.root, table.columns)
        other.configure_layout(saved['columns'], saved=saved)
        other.frame.pack(fill='both', expand=True)
        self._pump(.03)
        self.assertEqual(other.tree.column('title', 'width'), 180)
        other.frame.destroy()

    def test_queue_more_menu_clears_only_failed_records(self):
        failed = self.task(1)
        done = self.task(2, completed=True)
        self.ctx.downloads.queue.update(failed.id, status=TaskStatus.FAILED.value, error='模拟失败')
        self.show('queue')
        with mock.patch('tkinter.Menu.post'):
            self.app.queue_more_menu()
        labels = self.labels(self.app.queue_more)
        self.assertIn('清空失败记录', labels)
        with mock.patch('tkinter.messagebox.askyesno', return_value=False):
            self.app.clear_failed_tasks()
        self.assertIsNotNone(self.ctx.downloads.queue.get(failed.id), '取消确认时不能删除')
        with mock.patch('tkinter.messagebox.askyesno', return_value=True):
            self.app.clear_failed_tasks()
        self.assertIsNone(self.ctx.downloads.queue.get(failed.id))
        self.assertIsNotNone(self.ctx.downloads.queue.get(done.id), '已完成记录不受影响')
        self.assertEqual({t['id'] for t in self.ctx.db.load_tasks()}, {done.id})

    def test_db_recovery_notice_points_to_preserved_file(self):
        self.ctx.db.recovered_corruption = os.path.join(self._tmp.name, 'zlibrary.db.corrupt-20261015-120000')
        try:
            with mock.patch('tkinter.messagebox.showinfo') as show:
                self.app._notify_db_recovery()
            show.assert_called_once()
            self.assertIn('zlibrary.db.corrupt', show.call_args[0][1])
        finally:
            self.ctx.db.recovered_corruption = ''

    def test_queue_menu_removes_clicked_item_without_touching_other_checks(self):
        tasks = [self.task(number) for number in (1, 2, 3)]
        self.show('queue')
        table = self.app.queue_table
        first = ['task-' + task.id for task in tasks[:2]]
        table.tree.selection_set(first)
        self._pump(.02)
        menu = self.menu(table, 'task-' + tasks[2].id)
        self.assertNotIn('加入下载队列', self.labels(menu))
        self.assertNotIn('加入待开始队列', self.labels(menu))
        with mock.patch('tkinter.messagebox.askyesno', return_value=True):
            self.invoke(menu, '从队列移出')
        self.assertEqual({task.id for task in self.ctx.downloads.queue.all()}, {task.id for task in tasks[:2]})
        self.assertEqual(set(table.selected()), set(first))
        with mock.patch('tkinter.messagebox.askyesno', return_value=True):
            self.invoke(self.menu(table, first[0]), '从队列移出')
        self.assertFalse(self.ctx.downloads.queue.all())

    def test_queue_remove_cancel_keeps_completed_files_history_and_library(self):
        task = self.task(1, completed=True)
        self.ctx.db.record_download(book_id=task.book_id, book_hash=task.book_hash, extension='epub',
            title=task.title, author=task.author, file_path=task.file_path)
        self.show('queue')
        menu = self.menu(self.app.queue_table, 'task-' + task.id)
        with mock.patch('tkinter.messagebox.askyesno', return_value=False):
            self.invoke(menu, '从队列移出')
        self.assertIsNotNone(self.ctx.downloads.queue.get(task.id))
        with mock.patch('tkinter.messagebox.askyesno', return_value=True):
            self.invoke(menu, '从队列移出')
        self.assertTrue(os.path.isfile(task.file_path))
        self.assertEqual(self.ctx.db.history_count(), 1)
        self.assertIsNotNone(self.ctx.db.find_download(task.book_id, task.book_hash, 'epub'))

    def test_late_queue_events_cannot_recreate_removed_rows(self):
        task = self.task(1)
        self.show('queue')
        payload = {'task': task.to_dict()}
        self.ctx.downloads.remove(task.id)
        self.app._reload_queue_table()
        for kind in ('task_added', 'task_updated', 'task_progress'):
            self.app._evt_task(kind, payload)
        self.assertFalse(self.app.queue_table.tree.get_children())
        self.assertNotIn(task.id, self.app._task_rows)

    def test_reveal_completed_book_exists_on_every_main_table_and_uses_clicked_path(self):
        self._pump(.25)
        book = Book(id='1', hash='a1', title='书目1', author='作者', extension='epub')
        latest = str(Path(self._tmp.name) / '最新版 中文, 空格.epub')
        Path(latest).write_bytes(b'fixture')
        task = self.task(1, completed=True)
        self.ctx.db.record_download(book_id='1', book_hash='a1', extension='epub', title=book.title,
            author=book.author, file_path=latest)
        self.app._show_search_results(SearchPage(books=[book]))
        self.app._show_newbooks(SearchPage(books=[book]))
        self.app._newbooks_loaded = True
        self.app.refresh_history()
        self.app.refresh_library()
        self.app._refresh_home_recent()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()),
                        "历史列表应异步加载出结果")
        self._pump(.3)
        self.app._home_new_books = {'hn-1-a1': book}
        self.app.home_new_table.clear()
        self.app.home_new_table.add((book.title, book.author, '中文', 'epub'), iid='hn-1-a1')
        pages = ['search', 'newbooks', 'home', 'home', 'history', 'queue', 'library']
        with mock.patch.object(self.app, 'refresh_home'), mock.patch.object(self.app, 'reveal_file') as reveal, \
                mock.patch('webbrowser.open', return_value=True) as browser:
            for page, (table, getter, source) in zip(pages, self.app._book_tables):
                with self.subTest(page=page, table=str(table.tree)):
                    self.show(page)
                    iid = table.tree.get_children()[0]
                    self.invoke(self.menu(table, iid), '打开所在目录并选中文件')
                    reveal.assert_called_with(task.file_path if table is self.app.queue_table else latest)
                    self.invoke(self.menu(table, iid), '打开豆瓣链接')
                    self.assertEqual(parse_qs(urlsplit(browser.call_args.args[0]).query)['search_text'], [book.title])

    def test_other_version_reveals_saved_version_and_undownloaded_action_is_disabled(self):
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        self.ctx.db.record_download(book_id='1', book_hash='a', title='同书', author='作者', extension='epub', file_path=path)
        self.app._show_search_results(SearchPage(books=[
            Book(id='2', hash='b', title='同书', author='作者', extension='pdf'),
            Book(id='3', hash='c', title='其它书', extension='pdf')]))
        self.show('search')
        with mock.patch.object(self.app, 'reveal_file') as reveal:
            self.invoke(self.menu(self.app.search_table, 's-2-b'), '打开所在目录并选中文件')
            reveal.assert_called_once_with(path)
        menu = self.menu(self.app.search_table, 's-3-c')
        index = next(i for i in range(menu.index('end') + 1) if menu.type(i) == 'command' and menu.entrycget(i, 'label') == '打开所在目录并选中文件')
        self.assertEqual(menu.entrycget(index, 'state'), 'disabled')

    def test_basket_has_reveal_menu_and_resizable_title(self):
        self.show('search')
        book = Book(id='1', hash='a', title='书', extension='epub')
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        self.ctx.db.record_download(book_id='1', book_hash='a', title='书', author='', extension='epub', file_path=path)
        self.app.stage_books([book])
        self.app.show_book_basket()
        dialog = self.app._basket_dialog
        self._pump(.05)
        tree = next(w for w in self.children(dialog) if w.winfo_class() == 'Treeview')
        iid = tree.get_children()[0]
        x, y, width, height = tree.bbox(iid, 'title')
        with mock.patch('tkinter.Menu.tk_popup'), mock.patch.object(self.app, 'reveal_file') as reveal, \
                mock.patch('webbrowser.open', return_value=True) as browser:
            tree.event_generate('<Button-3>', x=x + 10, y=y + height // 2)
            menu = next(w for w in tree.winfo_children() if w.winfo_class() == 'Menu')
            self.invoke(menu, '打开所在目录并选中文件')
            reveal.assert_called_once_with(path)
            self.invoke(menu, '打开豆瓣链接')
            self.assertEqual(parse_qs(urlsplit(browser.call_args.args[0]).query)['search_text'], [book.title])
        before = tree.column('title', 'width')
        positions = [x for x in range(tree.winfo_width()) if tree.identify_region(x, 12) == 'separator' and tree.column(tree.identify_column(x), 'id') == 'title']
        x = positions[len(positions)//2]
        tree.event_generate('<ButtonPress-1>', x=x, y=12)
        tree.event_generate('<B1-Motion>', x=x-60, y=12, state=256)
        tree.event_generate('<ButtonRelease-1>', x=x-60, y=12)
        self._pump(.03)
        self.assertEqual(tree.column('title','width'), before-60)
        self.assertEqual(self.ctx.settings.table_layouts['basket']['widths']['title'], before-60)
        dialog.destroy()

    def test_detail_right_click_reveals_current_format_version(self):
        book = Book(id='1', hash='a', title='书', extension='epub')
        other = Book(id='2', hash='b', title='另一版本书名', extension='pdf')
        path = str(Path(self._tmp.name) / 'other.pdf')
        Path(path).write_bytes(b'fixture')
        self.ctx.db.record_download(book_id='2', book_hash='b', title='书', author='', extension='pdf', file_path=path)
        from zlib_dl.gui.book_detail import show_detail
        with mock.patch.object(self.ctx.search, 'client_for') as client:
            client.return_value.book.return_value = book
            dialog = show_detail(self.app, book)
            self._pump(.15)
        state = self.app._detail_dialog
        state['versions'].append(other)
        state['combo'].configure(values=['epub', 'pdf'])
        state['combo'].current(1)
        with mock.patch('tkinter.Menu.tk_popup'), mock.patch.object(self.app, 'reveal_file') as reveal, \
                mock.patch('webbrowser.open', return_value=True) as browser:
            state['show_local_menu'](SimpleNamespace(x_root=10, y_root=10))
            self.invoke(state['local_menu'], '打开所在目录并选中文件')
            reveal.assert_called_once_with(path)
            self.invoke(state['local_menu'], '打开豆瓣链接')
            self.assertEqual(parse_qs(urlsplit(browser.call_args.args[0]).query)['search_text'], [other.title])
        dialog.destroy()


class BookLinkTest(unittest.TestCase):
    def test_douban_query_preserves_unicode_and_reserved_characters(self):
        from zlib_dl.gui.book_actions import BookActionsMixin
        host = SimpleNamespace(open_url=mock.Mock())
        title = '中文 日本語 English & + # ? / 100%'
        BookActionsMixin.open_douban_page(host, Book(title='  ' + title + '  '))
        url = urlsplit(host.open_url.call_args.args[0])
        self.assertEqual((url.scheme, url.netloc, url.path),
            ('https', 'search.douban.com', '/book/subject_search'))
        self.assertEqual(parse_qs(url.query), {'search_text': [title], 'cat': ['1001']})
        self.assertFalse(url.fragment)

    def test_douban_missing_title_uses_isbn_or_warns_without_opening(self):
        from zlib_dl.gui.book_actions import BookActionsMixin
        host = SimpleNamespace(open_url=mock.Mock(), root=object())
        BookActionsMixin.open_douban_page(host, Book(title=' ', isbn='9781234567890'))
        self.assertEqual(parse_qs(urlsplit(host.open_url.call_args.args[0]).query)['search_text'], ['9781234567890'])
        host.open_url.reset_mock()
        with mock.patch('tkinter.messagebox.showwarning') as warn:
            BookActionsMixin.open_douban_page(host, Book())
            warn.assert_called_once()
        host.open_url.assert_not_called()


class FeedbackQueueTest(queue_fixture.ManagerTestCase):
    def test_remove_running_transfer_does_not_reappear_after_callback(self):
        entered, release = threading.Event(), threading.Event()
        def block(account_id, kwargs, calls):
            entered.set()
            release.wait(5)
        self.backend.on_cdn_request = block
        task, _ = self.manager.add_book(queue_fixture.BOOK)
        self.manager.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertTrue(self.manager.remove(task.id))
        finally:
            release.set()
        self.assertTrue(queue_fixture.wait_for(lambda: task.id not in self.manager._cancel_events, 5))
        self.assertIsNone(self.manager.queue.get(task.id))
        self.assertFalse(self.db.load_tasks())
        self.assertEqual(self.db.history_count(), 0)

    def test_remove_after_claim_prevents_new_network_requests(self):
        task, _ = self.manager.add_book(queue_fixture.BOOK)
        claimed = self.manager.queue.claim_waiting(threading.Event())
        self.assertIs(claimed, task)
        self.manager.remove(task.id)
        with mock.patch.object(self.accounts, 'reserve_available_account') as reserve:
            self.manager._run_task(task)
            reserve.assert_not_called()
        self.assertFalse(self.db.load_tasks())

    def test_stale_progress_does_not_recreate_deleted_task(self):
        task, _ = self.manager.add_book(queue_fixture.BOOK)
        self.manager._pause_events[task.id] = threading.Event()
        self.manager._cancel_events[task.id] = threading.Event()
        progress = self.manager._progress_callback(task)
        progress(1, 100, 10)
        self.manager.remove(task.id)
        from zlib_dl.errors import DownloadCancelledError
        with self.assertRaises(DownloadCancelledError):
            progress(2, 100, 10)
        self.assertFalse(self.db.load_tasks())

    def test_failed_db_delete_keeps_queue_item(self):
        task, _ = self.manager.add_book(queue_fixture.BOOK)
        with mock.patch.object(self.db, 'delete_task', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                self.manager.remove(task.id)
        self.assertIs(self.manager.queue.get(task.id), task)
        self.assertEqual(self.db.load_tasks()[0]['id'], task.id)

    def test_removed_pending_record_journal_does_not_restore_removed_queue_item(self):
        task, _ = self.manager.add_book(queue_fixture.BOOK)
        path = Path(self.tmp) / 'saved.epub'
        path.write_bytes(b'fixture')
        self.manager.queue.update(task.id, status=TaskStatus.RECORD_PENDING.value, file_path=str(path), downloaded=7)
        from zlib_dl import record_recovery
        record_recovery.save(task)
        self.assertTrue(record_recovery.journal_path(task).exists())
        self.manager.remove(task.id)
        self.manager.recover_records()
        self.assertFalse(self.manager.queue.all())
        self.assertTrue(path.exists())


@unittest.skipUnless(os.name == "nt", "资源管理器定位依赖 Windows Shell API")
class ShellRevealTest(unittest.TestCase):
    def run_shell(self, *, initialized=0, parse_result=0, open_result=0):
        shell, ole = mock.Mock(), mock.Mock()
        ole.CoInitializeEx.return_value = initialized
        def parse(path, context, out, flags, attributes):
            if parse_result == 0:
                ctypes.cast(out, ctypes.POINTER(ctypes.c_void_p))[0] = ctypes.c_void_p(1234)
            return parse_result
        shell.SHParseDisplayName.side_effect = parse
        shell.SHOpenFolderAndSelectItems.return_value = open_result
        libraries = {'shell32': shell, 'ole32': ole}
        patch = mock.patch('zlib_dl.shell.ctypes.WinDLL', side_effect=lambda name, **kwargs: libraries[name])
        return shell, ole, patch

    def test_shell_select_uses_full_unicode_pidl_and_releases_resources(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '书名, 有空格.epub'
            path.write_bytes(b'fixture')
            shell, ole, patch = self.run_shell()
            with patch:
                self.assertEqual(reveal_file(path), str(path))
            self.assertEqual(shell.SHParseDisplayName.call_args.args[0], str(path))
            self.assertEqual(shell.SHOpenFolderAndSelectItems.call_args.args[1:], (0, None, 0))
            ole.CoTaskMemFree.assert_called_once()
            ole.CoUninitialize.assert_called_once()

    def test_existing_com_mode_is_not_uninitialized_by_this_call(self):
        with tempfile.NamedTemporaryFile() as file:
            shell, ole, patch = self.run_shell(initialized=-2147417850)
            with patch:
                reveal_file(file.name)
            ole.CoTaskMemFree.assert_called_once()
            ole.CoUninitialize.assert_not_called()

    def test_shell_failure_still_frees_pidl_and_reports_error(self):
        with tempfile.NamedTemporaryFile() as file:
            shell, ole, patch = self.run_shell(open_result=-2147467259)
            with patch, self.assertRaises(OSError):
                reveal_file(file.name)
            ole.CoTaskMemFree.assert_called_once()
            ole.CoUninitialize.assert_called_once()

    def test_missing_file_does_not_open_or_create_a_directory(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch('zlib_dl.shell.ctypes.WinDLL') as dll:
            with self.assertRaises(FileNotFoundError):
                reveal_file(str(Path(tmp) / 'missing.epub'))
            dll.assert_not_called()
