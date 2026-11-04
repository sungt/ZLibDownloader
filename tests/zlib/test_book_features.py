# -*- coding: utf-8 -*-
"""书目交互回归：真实 Tk 事件，HTTP/系统动作替换，数据限于临时目录。"""
import os
import time
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui
from tests.zlib import test_buttons as button_fixture
from zlib_dl import config
from zlib_dl.models import Book, SearchPage, TaskStatus


@unittest.skipUnless(gui.HAVE_TK, "需要 Tk")
class BookFeaturesTest(unittest.TestCase):
    setUp = gui.GuiSmokeTest.setUp
    tearDown = gui.GuiSmokeTest.tearDown
    _pump = gui.GuiSmokeTest._pump
    prepare_mocks = button_fixture.ButtonAuditTest.prepare_mocks
    buttons = button_fixture.ButtonAuditTest.buttons
    click = button_fixture.ButtonAuditTest.click

    def _wait_until(self, predicate, timeout=2.0, message="", attempt=None):
        """轮询等待条件成立：避免固定 sleep 在整套测试运行时因负载而偶发超时。

        attempt 每轮执行一次，用于反复触发希望观测的事件（如合成的悬浮）。
        """
        end = time.time() + timeout
        while time.time() < end:
            if attempt is not None:
                attempt()
            self.root.update()
            time.sleep(0.02)
            if predicate():
                return True
        self.fail(message or "等待条件超时")

    def test_newbooks_language_selection_requests_page_one_and_paging_keeps_language(self):
        from tkinter import ttk
        self.prepare_mocks()
        self.show("newbooks")

        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)

        combo = next(w for w in descendants(self.app._pages["newbooks"]) if isinstance(w, ttk.Combobox))
        expected = {"英文": "en", "日文": "ja", "德文": "de", "法文": "fr", "西班牙文": "es", "韩文": "ko"}
        self.assertTrue(set(expected).issubset(set(combo.cget("values"))))
        with mock.patch.object(self.app, "run_async") as run_async, mock.patch.object(self.ctx.newbooks, "fetch_today") as fetch:
            for label, code in expected.items():
                self.app._newbooks_page = 4
                self.app.newbooks_language_var.set(label)
                combo.event_generate("<<ComboboxSelected>>")
                # 事件是同步处理的，立刻取本次触发的任务：update() 里的周期回调也会调 run_async，
                # 晚读 call_args 会拿到别的任务，整套测试繁忙时曾因此偶发失败。
                job = run_async.call_args
                self._pump(.02)
                job.args[0]()
                self.assertEqual(fetch.call_args.kwargs["language_filter"], code)
                self.assertEqual(fetch.call_args.kwargs["page"], 1)
            book = Book(id="99", hash="zz", title="Example", language="Korean", language_classified=config.LANGUAGE_KO)
            self.app._show_newbooks(SearchPage(books=[book], page=1, total_pages=2))
            job = run_async.call_args
            job.kwargs['on_done'](job.args[0]())
            self.assertEqual(self.app.newbooks_table.tree.set("n-99-zz", "language"), "韩文")
            self.app.newbooks_next.invoke()
            job = run_async.call_args
            job.args[0]()
            self.assertEqual(fetch.call_args.kwargs["language_filter"], config.LANGUAGE_KO)
            self.assertEqual(fetch.call_args.kwargs["page"], 2)

    def sample(self):
        return [Book(id="1", hash="a", title="书一", author="作者", extension="PDF", year="2026", language="Chinese"),
                Book(id="2", hash="b", title="书二", author="作者", extension=".epub"),
                Book(id="3", hash="c", title="书三", author="作者", extension="epub")]

    def show(self, name="search"):
        self.app.show_page(name)
        self.root.deiconify()
        self._pump(0.1)

    def right_click(self, table, iid):
        x, y, width, height = table.tree.bbox(iid, "title")
        with mock.patch("tkinter.Menu.tk_popup"):
            table.tree.event_generate("<Button-3>", x=x + width // 2, y=y + height // 2)
        self._pump(0.03)
        return table.book_menu

    def test_format_selection_clear_and_removed_manual_row(self):
        self.prepare_mocks()
        self.app._show_search_results(SearchPage(books=self.sample()))
        self.click("search", "全选 PDF")
        tree = self.app.search_table.tree
        self.assertEqual(tree.selection(), ("s-1-a",))
        self.click("search", "全选 EPUB")
        self.assertEqual(set(tree.selection()), {"s-2-b", "s-3-c"})
        self.assertEqual(self.app.search_selection_var.get(), "本页已选 2 本")
        self.click("search", "取消选择")
        self.assertFalse(tree.selection())
        self.assertTrue(all(tree.set(iid, "checked") == "☐" for iid in tree.get_children()))
        labels = [b.cget("text") for b in self.buttons(self.app._pages["search"])]
        self.assertNotIn("解析并加入队列", labels)

    def test_context_menu_keeps_batch_selection_and_supports_unselected_row(self):
        self.prepare_mocks()
        self.app._show_search_results(SearchPage(books=self.sample()))
        self.show()
        table = self.app.search_table
        table.tree.selection_set(("s-1-a", "s-2-b"))
        menu = self.right_click(table, "s-1-a")
        self.assertEqual(len(table.tree.selection()), 2)
        menu.invoke(0)
        self.assertEqual({t.book_id for t in self.ctx.downloads.queue.all()}, {"1", "2"})
        menu.invoke('打开书目链接')
        self.browser.assert_called_with("https://zlib.bz/book/1/a")
        menu.invoke('打开豆瓣链接')
        from urllib.parse import parse_qs, urlsplit
        self.assertEqual(parse_qs(urlsplit(self.browser.call_args.args[0]).query)['search_text'], ['书一'])
        self.assertEqual(len(table.tree.selection()), 2)
        menu.invoke('复制书名')
        self.clipboard.assert_called_with("书一\n书二")
        menu.invoke('取消选择')
        self.assertFalse(table.tree.selection())
        self.assertEqual(self.app.search_selection_var.get(), "本页已选 0 本")
        menu = self.right_click(table, "s-3-c")
        menu.invoke('打开豆瓣链接')
        self.assertEqual(parse_qs(urlsplit(self.browser.call_args.args[0]).query)['search_text'], ['书三'])
        menu.invoke(0)
        self.assertFalse(table.tree.selection())
        self.assertEqual(table.tree.focus(), 's-3-c')
        self.assertEqual({t.book_id for t in self.ctx.downloads.queue.all()}, {"1", "2", "3"})
        self.errors.assert_not_called()

    def test_all_book_tables_have_context_actions(self):
        self.prepare_mocks()
        self._pump(0.25)  # 先处理构造窗口时首页新书的空结果，再填入测试数据。
        book = self.sample()[0]
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="pdf", title=book.title, author=book.author)
        self.app._show_search_results(SearchPage(books=[book]))
        self.app._show_newbooks(SearchPage(books=[book]))
        self.app._newbooks_loaded = True
        self.app.refresh_history()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()),
                        "历史列表应异步加载出结果")
        self.app._refresh_home_recent()
        task = self.ctx.downloads.prepare_task(book)
        self.ctx.downloads.queue.add(task)
        self._pump(0.1)
        self.app._home_new_books = {"hn-1-a": book}
        self.app.home_new_table.clear()
        self.app.home_new_table.add((book.title, book.author, "Chinese", "PDF", ""), iid="hn-1-a")
        pages = ("search", "newbooks", "home", "home", "history", "queue")
        with mock.patch.object(self.app, "refresh_home"), mock.patch.object(self.app, "add_books_to_queue") as add:
            for page, (table, getter, source) in zip(pages, self.app._book_tables):
                self.show(page)
                with self.subTest(page=page, table=str(table.tree)):
                    self.assertTrue(table.tree.get_children())
                    iid = table.tree.get_children()[0]
                    if page == 'home':   # 首页两张表在不同标签页里，先切到对应标签才可见
                        self.app.home_activity_tabs.select(1 if table is self.app.home_new_table else 0)
                        self._pump(0.05)
                    menu = self.right_click(table, iid)
                    if table is self.app.queue_table:
                        labels = [menu.entrycget(index, 'label') for index in range(menu.index('end') + 1) if menu.type(index) == 'command']
                        self.assertNotIn('加入下载队列', labels)
                        self.assertIn('从队列移出', labels)
                        continue
                    menu.invoke(0)
                    self.assertEqual(add.call_args.args[0][0].id, "1")
                    self.assertEqual(add.call_args.kwargs["source"], source)
        self.assertEqual(add.call_count, 5)

    def test_downloaded_markers_persist_sort_and_update_on_completion(self):
        self.prepare_mocks()
        books = self.sample()
        books[2].title = books[0].title  # 同作者同书名、不同 ID 的其它版本。
        self.app._show_search_results(SearchPage(books=books))
        self.assertFalse(self.app.search_table.tree.set("s-1-a", "status"))
        from tests.zlib.book_fixtures import EPUB_BYTES
        path = os.path.join(self._tmp.name, "completed.epub")
        with open(path, "wb") as handle:
            handle.write(EPUB_BYTES)
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书一", author="作者", file_path=path)
        self.ctx.settings.notify_on_complete = False
        task = self.ctx.downloads.prepare_task(books[0])
        task.status = TaskStatus.COMPLETED.value
        self.ctx.downloads.queue.add(task)
        self.app._evt_task("task_updated", {"task": task.to_dict()})
        tree = self.app.search_table.tree
        # 标记刷新走后台查询 + 主线程回填：机器繁忙时 0.3 秒不一定够，轮询等待（最多 5 秒）
        import time as _time
        deadline = _time.monotonic() + 5
        self._pump(.3)
        while tree.set("s-1-a", "status") != "✓ 已下载（EPUB）" and _time.monotonic() < deadline:
            self._pump(.1)
        self.assertEqual(tree.set("s-1-a", "status"), "✓ 已下载（EPUB）")
        self.assertEqual(tree.set("s-3-c", "status"), "✓ 已下载其他版本")
        self.assertFalse(tree.set("s-2-b", "status"))
        tree.selection_set("s-1-a")
        self.root.tk.call(tree.heading("size", "command"))
        self.assertIn("downloaded", tree.item("s-1-a", "tags"))
        self.assertEqual(tree.selection(), ("s-1-a",))
        # 搜索表有“下载状态”列：书名不再带 ✓ 前缀，状态由状态列和行颜色表示
        self.assertEqual(tree.set("s-1-a", "title"), "书一")
        self.click("search", "复制书名")
        self.clipboard.assert_called_with("书一")
        self.app._show_search_results(SearchPage(books=books))
        self._pump(.3)
        self.assertIn("已下载", tree.set("s-1-a", "status"))

    def test_cover_hover_is_large_and_hides_on_leave_page_switch_or_close(self):
        from PIL import Image
        self.prepare_mocks()
        self.app._show_search_results(SearchPage(books=[self.sample()[0]]))
        path = os.path.join(self._tmp.name, "cover.png")
        Image.new("RGB", (160, 240), "#285e9c").save(path)
        self.app._apply_covers([("s-1-a", path)])
        rowheight = int(self.app.style.lookup("Treeview", "rowheight"))
        self.assertLess(self.app._cover_refs["s-1-a"].height(), rowheight)
        self.show()
        tree = self.app.search_table.tree
        preview = self.app._cover_previews[0]
        preview.HOVER_DELAY_MS = 30  # 实例级缩短延迟，仍走完整的 motion → after → show 路径
        # 等窗口完成布局且目标行可见；物理鼠标的真实移动会取消悬浮定时器，所以每轮重发合成 Motion 直到预览出现。
        self._wait_until(lambda: tree.winfo_ismapped() and bool(tree.bbox("s-1-a", "#0")),
                         message="搜索表未完成布局")
        x, y, width, height = tree.bbox("s-1-a", "#0")
        hover = lambda: tree.event_generate("<Motion>", x=x + width // 2, y=y + height // 2)
        self._wait_until(lambda: preview.window is not None, timeout=3.0,
                         message="悬浮预览未出现", attempt=hover)
        self.assertIsNotNone(preview.window)
        self.assertGreater(preview.photo.height(), self.app._cover_refs["s-1-a"].height())
        tree.event_generate("<Leave>")
        self.assertIsNone(preview.window)
        tree.event_generate("<Motion>", x=x + width // 2, y=y + height // 2)
        self.app.show_page("logs")
        self.assertIsNone(preview.after_id)
        self.assertIsNone(preview.window)
        self.errors.assert_not_called()

    def test_newbooks_fields_paging_and_old_requests_cannot_replace_new_results(self):
        self.prepare_mocks()
        page = SearchPage(books=self.sample(), page=2, total_pages=3, total_items=120)
        self.app._show_newbooks(page)
        self._pump(.2)
        tree = self.app.newbooks_table.tree
        self.assertEqual(tree.set("n-1-a", "year"), "2026")
        self.assertEqual(tree.set("n-1-a", "language"), "Chinese")
        self.assertNotIn("disabled", self.app.newbooks_prev.state())
        self.assertNotIn("disabled", self.app.newbooks_next.state())
        with mock.patch.object(self.app, "refresh_newbooks") as refresh:
            self.app.newbooks_next.invoke()
        refresh.assert_called_once_with(force=False, page=3, source='page')
        with mock.patch.object(self.app, "run_async") as async_call:
            self.app.refresh_newbooks(force=True)
            first = async_call.call_args.kwargs
            self.app.refresh_newbooks(force=True)
            latest = async_call.call_args.kwargs
        latest["on_done"](SearchPage(books=[self.sample()[1]]))
        first["on_done"](SearchPage(books=[self.sample()[0]]))
        first["on_error"](RuntimeError("旧请求失败"))
        self._pump(.2)
        self.assertEqual(tree.get_children(), ("n-2-b",))
        self.assertNotIn("旧请求失败", self.app.newbooks_status_var.get())
        self.app.newbooks_year_from.set("2026")
        self.app.newbooks_year_to.set("2025")
        with mock.patch.object(self.app, "run_async") as async_call:
            self.app.refresh_newbooks(force=True)
        async_call.assert_not_called()
        self.infos.assert_called()


@unittest.skipUnless(gui.HAVE_TK, "需要 Tk")
class SiteRatingColumnTest(unittest.TestCase):
    """站内评分列（网站的兴趣分/质量分）：与豆瓣评分分开显示，默认隐藏。"""

    setUp = gui.GuiSmokeTest.setUp
    tearDown = gui.GuiSmokeTest.tearDown
    _pump = gui.GuiSmokeTest._pump

    def test_site_rating_text(self):
        from zlib_dl.gui.widgets import site_rating
        self.assertEqual(site_rating(Book(id="1", title="书", rating="4.5", quality="80")), "4.5 / 80")
        self.assertEqual(site_rating(Book(id="1", title="书", rating="4.5")), "4.5")
        self.assertEqual(site_rating(Book(id="1", title="书", quality="80")), "80")
        self.assertEqual(site_rating(Book(id="1", title="书")), "", "没有站内评分时留空，不拿豆瓣评分冒充")

    def test_site_rating_never_falls_back_to_douban(self):
        from zlib_dl.gui.widgets import book_row, site_rating
        book = Book(id="1", title="书", rating="", quality="", douban_rating="8.8")
        self.assertEqual(site_rating(book), "")
        self.assertEqual(book_row(book)[-1], "", "book_row 最后一列应是站内评分")

    def test_site_rating_column_is_available_but_hidden_by_default(self):
        from zlib_dl.gui.widgets import BOOK_COLUMNS, DataTable
        keys = [column[0] for column in BOOK_COLUMNS]
        self.assertIn("site_rating", keys)
        table = DataTable(self.root, columns=[("checked", "选择", 40), *BOOK_COLUMNS])
        table.configure_layout(["checked", "title", "author", "extension", "size", "status"])
        self.assertNotIn("site_rating", table.tree.cget("displaycolumns"),
                         "站内评分默认隐藏，不挤最小窗口")
        table._toggle_column("site_rating")   # 相当于右键“显示列”里勾上它（弹出菜单在测试里会阻塞）
        self.assertIn("site_rating", table.tree.cget("displaycolumns"), "右键“显示列”可以打开")
        table.frame.destroy()


if __name__ == "__main__":
    unittest.main()
