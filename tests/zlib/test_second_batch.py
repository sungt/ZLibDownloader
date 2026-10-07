"""第二批回归：安全续传、加密迁移、成品记录修复和批量反馈。"""
import json
import logging
import os
import tempfile
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest import mock

from tests.zlib.book_fixtures import EPUB_BYTES
from tests.zlib.fake_http import FakeSession, FakeResponse
from tests.zlib.test_queue import ManagerTestCase, BOOK
from zlib_dl.client import ZLibraryClient
from zlib_dl.models import Book, DownloadTask, TaskStatus
from zlib_dl.network import NetworkState
from zlib_dl.resume import ResumeState, response_validator, content_range
from zlib_dl.secrets import redact, SessionProtectionError
from zlib_dl.session import SessionStore, SessionRecord
from zlib_dl.storage import atomic_write_json


class ResumeIdentityTest(unittest.TestCase):
    def test_only_strong_validators_are_accepted(self):
        self.assertFalse(any(response_validator({'ETag': 'W/"weak"'})))
        self.assertFalse(any(response_validator({'ETag': 'unquoted'})))
        self.assertFalse(any(response_validator({'Last-Modified': 'Wed, 07 Oct 2026 01:00:00 GMT'})))
        self.assertIsNotNone(response_validator({'ETag': '"strong"'}))
        self.assertIsNotNone(response_validator({'Last-Modified': 'Wed, 07 Oct 2026 01:00:00 GMT',
                                                'Date': 'Wed, 07 Oct 2026 01:02:00 GMT'}))

    def test_identity_and_url_changes_invalidate_partial(self):
        with tempfile.TemporaryDirectory() as temp:
            path = os.path.join(temp, 'task.part')
            state = ResumeState(path, 'https://cdn.example/a?secret=one', len(EPUB_BYTES))
            state.save({'ETag': '"one"'}, len(EPUB_BYTES))
            self.assertIsNotNone(state.load(4))
            self.assertIsNone(ResumeState(path, 'https://cdn.example/b', len(EPUB_BYTES)).load(4))
            self.assertIsNone(ResumeState(path, 'https://cdn.example/a?secret=one', 1).load(4))
            with open(path + '.json', encoding='utf-8') as f:
                self.assertNotIn('secret=one', f.read())

    def test_range_parser_rejects_inconsistent_intervals(self):
        for value in ['bytes 1-2/*', 'bytes 2-1/5', 'bytes 0-5/5', 'bytes 0-1/-1']:
            self.assertIsNone(content_range(value))
        self.assertEqual(content_range('bytes 2-4/5'), (2, 4, 5))

    def test_unverified_partial_is_not_appended(self):
        with tempfile.TemporaryDirectory() as temp:
            session = FakeSession()
            session.add('GET', 'https://cdn.example/', FakeResponse(200, EPUB_BYTES,
                {'Content-Length': str(len(EPUB_BYTES)), 'ETag': '"new"'}))
            client = ZLibraryClient(session=session, download_retries=0)
            book = Book(id='2', hash='aa', title='resume', extension='epub')
            path = client.partial_path(temp, 'resume.epub', book=book, transfer_id='test', url='https://cdn.example/a.epub')
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, 'wb') as f:
                f.write(b'old unrelated data')
            from zlib_dl.models import FileLink
            with mock.patch.object(client, 'resolve_file_link', return_value=FileLink(
                    url='https://cdn.example/a.epub', filename='resume.epub', extension='epub', size=len(EPUB_BYTES))):
                result = client.download(book, temp, max_retries=0, transfer_id='test')
            with open(result.path, 'rb') as f:
                self.assertEqual(f.read(), EPUB_BYTES)
            self.assertNotIn('Range', session.calls[-1].headers)


class SessionProtectionTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = SessionStore(self.temp.name)
        self.record = SessionRecord(cookies={'remix_userid': 'TEST_ID', 'remix_userkey': 'TEST_SECRET'},
                                    email='test@example.invalid')

    def tearDown(self):
        self.temp.cleanup()

    def test_windows_roundtrip_contains_no_plain_credentials(self):
        path = self.store.save('a', self.record)
        with open(path, encoding='utf-8') as f:
            text = f.read()
        self.assertNotIn('TEST_SECRET', text)
        self.assertNotIn('test@example.invalid', text)
        self.assertEqual(self.store.load('a').cookies, self.record.cookies)

    def test_legacy_migration_is_atomic_and_has_no_plain_backup(self):
        atomic_write_json(self.store.path('a'), self.record.to_dict())
        self.assertEqual(self.store.load('a').cookies, self.record.cookies)
        with open(self.store.path('a'), encoding='utf-8') as f:
            self.assertNotIn('TEST_SECRET', f.read())
        self.assertEqual(os.listdir(self.store.dir), ['a.json'])

    def test_encryption_failure_keeps_old_file_and_does_not_fall_back(self):
        atomic_write_json(self.store.path('a'), self.record.to_dict())
        with mock.patch('zlib_dl.session.protect', side_effect=SessionProtectionError('模拟保护不可用')):
            self.assertIsNone(self.store.load('a'))
        with open(self.store.path('a'), encoding='utf-8') as f:
            self.assertEqual(json.load(f)['cookies'], self.record.cookies)
        self.assertIn('a', self.store.errors)

    def test_cannot_decrypt_preserves_ciphertext(self):
        path = self.store.save('a', self.record)
        with open(path, 'rb') as f:
            original = f.read()
        with mock.patch('zlib_dl.session.unprotect', side_effect=SessionProtectionError('另一用户')):
            self.assertIsNone(self.store.load('a'))
        with open(path, 'rb') as f:
            self.assertEqual(f.read(), original)

    def test_log_redaction_masks_cookies_passwords_and_proxy_auth(self):
        sample = 'https://user:secret@host.invalid/ password=PASS\nCookie: remix_userid=ID; remix_userkey=KEY\nAuthorization: Bearer TOKEN'
        result = redact(sample)
        for secret in ['secret', 'PASS', 'ID', 'KEY', 'TOKEN']:
            self.assertNotIn(secret, result)


class RecordRepairTest(ManagerTestCase):
    def test_history_failure_retains_file_then_repairs_without_second_download(self):
        with mock.patch.object(self.db, 'record_download', side_effect=OSError('模拟数据库不可写')):
            task, _ = self.manager.add_book(BOOK, download_mode='selected')
            self.manager.start()
            pending = self._wait_status(task.id, TaskStatus.RECORD_PENDING.value)
        self.assertTrue(os.path.isfile(pending.file_path))
        self.assertEqual(self.db.history_count(), 0)
        before = self.accounts.get(pending.account_id).record.downloads_today
        self.assertEqual(self.manager.repair_records()['repaired'], 1)
        self.assertEqual(self.manager.repair_records()['repaired'], 0)
        self.assertEqual(self.db.history_count(), 1)
        self.assertEqual(self.accounts.get(pending.account_id).record.downloads_today, before)
        calls = self.backend.sessions[pending.account_id].calls
        self.assertEqual(sum(c.url.startswith('https://cdn.example/') for c in calls), 1)

    def test_repair_must_not_mark_missing_file_completed(self):
        task = DownloadTask(id='pending', status=TaskStatus.RECORD_PENDING.value,
                            file_path=os.path.join(self.tmp, 'missing.epub'), downloaded=len(EPUB_BYTES))
        self.manager.queue.add(task)
        result = self.manager.repair_records()
        self.assertEqual(len(result['failures']), 1)
        self.assertEqual(task.status, TaskStatus.RECORD_PENDING.value)
        self.assertEqual(self.db.history_count(), 0)

    def test_record_and_history_transaction_rolls_back_on_insert_failure(self):
        self.db._conn.execute("CREATE TRIGGER reject_history BEFORE INSERT ON history BEGIN SELECT RAISE(ABORT, '测试'); END")
        self.db._conn.commit()
        with self.assertRaises(Exception):
            self.db.record_download(book_id='1', book_hash='a', extension='epub', title='title', author='author')
        self.assertIsNone(self.db.find_download('1', 'a', 'epub'))

    def test_undo_batch_keeps_started_tasks(self):
        for index, started in enumerate([False, True]):
            self.manager.queue.add(DownloadTask(id=str(index), book_id=str(index), batch_id='batch', has_started=started))
        self.assertEqual(self.manager.undo_batch('batch'), ['0'])
        self.assertEqual(self.manager.queue.get('1').status, TaskStatus.WAITING.value)

    def test_strict_epub_skips_when_no_epub_version(self):
        account = self.accounts.select_available_account()
        client = self.accounts.client_for(account)
        with mock.patch.object(self.accounts, 'select_available_account', return_value=account), \
             mock.patch.object(client, 'choose_format', return_value=replace(BOOK, extension='pdf')), \
             mock.patch.object(client, 'download') as download:
            task, _ = self.manager.add_book(replace(BOOK, extension='pdf'), download_mode='epub_only')
            self.manager._run_task(task)
            self.assertEqual(task.status, TaskStatus.SKIPPED.value)
            download.assert_not_called()


class NetworkTruthTest(unittest.TestCase):
    def test_never_reports_success_before_request(self):
        state = NetworkState()
        self.assertIsNone(state.snapshot()['ok'])
        state.record('https://article.sk/eapi/search', status=200)
        self.assertTrue(state.snapshot()['ok'])
        state.record('https://article.sk/eapi/search', error=TimeoutError('timeout'))
        self.assertFalse(state.snapshot()['ok'])

    def test_http_restriction_is_different_from_network_failure(self):
        state = NetworkState()
        state.record('https://article.sk/eapi/search', status=429)
        self.assertIn('受限', state.snapshot()['text'])
