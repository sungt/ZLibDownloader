# -*- coding: utf-8 -*-
"""章节完整性、脚注转换、XHTML 修复（含 v4.16.1 修复的回归用例）。"""
import re
import unittest
import xml.etree.ElementTree as ET

from weread_dl import postprocess as PP
from weread_dl.reader import Chapter as C


def xml_ok(fragment: str) -> bool:
    try:
        ET.fromstring('<body xmlns:epub="http://www.idpf.org/2007/ops">%s</body>' % fragment)
        return True
    except ET.ParseError:
        return False


class QualityTest(unittest.TestCase):
    def q(self, chapter, body):
        return PP.chapter_body_quality(chapter, body)

    def test_plate_page_with_image_passes(self):
        ok, *_ = self.q(C("1", "图版", words=120), '<h2>图版</h2><p><img src="../images/a.jpg"/></p><p>图1</p>')
        self.assertTrue(ok)

    def test_long_chapter_reduced_to_title_and_image_rejected(self):
        ok, *_ = self.q(C("1", "第三章", words=6000), '<h1>第三章</h1><p><img src="../images/b.jpg"/></p>')
        self.assertFalse(ok)

    def test_pure_image_front_matter_passes(self):
        # 《罪与罚》（bookId 3300197339）“文前”：目录标 1 字，正文只有 5 张图、0 个字（2026-10-05 实测）
        body = ('<p class="bleed-pic1" data-wr-wenqian="true"><img alt="" src="https://res.weread.qq.com/wrepub/a.png"'
                ' data-w="720px"/></p>' + ''.join('<div class="qrbodyPic"><img active="true" alt="" '
                'src="https://res.weread.qq.com/wrepub/p%d.png" style="width:100%%;"/></div>' % i for i in range(4)))
        ok, visible, expected, reason = self.q(C("55", "文前", words=1), body)
        self.assertTrue(ok, reason)
        self.assertEqual(visible, 0)

    def test_footnote_icon_is_not_content_image(self):
        ok, *_ = self.q(C("9", "第五章", words=150),
                        '<h1>第五章</h1><img class="qqreader-footnote" src="../images/note.png"/>')
        self.assertFalse(ok)

    def test_min_visible_never_exceeds_word_count(self):
        self.assertTrue(self.q(C("9", "题记", words=3), "<p>致友人</p>")[0])
        self.assertFalse(self.q(C("9", "题记", words=3), "<p></p>")[0])

    def test_tiny_dedication_slightly_below_word_count_passes(self):
        # 《帝王总统》（bookId 3300178669）“致词”：目录标 7 字，正文“致亚历山德拉”6 字（2026-10-05 实测）
        body = '<h1 title="致词"></h1>\n\n  <p class="content">致亚历山德拉</p>\n'
        ok, visible, expected, reason = self.q(C("5", "致词", words=7), body)
        self.assertTrue(ok, reason)
        self.assertEqual((visible, expected), (6, 7))
        # 极短章仍不接受空页或远低于一半的内容
        self.assertFalse(self.q(C("5", "致词", words=7), '<h1 title="致词"></h1><p>致</p>')[0])
        self.assertFalse(self.q(C("5", "致词", words=7), '<h1 title="致词"></h1>')[0])

    def test_short_chapter_floor_unchanged_from_16_words(self):
        # ≥16 字的章节底线仍是 8 字（与 v4.18.7 相同），不因极短章放宽而变松
        self.assertFalse(self.q(C("7", "题记", words=16), "<p>一二三四五六七</p>")[0])
        self.assertTrue(self.q(C("7", "题记", words=16), "<p>一二三四五六七八</p>")[0])

    def test_title_plus_whitespace_rejected(self):
        ok, *_ = self.q(C("2", "第一章 起源", words=3000), "<h1>第一章 起源</h1>" + "<p>\n     \n</p>" * 400)
        self.assertFalse(ok)

    def test_style_code_not_counted(self):
        ok, *_ = self.q(C("3", "序", words=200),
                        "<style>p{margin:0;padding:0;font-size:1em;line-height:1.8;text-indent:2em}</style><h1>序</h1>")
        self.assertFalse(ok)

    def test_visible_text_keeps_letters(self):
        self.assertEqual(PP._normalize_visible_text("<p>Sub Rosa est 2023</p>"), "SubRosaest2023")

    def test_normal_and_structural(self):
        self.assertTrue(self.q(C("4", "第二章", words=1500), "<h1>第二章</h1><p>%s</p>" % ("正文内容" * 300))[0])
        self.assertTrue(self.q(C("5", "第一编", words=0), "<h1>第一编</h1>")[0])
        parent = C("6", "总论", words=900, has_children=True)
        self.assertTrue(self.q(parent, "<h1>总论</h1>")[0])


