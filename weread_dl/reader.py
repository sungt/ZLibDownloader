# -*- coding: utf-8 -*-
"""Reader 页面状态（psvts）、目录 chapterInfos、单章正文抓取。"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .config import ROOT
from .errors import ApiError, AuthError, ChapterError, LockedChapterError, ParseError
from .logs import log
from .postprocess import sanitize_book_css
from .protocol import decode_content_shards, make_content_params, reader_url_for, txt_to_xhtml

from typing import TYPE_CHECKING
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from .client import WeReadClient

# ══════════════════════════════════════════════════════════════════════
# 4. Reader 状态 / 目录
# ══════════════════════════════════════════════════════════════════════
@dataclass
class ReaderState:
    book_id: str
    book_title: str
    author: str
    cover: str
    psvts: str
    pclts: str
    token: str
    # v4.17.1：登录状态与书籍权限信息（用于诊断“只能拿到试读片段”）
    logged_in: Optional[bool] = None          # None = 页面没有 user 信息，无法判断
    book_flags: Dict[str, Any] = field(default_factory=dict)


_ANY_TAG_RE = re.compile(r"<[A-Za-z!?/]")


def is_preview_payload(decoded: str) -> bool:
    """EPUB 书的正常章节解码后一定是 XHTML；完全不含标签的非空文本就是试读片段。"""
    text = (decoded or "").strip()
    return bool(text) and not _ANY_TAG_RE.search(text)


def extract_initial_state(reader_html: str) -> Dict[str, Any]:
    match = re.search(
        r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;\s*\(function",
        reader_html, flags=re.S)
    if not match:
        raise ParseError("Reader 页面缺少 window.__INITIAL_STATE__（页面结构可能已变）")
    return json.loads(match.group(1))


def read_reader_state(reader_html: str) -> ReaderState:
    state = extract_initial_state(reader_html)
    reader = state.get("reader", {})
    book_info = reader.get("bookInfo", {})
    book_id = str(book_info.get("bookId") or "")
    if not book_id:
        raise ParseError("缺少 reader.bookInfo.bookId")
    psvts = reader.get("psvts") or ""
    if not psvts:
        raise AuthError("缺少 reader.psvts（可能需要重新登录或账号无阅读权限）")
    user = state.get("user")
    logged_in: Optional[bool] = None
    if isinstance(user, dict) and ("skey" in user or "name" in user):
        # 游客访问时 user.skey / user.name 为空字符串；已登录时有值。
        logged_in = bool(user.get("skey") or user.get("name"))
    flags = {k: book_info.get(k) for k in ("paid", "free", "soldout", "maxFreeChapter", "payType", "price")
             if k in book_info}
    return ReaderState(
        book_id=book_id,
        book_title=book_info.get("title") or book_id,
        author=book_info.get("author") or "",
        cover=book_info.get("cover") or "",
        psvts=psvts,
        pclts=reader.get("pclts") or "",
        token=reader.get("token") or "",
        logged_in=logged_in,
        book_flags=flags,
    )


def open_reader_state(client: "WeReadClient", url: str, *, allow_renew: bool = True) -> ReaderState:
    """打开 Reader 页并解析状态；psvts 缺失时先续期 Cookie 再重开一次（v4.16.1）。

    psvts 是正文分片请求的必需参数。缺失有两种可能：登录态失效/无阅读权限，
    或微信读书网页协议已变化。续期后仍缺失时给出能区分这两种情况的明确提示，
    而不是笼统地报“登录失效”。
    """
    reader_html = client.get_text(url, referer=url)
    try:
        return read_reader_state(reader_html)
    except AuthError as exc:
        if "psvts" not in str(exc) or not allow_renew:
            raise
        log.info("    ⚠ Reader 页面缺少 psvts，尝试续期 Cookie 后重新打开一次")

    renewed = False
    try:
        renewed = bool(client.renew())
    except Exception as renew_exc:
        log.info("    ↻ Cookie 续期失败：%s" % str(renew_exc)[:100])
    reader_html = client.get_text(url, referer=url)
    try:
        return read_reader_state(reader_html)
    except AuthError as exc2:
        if "psvts" not in str(exc2):
            raise
        raise AuthError(
            "Reader 页面仍缺少 reader.psvts（Cookie 续期%s）。"
            "如果在浏览器里能正常阅读这本书，说明微信读书网页协议可能已变化，需要更新下载器；"
            "否则请重新导出 Cookie，或确认当前账号有这本书的阅读权限。"
            % ("成功" if renewed else "未成功")
        ) from exc2


@dataclass
class Chapter:
    uid: str
    title: str
    level: int = 1
    words: int = 0
    tar: str = ""
    idx: int = 0
    # v2.5：chapterInfos 中部分父级标题页会带非零 wordCount，
    # 但正文实际只是标题壳；结合目录层级识别，避免把合法父级章误判为残缺。
    has_children: bool = False


def fetch_catalog(client: WeReadClient, book_id: str, referer: str) -> Tuple[Dict[str, Any], List[Chapter]]:
    payload = client.post_json(
        ROOT + "/web/book/chapterInfos", {"bookIds": [book_id]}, referer=referer)

    # 先把接口本身的登录/权限错误直接暴露出来，避免被误报成“找不到目录”。
    if isinstance(payload, dict):
        err_code = payload.get("errCode")
        if err_code is None:
            err_code = payload.get("errcode")
        err_msg = payload.get("errMsg") or payload.get("errmsg") or payload.get("message")
        if err_code not in (None, 0, "0") or err_msg:
            raise ApiError(
                "chapterInfos 接口返回错误: errCode=%r errMsg=%r"
                % (err_code, err_msg)
            )

    candidates: List[Any]
    if isinstance(payload, list):
        candidates = payload
    elif isinstance(payload, dict):
        data = payload.get("data")
        books = payload.get("books")
        if isinstance(data, list):
            candidates = data
        elif isinstance(data, dict):
            candidates = [data]
        elif isinstance(books, list):
            candidates = books
        elif isinstance(books, dict):
            candidates = [books]
        else:
            candidates = [payload]
    else:
        raise ParseError("chapterInfos 响应结构异常")

    for item in candidates:
        if not isinstance(item, dict):
            continue
        if str(item.get("bookId") or item.get("book", {}).get("bookId") or "") != book_id:
            continue
        raw = item.get("updated") or item.get("chapterInfos") or item.get("chapters") or []
        chapters: List[Chapter] = []
        for c in raw:
            if not isinstance(c, dict) or not c.get("chapterUid"):
                continue
            chapters.append(Chapter(
                uid=str(c.get("chapterUid")),
                title=c.get("title") or "chapter %s" % c.get("chapterUid"),
                level=int(c.get("level") or 1),
                words=int(c.get("wordCount") or 0),
                tar=str(c.get("tar") or ""),
                idx=int(c.get("chapterIdx") or 0),
            ))

        # 目录通常是深度优先顺序：若下一条 level 更深，当前条目就是父级标题页。
        # 《走进史学》这类论文集大量存在“文章总标题 + 若干子节”的结构。
        for i, chapter in enumerate(chapters[:-1]):
            try:
                chapter.has_children = int(chapters[i + 1].level or 1) > int(chapter.level or 1)
            except Exception:
                chapter.has_children = False
        return item, chapters
    raise ParseError("chapterInfos 中找不到 bookId=%s 的目录" % book_id)


def readable_chapters(chapters: List[Chapter]) -> List[Chapter]:
    """过滤封面项/无正文项（content.lua readable_chapters 同款）"""
    out = []
    for c in chapters:
        if c.title == "封面" and c.words == 0:
            continue
        out.append(c)
    return out


# ══════════════════════════════════════════════════════════════════════
# 7. 章节抓取（核心：refresh psvts → e_0/e_1/e_3 或 t_0/t_1 → decode）
# ══════════════════════════════════════════════════════════════════════
class FetchError(ChapterError):
    pass


def fetch_chapter_xhtml(client: WeReadClient, book_id: str, chapter: Chapter,
                        content_format: List[str], sleep_s: float,
                        want_css: bool = True) -> Tuple[str, str]:
    """返回 (xhtml_body_source, css)。css 仅 EPUB 书有；TXT 书返回转换后的 body。

    v4.16.1：want_css=False 时不再请求 e_2 样式分片。整本书只保留一份 CSS，
    旧版每章都请求 e_2 却只用第一章的结果，白白多一次请求和一次间隔等待。
    """
    # ① 每章重新打开 Reader 页刷新 psvts（插件同款：不跨章复用）
    referer = reader_url_for(book_id, chapter.uid)
    psvts = open_reader_state(client, referer).psvts

    def post(endpoint: str, *, style: bool = False) -> str:
        params = make_content_params(book_id, chapter.uid, psvts, style=style, sc=1)
        result = client.request(ROOT + endpoint, method="POST",
                                data=params, referer=referer).decode("utf-8", "replace")
        if result == "{}":
            raise FetchError("%s 返回空对象（chapterUid=%s，可能无权限）" % (endpoint, chapter.uid))
        if sleep_s:
            time.sleep(sleep_s)
        return result

    def fetch_txt() -> str:
        t0 = post("/web/book/chapter/t_0")
        try:
            t1 = post("/web/book/chapter/t_1")
        except FetchError:
            t1 = ""
        return txt_to_xhtml(decode_content_shards(t0, t1))

    if content_format[0] == "txt":
        return fetch_txt(), ""

    # ② 先打 e_0；若返回 JSON 元数据（含 "bookId"）说明这是 TXT 书
    e0 = post("/web/book/chapter/e_0")
    if e0.startswith("{") and '"bookId"' in e0:
        content_format[0] = "txt"
        return fetch_txt(), ""

    content_format[0] = "epub"
    e1 = post("/web/book/chapter/e_1")
    e3 = post("/web/book/chapter/e_3")
    xhtml = decode_content_shards(e0, e1, e3)
    if is_preview_payload(xhtml):
        # 无权限时服务器不报错，而是返回约 200 字的纯文本试读片段（无任何标签，以“...”结尾）。
        raise LockedChapterError(
            "服务器只返回了 %d 字试读片段（无此章阅读权限）" % len(xhtml.strip()), len(xhtml.strip()))

    css = ""
    if want_css:
        try:
            css = sanitize_book_css(decode_content_shards(post("/web/book/chapter/e_2", style=True)))
        except FetchError:
            pass
    return xhtml, css
