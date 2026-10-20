"""A/B 评审修复：真实 SQLite 迁移、批量修改和公开书单持久化。"""
import json
import os
import sqlite3
import tempfile
import unittest

from zlib_dl.db import DatabaseManager, SCHEMA_VERSION
from zlib_dl.models import Book, DownloadTask
from zlib_dl.notices import NotificationCenter
from zlib_dl.services.download import DownloadManager


class ReviewDataTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.path = os.path.join(self.temp.name, 'review.db')
        self.db = DatabaseManager(self.path)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(lambda: self.db.close())

    def record(self, book_id, **kwargs):
        self.db.record_download(book_id=str(book_id), book_hash='hash', extension='epub',
                                title=kwargs.pop('title', '演示书 ' + str(book_id)),
                                author=kwargs.pop('author', '演示作者'), **kwargs)
        return self.db.find_download(str(book_id), 'hash', 'epub')

    def test_publisher_survives_download_record_history_and_empty_upsert(self):
        manager = DownloadManager(accounts=None, db=self.db)
        manager._record_file(DownloadTask(id='publisher-test', book_id='1', book_hash='hash',
                                          extension='epub', title='演示书', publisher='甲出版社'))
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['publisher'], '甲出版社')
        self.assertEqual(self.db.history()[0].publisher, '甲出版社')
        self.record(1, publisher='')
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['publisher'], '甲出版社')
        self.assertEqual(self.db.history()[0].publisher, '甲出版社')
        self.assertEqual(self.db.get_meta('schema_version'), str(SCHEMA_VERSION))

    def test_publisher_backfill_only_exact_versions_and_empty_fields(self):
        self.record(1)
        self.record(2, publisher='已有出版社')
        self.db.backfill_publishers([('1', 'different-hash', '不能误补'), ('1', 'hash', '缓存出版社'),
                                    ('2', 'hash', '不覆盖')])
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['publisher'], '缓存出版社')
        self.assertEqual(self.db.find_download('2', 'hash', 'epub')['publisher'], '已有出版社')
        self.assertEqual(next(h for h in self.db.history() if h.book_id == '1').publisher, '缓存出版社')

    def test_groups_use_exact_field_including_missing_metadata(self):
        one = self.record(1, author='作者甲', publisher='出版社甲')
        other = self.record(2, author='作者乙', title='作者甲的故事', publisher='出版社乙')
        self.db.update_library(other['id'], tags='作者甲')
        self.record(3, publisher='')
        for field, value, expected in [('author', '作者甲', ['1']), ('publisher', '出版社甲', ['1']),
                                        ('publisher', '', ['3'])]:
            rows, count = self.db.library(group_field=field, group_value=value)
            self.assertEqual([r['book_id'] for r in rows], expected)
            self.assertEqual(count, len(expected))
        self.assertEqual(len(self.db.library_groups('publisher')), 3)
        with self.assertRaises(ValueError):
            self.db.library(group_field='title; DROP TABLE downloads', group_value='')

    def test_tags_append_remove_replace_preserve_reading_state_and_undo(self):
        rows = [self.record(1), self.record(2)]
        for row, state in zip(rows, ('已读', '在读')):
            self.db.update_library(row['id'], tags='原有, 共同', read_state=state)
        ids = [r['id'] for r in rows]
        edits = self.db.edit_library_annotations(ids, tags='新增，原有', tag_mode='append')
        for book_id, state in [('1', '已读'), ('2', '在读')]:
            row = self.db.find_download(book_id, 'hash', 'epub')
            self.assertEqual(row['read_state'], state)
            self.assertEqual(row['tags'], '原有, 共同, 新增')
        self.assertEqual(self.db.undo_library_annotations(edits), 2)
        self.db.edit_library_annotations(ids, tags='共同', tag_mode='remove')
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['tags'], '原有')
        self.db.edit_library_annotations(ids, tags='', tag_mode='replace', read_state='未读')
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['tags'], '')
        self.assertEqual(self.db.find_download('2', 'hash', 'epub')['read_state'], '未读')

    def test_annotation_batch_rolls_back_on_partial_database_failure(self):
        rows = [self.record(1), self.record(2)]
        self.db._conn.execute("CREATE TRIGGER fail_second BEFORE UPDATE ON downloads WHEN OLD.book_id='2' "
                              "BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.edit_library_annotations([r['id'] for r in rows], tags='新增')
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['tags'], '')

    def test_undo_preserves_changes_made_after_the_batch(self):
        row = self.record(1)
        edits = self.db.edit_library_annotations([row['id']], tags='本批')
        self.db.update_library(row['id'], tags='之后的人工修改')
        self.assertEqual(self.db.undo_library_annotations(edits), 0)
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['tags'], '之后的人工修改')

    def test_book_lists_survive_reopen_and_exclude_temporary_download_urls(self):
        book = Book(id='1', hash='hash', title='演示书', publisher='甲出版社', isbn='9780000000002',
                    extension='epub', download_url='https://cdn.example/download?token=secret')
        self.db.save_book_list('__basket__', [book, book])
        self.db.save_book_list('主题书单', [book])
        raw = self.db._conn.execute('SELECT books FROM book_lists').fetchone()[0]
        self.assertNotIn('secret', raw)
        self.db.close()
        self.db = DatabaseManager(self.path)
        saved = self.db.load_book_list('__basket__')
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].publisher, '甲出版社')
        self.assertEqual(saved[0].isbn, book.isbn)
        self.assertEqual(self.db.book_list_names(), ['主题书单'])
        self.db.delete_book_list('主题书单')
        self.assertEqual(self.db.book_list_names(), [])

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 35), '该迁移夹具需要 SQLite DROP COLUMN')
    def test_existing_schema3_keeps_records_and_gains_additive_tables_and_columns(self):
        row = self.record(1, publisher='待移除的新版列')
        self.db.update_library(row['id'], tags='旧标签', read_state='已读')
        self.db.close()
        with sqlite3.connect(self.path) as connection:
            connection.execute('ALTER TABLE downloads DROP COLUMN publisher')
            connection.execute('ALTER TABLE history DROP COLUMN publisher')
            connection.execute('DROP TABLE book_lists')
        self.db = DatabaseManager(self.path)
        migrated = self.db.find_download('1', 'hash', 'epub')
        self.assertEqual((migrated['title'], migrated['tags'], migrated['read_state']), ('演示书 1', '旧标签', '已读'))
        self.assertEqual(migrated['publisher'], '')
        self.assertEqual(self.db.get_meta('schema_version'), '3')
        self.db.save_book_list('__basket__', [Book(id='1', hash='hash', extension='epub')])
        self.assertEqual(len(self.db.load_book_list('__basket__')), 1)
        self.record(1, publisher='出版社补全')
        self.assertEqual(len(self.db.library()[0]), 1)
        self.assertEqual(self.db.find_download('1', 'hash', 'epub')['publisher'], '出版社补全')

    def test_notices_eviction_keeps_unread_within_stored_count(self):
        center = NotificationCenter(capacity=10)
        for index in range(15):
            center.add('info', str(index))
        self.assertEqual((center.count(), center.unread()), (10, 10))
        center.mark_all_read()
        for index in range(5):
            center.add('info', str(index))
        self.assertEqual((center.count(), center.unread()), (10, 5))
        center.clear()
        self.assertEqual((center.count(), center.unread()), (0, 0))


