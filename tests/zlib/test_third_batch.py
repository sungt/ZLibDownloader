"""第三批：并发额度、队列状态、迁移恢复、分页及真实 Tk 交互。只使用临时数据。"""
import csv
import json
import logging
import os
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.zlib.test_queue import ManagerTestCase, BOOK, wait_for
from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib import test_buttons as button_fixture
from tests.zlib.fake_http import FakeSession, json_response
from zlib_dl import config
from zlib_dl.cache import CoverCache, SearchCache
from zlib_dl.client import ZLibraryClient
from zlib_dl.context import AppContext
from zlib_dl.data_tools import create_backup, inspect_backup, diagnostic_summary, export_rows, parse_book_links, public_book
from zlib_dl.db import DatabaseManager, SCHEMA_VERSION
from zlib_dl.errors import DownloadCancelledError
from zlib_dl.instance import InstanceLock
from zlib_dl.logs import log, QueueLogHandler
from zlib_dl.models import AccountStatus, Book, BookFormat, DownloadTask, SearchPage, Settings, TaskStatus
from zlib_dl.network import NetworkState
from zlib_dl.services.download import DownloadQueue
from zlib_dl.services.newbooks import NewBookService
from zlib_dl.services.search import SearchService
from zlib_dl.storage import AppPaths