def ref(h1, h2, n):
    return '<a href="#%s" id="%s"><span class="text-sup">[%d]</span></a>' % (h1, h2, n)


def de(h2, h1, n, t):
    return '<p class="content"><a href="#%s" id="%s"><span class="">[%d]</span></a> %s</p>' % (h2, h1, n, t)


H = lambda k: "%032x" % k  # noqa: E731
HEAD = '<p class="content"><span class="bold">【注释】</span></p>'


class FootnoteTest(unittest.TestCase):
    def test_merged_bodies_unique_ids(self):
        x = ("<p>甲%s乙</p>" % ref(H(1), H(2), 1) + HEAD + de(H(2), H(1), 1, "注一")
             + "<p>丙%s丁</p>" % ref(H(3), H(4), 1) + HEAD + de(H(4), H(3), 1, "注二"))
        out = PP.convert_numeric_footnotes(x)
        ids = re.findall(r'id="([^"]+)"', out)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(xml_ok(out))
        self.assertEqual(out.count(">[1]</a></sup>"), 2)

    def test_no_heading_still_balanced(self):
        out = PP.convert_numeric_footnotes("<p>甲%s乙</p>" % ref(H(5), H(6), 3) + de(H(6), H(5), 3, "注"))
        self.assertTrue(xml_ok(out), out)

    def test_ol_does_not_swallow_unrelated_lists(self):
        x = "<ul><li>无关</li></ul><p>甲%s</p>" % ref(H(7), H(8), 2) + de(H(8), H(7), 2, "注") + "<ul><li>文末列表</li></ul>"
        out = PP.convert_numeric_footnotes(x)
        self.assertTrue(xml_ok(out))
        self.assertLess(out.index("</ol>"), out.index("文末列表"))

    def test_icon_and_numeric_notes_coexist(self):
        body, block = PP.replace_reader_builtin_images(
            '<p>A<img alt="图标注" class="qqreader-footnote" src="../Images/note.png"/></p>')
        mixed = PP.convert_numeric_footnotes(body + "\n" + block + "<p>B%s</p>" % ref(H(9), H(10), 1)
                                             + de(H(10), H(9), 1, "数字注"))
        ids = re.findall(r'id="([^"]+)"', mixed)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertTrue(xml_ok(mixed))

    def test_icon_note_text_from_alt(self):
        body, block = PP.replace_reader_builtin_images(
            '<p>正文<img alt="注释&amp;全文" class="qqreader-footnote" src="x.png"/></p>')
        self.assertIn('href="#note_1"', body)
        self.assertIn("注释&amp;全文", block)

    def test_unreferenced_definition_has_no_dangling_backlink(self):
        out = PP.convert_numeric_footnotes("<p>text-sup</p>" + de(H(11), H(12), 4, "孤立注"))
        self.assertNotIn("#noteref_", out)


class XhtmlFixTest(unittest.TestCase):
    def test_extract_body_merges_all(self):
        src = "<html><body><h1>标题</h1></body></html><html><body><p>正文</p></body></html>"
        self.assertEqual(PP.extract_body(src), "<h1>标题</h1>\n<p>正文</p>")
        self.assertEqual(PP.body_fragment_count(src), 2)

    def test_dedup_attributes(self):
        out = PP.dedup_tag_attributes('<img data-w="1" src="a" data-w="2"/>')
        self.assertEqual(out.count("data-w"), 1)
        self.assertIn('data-w="1"', out)
        self.assertTrue(xml_ok(out))

    def test_entities(self):
        self.assertEqual(PP.fix_undefined_entities("a&nbsp;b&amp;c&mdash;"), "a b&amp;c—")

    def test_css_zero_font_fixed_conservatively(self):
        self.assertEqual(PP.sanitize_book_css("p.x{font-size:0}"), "p.x{font-size:1em}")
        # 有隐藏/布局意图的保留不动
        self.assertEqual(PP.sanitize_book_css(".hide{font-size:0;display:none}"), ".hide{font-size:0;display:none}")


if __name__ == "__main__":
    unittest.main()
