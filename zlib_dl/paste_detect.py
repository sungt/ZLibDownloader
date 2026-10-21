# -*- coding: utf-8 -*-
"""主窗口 Ctrl+V：识别剪贴板内容走对应的批量功能（不依赖 Tk）。

- 书目链接（/book/ID/Hash）：至少一条有效 → “导入书目链接”；
- ISBN：识别出的 ISBN 覆盖了大部分行 → “按 ISBN 批量查找”；
- 多行文字：→ “按书名清单批量匹配”；
- 单行文字：→ 直接在搜索页搜索。
"""

from __future__ import annotations

import re
from typing import Tuple

# 一行一个或多个 ISBN：可带“ISBN”字样、连字符、空格；10 位或 13 位（末位可为 X）
_ISBN_LINE = re.compile(r"(?:(?:ISBN(?:-1[03])?[:：]?\s*)?(?:\d[\d\- ]{8,15}[\dXx])[\s,，;；]*)+", re.I)

MAX_TEXT = 200_000   # 太长的剪贴板内容不识别（多半是整篇文章）


def classify(text: str) -> Tuple[str, int]:
    """返回 (类别, 条数)：links / isbn / titles / query；无法识别返回 ("", 0)。"""
    text = str(text or "").strip()
    if not text or len(text) > MAX_TEXT:
        return "", 0
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if any("/book/" in line for line in lines):
        from .data_tools import parse_book_links
        try:
            books, _ = parse_book_links("\n".join(lines[:200]))
        except ValueError:
            books = []
        if books:
            return "links", len(books)
    # 每行都是（或几乎都是）ISBN 样式才算 ISBN 清单；书名里偶尔夹一个数字串不算。
    # 校验位错的也算（查找窗口会逐条指出哪一行无效）。
    looks = sum(1 for line in lines if _ISBN_LINE.fullmatch(line))
    if looks and looks * 5 >= len(lines) * 4:
        return "isbn", looks
    if len(lines) >= 2:
        return "titles", len(lines)
    if len(lines[0]) <= 200:
        return "query", 1
    return "", 0
