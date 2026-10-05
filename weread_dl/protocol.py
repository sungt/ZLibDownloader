# -*- coding: utf-8 -*-
"""微信读书 Web 协议：_e() 编码、请求签名、正文分片解码、书籍链接解析。"""

from __future__ import annotations

import base64
import hashlib
import html
import random
import re
import time
import urllib.request
from typing import Any, Dict, Iterable, List, Optional

from .config import ROOT
from .errors import ParseError

# ══════════════════════════════════════════════════════════════════════
# 1. _e() 编码 / 签名（端口自 weread/lib/protocol.lua，与 wr_hash 同算法）
#    已验证: _e("695233") == "ce032b305a9bc1ce0b0dd2a"
#    注意: koplugin 版支持非数字输入（type_flag="4", 按字符码转 hex），
#          v1 wr_hash 只支持数字；本章节目录的 chapterUid 是数字，两者一致。
# ══════════════════════════════════════════════════════════════════════
def md5_hex(value) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.md5(value).hexdigest()


def weread_e(value) -> str:
    s = str(value)
    h = md5_hex(s)
    result = h[:3]

    if re.fullmatch(r"\d+", s):
        chunks = [format(int(s[i:i + 9]), "x") for i in range(0, len(s), 9)]
        type_flag = "3"
    else:
        chunks = ["".join(format(ord(ch), "x") for ch in s)]
        type_flag = "4"

    result += type_flag + "2" + h[-2:]
    for index, chunk in enumerate(chunks):
        result += format(len(chunk), "x").zfill(2) + chunk
        if index < len(chunks) - 1:
            result += "g"

    if len(result) < 20:
        result += h[:20 - len(result)]

    result += md5_hex(result)[:3]
    return result


def weread_sign(query: str) -> str:
    """JS 位运算哈希：种子 0x15051505，双通道奇偶异或，0x7fffffff 掩码"""
    a = 0x15051505
    b = a
    length = len(query)
    i = length - 1
    while i > 0:
        a = (a ^ (ord(query[i]) << ((length - i) % 30))) & 0x7FFFFFFF
        b = (b ^ (ord(query[i - 1]) << (i % 30))) & 0x7FFFFFFF
        i -= 2
    return format(a + b, "x").lower()


def _js_string(value) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    return str(value)


def sorted_query(params: Dict[str, Any]) -> str:
    return "&".join(
        "%s=%s" % (k, urllib.parse.quote(_js_string(params[k]), safe=""))
        for k in sorted(params.keys())
    )


def make_content_params(book_id: str, chapter_uid, psvts: str,
                        *, style: bool = False, sc: int = 1) -> Dict[str, Any]:
    ct_value = int(time.time())
    ct = str(ct_value)
    if weread_e(ct) == psvts:      # 避免与 psvts 同值（protocol.lua 同款保护）
        ct_value += 1
        ct = str(ct_value)
    params: Dict[str, Any] = {
        "b": weread_e(book_id),
        "c": weread_e(chapter_uid),
        "r": str(random.randint(0, 9999) ** 2),
        "ct": ct,
        "ps": psvts,
        "pc": weread_e(ct),
        "sc": sc,
        "prevChapter": False,
        "st": 1 if style else 0,
    }
    params["s"] = weread_sign(sorted_query(params))
    return params


def reader_url_for(book_id: str, chapter_uid=None) -> str:
    url = ROOT + "/web/reader/" + weread_e(book_id)
    if chapter_uid is not None:
        url += "k" + weread_e(chapter_uid)
    return url


# ══════════════════════════════════════════════════════════════════════
# 2. 正文分片解码（端口自 content.lua / fetch_weread_epub.py）
#    流程: 校验 MD5 前缀 → 拼接 → 去首字符 → 逆字符交换 → base64url → UTF-8 修复
# ══════════════════════════════════════════════════════════════════════
def checked_body(response_text: str) -> str:
    # v2.4：不能把“过短异常响应”静默当作空分片。旧逻辑 len<=32 直接返回空串，
    # 若某个 e_0/e_1/e_3 临时返回异常短内容，剩余分片仍可能解出只有标题的 XHTML。
    # 现在：不足 32 字符直接报错；恰好 32 字符时也必须是空正文的合法 MD5。
    if len(response_text) < 32:
        raise ParseError("分片响应异常过短：%d 字符" % len(response_text))
    expected = response_text[:32]
    body = response_text[32:]
    actual = md5_hex(body).upper()
    if actual != expected:
        raise ParseError("分片 MD5 校验失败: expected=%s actual=%s" % (expected, actual))
    return body


