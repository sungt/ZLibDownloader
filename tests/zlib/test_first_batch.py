"""第一批审查项回归：异常文件、乱序响应、并发去重和实际可见列。"""
import io
import os
import struct
from pathlib import Path
import tempfile
import threading
import unittest
import zipfile
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from tests.zlib.book_fixtures import EPUB_BYTES, epub_bytes
from tests.zlib.fake_http import FakeResponse, FakeSession
from tests.zlib import test_gui_smoke as gui
from tests.zlib import test_buttons as buttons
from tests.zlib import test_queue as queue_fixture
from zlib_dl import config
from zlib_dl.client import ZLibraryClient
from zlib_dl.errors import DownloadContentError
from zlib_dl.models import Book, SearchPage, TaskStatus
from zlib_dl.services.search import SearchService
from zlib_dl.gui.widgets import DataTable, book_download_status, BOOK_COLUMNS


class ContentAndIsolationTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.tmp = self.directory.name

    def tearDown(self):
        self.directory.cleanup()

    def download(self, content, filename="book.epub", content_type="application/octet-stream"):
        session = FakeSession()
        response = FakeResponse(200, content, {"Content-Length": str(len(content)), "Content-Type": content_type})
        session.add("GET", "https://cdn.example/file", response)
        client = ZLibraryClient(domain="https://zlib.bz", session=session, download_retries=0)
        return client.download("https://cdn.example/file", self.tmp, filename=filename, expected_size=len(content))

    def test_html_with_matching_size_is_rejected_without_touching_existing_book(self):
        existing = Path(self.tmp) / "book.epub"
        existing.write_bytes(EPUB_BYTES)
        for content_type in ("text/html", "application/epub+zip", "application/octet-stream"):
            with self.subTest(content_type=content_type), self.assertRaises(DownloadContentError):
                self.download(b'<!DOCTYPE html><html><form>login</form></html>', content_type=content_type)
        self.assertEqual(existing.read_bytes(), EPUB_BYTES)
        self.assertEqual(list(Path(self.tmp).glob("*.epub")), [existing])
        self.assertFalse(list((Path(self.tmp) / ".zlib-parts").glob("*.part")))

    def test_epub_requires_real_container_and_package(self):
        cases = [b"not a zip", EPUB_BYTES[:150]]
        for files in ({"mimetype": "text/plain"},
                      {"mimetype": "application/epub+zip", "META-INF/container.xml": "<container/>"},
                      {"mimetype": "application/epub+zip", "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile full-path="missing.opf" media-type="application/oebps-package+xml"/></rootfiles></container>'}):
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as archive:
                for path, content in files.items():
                    archive.writestr(path, content)
            cases.append(data.getvalue())
        for content in cases:
            with self.subTest(size=len(content)), self.assertRaises(DownloadContentError):
                self.download(content)
        self.assertFalse(list(Path(self.tmp).glob("*.epub")))
        self.assertEqual(Path(self.download(EPUB_BYTES).path).read_bytes(), EPUB_BYTES)

    def test_short_html_is_content_error_without_download_retries(self):
        session = FakeSession()
        session.add("GET", "https://cdn.example/short", FakeResponse(200, b"<html>login</html>"))
        client = ZLibraryClient(domain="https://zlib.bz", session=session, download_retries=3)
        with self.assertRaises(DownloadContentError):
            client.download("https://cdn.example/short", self.tmp, filename="book.epub", expected_size=999999)
        self.assertEqual(len(session.calls), 1)

    def test_pdf_header_validation_and_generic_html_rejection(self):
        content = b"%PDF-1.7\ncontrolled test\n%%EOF\n"
        self.assertEqual(Path(self.download(content, "test.pdf").path).read_bytes(), content)
        for filename, content in (("bad.pdf", b"not a PDF"), ("bad.pdf", b"%PDF-broken"),
                                  ("bad.txt", b"<html><body>error</body></html>")):
            with self.subTest(filename=filename), self.assertRaises(DownloadContentError):
                self.download(content, filename)

    def test_corrupt_chapter_is_rejected_even_when_metadata_and_size_are_valid(self):
        damaged = bytearray(EPUB_BYTES)
        with zipfile.ZipFile(io.BytesIO(EPUB_BYTES)) as archive:
            entry = archive.getinfo("EPUB/chapter.xhtml")
            data_offset = entry.header_offset + 30 + len(entry.filename.encode("utf-8")) + len(entry.extra)
        damaged[data_offset + 10] ^= 1
        with self.assertRaises(DownloadContentError):
            self.download(bytes(damaged))
        self.assertFalse((Path(self.tmp) / "book.epub").exists())

    @staticmethod
    def _short_central_directory(data):
        """模拟网站偶发的坏 EPUB：每个中央目录项少 2 字节（本地文件头完好）。"""
        eocd = data.rfind(b"PK\x05\x06")
        cd_size, cd_off = struct.unpack_from("<II", data, eocd + 12)
        out = bytearray(data[:cd_off])
        pos, count = cd_off, 0
        while pos < cd_off + cd_size:
            assert data[pos:pos + 4] == b"PK\x01\x02"
            fnlen, extralen, commlen = struct.unpack_from("<HHH", data, pos + 28)
            length = 46 + fnlen + extralen + commlen
            entry = bytearray(data[pos:pos + length])
            del entry[38:40]
            out += entry
            pos += length
            count += 1
        tail = bytearray(data[pos:])
        struct.pack_into("<I", tail, 12, cd_size - 2 * count)
        out += tail
        return bytes(out)

    def test_epub_with_short_central_directory_is_rebuilt_from_local_headers(self):
        broken = self._short_central_directory(EPUB_BYTES)
        with self.assertRaises(zipfile.BadZipFile):
            zipfile.ZipFile(io.BytesIO(broken))
        saved = Path(self.download(broken).path)
        with zipfile.ZipFile(saved) as archive:
            self.assertEqual(archive.read("mimetype"), b"application/epub+zip")
            self.assertIn("测试书", archive.read("EPUB/content.opf").decode("utf-8"))
            self.assertIn("受控下载测试", archive.read("EPUB/chapter.xhtml").decode("utf-8"))
        self.assertFalse(list(Path(self.tmp).glob("*.repaired")))

    def test_repair_does_not_mask_real_corruption(self):
        broken = bytearray(self._short_central_directory(EPUB_BYTES))
        with zipfile.ZipFile(io.BytesIO(EPUB_BYTES)) as archive:
            entry = archive.getinfo("EPUB/chapter.xhtml")
            data_offset = entry.header_offset + 30 + len(entry.filename.encode("utf-8")) + len(entry.extra)
        broken[data_offset + 10] ^= 1   # 同时破坏正文数据：重建必须因 CRC 失败而放弃
        with self.assertRaises(DownloadContentError):
            self.download(bytes(broken))
        self.assertFalse((Path(self.tmp) / "book.epub").exists())

    def test_416_does_not_complete_an_html_partial(self):
        session = FakeSession()
        client = ZLibraryClient(domain="https://zlib.bz", session=session, download_retries=0)
        content = b"<html>login</html>"
        url = "https://cdn.example/resume"
        partial = Path(client.partial_path(self.tmp, "book.epub", transfer_id="resume", url=url))
        partial.parent.mkdir()
        partial.write_bytes(content)
        from zlib_dl.resume import ResumeState
        ResumeState(str(partial), url, len(content)).save({"ETag": '"fixture-v1"'}, len(content))
        session.add("GET", url, FakeResponse(416, headers={"Content-Range": f"bytes */{len(content)}", "ETag": '"fixture-v1"'}))
        with self.assertRaises(DownloadContentError):
            client.download(url, self.tmp, filename="book.epub", expected_size=len(content), transfer_id="resume")
        self.assertFalse(partial.exists())
        self.assertFalse((Path(self.tmp) / "book.epub").exists())

    def test_same_name_concurrent_downloads_keep_three_distinct_files(self):
        original = Path(self.tmp) / "同名.epub"
        original.write_bytes(EPUB_BYTES)
        barrier = threading.Barrier(2)
        bodies = [epub_bytes("示例甲", "甲的内容"), epub_bytes("示例乙", "乙的内容")]
        parts = []

        def run(index):
            session = FakeSession()
            content = bodies[index]
            url = f"https://cdn.example/file{index}"
            session.add_json("GET", "/eapi/book/", {"success": 1, "file": {
                "downloadLink": url, "extension": "epub", "filesize": len(content), "description": "同名"}})
            def chunks():
                yield content[:80]
                barrier.wait(timeout=5)
                yield content[80:]
            session.add("GET", url, FakeResponse(200, headers={"Content-Length": str(len(content))}, chunks=chunks))
            client = ZLibraryClient(domain="https://zlib.bz", session=session, download_retries=0)
            return client.download(Book(id=str(index + 1), hash="aa", extension="epub"), self.tmp,
                                   transfer_id=f"task-{index}", on_part_ready=parts.append)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(run, (0, 1)))
        self.assertEqual(len(set(parts)), 2)
        self.assertEqual(len({item.path for item in results}), 2)
        self.assertEqual({Path(item.path).read_bytes() for item in results}, set(bodies))
        self.assertEqual(original.read_bytes(), EPUB_BYTES)
        self.assertEqual(len(list(Path(self.tmp).glob("*.epub"))), 3)
        self.assertFalse(any(Path(path).exists() for path in parts))


class QueueDeduplicationTest(unittest.TestCase):
    setUp = queue_fixture.ManagerTestCase.setUp
    tearDown = queue_fixture.ManagerTestCase.tearDown
    _wait_status = queue_fixture.ManagerTestCase._wait_status

    def test_simultaneous_additions_and_paused_tasks_have_one_owner(self):
        barrier = threading.Barrier(12)
        def add(_):
            barrier.wait(timeout=5)
            return self.manager.add_book(queue_fixture.BOOK)
        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(add, range(12)))
        self.assertEqual(len(self.manager.queue.all()), 1)
        self.assertEqual(len({task.id for task, _ in results}), 1)
        self.assertEqual(sum(duplicate is None for _, duplicate in results), 1)
        self.manager.pause_all()
        _, duplicate = self.manager.add_book(queue_fixture.BOOK, force=True)
        self.assertEqual(duplicate["duplicate_kind"], "queued")
        self.assertEqual(len(self.manager.queue.all()), 1)

    def test_restored_duplicate_tasks_are_not_started_twice(self):
        tasks = [self.manager.prepare_task(queue_fixture.BOOK) for _ in range(2)]
        restored = self.manager.queue.load([task.to_dict() for task in tasks])
        self.assertEqual(restored[0].status, TaskStatus.WAITING.value)
        self.assertEqual(restored[1].status, TaskStatus.CANCELLED.value)

    def test_two_selected_versions_resolving_to_one_epub_download_once(self):
        entered, release = threading.Event(), threading.Event()
        calls = []
        def cdn(account_id, kwargs, count):
            calls.append(account_id)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("test release timed out")
        self.backend.on_cdn_request = cdn
        self.settings.max_concurrent = 2
        originals = [Book(id="2", hash="aa", title="测试书", extension="pdf"),
                     Book(id="3", hash="bb", title="测试书", extension="pdf")]
        tasks = [self.manager.add_book(book)[0] for book in originals]
        self.manager.start()
        try:
            self.assertTrue(entered.wait(5))
            self.assertTrue(queue_fixture.wait_for(lambda: any(task.status == TaskStatus.CANCELLED.value for task in tasks), 5))
            owner = next(task for task in tasks if task.status == TaskStatus.DOWNLOADING.value)
            original = originals[tasks.index(owner)]
            self.assertIs(self.manager.queue.find_active_book(original), owner)
            self.assertEqual(len(calls), 1)
        finally:
            release.set()
        finished = next(task for task in tasks if task.status != TaskStatus.CANCELLED.value)
        self._wait_status(finished.id, TaskStatus.COMPLETED.value)
        self.assertEqual(len(self.db.history()), 1)

    def test_missing_file_allows_download_but_present_other_version_is_not_exact_duplicate(self):
        book = queue_fixture.BOOK
        self.db.record_download(book_id=book.id, book_hash=book.hash, extension="epub", title=book.title,
                                author=book.author, file_path=os.path.join(self.tmp, "missing.epub"))
        task, duplicate = self.manager.add_book(book)
        self.assertIsNone(duplicate)
        self.manager.start()
        self._wait_status(task.id, TaskStatus.COMPLETED.value)
        self.assertEqual(book_download_status(book, self.db), "✓ 已下载")
        other = Book(id=book.id, hash="changed", extension="epub")
        self.assertIsNone(self.db.find_download(other.id, other.hash, "epub", exact=True))


