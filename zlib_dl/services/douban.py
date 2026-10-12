# -*- coding: utf-8 -*-
"""豆瓣评分：搜索页内嵌数据解析、书名匹配与结果结构化。

- 只读取豆瓣公开搜索页 `search.douban.com/book/subject_search`，页面里带
  `window.__DATA__` JSON（title / abstract / rating / url / id）；
- 匹配以书名为主、作者和年份为辅，宁缺毋滥：匹配不上返回 missing，不猜；
- 本模块自身不缓存、不节流，由调用方（GUI 的 DoubanRatingLoader）决定查询节奏。
"""

from __future__ import annotations

import difflib
import json
import re
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .. import config
from ..models import normalize_year

SEARCH_URL = "https://search.douban.com/book/subject_search"
_DATA_MARKER = "window.__DATA__"

_AUTHOR_SPLIT = re.compile(r"[,，、;；/|]")
_AUTHOR_PARENS = re.compile(r"[（(][^（()）]*[)）]")
_AUTHOR_BRACKETS = re.compile(r"^\s*[\[【][^\]】]{1,10}[\]】]\s*")
_AUTHOR_ROLE = re.compile(r"(著|編著|编著|主编|編|编|译|譯|等|著者|作者|校注|校訂|校订)+$")
_ISBN_CLEAN = re.compile(r"[^0-9Xx]")
_NORMALIZE = re.compile(r"[\s\u3000·・,，。.:：;；!！?？'\"“”‘’()（）\[\]【】<>《》〈〉—\-_/\\|~]+")
_YEAR = re.compile(r"(19\d{2}|20\d{2})")
_TITLE_SPLIT = re.compile(r"\s*[:：]\s*|\s+[—–-]{1,2}\s+|\s*\|\s*")


class DoubanError(Exception):
    """豆瓣查询失败（网络错误、页面格式变化等）；调用方可稍后重试。"""


class DoubanBlocked(DoubanError):
    """豆瓣要求验证或临时拒绝访问：应退避一段时间，不要连续重试。"""


@dataclass
class DoubanRating:
    value: str = ""            # 形如 "9.4"；无评分时为空
    count: int = 0             # 评价人数
    status: str = "missing"    # found（有评分）/ unrated（有条目但暂无评分）/ missing（没找到）
    subject_id: str = ""
    subject_url: str = ""
    matched_title: str = ""
    matched_year: str = ""
    matched_author: str = ""

    @property
    def display(self) -> str:
        if self.status == "found" and self.value:
            return self.value
        if self.status == "unrated":
            return "暂无"
        return ""


def normalize_text(text: Any) -> str:
    """书名/作者比较用：全角转半角、去空白与标点、统一小写。"""
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _NORMALIZE.sub("", text)


def author_token(author: Any) -> str:
    """取第一位作者：去掉开头的国别标记、括号里的外文名、逗号后的合著者和“著/编/译”等角色后缀。"""
    first = _AUTHOR_SPLIT.split(str(author or ""), 1)[0].strip()
    for _ in range(3):
        cleaned = _AUTHOR_PARENS.sub("", _AUTHOR_BRACKETS.sub("", first)).strip()
        if cleaned == first:
            break
        first = cleaned
    return _AUTHOR_ROLE.sub("", first).strip()


def isbn_digits(isbn: Any) -> str:
    return _ISBN_CLEAN.sub("", str(isbn or "")).upper()


def rating_key(title: Any, author: Any = "") -> str:
    """缓存键：规范化书名 + 首位作者；豆瓣评分视为作品级，不区分版次（ISBN 只用于搜索）。"""
    normalized = normalize_text(title)
    if not normalized:
        return ""
    return "book:%s|%s" % (normalized[:80], normalize_text(author_token(author))[:40])


def display_text(record: Optional[Dict[str, Any]]) -> str:
    """缓存行 → 列表显示文本：有评分显示分数，有条目无评分显示“暂无”，没找到留空。"""
    if not record:
        return ""
    if str(record.get("status") or "") == "found":
        return str(record.get("value") or "")
    if str(record.get("status") or "") == "unrated":
        return "暂无"
    return ""


