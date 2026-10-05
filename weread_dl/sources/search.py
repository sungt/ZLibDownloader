# -*- coding: utf-8 -*-
"""微信读书搜索（JSON + HTML 双通道，带缓存）与候选书可读性探测。"""

from __future__ import annotations

import html
import json
import re
import socket
import urllib.request
from typing import Any, Dict, Iterable, List, Optional

from ..cache import search_cache
from ..config import NETWORK_MAX_ATTEMPTS, RETRYABLE_HTTP_CODES, ROOT, UA
from ..control import _check_gui_cancel, interruptible_sleep
from ..errors import ApiError, AuthError, NetworkError, ParseError, PermissionDeniedError, RateLimitError, SearchServiceError, _error_summary
from ..netutil import _retry_delay, throttle
from ..protocol import parse_book_ref, reader_url_for, weread_e
from ..reader import extract_initial_state, fetch_catalog, readable_chapters
from .web import _strip_html_text

from typing import TYPE_CHECKING
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from ..client import WeReadClient

def _weread_public_request(url: str, *, accept: str = "application/json,text/plain,*/*",
                           max_bytes: int = 8 * 1024 * 1024) -> bytes:
    '''微信读书公共 Web 接口请求：搜索/排行不携带用户 Cookie。'''
    headers = {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Origin": ROOT,
        "Referer": ROOT + "/",
        "Cache-Control": "no-cache",
    }
    last_exc: Optional[BaseException] = None
    for attempt in range(1, NETWORK_MAX_ATTEMPTS + 1):
        _check_gui_cancel()
        throttle(url)
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise SearchServiceError("微信读书公共搜索响应超过大小上限")
                return data
        except urllib.error.HTTPError as exc:
            last_exc = exc
            try:
                detail = exc.read().decode("utf-8", "replace")[:260].replace("\n", " ")
            except Exception:
                detail = ""
            retryable = exc.code in RETRYABLE_HTTP_CODES or 500 <= int(exc.code) <= 599
            if not retryable or attempt >= NETWORK_MAX_ATTEMPTS:
                raise SearchServiceError(
                    "微信读书公共搜索 HTTP %d%s" %
                    (exc.code, ("：" + detail) if detail else "")
                ) from exc
            wait_s = _retry_delay(
                attempt,
                exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None)
            interruptible_sleep(wait_s)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            last_exc = exc
            if attempt >= NETWORK_MAX_ATTEMPTS:
                raise SearchServiceError(
                    "微信读书公共搜索网络请求连续失败：%s" %
                    str(getattr(exc, "reason", exc))[:180]
                ) from exc
            wait_s = _retry_delay(attempt)
            interruptible_sleep(wait_s)
    raise SearchServiceError("微信读书公共搜索失败：%s" % (last_exc or url))


def _decode_json_string_fragment(value: str) -> str:
    try:
        return json.loads('"' + value + '"')
    except Exception:
        return value.replace(r"\/", "/").replace(r"\"", '"')


