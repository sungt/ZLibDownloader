# -*- coding: utf-8 -*-
"""微信读书榜单/分类页解析（无限滚动 API + HTML 回退）与缓存校验。"""

from __future__ import annotations

import html
import re
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from ..config import ROOT
from ..protocol import parse_book_ref, weread_e

CATEGORY_RESULT_VERSION = 2  # v4.14：分类解析/缓存版本沿用；豆瓣可读性缓存版本单独升级。


def _category_row_is_malformed(row: Dict[str, Any]) -> bool:
    """识别旧分类缓存/解析结果中的列错位。"""
    if not isinstance(row, dict):
        return True
    title = str(row.get("title") or "").strip()
    author = str(row.get("author") or "").strip()
    book_id = str(row.get("book_id") or "").strip()
    if re.fullmatch(r"\d{1,5}", title):
        return True
    if book_id and author and not title:
        return True
    return False


def _category_cache_needs_refresh(data: Any, meta: Optional[Dict[str, Any]] = None) -> bool:
    """旧解析器缓存或内容本身异常时，禁止直接展示。"""
    try:
        if int((meta or {}).get("category_result_version") or 0) < CATEGORY_RESULT_VERSION:
            return True
    except Exception:
        return True
    rows = data if isinstance(data, list) else []
    if not rows:
        return True
    return any(_category_row_is_malformed(row) for row in rows)


def _merge_category_html_metadata(api_books: List[Dict[str, str]],
                                  html_books: List[Dict[str, str]]) -> List[Dict[str, str]]:
    """用首屏 HTML 的 title/author 按 bookId 补强 API 结果。"""
    html_map = {str(x.get("book_id") or ""): x for x in (html_books or []) if x.get("book_id")}
    out: List[Dict[str, str]] = []
    for row in api_books or []:
        cur = dict(row)
        bid = str(cur.get("book_id") or "")
        h = html_map.get(bid) or {}
        title = str(cur.get("title") or "").strip()
        author = str(cur.get("author") or "").strip()
        h_title = str(h.get("title") or "").strip()
        h_author = str(h.get("author") or "").strip()
        if (not title or re.fullmatch(r"\d{1,5}", title)) and h_title and not re.fullmatch(r"\d{1,5}", h_title):
            cur["title"] = h_title
        if not author and h_author:
            cur["author"] = h_author
        out.append(cur)
    return out


def _normalize_category_url(raw: str) -> str:
    """从输入文本中提取并规范化 weread /web/category/... URL；不是分类页则返回空串。"""
    if not raw:
        return ""
    text = html.unescape(str(raw)).strip().strip("\\")
    m = re.search(r"https?://weread\.qq\.com/web/category/[^\s\)\]＞>，,;]+", text, flags=re.I)
    if not m:
        return ""
    url = m.group(0).rstrip("\\)]}＞>，,。；;！!？?")
    try:
        parsed = urllib.parse.urlsplit(url)
    except Exception:
        return ""
    host = (parsed.hostname or "").lower()
    if host != "weread.qq.com" or not parsed.path.startswith("/web/category/"):
        return ""
    # fragment 不影响榜单内容，去掉；保留 query 以兼容未来带筛选参数的分类页。
    return urllib.parse.urlunsplit(("https", "weread.qq.com", parsed.path, parsed.query, ""))


def _category_key_from_url(page_url: str) -> str:
    """返回 /web/category/<key> 中的 key；例如 rising / all / 700001。"""
    try:
        parsed = urllib.parse.urlsplit(page_url or "")
        path = (parsed.path or "").rstrip("/")
        m = re.search(r"/web/category/([^/?#]+)$", path, flags=re.I)
        return urllib.parse.unquote(m.group(1)).strip() if m else ""
    except Exception:
        return ""


def _category_api_url(category_key: str, offset: int) -> str:
    """生成分类分页接口 URL。

    2026-10 实测兼容规则：
    - rising / all / hot_search 等榜单型 slug 继续带 rank=1；
    - 200000 / 300000 / 700000 等数字分类只传 maxIndex。
      数字分类如果附带 rank=1，当前网页接口可能返回字段错位/仅首屏等异常数据。
    """
    key = str(category_key or "").strip()
    base = ROOT + "/web/bookListInCategory/" + urllib.parse.quote(key, safe="")
    if key.isdigit():
        return base + "?maxIndex=%d" % max(0, int(offset or 0))
    return base + "?maxIndex=%d&rank=1" % max(0, int(offset or 0))


