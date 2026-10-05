# -*- coding: utf-8 -*-
"""v4.19 成品质量：OPF 元数据、输出预设、Sigil 友好、逐章 CSS、epubcheck。"""
import json
import os
import re
import subprocess
import tempfile
import unittest
import zipfile

from weread_dl import epubcheck as EC
from weread_dl.downloader import download_book
from weread_dl.epub import validate_epub, validate_epub_report
from weread_dl.metadata import BookMetadata, normalize_date, normalize_isbn, opf_metadata_xml
from weread_dl.presets import apply_preset, normalize_preset, to_duokan
from tests.fakes import RICH_BOOK_INFO, FakeServer, TempEnvTestCase, default_chapters, rich_server

ICON_NOTE = '<p>甲<img alt="图标注" class="qqreader-footnote" src="../Images/note.png"/>乙</p>'


def read(path, name):
    with zipfile.ZipFile(path) as z:
        return z.read(name).decode("utf-8")


def names(path):
    with zipfile.ZipFile(path) as z:
        return z.namelist()


class MetadataTest(unittest.TestCase):
    def test_from_book_info(self):
        m = BookMetadata.from_book_info(RICH_BOOK_INFO, "书名", "[美]作者")
        self.assertEqual((m.title, m.author, m.translator), ("书名", "[美]作者", "林国荣"))
        self.assertEqual((m.publisher, m.isbn, m.publish_date), ("上海译文出版社有限公司", "9787532798322", "2025-06-01"))
        self.assertEqual(m.subjects, ["政治军事-政治"])
        self.assertEqual(m.start_chapter_uid, "3")
        self.assertEqual(m.language, "zh-CN")
        self.assertEqual(BookMetadata.from_book_info({"isTraditionalChinese": True}, "t").language, "zh-TW")

    def test_normalizers(self):
        self.assertEqual(normalize_isbn("978-7-5327-9832-2"), "9787532798322")
        self.assertEqual(normalize_isbn("7532798322"), "7532798322")
        self.assertEqual(normalize_isbn("123"), "")
        self.assertEqual(normalize_date("2025-6-1 00:00:00"), "2025-06-01")
        self.assertEqual(normalize_date("2019-03"), "2019-03")
        self.assertEqual(normalize_date("0000-00-00"), "")
        self.assertEqual(normalize_date(""), "")

    def test_control_characters_removed(self):
        import xml.etree.ElementTree as ET
        m = BookMetadata.from_book_info({"intro": "第一段\x0b第二段\x08", "publisher": "出版\x01社",
                                         "translator": "译\x1f者"}, "书\x00名", "作者")
        self.assertEqual((m.intro, m.publisher, m.title, m.translator), ("第一段\n第二段", "出版社", "书名", "译者"))
        xml = opf_metadata_xml(m, "urn:uuid:x", "https://u", "2026-01-01T00:00:00Z", cover=False)
        ET.fromstring('<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">%s</metadata>' % xml)

    def test_opf_xml_escapes_and_omits_empty(self):
        m = BookMetadata(title="A&B", author="", intro="<简介> & 说明")
        xml = opf_metadata_xml(m, "urn:uuid:x", "https://u", "2026-01-01T00:00:00Z", cover=False)
        self.assertIn("<dc:title>A&amp;B</dc:title>", xml)
        self.assertIn("&lt;简介&gt; &amp; 说明", xml)
        for tag in ("dc:creator", "dc:publisher", "dc:date", "urn:isbn", 'name="cover"'):
            self.assertNotIn(tag, xml)


