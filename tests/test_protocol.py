# -*- coding: utf-8 -*-
import unittest

from weread_dl import protocol
from weread_dl.errors import ParseError
from tests.fakes import encode_payload, make_shards


class ProtocolTest(unittest.TestCase):
    def test_weread_e_known_vector(self):
        # 注释中记录的已验证值（与 koplugin / wr_hash 一致）
        self.assertEqual(protocol.weread_e("695233"), "ce032b305a9bc1ce0b0dd2a")

    def test_reader_url_roundtrip(self):
        url = protocol.reader_url_for("695233")
        self.assertEqual(protocol.parse_book_ref(url), "695233")
        self.assertEqual(protocol.parse_book_ref("695233"), "695233")

    def test_sign_is_deterministic_and_hex(self):
        q = protocol.sorted_query({"b": "x", "a": 1, "c": False})
        self.assertEqual(q, "a=1&b=x&c=false")
        s = protocol.weread_sign(q)
        self.assertEqual(s, protocol.weread_sign(q))
        int(s, 16)

    def test_content_params_avoid_psvts_collision(self):
        p = protocol.make_content_params("695233", "12", "PS")
        self.assertEqual(p["ps"], "PS")
        self.assertEqual(p["s"], protocol.weread_sign(protocol.sorted_query({k: v for k, v in p.items() if k != "s"})))

    def test_decode_roundtrip(self):
        for text in ["", "a", "abcd", "中文", "𠀀𪚥 😀 混排 ABC" * 40, "<p>%s</p>" % ("正文" * 4000)]:
            self.assertEqual(protocol.decode_encoded_payload(encode_payload(text)), text)

    def test_shards_md5_checked(self):
        shards = make_shards("<p>正文</p>" * 50)
        self.assertEqual(protocol.decode_content_shards(*shards), "<p>正文</p>" * 50)
        broken = shards[0][:40] + ("A" if shards[0][40] != "A" else "B") + shards[0][41:]
        with self.assertRaises(ParseError):
            protocol.decode_content_shards(broken, *shards[1:])
        with self.assertRaises(ParseError):
            protocol.checked_body("short")

    def test_txt_to_xhtml_escapes(self):
        self.assertEqual(protocol.txt_to_xhtml("a<b\n\n c "), "<p>a&lt;b</p>\n<p> c</p>")


if __name__ == "__main__":
    unittest.main()
