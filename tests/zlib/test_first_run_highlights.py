# -*- coding: utf-8 -*-
"""首启向导、更新亮点、可点击完成通知与空状态主操作按钮（面板 G）。"""
from __future__ import annotations

import os
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from tests.zlib.test_queue_visuals import make_task
from zlib_dl import config
from zlib_dl.models import TaskStatus


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class FirstRunHighlightsGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def show(self, page):
        self.app.show_page(page)
        self.root.geometry("1280x820")
        self.root.deiconify()
        self._pump(.12)

    # —— 首次启动向导 ——

    def test_first_run_wizard_saves_directory_and_searches(self):
        wizard = self.app.show_first_run_wizard()
        self.assertTrue(wizard.window.winfo_exists())
        self.assertEqual(wizard.step, 0)
        self.assertEqual(str(wizard.back_button.cget("state")), "disabled")
        target = os.path.join(self._tmp.name, "my-books")
        wizard.dir_var.set(target)
        wizard.next_step()
        self.assertEqual(wizard.step, 1)
        self.assertEqual(self.ctx.settings.download_dir, target)
        self.assertTrue(os.path.isdir(target))
        with mock.patch.object(self.app, "add_account_dialog") as add:
            wizard.add_account()
            add.assert_called_once()
        wizard.next_step()
        self.assertEqual(wizard.step, 2)
        wizard.previous_step()
        self.assertEqual(wizard.step, 1)
        wizard.next_step()
        wizard.query_var.set("Python")
        with mock.patch.object(self.ctx.accounts, "count", return_value=1), \
                mock.patch.object(self.app, "do_search") as search:
            wizard.search_now()
            search.assert_called_once_with(1)
        self.assertEqual(self.app.current_page, "search")
        self.assertEqual(self.app.search_var.get(), "Python")
        self.assertTrue(self.ctx.settings.first_run_done)
        self.assertTrue(self.ctx.config_manager.load(force=True).first_run_done, "跳过/完成状态要落盘")

    def test_first_run_wizard_skip_marks_done_and_reopen_reuses_window(self):
        wizard = self.app.show_first_run_wizard()
        same = self.app.show_first_run_wizard()
        self.assertIs(same, wizard, "重复调用只置顶同一个向导")
        wizard.skip()
        self.assertTrue(wizard.closed)
        self.assertTrue(self.ctx.settings.first_run_done)
        self.assertFalse(wizard.window.winfo_exists())

    def test_first_run_wizard_search_requires_account(self):
        wizard = self.app.show_first_run_wizard()
        wizard.step = len(wizard.STEPS) - 1
        wizard._refresh()
        with mock.patch.object(self.ctx.accounts, "count", return_value=0), \
                mock.patch("tkinter.messagebox.showinfo") as info:
            wizard.search_now()
        info.assert_called_once()
        self.assertEqual(self.app.current_page, "accounts")
        self.assertTrue(self.ctx.settings.first_run_done)

    def test_normal_context_does_not_auto_open_startup_dialogs(self):
        # 测试注入 settings 时两个启动弹窗都必须关闭（真实升级/首装由 AppContext 标记）
        self.assertFalse(getattr(self.ctx, "first_run", False))
        self.assertFalse(getattr(self.ctx, "settings_loaded_from_disk", False))

    # —— 本次更新亮点 ——

    def test_release_highlights_dialog_marks_seen_version(self):
        from zlib_dl.gui.highlights import highlights_for, show_release_highlights
        self.assertEqual(self.ctx.settings.seen_version, "")
        window = self.app.show_release_highlights()
        self.assertIsNotNone(window)
        self.assertTrue(window.winfo_exists())
        self.assertEqual(window.title(), "本次更新亮点")
        self.assertEqual(self.ctx.settings.seen_version, config.APP_VERSION)
        self.assertEqual(self.ctx.config_manager.load(force=True).seen_version, config.APP_VERSION)
        self.assertTrue(highlights_for(config.APP_VERSION), "当前版本要配置亮点文案")
        self.assertEqual(highlights_for("9.9.9"), [])
        self.assertIsNone(show_release_highlights(self.app, "9.9.9"), "无亮点版本静默跳过")
        window.destroy()

    # —— 完成通知可点击 ——

    def test_completion_balloon_click_reveals_file(self):
        self.ctx.update_settings(system_notifications=True)
        path = os.path.join(self._tmp.name, "book.epub")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("x")
        task = make_task(1, status=TaskStatus.COMPLETED.value, file_path=path, title="书一")
        with mock.patch.object(self.app, "reveal_file") as reveal:
            self.app._notify_download_complete(task)
            self.assertEqual(self.app.tray.notifications[-1][0], "ZLibrary 下载完成")
            self.app.tray.push("balloon_click")
            self.assertTrue(self._wait_until(lambda: reveal.called), "点击完成气泡应定位到文件")
            reveal.assert_called_once_with(path)

    def test_completion_balloon_click_falls_back_to_download_dir(self):
        self.ctx.update_settings(system_notifications=True, download_dir=self._tmp.name)
        task = make_task(2, status=TaskStatus.COMPLETED.value,
                         file_path=os.path.join(self._tmp.name, "moved-away.epub"))
        with mock.patch.object(self.app, "open_directory") as open_dir:
            self.app._notify_download_complete(task)
            self.app.tray.push("balloon_click")
            self.assertTrue(self._wait_until(lambda: open_dir.called))
            open_dir.assert_called_once_with(self._tmp.name)

    def test_balloon_click_without_action_restores_window(self):
        with mock.patch.object(self.app, "restore_from_tray") as restore:
            self.app.tray.push("balloon_click")
            self.assertTrue(self._wait_until(lambda: restore.called))

    def test_newbooks_balloon_click_opens_newbooks_page(self):
        from zlib_dl.models import SearchPage
        page = SearchPage(new_count=2, new_titles=["甲", "乙"])
        with mock.patch.object(self.app, "restore_from_tray") as restore:
            self.app._notify_newbooks_found(page)
            self.app.tray.push("balloon_click")
            self.assertTrue(self._wait_until(lambda: self.app.current_page == "newbooks"))
            restore.assert_called_once()

    # —— 空状态主操作按钮 ——

    def test_main_empty_states_have_primary_action(self):
        cases = [("history", "history_table", "去搜索"),
                 ("notices", "notices_table", "去搜索"),
                 ("search", "search_table", "输入关键词")]
        for page, attr, label in cases:
            self.show(page)
            table = getattr(self.app, attr)
            self.assertIsNotNone(table._empty_action, page)
            self.assertEqual(table._empty_action[0], label)
        self.show("history")
        self.app.history_table._empty_action[1]()
        self.assertEqual(self.app.current_page, "search")

    def test_empty_action_buttons_hidden_once_rows_exist(self):
        self.show("notices")
        self.ctx.notices.add("complete", "书一", "EPUB")
        self.app.refresh_notices()
        self._pump(.1)
        self.assertGreater(len(self.app.notices_table.tree.get_children()), 0)
        self.app.notices_table._update_empty()
        self.assertTrue(self.app.notices_table._empty_widget is None
                        or not self.app.notices_table._empty_widget.winfo_ismapped())


if __name__ == "__main__":
    unittest.main()