class ThirdQueueTest(ManagerTestCase):
    def test_pause_all_before_worker_event_creation_blocks_request(self):
        task, _ = self.manager.add_book(BOOK)
        self.manager.queue.claim_waiting(threading.Event())
        self.manager.pause_all()
        with mock.patch.object(self.accounts, 'reserve_available_account') as reserve:
            self.manager._run_task(task)
        reserve.assert_not_called()
        self.assertEqual((task.status, task.pause_reason), ('paused', 'global'))

    def test_error_response_after_manual_pause_keeps_manual_pause(self):
        from zlib_dl.errors import NetworkError
        task, _ = self.manager.add_book(BOOK)
        self.manager.pause(task.id)
        self.manager._handle_task_error(task, self.account_a, NetworkError('late timeout'))
        self.assertEqual((task.status, task.pause_reason), ('paused', 'manual'))

    def test_worker_can_restart_and_can_grow_after_shrink(self):
        self.manager.start()
        self.manager.stop(timeout=2)
        self.manager.start()
        self.assertTrue(wait_for(lambda: self.manager.running_workers() == 1, timeout=2))
        self.settings.max_concurrent = 3
        self.manager.apply_settings()
        self.assertTrue(wait_for(lambda: self.manager.running_workers() == 3, timeout=2))
        self.settings.max_concurrent = 1
        self.manager.apply_settings()
        self.assertTrue(wait_for(lambda: self.manager.running_workers() == 1, timeout=2))
        self.settings.max_concurrent = 3
        self.manager.apply_settings()
        self.assertTrue(wait_for(lambda: self.manager.running_workers() == 3, timeout=2))
        task, _ = self.manager.add_book(BOOK, download_mode='selected')
        self._wait_status(task.id, TaskStatus.COMPLETED.value)

    def test_planned_task_never_starts_until_explicitly_resumed(self):
        task, _ = self.manager.add_book(BOOK, planned=True)
        self.manager.start()
        time.sleep(.15)
        self.assertEqual(task.status, TaskStatus.PLANNED.value)
        self.assertFalse(any(c.url.startswith('https://cdn.example/') for s in self.backend.sessions.values() for c in s.calls))
        self.manager.resume(task.id)
        self._wait_status(task.id, TaskStatus.COMPLETED.value)

    def test_manual_pause_is_not_woken_by_conditions_or_automatic_start(self):
        task, _ = self.manager.add_book(BOOK)
        self.manager.pause(task.id)
        self.manager.wake_conditions()
        self.manager.resume_all(automatic=True)
        self.assertEqual(task.status, TaskStatus.PAUSED.value)
        self.assertEqual(task.pause_reason, 'manual')

    def test_shutdown_pause_and_planned_are_distinct_on_restore(self):
        self.manager.queue.load([{'id': 'active', 'status': 'downloading'}, {'id': 'manual', 'status': 'paused', 'pause_reason': 'manual'},
                                 {'id': 'plan', 'status': 'planned'}])
        self.manager.resume_all(automatic=True)
        self.assertEqual(self.manager.queue.get('active').status, 'waiting')
        self.assertEqual(self.manager.queue.get('manual').status, 'paused')
        self.assertEqual(self.manager.queue.get('plan').status, 'planned')

    def test_priority_moves_only_unstarted_tasks_and_claims_in_order(self):
        for i in range(4):
            self.manager.queue.add(DownloadTask(id=str(i), book_id=str(i), has_started=i == 1))
        self.manager.reorder(['2', '1'], 'top')
        movable = [t.id for t in sorted(self.manager.queue.all(), key=lambda t: t.priority) if not t.has_started]
        self.assertEqual(movable, ['2', '0', '3'])
        self.assertEqual(self.manager.queue.get('1').priority, 2)
        self.manager.queue.update('1', status='paused')
        self.assertEqual(self.manager.queue.claim_waiting(threading.Event()).id, '2')

    def test_last_quota_is_reserved_for_one_inflight_task(self):
        self.accounts.set_enabled(self.account_b.record.id, False)
        self.account_a.record.downloads_remaining = 1
        entered, release = threading.Event(), threading.Event()
        calls = []
        def block(account_id, kwargs, _):
            calls.append(account_id)
            entered.set()
            release.wait(3)
        self.backend.on_cdn_request = block
        self.settings.max_concurrent = 3
        first, _ = self.manager.add_book(BOOK, download_mode='selected')
        second, _ = self.manager.add_book(replace(BOOK, id='5719913'), download_mode='selected')
        self.manager.start()
        self.assertTrue(entered.wait(2))
        # 三个 worker 同时认领两个任务，谁先预约到唯一名额由线程调度决定；
        # 要验证的是“恰好一个在下载、另一个等待账户”，而不是哪一个先。
        def split():
            states = {self.manager.queue.get(t.id).status for t in (first, second)}
            return states == {TaskStatus.DOWNLOADING.value, TaskStatus.WAITING_ACCOUNT.value}
        try:
            self.assertTrue(wait_for(split, 3), [self.manager.queue.get(t.id).status for t in (first, second)])
            self.assertEqual(len(calls), 1)
            running = next(t for t in (first, second)
                           if self.manager.queue.get(t.id).status == TaskStatus.DOWNLOADING.value)
        finally:
            release.set()
        self._wait_status(running.id, TaskStatus.COMPLETED.value)
        self.assertFalse(self.accounts._reservations)
        self.manager._last_condition_check = 0
        self.manager.wake_conditions()
        time.sleep(.1)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.account_a.record.downloads_remaining, 0)

    def test_reservation_releases_on_failure(self):
        self.accounts.set_enabled(self.account_b.record.id, False)
        client = self.accounts.client_for(self.account_a)
        task, _ = self.manager.add_book(BOOK, download_mode='selected')
        with mock.patch.object(client, 'download', side_effect=ValueError('unexpected')):
            with self.assertRaises(ValueError):
                self.manager._run_task(task)
        self.assertFalse(self.accounts._reservations)

    def test_immediate_resume_wins_over_old_pause_exception(self):
        client = self.accounts.client_for(self.account_a)
        task, _ = self.manager.add_book(BOOK, download_mode='selected')
        def pause_resume(*args, **kwargs):
            self.manager.pause(task.id)
            self.manager.resume(task.id)
            raise DownloadCancelledError('previous request observed pause')
        with mock.patch.object(client, 'download', side_effect=pause_resume):
            self.manager._run_task(task)
        self.assertEqual(task.status, TaskStatus.WAITING.value)

    def test_unknown_total_has_no_misleading_eta(self):
        self.manager.queue.add(DownloadTask(id='a', status='downloading', total=1000, downloaded=400, speed=100))
        self.manager.queue.add(DownloadTask(id='b', status='planned', total=0))
        summary = self.manager.progress_summary()
        self.assertEqual((summary['remaining'], summary['unknown'], summary['speed']), (600, 1, 100))
        self.assertIsNone(summary['eta'])

    def test_task_logs_have_task_id_and_redact_credentials(self):
        events = queue.Queue()
        handler = QueueLogHandler(events)
        log.addHandler(handler)
        self.addCleanup(log.removeHandler, handler)
        task, _ = self.manager.add_book(BOOK, download_mode='selected')
        client = self.accounts.client_for(self.account_a)
        def fail(*args, **kwargs):
            log.warning('password=TEST_SECRET')
            raise DownloadCancelledError()
        with mock.patch.object(client, 'download', side_effect=fail):
            self.manager._run_task(task)
        messages = list(events.queue)
        self.assertTrue(any(p.get('task_id') == task.id for _, p in messages))
        self.assertFalse(any('TEST_SECRET' in p['text'] for _, p in messages))


class ThirdDataTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.ctx = AppContext(AppPaths(root=self.temp.name), settings=Settings(auto_detect_domain=False,
            refresh_quota_on_start=False, proxy='http://user:SECRET@localhost:7890'), enable_logging=False)
    def tearDown(self):
        self.ctx.close()
        self.temp.cleanup()

    def test_close_does_not_wait_on_busy_account_lock_after_stop_deadline(self):
        release = threading.Event()
        worker = threading.Thread(target=lambda: release.wait(2))
        worker.start()
        self.ctx.downloads._workers = [worker]
        with mock.patch.object(self.ctx.downloads, 'stop'), mock.patch.object(self.ctx.accounts, 'close') as close_accounts:
            before = time.monotonic()
            self.ctx.close()
            self.assertLess(time.monotonic() - before, .5)
            close_accounts.assert_not_called()
            release.set()
            self.ctx._late_cleanup.join(2)
            close_accounts.assert_called_once()

    def test_close_does_not_wait_for_anonymous_search_session_lock(self):
        client = ZLibraryClient(session=FakeSession())
        self.ctx.search._anonymous = client
        client._io_lock.acquire()
        try:
            before = time.monotonic()
            self.ctx.close()
            self.assertLess(time.monotonic() - before, .6)
        finally:
            client._io_lock.release()
            self.ctx._late_cleanup.join(2)

    def test_backup_is_credential_free_and_restore_preserves_session_files(self):
        session_path = Path(self.ctx.paths.sessions_dir) / 'keep.json'
        session_path.write_text('sentinel-private-session', encoding='utf-8')
        self.ctx.downloads.queue.add(DownloadTask(id='a', status='waiting', title='书', download_url='https://cdn.invalid/?token=SECRET'))
        self.ctx.settings.saved_searches = [{'name': '作者', 'query': '示例作者'}]
        self.ctx.db.record_download(book_id='1', book_hash='a', extension='epub', title='书', author='作者')
        backup = os.path.join(self.temp.name, 'backup.zip')
        create_backup(self.ctx, backup)
        with zipfile.ZipFile(backup) as z:
            self.assertEqual(set(z.namelist()), {'manifest.json', 'settings.json', 'zlibrary.db'})
            self.assertNotIn(b'SECRET', b''.join(z.read(n) for n in z.namelist()))
        preview = inspect_backup(backup)
        self.ctx.db.record_download(book_id='2', book_hash='b', extension='pdf', title='new', author='author')
        rollback = self.ctx.restore_data(preview)
        self.assertTrue(os.path.isfile(rollback))
        self.assertEqual(self.ctx.db.count_downloads(), 1)
        self.assertEqual(self.ctx.downloads.queue.get('a').status, 'paused')
        self.assertEqual(self.ctx.downloads.queue.get('a').pause_reason, 'manual')
        self.assertEqual(self.ctx.settings.saved_searches[0]['query'], '示例作者')
        self.assertEqual(session_path.read_text(encoding='utf-8'), 'sentinel-private-session')

    def test_restore_failure_rolls_back_previous_data(self):
        self.ctx.db.record_download(book_id='1', book_hash='a', extension='epub', title='old', author='author')
        backup = os.path.join(self.temp.name, 'backup.zip')
        create_backup(self.ctx, backup)
        preview = inspect_backup(backup)
        self.ctx.db.record_download(book_id='2', book_hash='b', extension='pdf', title='new', author='author')
        preview['database'] = b'not a database'
        with self.assertRaises(sqlite3.DatabaseError):
            self.ctx.restore_data(preview)
        self.assertEqual(self.ctx.db.count_downloads(), 2)

    def test_backup_rejects_extra_files_duplicates_and_future_schema(self):
        path = os.path.join(self.temp.name, 'backup.zip')
        create_backup(self.ctx, path)
        with zipfile.ZipFile(path) as z:
            entries = {n: z.read(n) for n in z.namelist()}
        for case in ('../session.json', 'future'):
            bad = os.path.join(self.temp.name, case.replace('/', '_') + '.zip')
            with zipfile.ZipFile(bad, 'w') as z:
                for name, data in entries.items():
                    if case == 'future' and name == 'manifest.json':
                        value = json.loads(data)
                        value['schema_version'] = SCHEMA_VERSION + 1
                        data = json.dumps(value)
                    z.writestr(name, data)
                if case != 'future':
                    z.writestr(case, 'private')
            with self.assertRaises(ValueError):
                inspect_backup(bad)

    def test_future_database_cannot_be_downgraded(self):
        path = os.path.join(self.temp.name, 'future.db')
        conn = sqlite3.connect(path)
        conn.execute('CREATE TABLE meta (key TEXT PRIMARY KEY,value TEXT)')
        conn.execute("INSERT INTO meta VALUES('schema_version',?)", (str(SCHEMA_VERSION + 1),))
        conn.commit()
        conn.close()
        with self.assertRaises(ValueError):
            DatabaseManager(path)
        conn = sqlite3.connect(path)
        self.assertEqual(conn.execute("SELECT value FROM meta").fetchone()[0], str(SCHEMA_VERSION + 1))
        conn.close()

    def test_history_count_and_paging_exceed_1000(self):
        for i in range(1005):
            self.ctx.db.record_download(book_id=str(i), book_hash='a', extension='epub' if i % 2 else 'pdf',
                title='书' + str(i), author='作者', task_id='task-' + str(i))
        self.assertEqual(self.ctx.db.history_count(), 1005)
        self.assertEqual(len(self.ctx.db.history(limit=100, offset=1000)), 5)
        self.assertEqual(self.ctx.db.history_count(extension='epub'), 502)
        with self.assertRaises(ValueError):
            self.ctx.db.history_count(date_from='2026-99-99')

    def test_library_metadata_filter_and_history_are_independent(self):
        self.ctx.db.record_download(book_id='1', book_hash='a', extension='epub', title='书', author='作者')
        records, count = self.ctx.db.library()
        self.ctx.db.update_library(records[0]['id'], tags='经典,文学', read_state='在读', favorite=True)
        records, count = self.ctx.db.library(query='文学', favorite=True, read_state='在读')
        self.assertEqual(count, 1)
        self.assertEqual(records[0]['tags'], '经典,文学')
        self.ctx.db.delete_history(self.ctx.db.history()[0].id)
        self.assertEqual(self.ctx.db.library()[1], 1)

    def test_diagnostics_exclude_accounts_paths_titles_and_proxy_auth(self):
        self.ctx.downloads.queue.add(DownloadTask(id='task1', title='PRIVATE_TITLE', file_path='C:\\private\\book.epub',
            account_name='private@example.invalid', error='password=SECRET'))
        text = json.dumps(diagnostic_summary(self.ctx), ensure_ascii=False)
        for value in ('PRIVATE_TITLE', 'C:\\private', 'private@example.invalid', 'SECRET', 'user:'):
            self.assertNotIn(value, text)

    def test_csv_formula_escaping_and_book_export_allowlist(self):
        path = os.path.join(self.temp.name, 'book.csv')
        book = Book(id='1', title='=1+2', author='+CMD', download_url='PRIVATE_DOWNLOAD_URL')
        export_rows(path, [public_book(book)])
        with open(path, encoding='utf-8-sig', newline='') as f:
            row = next(csv.DictReader(f))
        self.assertEqual(row['title'], "'=1+2")
        self.assertEqual(row['author'], "'+CMD")
        self.assertNotIn('download_url', row)

    def test_link_import_is_local_bounded_and_rejects_invalid_hosts(self):
        books, bad = parse_book_links('https://zh.1lib.sk/book/12/abcd/name\nhttps://zh.1lib.sk/book/12/abcd/name\nhttps://evil.invalid/book/1/aa\nhttps://zh.1lib.sk/book/1/aa?token=KEY')
        self.assertEqual(len(books), 1)
        self.assertEqual(len(bad), 2)
        with self.assertRaises(ValueError):
            parse_book_links('\n'.join('https://zh.1lib.sk/book/%d/aa' % i for i in range(201)))