# 本次运行已拿到的评分文字：行渲染时直接取，避免队列行每秒重写时评分一闪一闪。
_TEXT_CACHE: Dict[str, str] = {}


def remember_text(key: str, text: str) -> None:
    if key:
        _TEXT_CACHE[str(key)] = str(text or "")


def text_for(title: Any, author: Any = "") -> str:
    return _TEXT_CACHE.get(rating_key(title, author), "")


def clear_text_cache() -> None:
    _TEXT_CACHE.clear()


def parse_search_page(text: str) -> Dict[str, Any]:
    """从搜索页 HTML 取出 __DATA__ JSON；缺少数据块时区分“被封”与“格式变化”。"""
    index = str(text or "").find(_DATA_MARKER)
    if index < 0:
        lowered = str(text or "").lower()
        if "captcha" in lowered or "verify" in lowered or "sec.douban.com" in lowered:
            raise DoubanBlocked("豆瓣要求完成验证")
        raise DoubanError("豆瓣搜索页缺少数据块（页面格式可能已变化）")
    start = str(text).find("{", index)
    try:
        data, _ = json.JSONDecoder().raw_decode(str(text)[start:])
    except ValueError as exc:
        raise DoubanError("豆瓣搜索页数据无法解析：%s" % exc) from exc
    if not isinstance(data, dict):
        raise DoubanError("豆瓣搜索页数据格式异常")
    error = str(data.get("error_info") or "").strip()
    if error:
        # 限流时豆瓣仍返回 HTTP 200 + 空 items（如“搜索太频繁了”）：必须当退避信号，
        # 不能当成“没找到”，否则会把豆瓣有评分的书错误地缓存成缺失。
        raise DoubanBlocked("豆瓣搜索受限：%s" % error)
    return data


