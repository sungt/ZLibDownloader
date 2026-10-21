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

    def show(self, page, table=None):
        self.app.show_page(page)
        if page == 'home' and table is not None:
            self.app.home_activity_tabs.select(1 if table is self.app.home_new_table else 0)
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
                self.show(page, table)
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
                self.show(page, table)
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

    def test_send_to_kindle_on_every_file_list_when_app_installed(self):
        """装了 Send to Kindle 时，各文件列表与弹窗的右键菜单都能直接发送。"""
        self._pump(.25)
        book = Book(id='1', hash='a1', title='书目1', author='作者', extension='epub')
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        task = self.task(1, completed=True)
        self.ctx.db.record_download(book_id='1', book_hash='a1', extension='epub', title=book.title,
            author=book.author, file_path=path)
        self.app._show_search_results(SearchPage(books=[book]))
        self.app._show_newbooks(SearchPage(books=[book]))
        self.app._newbooks_loaded = True
        self.app.refresh_history()
        self.app.refresh_library()
        self.app._refresh_home_recent()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()),
                        '历史列表应异步加载出结果')
        self._pump(.3)
        self.app._home_new_books = {'hn-1-a1': book}
        self.app.home_new_table.clear()
        self.app.home_new_table.add((book.title, book.author, '中文', 'epub'), iid='hn-1-a1')
        pages = ['search', 'newbooks', 'home', 'home', 'history', 'queue', 'library']
        with mock.patch.object(self.app, 'refresh_home'), \
                mock.patch('zlib_dl.kindle.find_send_to_kindle', return_value=r'C:\Fake\SendToKindle.exe'), \
                mock.patch('zlib_dl.kindle.subprocess.Popen') as popen:
            for page, (table, getter, source) in zip(pages, self.app._book_tables):
                with self.subTest(page=page, table=str(table.tree)):
                    self.show(page)
                    iid = table.tree.get_children()[0]
                    menu = self.menu(table, iid)
                    self.assertIn('发送到 Kindle', self.labels(menu))
                    self.invoke(menu, '发送到 Kindle')
                    command = popen.call_args.args[0]
                    self.assertEqual(command[:5], [r'C:\Fake\SendToKindle.exe', '-cmd', 'send',
                                                   '-launcher', 'shellextension'])
                    self.assertIn(task.file_path if table is self.app.queue_table else path, command)
            # “已下载的文件”弹窗的右键菜单
            dialog = self.app.show_downloaded_files(book)
            self._pump(.05)
            state = self.app._downloaded_files_dialog
            row = state['table'].tree.get_children()[0]
            state['table'].tree.selection_set(row)
            state['table'].tree.focus(row)
            with mock.patch('tkinter.Menu.tk_popup'):
                state['show_menu']()
            self.assertIn('发送到 Kindle', self.labels(state['menu']))
            self.invoke(state['menu'], '发送到 Kindle')
            self.assertIn(path, popen.call_args.args[0])
            dialog.destroy()
            # 首页“今日完成”弹窗的右键菜单
            self.app._home_show_today_done()
            today = self.app._today_done_dialog
            rows = today['table'].tree.get_children()
            self.assertTrue(rows)
            today['table'].tree.selection_set(rows[0])
            today['table'].tree.focus(rows[0])
            with mock.patch('tkinter.Menu.tk_popup'):
                today['show_menu']()
            self.assertIn('发送到 Kindle', self.labels(today['menu']))
            self.invoke(today['menu'], '发送到 Kindle')
            self.assertIn(path, popen.call_args.args[0])
            today['dialog'].destroy()

    def test_send_to_kindle_hidden_without_app_and_disabled_for_unsupported_format(self):
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        self.ctx.db.record_download(book_id='1', book_hash='a', title='书', author='作者', extension='epub', file_path=path)
        self.app._show_search_results(SearchPage(books=[Book(id='1', hash='a', title='书', author='作者', extension='epub')]))
        self.show('search')
        with mock.patch('zlib_dl.kindle.find_send_to_kindle', return_value=''), \
                mock.patch('zlib_dl.kindle.subprocess.Popen') as popen:
            labels = self.labels(self.menu(self.app.search_table, 's-1-a'))
            self.assertNotIn('发送到 Kindle', labels)
            popen.assert_not_called()
        mobi = str(Path(self._tmp.name) / 'legacy.mobi')
        Path(mobi).write_bytes(b'fixture')
        self.ctx.db.record_download(book_id='9', book_hash='z', title='旧格式', author='作者', extension='mobi', file_path=mobi)
        self.app._show_search_results(SearchPage(books=[Book(id='9', hash='z', title='旧格式', author='作者', extension='mobi')]))
        with mock.patch('zlib_dl.kindle.find_send_to_kindle', return_value=r'C:\Fake\SendToKindle.exe'), \
                mock.patch('zlib_dl.kindle.subprocess.Popen') as popen:
            menu = self.menu(self.app.search_table, 's-9-z')
            labels = self.labels(menu)
            self.assertIn('发送到 Kindle（格式不支持）', labels)
            index = next(i for i in range(menu.index('end') + 1) if menu.type(i) == 'command'
                         and menu.entrycget(i, 'label') == '发送到 Kindle（格式不支持）')
            self.assertEqual(menu.entrycget(index, 'state'), 'disabled')
            popen.assert_not_called()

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
                mock.patch.object(self.app, 'open_path') as open_file, \
                mock.patch.object(self.app, 'open_with_dialog') as choose, \
                mock.patch('webbrowser.open', return_value=True) as browser:
            state['show_local_menu'](SimpleNamespace(x_root=10, y_root=10))
            self.invoke(state['local_menu'], '打开')
            open_file.assert_called_once_with(path)
            self.invoke(state['local_menu'], '打开方式…')
            choose.assert_called_once_with(path)
            self.invoke(state['local_menu'], '打开所在目录并选中文件')
            reveal.assert_called_once_with(path)
            self.invoke(state['local_menu'], '打开豆瓣链接')
            self.assertEqual(parse_qs(urlsplit(browser.call_args.args[0]).query)['search_text'], [other.title])
        dialog.destroy()

    # —— 反馈一：首页“最近收录”的下载状态列 ——

    def test_home_newbooks_shows_download_status_column(self):
        """首页“最近收录”窗口有“下载状态”列，异步刷新后显示已下载，书名不再带 ✓ 前缀。"""
        self._pump(.4)   # 等启动时的首次首页刷新落地，再注入测试行
        book = Book(id='1', hash='a1', title='首页书', author='作者', extension='epub')
        path = str(Path(self._tmp.name) / '首页书.epub')
        Path(path).write_bytes(b'fixture')
        self.ctx.db.record_download(book_id='1', book_hash='a1', extension='epub', title=book.title,
                                    author=book.author, file_path=path)
        self.app._home_new_books = {'hn-1-a1': book}
        table = self.app.home_new_table
        table.clear()
        table.add((book.title, book.author, '中文', '2020', '简体中文', 'epub', '1.00 MB', '今天 10:00', ''),
                  iid='hn-1-a1')
        self.assertIn('status', self.visible(table), '首页最近收录应有下载状态列')
        self.app._refresh_book_download_markers()
        self.assertTrue(self._wait_until(lambda: table.tree.set('hn-1-a1', 'status') == '✓ 已下载'),
                        '下载状态列应异步补上已下载标记')
        self.assertEqual(table.tree.set('hn-1-a1', 'title'), book.title, '有状态列时书名不应再带 ✓ 前缀')

    # —— 反馈二：已完成书目右键“打开 / 打开方式” ——

    def test_completed_book_menu_offers_open_and_open_with(self):
        book = Book(id='1', hash='a1', title='书目1', author='作者', extension='epub')
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        self.task(1, completed=True)
        self.ctx.db.record_download(book_id='1', book_hash='a1', extension='epub', title=book.title,
                                    author=book.author, file_path=path)
        self.app._show_search_results(SearchPage(books=[book]))
        self.show('search')
        menu = self.menu(self.app.search_table, 's-1-a1')
        self.assertIn('打开', self.labels(menu))
        self.assertIn('打开方式…', self.labels(menu))
        with mock.patch.object(self.app, 'open_path') as open_file:
            self.invoke(menu, '打开')
            open_file.assert_called_once_with(path)
        with mock.patch.object(self.app, 'open_with_dialog') as choose:
            self.invoke(menu, '打开方式…')
            choose.assert_called_once_with(path)
        # 未下载的书目：两项都置灰，不会误用同书其它格式的文件
        self.app._show_search_results(SearchPage(books=[Book(id='9', hash='z9', title='未下载', extension='epub')]))
        menu = self.menu(self.app.search_table, 's-9-z9')
        for label in ('打开', '打开方式…'):
            index = next(index for index in range(menu.index('end') + 1)
                         if menu.type(index) == 'command' and menu.entrycget(index, 'label') == label)
            self.assertEqual(menu.entrycget(index, 'state'), 'disabled', label)

    def test_file_dialogs_offer_open_with(self):
        book = Book(id='1', hash='a1', title='书目1', author='作者', extension='epub')
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        self.task(1, completed=True)
        self.ctx.db.record_download(book_id='1', book_hash='a1', extension='epub', title=book.title,
                                    author=book.author, file_path=path)
        dialog = self.app.show_downloaded_files(book)
        self._pump(.05)
        state = self.app._downloaded_files_dialog
        row = state['table'].tree.get_children()[0]
        state['table'].tree.selection_set(row)
        state['table'].tree.focus(row)
        with mock.patch('tkinter.Menu.tk_popup'):
            state['show_menu']()
        self.assertIn('打开方式…', self.labels(state['menu']))
        with mock.patch.object(self.app, 'open_with_dialog') as choose:
            self.invoke(state['menu'], '打开方式…')
            choose.assert_called_once_with(path)
        dialog.destroy()
        self.app._home_show_today_done()
        today = self.app._today_done_dialog
        rows = today['table'].tree.get_children()
        self.assertTrue(rows)
        today['table'].tree.selection_set(rows[0])
        today['table'].tree.focus(rows[0])
        with mock.patch('tkinter.Menu.tk_popup'):
            today['show_menu']()
        self.assertIn('打开方式…', self.labels(today['menu']))
        with mock.patch.object(self.app, 'open_with_dialog') as choose:
            self.invoke(today['menu'], '打开方式…')
            choose.assert_called_once()
        today['dialog'].destroy()

    def test_open_with_dialog_uses_shell_choice_and_reports_missing_file(self):
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        with mock.patch('zlib_dl.osutil.open_with_choice') as choice:
            self.app.open_with_dialog(path)
            choice.assert_called_once_with(path)
        with mock.patch.object(self.app, 'toast') as toast, \
                mock.patch('zlib_dl.osutil.open_with_choice') as choice:
            self.app.open_with_dialog(str(Path(self._tmp.name) / 'missing.epub'))
            self.assertIn('missing.epub', toast.call_args.args[0])
            choice.assert_not_called()

    # —— 反馈三：单击行任意位置切换选中 ——

    def click_row(self, table, iid, column='title'):
        table.tree.see(iid)
        self._pump(.03)
        x, y, width, height = table.tree.bbox(iid, column)
        table.tree.event_generate('<Button-1>', x=x + width // 2, y=y + height // 2)
        table.tree.event_generate('<ButtonRelease-1>', x=x + width // 2, y=y + height // 2)
        self._pump(.05)

    def test_click_anywhere_toggles_checkbox_in_every_list(self):
        """默认“点击整行即勾选”：所有书单单击行内任意位置勾选，再单击取消。"""
        book = Book(id='1', hash='a1', title='书目1', author='作者', extension='epub')
        path = str(Path(self._tmp.name) / 'owned.epub')
        Path(path).write_bytes(b'fixture')
        self.ctx.db.record_download(book_id='1', book_hash='a1', extension='epub', title=book.title,
                                    author=book.author, file_path=path)
        task = self.task(1, completed=True)
        self.app._show_search_results(SearchPage(books=[book]))
        self.app._show_newbooks(SearchPage(books=[book]))
        self.app._newbooks_loaded = True
        self.app.refresh_history()
        self.app.refresh_library()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()), '历史列表应异步加载出结果')
        self.assertEqual(self.ctx.settings.selection_click_mode, 'row', '默认应为点击整行即勾选')
        cases = [('search', self.app.search_table, 's-1-a1'),
                 ('newbooks', self.app.newbooks_table, 'n-1-a1'),
                 ('queue', self.app.queue_table, 'task-' + task.id),
                 ('history', self.app.history_table, None),
                 ('library', self.app.library_table, None)]
        for page, table, expected in cases:
            with self.subTest(page=page):
                self.show(page)
                self.assertTrue(self._wait_until(lambda t=table: t.tree.get_children()), page)
                self._pump(.15)
                iid = expected if expected and table.exists(expected) else table.tree.get_children()[0]
                self.click_row(table, iid)
                self.assertEqual(table.tree.set(iid, 'checked'), '☑', '%s：单击行应勾选' % page)
                self.assertEqual(table.selected(), [iid], page)
                self.click_row(table, iid)
                self.assertEqual(table.tree.set(iid, 'checked'), '☐', '%s：再次单击应取消' % page)
                self.assertEqual(table.selected(), [], page)

    def test_double_click_on_row_toggles_instead_of_opening_detail(self):
        """“点击整行即勾选”下，双击就是勾选后又取消，不会弹出详情窗口。"""
        book = Book(id='1', hash='a1', title='书目1', author='作者', extension='epub')
        self.app._show_search_results(SearchPage(books=[book]))
        self.show('search')
        table = self.app.search_table
        iid = table.tree.get_children()[0]
        self.click_row(table, iid)
        self.assertEqual(table.tree.set(iid, 'checked'), '☑')
        with mock.patch.object(self.app, 'show_book_detail_dialog') as detail:
            x, y, width, height = table.tree.bbox(iid, 'title')
            table.tree.event_generate('<Button-1>', x=x + width // 2, y=y + height // 2)
            table.tree.event_generate('<ButtonRelease-1>', x=x + width // 2, y=y + height // 2)
            self._pump(.1)
            detail.assert_not_called()
        self.assertEqual(table.tree.set(iid, 'checked'), '☐', '第二下应取消勾选')

    def test_double_click_still_opens_detail_in_locate_mode(self):
        """保留旧习惯（点击行仅定位）时，双击行仍然打开详情。"""
        book = Book(id='1', hash='a1', title='书目1', author='作者', extension='epub')
        self.ctx.settings.selection_click_mode = 'locate'
        self.app._show_search_results(SearchPage(books=[book]))
        self.show('search')
        table = self.app.search_table
        iid = table.tree.get_children()[0]
        with mock.patch.object(self.app, 'show_book_detail_dialog') as detail:
            self.click_row(table, iid)
            x, y, width, height = table.tree.bbox(iid, 'title')
            table.tree.event_generate('<Button-1>', x=x + width // 2, y=y + height // 2)
            table.tree.event_generate('<ButtonRelease-1>', x=x + width // 2, y=y + height // 2)
            self._pump(.1)
            detail.assert_called_once()
        self.assertEqual(table.selected(), [], '点击行仅定位时不应勾选')

    # —— 反馈四：“加入队列并开始下载”按钮 ——

    def test_start_download_button_enqueues_without_leaving_page(self):
        books = [Book(id='1', hash='a1', title='书1', extension='epub'),
                 Book(id='2', hash='a2', title='书2', extension='epub')]
        self.app._show_search_results(SearchPage(books=books))
        self.show('search')
        self.app.search_table.tree.selection_set(['s-1-a1'])
        self.app._sync_search_selection()
        menu = self.app.search_download_actions.menu
        self.assertEqual(menu.entrycget(0, 'label'), '加入待开始队列（暂不下载）')
        self.assertEqual(menu.entrycget(1, 'label'), '开始下载')
        menu.invoke(1)
        tasks = self.ctx.downloads.queue.all()
        self.assertEqual([task.book_id for task in tasks], ['1'])
        self.assertNotEqual(tasks[0].status, TaskStatus.PLANNED.value, '应直接开始下载，而不是加入待开始')
        self.assertEqual(self.app.current_page, 'search', '不应跳转到下载队列窗口')

        self.app._show_newbooks(SearchPage(books=books))
        self.app._newbooks_loaded = True
        self.show('newbooks')
        self.assertTrue(self._wait_until(lambda: self.app.newbooks_table.tree.get_children()))
        self.app.newbooks_table.tree.selection_set(['n-2-a2'])
        self.app.newbooks_checks.sync()
        self.assertEqual(self.app.newbooks_download_actions.menu.entrycget(1, 'label'), '开始下载')
        self.app.newbooks_download_actions.menu.invoke(1)
        self.assertEqual({task.book_id for task in self.ctx.downloads.queue.all()}, {'1', '2'})
        self.assertEqual(self.app.current_page, 'newbooks', '不应跳转到下载队列窗口')

    # —— 反馈五：入队成功后立即取消勾选 ——

    def test_queue_buttons_clear_selection_after_enqueue(self):
        """搜索页三个入队按钮：成功后立即取消本页勾选，操作条收回。"""
        for index, button in enumerate(('开始下载', '加入待开始队列', '开始下载并留在此页')):
            book = Book(id=str(10 + index), hash='c%d' % index, title='书%d' % index, extension='epub')
            self.app._show_search_results(SearchPage(books=[book]))
            self.show('search')
            table = self.app.search_table
            iid = table.tree.get_children()[0]
            table.tree.selection_set([iid])
            self.app._sync_search_selection()
            self.assertEqual(self.app.search_selection_var.get(), '本页已选 1 本')
            if index == 0:
                self.app.search_download_button.invoke()
            else:
                self.app.search_download_actions.menu.invoke(index - 1)
            self.assertIn(str(10 + index), {task.book_id for task in self.ctx.downloads.queue.all()}, button)
            self.assertEqual(table.selected(), [], '%s：入队成功后应取消勾选' % button)
            self.assertEqual(table.tree.set(iid, 'checked'), '☐', button)
            self.assertEqual(self.app.search_selection_var.get(), '本页已选 0 本', button)
            self.assertEqual(self.app.search_selected_actions.winfo_manager(), '',
                             '%s：取消勾选后应收回批量操作按钮' % button)

    def test_newbooks_buttons_clear_selection_after_enqueue(self):
        """最近收录页三个入队按钮：成功后立即取消勾选。"""
        for index, button in enumerate(('开始下载', '加入待开始队列', '开始下载并留在此页')):
            book = Book(id=str(20 + index), hash='d%d' % index, title='收录%d' % index, extension='epub')
            self.app._show_newbooks(SearchPage(books=[book]))
            self.app._newbooks_loaded = True
            self.show('newbooks')
            self.assertTrue(self._wait_until(lambda: self.app.newbooks_table.tree.get_children()))
            table = self.app.newbooks_table
            iid = table.tree.get_children()[0]
            table.tree.selection_set([iid])
            self.app.newbooks_checks.sync()
            self.assertEqual(self.app.newbooks_selection_var.get(), '本页已选 1 本')
            if index == 0:
                self.app.newbooks_download_button.invoke()
            else:
                self.app.newbooks_download_actions.menu.invoke(index - 1)
            self.assertIn(str(20 + index), {task.book_id for task in self.ctx.downloads.queue.all()}, button)
            self.assertEqual(table.selected(), [], '%s：入队成功后应取消勾选' % button)
            self.assertEqual(table.tree.set(iid, 'checked'), '☐', button)
            self.assertEqual(self.app.newbooks_selection_var.get(), '本页已选 0 本', button)

    def test_cancelled_batch_keeps_selection(self):
        """整批取消（没有新增任务）时保留勾选，方便调整后重试。"""
        book = Book(id='30', hash='e0', title='书30', extension='epub')
        self.app._show_search_results(SearchPage(books=[book]))
        self.show('search')
        table = self.app.search_table
        iid = table.tree.get_children()[0]
        table.tree.selection_set([iid])
        self.app._sync_search_selection()
        with mock.patch.object(self.app, 'add_books_to_queue', return_value=0):
            self.app.search_download_actions.menu.invoke(0)
        self.assertEqual(table.selected(), [iid], '未新增任务时不应清空勾选')
        self.assertEqual(self.app.search_selection_var.get(), '本页已选 1 本')

        self.app._show_newbooks(SearchPage(books=[book]))
        self.app._newbooks_loaded = True
        self.show('newbooks')
        self.assertTrue(self._wait_until(lambda: self.app.newbooks_table.tree.get_children()))
        table = self.app.newbooks_table
        iid = table.tree.get_children()[0]
        table.tree.selection_set([iid])
        self.app.newbooks_checks.sync()
        with mock.patch.object(self.app, 'add_books_to_queue', return_value=0):
            self.app.newbooks_download_actions.menu.invoke(0)
        self.assertEqual(table.selected(), [iid], '未新增任务时不应清空勾选')


class ClickModeMigrationTest(unittest.TestCase):
    def test_legacy_checkbox_setting_migrates_to_row_click(self):
        from zlib_dl.models import Settings
        self.assertEqual(Settings.from_dict({}).selection_click_mode, 'row')
        self.assertEqual(Settings.from_dict({'selection_click_mode': 'checkbox'}).selection_click_mode, 'row')
        self.assertEqual(Settings.from_dict({'selection_click_mode': 'row'}).selection_click_mode, 'row')
        self.assertEqual(Settings.from_dict({'selection_click_mode': 'locate'}).selection_click_mode, 'locate')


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


class OpenWithTest(unittest.TestCase):
    def test_open_with_choice_uses_windows_openas_verb(self):
        from zlib_dl import osutil
        with mock.patch.object(osutil.os, 'startfile', create=True) as starter:
            osutil.open_with_choice('C:/books/书名.epub')
        starter.assert_called_once_with('C:/books/书名.epub', 'openas')

    def test_open_with_choice_falls_back_to_default_without_startfile(self):
        from zlib_dl import osutil
        with mock.patch.object(osutil.os, 'startfile', None):
            with mock.patch.object(osutil, 'open_with_default') as fallback:
                osutil.open_with_choice('C:/books/x.epub')
        fallback.assert_called_once_with('C:/books/x.epub')
