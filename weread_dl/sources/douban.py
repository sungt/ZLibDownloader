# -*- coding: utf-8 -*-
"""豆瓣书单解析（丛书/豆列/榜单）与 豆瓣 → 微信读书 匹配打分。"""

from __future__ import annotations

import html
import re
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from ..errors import AuthError, PermissionDeniedError, SearchServiceError
from .search import _probe_weread_readability_batch, _weread_search_candidates
from .textmatch import _author_coverage, _author_similarity, _normalize_match_text, _similarity, _title_core, title_core_raw, volume_relation
from .web import _strip_html_text

from typing import TYPE_CHECKING
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from ..client import WeReadClient

# v3.4：微信读书榜单 / 分类页解析。
# ---------------------------------------------------------------------------
# 豆瓣书单 -> 微信读书匹配（v4.7 空书识别 + 结果缓存）
# ---------------------------------------------------------------------------

def _normalize_douban_booklist_url(raw: str) -> str:
    """识别 v4.7 支持的豆瓣图书列表页面。"""
    raw = html.unescape(str(raw or "").strip()).replace("\\&", "&")
    if not raw or not re.match(r"^https?://", raw, flags=re.I):
        return ""
    try:
        u = urllib.parse.urlsplit(raw)
    except Exception:
        return ""
    host = (u.hostname or "").lower()
    path = u.path or "/"
    if host == "book.douban.com" and re.match(r"^/series/\d+/?$", path):
        return urllib.parse.urlunsplit(("https", host, path.rstrip("/"), u.query, ""))
    if host in ("www.douban.com", "douban.com") and re.match(r"^/doulist/\d+/?$", path):
        return urllib.parse.urlunsplit(("https", "www.douban.com", path.rstrip("/") + "/", u.query, ""))
    if host == "m.douban.com" and re.match(r"^/subject_collection/[0-9A-Za-z_-]+/?$", path):
        return urllib.parse.urlunsplit(("https", host, path.rstrip("/"), u.query, ""))
    return ""


def _douban_list_kind(url: str) -> Tuple[str, str]:
    try:
        u = urllib.parse.urlsplit(url)
    except Exception:
        return "", ""
    host = (u.hostname or "").lower()
    path = u.path.rstrip("/")
    m = re.match(r"^/series/(\d+)$", path)
    if host == "book.douban.com" and m:
        return "series", m.group(1)
    m = re.match(r"^/doulist/(\d+)$", path)
    if host in ("www.douban.com", "douban.com") and m:
        return "doulist", m.group(1)
    m = re.match(r"^/subject_collection/([0-9A-Za-z_-]+)$", path)
    if host == "m.douban.com" and m:
        return "collection", m.group(1)
    return "", ""


def _douban_biblio_part_kind(part: str) -> str:
    text = str(part or "").strip()
    if not text:
        return "empty"
    # v4.20：补上商务印书馆、三联书店、岳麓书社、中信出版集团、Springer 等写法
    if re.search(r"(?:出版社|出版公司|出版集团|出版传媒|书局|书店|书社|印书馆|文库|Press|Publishing|"
                 r"Publisher|Books|Springer|Wiley|Routledge)", text, flags=re.I):
        return "publisher"
    # 日期：2015、2015-5、2015-5-1、2008年10月、2008.10
    if re.fullmatch(r"(?:1[5-9]|20)\d{2}(?:\s*[-./年]\s*\d{1,2}(?:\s*[-./月]\s*\d{1,2}\s*日?)?\s*月?)?", text):
        return "year"
    if re.search(r"(?:元|CNY|RMB|USD|\$|定价|页|装帧|ISBN|精装|平装|简装)", text, flags=re.I):
        return "biblio"
    if re.fullmatch(r"[\d.,\s]+", text):        # 只有数字：多半是价格
        return "biblio"
    return "person"