class PresetTransformTest(unittest.TestCase):
    def test_normalize_preset(self):
        self.assertEqual(normalize_preset("Kindle"), "kindle")
        self.assertEqual(normalize_preset("通用 EPUB3"), "epub3")
        self.assertEqual(normalize_preset("原样存档"), "archive")
        self.assertEqual(normalize_preset("多看"), "duokan")
        self.assertEqual(normalize_preset("???"), "duokan")

    def test_duokan_conversion_is_idempotent(self):
        once = to_duokan(ICON_NOTE)
        self.assertEqual(to_duokan(once), once)
        self.assertEqual(apply_preset(once, "duokan"), once)

    def test_kindle_and_epub3_from_legacy_duokan(self):
        legacy = to_duokan(ICON_NOTE)        # 旧版工作区里已是多看形式
        k = apply_preset(legacy, "kindle")
        self.assertIn('<a class="noteref" epub:type="noteref" href="#note_1" id="noteref_1">[1]</a>', k)
        self.assertIn('<aside class="footnote" epub:type="footnote" id="note_1">', k)
        self.assertIn('<a href="#noteref_1">[1]</a> 图标注', k)
        self.assertNotIn("duokan", k)
        e = apply_preset(legacy, "epub3")
        for role in ("doc-noteref", "doc-footnote", "doc-backlink"):
            self.assertIn('role="%s"' % role, e)

    def test_unreferenced_numeric_note_stays_visible(self):
        h = lambda k: "%032x" % k  # noqa: E731
        body = ('<p>正文</p><p class="content"><span class="bold">【注释】</span></p>'
                '<p class="content"><a href="#%s" id="%s"><span class="">[4]</span></a> 孤立注</p>' % (h(1), h(2)))
        out = apply_preset(body.replace("正文", "正文text-sup"), "kindle")
        self.assertNotIn("<aside", out)
        self.assertIn('<p class="footnote" id="note_1">[4] 孤立注</p>', out)
        self.assertIn("【注释】", out)

    def test_archive_keeps_reader_markup(self):
        a = apply_preset(ICON_NOTE, "archive")
        self.assertIn('class="qqreader-footnote" src="../images/note.png"', a)
        self.assertIn('alt="图标注"', a)