def _repair_category_book_fields(info: Dict[str, Any], item: Dict[str, Any],
                                 title: str, author: str) -> Tuple[str, str]:
    """防御性修复分类接口偶发的字段错位。

    典型坏数据表现：title='1'，author='明朝那些事儿（全集）'。
    这种纯数字 title 显然更像排名；将非数字 author 提升为书名，并尽量从其它作者字段补回作者。
    """
    title = str(title or "").strip()
    author = str(author or "").strip()
    if (not title or re.fullmatch(r"\d{1,5}", title)) and author and not re.fullmatch(r"\d{1,5}", author):
        shifted_title = author
        alt_author = ""
        for key in ("authorName", "bookAuthor", "writer", "writers", "creator"):
            value = info.get(key)
            if value in (None, ""):
                value = item.get(key)
            if isinstance(value, list):
                value = " / ".join(str(x).strip() for x in value if str(x).strip())
            value = str(value or "").strip()
            if value and value != shifted_title and not re.fullmatch(r"\d{1,5}", value):
                alt_author = value
                break
        title, author = shifted_title, alt_author
    return title, author


def _category_api_page_to_books(payload: Any, start_rank: int = 1) -> Tuple[List[Dict[str, str]], int, Optional[bool]]:
    """把 /web/bookListInCategory/<category> 的一页 JSON 转为统一书目结构。

    返回 (books, total_count, has_more)。兼容 books 位于顶层或 data 内的轻微结构变化。
    """
    obj = payload if isinstance(payload, dict) else {}
    data_obj = obj.get("data") if isinstance(obj.get("data"), dict) else {}
    raw_books = obj.get("books")
    if not isinstance(raw_books, list):
        raw_books = data_obj.get("books")
    if not isinstance(raw_books, list):
        raw_books = []

    total_count = 0
    for source in (obj, data_obj):
        try:
            value = int(source.get("totalCount") or source.get("total") or 0)
            if value > total_count:
                total_count = value
        except Exception:
            pass

    has_more: Optional[bool] = None
    for source in (obj, data_obj):
        if "hasMore" in source:
            try:
                has_more = bool(int(source.get("hasMore"))) if isinstance(source.get("hasMore"), (int, str)) else bool(source.get("hasMore"))
            except Exception:
                has_more = bool(source.get("hasMore"))
            break

    out: List[Dict[str, str]] = []
    for pos, item in enumerate(raw_books):
        if not isinstance(item, dict):
            continue
        info = item.get("bookInfo") if isinstance(item.get("bookInfo"), dict) else item
        book_id = str(info.get("bookId") or item.get("bookId") or "").strip()
        if not book_id or not book_id.isdigit():
            continue
        title = str(info.get("title") or item.get("title") or ("bookId %s" % book_id)).strip()
        author = str(info.get("author") or item.get("author") or "").strip()
        title, author = _repair_category_book_fields(info, item, title, author)
        rank_value = item.get("rank") or info.get("rank") or (start_rank + pos)
        try:
            rank_text = str(int(rank_value))
        except Exception:
            rank_text = str(start_rank + pos)
        try:
            reader_url = ROOT + "/web/reader/" + weread_e(book_id)
        except Exception:
            reader_url = ROOT + "/web/bookDetail/" + book_id
        out.append({
            "rank": rank_text,
            "title": title,
            "author": author,
            "book_id": book_id,
            "reader_url": reader_url,
        })
    return out, total_count, has_more


def _strip_page_suffix(title: str) -> str:
    title = re.sub(r"\s+", " ", title or "").strip()
    title = re.sub(r"\s*[-—_]\s*微信读书\s*$", "", title, flags=re.I).strip()
    return title or "微信读书分类页"