def _weread_search_html_candidates(keyword: str, limit: int = 10) -> List[Dict[str, str]]:
    '''解析 /web/search/books 的 SSR HTML，作为 JSON 搜索接口的第二通道。'''
    page_url = ROOT + "/web/search/books?keyword=" + urllib.parse.quote(keyword)
    raw = _weread_public_request(
        page_url,
        accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        max_bytes=12 * 1024 * 1024,
    )
    page = raw.decode("utf-8", "replace")
    out: List[Dict[str, str]] = []
    seen = set()

    starts = [m.start() for m in re.finditer(
        r'''(?is)<(?:li|div)\b[^>]*class=["'][^"']*\bwr_bookList_item\b[^"']*["'][^>]*>''',
        page)]
    for i, start in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else min(len(page), start + 20000)
        block = page[start:end]
        hm = re.search(
            r'''(?is)<a\b[^>]*class=["'][^"']*\bwr_bookList_item_link\b[^"']*["'][^>]*href=["']([^"']+)["']''',
            block)
        if not hm:
            hm = re.search(
                r'''(?is)<a\b[^>]*href=["']([^"']*/web/(?:reader|bookDetail)/[^"']+)["']''',
                block)
        if not hm:
            continue
        full = urllib.parse.urljoin(ROOT + "/", html.unescape(hm.group(1)))
        bid = parse_book_ref(full)
        if not bid or not bid.isdigit() or bid in seen:
            continue
        tm = re.search(
            r'''(?is)<[^>]*class=["'][^"']*\bwr_bookList_item_title\b[^"']*["'][^>]*>(.*?)</[^>]+>''',
            block)
        am = re.search(
            r'''(?is)<[^>]*class=["'][^"']*\bwr_bookList_item_author\b[^"']*["'][^>]*>(.*?)</[^>]+>''',
            block)
        title = _strip_html_text(tm.group(1)) if tm else ""
        author = _strip_html_text(am.group(1)) if am else ""
        seen.add(bid)
        out.append({
            "book_id": bid, "title": title, "author": author,
            "publisher": "", "isbn": "", "cover": "", "search_source": "html",
            "web_url": full,
        })
        if len(out) >= max(1, int(limit)):
            return out

    for bm in re.finditer(r'''"bookId"\s*:\s*"?(?P<id>\d{5,})"?''', page):
        bid = bm.group("id")
        if bid in seen:
            continue
        near = page[max(0, bm.start() - 1200): min(len(page), bm.end() + 2400)]
        tm = re.search(r'''"title"\s*:\s*"((?:\\.|[^"\\])*)"''', near)
        am = re.search(r'''"author"\s*:\s*"((?:\\.|[^"\\])*)"''', near)
        title = _decode_json_string_fragment(tm.group(1)) if tm else ""
        author = _decode_json_string_fragment(am.group(1)) if am else ""
        if not title:
            continue
        seen.add(bid)
        out.append({
            "book_id": bid, "title": title, "author": author,
            "publisher": "", "isbn": "", "cover": "", "search_source": "html-json",
            "web_url": ROOT + "/web/reader/" + weread_e(bid),
        })
        if len(out) >= max(1, int(limit)):
            break
    return out


def _weread_search_candidates(client: WeReadClient, keyword: str, limit: int = 8,
                              use_cache: bool = True) -> List[Dict[str, str]]:
    '''双通道微信读书搜索（带本地缓存，见 cache.py）。'''
    if use_cache:
        cached = search_cache().get(keyword, limit)
        if cached is not None:
            return cached
    rows = _weread_search_candidates_online(client, keyword, limit)
    # v4.20：只缓存 JSON 通道的完整结果；HTML 兜底结果缺出版社/ISBN，缓存 3 天会长期拉低匹配质量
    if use_cache and rows and all(str(r.get("search_source") or "json") == "json" for r in rows):
        search_cache().put(keyword, limit, rows)
    return rows