def swap_positions(encoded: str) -> List[int]:
    length = len(encoded)
    if length < 4:
        return []
    if length < 11:
        return [0, 2]
    n = min(4, (length + 9) // 10)
    tmp = ""
    for i in range(length - 1, length - n - 1, -1):
        tmp += str(int(bin(ord(encoded[i]))[2:], 4))
    result: List[int] = []
    m = length - n - 2
    step = len(str(m))
    i = 0
    while len(result) < 10 and i + step < len(tmp):
        result.append(int(tmp[i:i + step]) % m)
        result.append(int(tmp[i + 1:i + 1 + step]) % m)
        i += step
    return result


def reverse_swaps(encoded: str, positions: List[int]) -> str:
    chars = list(encoded)
    for i in range(len(positions) - 1, -1, -2):
        for k in (1, 0):
            left = positions[i] + k
            right = positions[i - 1] + k
            chars[left], chars[right] = chars[right], chars[left]
    return "".join(chars)


def repair_utf8(binary_text: str) -> str:
    """base64 解出的字节按 latin-1 读成了 str，这里把多字节序列拼回 Unicode"""
    out: List[str] = []
    i = 0
    n = len(binary_text)
    while i < n:
        b0 = ord(binary_text[i])
        if 0xC0 <= b0 <= 0xDF and i + 1 < n:
            b1 = ord(binary_text[i + 1])
            if 0x80 <= b1 <= 0xBF:
                out.append(chr(((b0 & 0x1F) << 6) | (b1 & 0x3F)))
                i += 2
                continue
        if 0xE0 <= b0 <= 0xEF and i + 2 < n:
            b1 = ord(binary_text[i + 1])
            b2 = ord(binary_text[i + 2])
            if 0x80 <= b1 <= 0xBF and 0x80 <= b2 <= 0xBF:
                out.append(chr(((b0 & 0x0F) << 12) | ((b1 & 0x3F) << 6) | (b2 & 0x3F)))
                i += 3
                continue
        # 合法 UTF-8 的 4 字节序列首字节只能是 0xF0-0xF4（U+10000–U+10FFFF）；
        # 0xF5-0xF7 非法，若强行拼码点会超过 0x10FFFF 导致 chr() 抛错。
        if 0xF0 <= b0 <= 0xF4 and i + 3 < n:
            b1 = ord(binary_text[i + 1])
            b2 = ord(binary_text[i + 2])
            b3 = ord(binary_text[i + 3])
            if 0x80 <= b1 <= 0xBF and 0x80 <= b2 <= 0xBF and 0x80 <= b3 <= 0xBF:
                cp = ((b0 & 0x07) << 18) | ((b1 & 0x3F) << 12) | \
                     ((b2 & 0x3F) << 6) | (b3 & 0x3F)
                if cp <= 0x10FFFF:
                    out.append(chr(cp))
                    i += 4
                    continue
        out.append(binary_text[i])
        i += 1
    return "".join(out)


def decode_encoded_payload(encoded_payload: str) -> str:
    if not encoded_payload:
        return ""
    encoded_payload = encoded_payload[1:]
    reordered = reverse_swaps(encoded_payload, swap_positions(encoded_payload))
    b64 = re.sub(r"[^A-Za-z0-9+/]", "", reordered.replace("-", "+").replace("_", "/"))
    padding = "=" * (-len(b64) % 4)
    binary = base64.b64decode(b64 + padding).decode("latin-1")
    return repair_utf8(binary)


def decode_content_shards(*shards: str) -> str:
    payload = "".join(checked_body(s) for s in shards if s)
    return decode_encoded_payload(payload)


def txt_to_xhtml(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    paragraphs = ["<p>%s</p>" % html.escape(line.rstrip())
                  for line in lines if line.strip()]
    return "\n".join(paragraphs)


# ══════════════════════════════════════════════════════════════════════
# 9. 书籍标识解析（与 v1 一致：支持数字 ID / reader URL / bookDetail URL）
# ══════════════════════════════════════════════════════════════════════
_RE_READER = re.compile(r"/web/reader/([0-9a-zA-Z]+)")
_RE_DETAIL = re.compile(r"/web/bookDetail/([0-9a-zA-Z]+)")
_RE_BOOKID = re.compile(r"[?&]bookId=(\d+)")
_RE_SHARE_V = re.compile(r"/book-detail\?(?:[^#\s]*&)?v=([0-9a-zA-Z]+)")   # App 分享链接


def unwr_hash(encoded: str) -> str:
    """从编码 ID 反解十进制 bookId（穷举切分 + wr_hash 验证，与 v1 同算法）"""
    import itertools
    enc = (encoded or "").strip()
    if len(enc) < 12 or not re.fullmatch(r"[0-9a-fg]+", enc):
        return ""

    def _parse(parts: str) -> Optional[List[int]]:
        chunks: List[int] = []
        i = 0
        while i < len(parts):
            if parts[i] == "g":
                i += 1
                if i >= len(parts) or not chunks:
                    return None
                continue
            if i + 2 > len(parts):
                return None
            try:
                n = int(parts[i:i + 2], 16)
            except ValueError:
                return None
            if n <= 0 or i + 2 + n > len(parts):
                return None
            try:
                chunks.append(int(parts[i + 2:i + 2 + n], 16))
            except ValueError:
                return None
            i += 2 + n
        return chunks or None

    def _variants(chunks: List[int]) -> Iterable[str]:
        opts: List[List[str]] = []
        for c in chunks:
            base = str(c)
            cand = [base] + [base.zfill(k) for k in range(len(base) + 1, 10)]
            opts.append(cand)
        yield "".join(str(c) for c in chunks)
        yield "".join(str(c).zfill(9) for c in chunks)
        if len(opts) > 1:
            for combo in itertools.product(*opts):
                yield "".join(combo)

    for total in range(20, len(enc) - 3 + 1):
        body = enc[7:total]
        if not body or len(body) > 40:
            continue
        for cut in range(len(body), 0, -1):
            chunks = _parse(body[:cut])
            if not chunks or len(chunks) > 6:
                continue
            for cand in _variants(chunks):
                if cand and weread_e(cand) == enc:
                    return cand
    return ""


def parse_book_ref(ref: str) -> str:
    if not ref:
        return ""
    s = ref.strip().strip("\"'").split("#")[0]
    m = _RE_BOOKID.search(s)
    if m:
        return m.group(1)
    for rx in (_RE_READER, _RE_DETAIL, _RE_SHARE_V):
        m = rx.search(s)
        if m:
            v = m.group(1).split("k", 1)[0]
            num = unwr_hash(v)
            return num or v
    if re.fullmatch(r"\d+", s):
        return s
    if re.fullmatch(r"[0-9a-zA-Z]{5,}", s):
        return unwr_hash(s) or s
    return ""


def weread_book_detail_url(book_id: str, preferred_url: str = "") -> str:
    """返回可在浏览器打开的微信读书书目详情页。

    微信读书 Web 的 bookDetail 路由需要 encodeId，不能直接使用数字 bookId。
    对正常数字 bookId 始终现场生成 /web/bookDetail/<encodeId>；只有无法得到
    数字 bookId 时才尝试复用已有的 Reader/bookDetail URL。
    """
    bid = str(book_id or "").strip()
    if bid.isdigit():
        return ROOT + "/web/bookDetail/" + weread_e(bid)

    raw = html.unescape(str(preferred_url or "").strip())
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = ROOT + raw

    # 若只有 encodeId Reader 链接，转换成同一 encodeId 的书目详情页。
    m = _RE_DETAIL.search(raw)
    if m and m.group(1):
        return ROOT + "/web/bookDetail/" + m.group(1)
    m = _RE_READER.search(raw)
    if m and m.group(1):
        return ROOT + "/web/bookDetail/" + m.group(1).split("k", 1)[0]
    return raw
