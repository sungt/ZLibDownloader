# -*- coding: utf-8 -*-
"""v1.28.0 核心逻辑（不依赖 Tk）：剪贴板识别、命令面板匹配高亮与分组。"""

from __future__ import annotations

import unittest

from zlib_dl.paste_detect import classify


class PasteDetectTest(unittest.TestCase):
    def test_book_links(self):
        text = "https://z-lib.gd/book/123/abcdef\nhttps://z-lib.gd/book/456/0123ab/书名.html"
        self.assertEqual(classify(text), ("links", 2))

    def test_isbn_lists_even_with_bad_check_digits(self):
        self.assertEqual(classify("9787108009821\n978-7-5495-1234-5")[0], "isbn", "校验位错的交给查找窗口指出")
        self.assertEqual(classify("ISBN 978-0-306-40615-7, 7108009821"), ("isbn", 1))

    def test_titles_and_single_query(self):
        self.assertEqual(classify("万历十五年 / 黄仁宇\n士变\n1984"), ("titles", 3), "书名里有数字也不当 ISBN")
        self.assertEqual(classify("  三体 2008  "), ("query", 1))
        self.assertEqual(classify(""), ("", 0))
        self.assertEqual(classify("字" * 300), ("", 0), "一大段文字不当书名")


class PaletteMatchTest(unittest.TestCase):
    def test_spans_and_groups(self):
        from zlib_dl.gui.command_palette import Command, grouped, match_spans
        self.assertEqual(match_spans("前往：下载队列", "队列"), [(5, 7)])
        self.assertEqual(match_spans("前往：下载队列", "下列"), [(3, 4), (6, 7)], "不连续时逐字高亮")
        self.assertEqual(match_spans("设置", "xyz"), [])
        items = [Command("书库：甲", lambda: None, group="书库"), Command("前往：首页", lambda: None, group="页面"),
                 Command("刷新", lambda: None)]
        self.assertEqual([g for g, _ in grouped(items)], ["页面", "操作", "书库"])



def make_epub(path, *, chapters=4, toc=True, cover=True, notes="linked", text="這是繁體的書，學習與為們說國。",
              images_only=False):
    import zipfile
    manifest = ['<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>']
    if cover:
        manifest.append('<item id="cover" href="images/cover.jpg" media-type="image/jpeg" properties="cover-image"/>')
    spine, files = [], {}
    for index in range(chapters):
        name = "c%d.xhtml" % index
        manifest.append('<item id="c%d" href="%s" media-type="application/xhtml+xml"/>' % (index, name))
        spine.append('<itemref idref="c%d"/>' % index)
        if images_only:
            body = '<img src="images/p%d.jpg"/>' % index
        elif notes == "linked":
            body = "<p>%s</p>" % (text * 20) + "".join('<a epub:type="noteref" href="#n%d">[%d]</a>' % (i, i) for i in range(3))
        elif notes == "plain":
            body = "<p>%s [1] [2] ① ②</p>" % (text * 20)
        else:
            body = "<p>%s</p>" % (text * 20)
        files["EPUB/" + name] = '<html xmlns="http://www.w3.org/1999/xhtml"><body>%s</body></html>' % body
    links = "".join('<li><a href="c%d.xhtml">第%d章</a></li>' % (i, i) for i in range(chapters if toc else 1))
    files.update({
        "mimetype": "application/epub+zip",
        "META-INF/container.xml": '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles><rootfile full-path="EPUB/content.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
        "EPUB/content.opf": '<package xmlns="http://www.idpf.org/2007/opf" version="3.0"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>书</dc:title></metadata><manifest>%s</manifest><spine>%s</spine></package>' % ("".join(manifest), "".join(spine)),
        "EPUB/nav.xhtml": '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol>%s</ol></nav></body></html>' % links,
    })
    if cover:
        files["EPUB/images/cover.jpg"] = "jpg"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content.encode("utf-8"))
    return path


class EpubQualityTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)

    def path(self, name):
        import os
        return os.path.join(self._tmp.name, name)

    def test_good_traditional_base_with_linked_notes(self):
        from zlib_dl import epub_quality as q
        result = q.analyze_epub(make_epub(self.path("a.epub")))
        self.assertEqual(result["toc"], 4)
        self.assertTrue(result["cover"])
        self.assertEqual(result["notes_linked"], 12)
        for label in (q.GOOD_BASE, q.LABEL_TOC, q.LABEL_COVER, q.LABEL_NOTES_LINKED, q.LABEL_TRADITIONAL):
            self.assertIn(label, result["labels"])
        text = q.summary(q.dumps(result))
        self.assertTrue(text.startswith("适合精排 · 繁体 · 目录 4"), text)
        self.assertTrue(q.matches(q.dumps(result), q.LABEL_TRADITIONAL))
        self.assertFalse(q.matches(q.dumps(result), q.LABEL_SCAN))
        self.assertTrue(q.matches("", "未检查"))

    def test_problems_are_labelled(self):
        from zlib_dl import epub_quality as q
        result = q.analyze_epub(make_epub(self.path("b.epub"), toc=False, cover=False, notes="plain",
                                          text="这是简体的书，学习与为们说国。"))
        self.assertEqual(result["labels"][:3], [q.LABEL_NO_TOC, q.LABEL_NO_COVER, q.LABEL_NOTES_PLAIN])
        self.assertIn(q.LABEL_SIMPLIFIED, result["labels"])
        self.assertNotIn(q.GOOD_BASE, result["labels"])
        scan = q.analyze_epub(make_epub(self.path("c.epub"), images_only=True))
        self.assertIn(q.LABEL_SCAN, scan["labels"])
        self.assertIn("扫描版", "\n".join(q.detail_lines(scan)))

    def test_library_filter_by_quality(self):
        import os
        from zlib_dl import epub_quality as q
        from zlib_dl.db import DatabaseManager
        db = DatabaseManager(self.path("t.db"))
        self.addCleanup(db.close)
        for index in range(3):
            db.record_download(book_id=str(index), book_hash="h", extension="epub", title="书%d" % index, author="某",
                               file_path=self.path("%d.epub" % index))
        records, _ = db.library(limit=10)
        by_title = {r["title"]: r for r in records}
        db.set_quality(by_title["书0"]["id"], q.dumps({"labels": [q.GOOD_BASE, q.LABEL_TRADITIONAL]}))
        self.assertEqual(db.set_quality_for_file(self.path("1.epub"), q.dumps({"labels": [q.LABEL_SCAN]})), 1)
        self.assertEqual([r["title"] for r in db.library(quality=q.GOOD_BASE)[0]], ["书0"])
        self.assertEqual([r["title"] for r in db.library(quality=q.LABEL_SCAN)[0]], ["书1"])
        self.assertEqual([r["title"] for r in db.library(quality="未检查")[0]], ["书2"])



class QuotaPlanTest(unittest.TestCase):
    def account(self, *, limit=10, today=0, remaining=-1, status=None, enabled=True, session=True):
        from types import SimpleNamespace
        from zlib_dl.models import AccountStatus
        record = SimpleNamespace(enabled=enabled, downloads_limit=limit, downloads_today=today, downloads_remaining=remaining)
        return SimpleNamespace(record=record, status=status or AccountStatus.OK, has_session=session)

    def tasks(self, count, status="waiting"):
        from zlib_dl.models import DownloadTask
        return [DownloadTask(id=str(i), status=status) for i in range(count)]

    def test_known_quota_and_days(self):
        from datetime import date
        from zlib_dl.models import AccountStatus
        from zlib_dl.quota_plan import plan
        accounts = [self.account(limit=10, today=4, remaining=6), self.account(limit=10, today=10, remaining=0,
                                                                             status=AccountStatus.QUOTA_EXHAUSTED),
                    self.account(status=AccountStatus.SESSION_EXPIRED), self.account(enabled=False)]
        result = plan(accounts, self.tasks(35) + self.tasks(5, "completed"), today=date(2026, 10, 21))
        self.assertEqual((result.accounts, result.remaining_today, result.daily_capacity, result.pending), (2, 6, 20, 35))
        self.assertEqual(result.days_left, 2)
        self.assertEqual(result.finish_date, date(2026, 10, 23))
        self.assertIn("预计 2 天后（10-23）下完", result.text())
        self.assertEqual(result.short(), "队列 35 本 · 2 天下完")
        self.assertFalse(result.estimated)

    def test_unknown_quota_is_estimated_and_today_is_enough(self):
        from zlib_dl.quota_plan import plan
        result = plan([self.account(limit=0, today=2, remaining=-1)], self.tasks(3))
        self.assertTrue(result.estimated)
        self.assertEqual(result.remaining_today, 8)
        self.assertIn("今天就能下完", result.text())
        self.assertIn("约", result.text())
        self.assertEqual(plan([], self.tasks(3)).text(), "还没有可用账户，无法规划额度")
        self.assertEqual(plan([self.account(remaining=5, today=5)], []).short(), "")