def _weread_search_candidates_online(client: WeReadClient, keyword: str, limit: int = 8) -> List[Dict[str, str]]:
    '''双通道微信读书搜索：公共 JSON API + SSR HTML 搜索页。'''
    keyword = str(keyword or "").strip()
    if not keyword:
        return []

    api_url = ROOT + "/web/search/global?keyword=" + urllib.parse.quote(keyword)
    json_error = ""
    json_candidates: List[Dict[str, str]] = []
    try:
        raw = _weread_public_request(api_url)
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except Exception as exc:
            raise SearchServiceError("微信读书搜索 JSON 无法解析") from exc
        if not isinstance(payload, dict):
            raise SearchServiceError("微信读书搜索 JSON 顶层结构异常")

        err_code = payload.get("errCode", payload.get("errcode", payload.get("code", 0)))
        err_msg = payload.get("errMsg", payload.get("errmsg", payload.get("message", "")))
        try:
            err_num = int(err_code or 0)
        except Exception:
            err_num = 0
        if err_num not in (0, 200):
            raise SearchServiceError(
                "微信读书搜索接口业务错误 %s%s" %
                (err_code, ("：" + str(err_msg)) if err_msg else ""))

        books = payload.get("books")
        if not isinstance(books, list):
            data = payload.get("data")
            books = data.get("books") if isinstance(data, dict) else []
        if books is None:
            books = []
        if not isinstance(books, list):
            raise SearchServiceError("微信读书搜索返回的 books 结构异常")

        seen = set()
        for row in books:
            if not isinstance(row, dict):
                continue
            info = row.get("bookInfo") if isinstance(row.get("bookInfo"), dict) else row
            if not isinstance(info, dict):
                continue
            bid = str(info.get("bookId") or "").strip()
            if not bid or not bid.isdigit() or bid in seen:
                continue
            seen.add(bid)
            json_candidates.append({
                "book_id": bid,
                "title": str(info.get("title") or "").strip(),
                "author": str(info.get("author") or "").strip(),
                "translator": str(info.get("translator") or "").strip(),
                "publisher": str(info.get("publisher") or info.get("publisherName") or "").strip(),
                "isbn": str(info.get("isbn") or info.get("isbn13") or "").strip(),
                "cover": str(info.get("cover") or "").strip(),
                "search_source": "json",
                "web_url": ROOT + "/web/reader/" + weread_e(bid),
            })
            if len(json_candidates) >= max(1, int(limit)):
                break
    except SearchServiceError as exc:
        json_error = str(exc)

    if json_candidates:
        return json_candidates[:max(1, int(limit))]

    html_error = ""
    try:
        html_candidates = _weread_search_html_candidates(keyword, limit=max(1, int(limit)))
        if html_candidates:
            return html_candidates
    except SearchServiceError as exc:
        html_error = str(exc)

    if json_error and html_error:
        raise SearchServiceError(
            "微信读书搜索两个通道均失败。JSON：%s；HTML：%s" % (json_error, html_error))
    return []


def _catalog_payload_records(payload: Any) -> List[Dict[str, Any]]:
    """把 chapterInfos 的多种返回形态摊平成书籍记录列表。"""
    records: List[Dict[str, Any]] = []
    if isinstance(payload, list):
        records.extend(x for x in payload if isinstance(x, dict))
        return records
    if not isinstance(payload, dict):
        return records

    for key in ("data", "books"):
        value = payload.get(key)
        if isinstance(value, list):
            records.extend(x for x in value if isinstance(x, dict))
        elif isinstance(value, dict):
            if any(k in value for k in ("bookId", "book", "updated", "chapterInfos", "chapters")):
                records.append(value)
            else:
                records.extend(x for x in value.values() if isinstance(x, dict))

    if any(k in payload for k in ("bookId", "book", "updated", "chapterInfos", "chapters")):
        records.append(payload)
    return records


def _chapter_record_book_id(item: Dict[str, Any]) -> str:
    book_obj = item.get("book") if isinstance(item.get("book"), dict) else {}
    return str(item.get("bookId") or book_obj.get("bookId") or "").strip()


def _evaluate_catalog_readability(item: Dict[str, Any]) -> Dict[str, Any]:
    """根据目录判断微信读书候选是否真的存在可下载正文。"""
    raw = item.get("updated") or item.get("chapterInfos") or item.get("chapters") or []
    if not isinstance(raw, list):
        raw = []

    chapters = [c for c in raw if isinstance(c, dict) and c.get("chapterUid")]
    if not chapters:
        return {
            "state": "empty", "label": "空书", "chapter_count": 0,
            "word_count": 0, "note": "微信读书只收录了书目信息，chapterInfos 没有正文目录",
        }

    def is_cover(c: Dict[str, Any]) -> bool:
        title = re.sub(r"\s+", "", str(c.get("title") or "")).lower()
        words = int(c.get("wordCount") or 0)
        return title in ("封面", "封皮", "书封", "cover") and words <= 2

    usable = [c for c in chapters if not is_cover(c)]
    if not usable:
        return {
            "state": "empty", "label": "空书", "chapter_count": len(chapters),
            "word_count": 0, "note": "目录只有封面，没有可读正文",
        }

    total_words = 0
    has_assets = False
    positive = 0
    for c in usable:
        try:
            words = max(0, int(c.get("wordCount") or 0))
        except Exception:
            words = 0
        total_words += words
        if words > 1:
            positive += 1
        if c.get("tar") or c.get("files"):
            has_assets = True

    # 只要存在有字数的正文章，或者有章节资源包，就按有正文处理。
    if positive > 0 or total_words >= 10 or has_assets:
        return {
            "state": "readable", "label": "有正文", "chapter_count": len(usable),
            "word_count": total_words,
            "note": "目录 %d 章，正文约 %d 字" % (len(usable), total_words),
        }

    return {
        "state": "empty", "label": "空书", "chapter_count": len(usable),
        "word_count": total_words,
        "note": "存在目录条目，但全部为零字/无正文资源，按空书处理",
    }


