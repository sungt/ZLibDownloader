# -*- coding: utf-8 -*-
"""收录规则：最近收录每次刷新发现新书时，按规则自动挑书（加入待开始 / 直接下载 / 只标出）。

背景：日常最花时间的是在“最近收录”里逐页看、逐本挑（两周约 850 本，大多手工挑出）。
规则把这种固定的挑书习惯写下来，由程序在每次刷新（含后台自动刷新）时替你做第一遍筛选。

每条规则保存在 Settings.newbook_rules（普通 dict，便于 JSON 存取）：
    id, name, enabled,
    include       书名 / 作者 / 出版社 含任一关键词（空格、逗号或顿号分隔；留空 = 不限）
    exclude       含任一排除词就不要（例如网文常见词：穿书 快穿 总裁 重生）
    authors       作者含任一（留空 = 不限）
    publishers    出版社含任一（留空 = 不限）
    variants      简繁：[] 不限，或 ["zh-Hans"] / ["zh-Hant"] / 两者
    formats       格式：[] 不限，或 ["EPUB", "PDF", ...]
    year_from     出版年不早于（0 = 不限）
    action        mark 只标出 / planned 加入待开始 / download 直接下载
    skip_owned    本地已有这本书（任何版本）就跳过，默认开
    daily_limit   每天最多自动加入几本（0 = 不限；只对 planned / download 生效）
    today, today_count, total   今天的日期与已加入数、累计加入数

只认“本次刷新确认此前没出现过”的新书（SearchPage.new_ids）：第一次刷新、翻看旧页都不会触发。
本模块不联网、不依赖 Tk。
"""
from __future__ import annotations

import re
import uuid
from datetime import date
from typing import Any, Dict, Iterable, List, Optional, Tuple

ACTIONS = {"mark": "只标出", "planned": "加入待开始", "download": "直接下载"}
VARIANTS = {"zh-Hans": "简体", "zh-Hant": "繁体"}
FORMATS = ("EPUB", "PDF", "MOBI", "AZW3", "DJVU", "FB2", "TXT")
MAX_RULES = 30
DEFAULT_DAILY_LIMIT = 20
_SPLIT = re.compile(r"[\s,，、;；|/]+")


def split_words(text: Any) -> List[str]:
    """“历史 政治，社会” → ["历史", "政治", "社会"]；去重保序，忽略大小写差异。"""
    seen, words = set(), []
    for word in _SPLIT.split(str(text or "")):
        word = word.strip()
        if word and word.casefold() not in seen:
            seen.add(word.casefold())
            words.append(word)
    return words


