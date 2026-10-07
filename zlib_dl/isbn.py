# -*- coding: utf-8 -*-
"""ISBN 清单：解析、校验与逐个检索。不含界面代码，便于测试。"""
from __future__ import annotations

import re
import time
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from .models import Book

MAX_BATCH = 100
_TOKEN_RE = re.compile(r"[0-9Xx][0-9Xx\-\s]{8,20}[0-9Xx]|[0-9Xx]{10,13}")


def _digits(text: str) -> str:
    return re.sub(r"[^0-9Xx]", "", str(text or "")).upper()


def valid_isbn10(code: str) -> bool:
    if not re.fullmatch(r"\d{9}[\dX]", code):
        return False
    total = sum((10 - i) * (10 if ch == "X" else int(ch)) for i, ch in enumerate(code))
    return total % 11 == 0


def valid_isbn13(code: str) -> bool:
    if not re.fullmatch(r"97[89]\d{10}", code):
        return False
    total = sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(code))
    return total % 10 == 0


def to_isbn13(code: str) -> str:
    code = _digits(code)
    if len(code) == 13:
        return code
    core = "978" + code[:9]
    check = (10 - sum(int(ch) * (1 if i % 2 == 0 else 3) for i, ch in enumerate(core)) % 10) % 10
    return core + str(check)


def isbn10_of(code13: str) -> str:
    if not code13.startswith("978"):
        return ""
    core = code13[3:12]
    total = sum((10 - i) * int(ch) for i, ch in enumerate(core))
    check = (11 - total % 11) % 11
    return core + ("X" if check == 10 else str(check))


def parse_isbn_list(text: str) -> Tuple[List[str], List[Dict[str, object]]]:
    """返回（去重后的 ISBN-13 列表, 无效项 [{line, text, reason}]）。

    每行可以有多个 ISBN，用空格、逗号、分号分隔；连字符和“ISBN”字样都会被忽略。
    """
    valid: List[str] = []
    invalid: List[Dict[str, object]] = []
    seen = set()
    for line_no, line in enumerate(str(text or "").splitlines(), 1):
        line = re.sub(r"(?i)isbn[-\s:：]*(1[03])?[:：]?", " ", line)
        for token in re.split(r"[\s,，;；、]+", line.strip()):
            if not token:
                continue
            code = _digits(token)
            if len(code) == 10 and valid_isbn10(code):
                code = to_isbn13(code)
            elif not (len(code) == 13 and valid_isbn13(code)):
                reason = "长度不是 10 或 13 位" if len(code) not in (10, 13) else "校验位不正确"
                invalid.append({"line": line_no, "text": token, "reason": reason})
                continue
            if code in seen:
                continue
            seen.add(code)
            valid.append(code)
    if len(valid) > MAX_BATCH:
        for code in valid[MAX_BATCH:]:
            invalid.append({"line": 0, "text": code, "reason": "超过单次 %d 条上限" % MAX_BATCH})
        valid = valid[:MAX_BATCH]
    return valid, invalid


def book_has_isbn(book: Book, code13: str) -> bool:
    found = {_digits(part) for part in re.split(r"[,;，；\s]+", book.isbn or "") if part.strip()}
    return code13 in found or (isbn10_of(code13) and isbn10_of(code13) in found)


def lookup(isbns: Sequence[str], search: Callable[[str], Sequence[Book]], *,
           group: Optional[Callable[[List[Book]], List[List[Book]]]] = None,
           cancel=None, progress: Optional[Callable[[int, Dict[str, object]], None]] = None,
           delay: float = 0.8) -> List[Dict[str, object]]:
    """逐个检索 ISBN。每项结果：{isbn, status: found|guess|missing|error, book, versions, note}。

    - found：结果中有书目的 ISBN 字段与之一致；
    - guess：没有 ISBN 一致的书，暂以第一条结果代替，需要人工核对；
    - 两次请求之间间隔 delay 秒，避免短时间内大量请求网站。
    """
    results = []
    for index, code in enumerate(isbns):
        if cancel is not None and cancel.is_set():
            break
        if index and delay:
            end = time.monotonic() + delay
            while time.monotonic() < end:
                if cancel is not None and cancel.is_set():
                    break
                time.sleep(0.05)
            if cancel is not None and cancel.is_set():
                break
        item: Dict[str, object] = {"isbn": code, "status": "missing", "book": None, "versions": [], "note": ""}
        try:
            books = list(search(code) or [])
        except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余
            item.update(status="error", note=str(exc) or exc.__class__.__name__)
        else:
            exact = [book for book in books if book_has_isbn(book, code)]
            candidates = exact or books[:1]
            if candidates:
                groups = group(candidates) if group else [candidates]
                item.update(status="found" if exact else "guess", book=groups[0][0], versions=groups[0],
                            note="" if exact else "书目 ISBN 不一致，请核对")
            else:
                item["note"] = "没有找到"
        results.append(item)
        if progress is not None:
            progress(index, item)
    return results
