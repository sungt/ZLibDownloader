# -*- coding: utf-8 -*-
"""网页版搜索（/s/ 页面）解析：EAPI 搜索接口被关闭后的备用通道。

背景（2026-11-25 本机实测）：Z-Library 换到新后端（响应头 X-Zbackend: v2-02）后，
`POST /eapi/book/search` 对任何人——包括完全不带凭据的匿名请求——都稳定返回
`400 {"success":0,"error":"Access denied"}`，三个官方域名表现一致；而网页版 `/s/`
用同一个出口 IP 正常返回结果。同一时间 `/eapi/user/profile`、`/eapi/book/{id}/{hash}`
仍可用，说明被停用的是搜索这一个路由，不是账户或网络出口。

新版页面把书目写成自定义元素，字段与旧 EAPI 的 JSON 一一对应：

    <z-bookcard id="5833054" termshash="ed63f513…" href="/book/9jbknX462y/x.html"
                download="/dl/1GZex8dqoE" publisher="…" language="English"
                year="2016" extension="epub" filesize="430.04 MB" rating="5.0" quality="5">
        <img data-src="https://…/cover.jpg" />
        <div slot="title">书名</div>
        <div slot="author">作者</div>
    </z-bookcard>

分页信息不在 HTML 元素里，而在页尾脚本的 `pagerOptions`：

    var pagerOptions = { pagesTotal: 3, pagesSpan: 10, pageCurrent: 2, baseUrl: '…' };

下载入口也从 `/eapi/book/{id}/{hash}/file` 换成卡片上的 `/dl/{token}`（302 跳 CDN）。
本模块只做纯解析与 URL 构造，不发网络请求，便于用固定 HTML 做单测。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote, urlencode

from . import config
from .errors import ParseError
from .models import Book, SearchPage

# 一张卡片 = 外层 book-item（可能带 counter） + 卡片体；用非贪婪匹配到 </z-bookcard>。
# 外层必须一起匹配：没有结果的那一页会渲染一张 hidden 的占位卡（counter 0），
# 只看 <z-bookcard> 的话会把它当成真书目返回——实测搜索不存在的词会“查到”1 本。
_CARD_RE = re.compile(
    r"(<div[^>]*class=\"[^\"]*book-item[^\"]*\"[^>]*>\s*(?:<div class=\"counter\">\d*</div>)?)\s*"
    r"<z-bookcard\b([^>]*)>(.*?)</z-bookcard>",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_RE = re.compile(r"([a-zA-Z_][\w:-]*)\s*=\s*\"([^\"]*)\"")
_IMG_RE = re.compile(r"<img\b[^>]*\b(?:data-src|src)\s*=\s*\"([^\"]+)\"", re.IGNORECASE)
_PAGER_TOTAL_RE = re.compile(r"pagesTotal\s*:\s*(\d+)")
_PAGER_CURRENT_RE = re.compile(r"pageCurrent\s*:\s*(\d+)")
_SIZE_RE = re.compile(r"([\d.]+)\s*([KMGT]?B)\b", re.IGNORECASE)
# 零结果页的空态标记；有这个就不用再看卡片。
_NOT_FOUND_RE = re.compile(r"class=\"[^\"]*notFound", re.IGNORECASE)
# 网页版把中文统一标成 Chinese（简体、繁体都是），简繁要靠本地字形二次判定。
_CHINESE_PARAMS = frozenset({"chinese", "traditional chinese", "simplified chinese"})

_SLOT_FMT = r"<div\b[^>]*slot\s*=\s*\"%s\"[^>]*>(.*?)</div>"
_TAG_RE = re.compile(r"<[^>]+>")
_SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def parse_size(text: str) -> int:
    """把 "430.04 MB" 这类展示串换成字节数；认不出返回 0。"""
    match = _SIZE_RE.search(str(text or ""))
    if not match:
        return 0
    try:
        number = float(match.group(1))
    except ValueError:
        return 0
    return int(number * _SIZE_UNITS.get(match.group(2).upper(), 1))


def _clean(html: str) -> str:
    """去标签并还原常见实体，用于书名/作者这类短文本。"""
    from html import unescape

    text = _TAG_RE.sub(" ", str(html or ""))
    return re.sub(r"\s+", " ", unescape(text)).strip()


def _slot(body: str, name: str) -> str:
    match = re.search(_SLOT_FMT % re.escape(name), body, re.IGNORECASE | re.DOTALL)
    return _clean(match.group(1)) if match else ""


def web_languages(codes: Optional[Sequence[str]]) -> List[str]:
    """把工具内部语言码换成网页版 `languages` 参数值。

    网页版对同一个参数只认一个值（重复传只取最后一个，逗号分隔会被忽略），
    而 "chinese" 已经涵盖简体与繁体，所以简繁两个码要合并成一次请求。
    """
    values: List[str] = []
    for code in codes or ():
        name = config.LANGUAGE_API_NAMES.get(str(code)) or str(code or "").strip()
        name = name.lower()
        if not name:
            continue
        if name in _CHINESE_PARAMS:
            name = "chinese"
        if name not in values:
            values.append(name)
    return values


def build_search_path(query: str, *, page: int = 1, exact: bool = False, year_from: int = 0,
                      year_to: int = 0, languages: Optional[Iterable[str]] = None,
                      extensions: Optional[Iterable[str]] = None, order: str = "") -> str:
    """构造 /s/ 搜索地址。空关键词只带筛选（“最近收录”就是这么查的）。"""
    query = str(query or "").strip()
    path = "%s%s" % (config.WEB_SEARCH_PATH, quote(query, safe="") if query else "")
    params: List[Tuple[str, Any]] = []
    if page and int(page) > 1:
        params.append(("page", int(page)))
    if exact:
        params.append(("e", "1"))
    if year_from:
        params.append(("yearFrom", int(year_from)))
    if year_to:
        params.append(("yearTo", int(year_to)))
    for language in languages or ():
        if language:
            params.append(("languages", str(language).lower()))
    for extension in extensions or ():
        extension = str(extension or "").strip().lower()
        if extension:
            params.append(("extensions", extension))
    if order:
        params.append(("order", str(order)))
    if params:
        path = "%s?%s" % (path, urlencode(params))
    return path


def parse_books(html: str, *, domain: str = "") -> List[Book]:
    """按页面顺序解析所有书目卡片。零结果页的 hidden 占位卡会被跳过。"""
    html = str(html or "")
    if _NOT_FOUND_RE.search(html):
        return []
    books: List[Book] = []
    for match in _CARD_RE.finditer(html):
        wrapper = match.group(1) or ""
        if "hidden" in wrapper.lower():
            continue
        attrs = {key.lower(): value for key, value in _ATTR_RE.findall(match.group(2))}
        body = match.group(3)
        cover = _IMG_RE.search(body)
        raw: Dict[str, Any] = {
            "id": attrs.get("id", ""),
            "hash": attrs.get("termshash", ""),
            "title": _slot(body, "title"),
            "author": _slot(body, "author"),
            "publisher": _clean(attrs.get("publisher", "")),
            "year": attrs.get("year", ""),
            "language": attrs.get("language", ""),
            "extension": attrs.get("extension", ""),
            "filesize_string": attrs.get("filesize", ""),
            "filesize": parse_size(attrs.get("filesize", "")),
            "cover": cover.group(1) if cover else "",
            "href": attrs.get("href", ""),
            "download": attrs.get("download", ""),
            "isbn": attrs.get("isbn", ""),
            "rating": attrs.get("rating", ""),
            "quality": attrs.get("quality", ""),
        }
        if not raw["title"] and not raw["id"]:
            continue
        books.append(Book.from_web(raw, domain=domain))
    return books


def parse_pager(html: str) -> Tuple[int, int]:
    """返回 (当前页, 总页数)；页面没有分页控件时按 1 页算。"""
    text = str(html or "")
    total_match = _PAGER_TOTAL_RE.search(text)
    current_match = _PAGER_CURRENT_RE.search(text)
    total = int(total_match.group(1)) if total_match else 0
    current = int(current_match.group(1)) if current_match else 0
    if not total:
        total = 1
    return max(1, current or 1), max(1, total)


def parse_search_page(html: str, *, domain: str = "", query: str = "") -> SearchPage:
    """网页版搜索结果 → SearchPage。总条数页面不提供，留 0 让界面显示“未知”。

    一张卡都没解析到、页面又没有空态标记时抛 ParseError：宁可让用户看到“搜索失败”，
    也不要静默返回 0 本——那会被当成“网站今天没有新书”，把真正的改版问题掩盖掉。
    """
    html = str(html or "")
    books = parse_books(html, domain=domain)
    if not books and not _looks_empty(html):
        raise ParseError("搜索页没有解析到书目（网站结构可能已更新）")
    current, total_pages = parse_pager(html)
    return SearchPage(books=books, page=current, total_pages=total_pages,
                      total_items=0, received_count=len(books), query=query)


def _looks_empty(html: str) -> bool:
    """页面是否明确表示“没有结果”：空态文案，或那张 hidden 的占位卡。"""
    return bool(_NOT_FOUND_RE.search(html)) or 'hidden aria-hidden' in html
