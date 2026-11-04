# -*- coding: utf-8 -*-
"""v1.9.0：首页新增当日新增书目、总计下载数量与简体/繁体分布统计。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl import config
from zlib_dl.db import DatabaseManager
from zlib_dl.models import Book, SearchPage


class LanguageClassificationDbTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.db = DatabaseManager(os.path.join(self._tmp.name, "z.db"))
        self._seq = 0

    def tearDown(self):
        self.db.close()
        self._tmp.cleanup()

    def record(self, title, author="", language="chinese", **kwargs):
        self._seq += 1
        self.db.record_download(book_id=str(self._seq), book_hash="h%d" % self._seq, extension="epub",
                                title=title, author=author, language=language, **kwargs)

    def test_downloads_are_classified_and_counted_by_variant(self):
        self.record("我们的书")
        self.record("我們的書")
        self.record("The Book", language="english")
        self.assertEqual(self.db.history_stats(), {"total": 3, "hans": 1, "hant": 1})

    def test_website_language_takes_precedence_over_title_text(self):
        self.record("某本书", language="traditional chinese")
        self.record("某本书", language="chinese")
        stats = self.db.history_stats()
        self.assertEqual((stats["total"], stats["hans"], stats["hant"]), (2, 1, 1))

    def test_explicit_classification_wins_over_title_guess(self):
        self.record("难以判断的书名", language_classified=config.LANGUAGE_ZH_HANT)
        self.record("weird title", language="chinese", language_classified=config.LANGUAGE_ZH_HANS)
        self.assertEqual(self.db.history_stats(), {"total": 2, "hans": 1, "hant": 1})

    def test_backfill_fills_old_rows_once_and_keeps_existing_values(self):
        self.record("我们的书")
        self.record("我們的書")
        self.record("已归类", language_classified=config.LANGUAGE_ZH_HANT)
        with self.db._conn:
            # 模拟旧版本下载、还没有归类列值的记录；已归类的行保持不变
            self.db._conn.execute("UPDATE history SET language_classified='' WHERE book_id IN ('1','2')")
            self.db._conn.execute("UPDATE downloads SET language_classified='' WHERE book_id IN ('1','2')")
        changed = self.db.backfill_language_classified()
        self.assertEqual(changed, 4, "书库 2 条 + 历史 2 条")
        self.assertEqual(self.db.backfill_language_classified(), 0, "回补过的不再重复统计")
        stats = self.db.history_stats()
        self.assertEqual((stats["total"], stats["hans"], stats["hant"]), (3, 1, 2))


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 tkinter 与图形显示环境")
class HomeStatsGuiTest(unittest.TestCase):
    setUp = gui_fixture.GuiSmokeTest.setUp
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def test_home_cards_show_new_books_and_language_breakdown(self):
        for key in ("today_new_books", "total_downloads", "hans_downloads", "hant_downloads"):
            self.assertIn(key, self.app.home_cards, "首页应有统计卡片 " + key)
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="我们的书", author="作者")
        self.ctx.db.record_download(book_id="2", book_hash="b", extension="epub", title="我們的書", author="作者")
        self.ctx.db.record_newbook_refresh(
            refreshed_at=time.time(), source="manual", books=[Book(id="7", hash="n7", title="新书")],
            new_ids={"7"}, year_from=2025, year_to=2026, languages=["chinese"], wanted=config.LANGUAGE_ALL)
        self.app.show_page("home")
        self.app._refresh_home_cards()
        self.assertEqual(self.app.home_cards["today_new_books"].cget("text"), "1")
        self.assertEqual(self.app.home_cards["total_downloads"].cget("text"), "2")
        self.assertEqual(self.app.home_cards["hans_downloads"].cget("text"), "1")
        self.assertEqual(self.app.home_cards["hant_downloads"].cget("text"), "1")

    def test_download_cards_jump_to_history_and_new_books_opens_records(self):
        self.app.show_page("home")
        self.root.deiconify()
        self.app.home_stats_toggle.invoke()
        self._pump(.05)
        self.app.home_card_frames["hant_downloads"].event_generate("<Button-1>")
        self._pump(0.05)
        self.assertEqual(self.app.current_page, "history")
        self.app.show_page("home")
        self.app.home_card_frames["today_new_books"].event_generate("<Button-1>")
        self._pump(0.1)
        self.assertTrue(self.app._refresh_log_dialog["dialog"].winfo_exists())

    def test_prepare_task_keeps_the_classified_language(self):
        task = self.ctx.downloads.prepare_task(Book(id="1", hash="h", title="我们的书", language="chinese",
                                                    language_classified=config.LANGUAGE_ZH_HANT))
        self.assertEqual(task.language_classified, config.LANGUAGE_ZH_HANT)

    def test_home_tables_show_file_size_column(self):
        """首页两张表都要有“大小”列（真实反馈：以前只能看到书名、看不到文件大小）。"""
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书一", author="作者",
                                    filesize=1024 * 1024)
        self.app.show_page("home")
        self.app._refresh_home_recent()
        row = next(iter(self.app.home_recent_table.tree.get_children()))
        self.assertEqual(self.app.home_recent_table.tree.set(row, "size"), "1.00 MB")

        books = [Book(id="7", hash="n7", title="新书", author="作者", extension="pdf", filesize=2 * 1024 * 1024)]
        with mock.patch.object(self.ctx.newbooks, "fetch_today",
                               return_value=SearchPage(books=books, page=1, total_pages=1, total_items=1)):
            self.app._refresh_home_newbooks()
            self.assertTrue(self._wait_until(lambda: self.app.home_new_table.tree.get_children()))
        self.assertEqual(self.app.home_new_table.tree.set("hn-7-n7", "size"), "2.00 MB")

    def test_remaining_card_has_soft_quota_bar(self):
        """剩余额度卡片：>50 绿、10–50 黄、<10 红，颜色取自色板里的柔和色。"""
        from zlib_dl.gui import theme
        from zlib_dl.gui.home_view import quota_bar_color, quota_bar_ratio

        self.app.show_page("home")
        canvas = getattr(self.app.home_card_frames["remaining"], "bar_canvas", None)
        self.assertIsNotNone(canvas, "“账户剩余额度”卡片应有进度条")
        self.assertEqual(quota_bar_color(68), "quota_ok")
        self.assertEqual(quota_bar_color(30), "quota_low")
        self.assertEqual(quota_bar_color(5), "quota_danger")
        self.assertAlmostEqual(quota_bar_ratio(68, 100), 0.68)
        self.assertAlmostEqual(quota_bar_ratio(68, 0), 0.68, msg="额度上限未知时按 100 的刻度")

        self.app._quota_bar_values = (68, 100)
        self.app._render_home_quota_bar()
        items = canvas.find_all()
        self.assertEqual(len(items), 2, "应有一条灰色轨道和一条彩色填充")
        self.assertEqual(canvas.itemcget(items[1], "fill"), theme.PALETTE["quota_ok"])
        self.app._quota_bar_values = (30, 100)
        self.app._render_home_quota_bar()
        self.assertEqual(canvas.itemcget(canvas.find_all()[1], "fill"), theme.PALETTE["quota_low"])
        self.app._quota_bar_values = (0, 100)
        self.app._render_home_quota_bar()
        self.assertEqual(len(canvas.find_all()), 1, "额度为 0 时只留灰色轨道")

        # 深色主题下也要换成相应的柔和色
        theme.apply_palette("dark")
        try:
            self.app._quota_bar_values = (68, 100)
            self.app._render_home_quota_bar()
            self.assertEqual(canvas.cget("bg"), theme.PALETTE["surface"])
            self.assertEqual(canvas.itemcget(canvas.find_all()[1], "fill"), theme.PALETTE["quota_ok"])
        finally:
            theme.apply_palette("light")
            self.app._render_home_quota_bar()

    def test_unknown_quota_triggers_background_probe(self):
        """额度未知时后台自动补刷：卡面从“未知”变成数字，且不需要用户手动刷新。"""
        from zlib_dl.models import AccountStatus
        self.app.show_page("home")

        # 造一个“额度未知”的账户：跨天重置后就是这个样子
        account = self.ctx.accounts.add_account(name="测试账户", cookies={"remix_userid": "1", "remix_userkey": "K"},
                                                auto_refresh=False)
        account.record.downloads_remaining = -1
        account.record.downloads_today = 3
        account.record.downloads_limit = 10
        account.set_status(AccountStatus.OK)
        self.ctx.accounts.save()
        self.app._refresh_home_cards()
        self.assertEqual(self.app.home_cards["remaining"].cget("text"), "未知")

        # 补刷动作应该只点名这个账户去问网站
        calls = []

        def fake_refresh_all(*, force=True, only_enabled=True, max_workers=4, ids=None):
            calls.append(list(ids or []))
            account.record.downloads_remaining = 7
            account.record.quota_refreshed_at = "2026-11-04 10:30:00"
            return {account.record.id: "正常"}

        with mock.patch.object(self.ctx.accounts, "refresh_all", side_effect=fake_refresh_all):
            self.app._quota_probe_tick()
            self.assertTrue(self._wait_until(lambda: calls), "到点后应发起一次后台补刷")
            self.assertEqual(calls[0], [account.record.id], "只补刷额度未知的账户")

        self.assertTrue(self._wait_until(
            lambda: self.app.home_cards["remaining"].cget("text") == "7"),
            "补刷成功后首页应显示真实剩余额度，而不是停在“未知”")

    def test_unknown_quota_caption_says_it_is_refreshing(self):
        """额度未知时卡片下方要说明正在做什么，别让“未知”看着像卡住了。"""
        self.app.show_page("home")
        self.app._quota_probe_running = True
        try:
            caption = self.app._home_quota_caption({"remaining": -1, "account_today": 3})
            self.assertIn("刷新", caption)
        finally:
            self.app._quota_probe_running = False

    def test_probe_survives_failure_and_keeps_polling(self):
        """补刷失败不能让定时器停掉：要退避后继续重试，否则额度会永远停在未知。"""
        from zlib_dl.models import AccountStatus
        self.app.show_page("home")
        account = self.ctx.accounts.add_account(name="测试账户", cookies={"remix_userid": "1", "remix_userkey": "K"},
                                                auto_refresh=False)
        account.record.downloads_remaining = -1
        account.set_status(AccountStatus.OK)
        self.ctx.accounts.save()
        with mock.patch.object(self.ctx.accounts, "refresh_all", return_value={}, side_effect=None) as refresh:
            self.app._quota_probe_failures = 0
            self.app._quota_probe_tick()
            self.assertTrue(self._wait_until(lambda: refresh.called))
            self.assertTrue(self._wait_until(lambda: self.app._after_quota_probe),
                            "失败后也要重新排一次检查")
            self.assertGreater(self.app._quota_probe_delay, self.app.QUOTA_UNKNOWN_RETRY_MS,
                               "连续失败应退避，别每 10 秒打一次网站")


if __name__ == "__main__":
    unittest.main()


class LibraryStatsCacheTest(unittest.TestCase):
    """首页统计缓存：状态栏每秒轮询不能再每秒查一遍 SQLite（history_stats 是全表 COUNT）。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        from zlib_dl.context import AppContext
        from zlib_dl.models import Settings
        from zlib_dl.storage import AppPaths
        self.paths = AppPaths(root=self._tmp.name).ensure()
        self.ctx = AppContext(paths=self.paths, enable_logging=False,
                              settings=Settings(auto_detect_domain=False, refresh_quota_on_start=False))

    def tearDown(self):
        try:
            self.ctx.close()
        except Exception:
            pass
        self._tmp.cleanup()

    def test_repeated_reads_hit_cache_until_data_changes(self):
        from unittest import mock
        with mock.patch.object(self.ctx.db, "history_stats", wraps=self.ctx.db.history_stats) as stats:
            first = self.ctx.library_stats()
            for _ in range(5):
                self.assertEqual(self.ctx.library_stats(), first)
            self.assertEqual(stats.call_count, 1, "没有写入时不应重复查询")
            self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="")
            after = self.ctx.library_stats()
            self.assertEqual(stats.call_count, 2, "写入后应重算一次")
            self.assertEqual(after["total"], first["total"] + 1)

    def test_revision_bumps_on_every_write_path_that_affects_stats(self):
        before = self.ctx.db.revision()
        self.ctx.db.record_download(book_id="1", book_hash="a", extension="epub", title="书", author="")
        self.assertGreater(self.ctx.db.revision(), before, "新增下载应让版本号前进")
        before = self.ctx.db.revision()
        self.ctx.db.delete_history(1)
        self.assertGreater(self.ctx.db.revision(), before, "删除历史应让版本号前进")
        before = self.ctx.db.revision()
        self.ctx.db.clear_history()
        self.assertGreater(self.ctx.db.revision(), before, "清空历史应让版本号前进")

    def test_history_language_index_exists_for_fast_stats(self):
        """覆盖索引让 history_stats 的 COUNT 走索引而不是全表扫描。"""
        indexes = {row[1] for row in self.ctx.db._conn.execute("PRAGMA index_list(history)")}
        self.assertIn("idx_history_lang", indexes)

    def test_validate_history_dates_reports_format_without_querying(self):
        with self.assertRaises(ValueError):
            self.ctx.db.validate_history_dates("2026-10-07", "2026-10-01")
        with self.assertRaises(ValueError):
            self.ctx.db.validate_history_dates("2026/10/07", "")
        self.ctx.db.validate_history_dates("2026-10-01", "2026-10-07")   # 合法不抛
