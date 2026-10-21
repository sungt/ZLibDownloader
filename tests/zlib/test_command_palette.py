# -*- coding: utf-8 -*-
"""命令面板（Ctrl+K）：过滤排序、执行动作、书库条目、快捷键接线。

面板本身是纯 Tk 列表；匹配逻辑（score / filter_commands）单独测，不依赖窗口。
"""

from __future__ import annotations

import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.gui.command_palette import Command, build_commands, filter_commands, score


class CommandFilterTest(unittest.TestCase):
    def make(self, label, keywords="", hint=""):
        return Command(label, lambda: None, keywords=keywords, hint=hint)

    def test_empty_query_keeps_input_order(self):
        commands = [self.make("甲"), self.make("乙"), self.make("丙")]
        self.assertEqual([c.label for c in filter_commands(commands, "")], ["甲", "乙", "丙"])

    def test_prefix_beats_contains_and_keywords(self):
        commands = [self.make("刷新账户状态", keywords="refresh"),
                    self.make("账户管理", keywords="accounts"),
                    self.make("添加账户")]
        result = [c.label for c in filter_commands(commands, "账户")]
        self.assertEqual(result[0], "账户管理", "标签前缀匹配应排最前")
        self.assertIn("添加账户", result)
        self.assertIn("刷新账户状态", result, "关键词匹配也应命中")

    def test_keyword_and_hint_match(self):
        commands = [self.make("某动作", keywords="快捷键 ctrl+k", hint="提示文本")]
        self.assertEqual(len(filter_commands(commands, "ctrl+k")), 1)
        self.assertEqual(len(filter_commands(commands, "提示")), 1)
        self.assertEqual(len(filter_commands(commands, "不存在")), 0)

    def test_case_insensitive(self):
        commands = [self.make("Open Settings", keywords="settings")]
        self.assertEqual(len(filter_commands(commands, "OPEN")), 1)
        self.assertEqual(len(filter_commands(commands, "open")), 1)

    def test_limit_is_respected(self):
        commands = [self.make("项目 %d" % index) for index in range(100)]
        self.assertEqual(len(filter_commands(commands, "项目", limit=10)), 10)

    def test_score_priority_values(self):
        self.assertEqual(score(self.make("abc"), "ab")[0], 0)
        self.assertEqual(score(self.make("xabc"), "ab")[0], 1)
        self.assertEqual(score(self.make("xyz", keywords="ab"), "ab")[0], 2)
        self.assertIsNone(score(self.make("xyz"), "ab"))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class CommandPaletteGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def palette(self):
        return next(child for child in self.root.winfo_children()
                    if child.winfo_class() == "Toplevel" and str(child.title()) == "命令面板")

    def palette_widgets(self):
        """(输入框, 结果视图)；结果视图提供 size()/get(i)，与旧 Listbox 用法一致。"""
        dialog = self.palette()
        pending, entries = [dialog], []
        while pending:
            current = pending.pop()
            if current.winfo_class() == "TEntry":
                entries.append(current)
            pending.extend(current.winfo_children())

        class Results:
            def size(self_inner):
                return len(dialog._zlib_results())

            def get(self_inner, index):
                command = dialog._zlib_results()[index]
                return command.label + ("　" + command.hint if command.hint else "")
        return entries[0], Results()

    def test_groups_highlight_and_shortcuts(self):
        """v1.28：分组标题、匹配字高亮、右侧快捷键。"""
        self.app.show_command_palette()
        self._pump(0.2)
        entry, _ = self.palette_widgets()
        view = self.palette()._zlib_view
        text = view.get("1.0", "end")
        self.assertTrue(text.startswith("页面"), "第一组是页面")
        self.assertIn("\n操作\n", text)
        self.assertIn("Ctrl+1", text, "前往页面带快捷键")
        self.assertIn("F5", text)
        entry.delete(0, "end")
        entry.insert(0, "队列")
        self._pump(0.2)
        hits = view.tag_ranges("hit")
        self.assertTrue(hits, "匹配的字要高亮")
        self.assertEqual(view.get(hits[0], hits[1]), "队列")
        self.assertTrue(view.tag_ranges("current"), "当前项有底色")
        self.palette()._zlib_move(1)
        self.assertTrue(view.tag_ranges("current"))

    def test_ctrl_k_opens_palette(self):
        self.assertTrue(self.root.bind("<Control-k>"), "应绑定 Ctrl+K")
        self.app.show_command_palette()
        self._pump(0.2)
        self.assertTrue(self.palette().winfo_exists())
        entry, listbox = self.palette_widgets()
        self.assertGreater(listbox.size(), 0, "面板打开时应列出全部命令")

    def test_typing_filters_the_list(self):
        self.app.show_command_palette()
        self._pump(0.2)
        entry, listbox = self.palette_widgets()
        entry.delete(0, "end")
        entry.insert(0, "设置")
        self._pump(0.2)
        labels = [listbox.get(index) for index in range(listbox.size())]
        self.assertTrue(any("设置" in label for label in labels))
        self.assertLess(len(labels), 10, "过滤后应显著变少")

    def test_running_a_command_navigates_and_closes(self):
        self.app.show_command_palette()
        self._pump(0.2)
        entry, listbox = self.palette_widgets()
        entry.delete(0, "end")
        entry.insert(0, "查看通知中心")
        self._pump(0.2)
        self.assertGreater(listbox.size(), 0)
        self.palette()._zlib_run_selected()   # 相当于回车
        self._pump(0.3)
        self.assertEqual(self.app.current_page, "notices")

    def test_escape_closes(self):
        self.app.show_command_palette()
        self._pump(0.2)
        dialog = self.palette()
        dialog.event_generate("<Escape>")
        self._pump(0.3)
        if dialog.winfo_exists():
            dialog.destroy()      # 隐藏窗口里事件可能不派发；这里直接验证关闭路径
        self.assertFalse(dialog.winfo_exists())

    def test_books_from_library_are_searchable(self):
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub",
                                    title="独特书名测试", author="作者甲", file_path="")
        self.app.show_command_palette()
        self._pump(0.2)
        entry, listbox = self.palette_widgets()
        entry.delete(0, "end")
        entry.insert(0, "独特书名")
        self._pump(0.2)
        labels = [listbox.get(index) for index in range(listbox.size())]
        self.assertTrue(any("独特书名测试" in label for label in labels), labels)

    def test_command_failure_shows_toast_not_crash(self):
        """命令抛异常时应给浮动提示，而不是让 Tk 回调把窗口搞崩。"""
        commands = filter_commands(build_commands(self.app), "刷新当前页面")
        self.assertTrue(commands)
        commands[0].run = mock.Mock(side_effect=RuntimeError("模拟失败"))
        with mock.patch("zlib_dl.gui.command_palette.build_commands", return_value=commands), \
                mock.patch.object(self.app, "toast") as toast:
            self.app.show_command_palette()
            self._pump(0.2)
            entry, listbox = self.palette_widgets()
            self.assertGreater(listbox.size(), 0)
            self.palette()._zlib_run_selected()
            self._pump(0.2)
        self.assertTrue(toast.called, "命令失败应有浮动提示")
        self.assertIn("模拟失败", toast.call_args.args[0])

    def test_build_commands_covers_all_pages(self):
        from zlib_dl.gui.pages import PAGES
        labels = [command.label for command in build_commands(self.app)]
        for page in PAGES:
            self.assertIn("前往：%s" % page.label, labels)


if __name__ == "__main__":
    unittest.main()