def _douban_people_and_publisher(parts: List[str]) -> Tuple[List[str], str]:
    people: List[str] = []
    publisher = ""
    for part in parts:
        kind = _douban_biblio_part_kind(part)
        if kind == "publisher":
            if not publisher:
                publisher = str(part).strip()
            continue
        if kind in ("year", "biblio", "empty"):
            continue
        # 豆瓣 abstract/card_subtitle 中出版信息前的前 1~3 项常为作者、译者、编者。
        if len(people) < 4:
            value = str(part).strip()
            if value and value not in people:
                people.append(value)
    return people, publisher


def _extract_douban_subject_books(page_html: str, page_url: str, start_rank: int = 1) -> Tuple[str, List[Dict[str, str]], str]:
    """从豆瓣 series/doulist HTML 中提取书目与下一页。"""
    title_m = re.search(r"(?is)<title[^>]*>(.*?)</title>", page_html)
    page_title = _strip_html_text(title_m.group(1)) if title_m else "豆瓣书单"
    page_title = re.sub(r"\s*[|｜-]\s*豆瓣.*$", "", page_title).strip() or "豆瓣书单"

    matches = list(re.finditer(
        r'''(?is)<a\b[^>]*href=["'](?P<url>(?:https?:)?//book\.douban\.com/subject/(?P<id>\d+)/?[^"']*)["'][^>]*>(?P<title>.*?)</a>''',
        page_html,
    ))
    books: List[Dict[str, str]] = []
    seen = set()
    for i, m in enumerate(matches):
        subject_id = m.group("id")
        if subject_id in seen:
            continue
        title = _strip_html_text(m.group("title"))
        if not title or title.lower() in ("image", "img") or title.startswith("纸质版"):
            continue
        seen.add(subject_id)
        end = matches[i + 1].start() if i + 1 < len(matches) else min(len(page_html), m.end() + 2600)
        chunk = page_html[m.end():min(end, m.end() + 2600)]
        plain = _strip_html_text(chunk)
        author = ""
        publisher = ""
        am = re.search(r"作者\s*[:：]\s*(.{1,100}?)(?=\s*出版社\s*[:：]|\s*出版年\s*[:：]|$)", plain)
        if am:
            author = am.group(1).strip()
        pm = re.search(r"出版社\s*[:：]\s*(.{1,80}?)(?=\s*出版年\s*[:：]|$)", plain)
        if pm:
            publisher = pm.group(1).strip()
        pub_m = re.search(r'''(?is)<(?:div|span)\b[^>]*class=["'][^"']*\bpub\b[^"']*["'][^>]*>(.*?)</(?:div|span)>''', chunk)
        if not pub_m:
            # 豆列常把“作者 / 译者 / 出版社 / 年份”放在 abstract 中。
            pub_m = re.search(r'''(?is)<(?:div|span)\b[^>]*class=["'][^"']*\babstract\b[^"']*["'][^>]*>(.*?)</(?:div|span)>''', chunk)
        if pub_m:
            pub_text = _strip_html_text(pub_m.group(1))
            parts = [x.strip() for x in re.split(r"\s*/\s*", pub_text) if x.strip()]
            people, pub_guess = _douban_people_and_publisher(parts)
            if people:
                if author:
                    existing = [x.strip() for x in re.split(r"\s*/\s*", author) if x.strip()]
                    for name in people:
                        if name not in existing:
                            existing.append(name)
                    author = " / ".join(existing)
                else:
                    author = " / ".join(people)
            if not publisher and pub_guess:
                publisher = pub_guess
        books.append({
            "rank": str(start_rank + len(books)),
            "douban_id": subject_id,
            "douban_url": "https://book.douban.com/subject/%s/" % subject_id,
            "title": title,
            "author": author,
            "publisher": publisher,
            "isbn": "",
        })

    next_url = ""
    nm = re.search(r'''(?is)<a\b[^>]*rel=["']next["'][^>]*href=["']([^"']+)["']''', page_html)
    if not nm:
        for am in re.finditer(r'''(?is)<a\b[^>]*href=["']([^"']+)["'][^>]*>(.*?)</a>''', page_html):
            label = _strip_html_text(am.group(2)).replace(" ", "")
            if "后页" in label or "下一页" in label or label.lower().startswith("next"):
                nm = am
                break
    if nm:
        next_url = urllib.parse.urljoin(page_url, html.unescape(nm.group(1)))
    return page_title, books, next_url


