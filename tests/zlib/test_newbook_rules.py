# -*- coding: utf-8 -*-
"""v1.30 收录规则：最近收录刷新发现新书时按规则自动挑书。"""

from __future__ import annotations

import os
import unittest
from datetime import date
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl import newbook_rules as rules
from zlib_dl.models import Book, SearchPage, Settings, TaskStatus


def book(i, title, *, author="某人", publisher="", variant="zh-Hant", ext="epub", year="2025"):
    return Book(id=str(i), hash="h%d" % i, title=title, author=author, publisher=publisher,
                language="traditional chinese" if variant == "zh-Hant" else "chinese",
                language_classified=variant, extension=ext, year=year)


class NewbookRulesCoreTest(unittest.TestCase):
    def test_split_and_normalize(self):
        self.assertEqual(rules.split_words("史 政治，社会、史 / x"), ["史", "政治", "社会", "x"])
        rule = rules.normalize_rule({"include": ["历史", "政治"], "action": "bogus", "variants": ["zh-Hant", "en"],
                                     "formats": ["epub", "exe"], "daily_limit": "abc", "year_from": "2020"})
        self.assertEqual(rule["include"], "历史 政治")
        self.assertEqual(rule["action"], "mark", "未知动作退回只标出，不会误下载")
        self.assertEqual(rule["variants"], ["zh-Hant"])
        self.assertEqual(rule["formats"], ["EPUB"])
        self.assertEqual(rule["daily_limit"], rules.DEFAULT_DAILY_LIMIT)
        self.assertEqual(rules.normalize_rule({"daily_limit": 0})["daily_limit"], 0, "填 0 就是不限，不能变回默认值")
        self.assertEqual(rules.normalize_rule({})["daily_limit"], rules.DEFAULT_DAILY_LIMIT)
        self.assertEqual(rule["year_from"], 2020)
        self.assertEqual(rule["name"], "含 历史 政治 · 繁体 · EPUB · 2020 年起", "没写名称按条件命名")
        self.assertEqual(rules.normalize_rules([rule, rule, "x"]), [rule], "去重、丢弃无效项")
        self.assertEqual(Settings.from_dict({"newbook_rules": [rule]}).newbook_rules, [rule])

    def test_matching_conditions(self):
        rule = rules.normalize_rule({"include": "史 政治", "exclude": "穿书 小说", "variants": ["zh-Hant"],
                                     "formats": ["EPUB"], "year_from": 2020})
        self.assertTrue(rules.matches(rule, book(1, "帝國落日：大日本帝國的衰亡史")))
        self.assertTrue(rules.matches(rule, book(2, "共識的終結", publisher="政治大學出版社")), "出版社也算")
        self.assertFalse(rules.matches(rule, book(3, "穿书之政治女王")), "排除词优先")
        self.assertFalse(rules.matches(rule, book(4, "历史决定论的贫困", variant="zh-Hans")), "简繁不符")
        self.assertFalse(rules.matches(rule, book(5, "古代史", ext="pdf")), "格式不符")
        self.assertFalse(rules.matches(rule, book(6, "古代史", year="2018")), "年份太早")
        self.assertFalse(rules.matches(rule, book(7, "古代史", year="")), "限年份时没有年份的不算")
        self.assertFalse(rules.matches(rule, book(8, "灯下尘")), "关键词不含")
        authors = rules.normalize_rule({"authors": "罗志田", "publishers": "中华"})
        self.assertTrue(rules.matches(authors, book(9, "士变", author="罗志田 著", publisher="中华书局")))
        self.assertFalse(rules.matches(authors, book(10, "士变", author="罗志田", publisher="三联")))
        self.assertTrue(rules.matches(rules.normalize_rule({"include": "abc"}), book(11, "The ABC")), "不分大小写")

    def test_first_match_order_and_disabled(self):
        first = rules.normalize_rule({"name": "甲", "include": "史", "enabled": False})
        second = rules.normalize_rule({"name": "乙", "include": "史"})
        self.assertEqual(rules.first_match([first, second], book(1, "通史"))["name"], "乙", "停用的规则不参与")
        self.assertIsNone(rules.first_match([first], book(1, "通史")))

    def test_plan_respects_owned_daily_limit_and_mark_only(self):
        today = date(2026, 11, 3)
        queue_rule = rules.normalize_rule({"id": "q", "include": "史", "action": "planned", "daily_limit": 2,
                                           "today": "2026-11-03", "today_count": 1})
        mark_rule = rules.normalize_rule({"id": "m", "include": "诗", "action": "mark"})
        books = [book(1, "通史一"), book(2, "通史二"), book(3, "通史三"), book(4, "唐诗"), book(5, "无关")]
        to_queue, marked, skipped = rules.plan([queue_rule, mark_rule], books,
                                               owned=lambda b: b.id == "1", today=today)
        self.assertEqual([b.id for b in to_queue["q"]], ["2"], "今天已加 1 本、上限 2：只剩 1 个名额；1 号本地已有")
        self.assertEqual([b.id for b in marked["q"]], ["1", "2", "3"])
        self.assertEqual([b.id for b in marked["m"]], ["4"])
        self.assertNotIn("m", to_queue, "只标出的不入队")
        self.assertEqual({reason for _, reason in skipped}, {"本地已有", "今日已达上限"})
        # 跨天后名额恢复
        self.assertEqual(rules.remaining_today(queue_rule, date(2026, 11, 4)), 2)
        updated = rules.record_added(queue_rule, 1, today)
        self.assertEqual((updated["today_count"], updated["total"]), (2, 1))
        self.assertEqual(rules.remaining_today(updated, today), 0)
        unlimited = rules.normalize_rule({"include": "史", "action": "download", "daily_limit": 0})
        self.assertGreater(rules.remaining_today(unlimited, today), 1000)

    def test_empty_rule_and_describe(self):
        self.assertTrue(rules.is_empty(rules.normalize_rule({"exclude": "小说"})), "只有排除词也算没有条件")
        self.assertFalse(rules.is_empty(rules.normalize_rule({"formats": ["EPUB"]})))
        self.assertEqual(rules.describe(rules.normalize_rule({})), "不限条件")

    def test_searchpage_new_ids_not_cached(self):
        page = SearchPage(books=[book(1, "x")], new_ids=["1"])
        self.assertNotIn("new_ids", page.to_dict(), "缓存里的旧页不能再触发规则")
        self.assertEqual(SearchPage.from_dict(page.to_dict()).new_ids, [])


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class NewbookRulesGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def books(self):
        return [book(1, "帝國落日：大日本帝國的衰亡史"), book(2, "東南亞政治史"), book(3, "穿书女配的政治"),
                book(4, "唐詩選"), book(5, "灯下尘", variant="zh-Hans")]

    def set_rules(self, *items):
        self.ctx.settings.newbook_rules = rules.normalize_rules(list(items))

    def test_new_books_are_queued_by_rule_silently(self):
        self.ctx.downloads.stop(timeout=1)
        self.set_rules({"id": "r1", "name": "繁体史政", "include": "史 政治", "exclude": "穿书",
                        "variants": ["zh-Hant"], "action": "planned"},
                       {"id": "r2", "name": "诗", "include": "詩", "action": "mark"})
        page = SearchPage(books=self.books(), page=1, total_pages=1, new_ids=["1", "2", "3", "4"])
        with mock.patch("tkinter.messagebox.showinfo") as info, mock.patch("tkinter.messagebox.askyesno") as ask:
            added = self.app.apply_newbook_rules(page)
        info.assert_not_called()
        ask.assert_not_called()
        self.assertEqual(added, {"r1": 2})
        tasks = {task.book_id: task for task in self.ctx.downloads.queue.all()}
        self.assertEqual(sorted(tasks), ["1", "2"])
        self.assertTrue(all(task.status == TaskStatus.PLANNED.value for task in tasks.values()), "加入待开始")
        rule = self.ctx.settings.newbook_rules[0]
        self.assertEqual((rule["today_count"], rule["total"]), (2, 2), "记账：今日与累计")
        notice = self.ctx.notices.items()[0]
        self.assertEqual(notice.title, "收录规则加入 2 本")
        self.assertIn("「诗」符合 1 本（只标出）", notice.detail)
        # 同一批再来一次（例如两次刷新间隔很短）：已在队列，不重复加入
        self.assertEqual(self.app.apply_newbook_rules(page), {"r1": 0})
        self.assertEqual(len(self.ctx.downloads.queue.all()), 2)

    def test_only_confirmed_new_books_trigger_and_owned_books_are_skipped(self):
        self.ctx.downloads.stop(timeout=1)
        self.set_rules({"id": "r1", "include": "史", "action": "download"})
        path = os.path.join(self._tmp.name, "已有.epub")
        open(path, "wb").write(b"x")
        self.ctx.db.record_download(book_id="99", book_hash="z", extension="pdf", title="東南亞政治史",
                                    author="某人", file_path=path)
        page = SearchPage(books=self.books(), new_ids=["2"])
        self.assertEqual(self.app.apply_newbook_rules(page), {})
        self.assertEqual(self.ctx.downloads.queue.all(), [], "本地已有其他版本：跳过")
        self.assertEqual(self.app.apply_newbook_rules(SearchPage(books=self.books(), new_ids=[])), {},
                         "第一次刷新 / 翻旧页（没有确认的新书）不触发")
        self.assertEqual(self.app.apply_newbook_rules(SearchPage(books=self.books(), new_ids=["1"])), {"r1": 1})
        task = self.ctx.downloads.queue.all()[0]
        self.assertNotEqual(task.status, TaskStatus.PLANNED.value, "直接下载")

    def test_refresh_runs_rules_and_marks_rows(self):
        self.ctx.downloads.stop(timeout=1)
        self.set_rules({"id": "r1", "name": "繁体史", "include": "史", "variants": ["zh-Hant"], "action": "mark"})
        page = SearchPage(books=self.books(), page=1, total_pages=1, total_items=5, new_ids=["1"], new_count=1,
                          new_titles=["帝國落日"])
        self.app.show_page("newbooks")
        with mock.patch.object(self.ctx.newbooks, "fetch_today", return_value=page):
            self.app.refresh_newbooks(force=True, source="manual")
            self.assertTrue(self._wait_until(lambda: self.app.newbooks_table.tree.get_children(), 4))
        table = self.app.newbooks_table.tree
        iid = next(i for i in table.get_children() if self.app._newbooks_books[i].id == "1")
        self.assertTrue(self._wait_until(lambda: table.set(iid, "status") == "◆ 繁体史", 4), table.set(iid, "status"))
        self.assertIn("rule_match", table.item(iid, "tags"))
        other = next(i for i in table.get_children() if self.app._newbooks_books[i].id == "5")
        self.assertEqual(table.set(other, "status"), "")
        self.assertTrue(any(n.title == "收录规则标出 2 本" for n in self.ctx.notices.items()) or
                        any(n.title.startswith("收录规则标出") for n in self.ctx.notices.items()))
        # 只看符合规则
        self.app.set_newbooks_rule_only(True)
        self.assertTrue(self._wait_until(lambda: len(table.get_children()) == 2, 4), "只剩繁体且含“史”的两本")
        self.assertIn("只看符合规则", self.app.newbooks_filter_summary.value.get())
        self.assertTrue(self.ctx.settings.newbooks_rule_only, "选择会记住")
        self.app.set_newbooks_rule_only(False)
        self.assertTrue(self._wait_until(lambda: len(table.get_children()) == 5, 4))

    def test_rule_editor_creates_and_validates(self):
        self.app._newbooks_raw_page = SearchPage(books=self.books())
        dialog = self.app.edit_newbook_rule(None)
        self._pump(0.05)
        dialog._zlib_vars["include"].set("史")
        dialog._zlib_vars["exclude"].set("穿书")
        dialog._zlib_variants["zh-Hant"].set(True)
        self._pump(0.05)
        self.assertIn("命中 2 本", dialog._zlib_preview.get(), "当前收录页即时预览")
        dialog._zlib_vars["year_from"].set("20x")
        self.assertIn("四位数字", dialog._zlib_message.get())
        dialog._zlib_vars["year_from"].set("")
        dialog._zlib_save()
        saved = self.ctx.settings.newbook_rules
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["action"], "planned", "新建默认加入待开始")
        self.assertEqual(saved[0]["name"], "含 史 · 排除 穿书 · 繁体")
        # 没有条件的规则不能直接下载
        dialog = self.app.edit_newbook_rule(None)
        dialog._zlib_action.set(rules.ACTIONS["download"])
        dialog._zlib_save()
        self.assertIn("不能设为“直接下载”", dialog._zlib_message.get())
        self.assertEqual(len(self.ctx.settings.newbook_rules), 1)
        dialog.destroy()

    def test_rules_dialog_lists_moves_toggles_and_tries_page(self):
        self.set_rules({"id": "a", "name": "甲", "include": "史"}, {"id": "b", "name": "乙", "include": "詩"})
        dialog = self.app.show_newbook_rules()
        table = dialog._zlib_table.tree
        self.assertEqual(list(table.get_children()), ["a", "b"])
        self.assertIs(self.app.show_newbook_rules(), dialog, "重复打开复用同一个窗口")
        table.selection_set("b")
        buttons = {str(w.cget("text")): w for w in dialog.winfo_children()[-1].winfo_children() if hasattr(w, "invoke")}
        buttons["上移"].invoke()
        self.assertEqual([r["id"] for r in self.ctx.settings.newbook_rules], ["b", "a"], "顺序决定优先级")
        table.selection_set("b")
        buttons["启用 / 停用"].invoke()
        self.assertFalse(self.ctx.settings.newbook_rules[0]["enabled"])
        self.assertEqual(table.set("b", "enabled"), "停用")
        self.app._newbooks_raw_page = SearchPage(books=self.books())
        buttons["用当前页试一试"].invoke()
        self.assertIn("5 本中有 2 本符合规则", dialog._zlib_status.get(), "“詩”那条已停用，不算")
        self.assertEqual(self.app.current_page, "newbooks")
        table.selection_set("a")
        with mock.patch("tkinter.messagebox.askyesno", return_value=True):
            buttons["删除"].invoke()
        self.assertEqual([r["id"] for r in self.ctx.settings.newbook_rules], ["b"])
        dialog.destroy()

    def test_entry_points(self):
        from zlib_dl.gui.command_palette import build_commands
        labels = [command.label for command in build_commands(self.app)]
        self.assertTrue(any(label.startswith("收录规则") for label in labels))


if __name__ == "__main__":
    unittest.main()