def _category_text_fields(p_texts: List[str], fallback_texts: Optional[List[str]] = None
                          ) -> Tuple[str, str]:
    """从一个分类书目条目的可见文本序列中提取书名和作者。

    数字分类页当前常见顺序：
        排名 -> 书名 -> 作者 -> 今日阅读/推荐值 -> 简介 -> 阅读人数
    这些字段未必都在 <p> 中，因此不能再只依赖 p_texts。
    """
    def clean(values):
        out = []
        for raw in values or []:
            value = re.sub(r"\s+", " ", str(raw or "")).strip()
            if not value:
                continue
            # 连续重复文本只保留一次，避免嵌套标签重复 handle_data。
            if out and out[-1] == value:
                continue
            out.append(value)
        return out

    p = clean(p_texts)
    f = clean(fallback_texts)

    # fallback_texts 覆盖整个 <li>，在数字分类页比 <p> 层级可靠。
    seq = f if f else p
    if not seq:
        return "", ""

    def is_rank(value: str) -> bool:
        return bool(re.fullmatch(r"\d{1,5}", value))

    def is_metric(value: str) -> bool:
        v = value.replace(" ", "")
        if re.search(r"(今日阅读|人今日阅读|推荐值|阅读人数|字数|评分|点评|人在读)", v):
            return True
        # 条目末尾常见 3.6万 / 9193 / 1200 等阅读人数。
        if re.fullmatch(r"\d+(?:\.\d+)?(?:万|千|k|K)?", v):
            return True
        if re.fullmatch(r"\d+(?:\.\d+)?%", v):
            return True
        return False

    # 排名只允许出现在最前面；连续纯数字前缀全部剥离。
    while seq and is_rank(seq[0]):
        seq.pop(0)
    if not seq:
        return "", ""

    # 第一个非统计文本就是书名。
    title = ""
    title_pos = -1
    for i, value in enumerate(seq):
        if is_metric(value):
            continue
        if len(value) > 600:
            continue
        title = value
        title_pos = i
        break
    if not title:
        return "", ""

    # 作者应当紧跟书名，并位于阅读统计/简介之前。
    author = ""
    for value in seq[title_pos + 1:]:
        if is_metric(value):
            break
        # 简介通常明显更长；不把正文简介当作者。
        if len(value) > 120:
            break
        if value == title or is_rank(value):
            continue
        author = value
        break

    # 如果 fallback 只能取到书名，可再从 p 文本中尝试作者。
    if not author and p:
        pp = list(p)
        while pp and is_rank(pp[0]):
            pp.pop(0)
        if pp and pp[0] == title:
            pp = pp[1:]
        for value in pp:
            if is_metric(value):
                break
            if value and value != title and not is_rank(value) and len(value) <= 120:
                author = value
                break

    return title.strip(), author.strip()