def _collection_item_candidates(obj: Any) -> List[Dict[str, Any]]:
    if not isinstance(obj, dict):
        return []
    for key in ("subject_collection_items", "items", "subjects"):
        val = obj.get(key)
        if isinstance(val, list):
            return [x for x in val if isinstance(x, dict)]
    data = obj.get("data")
    if isinstance(data, dict):
        return _collection_item_candidates(data)
    return []


def _douban_collection_item_to_book(item: Dict[str, Any], rank: int) -> Optional[Dict[str, str]]:
    subject = item.get("subject") if isinstance(item.get("subject"), dict) else item
    if not isinstance(subject, dict):
        return None
    stype = str(subject.get("type") or item.get("type") or "").lower()
    if stype and stype not in ("book", "ebook"):
        return None
    title = str(subject.get("title") or subject.get("name") or item.get("title") or "").strip()
    sid = str(subject.get("id") or subject.get("subject_id") or item.get("id") or "").strip()
    if not title:
        return None
    subtitle = str(subject.get("card_subtitle") or item.get("card_subtitle") or subject.get("info") or item.get("info") or "").strip()
    author = ""
    publisher = ""
    if subtitle:
        parts = [x.strip() for x in re.split(r"\s*/\s*", subtitle) if x.strip()]
        people, pub_guess = _douban_people_and_publisher(parts)
        if people:
            author = " / ".join(people)
        if pub_guess:
            publisher = pub_guess
    authors = subject.get("authors") or item.get("authors")
    if isinstance(authors, list) and authors:
        names = []
        for a in authors:
            names.append(str((a.get("name") or a.get("title") or "") if isinstance(a, dict) else a))
        names = [x.strip() for x in names if x.strip()]
        if names:
            existing = [x.strip() for x in re.split(r"\s*/\s*", author) if x.strip()]
            for name in names:
                if name not in existing:
                    existing.insert(0, name)
            author = " / ".join(dict.fromkeys(existing))
    url = str(subject.get("url") or item.get("url") or "").strip()
    if not url and sid:
        url = "https://book.douban.com/subject/%s/" % sid
    return {
        "rank": str(rank), "douban_id": sid, "douban_url": url, "title": title,
        "author": author, "publisher": publisher,
        "isbn": str(subject.get("isbn13") or subject.get("isbn") or "").strip(),
    }


READABILITY_VERSION = 4
DOUBAN_MATCH_VERSION = 4   # v4.20：副标题/版本后缀、繁简、译者（旧缓存需重算）


def _douban_match_cache_stale(meta: Optional[Dict[str, Any]]) -> bool:
    meta = meta if isinstance(meta, dict) else {}
    return (
        int(meta.get("readability_version") or 0) < READABILITY_VERSION
        or int(meta.get("match_algorithm_version") or 0) < DOUBAN_MATCH_VERSION
    )