def search_items(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """只保留真正的图书条目（跳过“搜索更多作者”等模板）。"""
    return [item for item in (data.get("items") or [])
            if isinstance(item, dict) and item.get("tpl_name") == "search_subject"]


def _title_variants(text: Any) -> List[str]:
    """书名比较用的候选形式：完整书名 + 去掉副标题后的主标题。

    豆瓣与 Z-Library 对“主标题:副标题”的写法不一致（如“屏幕前的童年:科技产品…”）,
    两边任一取主标题、任一取全名都应能匹配上。
    """
    raw = str(text or "")
    variants = [raw, *(_TITLE_SPLIT.split(raw))]
    seen, result = set(), []
    for variant in variants:
        normalized = normalize_text(variant)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _title_score(wanted: List[str], candidate: List[str]) -> float:
    best = 0.0
    for left in wanted:
        for right in candidate:
            if left == right:
                score = 1.0
            else:
                shorter, longer = sorted((left, right), key=len)
                if shorter in longer and len(shorter) / len(longer) >= 0.5:
                    score = 0.85
                else:
                    score = 0.7 * difflib.SequenceMatcher(None, left, right).ratio()
            if score > best:
                best = score
    return best


def pick_match(items: List[Dict[str, Any]], title: Any, author: Any = "", year: Any = "") -> Optional[Dict[str, Any]]:
    """在候选条目里选最像的一本；书名证据不足就返回 None（宁可没有评分也不张冠李戴）。"""
    wanted_title = _title_variants(title)
    if not wanted_title:
        return None
    wanted_author = normalize_text(author_token(author))
    wanted_year = normalize_year(year)
    best: Optional[Dict[str, Any]] = None
    best_score = -1.0
    for item in items:
        title_score = _title_score(wanted_title, _title_variants(item.get("title")))
        if title_score < 0.7:
            continue
        parts = [part.strip() for part in str(item.get("abstract") or "").split("/") if part.strip()]
        item_author = normalize_text(parts[0] if parts else "")
        score = title_score
        if wanted_author and item_author:
            score += 0.25 if (wanted_author in item_author or item_author in wanted_author) else -0.1
        rating = item.get("rating") if isinstance(item.get("rating"), dict) else {}
        try:
            if float(rating.get("value") or 0) > 0:
                score += 0.05
        except (TypeError, ValueError):
            pass
        if wanted_year and _YEAR.search(str(item.get("abstract") or "")):
            if wanted_year == _YEAR.search(str(item.get("abstract") or "")).group(1):
                score += 0.05
        if score > best_score:
            best, best_score = item, score
    return best


def rating_from_item(item: Dict[str, Any]) -> DoubanRating:
    rating = item.get("rating") if isinstance(item.get("rating"), dict) else {}
    try:
        value = float(rating.get("value") or 0)
    except (TypeError, ValueError):
        value = 0.0
    try:
        count = int(rating.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    parts = [part.strip() for part in str(item.get("abstract") or "").split("/") if part.strip()]
    year_match = _YEAR.search(str(item.get("abstract") or ""))
    return DoubanRating(
        value=("%.1f" % value) if value > 0 else "",
        count=count,
        status="found" if value > 0 else "unrated",
        subject_id=str(item.get("id") or ""),
        subject_url=str(item.get("url") or ""),
        matched_title=str(item.get("title") or ""),
        matched_year=year_match.group(1) if year_match else (parts[2][:4] if len(parts) > 2 else ""),
        matched_author=parts[0] if parts else "",
    )


def query_text(title: Any, author: Any = "", isbn: Any = "") -> str:
    """搜索关键词：优先 ISBN，其次“书名 + 首位作者”。"""
    digits = isbn_digits(isbn)
    if len(digits) in (10, 13):
        return digits
    token = author_token(author)
    title = str(title or "").strip()
    return ("%s %s" % (title, token)).strip() if token else title


class DoubanService:
    """豆瓣搜索页访问；会话可注入（测试用假会话，不联网）。"""

    def __init__(self, *, timeout_provider=None, proxy_provider=None, session=None,
                 user_agent: str = config.DEFAULT_USER_AGENT) -> None:
        self._session = session
        self._lock = threading.RLock()
        self.user_agent = user_agent
        self.timeout_provider = timeout_provider or (lambda: 12.0)
        self.proxy_provider = proxy_provider or (lambda: "")

    def close(self) -> None:
        with self._lock:
            session, self._session = self._session, None
        if session is not None:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                pass

    def _http(self):
        import requests

        with self._lock:
            if self._session is None:
                self._session = requests.Session()
            session = self._session
        session.headers.update({"User-Agent": self.user_agent, "Accept-Language": "zh-CN,zh;q=0.9",
                                "Referer": "https://search.douban.com/book/subject_search"})
        proxy = str(self.proxy_provider() or "")
        session.proxies.clear()
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        return session

    def fetch_search(self, query: str) -> str:
        import requests

        query = str(query or "").strip()
        if not query:
            raise DoubanError("没有可用于搜索的关键词")
        session = self._http()
        try:
            timeout = float(self.timeout_provider() or 12.0)
            response = session.get(SEARCH_URL, params={"search_text": query}, timeout=timeout)
        except requests.RequestException as exc:
            raise DoubanError("豆瓣请求失败：%s" % exc) from exc
        status = int(getattr(response, "status_code", 200))
        if status in (403, 418, 429):
            raise DoubanBlocked("豆瓣暂时拒绝访问（HTTP %d）" % status)
        if status >= 400:
            raise DoubanError("豆瓣搜索页返回 HTTP %d" % status)
        return str(getattr(response, "text", "") or "")

    def lookup(self, title: Any, author: Any = "", isbn: Any = "", year: Any = "") -> DoubanRating:
        """查询一本书的豆瓣评分；匹配不上返回 status=missing。"""
        title = str(title or "").strip()
        if not title and not isbn_digits(isbn):
            return DoubanRating()
        html = self.fetch_search(query_text(title, author, isbn))
        items = search_items(parse_search_page(html))
        item = pick_match(items, title, author, year)
        if item is None:
            return DoubanRating()
        return rating_from_item(item)
