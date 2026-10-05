# -*- coding: utf-8 -*-
"""书名/作者规范化与相似度计算（匹配打分的基础）。"""

from __future__ import annotations

import difflib
import html
import re
import unicodedata
from typing import List

from .t2s import to_simplified


def _normalize_match_text(value: str) -> str:
    # v4.20：繁体转简体后再比较（《槍炮、病菌與鋼鐵》=《枪炮、病菌与钢铁》）
    value = to_simplified(unicodedata.normalize("NFKC", html.unescape(str(value or "")))).lower()
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", value)


_SUBTITLE_SPLIT_RE = re.compile(r"\s*(?:[:：]|——|—|–|\s-\s|·\s)\s*")
_TRAILING_BRACKET_RE = re.compile(r"\s*[（(【\[〔][^（()）【】\[\]〔〕]{0,40}[）)】\]〕]\s*$")


def title_core_raw(value: str) -> str:
    """书名主干（未归一化）：去掉副标题（： —— — –）和末尾的括号说明（插图版、精装、丛书名、卷次……）。

    v4.20：以前只按“：”和少数版本词切分，《万历十五年——中国明朝的衰落》《活着（精装版）》都对不上原书名。
    卷次另由 volume_token() 单独比较，这里一并去掉不影响“上/下册不能互配”。
    """
    value = unicodedata.normalize("NFKC", str(value or "")).strip()
    core = _SUBTITLE_SPLIT_RE.split(value, maxsplit=1)[0].strip() or value
    for _ in range(3):
        stripped = _TRAILING_BRACKET_RE.sub("", core).strip()
        if not stripped or stripped == core:
            break
        core = stripped
    return core


def _title_core(value: str) -> str:
    return _normalize_match_text(title_core_raw(value))


def _similarity(a: str, b: str) -> float:
    a = _normalize_match_text(a)
    b = _normalize_match_text(b)
    if not a or not b:
        return 0.0
    return 1.0 if a == b else difflib.SequenceMatcher(None, a, b).ratio()


def _author_parts(value: str) -> List[str]:
    value = unicodedata.normalize("NFKC", html.unescape(str(value or "")))
    # 豆瓣常见：[美]作者 / 译者；微信读书通常只保留作者本名。
    value = re.sub(r"[\[【（(][^\]】）)]{1,12}[\]】）)]", " ", value)
    value = re.sub(r"(?i)\b(?:author|translator|editor)\b", " ", value)
    value = re.sub(r"(?:著|编著|主编|编|译|翻译)\s*$", "", value)
    raw_parts = re.split(r"\s*(?:/|／|、|,|，|;|；|&|和|与)\s*", value)
    parts: List[str] = []
    for part in raw_parts:
        cleaned = _normalize_match_text(re.sub(r"(?:著|编著|主编|编|译|翻译)", "", part))
        if len(cleaned) >= 2 and cleaned not in parts:
            parts.append(cleaned)
    whole = _normalize_match_text(value)
    if whole and whole not in parts:
        parts.append(whole)
    return parts


def _author_similarity(a: str, b: str) -> float:
    aa, bb = _author_parts(a), _author_parts(b)
    if not aa or not bb:
        return 0.0
    best = 0.0
    for x in aa:
        for y in bb:
            if x == y:
                return 1.0
            if len(x) >= 3 and len(y) >= 3 and (x in y or y in x):
                best = max(best, 0.96)
            else:
                best = max(best, difflib.SequenceMatcher(None, x, y).ratio())
    return best


def _author_coverage(a: str, b: str) -> float:
    """严格模式使用：豆瓣列出的作者/译者中，有多少能在微信读书作者字段找到对应。"""
    aa = _author_parts(a)
    bb = _author_parts(b)
    if not aa or not bb:
        return 0.0
    # _author_parts 最后可能包含“所有名字拼接后的整体”；剔除包含其它短项的整体项。
    def atomic(parts: List[str]) -> List[str]:
        out=[]
        for x in parts:
            if any(y != x and len(y) >= 2 and y in x for y in parts):
                continue
            if x not in out:
                out.append(x)
        return out or parts[:1]
    aa = atomic(aa); bb = atomic(bb)
    matched = 0
    for x in aa:
        best = 0.0
        for y in bb:
            if x == y:
                best = 1.0; break
            if len(x) >= 3 and len(y) >= 3 and (x in y or y in x):
                best = max(best, 0.96)
            else:
                best = max(best, difflib.SequenceMatcher(None, x, y).ratio())
        if best >= 0.72:
            matched += 1
    return matched / float(len(aa)) if aa else 0.0


