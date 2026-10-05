# -*- coding: utf-8 -*-
"""v4.20 打包细节加固。"""
import os
import tempfile
import unittest
import zipfile

from weread_dl import assets
from weread_dl.downloader import download_book
from weread_dl.epub import _safe_filename_stem, choose_epub_output_path, validate_epub, validate_epub_report
from weread_dl.postprocess import convert_numeric_footnotes, replace_reader_builtin_images
from tests.fakes import PNG_1x1, FakeChapter, FakeServer, TempEnvTestCase, default_chapters, make_png


def _read_bytes(path):
    with open(path, "rb") as fp:
        return fp.read()


class AssetTest(unittest.TestCase):
    def test_note_asset_name_exact(self):
        for name in ("note.png", "CB_25790440_note.png", "cb_abc_NOTE.png"):
            self.assertTrue(assets._is_note_asset_name(name), name)
        for name in ("footnote.png", "keynote.png", "endnote.png", "CB_1_footnote.png"):
            self.assertFalse(assets._is_note_asset_name(name), name)

    def test_case_insensitive_collision_gets_distinct_names(self):
        with tempfile.TemporaryDirectory() as d:
            src_map, written = {}, {}
            a = assets.save_image(d, "pic.PNG", PNG_1x1, src_map, written)
            b = assets.save_image(d, "pic.png", make_png(3, 3), src_map, written)
            self.assertNotEqual(a.lower(), b.lower())
            self.assertEqual(len(os.listdir(d)), 2)
            c = assets.save_image(d, "PIC.png", PNG_1x1, src_map, written)   # 同内容：复用
            self.assertEqual(c, a)
            self.assertEqual([f for f in os.listdir(d) if f.endswith(".part")], [])


class FootnoteParsingTest(unittest.TestCase):
    def test_src_before_class_and_single_quotes(self):
        body, block = replace_reader_builtin_images(
            "<p>甲<img src='../Images/note.png' class='qqreader-footnote' alt='单引号注'/>乙</p>")
        self.assertIn('id="noteref_1"', body)
        self.assertIn("单引号注", block)
        self.assertNotIn("../Images/note.png", body)

    def test_numbering_avoids_existing_ids(self):
        body, block = replace_reader_builtin_images(
            '<p id="note_1">原书已有</p><img alt="注" class="qqreader-footnote" src="x"/>')
        self.assertIn('id="noteref_2"', body)
        self.assertIn('id="note_2"', block)

    def test_same_note_referenced_twice_has_unique_ids(self):
        h = lambda k: "%032x" % k  # noqa: E731
        ref = '<a href="#%s" id="%s"><span class="text-sup">[1]</span></a>'
        x = ('<p>甲%s乙%s</p><p class="content"><a href="#%s" id="%s"><span class="">[1]</span></a> 注</p>'
             % (ref % (h(1), h(2)), ref % (h(1), h(3)), h(2), h(1)))
        out = convert_numeric_footnotes(x)
        self.assertIn('id="noteref_1"', out)
        self.assertIn('id="noteref_1_2"', out)


class FilenameTest(unittest.TestCase):
    def test_reserved_and_control_chars(self):
        self.assertEqual(_safe_filename_stem("CON", "1"), "_CON")
        self.assertEqual(_safe_filename_stem("nul.txt", "1"), "_nul.txt")
        self.assertEqual(_safe_filename_stem("书名\x01：副标题？", "1"), "书名_：副标题？")
        self.assertEqual(_safe_filename_stem("  ...  ", "42"), "42")

    def test_long_output_dir_shortens_title(self):
        deep = os.path.join(tempfile.gettempdir(), "x" * 150)
        path, _ = choose_epub_output_path(deep, "很长的书名" * 40, "3300178669", " [Kindle]")
        self.assertLessEqual(len(os.path.abspath(path)), 240)


class PackSafetyTest(TempEnvTestCase):
    def test_duplicate_ids_detected(self):
        self.install_server(FakeServer(chapters=default_chapters(2)))
        path = download_book(self.config()).epub_path
        broken = path + ".d.epub"
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(broken, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "OEBPS/text/chapter-001.xhtml":
                    data = data.replace(b"</body>", b'<p id="x">a</p><p id="x">b</p></body>')
                dst.writestr(info, data)
        self.assertTrue(any("重复的 id" in p for p in validate_epub(broken)))

    def test_failed_pack_leaves_no_tmp(self):
        import weread_dl.epub as E
        self.install_server(FakeServer(chapters=default_chapters(2)))
        orig = E._chapter_doc
        E._chapter_doc = lambda *a, **k: (_ for _ in ()).throw(OSError("磁盘已满"))
        try:
            with self.assertRaises(Exception):
                download_book(self.config())
        finally:
            E._chapter_doc = orig
        self.assertEqual([f for f in os.listdir(self.out) if f.endswith(".tmp")], [])

    def test_problem_build_does_not_overwrite_good_file(self):
        self.install_server(FakeServer(chapters=default_chapters(2)))
        good = download_book(self.config(keep_workspace=True)).epub_path
        before = _read_bytes(good)
        # 让第 2 次打包产生自检问题：章节里引用一个不存在的文件
        ws_ch = os.path.join(self.out, ".resume-695233", "text", "chapter-001.xhtml")
        with open(ws_ch, "a", encoding="utf-8") as fp:
            fp.write('<p><a href="missing.xhtml">x</a></p>')
        import weread_dl.workspace as W
        orig = W.Workspace.chapter_valid
        W.Workspace.chapter_valid = lambda self, i, c: True
        try:
            r = download_book(self.config(keep_workspace=True))
        finally:
            W.Workspace.chapter_valid = orig
        self.assertTrue(r.problems)
        self.assertEqual(_read_bytes(good), before)
        self.assertTrue(r.epub_path.endswith(" (自检有问题).epub"))


if __name__ == "__main__":
    unittest.main()
