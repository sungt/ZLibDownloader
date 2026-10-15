# -*- coding: utf-8 -*-
"""EPUB 内置预览：解析封面/目录/章节、纯文本提取、书内搜索与对话框行为。

全部使用临时目录里构造的最小 EPUB，不联网、不动真实文件。
"""

from __future__ import annotations

import os
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tests.zlib import test_gui_smoke as gui_fixture
from zlib_dl.epub_reader import (
    EpubError, html_to_text, load_preview, open_epub, read_cover_bytes, search_in_text,
)

# 1×1 透明 PNG，用作最小封面
PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000a49444154789c6300010000050001"
    "0d0a2db40000000049454e44ae426082")


def build_epub(path, *, title="测试书", author="作者甲", language="zh-Hans", publisher="测试出版社",
               description="<p>这是<b>简介</b>。</p>", chapters=(("第一章 起", "正文一。\n正文二。"),
                                                          ("第二章 承", "正文三。")),
               with_cover=True, nav=True, ncx=False):
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        archive.writestr("META-INF/container.xml", (
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>'
            '</rootfiles></container>'))
        manifest_items, spine_items = [], []
        for index, (label, _text) in enumerate(chapters, start=1):
            manifest_items.append('<item id="c%d" href="chap%d.xhtml" media-type="application/xhtml+xml"/>'
                                  % (index, index))
            spine_items.append('<itemref idref="c%d"/>' % index)
            body = "".join("<p>%s</p>" % line for line in _text.split("\n"))
            archive.writestr("OEBPS/chap%d.xhtml" % index,
                             "<html><body><h1>%s</h1>%s</body></html>" % (label, body))
        if nav:
            manifest_items.append('<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>')
            links = "".join('<li><a href="chap%d.xhtml">%s</a></li>' % (i, label)
                            for i, (label, _t) in enumerate(chapters, start=1))
            archive.writestr("OEBPS/nav.xhtml",
                             '<html xmlns="http://www.w3.org/1999/xhtml"><body><nav><ol>%s</ol></nav></body></html>' % links)
        if ncx:
            manifest_items.append('<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>')
            points = "".join('<navPoint><navLabel><text>%s</text></navLabel><content src="chap%d.xhtml"/></navPoint>'
                             % (label, i) for i, (label, _t) in enumerate(chapters, start=1))
            archive.writestr("OEBPS/toc.ncx", '<?xml version="1.0"?><ncx xmlns="http://www.daisy.org/z3986/2005/ncx/">'
                                              '<navMap>%s</navMap></ncx>' % points)
        if with_cover:
            archive.writestr("OEBPS/cover.jpg", PNG_BYTES)
        archive.writestr("OEBPS/content.opf", (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>%s</dc:title><dc:creator>%s</dc:creator><dc:language>%s</dc:language>'
            '<dc:publisher>%s</dc:publisher><dc:description>%s</dc:description></metadata>'
            '<manifest>%s</manifest><spine>%s</spine></package>'
            % (title, author, language, publisher, description.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"),
               "".join(manifest_items), "".join(spine_items))))
    return path


class HtmlToTextTest(unittest.TestCase):
    def test_blocks_become_line_breaks(self):
        text = html_to_text("<div><p>第一段</p><p>第二段</p></div>")
        self.assertEqual(text, "第一段\n\n第二段")

    def test_scripts_and_styles_are_dropped(self):
        text = html_to_text("<p>正文</p><script>alert(1)</script><style>p{}</style><p>结尾</p>")
        self.assertIn("正文", text)
        self.assertIn("结尾", text)
        self.assertNotIn("alert", text)
        self.assertNotIn("p{}", text)

    def test_entities_are_decoded(self):
        self.assertIn("A & B", html_to_text("<p>A &amp; B</p>"))
        self.assertIn("“引号”", html_to_text("<p>&ldquo;引号&rdquo;</p>"))

    def test_whitespace_is_normalized(self):
        text = html_to_text("<p>  多个    空格 </p>\n\n\n<p>下一行</p>")
        self.assertEqual(text, "多个 空格\n\n下一行")

    def test_broken_markup_does_not_raise(self):
        self.assertIsInstance(html_to_text("<p>没有闭合<div><span>"), str)

    def test_search_returns_line_numbers(self):
        self.assertEqual(search_in_text("第一行\nabc\n第三行 ABC", "abc"), [2, 3])
        self.assertEqual(search_in_text("没有", "xyz"), [])
        self.assertEqual(search_in_text("abc", ""), [])


class LoadPreviewTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def build(self, **kwargs):
        return build_epub(str(self.root / "book.epub"), **kwargs)

    def test_reads_metadata_and_chapters(self):
        preview = load_preview(self.build(), with_text=True)
        self.assertEqual(preview.title, "测试书")
        self.assertEqual(preview.author, "作者甲")
        self.assertEqual(preview.language, "zh-Hans")
        self.assertEqual(preview.publisher, "测试出版社")
        self.assertIn("简介", preview.description)
        self.assertNotIn("<b>", preview.description)
        self.assertEqual(preview.chapter_count, 2)
        self.assertEqual([chapter.title for chapter in preview.chapters], ["第一章 起", "第二章 承"])
        self.assertIn("正文一", preview.chapter_text(0))
        self.assertIn("正文三", preview.chapter_text(1))

    def test_without_text_only_lists_toc(self):
        preview = load_preview(self.build(), with_text=False)
        self.assertEqual(preview.chapter_count, 2)
        self.assertEqual(preview.chapter_text(0), "", "不读正文时章节文本应为空")

    def test_falls_back_to_generic_labels_without_nav(self):
        preview = load_preview(self.build(nav=False))
        self.assertEqual([chapter.label for chapter in preview.chapters], ["第 1 节", "第 2 节"])

    def test_ncx_titles_are_used_when_nav_missing(self):
        preview = load_preview(self.build(nav=False, ncx=True))
        self.assertEqual([chapter.label for chapter in preview.chapters], ["第一章 起", "第二章 承"])

    def test_cover_is_found_and_readable(self):
        preview = load_preview(self.build())
        self.assertEqual(preview.cover_name, "OEBPS/cover.jpg")
        self.assertEqual(read_cover_bytes(preview), PNG_BYTES)

    def test_missing_cover_returns_none(self):
        preview = load_preview(self.build(with_cover=False))
        self.assertEqual(preview.cover_name, "")
        self.assertIsNone(read_cover_bytes(preview))

    def test_missing_file_raises_readable_error(self):
        with self.assertRaises(EpubError) as caught:
            load_preview(str(self.root / "不存在.epub"))
        self.assertIn("不存在", str(caught.exception))

    def test_not_a_zip_raises_readable_error(self):
        path = self.root / "fake.epub"
        path.write_bytes(b"this is not a zip")
        with self.assertRaises(EpubError) as caught:
            load_preview(str(path))
        self.assertIn("EPUB", str(caught.exception))

    def test_missing_container_is_reported(self):
        path = self.root / "nocontainer.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
        with self.assertRaises(EpubError) as caught:
            load_preview(str(path))
        self.assertIn("container", str(caught.exception).lower())

    def test_path_traversal_in_manifest_is_rejected(self):
        path = self.root / "traversal.epub"
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr("META-INF/container.xml",
                             '<?xml version="1.0"?><container version="1.0" '
                             'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                             '<rootfile full-path="../../evil.opf" media-type="application/oebps-package+xml"/>'
                             '</rootfiles></container>')
            archive.writestr("evil.opf", "<package/>")
        with self.assertRaises(EpubError):
            load_preview(str(path))

    def test_chapter_count_is_capped(self):
        chapters = [("第 %d 章" % index, "内容 %d" % index) for index in range(600)]
        preview = load_preview(self.build(chapters=chapters))
        self.assertLessEqual(preview.chapter_count, 500)

    def test_open_epub_on_real_zip_works(self):
        with open_epub(self.build()) as archive:
            self.assertIn("mimetype", archive.namelist())