# ── v4.19.1：分卷识别（上/中/下、第一卷、卷二、第3册、Ⅱ、（2））────────────
# 豆瓣《明朝那些事儿（上）》曾被自动匹配到微信读书《……（下）》：两者相似度很高，
# 必须把“卷次”当作身份信息单独比较。
_CN_DIGITS = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9}
_ROMAN = {"Ⅰ": 1, "Ⅱ": 2, "Ⅲ": 3, "Ⅳ": 4, "Ⅴ": 5, "Ⅵ": 6, "Ⅶ": 7, "Ⅷ": 8, "Ⅸ": 9, "Ⅹ": 10, "Ⅺ": 11, "Ⅻ": 12}
_UPPER_LOWER = {"上": "上", "中": "中", "下": "下"}
_NUM = r"[0-9零〇一二两三四五六七八九十百]+"
_VOLUME_PATTERNS = [
    re.compile(r"第\s*(%s)\s*[卷册部辑编集]" % _NUM),
    re.compile(r"[卷册]\s*(%s)(?![0-9零〇一二两三四五六七八九十百])" % _NUM),
    re.compile(r"(?<![全共])(?<![全共][0-9零〇一二两三四五六七八九十百])(%s)\s*[卷册](?![子数])" % _NUM),
    re.compile(r"[（(【\[]\s*(%s)\s*[）)】\]]" % _NUM),
]
_UL_PATTERNS = [
    re.compile(r"[（(【\[]\s*([上中下])\s*(?:[卷册部编集])?\s*[）)】\]]"),
    re.compile(r"([上中下])\s*[卷册部编集](?![子])"),
    re.compile(r"[·・\s]([上中下])\s*$"),
]


def _cn_number(text: str) -> int:
    text = text.strip()
    if text.isdigit():
        return int(text)
    total, cur = 0, 0
    for ch in text:
        if ch in _CN_DIGITS:
            cur = _CN_DIGITS[ch]
        elif ch == "十":
            total += (cur or 1) * 10
            cur = 0
        elif ch == "百":
            total += (cur or 1) * 100
            cur = 0
    return total + cur


def volume_token(title: str) -> str:
    """从书名里取出卷次标识：'上'/'中'/'下' 或 '1'、'2'……；没有返回空串。"""
    raw = value_or_empty(title)
    for ch, n in _ROMAN.items():
        if ch in raw:
            return str(n)
    value = unicodedata.normalize("NFKC", raw)
    if re.search(r"[全共]\s*%s\s*[卷册]" % _NUM, value) and not re.search(r"第\s*%s\s*[卷册]" % _NUM, value):
        value = re.sub(r"[（(]?\s*[全共]\s*%s\s*[卷册]\s*[）)]?" % _NUM, "", value)
    for pat in _UL_PATTERNS:
        m = pat.search(value)
        if m:
            return _UPPER_LOWER[m.group(1)]
    for pat in _VOLUME_PATTERNS:
        m = pat.search(value)
        if m:
            n = _cn_number(m.group(1))
            if 0 < n < 1000:
                return str(n)
    return ""


def value_or_empty(value) -> str:
    return "" if value is None else str(value)



def volume_relation(a: str, b: str) -> str:
    """比较两个书名的卷次：none（都没有）/ same / conflict（明确不同）/ uncertain（只有一边有，或写法不可比）。"""
    va, vb = volume_token(a), volume_token(b)
    if not va and not vb:
        return "none"
    if not va or not vb:
        return "uncertain"
    if va == vb:
        return "same"
    if va.isdigit() == vb.isdigit():
        return "conflict"
    return "uncertain"          # 上/下 与 数字卷次无法确定对应