DOUBAN_MATCH_PROFILES: Dict[str, Dict[str, Any]] = {
    "strict": {
        "label": "严格版次",
        "description": "书名必须高度一致，并严格参考作者/译者与出版社；适合重视具体版本。",
        "auto_threshold": 90.0, "review_threshold": 72.0, "gap": 5.0,
        "title_weight": 60.0, "exact_base": 66.0, "core_bonus": 6.0,
        "author_weight": 28.0, "publisher_weight": 10.0,
        "author_penalty": 22.0, "publisher_penalty": 12.0,
        "enforce_author": True, "enforce_publisher": True,
    },
    "balanced": {
        "label": "均衡推荐",
        "description": "综合书名、作者/译者、出版社与 ISBN；适合大多数书单。",
        "auto_threshold": 82.0, "review_threshold": 58.0, "gap": 4.0,
        "title_weight": 65.0, "exact_base": 72.0, "core_bonus": 7.0,
        "author_weight": 22.0, "publisher_weight": 4.0,
        "author_penalty": 14.0, "publisher_penalty": 4.0,
        "enforce_author": True, "enforce_publisher": False,
    },
    "loose": {
        "label": "宽松匹配",
        "description": "更看重书名，允许作者、译者或出版社存在版本差异；适合扩大召回。",
        "auto_threshold": 72.0, "review_threshold": 42.0, "gap": 1.0,
        "title_weight": 78.0, "exact_base": 82.0, "core_bonus": 8.0,
        "author_weight": 14.0, "publisher_weight": 3.0,
        "author_penalty": 4.0, "publisher_penalty": 0.0,
        "enforce_author": False, "enforce_publisher": False,
    },
    "title_only": {
        "label": "仅按书名",
        "description": "基本只按书名判断，忽略作者/译者/出版社差异；召回最高，误匹配风险也最高。",
        "auto_threshold": 88.0, "review_threshold": 62.0, "gap": 2.0,
        "title_weight": 92.0, "exact_base": 96.0, "core_bonus": 5.0,
        "author_weight": 0.0, "publisher_weight": 0.0,
        "author_penalty": 0.0, "publisher_penalty": 0.0,
        "enforce_author": False, "enforce_publisher": False,
    },
}