from types import SimpleNamespace
from unittest import mock
from tests.zlib import test_gui_smoke as gui


@unittest.skipUnless(gui.HAVE_TK, '需要 Tk 图形环境')
class ReviewGuiTest(unittest.TestCase):
    setUp = gui.GuiSmokeTest.setUp
    tearDown = gui.GuiSmokeTest.tearDown
    _pump = gui.GuiSmokeTest._pump
    _wait_until = gui.GuiSmokeTest._wait_until

    def walk(self, parent):
        for child in parent.winfo_children():
            yield child
            yield from self.walk(child)

    def button(self, parent, text):
        return next(w for w in self.walk(parent) if w.winfo_class() == 'TButton' and str(w.cget('text')) == text)

    def books(self):
        return [Book(id=str(100+i), hash='hash', title='演示图书 %d' % i, author='演示作者',
                     extension='epub', publisher='演示出版社', year='2023', filesize=1024) for i in range(3)]

    def test_tag_dialog_only_changes_explicit_fields_and_can_undo(self):
        for i, state in enumerate(('已读', '在读')):
            self.ctx.db.record_download(book_id=str(i), book_hash='hash', extension='epub', title='演示', author='作者')
            record = self.ctx.db.find_download(str(i), 'hash', 'epub')
            self.ctx.db.update_library(record['id'], tags='原有', read_state=state)
        self.app.show_page('library')
        self.assertTrue(self._wait_until(lambda: len(self.app._library_records) == 2))
        self.app.library_checks.select_all()
        dialog = self.app.library_edit()
        editor = self.app._library_edit_state
        self.assertEqual(editor['read_state'].get(), '不修改')
        entry = next(w for w in self.walk(dialog) if w.winfo_class() == 'TEntry')
        entry.insert(0, '新增')
        self.button(dialog, '保存').invoke()
        for i, state in enumerate(('已读', '在读')):
            record = self.ctx.db.find_download(str(i), 'hash', 'epub')
            self.assertEqual((record['tags'], record['read_state']), ('原有, 新增', state))
        self.app.library_undo_button.invoke()
        self.assertEqual(self.ctx.db.find_download('0', 'hash', 'epub')['tags'], '原有')

    def test_publisher_group_dialog_filters_exact_field(self):
        for i, publisher in enumerate(('甲出版社', '乙出版社')):
            self.ctx.db.record_download(book_id=str(i), book_hash='hash', extension='epub',
                title='甲出版社的故事', author='演示作者', publisher=publisher)
        self.app.library_browse_groups()
        dialog = next(w for w in self.root.winfo_children() if w.winfo_class() == 'Toplevel' and w.title() == '分组浏览')
        self.root.deiconify()
        dialog.geometry('520x380')
        self._pump(.1)
        for label in ('清除筛选', '查看这一组'):
            control = self.button(dialog, label)
            self.assertTrue(control.winfo_ismapped(), label)
            self.assertLessEqual(control.winfo_rooty()+control.winfo_height(), dialog.winfo_rooty()+dialog.winfo_height())
        combo = next(w for w in self.walk(dialog) if w.winfo_class() == 'TCombobox')
        combo.set('出版社')
        combo.event_generate('<<ComboboxSelected>>')
        self.root.update()
        tree = next(w for w in self.walk(dialog) if w.winfo_class() == 'Treeview')
        iid = next(i for i in tree.get_children() if tree.item(i, 'values')[0] == '甲出版社')
        tree.selection_set(iid)
        self.button(dialog, '查看这一组').invoke()
        self.assertTrue(self._wait_until(lambda: len(self.app._library_records) == 1))
        record = next(iter(self.app._library_records.values()))
        self.assertEqual(record['publisher'], '甲出版社')
        self.assertIn('精确分组 出版社', self.app.library_filter_summary.value.get())

    def test_search_preset_round_trip_and_legacy_defaults(self):
        host = self.app
        host.search_var.set('演示查询')
        host.search_year_filter.set('只看无年份')
        host.search_server_order_var.set('最新收录')
        host._search_advanced['max_size'].set('5')
        host.search_sort_var.set('大小')
        host._search_sort_descending = True
        host.search_group_var.set(True)
        host.search_only_undownloaded.set(True)
        host.search_availability_var.set('隐藏本地可用')
        expected = host.snapshot_search()
        with mock.patch('tkinter.simpledialog.askstring', return_value='无年份的书'):
            host.save_search_preset()
        host.apply_saved_search({'query': '其他查询'})
        self.assertEqual(host.search_year_filter.get(), '全部')
        self.assertEqual(host.search_server_order_var.get(), '相关性')
        host.show_search_presets()
        dialog = next(w for w in self.root.winfo_children() if w.winfo_class() == 'Toplevel' and w.title().startswith('常用搜索'))
        listing = next(w for w in self.walk(dialog) if w.winfo_class() == 'Listbox')
        listing.selection_set(0)
        with mock.patch.object(host, 'do_search') as search:
            self.button(dialog, '搜索').invoke()
        search.assert_called_once_with(1, offline=False)
        self.assertEqual(host.snapshot_search(), expected)

    def test_basket_and_named_list_are_saved_and_reloaded_through_ui(self):
        self.app.stage_books(self.books()[:2])
        self.assertEqual(len(self.ctx.db.load_book_list('__basket__')), 2)
        dialog = self.app.show_book_basket()
        with mock.patch('tkinter.simpledialog.askstring', return_value='主题书单'):
            self.button(dialog, '保存为书单').invoke()
        self.button(dialog, '清空清单').invoke()
        self.assertEqual(self.ctx.db.load_book_list('__basket__'), [])
        self.app._basket_name_var.set('主题书单')
        self.button(dialog, '加入所选书单').invoke()
        self.assertEqual(len(self.ctx.db.load_book_list('__basket__')), 2)
        self.assertEqual(len(self.app.load_book_basket()), 2)
        self.assertEqual(self.app.show_book_basket(), dialog)

    def test_enter_opens_focused_book_without_changing_batch_selection(self):
        self.app._show_search_results(gui.SearchPage(books=self.books()))
        self.app.show_page('search')
        self.root.deiconify()
        self._pump(.2)
        tree = self.app.search_table.tree
        rows = tree.get_children()
        tree.selection_set(rows[:2])
        tree.focus(rows[2])
        tree.focus_force()
        self.root.update()
        with mock.patch.object(self.app, 'show_book_detail_dialog') as detail:
            tree.event_generate('<Return>')
            self.root.update()
        detail.assert_called_once_with(self.app._search_books[rows[2]])
        self.assertEqual(tree.selection(), rows[:2])

    def test_open_double_click_restores_selection_before_first_click(self):
        self.app._show_search_results(gui.SearchPage(books=self.books()))
        self.app.show_page('search')
        self.root.deiconify()
        self._pump(.2)
        tree = self.app.search_table.tree
        rows = tree.get_children()
        tree.selection_set(rows[:2])
        box = tree.bbox(rows[2], 'title')
        event = SimpleNamespace(x=box[0]+8, y=box[1]+8, state=0)
        self.ctx.settings.double_click_action = 'open'
        self.app.search_checks.click(event)
        self.assertIn(rows[2], tree.selection())
        self.assertIsNone(self.app.search_checks.consume_double_click(event))
        self.assertEqual(tree.selection(), rows[:2])
        self.assertEqual(tree.focus(), rows[2])

    def test_single_download_button_stays_on_page_and_keeps_planned_option(self):
        """“开始下载 N 本”与“下载选项”合并为一个按钮：单击开始下载并留在本页；右键菜单仍可加入待开始。"""
        self.ctx.downloads.stop(timeout=1)
        host = self.app
        host._show_search_results(gui.SearchPage(books=self.books()))
        host.show_page('search')
        controls = host.search_download_actions
        buttons = [child for child in controls.winfo_children() if child.winfo_class() == 'TButton']
        self.assertEqual(buttons, [host.search_download_button], '下载区只应保留一个按钮')
        rows = host.search_table.tree.get_children()
        host.search_table.tree.selection_set(rows[0])
        host.search_checks.sync()
        self.ctx.settings.open_queue_on_start = True   # 旧版偏好不再让主按钮跳转
        with mock.patch.object(host, 'toast') as toast:
            host.search_download_button.invoke()
        self.assertEqual(host.current_page, 'search')
        self.assertEqual(len(host.search_table.selected()), 0)
        message = toast.call_args[0][0]
        self.assertIn('已开始下载 1 本', message)
        self.assertEqual(toast.call_args[1]['action'][0], '查看队列')
        host.search_table.tree.selection_set(rows[1])
        host.search_checks.sync()
        controls.menu.invoke(controls.MENU_PLANNED)
        task = next(t for t in self.ctx.downloads.queue.all() if t.book_id == '101')
        self.assertEqual(task.status, 'planned')
        self.assertEqual(host.current_page, 'search')

    def test_queue_views_filter_and_global_actions_include_hidden_tasks(self):
        self.ctx.downloads.stop(timeout=1)
        states = ('waiting', 'downloading', 'planned', 'paused', 'failed', 'record_pending', 'completed', 'cancelled')
        for index, state in enumerate(states):
            self.ctx.downloads.queue.add(DownloadTask(id='view-%d' % index, book_id=str(index), book_hash='hash',
                                                     title='演示任务', status=state))
        expected = {'进行中': {0, 1}, '待处理': {2, 3, 4, 5}, '已结束': {6, 7}, '全部': set(range(8))}
        for view, indexes in expected.items():
            self.app.queue_view_var.set(view)
            self.app._queue_view_changed()
            visible = {int(i.removeprefix('task-view-')) for i in self.app.queue_table.tree.get_children()}
            self.assertEqual(visible, indexes)
        self.app.queue_view_var.set('待处理')
        self.app._queue_view_changed()
        self.app.queue_pause_all_button.invoke()
        self.assertEqual(self.ctx.downloads.queue.get('view-0').status, 'paused')
        self.assertIn('筛选外任务', self.app.queue_filter_summary.value.get())
        self.assertEqual(self.ctx.config_manager.load().queue_view, '待处理')

    def test_cover_grid_reflows_on_resize_and_keeps_selected_book(self):
        self.app.show_cover_grid('search_table', [(str(i), book) for i, book in enumerate(self.books()*4)], '评审演示')
        dialog = next(w for w in self.root.winfo_children() if w.winfo_class() == 'Toplevel' and w.title().startswith('封面墙'))
        self.root.deiconify()
        dialog.deiconify()
        dialog.geometry('980x680')
        self._pump(.3)
        state = self.app._cover_grid_state
        self.assertGreater(state['columns'], 1)
        state['selected'] = '1'
        previous = state['columns']
        dialog.geometry('740x680')
        self._pump(.3)
        self.assertLess(state['columns'], previous)
        self.assertEqual(state['selected'], '1')

    def test_home_uses_one_row_of_core_cards_and_full_height_book_tabs(self):
        self.app.show_page('home')
        self.root.geometry('1024x640')
        self.root.deiconify()
        self._pump(.25)
        self.assertFalse(self.app.home_extra_stats.winfo_ismapped())
        self.assertEqual(len(self.app.home_activity_tabs.tabs()), 2)
        self.assertGreater(self.app.home_recent_table.tree.winfo_height(), 180)
        self.app.home_stats_toggle.invoke()
        self.root.update_idletasks()
        self.assertTrue(self.app.home_extra_stats.winfo_ismapped())
        self.app.home_stats_toggle.invoke()
        self.assertFalse(self.app.home_extra_stats.winfo_ismapped())


    def test_toolbars_fit_light_dark_and_scaled_minimum_windows(self):
        original_scaling = self.root.tk.call('tk', 'scaling')
        original_ui_scale = self.app._ui_scale
        try:
            from tkinter import ttk
            from zlib_dl.gui.widgets import setup_theme
            callback_errors = self.enterContext(mock.patch('tkinter.messagebox.showerror'))
            self.ctx.downloads.stop(timeout=1)
            self.app._show_search_results(gui.SearchPage(books=self.books()))
            self.app._show_newbooks(gui.SearchPage(books=self.books()))
            self.app._newbooks_loaded = True
            self.root.minsize(800, 500)
            self.root.deiconify()
            for scale in (1, 1.5):
                self.root.tk.call('tk', 'scaling', scale*96/72)
                self.app._ui_scale = scale
                self.app.nav_panel.apply_width(self.app.nav_width())
                self.root.geometry('%dx%d' % (round(1024*scale), round(640*scale)))
                for mode in ('light', 'dark'):
                    self.ctx.settings.theme = mode
                    setup_theme(self.root, self.ctx.settings)
                    for page in ('search', 'newbooks', 'queue', 'history', 'library'):
                        with self.subTest(scale=scale, theme=mode, page=page):
                            self.app.show_page(page)
                            if page == 'search': self.app.search_checks.select_all()
                            if page == 'newbooks': self.app.newbooks_checks.select_all()
                            self._pump(.12)
                            parent = self.app._pages[page]
                            for widget in self.walk(parent):
                                if widget.winfo_class() not in ('TButton', 'TCheckbutton', 'TRadiobutton'):
                                    continue
                                if not widget.winfo_manager() or not widget.master.winfo_ismapped():
                                    continue
                                self.assertGreaterEqual(widget.winfo_width(), widget.winfo_reqwidth()*.94,
                                                        (widget, widget.cget('text')))
                                self.assertLessEqual(widget.winfo_rootx()+widget.winfo_width(),
                                                     parent.winfo_rootx()+parent.winfo_width()+2)
                            tree = getattr(self.app, self.app.SCROLL_TABLES[page]).tree
                            self.assertGreaterEqual(tree.winfo_height(), round(110*scale))
                            self.assertGreaterEqual(tree.column('title', 'width'), round(100*scale))
            self.app.show_page('search')
            self._pump(.1)
            height = self.app.search_table.tree.winfo_height()
            self.app.toggle_advanced_search()
            self._pump(.1)
            self.assertEqual(self.app.search_table.tree.winfo_height(), height,
                             '独立高级窗口不能压缩结果列表')
            self.app.search_advanced_dialog.withdraw()
            callback_errors.assert_not_called()
        finally:
            self.root.tk.call('tk', 'scaling', original_scaling)
            self.app._ui_scale = original_ui_scale

    def test_missing_file_filter_can_distinguish_records_from_available_files(self):
        book = self.books()[0]
        self.ctx.db.record_download(book_id=book.id, book_hash=book.hash, extension=book.extension,
                                   title=book.title, author=book.author, file_path=os.path.join(self._tmp.name, 'missing.epub'))
        self.app.search_availability_var.set('隐藏下载记录')
        self.assertEqual(self.app._drop_downloaded_books([book]), ([], 1))
        self.app.search_availability_var.set('隐藏本地可用')
        kept, hidden = self.app._drop_downloaded_books([book])
        self.assertEqual(kept, [book])
        self.assertEqual(hidden, 0)


    def test_larger_font_grows_minimum_window_within_the_screen(self):
        self.app.show_page('settings')
        self.root.geometry('1024x640+10+10')
        self.root.deiconify()
        self._pump(.15)
        self.app.setting_font_size.set('16')
        errors = self.enterContext(mock.patch('tkinter.messagebox.showerror'))
        self.app.settings_save_button.invoke()
        self.assertTrue(self._wait_until(lambda: not getattr(self.app, '_settings_saving', False)))
        self._pump(.2)
        factor = self.app._ui_scale*16/10
        expected_w = min(round(1024*factor), self.root.winfo_screenwidth()-64)
        expected_h = min(round(640*factor), self.root.winfo_screenheight()-72)
        self.assertGreaterEqual(self.root.winfo_width(), expected_w)
        self.assertGreaterEqual(self.root.winfo_height(), expected_h)
        self.assertLessEqual(self.root.winfo_x()+self.root.winfo_width(), self.root.winfo_screenwidth())
        self.assertLessEqual(self.root.winfo_y()+self.root.winfo_height(), self.root.winfo_screenheight())
        errors.assert_not_called()


if __name__ == '__main__':
    unittest.main()