class SearchServerLanguageTest(unittest.TestCase):
    def test_languages_are_sent_with_page_and_unknown_metadata_is_preserved(self):
        session = FakeSession()
        session.add_json("POST", "/eapi/book/search", {"success": 1,
                         "books": [{"id": 1, "hash": "aa", "title": "Unreported language", "extension": "epub"}],
                         "pagination": {"current": 2, "total_pages": 5, "total_items": 201}})
        service = SearchService(anonymous_client=ZLibraryClient(domain="https://zlib.bz", session=session))
        for code, language in config.LANGUAGE_API_NAMES.items():
            with self.subTest(language=language):
                result = service.search("example", language_filter=code, page=2)
                form = session.calls[-1].form()
                expected = ["chinese", "traditional chinese"] if code in (config.LANGUAGE_ZH_HANS, config.LANGUAGE_ZH_HANT) else language
                self.assertEqual(form["languages[]"], expected)
                self.assertEqual(form["page"], "2")
                self.assertEqual((len(result.books), result.page, result.total_items), (1, 2, 201))
        service.search("example", language_filter=config.LANGUAGE_ALL, languages=["french"])
        self.assertEqual(session.calls[-1].form()["languages[]"], "french")


@unittest.skipUnless(gui.HAVE_TK, "需要 Tk")
class FirstBatchGuiTest(unittest.TestCase):
    setUp = gui.GuiSmokeTest.setUp
    tearDown = gui.GuiSmokeTest.tearDown
    _pump = gui.GuiSmokeTest._pump
    _wait_until = gui.GuiSmokeTest._wait_until
    prepare_mocks = buttons.ButtonAuditTest.prepare_mocks

    def test_search_newest_success_and_error_own_the_interface(self):
        self.prepare_mocks()
        with mock.patch.object(self.app, "run_async") as run:
            self.app.search_var.set("旧关键词")
            self.app.do_search(1)
            old = run.call_args.kwargs
            self.app.search_var.set("新关键词")
            self.app.do_search(1)
            new = run.call_args.kwargs
            new["on_done"](SearchPage(books=[Book(id="new", title="新结果")], page=1, total_pages=2))
            old["on_done"](SearchPage(books=[Book(id="old", title="旧结果")], page=9))
            old["on_error"](RuntimeError("旧错误"))
            self.assertEqual([book.title for book in self.app._search_books.values()], ["新结果"])
            self.assertEqual(self.app._search_page, 1)
            self.errors.assert_not_called()
            self.app.search_var.set("后来输入但未搜索")
            new["on_done"](SearchPage(books=[Book(id="stale", title="过时")]))
            self.assertNotIn("stale", {book.id for book in self.app._search_books.values()})

    def test_old_covers_cannot_replace_new_search_covers(self):
        self.prepare_mocks()
        from concurrent.futures import Future
        future = Future()
        self.app._show_search_results(SearchPage(books=[Book(id='1', hash='a')]))
        with mock.patch.object(self.app._cover_executor, 'submit', return_value=future), mock.patch.object(self.app, "_apply_covers") as apply:
            self.app.load_covers([("https://example.invalid/cover", "s-1-a")], search_request_id=0)
            self.app._search_request_id = 1
            future.set_result('old.png')
            self._pump(.15)
            apply.assert_not_called()

    def test_cancel_search_discards_late_results_and_allows_new_search(self):
        self.prepare_mocks()
        self.root.geometry("1024x640")
        self.root.deiconify()
        self.app.show_page("search")
        self._pump(.04)
        with mock.patch.object(self.app, "run_async") as run:
            self.app.search_var.set("正在等待的搜索")
            self.app.do_search(1)
            cancelled = run.call_args.kwargs
            self._pump(.04)
            self.assertTrue(self.app.search_cancel_button.winfo_ismapped())
            page = self.app._pages["search"]
            self.assertLessEqual(self.app.search_cancel_button.winfo_rootx() + self.app.search_cancel_button.winfo_width(),
                                 page.winfo_rootx() + page.winfo_width())
            self.assertLessEqual(self.app.search_cancel_button.winfo_rooty() + self.app.search_cancel_button.winfo_height(),
                                 page.winfo_rooty() + page.winfo_height())
            self.app.search_cancel_button.invoke()
            self.assertIsNone(self.app._search_pending_id)
            self.assertEqual(self.app.search_cancel_button.winfo_manager(), "")
            cancelled["on_done"](SearchPage(books=[Book(id="late", title="已取消的结果")]))
            cancelled["on_error"](RuntimeError("已取消的错误"))
            self.assertFalse(self.app._search_books)
            self.assertIn("已取消", self.app.search_status_var.get())
            self.errors.assert_not_called()
            self.app.search_var.set("重新搜索")
            self.app.do_search(1)
            current = run.call_args.kwargs
            current["on_done"](SearchPage(books=[Book(id="new", title="新结果")], page=1))
            self.assertEqual({book.id for book in self.app._search_books.values()}, {"new"})
            self.assertIsNone(self.app._search_pending_id)
            self.assertEqual(self.app.search_cancel_button.winfo_manager(), "")

    def test_missing_marker_queue_marker_and_relink_are_consistent(self):
        self.prepare_mocks()
        book = Book(id="50", hash="aa", title="演示书", author="演示作者", extension="epub")
        self.ctx.db.record_download(book_id=book.id, book_hash=book.hash, extension="epub", title=book.title,
                                    author=book.author, filesize=len(EPUB_BYTES), file_path=os.path.join(self._tmp.name, "missing.epub"))
        self.app._show_search_results(SearchPage(books=[book]))
        tree = self.app.search_table.tree
        self.assertTrue(self._wait_until(lambda: "文件缺失" in tree.set("s-50-aa", "status"), timeout=10),
                        "后台缺失标记未刷新：%r" % tree.set("s-50-aa", "status"))
        self.assertNotIn("downloaded", tree.item("s-50-aa", "tags"))
        relocated = Path(self._tmp.name) / "relocated.epub"
        relocated.write_bytes(EPUB_BYTES)
        with mock.patch("tkinter.filedialog.askopenfilename", return_value=str(relocated)):
            self.app._relink_downloaded_book(book)
            self.assertTrue(self._wait_until(lambda: tree.set("s-50-aa", "status") == "✓ 已下载", timeout=10),
                            "重新定位后未刷新：%r" % tree.set("s-50-aa", "status"))
        self.assertEqual(tree.set("s-50-aa", "status"), "✓ 已下载")
        self.assertEqual(self.ctx.db.history()[0].file_path, str(relocated))
        relocated.unlink()
        with mock.patch.object(self.app, "_ask_duplicate") as ask:
            self.assertEqual(self.app.add_books_to_queue([book]), 1)
            self.assertEqual(self.app.add_books_to_queue([book]), 0)
            ask.assert_not_called()
        self.assertTrue(self._wait_until(lambda: tree.set("s-50-aa", "status") == "已在队列", timeout=10),
                        "入队后未刷新：%r" % tree.set("s-50-aa", "status"))
        self.assertEqual(tree.set("s-50-aa", "status"), "已在队列")
        self.assertEqual(len(self.ctx.downloads.queue.all()), 1)
        self.errors.assert_not_called()

    def test_important_columns_fit_small_window_and_user_choices_persist(self):
        self.prepare_mocks()
        self.root.geometry("1024x640")
        self.root.deiconify()
        self.app._show_search_results(SearchPage(books=[Book(id="1", hash="aa", title="演示书")]))
        for page, table in (("search", self.app.search_table), ("queue", self.app.queue_table)):
            self.app.show_page(page)
            self._pump(.15)
            self.assertAlmostEqual(table.tree.xview()[1], 1.0, places=2, msg=page)
        self.app.show_page("search")
        table = self.app.search_table
        table.show_columns_menu()
        column_index = [column[0] for column in table.columns].index("book_id")
        table.columns_menu.invoke(column_index)
        saved = self.ctx.config_manager.load(force=True).table_layouts["search"]
        self.assertIn("book_id", saved["columns"])
        restored = DataTable(self.root, columns=[("checked", "选择", 40), *BOOK_COLUMNS])
        restored.configure_layout(["checked", "title", "author", "extension", "size", "status"], saved=saved)
        self.assertIn("book_id", restored.tree.cget("displaycolumns"))
        table.reset_columns()
        self.assertNotIn("book_id", table.tree.cget("displaycolumns"))
        self.assertIn("status", table.tree.cget("displaycolumns"))
        restored.frame.destroy()


class ContentErrorProgressTest(queue_fixture.ManagerTestCase):
    """内容校验失败时 .part 被删除：进度不能停在 100%，否则看起来像“已完成却没保存”。"""

    def test_content_error_resets_progress(self):
        book = Book(id="1", hash="a", title="给我40岁的女儿", author="甲", extension="epub", filesize=1000)
        task, _ = self.manager.add_book(book, check_duplicate=False)
        self.manager.queue.update(task.id, status=TaskStatus.DOWNLOADING.value, downloaded=1000, total=1000)
        self.manager._handle_task_error(self.manager.queue.get(task.id), self.account_a,
                                        DownloadContentError("书籍内容校验失败：Bad magic number for central directory"))
        updated = self.manager.queue.get(task.id)
        self.assertEqual(updated.status, TaskStatus.FAILED.value)
        self.assertEqual(updated.downloaded, 0)


if __name__ == "__main__":
    unittest.main()