def _parse_category_books_html(page_html: str, page_url: str) -> Tuple[str, List[Dict[str, str]]]:
    """解析微信读书分类/榜单页中当前 HTML 已呈现的书籍。

    当前页面结构中，每个榜单条目位于 li 内，li 的直接/后代 a href 指向
    /web/reader/...，书名通常是条目正文的第一个 p。实现不依赖 class 名，
    以 li + Reader/BookDetail 链接 + p 文本组合解析，降低前端 class 改名影响。
    """
    from html.parser import HTMLParser

    class _Parser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.items: List[Dict[str, Any]] = []
            self.li_depth = 0
            self.cur: Optional[Dict[str, Any]] = None
            self.p_depth = 0
            self.p_buf: List[str] = []
            self.in_title = False
            self.title_buf: List[str] = []

        @staticmethod
        def _attrs(attrs):
            return {str(k).lower(): (v or "") for k, v in attrs}

        def handle_starttag(self, tag, attrs):
            tag = tag.lower()
            a = self._attrs(attrs)
            if tag == "title":
                self.in_title = True
            if tag == "li":
                if self.li_depth == 0:
                    self.cur = {"href": "", "p": [], "text": []}
                self.li_depth += 1
                return
            if not self.cur:
                return
            if tag == "a":
                href = html.unescape(a.get("href", "")).strip()
                if ("/web/reader/" in href or "/web/bookDetail/" in href) and not self.cur.get("href"):
                    self.cur["href"] = href
            if tag == "p":
                self.p_depth += 1
                if self.p_depth == 1:
                    self.p_buf = []

        def handle_data(self, data):
            if self.in_title:
                self.title_buf.append(data)
            if not self.cur:
                return
            text = re.sub(r"\s+", " ", data or "").strip()
            if text:
                self.cur["text"].append(text)
            if self.p_depth:
                self.p_buf.append(data)

        def handle_endtag(self, tag):
            tag = tag.lower()
            if tag == "title":
                self.in_title = False
            if tag == "p" and self.cur and self.p_depth:
                if self.p_depth == 1:
                    value = re.sub(r"\s+", " ", "".join(self.p_buf)).strip()
                    if value:
                        self.cur["p"].append(value)
                    self.p_buf = []
                self.p_depth = max(0, self.p_depth - 1)
            if tag == "li" and self.li_depth:
                self.li_depth -= 1
                if self.li_depth == 0 and self.cur is not None:
                    if self.cur.get("href"):
                        self.items.append(self.cur)
                    self.cur = None
                    self.p_depth = 0
                    self.p_buf = []

    parser = _Parser()
    try:
        parser.feed(page_html or "")
        parser.close()
    except Exception:
        # HTML 不完全闭合时 HTMLParser 已经收集到的大部分条目仍可使用。
        pass

    page_title = _strip_page_suffix("".join(parser.title_buf))
    books: List[Dict[str, str]] = []
    seen = set()

    def add_item(href: str, p_texts: List[str], fallback_texts: Optional[List[str]] = None) -> None:
        absolute = urllib.parse.urljoin(ROOT + "/", html.unescape(href or "").strip())
        if not absolute:
            return
        book_id = parse_book_ref(absolute)
        if not book_id or not book_id.isdigit() or book_id in seen:
            return
        seen.add(book_id)
        # v4.10：不再依赖 <p> 层级，直接按整个 <li> 的可见文本顺序识别。
        title, author = _category_text_fields(p_texts, fallback_texts)

        # 最终防线：纯数字绝不能作为书名进入 GUI。
        if not title or re.fullmatch(r"\d{1,5}", title):
            fallback = [
                re.sub(r"\s+", " ", str(x or "")).strip()
                for x in (fallback_texts or [])
            ]
            fallback = [
                x for x in fallback
                if x and not re.fullmatch(r"\d{1,5}", x)
                and not re.search(r"(?:今日阅读|推荐值|人阅读|字数|评分)", x)
            ]
            title = fallback[0] if fallback else ""
            if title and (not author or author == title):
                for cand in fallback[1:]:
                    if cand != title and len(cand) <= 120:
                        author = cand
                        break
        if not title or re.fullmatch(r"\d{1,5}", title):
            title = "bookId %s" % book_id
            author = ""
        books.append({
            "rank": str(len(books) + 1),
            "title": title,
            "author": author,
            "book_id": book_id,
            "reader_url": absolute.split("#", 1)[0],
        })

    for item in parser.items:
        add_item(item.get("href", ""), item.get("p", []), item.get("text", []))

    # 前端结构轻微变化时的兜底：至少把 Reader / bookDetail 链接抓出来。
    if not books:
        hrefs = re.findall(
            r"href\s*=\s*([\"'])([^\"']*(?:/web/reader/|/web/bookDetail/)[^\"']*)\1",
            page_html or "", flags=re.I,
        )
        for _q, href in hrefs:
            add_item(href, [], [])

    # 如果 title 标签取不到，用 URL slug 作为窗口标题。
    if page_title == "微信读书分类页":
        try:
            slug = urllib.parse.urlsplit(page_url).path.rstrip("/").split("/")[-1]
            page_title = "微信读书分类页：%s" % (slug or "category")
        except Exception:
            pass
    return page_title, books


def category_diff(prev_books, new_books) -> Dict[str, Any]:
    """v4.24：同一榜单两次获取的差异。

    返回 {"added": [新上榜的 bookId（按新榜顺序）], "removed": [{"book_id","title","rank"}（移出的，按旧榜顺序）],
          "up": {bookId: 上升名次}, "prev_count": 旧榜本数}
    没有 bookId 的条目按书名比较。
    """
    def key(b):
        bid = str((b or {}).get("book_id") or "").strip()
        return bid or ("title:" + str((b or {}).get("title") or "").strip())

    prev = [b for b in (prev_books or []) if isinstance(b, dict)]
    new = [b for b in (new_books or []) if isinstance(b, dict)]
    prev_rank = {}
    for i, b in enumerate(prev, 1):
        prev_rank.setdefault(key(b), i)
    new_keys = set()
    added, up = [], {}
    for i, b in enumerate(new, 1):
        k = key(b)
        new_keys.add(k)
        if k not in prev_rank:
            added.append(k)
        elif prev_rank[k] > i:
            up[k] = prev_rank[k] - i
    removed = [{"book_id": str(b.get("book_id") or ""), "title": str(b.get("title") or ""), "rank": prev_rank[key(b)]}
               for b in prev if key(b) not in new_keys and prev_rank.get(key(b)) is not None]
    seen = set()
    removed = [r for r in removed if not ((r["book_id"] or r["title"]) in seen or seen.add(r["book_id"] or r["title"]))]
    return {"added": added, "removed": removed, "up": up, "prev_count": len(prev)}
