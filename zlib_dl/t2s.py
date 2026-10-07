# -*- coding: utf-8 -*-
"""繁体中文 → 简体中文（OpenCC tw2s/hk2s 同款词典与“最长匹配”转换，纯 Python、无外部依赖）。

只用于界面显示（图书详情等），不改动书目数据、文件名或下载内容。
"""

from __future__ import annotations

from typing import Dict, Optional, Tuple

_TABLES: Optional[Tuple[Tuple[Dict[str, str], int], ...]] = None


def _parse(blob: str) -> Tuple[Dict[str, str], int]:
    table = {}
    for line in blob.splitlines():
        key, _, value = line.partition("\t")
        if key and value:
            table[key] = value
    return table, max((len(k) for k in table), default=1)


def _tables():
    global _TABLES
    if _TABLES is None:
        from .t2s_data import TRAD_TO_SIMP, VARIANTS
        _TABLES = (_parse(VARIANTS), _parse(TRAD_TO_SIMP))
    return _TABLES


def _convert(text: str, table: Dict[str, str], longest: int) -> str:
    """正向最长匹配：先试多字词组，再逐字。"""
    out = []
    i, n = 0, len(text)
    while i < n:
        for size in range(min(longest, n - i), 0, -1):
            piece = text[i:i + size]
            hit = table.get(piece)
            if hit is not None:
                out.append(hit)
                i += size
                break
        else:
            out.append(text[i])
            i += 1
    return "".join(out)


def to_simplified(text: str) -> str:
    """繁体（含台湾、香港用字）转简体；非中文内容原样保留。"""
    if not text:
        return text or ""
    for table, longest in _tables():
        text = _convert(text, table, longest)
    return text


def has_traditional(text: str) -> bool:
    """文本中是否含有需要转换的繁体字。"""
    return bool(text) and to_simplified(text) != text