def _words_text(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        value = " ".join(str(item) for item in value)
    return " ".join(split_words(value))


def normalize_rule(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None

    def number(key, default=0, low=0, high=10 ** 6):
        value = raw.get(key)
        if value is None or value == "":
            return default            # 没填才用默认值；填 0 就是 0（每日上限 0 = 不限）
        try:
            return max(low, min(high, int(value)))
        except (TypeError, ValueError):
            return default
    action = raw.get("action") if raw.get("action") in ACTIONS else "mark"
    variants = [v for v in (raw.get("variants") or []) if v in VARIANTS]
    formats = [str(f).upper() for f in (raw.get("formats") or []) if str(f).upper() in FORMATS]
    rule = {
        "id": str(raw.get("id") or uuid.uuid4().hex[:10]),
        "name": str(raw.get("name") or "").strip()[:40],
        "enabled": bool(raw.get("enabled", True)),
        "include": _words_text(raw.get("include"))[:300],
        "exclude": _words_text(raw.get("exclude"))[:300],
        "authors": _words_text(raw.get("authors"))[:300],
        "publishers": _words_text(raw.get("publishers"))[:300],
        "variants": list(dict.fromkeys(variants)),
        "formats": list(dict.fromkeys(formats)),
        "year_from": number("year_from", 0, 0, 9999),
        "action": action,
        "skip_owned": bool(raw.get("skip_owned", True)),
        "daily_limit": number("daily_limit", DEFAULT_DAILY_LIMIT, 0, 500),
        "today": str(raw.get("today") or ""),
        "today_count": number("today_count"),
        "total": number("total"),
    }
    if not rule["name"]:
        rule["name"] = describe(rule)[:40] or "收录规则"
    return rule


def normalize_rules(raw: Any) -> List[Dict[str, Any]]:
    rules, seen = [], set()
    for item in raw if isinstance(raw, list) else []:
        rule = normalize_rule(item)
        if rule is not None and rule["id"] not in seen:
            seen.add(rule["id"])
            rules.append(rule)
    return rules[:MAX_RULES]


def new_rule(**fields) -> Dict[str, Any]:
    return normalize_rule(dict(fields, id=uuid.uuid4().hex[:10]))


def is_empty(rule: Dict[str, Any]) -> bool:
    """一个条件都没填的规则会匹配所有新书：保存时拒绝自动下载这种规则。"""
    return not any(rule.get(key) for key in ("include", "authors", "publishers", "variants", "formats", "year_from"))


def describe(rule: Dict[str, Any]) -> str:
    """一行条件摘要，例：“含 历史 政治 · 排除 穿书 · 繁体 · EPUB · 2020 年起”。"""
    parts = []
    if rule.get("include"):
        parts.append("含 " + rule["include"])
    if rule.get("authors"):
        parts.append("作者 " + rule["authors"])
    if rule.get("publishers"):
        parts.append("出版社 " + rule["publishers"])
    if rule.get("exclude"):
        parts.append("排除 " + rule["exclude"])
    if rule.get("variants"):
        parts.append("/".join(VARIANTS[v] for v in rule["variants"]))
    if rule.get("formats"):
        parts.append("/".join(rule["formats"]))
    if rule.get("year_from"):
        parts.append("%d 年起" % rule["year_from"])
    return " · ".join(parts) or "不限条件"


def _contains_any(text: str, words: Iterable[str]) -> bool:
    lowered = text.casefold()
    return any(word.casefold() in lowered for word in words)


def _year(value: Any) -> int:
    match = re.search(r"(\d{4})", str(value or ""))
    return int(match.group(1)) if match else 0


def matches(rule: Dict[str, Any], book) -> bool:
    """书目是否符合这条规则（不看启用状态、不看每日上限、不看本地是否已有）。"""
    title = str(getattr(book, "title", "") or "")
    author = str(getattr(book, "author", "") or "")
    publisher = str(getattr(book, "publisher", "") or "")
    everything = " ".join((title, author, publisher))
    if rule.get("exclude") and _contains_any(everything, split_words(rule["exclude"])):
        return False
    if rule.get("include") and not _contains_any(everything, split_words(rule["include"])):
        return False
    if rule.get("authors") and not _contains_any(author, split_words(rule["authors"])):
        return False
    if rule.get("publishers") and not _contains_any(publisher, split_words(rule["publishers"])):
        return False
    if rule.get("variants"):
        if str(getattr(book, "language_classified", "") or "") not in rule["variants"]:
            return False
    if rule.get("formats"):
        extension = str(getattr(book, "extension", "") or "").upper().lstrip(".")
        if extension not in rule["formats"]:
            return False
    if rule.get("year_from"):
        year = _year(getattr(book, "year", ""))
        if not year or year < int(rule["year_from"]):
            return False
    return True


def first_match(rules: Iterable[Dict[str, Any]], book) -> Optional[Dict[str, Any]]:
    """按顺序找第一条启用且符合的规则（规则列表靠前的优先）。"""
    for rule in rules:
        if rule.get("enabled", True) and matches(rule, book):
            return rule
    return None


def remaining_today(rule: Dict[str, Any], today: Optional[date] = None) -> int:
    """今天还能自动加入几本；不限时返回一个很大的数。"""
    limit = int(rule.get("daily_limit") or 0)
    if not limit:
        return 10 ** 6
    used = int(rule.get("today_count") or 0) if rule.get("today") == (today or date.today()).isoformat() else 0
    return max(0, limit - used)


def record_added(rule: Dict[str, Any], count: int, today: Optional[date] = None) -> Dict[str, Any]:
    """返回记过账的新规则 dict（不修改原对象）。"""
    stamp = (today or date.today()).isoformat()
    used = int(rule.get("today_count") or 0) if rule.get("today") == stamp else 0
    return dict(rule, today=stamp, today_count=used + count, total=int(rule.get("total") or 0) + count)


def plan(rules: List[Dict[str, Any]], books, *, owned=None, today: Optional[date] = None
         ) -> Tuple[Dict[str, List[Any]], Dict[str, List[Any]], List[Tuple[Any, str]]]:
    """为一批新书安排动作。

    返回 (to_queue, marked, skipped)：
    - to_queue：{规则 id: [要加入的书]}（action 为 planned / download，已扣除每日上限与本地已有）；
    - marked：{规则 id: [符合的书]}（所有符合的书，含只标出的，用于列表标记与通知）；
    - skipped：[(书, 原因)]，原因为“本地已有”或“今日已达上限”。
    owned(book) -> bool 由调用方提供（查本地书库），None 表示不检查。
    """
    to_queue: Dict[str, List[Any]] = {}
    marked: Dict[str, List[Any]] = {}
    skipped: List[Tuple[Any, str]] = []
    budget = {rule["id"]: remaining_today(rule, today) for rule in rules}
    for book in books:
        rule = first_match(rules, book)
        if rule is None:
            continue
        marked.setdefault(rule["id"], []).append(book)
        if rule.get("action") not in ("planned", "download"):
            continue
        if rule.get("skip_owned", True) and owned is not None and owned(book):
            skipped.append((book, "本地已有"))
            continue
        if budget[rule["id"]] <= 0:
            skipped.append((book, "今日已达上限"))
            continue
        budget[rule["id"]] -= 1
        to_queue.setdefault(rule["id"], []).append(book)
    return to_queue, marked, skipped
