# -*- coding: utf-8 -*-
"""剪贴板/批量输入的链接识别。"""
import unittest

from weread_dl.inputs import _extract_clipboard_reader_refs, _parse_batch_book_refs
from weread_dl.protocol import parse_book_ref, weread_e

DETAIL = "https://weread.qq.com/web/bookDetail/e2c320d0813ab96f1g0190a8"   # 3300124019
READER = "https://weread.qq.com/web/reader/ce032b305a9bc1ce0b0dd2a"        # 695233


class ClipboardLinkTest(unittest.TestCase):
    def ids(self, text):
        return _extract_clipboard_reader_refs(text)[0]

    def test_book_detail_link(self):
        # v4.18.3 回归：详情页链接以前不被剪贴板探测识别
        self.assertEqual(self.ids(DETAIL), ["3300124019"])

    def test_reader_link_with_fragment(self):
        self.assertEqual(self.ids(READER + "#outline?noScroll=1"), ["695233"])

    def test_app_share_link(self):
        url = "https://weread.qq.com/book-detail?type=1&senderVid=1&v=%s&wtheme=white" % weread_e("3300124019")
        self.assertEqual(self.ids(url), ["3300124019"])
        self.assertEqual(parse_book_ref(url), "3300124019")

    def test_links_inside_chinese_text_dedup(self):
        text = "推荐 %s，还有 %s。再贴一次 %s" % (DETAIL, READER, DETAIL)
        self.assertEqual(self.ids(text), ["3300124019", "695233"])

    def test_non_book_links_ignored(self):
        self.assertEqual(self.ids("https://weread.qq.com/web/category/rising https://example.com/web/reader/abc"), [])

    def test_batch_input_accepts_same_formats(self):
        refs, invalid = _parse_batch_book_refs("%s\n%s\n695233" % (DETAIL, READER))
        self.assertEqual(refs, ["3300124019", "695233"])
        self.assertEqual(invalid, [])


if __name__ == "__main__":
    unittest.main()