class ThirdSearchCacheTest(unittest.TestCase):
    def test_combination_language_filters_use_server_and_offline_cache(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as temp:
            cache = SearchCache(os.path.join(temp, 'cache.db'))
            self.addCleanup(cache.close)
            client = mock.Mock()
            client.search.return_value = SearchPage(books=[Book(id='1', language='English'), Book(id='2', language='Japanese')], total_items=50, total_pages=2)
            search = SearchService(anonymous_client=client)
            service = NewBookService(cache=cache, settings_provider=Settings, search_service=search)
            page = service.fetch_today(languages=['en', 'ja', 'en'])
            self.assertEqual(client.search.call_args.kwargs['languages'], ['english', 'japanese'])
            self.assertEqual(len(page.books), 2)
            self.assertTrue(service.fetch_today(languages=['en', 'ja'], offline=True).from_cache)
            self.assertEqual(client.search.call_count, 1)
            with self.assertRaises(ValueError):
                service.fetch_today(languages=['fr'], offline=True)
            with self.assertRaises(ValueError):
                service.fetch_today(languages=[])
            cache.close()

    def test_missing_sort_values_stay_last_in_both_directions(self):
        books = [Book(id='1', title='B', filesize=20, extension='epub'), Book(id='2', title='A', filesize=10, extension='epub'), Book(id='3')]
        for reverse in (False, True):
            self.assertEqual(SearchService.sort_books(books, 'size', reverse=reverse)[-1].id, '3')
        self.assertEqual([b.id for b in SearchService.sort_books(books, 'extension', secondary='size')], ['2', '1', '3'])

    def test_cover_cache_capacity_age_and_cooldown_are_bounded(self):
        with tempfile.TemporaryDirectory() as temp:
            cache = CoverCache(temp)
            cache.max_bytes = 7
            for i in range(3):
                path = Path(temp, '%d.jpg' % i)
                path.write_bytes(b'abcd')
                os.utime(path, (time.time() - 10 + i, time.time() - 10 + i))
            cache._failed = {str(i): time.time() for i in range(700)}
            self.assertLessEqual(cache.trim(), 7)
            self.assertEqual(os.listdir(temp), ['2.jpg'])
            self.assertLessEqual(len(cache._failed), 512)
            os.utime(Path(temp, '2.jpg'), (1, 1))
            cache.trim()
            self.assertFalse(os.listdir(temp))

    def test_shared_client_serializes_public_requests(self):
        session = FakeSession()
        entered, release, second = threading.Event(), threading.Event(), threading.Event()
        count = []
        def response(url, kwargs, calls):
            count.append(1)
            if len(count) == 1:
                entered.set()
                release.wait(2)
            else:
                second.set()
            return json_response({'success': 1, 'books': []})
        session.add('POST', '/eapi/book/search', response)
        client = ZLibraryClient(session=session)
        a = threading.Thread(target=lambda: client.search('one'))
        b = threading.Thread(target=lambda: client.search('two'))
        a.start()
        self.assertTrue(entered.wait(1))
        b.start()
        try:
            self.assertFalse(second.wait(.15))
        finally:
            release.set()
            a.join(2)
            b.join(2)
            client.close()
        self.assertTrue(second.is_set())

    def test_latest_download_failure_is_not_masked_by_earlier_api_success(self):
        network = NetworkState()
        network.record('https://article.sk/', status=200)
        network.record('https://cdn.invalid/', error=TimeoutError(), kind='download')
        self.assertFalse(network.snapshot()['ok'])

    @unittest.skipUnless(os.name == 'nt', 'Windows 命名互斥体')
    def test_instance_lock_is_scoped_to_data_directory_across_processes(self):
        with tempfile.TemporaryDirectory() as temp:
            lock = InstanceLock(temp)
            self.assertTrue(lock.acquire())
            try:
                code = 'from zlib_dl.instance import InstanceLock; import sys; lock=InstanceLock(sys.argv[1]); print(lock.acquire()); lock.close()'
                same = subprocess.run([sys.executable, '-c', code, temp], capture_output=True, text=True, timeout=5)
                self.assertEqual(same.stdout.strip(), 'False')
                self.assertTrue(os.path.isfile(lock.signal))
                other = subprocess.run([sys.executable, '-c', code, os.path.join(temp, 'other')], capture_output=True, text=True, timeout=5)
                self.assertEqual(other.stdout.strip(), 'True')
                root = mock.Mock()
                lock.poll_activation(root)
                root.deiconify.assert_called_once()
            finally:
                lock.close()


@unittest.skipUnless(gui_fixture.HAVE_TK, '需要 Tk')
class ThirdGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    prepare_mocks = button_fixture.ButtonAuditTest.prepare_mocks

    def test_focus_checkbox_range_and_context_keep_independent(self):
        self.prepare_mocks()
        self.ctx.settings.selection_click_mode = 'checkbox'
        books = [Book(id=str(i), hash='a', title='书' + str(i)) for i in range(4)]
        self.app._show_search_results(SearchPage(books=books))
        self.app.show_page('search')
        self.root.deiconify()
        self._pump(.1)
        tree = self.app.search_table.tree
        x,y,w,h = tree.bbox('s-0-a', 'title')
        tree.event_generate('<Button-1>', x=x+10, y=y+h//2)
        self._pump(.03)
        self.assertEqual(tree.focus(), 's-0-a')
        self.assertFalse(tree.selection())
        self.app.search_checks.space()
        self.app.search_checks.move(1, SimpleNamespace(state=1))
        self.app.search_checks.move(1, SimpleNamespace(state=1))
        self.assertEqual(set(tree.selection()), {'s-0-a', 's-1-a', 's-2-a'})
        self.app.search_checks.clear()
        self.assertFalse(tree.selection())
        self.assertEqual(tree.set('s-0-a', 'checked'), '☐')

    def test_basket_survives_page_change_deduplicates_and_exports_version(self):
        self.prepare_mocks()
        book = Book(id='1', hash='a', title='书', extension='pdf')
        self.app._show_search_results(SearchPage(books=[book]))
        self.app.stage_books([book, book])
        self.app._show_search_results(SearchPage(books=[replace(book, id='2')], page=2))
        self.assertEqual(len(self.app._book_basket), 1)
        self.assertEqual(next(iter(self.app._book_basket.values())).extension, 'pdf')
        self.assertFalse(self.app.search_table.selected())

    def test_search_retry_keeps_failed_page(self):
        self.prepare_mocks()
        self.app.search_var.set('书')
        # 直接执行后台函数时必须拦截搜索服务，否则会真的访问网站
        with mock.patch.object(self.app, 'run_async') as run, \
                mock.patch.object(self.ctx.search, 'search', return_value=SearchPage(page=3)):
            self.app.do_search(3)
            run.call_args.kwargs['on_error'](RuntimeError('fail'))
            self.app.search_retry_button.invoke()
            self.assertEqual(self.app._last_search_requested_page, 3)
            run.call_args.args[0]()
            self.assertIn('正在请求第 3 页', self.app.search_status_var.get())

    def test_newbooks_failed_request_keeps_existing_paging_and_filters(self):
        self.prepare_mocks()
        self.app._show_newbooks(SearchPage(books=[Book(id='1', hash='a')], page=2, total_pages=3))
        self._pump(.2)
        with mock.patch.object(self.app, 'run_async') as run:
            self.app.refresh_newbooks(force=False, page=3)
            run.call_args.kwargs['on_error'](RuntimeError('fail'))
        self.assertNotIn('disabled', self.app.newbooks_prev.state())
        self.assertNotIn('disabled', self.app.newbooks_next.state())
        self.assertTrue(self.app.newbooks_table.exists('n-1-a'))

    def test_details_formats_fail_safely_and_selected_version_is_explicit(self):
        self.prepare_mocks()
        client = mock.Mock()
        client.book.side_effect = RuntimeError('offline')
        client.formats.return_value = [BookFormat(id='2', hash='b', extension='pdf', filesize=123)]
        with mock.patch.object(self.ctx.search, 'client_for', return_value=client):
            self.app.show_book_detail_dialog(Book(id='1', hash='a', title='full title', extension='epub'))
            self._pump(.2)
            state = self.app._detail_dialog
            self.assertIn('已保留', state['status'].get())
            state['load_formats']()
            self._pump(.2)
            state['combo'].current(1)
            self.assertEqual((state['current']().id, state['current']().title), ('2', 'full title'))
        state['dialog'].destroy()

    def test_dirty_settings_validate_retain_input_and_cancel_navigation(self):
        self.prepare_mocks()
        self.app.show_page('settings')
        self.root.deiconify()
        self._pump(.1)
        self.app.setting_timeout.set('invalid')
        self.assertTrue(self.app._settings_dirty)
        self.app.save_settings()
        self.assertEqual(self.app.setting_timeout.get(), 'invalid')
        self.assertIn('尚未保存', self.app.settings_save_hint.get())
        with mock.patch('tkinter.messagebox.askyesnocancel', return_value=None):
            self.app.show_page('search')
        self.assertEqual(self.app.current_page, 'settings')

    def test_hidden_queue_completion_still_refreshes_home_and_library(self):
        self.prepare_mocks()
        self.app.queue_status_filter.set(TaskStatus.FAILED.label)
        task = DownloadTask(id='completed', title='书', status='completed')
        self.ctx.downloads.queue.add(task)
        with mock.patch.object(self.app, '_refresh_home_cards') as cards, mock.patch.object(self.app, '_notify_download_complete'):
            self.app._evt_task('task_updated', {'task': task.to_dict()})
        cards.assert_called_once()
        self.assertFalse(self.app.queue_table.exists('task-completed'))

    def test_import_dialog_validates_and_queues_only_checked_links(self):
        self.prepare_mocks()
        self.app.import_book_links()
        state = self.app._import_dialog
        state['text'].insert('1.0', 'https://zh.1lib.sk/book/1/aa\nhttps://zh.1lib.sk/book/2/bb')
        state['preview']()
        state['table'].tree.selection_set('0')
        state['enqueue'](True)
        tasks = self.ctx.downloads.queue.all()
        self.assertEqual(len(tasks), 1)
        self.assertEqual((tasks[0].book_id, tasks[0].status), ('1', 'planned'))
        state['dialog'].destroy()