class PresetDownloadTest(TempEnvTestCase):
    def download(self, **kw):
        result = download_book(self.config(**kw))
        self.assertEqual(result.code, 0)
        self.assertEqual(result.problems, [])
        return result

    def test_opf_metadata_and_landmarks(self):
        self.install_server(rich_server())
        path = self.download().epub_path
        opf = read(path, "OEBPS/content.opf")
        for frag in ("<dc:publisher>上海译文出版社有限公司</dc:publisher>", "<dc:date>2025-06-01</dc:date>",
                     "urn:isbn:9787532798322", '<dc:contributor id="translator">林国荣</dc:contributor>',
                     "<dc:subject>政治军事-政治</dc:subject>", "<dc:description>★第一行简介",
                     '<reference type="text" title="正文" href="text/chapter-003.xhtml"/>'):
            self.assertIn(frag, opf)
        nav = read(path, "OEBPS/nav.xhtml")
        self.assertIn('<a epub:type="bodymatter" href="text/chapter-003.xhtml">', nav)
        self.assertIn('<a epub:type="cover" href="text/chapter-001.xhtml">', nav)

    def test_default_preset_unchanged_footnotes(self):
        self.install_server(rich_server())
        path = self.download().epub_path
        self.assertTrue(path.endswith("测试书.epub"))
        ch3, ch4 = read(path, "OEBPS/text/chapter-003.xhtml"), read(path, "OEBPS/text/chapter-004.xhtml")
        self.assertIn('class="duokan-footnote"', ch3)
        self.assertIn('<ol class="duokan-footnote-content">', ch3)
        self.assertIn("OEBPS/images/note.png", names(path))
        self.assertEqual(ch4.count('class="duokan-footnote-item"'), 2)

    def test_kindle_preset(self):
        self.install_server(rich_server())
        path = self.download(preset="kindle").epub_path
        self.assertTrue(path.endswith("测试书 [Kindle].epub"))
        ch3, ch4 = read(path, "OEBPS/text/chapter-003.xhtml"), read(path, "OEBPS/text/chapter-004.xhtml")
        self.assertIn('epub:type="noteref"', ch3)
        self.assertIn('<aside class="footnote" epub:type="footnote" id="note_1">', ch3)
        self.assertNotIn("duokan", ch3 + ch4)
        self.assertNotIn("【注释】", ch4)          # aside 不在正文流里显示，孤立的标题去掉
        self.assertIn('<a href="#noteref_2">[2]</a> 注释二的<i>内容</i>。', ch4)
        self.assertNotIn("OEBPS/images/note.png", names(path))

    def test_archive_preset_keeps_original_notes(self):
        self.install_server(rich_server())
        path = self.download(preset="archive").epub_path
        self.assertTrue(path.endswith("测试书 [原样存档].epub"))
        ch3, ch4 = read(path, "OEBPS/text/chapter-003.xhtml"), read(path, "OEBPS/text/chapter-004.xhtml")
        self.assertIn('class="qqreader-footnote" src="../images/note.png"', ch3)
        self.assertIn('<span class="text-sup">[1]</span>', ch4)
        self.assertIn("【注释】", ch4)
        self.assertIn("OEBPS/images/note.png", names(path))
        self.assertIn("img.qqreader-footnote", read(path, "OEBPS/styles/style.css"))

    def test_repack_other_preset_from_kept_workspace_without_redownload(self):
        srv = self.install_server(rich_server())
        first = self.download(keep_workspace=True)
        e0 = srv.calls["e_0"]
        second = self.download(preset="epub3", keep_workspace=True)
        self.assertEqual(srv.calls["e_0"], e0)          # 全部命中断点，只重新打包
        self.assertEqual(second.cached, 5)
        self.assertTrue(os.path.isfile(first.epub_path) and os.path.isfile(second.epub_path))
        self.assertIn('role="doc-footnote"', read(second.epub_path, "OEBPS/text/chapter-003.xhtml"))

    def test_sigil_layout(self):
        self.install_server(rich_server())
        path = self.download(sigil=True).epub_path
        listing = names(path)
        for n in ("OEBPS/Text/nav.xhtml", "OEBPS/Text/cover.xhtml", "OEBPS/Styles/style.css",
                  "OEBPS/Images/note.png", "OEBPS/Images/pic1.png", "OEBPS/toc.ncx", "OEBPS/content.opf"):
            self.assertIn(n, listing)
        self.assertFalse([n for n in listing if n.startswith(("OEBPS/text/", "OEBPS/images/", "OEBPS/styles/"))])
        # 原“封面”章被生成的 SVG 封面页取代；原 frontcover 图不再被引用，被剔除
        self.assertNotIn("OEBPS/Text/chapter-001.xhtml", listing)
        self.assertFalse([n for n in listing if "frontcover" in n])
        cover_page = read(path, "OEBPS/Text/cover.xhtml")
        self.assertIn('viewBox="0 0 600 800"', cover_page)
        self.assertIn('xlink:href="../Images/cover.png"', cover_page)
        opf = read(path, "OEBPS/content.opf")
        self.assertIn('href="Text/cover.xhtml" media-type="application/xhtml+xml" properties="svg"', opf)
        self.assertIn('<itemref idref="cover-page"/>', opf.split("<spine")[1].split("\n")[1])
        ch3 = read(path, "OEBPS/Text/chapter-003.xhtml")
        self.assertIn('href="../Styles/style.css"', ch3)
        self.assertIn('src="../Images/pic1.png"', ch3)
        self.assertIn('<li><a href="cover.xhtml">封面</a></li>', read(path, "OEBPS/Text/nav.xhtml"))
        self.assertEqual(validate_epub(path), [])

    def test_different_chapter_css_all_kept(self):
        srv = self.install_server(rich_server())
        path = self.download().epub_path
        listing = names(path)
        self.assertIn("OEBPS/styles/style-2.css", listing)
        self.assertTrue(read(path, "OEBPS/styles/style.css").startswith(srv.css))
        self.assertTrue(read(path, "OEBPS/styles/style-2.css").startswith(srv.css_by_uid[5]))
        self.assertIn('href="../styles/style-2.css"', read(path, "OEBPS/text/chapter-005.xhtml"))
        self.assertIn('href="../styles/style.css"', read(path, "OEBPS/text/chapter-004.xhtml"))
        self.assertEqual(srv.calls["e_2"], 5)

    def test_legacy_workspace_still_packs(self):
        """v4.18 的工作区：章节已是多看形式、只有一份 style.css、meta 里没有 css 键。"""
        from weread_dl.workspace import Workspace
        srv = self.install_server(FakeServer(chapters=default_chapters(2)))
        first = self.download(keep_workspace=True)
        ws = Workspace(os.path.join(self.out, ".resume-695233"))
        for i in (1, 2):
            meta_path = ws.meta_path(i)
            with open(meta_path, encoding="utf-8") as fp:
                meta = fp.read().replace("css=", "legacy_css=")
            with open(meta_path, "w", encoding="utf-8") as fp:
                fp.write(meta)
        for f in os.listdir(ws.styles_dir):
            os.remove(os.path.join(ws.styles_dir, f))
        ws.save_css("p{color:red}")
        e0 = srv.calls["e_0"]
        second = self.download(preset="kindle")
        self.assertEqual(srv.calls["e_0"], e0)
        self.assertTrue(read(second.epub_path, "OEBPS/styles/style.css").startswith("p{color:red}"))
        self.assertTrue(os.path.isfile(first.epub_path))