def _probe_weread_readability_batch(client: WeReadClient,
                                     book_ids: Iterable[str]) -> Dict[str, Dict[str, Any]]:
    """校验微信读书候选是否有真实 Reader、目录和正文。

    v4.14：Reader 页面用于可读性证据；不再强制依赖旧版 psvts 字段：
      1. GET /web/reader/<encodeId>，建立 Reader 会话并读取 __INITIAL_STATE__ / psvts；
      2. 再 POST /web/book/chapterInfos；
      3. 目录存在且有正文字数/资源 => readable；
      4. Reader 页面本身不存在/没有 Reader 初始状态 => empty；
      5. 登录、网络、限流等临时问题 => unknown，不误判为空书。

    之前直接 POST chapterInfos，即使带 Cookie 也可能缺少 Reader 会话上下文，
    从而让整批正常书都显示“正文未确认”。
    """
    ids: List[str] = []
    seen = set()
    for value in book_ids:
        bid = str(value or "").strip()
        if bid.isdigit() and bid not in seen:
            seen.add(bid)
            ids.append(bid)
    if not ids:
        return {}

    cache = getattr(client, "_readability_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        setattr(client, "_readability_cache", cache)

    def unknown_result(exc: BaseException) -> Dict[str, Any]:
        return {
            "state": "unknown", "label": "未确认", "chapter_count": 0,
            "word_count": 0, "note": _error_summary(exc),
        }

    def empty_result(note: str) -> Dict[str, Any]:
        return {
            "state": "empty", "label": "空书", "chapter_count": 0,
            "word_count": 0, "note": note,
        }

    def reader_result(note: str, chapter_count: int = 0,
                      word_count: int = 0) -> Dict[str, Any]:
        """Reader 页面已确认可进入，但目录/字数接口暂时不能完整确认。"""
        return {
            "state": "reader_ok", "label": "Reader可打开",
            "chapter_count": int(chapter_count or 0),
            "word_count": int(word_count or 0), "note": note,
        }

    def probe_one(bid: str) -> Dict[str, Any]:
        referer = reader_url_for(bid)
        try:
            # 与正式下载一致：必须先打开 Reader，让服务端建立该书 Reader 会话。
            reader_html = client.get_text(referer, referer=referer)
            # 可读性检查只需要证明“这个 Reader 页面对应这本书”；
            # 不应该复用下载阶段 read_reader_state() 对 psvts 的强制要求。
            # 2026-10 的页面上，很多正常书没有暴露旧版 psvts 字段，
            # 这正是 v4.13 整批显示“正文未确认”的主要原因。
            try:
                initial_state = extract_initial_state(reader_html)
                reader_obj = initial_state.get("reader", {}) if isinstance(initial_state, dict) else {}
                book_info = reader_obj.get("bookInfo", {}) if isinstance(reader_obj, dict) else {}
                state_book_id = str(book_info.get("bookId") or "")
            except ParseError as exc:
                probe_text = str(reader_html or "")
                reader_markers = sum(
                    1 for token in (
                        "__INITIAL_STATE__", '"reader"', '"bookInfo"',
                        "readerControls", "wr_reader", "/web/reader/"
                    )
                    if token in probe_text
                )
                if reader_markers >= 2:
                    return reader_result(
                        "Reader 页面已返回可阅读结构，但状态格式暂未完整解析：%s" %
                        str(exc)[:140])
                # 没有 Reader 特征时先按空书处理；明确的网络/权限异常在外层单独捕获。
                return empty_result("Reader 页面没有可阅读结构，按只收录书目/无正文处理")

            if not state_book_id:
                # 初始状态存在但字段结构变化时，不再武断判空书。
                # 这类情况只影响可读性确认；高可信书目匹配仍可成立。
                return unknown_result(ParseError("Reader 初始状态存在，但未找到 reader.bookInfo.bookId"))

            if state_book_id != bid:
                return unknown_result(ParseError(
                    "Reader 返回 bookId=%s，与目标 %s 不一致" % (state_book_id, bid)))

            try:
                record, chapters = fetch_catalog(client, bid, referer)
            except ParseError as exc:
                msg = str(exc)
                # chapterInfos 明确告诉我们没有目录，这是可靠的“空书”证据。
                if "找不到" in msg or "目录为空" in msg:
                    return empty_result("Reader 书目存在，但 chapterInfos 明确没有正文目录")
                # 其它解析格式变化不应否定 Reader 页面本身。
                return reader_result(
                    "Reader 初始状态已确认；目录格式暂未识别：%s" %
                    str(exc)[:150])
            except (ApiError, NetworkError, RateLimitError,
                    AuthError, PermissionDeniedError) as exc:
                # 登录/限流/接口波动只影响可读性确认，不影响书目匹配。
                return reader_result(
                    "Reader 初始状态已确认；目录接口暂不可用：%s" %
                    _error_summary(exc))

            chapters = readable_chapters(chapters)
            if not chapters:
                # chapterInfos 请求成功但没有任何可读章节，是明确空书证据。
                return empty_result("chapterInfos 请求成功，但目录只有封面或没有可读章节")

            # fetch_catalog 已把正常目录解析为 Chapter，这里直接按章节判断。
            total_words = 0
            positive = 0
            has_assets = False
            for ch in chapters:
                words = max(0, int(getattr(ch, "words", 0) or 0))
                total_words += words
                if words > 1:
                    positive += 1
                if str(getattr(ch, "tar", "") or ""):
                    has_assets = True
            if positive > 0 or total_words >= 10 or has_assets:
                return {
                    "state": "readable", "label": "有正文",
                    "chapter_count": len(chapters), "word_count": total_words,
                    "note": "Reader 可打开；目录 %d 章，正文约 %d 字" % (
                        len(chapters), total_words),
                }
            # chapterInfos 成功返回章节，但所有章节均零字且无正文资源，
            # 这是比 Reader 页面存在更强的空书证据。
            return empty_result("Reader 有目录，但章节全部为零字且没有正文资源")

        except (AuthError, PermissionDeniedError, NetworkError, RateLimitError, ApiError) as exc:
            return unknown_result(exc)
        except urllib.error.HTTPError as exc:
            # urllib 通常已被 WeReadClient 包装，这里作为额外防御。
            if int(getattr(exc, "code", 0) or 0) == 404:
                return empty_result("Reader 页面 404，按无正文书目处理")
            return unknown_result(exc)
        except Exception as exc:
            return {
                "state": "unknown", "label": "未确认", "chapter_count": 0,
                "word_count": 0, "note": "Reader/目录校验异常：%s" % str(exc)[:180],
            }

    # v4.14：逐个候选探测 Reader；正文接口失败不再否决高可信书目匹配。
    # 逐个候选建立 Reader 会话；同一 bookId 在整轮匹配中仍由 cache 只检查一次。
    for bid in ids:
        if bid not in cache:
            cache[bid] = probe_one(bid)

    return {bid: dict(cache.get(bid) or {}) for bid in ids}
