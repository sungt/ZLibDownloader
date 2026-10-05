# -*- coding: utf-8 -*-
"""EPUB 打包与自检。"""
import os
import zipfile

from weread_dl.downloader import download_book
from weread_dl.epub import choose_epub_output_path, stable_book_uuid, validate_epub
from tests.fakes import FakeChapter, FakeServer, TempEnvTestCase


class EpubTest(TempEnvTestCase):
    def build(self, chapters=None, **kw):
        self.install_server(FakeServer(chapters=chapters, **kw))
        r = download_book(self.config(keep_workspace=True))
        self.assertEqual(r.code, 0)
        return r.epub_path

    def test_structure(self):
        path = self.build()
        with zipfile.ZipFile(path) as z:
            infos = z.infolist()
            self.assertEqual(infos[0].filename, "mimetype")
            self.assertEqual(infos[0].compress_type, zipfile.ZIP_STORED)
            opf = z.read("OEBPS/content.opf").decode()
            nav = z.read("OEBPS/nav.xhtml").decode()
        self.assertIn(stable_book_uuid("695233"), opf)
        self.assertIn("<dc:title>测试书</dc:title>", opf)
        toc = nav.split('epub:type="landmarks"')[0]
        self.assertEqual(toc.count("<li>"), 5)

    def test_nested_toc(self):
        chs = [FakeChapter(1, "第一编", "<h1>第一编</h1>", words=0, level=1),
               FakeChapter(2, "第一章", "<h2>第一章</h2>" + "<p>正文</p>" * 100, words=200, level=2),
               FakeChapter(3, "第二章", "<h2>第二章</h2>" + "<p>正文</p>" * 100, words=200, level=2)]
        path = self.build(chs)
        with zipfile.ZipFile(path) as z:
            nav = z.read("OEBPS/nav.xhtml").decode()
        toc = nav.split('epub:type="landmarks"')[0]
        self.assertEqual(toc.count("<ol>"), 2)

    def test_validate_detects_broken_anchor(self):
        path = self.build()
        broken = path + ".broken.epub"
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(broken, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "OEBPS/text/chapter-001.xhtml":
                    data = data.replace(b"</body>", b'<a href="chapter-002.xhtml#nope">x</a></body>')
                dst.writestr(info, data)
        problems = validate_epub(broken)
        self.assertTrue(any("锚点不存在" in p for p in problems), problems)

    def test_same_title_different_book_not_overwritten(self):
        os.makedirs(self.out, exist_ok=True)
        path = self.build()
        other, renamed = choose_epub_output_path(self.out, "测试书", "999")
        self.assertTrue(renamed)
        self.assertNotEqual(other, path)
        same, renamed2 = choose_epub_output_path(self.out, "测试书", "695233")
        self.assertEqual((same, renamed2), (path, False))
