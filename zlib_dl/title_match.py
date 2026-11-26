# -*- coding: utf-8 -*-
"""书名清单批量匹配：把“每行一本”的书名（可带作者）逐条检索，挑出最可能的版本。

支持的行格式（从豆瓣豆列、微信读书书单、表格里复制都行）：
    万历十五年
    万历十五年 / 黄仁宇        万历十五年 - 黄仁宇        万历十五年<Tab>黄仁宇
    《万历十五年》黄仁宇        1. 万历十五年，黄仁宇       [美]黄仁宇《万历十五年》
匹配依据：书名（繁简归一、去标点后比较）为主，作者为辅；同书多个版本按设置的格式偏好取首选（EPUB 优先）。
结果分三档：found（书名一致且作者不冲突）、guess（相近，需要核对）、missing（没找到）。
"""
from __future__ import annotations

import re
import time
from difflib import SequenceMatcher
from typing import Callable, Dict, List, Optional, Sequence

_NUMBERING = re.compile(r"^\s*(?:\d+|[一二三四五六七八九十]+)\s*[\.、．:：)）]\s*")
_SEPARATORS = re.compile(r"\s*(?:\t|\s/\s|／|\s[-—–]\s|\s?[|｜]\s?|，|,)\s*")
_ROLE = re.compile(r"\s*(?:著|编著|编|主编|译|撰|选编|校注|等著)\s*$")
_BRACKET_ROLE = re.compile(r"^[\[［【(（〔][^\]］】)）〕]{1,6}[\]］】)）〕]\s*")
_PUNCT = re.compile(r"[\s　·•・:：,，.。;；!！?？'\"“”‘’《》〈〉<>()（）\[\]［］【】〔〕{}—–\-_/／\\|｜]+")
_PAREN = re.compile(r"[(（\[［【〔][^)）\]］】〕]*[)）\]］】〕]")


def parse_title_list(text: str, *, limit: Optional[int] = None) -> List[Dict[str, object]]:
    """拆出每行的书名与作者；空行、重复行跳过。返回 [{line, text, title, author}]。

    默认解析全部行：书单动辄上千本（例如「阅读记录 2017-2024」就有 1104 本），
    早先这里按固定 200 条截断，界面上就会「认出 1105 本、只匹配 200 本」。
    确实需要限制单次条数时由调用方传 limit，并把截断的条数告诉用户，不做静默丢弃。
    """
    items, seen = [], set()
    for number, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        line = _NUMBERING.sub("", line).strip()
        title, author = line, ""
        quoted = re.search(r"《([^》]+)》", line)
        if quoted:
            title = quoted.group(1).strip()
            author = (line[:quoted.start()] + " " + line[quoted.end():]).strip(" ，,/-—|:：")
        else:
            parts = [part for part in _SEPARATORS.split(line) if part.strip()]
            if len(parts) >= 2:
                title, author = parts[0], parts[1]
        author = _ROLE.sub("", _BRACKET_ROLE.sub("", author.strip())).strip()
        title = title.strip()
        if not title:
            continue
        key = (normalize(title), normalize(author))
        if key in seen:
            continue
        seen.add(key)
        items.append({"line": number, "text": raw.strip(), "title": title, "author": author})
        if limit is not None and len(items) >= int(limit):
            break
    return items


def normalize(text: str, *, drop_parens: bool = False) -> str:
    from .t2s import to_simplified
    text = to_simplified(str(text or "")).lower()
    if drop_parens:
        text = _PAREN.sub("", text)
    return _PUNCT.sub("", text)


def title_score(wanted: str, found: str) -> float:
    """0–1：完全一致 1.0；去掉括号说明（修订版、第2版等）后一致 0.95；互相包含按长度比例；其余按相似度。"""
    a, b = normalize(wanted), normalize(found)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    if normalize(wanted, drop_parens=True) == normalize(found, drop_parens=True):
        return 0.95
    short, long = sorted((a, b), key=len)
    if short in long:
        return 0.6 + 0.3 * len(short) / len(long)
    return SequenceMatcher(None, a, b).ratio() * 0.9


def author_matches(wanted: str, found: str) -> Optional[bool]:
    """作者是否吻合：清单没写作者时返回 None（不参与判断）。"""
    a = normalize(_BRACKET_ROLE.sub("", wanted or ""))
    if not a:
        return None
    b = normalize(found)
    if not b:
        return None
    return a in b or b in a or SequenceMatcher(None, a, b).ratio() >= 0.6


def best_match(item: Dict[str, object], books, *, group=None) -> Dict[str, object]:
    """从一次检索结果里挑最佳书目：先按书名分，再看作者，最后按格式偏好分组取首选版本。"""
    scored = []
    for index, book in enumerate(books):
        score = title_score(str(item["title"]), getattr(book, "title", ""))
        author = author_matches(str(item.get("author") or ""), getattr(book, "author", ""))
        if author is True:
            score += 0.15
        elif author is False:
            score -= 0.25
        scored.append((score, -index, book, author))
    scored.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    if not scored or scored[0][0] < 0.55:
        return {"status": "missing", "book": None, "versions": [], "score": scored[0][0] if scored else 0.0,
                "note": "没有书名相近的结果" if scored else "没有找到"}
    top_score, _, top, author = scored[0]
    same = [book for score, _, book, _ in scored if score >= top_score - 0.05
            and normalize(getattr(book, "title", ""), drop_parens=True) == normalize(top.title, drop_parens=True)]
    groups = group(same) if group else [same]
    chosen = groups[0] if groups and groups[0] else [top]
    exact = title_score(str(item["title"]), top.title) >= 0.95 and author is not False
    note = ""
    if not exact:
        note = "书名相近，请核对" if author is not False else "作者不一致，请核对"
    elif len(same) > 1:
        note = "同书 %d 个版本，已按格式偏好选择" % len(same)
    return {"status": "found" if exact else "guess", "book": chosen[0], "versions": chosen,
            "score": round(top_score, 3), "note": note}


def match_titles(items: Sequence[Dict[str, object]], search: Callable[[str], Sequence], *,
                 group=None, cancel=None, progress=None, delay: float = 0.8) -> List[Dict[str, object]]:
    """逐条检索。每条先用“书名”搜；没有相近结果且书名带副标题时，再用主标题搜一次。"""
    results = []
    for index, item in enumerate(items):
        if cancel is not None and cancel.is_set():
            break
        if index and delay:
            end = time.monotonic() + delay
            while time.monotonic() < end and not (cancel is not None and cancel.is_set()):
                time.sleep(0.05)
            if cancel is not None and cancel.is_set():
                break
        result = dict(item)
        try:
            outcome = best_match(item, list(search(str(item["title"])) or []), group=group)
            main = re.split(r"[:：——]", str(item["title"]), maxsplit=1)[0].strip()
            if outcome["status"] == "missing" and main and main != item["title"]:
                outcome = best_match(dict(item, title=main), list(search(main) or []), group=group)
        except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余
            outcome = {"status": "error", "book": None, "versions": [], "score": 0.0,
                       "note": str(exc) or exc.__class__.__name__}
        result.update(outcome)
        results.append(result)
        if progress is not None:
            progress(index, result)
    return results