class SigilInlineStyleTest(TempEnvTestCase):
    def test_inline_style_background_image_kept_and_rewritten(self):
        from tests.fakes import FakeChapter
        chs = default_chapters(2)
        chs.append(FakeChapter(3000, "图版", '<h1>图版</h1><div style="background-image:url(&quot;'
                               'https://res.weread.qq.com/wrepub/bg.png&quot;)"><p>说明</p></div>'
                               '<p><img src="https://res.weread.qq.com/wrepub/bg.png"/></p>', words=10))
        self.install_server(FakeServer(chapters=chs))
        r = download_book(self.config(sigil=True))
        self.assertEqual(r.problems, [])
        self.assertIn("OEBPS/Images/bg.png", names(r.epub_path))


class CssConcurrencyTest(unittest.TestCase):
    def test_parallel_save_same_css(self):
        import threading
        from weread_dl.workspace import Workspace
        with tempfile.TemporaryDirectory() as d:
            ws = Workspace(d)
            keys, errors = [], []

            def work():
                try:
                    keys.append(ws.save_chapter_css("p{margin:0}" * 2000))
                except Exception as exc:  # pragma: no cover - 失败时记录
                    errors.append(exc)
            threads = [threading.Thread(target=work) for _ in range(16)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            self.assertEqual(len(set(keys)), 1)
            self.assertEqual(os.listdir(ws.styles_dir), [keys[0] + ".css"])


class ValidateTest(TempEnvTestCase):
    def test_invalid_opf_and_missing_css_url_are_problems(self):
        self.install_server(FakeServer(chapters=default_chapters(2)))
        path = download_book(self.config()).epub_path
        broken = path + ".y.epub"
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(broken, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "OEBPS/content.opf":
                    data = data.replace(b"<dc:title>", b"<dc:title>\x0b")
                if info.filename == "OEBPS/styles/style.css":
                    data += b"\nh1{background:url(../images/missing.png)}"
                dst.writestr(info, data)
        problems = validate_epub(broken)
        self.assertTrue(any("content.opf 不是合法 XML" in p for p in problems), problems)
        self.assertTrue(any("missing.png" in p for p in problems), problems)

    def test_remote_resource_is_warning_and_unlisted_file_is_problem(self):
        self.install_server(FakeServer(chapters=default_chapters(2)))
        path = download_book(self.config()).epub_path
        broken = path + ".x.epub"
        with zipfile.ZipFile(path) as src, zipfile.ZipFile(broken, "w") as dst:
            for info in src.infolist():
                data = src.read(info.filename)
                if info.filename == "OEBPS/text/chapter-001.xhtml":
                    data = data.replace(b"</body>", b'<p><img src="https://res.weread.qq.com/x.png" alt=""/>'
                                                     b'<a href="https://weread.qq.com/">site</a></p></body>')
                dst.writestr(info, data)
            dst.writestr("OEBPS/images/stray.png", b"x")
        problems, warnings = validate_epub_report(broken)
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("远程资源", warnings[0])
        self.assertTrue(any("未列入 OPF 清单" in p for p in problems), problems)


class EpubcheckTest(unittest.TestCase):
    SAMPLE = {"checker": {"checkerVersion": "5.3.0"}, "messages": [
        {"ID": "RSC-006", "severity": "ERROR", "message": "Remote resource reference is not allowed",
         "locations": [{"path": "OEBPS/text/chapter-002.xhtml", "line": 30}]},
        {"ID": "OPF-014", "severity": "ERROR", "message": 'The property "remote-resources" should be declared',
         "locations": [{"path": "OEBPS/text/chapter-002.xhtml", "line": -1}]},
        {"ID": "OPF-014", "severity": "ERROR", "message": 'The property "svg" should be declared',
         "locations": [{"path": "OEBPS/text/chapter-002.xhtml", "line": -1}]},
        {"ID": "HTM-009", "severity": "WARNING", "message": "doctype", "locations": []},
    ]}

    def test_remote_resources_downgraded(self):
        r = EC.parse_json_report(self.SAMPLE)
        self.assertEqual((r.errors, r.warnings), (1, 3))
        self.assertEqual(sum(1 for m in r.messages if m.downgraded), 2)
        self.assertIn("2 个远程资源问题按警告计", r.summary())
        self.assertIn("OEBPS/text/chapter-002.xhtml(30)", r.text_report("x.epub"))

    def test_parse_text_output(self):
        out = ("Validating using EPUB version 3.3 rules.\n"
               "ERROR(RSC-006): book.epub/OEBPS/a.xhtml(3,5): Remote resource reference is not allowed\n"
               "ERROR(RSC-005): book.epub/OEBPS/a.xhtml(4,1): Error while parsing file\n")
        r = EC.parse_text_output(out)
        self.assertEqual((r.errors, r.warnings), (1, 1))

    def test_find_jar_in_folder_and_custom_path(self):
        with tempfile.TemporaryDirectory() as d:
            jar_dir = os.path.join(d, "epubcheck-5.3.0")
            os.makedirs(jar_dir)
            jar = os.path.join(jar_dir, "epubcheck.jar")
            open(jar, "wb").close()
            orig = EC._java
            EC._java = lambda: "java"
            try:
                self.assertEqual(EC.find_epubcheck(jar), ["java", "-jar", jar])
                self.assertEqual(EC.find_epubcheck(d), ["java", "-jar", jar])
                self.assertIsNone(EC.find_epubcheck(os.path.join(d, "missing.jar")))
            finally:
                EC._java = orig

    def run_fake(self, payload, returncode, epub_name="书名•™ & 100%.epub"):
        """用假进程运行 run_epubcheck；payload=None 表示不写 JSON。返回 (report, 调用记录)。"""
        calls = []

        def fake_run(cmd, **kw):
            calls.append((cmd, kw))
            self.assertTrue(os.path.isfile(os.path.join(kw["cwd"], "book.epub")))
            if payload is not None:
                with open(os.path.join(kw["cwd"], cmd[cmd.index("--json") + 1]), "w", encoding="utf-8") as fp:
                    json.dump(payload, fp)
            return subprocess.CompletedProcess(cmd, returncode, b"", b"Picked up JAVA_TOOL_OPTIONS\nboom")

        with tempfile.TemporaryDirectory() as d:
            epub = os.path.join(d, epub_name)
            with open(epub, "wb") as fp:
                fp.write(b"PK")
            orig_find, orig_run = EC.find_epubcheck, EC.subprocess.run
            EC.find_epubcheck = lambda p="": ["epubcheck"]
            EC.subprocess.run = fake_run
            try:
                return EC.run_epubcheck(epub), calls
            finally:
                EC.find_epubcheck, EC.subprocess.run = orig_find, orig_run

    def test_run_with_fake_process(self):
        r, calls = self.run_fake(self.SAMPLE, 1)
        self.assertTrue(r.ran)
        self.assertEqual(r.version, "5.3.0")
        self.assertEqual(r.errors, 1)
        # 只传 ASCII 相对文件名（Windows 上 java 参数按 ANSI 代码页，书名里的特殊字符会变 ?）
        cmd, kw = calls[0]
        self.assertEqual(cmd, ["epubcheck", "book.epub", "--locale", "en", "--json", "report.json"])
        self.assertIs(kw["stdin"], subprocess.DEVNULL)

    def test_nonzero_exit_without_errors_is_not_a_pass(self):
        # 找不到文件 / jar 损坏时 epubcheck 退出码 1 但没有任何错误消息——不能当作“通过”
        for payload in (None, {"checker": {}, "messages": []}):
            r, _calls = self.run_fake(payload, 1)
            self.assertFalse(r.ran)
            self.assertIn("未能完成检查", r.summary())
            self.assertIn("boom", r.summary())
            self.assertNotIn("JAVA_TOOL_OPTIONS", r.summary())

    def test_only_remote_errors_still_counts_as_ran(self):
        payload = {"checker": {}, "messages": [self.SAMPLE["messages"][0]]}
        r, _calls = self.run_fake(payload, 1)
        self.assertTrue(r.ran)
        self.assertEqual((r.errors, r.warnings), (0, 1))

    def test_missing_epub(self):
        orig = EC.find_epubcheck
        EC.find_epubcheck = lambda p="": ["epubcheck"]
        try:
            r = EC.run_epubcheck("/nonexistent/book.epub")
        finally:
            EC.find_epubcheck = orig
        self.assertFalse(r.ran)

    def test_find_jar_in_folder_with_brackets(self):
        with tempfile.TemporaryDirectory() as d:
            root = os.path.join(d, "WeRead [v4.19]")
            os.makedirs(os.path.join(root, "epubcheck-5.3.0"))
            jar = os.path.join(root, "epubcheck-5.3.0", "epubcheck.jar")
            open(jar, "wb").close()
            orig = EC._java
            EC._java = lambda: "java"
            try:
                self.assertEqual(EC.find_epubcheck(root), ["java", "-jar", jar])
            finally:
                EC._java = orig

    def test_not_found_message(self):
        orig = EC.find_epubcheck
        EC.find_epubcheck = lambda p="": None
        try:
            r = EC.run_epubcheck("book.epub")
        finally:
            EC.find_epubcheck = orig
        self.assertFalse(r.ran)
        self.assertIn("未找到 epubcheck", r.summary())


@unittest.skipUnless(os.environ.get("EPUBCHECK_JAR") and os.path.isfile(os.environ.get("EPUBCHECK_JAR", "")),
                     "设置环境变量 EPUBCHECK_JAR 才运行真实 epubcheck")
class RealEpubcheckTest(TempEnvTestCase):
    def test_all_presets_pass_epubcheck(self):
        self.install_server(rich_server())
        for preset in ("duokan", "kindle", "epub3", "archive"):
            for sigil in (False, True):
                r = download_book(self.config(preset=preset, sigil=sigil, keep_workspace=True, epubcheck=True))
                self.assertTrue(r.epubcheck and r.epubcheck.ran, r.epubcheck and r.epubcheck.summary())
                self.assertEqual((r.epubcheck.errors, r.epubcheck.warnings), (0, 0),
                                 (preset, sigil, [m.line() for m in r.epubcheck.messages]))


if __name__ == "__main__":
    unittest.main()


class MultiPresetDownloadTest(TempEnvTestCase):
    """v4.21.1：一本书同时出多种格式，只下载一次。"""

    def test_two_presets_one_download(self):
        srv = self.install_server(rich_server())
        r = download_book(self.config(preset="duokan,kindle"))
        self.assertEqual(r.code, 0)
        self.assertEqual([os.path.basename(p) for p in r.epub_paths], ["测试书.epub", "测试书 [Kindle].epub"])
        self.assertEqual(srv.calls["e_0"], 5)
        self.assertIn('class="duokan-footnote"', read(r.epub_paths[0], "OEBPS/text/chapter-003.xhtml"))
        self.assertIn('<aside class="footnote"', read(r.epub_paths[1], "OEBPS/text/chapter-003.xhtml"))
        self.assertFalse(os.path.isdir(os.path.join(self.out, ".resume-695233")))   # 全部打完才清理