@unittest.skipUnless(gui_fixture.HAVE_TK, "需要 Tk 图形环境")
class EpubPreviewDialogTest(unittest.TestCase):
    tearDown = gui_fixture.GuiSmokeTest.tearDown
    _pump = gui_fixture.GuiSmokeTest._pump
    _wait_until = gui_fixture.GuiSmokeTest._wait_until

    def setUp(self):
        gui_fixture.GuiSmokeTest.setUp(self)
        # “解析失败”按设计会弹错误框；测试里拦掉，否则模态窗会挂住整套回归（本地环境曾复现）。
        self.enterContext(mock.patch("tkinter.messagebox.showerror"))

    def build_book(self):
        path = Path(self._tmp.name) / "preview.epub"
        build_epub(str(path))
        return path

    def test_non_epub_is_rejected_with_toast(self):
        from unittest import mock
        path = Path(self._tmp.name) / "book.pdf"
        path.write_bytes(b"%PDF-1.4")
        with mock.patch.object(self.app, "toast") as toast:
            self.app.preview_epub(str(path))
        self.assertTrue(toast.called)
        self.assertIn("EPUB", toast.call_args.args[0])

    def test_missing_file_is_rejected(self):
        from unittest import mock
        with mock.patch.object(self.app, "toast") as toast:
            self.app.preview_epub(str(Path(self._tmp.name) / "missing.epub"))
        self.assertIn("不存在", toast.call_args.args[0])

    def test_dialog_shows_metadata_and_toc(self):
        path = self.build_book()
        self.app.preview_epub(str(path), "测试书")
        self.assertTrue(self._wait_until(lambda: self.app._epub_preview_state["preview"] is not None))
        self._pump(0.2)
        self.assertIn("测试书", self.app.preview_title.get())
        self.assertIn("作者甲", self.app.preview_meta.get())
        rows = self.app.preview_toc.tree.get_children()
        self.assertEqual(len(rows), 2)
        self.assertEqual(self.app.preview_toc.tree.set(rows[0], "chapter"), "第一章 起")

    def test_selecting_a_chapter_loads_its_text(self):
        path = self.build_book()
        self.app.preview_epub(str(path))
        self.assertTrue(self._wait_until(lambda: self.app._epub_preview_state["preview"] is not None))
        self._pump(0.1)
        table = self.app.preview_toc
        table.tree.selection_set("ch-1")
        self.assertTrue(self._wait_until(
            lambda: "正文三" in self.app.preview_text.get("1.0", "end")),
            "选择第二章后应显示第二章正文")

    def test_search_highlights_and_reports(self):
        path = self.build_book()
        self.app.preview_epub(str(path))
        self.assertTrue(self._wait_until(lambda: self.app._epub_preview_state["preview"] is not None))
        self._pump(0.1)
        # 先让第一章读出来，搜索才能命中
        self.assertTrue(self._wait_until(lambda: self.app._epub_preview_state["texts"].get(0)))
        self.app.preview_query.set("正文")
        self.app._epub_search()
        self.assertIn("找到", self.app.preview_status.get())
        self.assertTrue(self.app.preview_text.tag_ranges("hit"), "命中处应有高亮")

    def test_broken_epub_shows_reason_not_crash(self):
        path = Path(self._tmp.name) / "broken.epub"
        path.write_bytes(b"not a zip at all")
        self.app.preview_epub(str(path))
        self.assertTrue(self._wait_until(lambda: "无法预览" in self.app.preview_meta.get()))
        self.assertIn("无法作为 EPUB 预览", self.app.preview_text.get("1.0", "end"))


if __name__ == "__main__":
    unittest.main()
