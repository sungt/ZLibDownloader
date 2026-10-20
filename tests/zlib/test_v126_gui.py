# -*- coding: utf-8 -*-
"""v1.26.0 界面回归：生成小封面、队列失败原因、豆瓣评分排序与筛选、书库外部工具。"""

from __future__ import annotations

import os
import shutil
import tempfile
import tkinter as tk
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.models import Book, DownloadTask, SearchPage, TaskStatus
from zlib_dl.services import douban

TITLES = (("甲书", "7.2"), ("乙书", "8.9"), ("丙书", "暂无"), ("丁书", None))


def rated_books():
    return [Book(id=str(200 + i), hash="r%d" % i, title=title, author="某", extension="epub")
            for i, (title, _) in enumerate(TITLES)]


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class V126GuiTest(unittest.TestCase):
    setUp_base = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def setUp(self):
        self.setUp_base()
        self.ctx.settings.douban_ratings = False   # 不联网查评分：评分直接写进缓存
        douban.clear_text_cache()
        self.addCleanup(douban.clear_text_cache)
        for title, text in TITLES:
            if text is not None:
                douban.remember_text(douban.rating_key(title, "某"), text)

    def show(self, page):
        self.root.geometry("1024x640")
        self.root.deiconify()
        self.app.show_page(page)
        self._pump(0.2)

    # —— A5 生成小封面 ——

    def test_rows_without_cover_get_generated_title_cover(self):
        from zlib_dl.gui.widgets import cover_initial, title_cover
        self.app._show_search_results(SearchPage(books=rated_books()))
        tree = self.app.search_table.tree
        first, second = tree.get_children()[:2]
        image_a, image_b = tree.item(first, "image"), tree.item(second, "image")
        self.assertTrue(image_a and image_b)
        self.assertNotEqual(str(image_a[0]), str(image_b[0]), "不同首字是不同的小封面")
        self.assertIs(title_cover(tree, "甲书第二版"), title_cover(tree, "《甲》"), "同一首字复用同一张图")
        self.assertEqual(cover_initial("《万历十五年》"), "万")
        self.assertEqual(cover_initial("popper"), "P")
        self.assertIsNone(title_cover(tree, "《》"))

    # —— B1 队列失败原因 ——

    def test_queue_status_column_shows_failure_reason(self):
        self.ctx.downloads.stop(timeout=1)
        task = DownloadTask(id="f1", book_id="1", book_hash="h", title="失败的书", status=TaskStatus.FAILED.value,
                            error_kind="quota", error="今日下载额度已用完")
        self.ctx.downloads.queue.add(task)
        self.show("queue")
        self.assertTrue(self._wait_until(lambda: self.app.queue_table.exists("task-f1")))
        self.assertEqual(self.app.queue_table.tree.set("task-f1", "status"), "额度用完")

    # —— B3 豆瓣评分排序与筛选 ——

    def test_search_rating_sort_and_filter(self):
        self.app._show_search_results(SearchPage(books=rated_books()))
        tree = self.app.search_table.tree
        self.app.search_sort_var.set("豆瓣评分")
        self.app._on_search_sort_changed()
        titles = [tree.set(iid, "title") for iid in tree.get_children()]
        self.assertEqual(titles[:2], ["乙书", "甲书"], "有分的高分在前")
        self.app.search_rating_var.set("豆瓣≥8")
        self.app._apply_search_sort()
        visible = [tree.set(iid, "title") for iid in tree.get_children()]
        self.assertEqual(visible, ["乙书", "丁书"], "已知低分/暂无的收起，还没查到的保留")
        self.assertEqual(self.app._search_rating_hidden, 2)
        self.assertEqual(self.app.snapshot_search()["rating"], "豆瓣≥8", "搜索预设记住评分条件")
        # 评分查到后自动重新筛选
        douban.remember_text(douban.rating_key("丁书", "某"), "6.1")
        self.app._ratings_changed()
        self.assertTrue(self._wait_until(lambda: len(tree.get_children()) == 1, 4))
        # 收起的行不能残留：重新显示结果不报“行已存在”
        self.app._show_search_results(SearchPage(books=rated_books()))
        self.app.search_rating_var.set("豆瓣≥9")
        self.app._apply_search_sort()
        self.assertEqual(tree.get_children(), ())
        self.assertIsNotNone(self.app.search_table._empty_widget, "全部收起时说明原因并给出“评分不限”")
        self.app._clear_search_rating()
        self.assertEqual(len(tree.get_children()), 4)

    def test_newbooks_rating_filter_and_sort(self):
        self.app._show_newbooks(SearchPage(books=rated_books()))
        self.app._newbooks_loaded = True
        tree = self.app.newbooks_table.tree
        self.app.newbooks_rating.set("豆瓣≥7")
        from zlib_dl.gui.newbooks_tools import set_sort
        set_sort(self.app, "豆瓣评分 ↓")
        self.assertTrue(self._wait_until(lambda: len(tree.get_children()) == 3, 4))
        self.assertEqual([tree.set(i, "title") for i in tree.get_children()], ["乙书", "甲书", "丁书"])
        self.assertIn("豆瓣≥7（隐藏 1 本）", self.app.newbooks_filter_summary.value.get())

    def test_library_rating_filter_and_sort(self):
        for i, (title, _) in enumerate(TITLES):
            self.ctx.db.record_download(book_id=str(300 + i), book_hash="l%d" % i, extension="epub", title=title, author="某")
        self.ctx.db.save_douban_rating(douban.rating_key("丁书", "某"), value="9.6", status="found", fetched_at=1.0)
        douban.clear_text_cache()   # 书库直接读 SQLite 缓存，不依赖本次运行是否显示过
        douban.remember_text(douban.rating_key("乙书", "某"), "8.9")
        self.show("library")
        self.app._sort_library_column("douban_rating")
        tree = self.app.library_table.tree
        self.assertTrue(self._wait_until(lambda: tree.get_children() and tree.set(tree.get_children()[0], "title").endswith("丁书"), 4))
        self.app.library_rating.set("豆瓣≥9")
        self.app.refresh_library(1)
        self.assertTrue(self._wait_until(lambda: len(tree.get_children()) == 3, 4),
                        "甲书、丙书评分未知（本次没查到、缓存也没有）先保留，乙书 8.9 不达标收起")
        self.app.reset_library_filters()
        self.assertTrue(self._wait_until(lambda: len(tree.get_children()) == 4, 4))


    # —— C6 外部工具 ——

    def test_manage_external_tools_and_menu_entry(self):
        from zlib_dl.gui.external_tools_view import add_tools_menu, manage_tools_dialog
        dialog = manage_tools_dialog(self.app)
        target = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, target, ignore_errors=True)

        def fill(editor):
            name, kind, path, args, formats = editor._zlib_vars
            name.set("复制到工作目录")
            kind.set("复制到目录")
            path.set(target)
            editor._zlib_ok()
        dialog._zlib_test_edit_hook = fill
        dialog._zlib_edit(None, {"name": "", "kind": "copy", "path": ""})
        self.assertEqual([t["name"] for t in self.ctx.settings.external_tools], ["复制到工作目录"])
        self.assertEqual(self.ctx.config_manager.load().external_tools[0]["path"], target, "立即保存")
        self.assertEqual(len(dialog._zlib_tree.get_children()), 1)
        dialog.destroy()
        book = os.path.join(target, "src.epub")
        with open(book, "wb") as handle:
            handle.write(b"x")
        menu = tk.Menu(self.root, tearoff=False)
        add_tools_menu(self.app, menu, [book])
        add_tools_menu(self.app, menu, [book])   # 复用菜单时不堆积子菜单
        self.assertEqual(menu.entrycget(menu.index("end"), "label"), "外部工具（1）")
        submenu = menu._zlib_tools_menu
        self.assertEqual(len(menu.winfo_children()), 1)
        with mock.patch.object(self.app, "toast") as toast:
            submenu.invoke(0)
        self.assertIn("已复制 1 个文件", toast.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