def _normalize_douban_match_options(options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    raw = dict(options or {})
    mode = str(raw.get("mode") or "balanced")
    if mode not in DOUBAN_MATCH_PROFILES:
        mode = "balanced"
    profile = dict(DOUBAN_MATCH_PROFILES[mode])
    profile["mode"] = mode
    if "enforce_author" in raw:
        profile["enforce_author"] = bool(raw.get("enforce_author"))
    if "enforce_publisher" in raw:
        profile["enforce_publisher"] = bool(raw.get("enforce_publisher"))
    return profile


def _douban_match_profile_label(mode: str) -> str:
    return str(DOUBAN_MATCH_PROFILES.get(str(mode), DOUBAN_MATCH_PROFILES["balanced"]).get("label") or mode)


def _score_douban_weread_match(dbook: Dict[str, str], wbook: Dict[str, str],
                                options: Optional[Dict[str, Any]] = None) -> Tuple[float, Dict[str, float]]:
    opt = _normalize_douban_match_options(options)
    dt, wt = str(dbook.get("title") or ""), str(wbook.get("title") or "")
    da, wa = str(dbook.get("author") or ""), str(wbook.get("author") or "")
    # v4.20：豆瓣作者栏常把译者一起列出；微信读书的译者单独一栏，比较时合在一起
    w_translator = str(wbook.get("translator") or "").strip()
    if w_translator and w_translator not in wa:
        wa = (wa + " / " + w_translator) if wa else w_translator
    dp, wp = str(dbook.get("publisher") or ""), str(wbook.get("publisher") or "")
    di = re.sub(r"\D", "", str(dbook.get("isbn") or ""))
    wi = re.sub(r"\D", "", str(wbook.get("isbn") or ""))
    t_ratio = _similarity(dt, wt)
    a_ratio = _author_similarity(da, wa) if da and wa else 0.0
    a_coverage = _author_coverage(da, wa) if da and wa else 0.0
    p_ratio = _similarity(dp, wp) if dp and wp else 0.0
    dt_norm = _normalize_match_text(dt)
    wt_norm = _normalize_match_text(wt)
    exact_title = bool(dt_norm and dt_norm == wt_norm)
    core_equal = bool(_title_core(dt) and _title_core(dt) == _title_core(wt))
    title_contains = bool(
        dt_norm and wt_norm and not exact_title
        and (dt_norm in wt_norm or wt_norm in dt_norm)
    )
    short_source_title = bool(dt_norm and len(dt_norm) <= 4)

    score = float(opt["exact_base"]) if exact_title else float(opt["title_weight"]) * t_ratio
    if core_equal and not exact_title:
        score += float(opt["core_bonus"])
    if da and wa and float(opt["author_weight"]) > 0:
        score += float(opt["author_weight"]) * a_ratio
        if str(opt.get("mode")) == "strict":
            score += 8.0 * a_coverage
            if a_coverage < 0.75:
                score -= 18.0
        elif str(opt.get("mode")) == "balanced":
            score += 3.0 * a_coverage
        if a_ratio < 0.22:
            score -= float(opt["author_penalty"])
    elif exact_title and float(opt["author_weight"]) > 0:
        score += min(5.0, float(opt["author_weight"]) * 0.2)
    if dp and wp and float(opt["publisher_weight"]) > 0:
        score += float(opt["publisher_weight"]) * p_ratio
        if p_ratio < 0.18:
            score -= float(opt["publisher_penalty"])
    if di and wi and len(di) >= 10 and di == wi:
        score += 35.0

    # v4.16：短书名的“包含关系”不再视为强相似。
    # 例如《秋园》不能因为出现在《秋园杂佩》中就进入高可信候选。
    containment_penalty = 0.0
    if title_contains and not core_equal:
        if short_source_title:
            containment_penalty = min(46.0, 30.0 + 4.0 * abs(len(wt_norm) - len(dt_norm)))
        else:
            containment_penalty = 12.0
        score -= containment_penalty

    # 两边都有作者且几乎无关时，对非完全同名候选追加身份冲突惩罚。
    author_conflict = bool(da and wa and a_ratio < 0.22)
    if author_conflict and not exact_title:
        score -= 12.0
    # 即使书名完全一致，作者完全冲突也不应轻易自动确认（title_only 模式除外）。
    if author_conflict and exact_title and str(opt.get("mode")) != "title_only":
        score -= 10.0

    # v4.19.1：卷次是身份信息。上≠下、第一卷≠第六卷：大幅降分；只有一边标了卷次：轻微降分。
    volume = volume_relation(dt, wt)
    if volume == "conflict":
        score -= 45.0
    elif volume == "uncertain":
        score -= 6.0

    return max(0.0, min(100.0, score)), {
        "volume_conflict": float(volume == "conflict"),
        "volume_uncertain": float(volume == "uncertain"),
        "title": t_ratio, "author": a_ratio, "author_coverage": a_coverage, "publisher": p_ratio,
        "exact_title": float(exact_title), "core_equal": float(core_equal),
        "title_contains": float(title_contains),
        "short_source_title": float(short_source_title),
        "containment_penalty": containment_penalty,
        "author_conflict": float(author_conflict),
    }


def _match_one_douban_book(client: WeReadClient, book: Dict[str, str],
                            options: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    opt = _normalize_douban_match_options(options)
    mode = str(opt.get("mode") or "balanced")
    title = str(book.get("title") or "").strip()
    author = str(book.get("author") or "").strip()
    publisher = str(book.get("publisher") or "").strip()
    isbn = str(book.get("isbn") or "").strip()
    queries: List[str] = []
    if title:
        core_raw = title_core_raw(title)
        first_author = re.split(
            r"\s*(?:/|／|、|,|，|;|；)\s*", author, maxsplit=1
        )[0].strip() if author else ""
        # v4.16.1：去掉豆瓣作者前的国籍/朝代标注和末尾的著/编/译，
        # 让搜索词是“中国人的特性 明恩溥”而不是“中国人的特性 [美] 明恩溥 著”。
        first_author = re.sub(r"^[\[【（(〔][^\]】）)〕]{1,6}[\]】）)〕]\s*", "", first_author)
        first_author = re.sub(r"\s*(?:编著|主编|著|编|译)$", "", first_author).strip()

        # v4.16：优先用“书名 + 作者”缩小候选，再退回单独书名。
        # 短书名尤其需要这样处理，例如“秋园”不能先被“秋园杂佩”占满候选。
        if first_author and mode != "title_only":
            queries.append("%s %s" % (title, first_author))
        queries.append(title)
        if core_raw and _normalize_match_text(core_raw) != _normalize_match_text(title):
            if first_author and mode != "title_only":
                queries.append("%s %s" % (core_raw, first_author))
            queries.append(core_raw)
        if mode == "strict" and publisher:
            queries.append("%s %s" % (title, publisher))
    if isbn and mode != "title_only":
        # ISBN 很可靠，但不少微信书目没有 ISBN 字段，因此作为补充搜索。
        queries.append(isbn)
    queries = list(dict.fromkeys(q for q in queries if q))

    candidates: List[Dict[str, str]] = []
    seen = set()
    last_error = ""
    title_norm = _normalize_match_text(title)
    short_title = bool(title_norm and len(title_norm) <= 4)

    def has_strong_exact(rows: List[Dict[str, str]]) -> bool:
        for cand in rows:
            if _normalize_match_text(str(cand.get("title") or "")) != title_norm:
                continue
            if not author or not str(cand.get("author") or ""):
                return True
            if _author_similarity(author, str(cand.get("author") or "")) >= 0.55:
                return True
        return False

    for qi, q in enumerate(queries[:6]):
        try:
            # 短标题扩大候选池；普通标题维持较小请求量。
            search_limit = 24 if short_title else 14
            found = _weread_search_candidates(client, q, limit=search_limit)
        except (AuthError, PermissionDeniedError, SearchServiceError):
            raise
        except Exception as exc:
            last_error = str(exc)
            continue
        for cand in found:
            bid = cand.get("book_id", "")
            if bid and bid not in seen:
                seen.add(bid)
                candidates.append(cand)

        # 不再因“候选数量多”提前停止；只有真正找到同名且作者相容的书才停止。
        if has_strong_exact(candidates):
            break

    scored: List[Dict[str, Any]] = []
    for cand in candidates:
        score, parts = _score_douban_weread_match(book, cand, opt)
        row = dict(cand)
        row["score"] = round(score, 1)
        row["parts"] = parts
        row["readability"] = "unchecked"
        row["readability_label"] = "未检查"
        row["readability_note"] = ""
        scored.append(row)
    def identity_tier(row: Dict[str, Any]) -> int:
        parts = row.get("parts") or {}
        exact = bool(parts.get("exact_title"))
        core = bool(parts.get("core_equal"))
        ar = float(parts.get("author") or 0.0)
        cand_author = str(row.get("author") or "")
        author_compatible = (not author or not cand_author or ar >= 0.55)
        if exact and author_compatible:
            return 4
        if exact:
            return 3
        if core and author_compatible:
            return 2
        if core:
            return 1
        return 0

    scored.sort(
        key=lambda x: (identity_tier(x), float(x.get("score") or 0.0)),
        reverse=True
    )

    result: Dict[str, Any] = {
        key: value for key, value in dict(book).items()
        if key not in ("match_status", "match_label", "match_score", "weread_book_id",
                       "weread_title", "weread_author", "weread_url", "match_note", "candidates",
                       "readability", "readability_label", "readability_note")
    }
    if not scored:
        result["candidates"] = []
        result.update({
            "match_status": "not_found", "match_label": "未找到", "match_score": 0.0,
            "weread_book_id": "", "weread_title": "", "weread_author": "", "weread_url": "",
            "readability": "", "readability_label": "", "readability_note": "",
            "match_note": last_error or "微信读书未返回候选",
        })
        return result

    # 只有达到“待复核”最低分数的候选才值得请求目录；最多检查前 5 个，
    # 并一次性调用 chapterInfos，避免逐候选发送网络请求。
    review_threshold = float(opt["review_threshold"])
    probe_rows = [r for r in scored if float(r.get("score") or 0.0) >= review_threshold][:5]
    probe_map = _probe_weread_readability_batch(
        client, [str(r.get("book_id") or "") for r in probe_rows]) if probe_rows else {}
    for row in probe_rows:
        probe = probe_map.get(str(row.get("book_id") or "")) or {}
        row["readability"] = str(probe.get("state") or "unknown")
        row["readability_label"] = str(probe.get("label") or "未确认")
        row["readability_note"] = str(probe.get("note") or "")
        row["readable_chapter_count"] = int(probe.get("chapter_count") or 0)
        row["readable_word_count"] = int(probe.get("word_count") or 0)

    # v4.14：书目匹配与“正文接口是否成功确认”彻底解耦。
    # 只有明确判定为空书的候选才排除；readable / reader_ok / unknown
    # 都继续按书名、作者、出版社和分数参与匹配。
    viable = [r for r in probe_rows if r.get("readability") != "empty"]

    result["candidates"] = scored[:10]

    if not viable:
        # 如果高分候选全部被正文校验判定为空书，按“未找到（空书）”处理。
        empty_rows = [r for r in probe_rows if r.get("readability") == "empty"]
        if empty_rows:
            best_empty = empty_rows[0]
            details = "；".join(
                "%s：%s" % (str(r.get("title") or r.get("book_id") or "候选"),
                             str(r.get("readability_note") or "无正文"))
                for r in empty_rows[:3])
            result.update({
                "match_status": "not_found", "match_label": "未找到（空书）",
                "match_score": round(float(best_empty.get("score") or 0.0), 1),
                "weread_book_id": "", "weread_title": "", "weread_author": "", "weread_url": "",
                "readability": "empty", "readability_label": "空书",
                "readability_note": str(best_empty.get("readability_note") or "无可读正文"),
                "match_note": "匹配到微信读书书目，但候选没有可下载正文。%s" % details,
            })
            return result

        # 分数本身不足时仍按普通未找到。
        top = scored[0]
        result.update({
            "match_status": "not_found", "match_label": "未找到",
            "match_score": round(float(top.get("score") or 0.0), 1),
            "weread_book_id": "", "weread_title": "", "weread_author": "", "weread_url": "",
            "readability": "", "readability_label": "", "readability_note": "",
            "match_note": "最高候选匹配分不足 %.1f" % review_threshold,
        })
        return result

    top = viable[0]
    second_score = float(viable[1].get("score") or 0.0) if len(viable) > 1 else -1.0
    top_score = float(top.get("score") or 0.0)
    parts = top.get("parts") or {}
    title_ratio = float(parts.get("title") or 0.0)
    author_ratio = float(parts.get("author") or 0.0)
    author_coverage = float(parts.get("author_coverage") or 0.0)
    publisher_ratio = float(parts.get("publisher") or 0.0)
    exact_title = bool(parts.get("exact_title"))
    core_equal = bool(parts.get("core_equal"))
    gap = top_score - second_score if second_score >= 0 else 999.0

    author_ok = True
    if bool(opt.get("enforce_author")) and author and str(top.get("author") or ""):
        author_ok = (author_coverage >= 0.75 and author_ratio >= 0.55) if mode == "strict" else author_ratio >= 0.38
    publisher_ok = True
    if bool(opt.get("enforce_publisher")) and publisher and str(top.get("publisher") or ""):
        publisher_ok = publisher_ratio >= (0.42 if mode == "strict" else 0.30)
    if mode == "strict":
        title_ok = exact_title or core_equal or title_ratio >= 0.90
    elif mode == "title_only":
        title_ok = exact_title or core_equal or title_ratio >= 0.93
    else:
        title_ok = title_ratio >= (0.78 if mode == "balanced" else 0.66)

    readability = str(top.get("readability") or "unknown")

    # v4.14 核心规则：
    # 1) “匹配状态”由书目元数据决定；
    # 2) 可读性只用于明确排除 empty，不能让 unknown 一票否决 99/96 分候选；
    # 3) Reader/正文已确认时，可以适度放宽自动匹配阈值；
    # 4) 高可信元数据匹配不再强制要求候选分差 gap。
    hard_author_conflict = bool(
        author and str(top.get("author") or "")
        and author_ratio < 0.22 and mode != "title_only"
    )
    metadata_auto_ok = (
        top_score >= float(opt["auto_threshold"])
        and title_ok and author_ok and publisher_ok
        and not hard_author_conflict
    )

    if mode == "strict":
        content_title_ok = bool(exact_title or core_equal or title_ratio >= 0.88)
    elif mode == "title_only":
        content_title_ok = bool(exact_title or core_equal or title_ratio >= 0.88)
    elif mode == "balanced":
        content_title_ok = bool(exact_title or core_equal or title_ratio >= 0.80)
    else:
        content_title_ok = bool(exact_title or core_equal or title_ratio >= 0.68)

    content_positive = readability in ("readable", "reader_ok")
    content_confirmed_ok = (
        content_positive
        and top_score >= review_threshold
        and content_title_ok and author_ok and publisher_ok
        and not hard_author_conflict
    )
    volume_conflict = bool(parts.get("volume_conflict"))
    volume_uncertain = bool(parts.get("volume_uncertain"))
    # 卷次冲突或无法确认时一律不自动匹配，留给人工复核
    auto_ok = bool(metadata_auto_ok or content_confirmed_ok) and not volume_conflict and not volume_uncertain
    if auto_ok:
        status, label = "matched", "已匹配"
    elif top_score >= review_threshold:
        status, label = "review", "待复核"
    else:
        status, label = "not_found", "未找到"

    notes: List[str] = []
    skipped_empty = [r for r in probe_rows if r.get("readability") == "empty"
                     and float(r.get("score") or 0.0) >= top_score]
    if skipped_empty:
        notes.append("已跳过 %d 个空书候选" % len(skipped_empty))
    if readability == "unknown":
        if status == "matched":
            notes.append(
                "书目高可信匹配；正文接口暂未确认，不影响书目匹配：%s" %
                str(top.get("readability_note") or "接口异常"))
        else:
            notes.append("正文可读性暂未确认：%s" % str(top.get("readability_note") or "接口异常"))
    elif readability == "reader_ok":
        notes.append("Reader 页面可正常进入")
    if status == "matched" and content_confirmed_ok and gap < float(opt["gap"]):
        notes.append("Reader/正文为正向证据，忽略近似版本分差 %.1f" % gap)
    if status == "review":
        notes.append("候选分差 %.1f" % gap)
        if readability == "readable":
            notes.append("有正文，但书目身份仍存在冲突")
        if volume_conflict:
            notes.append("卷次不同（如上/下册、第几卷），禁止自动匹配")
        elif volume_uncertain:
            notes.append("只有一边标注了卷次，请确认是哪一册")
        if hard_author_conflict:
            notes.append("作者明显不一致，禁止自动匹配")
        elif not author_ok:
            notes.append("作者/译者一致性不足")
        if bool(parts.get("containment_penalty")):
            notes.append("候选书名只是包含原书名，已降低匹配可信度")
        if not publisher_ok:
            notes.append("出版社一致性不足")

    result.update({
        "match_status": status, "match_label": label, "match_score": round(top_score, 1),
        "weread_book_id": str(top.get("book_id") or "") if status != "not_found" else "",
        "weread_title": str(top.get("title") or "") if status != "not_found" else "",
        "weread_author": str(top.get("author") or "") if status != "not_found" else "",
        "weread_url": str(top.get("web_url") or "") if status != "not_found" else "",
        "readability": readability if status != "not_found" else "",
        "readability_label": (
            "未校验" if status == "matched" and readability == "unknown"
            else str(top.get("readability_label") or "")
        ) if status != "not_found" else "",
        "readability_note": str(top.get("readability_note") or "") if status != "not_found" else "",
        "match_note": "；".join(notes),
    })
    return result
