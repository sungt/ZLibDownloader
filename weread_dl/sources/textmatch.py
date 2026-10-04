# -*- coding: utf-8 -*-
"""书名/作者规范化与相似度计算（匹配打分的基础）。"""

from __future__ import annotations

import difflib
import html
import re
import unicodedata
from typing import List


def _normalize_match_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", html.unescape(str(value or ""))).lower()
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", value)


def _title_core(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).strip()
    parts = re.split(r"\s*[:：]\s*|\s*[（(]\s*(?:第?\d+版|修订版|新版|全\d+册).*", value, maxsplit=1)
    return _normalize_match_text(parts[0] if parts else value)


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