class DownloadReportTest(unittest.TestCase):
    def test_report_groups_months_formats_people(self):
        import os
        import tempfile
        from datetime import date
        from zlib_dl.db import DatabaseManager
        from zlib_dl.gui.stats_view import fill_months, since_for
        with tempfile.TemporaryDirectory() as folder:
            db = DatabaseManager(os.path.join(folder, "t.db"))
            try:
                rows = [("甲", "罗志田 著", "中华书局", "epub", "2026-08-03"), ("乙", "罗志田; 某人", "中华书局", "pdf", "2026-08-20"),
                        ("丙", "黄仁宇", "", "epub", "2026-10-01"), ("丁", "黄仁宇", "三联", "epub", "2025-01-01")]
                for index, (title, author, publisher, ext, when) in enumerate(rows):
                    db.record_download(book_id=str(index), book_hash="h", extension=ext, title=title, author=author,
                                       publisher=publisher, filesize=1024)
                with db._lock, db._conn:
                    for index, row in enumerate(db._conn.execute("SELECT id FROM history ORDER BY id").fetchall()):
                        db._conn.execute("UPDATE history SET downloaded_at=? WHERE id=?", (rows[index][4] + " 10:00:00", row[0]))
                report = db.download_report(since="2026-01-01")
            finally:
                db.close()
        self.assertEqual(report["total"], 3)
        self.assertEqual(report["months"], [("2026-08", 2, 2048), ("2026-10", 1, 1024)])
        self.assertEqual(report["formats"][0], ("EPUB", 2))
        self.assertEqual(report["authors"][0], ("罗志田", 2), "“著”和第二作者不算进名字")
        self.assertEqual(report["publishers"], [("中华书局", 2)])
        filled = fill_months(report["months"], "2026-08-01", today=date(2026, 10, 21))
        self.assertEqual([m for m, _, _ in filled], ["2026-08", "2026-09", "2026-10"])
        self.assertEqual(filled[1][1], 0, "没下载的月份补 0")
        self.assertEqual(since_for("近 12 个月", date(2026, 10, 21)), "2025-11-01")
        self.assertEqual(since_for("今年", date(2026, 10, 21)), "2026-01-01")
        self.assertEqual(since_for("全部"), "")


class VersionCompareCoreTest(unittest.TestCase):
    def test_same_title_versions_keep_original_and_sort_by_format(self):
        from zlib_dl.gui.version_compare import same_title_versions
        from zlib_dl.models import Book
        original = Book(id="1", hash="a", title="万历十五年", extension="pdf")
        found = [Book(id="2", hash="b", title="萬曆十五年", extension="epub"), Book(id="3", hash="c", title="万历十五年的故事", extension="epub"),
                 Book(id="1", hash="a", title="万历十五年", extension="pdf"), Book(id="4", hash="d", title="万历十五年（增订本）", extension="azw3")]
        result = same_title_versions(original, found, ["EPUB", "AZW3", "PDF"])
        self.assertEqual([b.id for b in result], ["2", "4", "1"], "繁简一致、括号版次算同书；别的书和重复的去掉")


class SplitModulesTest(unittest.TestCase):
    """D3：widgets.py / app.py 拆分后，旧的导入路径仍然可用，且大文件不再回涨。"""

    def test_widgets_reexports_moved_names(self):
        from zlib_dl.gui import widgets, styles, data_table, ui_parts, task_rows, cover_images
        for module in (styles, data_table, ui_parts, task_rows, cover_images):
            for name, value in vars(module).items():
                if callable(value) and getattr(value, "__module__", "") == module.__name__:
                    self.assertIs(getattr(widgets, name, None), value, "%s.%s 未从 widgets 重新导出" % (module.__name__, name))

    def test_app_methods_live_in_mixins(self):
        from zlib_dl.gui.app import ZLibraryApp
        from zlib_dl.gui.file_open import FileOpenMixin
        from zlib_dl.gui.window_tray import WindowTrayMixin
        self.assertIs(ZLibraryApp.open_path, FileOpenMixin.open_path)
        self.assertIs(ZLibraryApp.restore_from_tray, WindowTrayMixin.restore_from_tray)

    def test_big_files_stay_small(self):
        import os
        base = os.path.join(os.path.dirname(__file__), "..", "..", "zlib_dl", "gui")
        for name, limit in (("widgets.py", 600), ("app.py", 1100)):
            with open(os.path.join(base, name), encoding="utf-8") as handle:
                self.assertLess(sum(1 for _ in handle), limit, name)


class QualityCollectionTest(unittest.TestCase):
    def test_smart_collection_keeps_quality_filter(self):
        from zlib_dl.library_catalog import LibraryCatalogStore
        self.assertEqual(LibraryCatalogStore.validate_collection({"quality": "适合精排"})["quality"], "适合精排")
        with self.assertRaises(ValueError):
            LibraryCatalogStore.validate_collection({"quality": "随便"})


if __name__ == "__main__":
    unittest.main()
