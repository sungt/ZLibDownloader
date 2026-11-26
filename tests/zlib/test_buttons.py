# -*- coding: utf-8 -*-
"""按钮回归：执行真实 Tk 绑定；系统/网络调用替换，数据限于临时目录。"""
import os
import threading
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Book, SearchPage, TaskStatus


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk")
class ButtonAuditTest(unittest.TestCase):
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def setUp(self):
        # 模拟宿主已存在另一个 Tk 根窗口，控件仍必须读写本应用的变量。
        self.other_root = gui_fixture.tk.Tk()
        self.other_root.withdraw()
        try:
            gui_fixture.GuiSmokeTest.setUp(self)
        except Exception:
            self.other_root.destroy()
            raise

    def tearDown(self):
        try:
            gui_fixture.GuiSmokeTest.tearDown(self)
        finally:
            self.other_root.destroy()

    def prepare_mocks(self):
        self.errors = self.enterContext(mock.patch("tkinter.messagebox.showerror"))
        self.infos = self.enterContext(mock.patch("tkinter.messagebox.showinfo"))
        self.warnings = self.enterContext(mock.patch("tkinter.messagebox.showwarning"))
        self.enterContext(mock.patch("tkinter.messagebox.askyesno", return_value=True))
        self.enterContext(mock.patch('tkinter.messagebox.askyesnocancel', return_value=False))
        self.enterContext(mock.patch("tkinter.Menu.tk_popup"))
        self.enterContext(mock.patch('tkinter.Menu.post'))
        self.shell = self.enterContext(mock.patch("os.startfile"))
        self.browser = self.enterContext(mock.patch("webbrowser.open", return_value=True))
        self.enterContext(mock.patch("tkinter.filedialog.askdirectory", return_value=self._tmp.name))
        self.enterContext(mock.patch('tkinter.filedialog.askopenfilename', return_value=''))
        self.enterContext(mock.patch('tkinter.filedialog.askopenfilenames', return_value=()))
        self.enterContext(mock.patch('tkinter.simpledialog.askstring', return_value=''))
        self.enterContext(mock.patch('zlib_dl.gui.network_tools.test_network'))
        self.enterContext(mock.patch("tkinter.filedialog.asksaveasfilename", return_value=os.path.join(self._tmp.name, "saved.log")))
        self.enterContext(mock.patch("zlib_dl.config.default_download_dir", return_value=os.path.join(self._tmp.name, "default-books")))
        self.enterContext(mock.patch.object(self.root, "clipboard_clear"))
        self.clipboard = self.enterContext(mock.patch.object(self.root, "clipboard_append"))
        self.enterContext(mock.patch.object(self.ctx.newbooks, "fetch_today", return_value=SearchPage()))
        self.enterContext(mock.patch.object(self.ctx.domain_manager, "checks", return_value=[]))

    def show_test_window(self):
        """布局和发键检查要求主窗口可见；托盘行为由独立用例验证。"""
        if self.root.winfo_viewable():
            return
        def visible():
            if not self.root.winfo_viewable():
                self.root.deiconify()
                self.root.update_idletasks()
            return bool(self.root.winfo_viewable())
        self.assertTrue(self._wait_until(visible, timeout=3), '测试主窗口应可见')

    def buttons(self, parent):
        found = []
        for child in parent.winfo_children():
            if child.winfo_class() == "TButton":
                found.append(child)
            found.extend(self.buttons(child))
        return found

    def click(self, page, label):
        self._pump(.04)  # 处理 TreeviewSelect，真实点击前 Tk 同样会先处理事件。
        if page in ('search', 'newbooks') and label in ('加入下载队列', '加入待开始队列', '加入队列并开始下载'):
            getattr(self.app, page + '_download_actions').menu.invoke(1 if label == '加入队列并开始下载' else 0)
            return
        if page == 'newbooks' and label in ('全选 PDF', '全选 EPUB'):
            self.app.newbooks_selection_menu.invoke(0 if label == '全选 PDF' else 1)
            return
        if page == 'settings':
            for tab in self.app.settings_notebook.tabs():
                self.app.settings_notebook.select(tab)
                self.root.update_idletasks()
                if any(b.cget('text') == label and b.winfo_ismapped() for b in self.buttons(self.app._pages[page])):
                    break
        aliases = {'下载选中': '开始下载', '加入下载队列': '加入待开始队列', '刷新今日新书': '刷新收录', '取消任务': '取消任务'}
        prefix = aliases.get(label, label)
        menu_actions = {'search': ('复制书名', '复制作者', '打开详情', '打开网页'),
            'newbooks': ('打开详情', '只看简体中文', '只看繁体中文'), 'queue': ('从队列移出', '清空已完成', '重新下载失败项目')}
        if label in menu_actions.get(page, ()):
            if page == 'search':
                self.app.search_more_menu()
                menu = self.app.search_more
            elif page == 'newbooks':
                from zlib_dl.gui.newbooks_tools import more_menu
                button = next(b for b in self.buttons(self.app._pages[page]) if b.cget('text') == '更多操作')
                more_menu(self.app, button)
                menu = self.app.newbooks_more
            else:
                self.app.queue_more_menu()
                menu = self.app.queue_more
            wanted = '重试选中失败项（未选时全部）' if label == '重新下载失败项目' else label
            index = next(i for i in range(menu.index('end') + 1) if menu.type(i) != 'separator' and menu.entrycget(i, 'label') == wanted)
            menu.invoke(index)
            menu.unpost()
            return
        found = [b for b in self.buttons(self.app._pages[page]) if str(b.cget("text")).startswith(prefix)]
        self.assertEqual(len(found), 1, (page, label))
        found[0].invoke()

    def close_dialogs(self):
        for widget in self.root.winfo_children():
            if widget.winfo_class() == "Toplevel":
                if widget is getattr(self.app, "search_advanced_dialog", None):
                    widget.withdraw()
                else:
                    widget.destroy()

    def test_every_main_page_button_has_a_working_callback(self):
        self.prepare_mocks()
        count = 0
        for name, page in self.app._pages.items():
            for button in self.buttons(page):
                if not button.winfo_exists():
                    continue  # 前一个按钮刷新了列表，空状态提示随之换成了新面板
                if "disabled" in button.state():
                    continue  # 默认排序时方向按钮按设计禁用。
                self.assertTrue(button.cget("command"), (name, button.cget("text")))
                button.invoke()
                self._pump(0.04)
                self.close_dialogs()
                count += 1
        for button in self.app._nav_buttons.values():
            button.invoke()
            self._pump(0.04)
        self._pump(0.2)
        self.assertGreaterEqual(count, 55)
        self.errors.assert_not_called()
        self.assertTrue(os.path.isfile(os.path.join(self._tmp.name, "saved.log")))

    def test_icons_navigation_and_actions_fit_small_window(self):
        self.prepare_mocks()
        self.root.geometry("1024x640")
        self.root.deiconify()
        self._pump(0.1)
        for name, page in self.app._pages.items():
            self.app.show_page(name)
            self._pump(0.04)
            self.show_test_window()
            right = page.winfo_rootx() + page.winfo_width()
            bottom = page.winfo_rooty() + page.winfo_height()
            for button in self.buttons(page):
                label = (name, button.cget("text"))
                images = button.cget("image")
                # 没有语义图标的按钮只显示文字（不再补一个通用“✓”）；有图标时图片必须属于此 Tk 窗口。
                self.assertTrue(images or button.cget("text"), label)
                if images:
                    self.assertGreater(int(self.root.tk.call("image", "width", images[0])), 0, label)
                if name in ('settings', 'network', 'home'):
                    notebook = self.app.home_activity_tabs if name == 'home' else getattr(self.app, name + '_notebook', None)
                    if notebook is not None:
                        ancestor = button.master
                        while ancestor is not None and getattr(ancestor, 'master', None) is not notebook:
                            ancestor = getattr(ancestor, 'master', None)
                        if ancestor is not None:
                            notebook.select(ancestor)
                            self._pump(.02)
                if button in (self.app.search_cancel_button, self.app.search_retry_button) and not button.winfo_manager():
                    self.assertFalse(button.winfo_ismapped(), label)  # 仅在搜索等待期间显示。
                    continue
                contextual = (getattr(self.app, 'search_selected_actions', None), getattr(self.app, 'search_format_tools', None),
                              getattr(self.app, 'search_advanced_frame', None),
                              getattr(self.app, 'newbooks_tools_panel', None), getattr(self.app, 'newbooks_selected_tools', None),
                              getattr(self.app, 'library_tools_panel', None), getattr(self.app, 'library_undo_group', None),
                              *(getattr(self.app, key + '_filter_summary', None)
                                for key in ('search', 'newbooks', 'queue', 'history', 'library')))
                ancestor = button.master
                hidden_context = False
                while ancestor is not None and ancestor is not page:
                    if ancestor in contextual and not ancestor.winfo_manager():
                        hidden_context = True
                        break
                    ancestor = getattr(ancestor, 'master', None)
                if hidden_context:
                    self.assertFalse(button.winfo_ismapped(), label)
                    continue
                ancestor = button.master
                while ancestor and ancestor.winfo_class() != "Canvas":
                    ancestor = getattr(ancestor, "master", None)
                if ancestor is not None:
                    region = ancestor.bbox("all")
                    logical_y = button.winfo_rooty() - ancestor.winfo_rooty() + ancestor.canvasy(0)

                    def reveal(ancestor=ancestor, region=region, logical_y=logical_y, button=button):
                        ancestor.yview_moveto(max(0, (logical_y - 10) / max(1, region[3])))
                        self._pump(.03)
                        return button.winfo_ismapped()

                    # 机器忙时滚动和几何更新会晚一拍，重滚到可见为止（断言不放宽）。
                    # 空状态按钮等异步重建控件时，再给一次重排 + 重滚的机会。
                    if not self._wait_until(reveal, timeout=3.0):
                        self.root.update_idletasks()
                        self._wait_until(reveal, timeout=3.0)
                self.show_test_window()
                self.assertTrue(self._wait_until(
                    lambda: bool(button.winfo_exists() and button.winfo_ismapped()), timeout=3.0),
                    label)
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), right, label)
                self.assertLessEqual(button.winfo_rooty() + button.winfo_height(), bottom, label)
            for key, nav in self.app._nav_buttons.items():
                self.assertEqual(str(nav.cget("style")), "NavActive.TButton" if key == name else "Nav.TButton")
        # 搜索页操作条两种状态都要放得下：未勾选显示按格式全选，勾选后显示下载操作
        self.app.show_page("search")
        page = self.app._pages["search"]
        for active, group in ((False, self.app.search_format_tools), (True, self.app.search_selected_actions)):
            self.app._show_search_action_bar(1 if active else 0)
            self._pump(.05)
            right = page.winfo_rootx() + page.winfo_width()
            for button in self.buttons(group):
                self.show_test_window()
                self.assertTrue(button.winfo_ismapped(), button.cget("text"))
                self.assertLessEqual(button.winfo_rootx() + button.winfo_width(), right, button.cget("text"))
        self.app._show_search_action_bar(0)
        for page, label, expected in (("search", "开始下载", "Primary.TButton"),
                                      ("settings", "保存设置", "Primary.TButton")):
            button = next(b for b in self.buttons(self.app._pages[page]) if str(b.cget("text")).startswith(label))
            self.assertEqual(str(button.cget("style")), expected)

    def test_directory_button_uses_default_and_reports_creation_or_shell_failure(self):
        self.prepare_mocks()
        self.ctx.settings.download_dir = ""
        self.click("queue", "打开下载目录")
        expected = os.path.join(self._tmp.name, "default-books")
        self.assertTrue(os.path.isdir(expected))
        self.shell.assert_called_once_with(expected)
        self.app.open_directory("  ")
        self.shell.assert_called_with(expected)
        with mock.patch("os.makedirs", side_effect=PermissionError("无权限创建目录")):
            self.app.open_directory(os.path.join(self._tmp.name, "denied"))
        self.assertIn("无权限", self.errors.call_args.args[1])
        self.shell.side_effect = OSError("资源管理器不可用")
        self.app.open_directory(expected)
        self.assertIn("资源管理器", self.errors.call_args.args[1])

    def test_paths_links_and_missing_selection_give_feedback(self):
        self.prepare_mocks()
        for page, label in (("history", "打开文件"), ("history", "打开目录")):
            self.infos.reset_mock()
            self.click(page, label)
            self.assertIn('disabled', self.app.history_action_buttons[label].state())
            self.infos.assert_not_called()
        self.click('search', '复制书名')
        self.assertEqual(self.app.search_more.entrycget(0, 'state'), 'disabled')
        self.clipboard.assert_not_called()
        self.app.open_path("")
        with mock.patch.object(self.app, "toast") as toast:
            # v1.27：文件被移走不再弹警告框，改为提示条 +“在下载目录里查找”
            self.app.open_path(os.path.join(self._tmp.name, "missing.epub"))
            self.assertIn("missing.epub", toast.call_args.args[0])
            self.assertEqual(toast.call_args.kwargs["action"][0], "在下载目录里查找")
        self.assertEqual(self.warnings.call_count, 1)
        self.app.open_book_page(Book(id="123", hash="abc"))
        self.assertTrue(self.browser.call_args.args[0].endswith("/book/123/abc"))
        self.browser.return_value = False
        self.app.open_url("https://example.invalid/book/1")
        self.errors.assert_called_once()
        self.app.open_url("")
        self.assertEqual(self.warnings.call_count, 2)
        target = os.path.join(self._tmp.name, "book.epub")
        with open(target, "wb") as handle:
            handle.write(b"fixture")
        self.shell.side_effect = OSError("没有默认阅读器")
        with mock.patch("zlib_dl.gui.file_open.subprocess.Popen") as explorer:
            self.app.open_path(target)
            explorer.assert_called_once_with(["explorer", "/select,", os.path.normpath(target)])
            self.assertIn("定位", self.infos.call_args.args[1])

    def test_newbooks_failure_resolves_loading_and_callback_errors_close_busy_dialog(self):
        self.prepare_mocks()
        self.ctx.newbooks.fetch_today.side_effect = RuntimeError("接口暂不可用")
        self.click("newbooks", "刷新今日新书")
        self._pump(0.3)
        self.assertIn("接口暂不可用", self.app.newbooks_status_var.get())
        self.assertFalse(self.app._newbooks_loaded)
        self.errors.assert_called_once()
        self.errors.reset_mock()
        busy = self.app.show_busy("测试", "加载中")
        def broken(result):
            raise ValueError("回调失败")
        self.app.run_async(lambda: 1, on_done=broken, name="故障回归")
        self._pump(0.3)
        self.assertFalse(busy.winfo_exists())
        self.errors.assert_called_once()
        self.assertIn("回调失败", self.errors.call_args.args[1])
        self.errors.reset_mock()
        faulty = gui_fixture.tk.ttk.Button(self.root, command=lambda: 1 / 0)
        faulty.invoke()
        self.errors.assert_called_once()

    def test_reset_settings_updates_controls_and_log_filter_can_restore_records(self):
        self.prepare_mocks()
        self.app.setting_download_dir.set(os.path.join(self._tmp.name, "custom"))
        self.app.setting_retries.set(9)
        self.app.setting_proxy.set("http://localhost:1")
        self.click("settings", "保存设置")
        self._pump(.3)
        self.assertEqual(self.ctx.settings.max_retries, 9)
        self.click("settings", "恢复默认")
        self.assertEqual(int(self.app.setting_retries.get()), self.ctx.settings.max_retries)
        self.assertEqual(self.app.setting_proxy.get(), "")
        self.assertEqual(self.app.setting_download_dir.get(), os.path.join(self._tmp.name, "default-books"))
        self.app.clear_logs()
        self.app._evt_log({"level": "DEBUG", "text": "调试消息\n"})
        self.app._evt_log({"level": "ERROR", "text": "错误消息\n"})
        self.app.log_level_combo.set("ERROR")
        self.app.log_level_combo.event_generate("<<ComboboxSelected>>")
        self.assertNotIn("调试消息", self.app.log_text.get("1.0", "end"))
        self.assertIn("错误消息", self.app.log_text.get("1.0", "end"))
        self.app._evt_log({"level": "INFO", "text": "过滤期间的消息\n"})
        self.app.log_level_combo.set("全部")
        self.app.log_level_combo.event_generate("<<ComboboxSelected>>")
        self.assertIn("调试消息", self.app.log_text.get("1.0", "end"))
        self.assertIn("过滤期间的消息", self.app.log_text.get("1.0", "end"))
        self.click("logs", "清空日志")
        self.app.log_level_combo.event_generate("<<ComboboxSelected>>")
        self.assertEqual(self.app.log_text.get("1.0", "end-1c"), "")

    def test_selected_books_history_and_queue_buttons_change_real_temp_data(self):
        self.prepare_mocks()
        book = Book(id="123", hash="abc", title="按钮测试书", author="作者", extension="epub")
        self.app._show_search_results(SearchPage(books=[book]))
        self.app.search_table.tree.selection_set("s-123-abc")
        self.click("search", "复制书名")
        self.clipboard.assert_called_with("按钮测试书")
        self.click("search", "复制作者")
        self.clipboard.assert_called_with("作者")
        self.click("search", "打开网页")
        self.browser.assert_called_once()
        self.click("search", "下载选中")
        task = self.ctx.downloads.queue.all()[0]
        self.assertEqual(task.book_id, "123")
        self.app.show_page("queue")
        self.app.queue_table.tree.selection_set("task-" + task.id)
        self.click("queue", "取消任务")
        self.assertEqual(task.status, TaskStatus.CANCELLED.value)
        self.app.queue_table.tree.selection_set("task-" + task.id)
        self.click("queue", "从队列移出")
        self.assertIsNone(self.ctx.downloads.queue.get(task.id))
        target = os.path.join(self._tmp.name, "book.epub")
        with open(target, "wb") as handle:
            handle.write(b"fixture")
        self.ctx.db.record_download(book_id=book.id, book_hash=book.hash, extension="epub",
                                    title=book.title, author=book.author, file_path=target)
        self.app.refresh_history()
        self.assertTrue(self._wait_until(lambda: self.app.history_table.tree.get_children()),
                        "历史列表应异步加载出结果")
        self.app.history_table.tree.selection_set(self.app.history_table.tree.get_children()[0])
        self.click("history", "打开文件")
        self.shell.assert_called_with(target)
        self.click("history", "打开目录")
        self.shell.assert_called_with(self._tmp.name)
        self.click("history", "删除历史记录")
        self.assertEqual(self.ctx.db.history(), [])
        self.assertTrue(os.path.isfile(target))

    def test_search_checkboxes_batch_download_only_checked_books(self):
        self.prepare_mocks()
        books = [Book(id=str(i), hash="abc", title="批量测试%d" % i, extension="epub")
                 for i in range(1, 4)]
        self.app._show_search_results(SearchPage(books=books))
        self.app.show_page("search")
        self.root.deiconify()
        self._pump(0.1)
        tree = self.app.search_table.tree

        def click_cell(iid, column="checked"):
            x, y, width, height = tree.bbox(iid, column)
            tree.event_generate("<Button-1>", x=x + width // 2, y=y + height // 2)
            tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2)
            self._pump(0.04)

        click_cell("s-1-abc")
        click_cell("s-2-abc")
        self.assertEqual(tree.selection(), ("s-1-abc", "s-2-abc"))
        self.assertEqual(tree.set("s-1-abc", "checked"), "☑")
        self.assertEqual(tree.set("s-3-abc", "checked"), "☐")
        self.assertEqual(self.app.search_selection_var.get(), "本页已选 2 本")
        self.assertIn("alternate", self.app.search_all_check.state())
        # 普通点击第三本不应清除已经勾选的两本，再取消第二本。
        click_cell("s-3-abc", "title")
        click_cell("s-2-abc")
        self.click("search", "下载选中")
        self.assertEqual({t.book_id for t in self.ctx.downloads.queue.all()}, {"1", "3"})
        self.assertEqual(self.app.current_page, "search", "开始下载后留在本页，不跳到下载队列")
        self.errors.assert_not_called()

    def test_search_select_all_sort_and_page_reset_keep_checkbox_state_consistent(self):
        self.prepare_mocks()
        books = [Book(id="1", hash="aa", title="A", filesize=10),
                 Book(id="2", hash="bb", title="B", filesize=100)]
        self.app._show_search_results(SearchPage(books=books))
        tree = self.app.search_table.tree
        self.app.search_all_check.invoke()
        self.assertEqual(set(tree.selection()), {"s-1-aa", "s-2-bb"})
        self.assertEqual(self.app.search_all_var.get(), 1)
        self.assertEqual(tree.heading("checked", "text"), "☑")
        self.root.tk.call(tree.heading("size", "command"))
        self.assertEqual([b.id for b in self.app._selected_search_books()], ["2", "1"])
        self.assertTrue(all(tree.set(iid, "checked") == "☑" for iid in tree.get_children()))
        self.root.tk.call(tree.heading("checked", "command"))
        self.assertFalse(tree.selection())
        self.click("search", "下载选中")
        self.assertFalse(self.ctx.downloads.queue.all())
        self.assertIn('disabled', self.app.search_download_button.state())
        self.app._select_all_search_books()
        self.app._show_search_results(SearchPage(books=books, page=2))
        self.assertFalse(tree.selection())
        self.assertEqual(self.app.search_selection_var.get(), "本页已选 0 本")
        self.assertTrue(all(tree.set(iid, "checked") == "☐" for iid in tree.get_children()))
        # 请求过程中保留结果和勾选，收到新页后才替换。
        self.app._select_all_search_books()
        self.app.search_var.set("新的关键词")
        with mock.patch.object(self.app, "run_async"):
            self.app.do_search()
        self.assertEqual(len(tree.get_children()), 2)
        self.assertEqual(self.app.search_all_var.get(), 1)
        self.assertNotIn("alternate", self.app.search_all_check.state())

    def test_search_keyboard_selection_and_checkbox_double_click(self):
        from types import SimpleNamespace
        self.prepare_mocks()
        self.app._show_search_results(SearchPage(books=[Book(id="1", hash="a"), Book(id="2", hash="b"),
                                                       Book(id="3", hash="c")]))
        tree = self.app.search_table.tree
        self.app.show_page("search")
        self.root.deiconify()
        self._pump(0.1)
        tree.focus_force()
        tree.focus("s-1-a")
        def press(sequence):
            # Windows 前台切换可能在 pump 中清除焦点；每次发键前恢复可见并聚焦。
            self.show_test_window()
            tree.focus_force()
            tree.event_generate(sequence)
            self._pump(0.04)
        press("<space>")
        self.assertEqual(tree.selection(), ("s-1-a",))
        press("<space>")
        self.assertFalse(tree.selection())
        press("<Control-a>")
        self.assertEqual(len(tree.selection()), 3)
        tree.selection_set("s-1-a")
        tree.focus("s-1-a")
        x, y, width, height = tree.bbox("s-3-c", "title")
        tree.event_generate("<Button-1>", x=x + width // 2, y=y + height // 2, state=1)
        tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2, state=1)
        self._pump(0.04)
        self.assertEqual(len(tree.selection()), 3)  # Shift 选择范围。
        x, y, width, height = tree.bbox("s-2-b", "title")
        tree.event_generate("<Button-1>", x=x + width // 2, y=y + height // 2, state=4)
        tree.event_generate("<ButtonRelease-1>", x=x + width // 2, y=y + height // 2, state=4)
        self._pump(0.04)
        self.assertEqual(set(tree.selection()), {"s-1-a", "s-3-c"})
        self.assertEqual(tree.set("s-2-b", "checked"), "☐")
        x, y, width, height = tree.bbox("s-1-a", "checked")
        with mock.patch.object(self.app, "show_book_detail_dialog") as detail:
            result = self.app._search_double_click(SimpleNamespace(x=x + width // 2, y=y + height // 2))
        self.assertEqual(result, "break")
        detail.assert_not_called()
        x, y, width, height = tree.bbox("s-3-c", "title")
        with mock.patch.object(self.app, "show_book_detail_dialog") as detail:
            self.assertEqual(self.app._search_double_click(SimpleNamespace(x=x + width // 2, y=y + height // 2)), "break")
        self.assertEqual(set(tree.selection()), {"s-1-a", "s-3-c"})
        detail.assert_called_once()

    def test_detail_dialog_and_domain_dialog_buttons(self):
        self.prepare_mocks()
        book = Book(id="123", hash="abc", title="详情书", extension="epub")
        client = mock.Mock()
        client.book_detail.return_value = book
        with mock.patch.object(self.ctx.search, "client_for", return_value=client):
            self.app.show_book_detail_dialog(book)
            self._pump(0.3)
        dialogs = [w for w in self.root.winfo_children() if w.winfo_class() == "Toplevel"]
        self.assertEqual(len(dialogs), 1)
        dialog = dialogs[0]
        buttons = {b.cget("text"): b for b in self.buttons(dialog)}
        buttons["复制书名"].invoke()
        self.clipboard.assert_called_with("详情书")
        buttons["打开网页"].invoke()
        self.browser.assert_called_once()
        buttons["下载此版本"].invoke()
        self.assertFalse(dialog.winfo_exists())
        self.assertTrue(self.ctx.downloads.queue.all())
        self.click("settings", "检测域名")
        self._pump(0.3)
        domain_dialogs = [w for w in self.root.winfo_children() if w.winfo_class() == "Toplevel"]
        self.assertEqual(len(domain_dialogs), 1)
        next(b for b in self.buttons(domain_dialogs[0]) if b.cget('text') == '关闭').invoke()
        self.assertFalse(domain_dialogs[0].winfo_exists())

    def test_account_buttons_use_fake_http_and_modify_only_temp_accounts(self):
        from tests.zlib.test_accounts import Backend, StubDomains
        self.prepare_mocks()
        backend = Backend()
        self.ctx.accounts.domain_manager = StubDomains()
        self.ctx.accounts._client_factory = backend.factory
        self.click("accounts", "添加账户")
        dialog = next(w for w in self.root.winfo_children() if w.winfo_class() == "Toplevel")
        entries = []
        def find_entries(widget):
            for child in widget.winfo_children():
                if child.winfo_class() == "TEntry":
                    entries.append(child)
                find_entries(child)
        find_entries(dialog)
        self.app._login_dialog_state["fields"]["name"].set("测试账户")
        self.app._login_dialog_state["fields"]["cookies"].set("remix_userid=1; remix_userkey=TEST_KEY")
        self.app._login_dialog_state["mode"].set("cookie")
        next(b for b in self.buttons(dialog) if b.cget("text") == "添加").invoke()
        self._pump(0.3)
        account = self.ctx.accounts.accounts()[0]
        def select():
            self.app.accounts_table.tree.selection_set("acc-" + account.record.id)
        select()
        with mock.patch("zlib_dl.gui.accounts_view.ask_string", return_value="新备注"):
            self.click("accounts", "修改备注")
        self.assertEqual(account.record.name, "新备注")
        select()
        self.click("accounts", "启用/禁用")
        self.assertFalse(account.record.enabled)
        select()
        self.click("accounts", "启用/禁用")
        self.assertTrue(account.record.enabled)
        select()
        self.click("accounts", "刷新状态")
        self._pump(0.3)
        self.assertIn("刷新完成", self.infos.call_args.args[1])
        select()
        self.click("accounts", "测试账户")
        self._pump(0.3)
        self.assertIn("剩余", self.infos.call_args.args[1])
        select()
        self.click("accounts", "重新登录")
        login = self.app._login_dialog_state
        login["fields"]["email"].set("test@example.invalid")
        login["fields"]["password"].set("TEST_PASSWORD")
        login["submit_button"].invoke()
        self._pump(.3)
        self.assertFalse(login["dialog"].winfo_exists())
        select()
        self.click("accounts", "删除账户")
        self.assertEqual(self.ctx.accounts.accounts(), [])
        self.errors.assert_not_called()

    def test_duplicate_dialog_actions_and_format_order_controls(self):
        self.prepare_mocks()
        book = Book(id="123", hash="abc", title="重复书", extension="epub")
        target = os.path.join(self._tmp.name, "duplicate.epub")
        with open(target, "wb") as handle:
            handle.write(b"fixture")
        duplicate = {"title": book.title, "file_path": target}
        for label, expected in (("打开文件", 0), ("打开目录", 0), ("取消", 0), ("仍然重新下载", 1)):
            def choose(text=label):
                dialog = next(w for w in self.root.winfo_children() if w.winfo_class() == "Toplevel")
                next(b for b in self.buttons(dialog) if b.cget("text") == text).invoke()
            self.root.after(0, choose)
            task = self.ctx.downloads.prepare_task(book)
            with mock.patch.object(self.ctx.downloads, "add_book", return_value=(task, duplicate)):
                self.assertEqual(self.app.add_books_to_queue([book]), expected)
            if label == "打开文件":
                self.shell.assert_called_with(target)
            elif label == "打开目录":
                self.shell.assert_called_with(self._tmp.name)
        formats = self.app.setting_format_list
        first = formats.get(0)
        formats.selection_set(0)
        self.click("settings", "↓ 下移")
        self.assertEqual(formats.get(1), first)
        self.click("settings", "↑ 上移")
        self.assertEqual(formats.get(0), first)
        self.click("settings", "移除")
        self.assertNotIn(first, formats.get(0, "end"))
        self.app.setting_format_add.set(first)
        self.click("settings", "添加")
        self.assertEqual(formats.get("end"), first)

    def test_closing_window_discards_delayed_callbacks(self):
        self.prepare_mocks()
        started = threading.Event()
        finish = threading.Event()
        finished = threading.Event()
        callback = mock.Mock()
        def work():
            started.set()
            finish.wait(2)
            finished.set()
            return "late result"
        self.app.run_async(work, on_done=callback, name="延迟回调测试")
        self.assertTrue(started.wait(1))
        self.app._force_exit = True   # 默认为收进托盘，这里测明确退出
        self.app._on_close()
        finish.set()
        self.assertTrue(finished.wait(1))
        self.assertIsNone(self.ctx.downloads.event_sink)
        self.assertIsNone(self.ctx.downloads.queue.event_sink)
        self.assertTrue(self.app.queue.empty())
        callback.assert_not_called()
