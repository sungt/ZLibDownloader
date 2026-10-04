#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
微信读书下载器 v4.16.1（精确书名优先匹配版 · P0 修复，纯 HTTP API 路线，无浏览器）
===================================================================

实现原理来自 finlater/weread.koplugin（docs/weread_koplugin_full_book_download_flow.md），
参考其实现 scripts/fetch_weread_epub.py 与 weread/lib/{protocol,content}.lua：

    微信读书 Web Reader 的正文不在 DOM 里，而是由
        POST /web/book/chapter/e_0
        POST /web/book/chapter/e_1
        POST /web/book/chapter/e_3        (CSS: e_2, st=1)
        TXT 书: t_0 / t_1
    三个分片返回，每片带 32 字符 MD5 前缀校验，拼接后经
    「字符交换逆变换 → base64url 解码 → UTF-8 修复」还原成 XHTML。

    每个分片请求需要:
        b  = _e(bookId)          c  = _e(chapterUid)
        ps = psvts               pc = _e(ct)
        ct = unix 秒             r  = random(0..9999)^2
        sc = 1                   st = 0 (CSS 时 1)
        prevChapter = false      s  = sign(sorted_query(params))

    psvts 来自 Reader 页面 window.__INITIAL_STATE__.reader.psvts，
    每章下载前重新 GET 该章 Reader 页刷新（插件同款行为）。

与 v1 (weread_dl.py, Canvas Hook) 的差异
-------------------------------------------------------------------
* 无 Playwright / 无浏览器，单章 ~4 次 HTTP 请求，快 10-100 倍
* 拿到的是服务端原始 XHTML（保留排版/样式/脚注结构），不是 canvas 重建文本
* 断点续传：每章写入 .resume/text/ + SHA256 checkpoint，中断后自动跳过已完成章
* 图片：chapter.tar（实际可能是 zip）+ XHTML 内远程图 → 全部本地化并重写 URL
* 限制：拿不到"划线高亮/想法"等 canvas 层信息；付费章仍需账号有权限（与 v1 相同）

使用
-------------------------------------------------------------------
    # 下载（cookie 默认读 ../weread.qq.com_cookies.txt）
    python WeReadDownloader_GUI.py 695233
    python WeReadDownloader_GUI.py "https://weread.qq.com/web/reader/9e632270813abc06dg01440e"

    # 不带参数 → 交互式输入书籍 ID / 链接
    python WeReadDownloader_GUI.py

    # 只看目录不下载
    python WeReadDownloader_GUI.py 695233 --list

    # 中断后续跑（自动跳过已完成章节）；--fresh 强制重下
    python WeReadDownloader_GUI.py 695233
    python WeReadDownloader_GUI.py 695233 --fresh

免责声明
-------------------------------------------------------------------
仅供个人学习与技术研究使用。本工具只能读取当前登录账号**有权限阅读**的内容，
不具备、也不尝试绕过任何付费授权。请遵守微信读书用户协议与相关法律。
"""

from __future__ import annotations

import argparse
import base64
import difflib
import hashlib
import html
import io
import json
import os
import posixpath
import random
import re
import shutil
import socket
import sys
import tarfile
import time
import threading
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
import uuid
import zipfile
from dataclasses import dataclass, field
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

ROOT = "https://weread.qq.com"
HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_COOKIE = os.path.join(os.path.dirname(HERE), "weread.qq.com_cookies.txt")
DEFAULT_OUT_ROOT = os.path.join(os.path.dirname(HERE), "downloads")

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 Edg/135.0.0.0"
)

MAX_IMAGE_BYTES = 64 * 1024 * 1024        # 单张远程图片上限 64 MiB
MAX_TAR_ENTRY_BYTES = 512 * 1024 * 1024   # 资源包单项上限 512 MiB
APP_VERSION = "4.16.1"

# v3.6：统一网络重试策略。请求级重试只处理瞬时网络/限流/服务端故障；
# 章节“正文不完整”仍由章节层自己的完整性重试负责，避免把两类问题混在一起。
NETWORK_MAX_ATTEMPTS = 4
NETWORK_BACKOFF_BASE = 1.25
RETRYABLE_HTTP_CODES = {408, 425, 429, 499, 500, 502, 503, 504, 520, 521, 522, 523, 524}

# v4.7：内置书单快捷入口。均使用程序当前可解析且已验证存在的真实页面。
WEREAD_BUILTIN_SHORTCUTS = [
    {"name": "飙升榜", "url": "https://weread.qq.com/web/category/rising"},
    {"name": "热搜榜", "url": "https://weread.qq.com/web/category/hot_search"},
    {"name": "新书榜", "url": "https://weread.qq.com/web/category/newbook"},
    {"name": "小说榜", "url": "https://weread.qq.com/web/category/general_novel_rising"},
    {"name": "总榜", "url": "https://weread.qq.com/web/category/all"},
    {"name": "神作榜", "url": "https://weread.qq.com/web/category/newrating_publish"},
    {"name": "历史", "url": "https://weread.qq.com/web/category/200000"},
    {"name": "文学", "url": "https://weread.qq.com/web/category/300000"},
    {"name": "计算机", "url": "https://weread.qq.com/web/category/700000"},
    {"name": "心理", "url": "https://weread.qq.com/web/category/800000"},
    {"name": "社会文化", "url": "https://weread.qq.com/web/category/900000"},
]

DOUBAN_BUILTIN_SHORTCUTS = [
    {"name": "豆瓣图书 Top250", "url": "https://m.douban.com/subject_collection/book_top250"},
    {"name": "豆瓣每月热门图书", "url": "https://m.douban.com/subject_collection/book_hot_monthly"},
    {"name": "文学纪念碑丛书", "url": "https://book.douban.com/series/6284"},
    {"name": "豆瓣五星图书·短篇小说", "url": "https://www.douban.com/doulist/251683/"},
]


class WeReadError(RuntimeError):
    """可向用户说明的微信读书下载器错误基类。"""
    category = "程序错误"


class NetworkError(WeReadError):
    category = "网络错误"


class RateLimitError(NetworkError):
    category = "请求受限"


class AuthError(WeReadError):
    category = "登录状态失效"


class PermissionDeniedError(WeReadError):
    category = "无阅读权限"


class ParseError(WeReadError):
    category = "页面/接口解析异常"


class SearchServiceError(WeReadError):
    category = "微信读书搜索异常"


class ApiError(WeReadError):
    category = "微信读书接口错误"


class ChapterError(WeReadError):
    category = "章节下载异常"


class EpubBuildError(WeReadError):
    category = "EPUB 打包异常"


def _error_summary(exc: BaseException) -> str:
    """把内部异常转换成适合日志/GUI 展示的稳定分类。"""
    category = getattr(exc, "category", "程序内部错误")
    msg = str(exc).strip() or exc.__class__.__name__
    return "%s：%s" % (category, msg)


def _retry_delay(attempt: int, retry_after: Optional[str] = None) -> float:
    """指数退避 + 少量抖动；Retry-After 合法时优先采用。"""
    if retry_after:
        try:
            value = float(str(retry_after).strip())
            if 0 <= value <= 120:
                return value
        except (TypeError, ValueError):
            pass
    return min(20.0, NETWORK_BACKOFF_BASE * (2 ** max(0, attempt - 1))) + random.uniform(0.05, 0.35)


# GUI 控制信号改为线程局部，避免下载线程与豆瓣/分类/书架等辅助线程互相覆盖。
# 旧全局变量保留作为 CLI/兼容兜底；GUI 工作线程优先读取 thread-local。
_GUI_CANCEL_EVENT = None
_GUI_PAUSE_EVENT = None
_GUI_SKIP_EVENT = None
_GUI_THREAD_CONTROL = threading.local()


def _set_gui_thread_control(cancel_event=None, pause_event=None, skip_event=None) -> None:
    _GUI_THREAD_CONTROL.active = True
    _GUI_THREAD_CONTROL.cancel_event = cancel_event
    _GUI_THREAD_CONTROL.pause_event = pause_event
    _GUI_THREAD_CONTROL.skip_event = skip_event


def _clear_gui_thread_control() -> None:
    for name in ("active", "cancel_event", "pause_event", "skip_event"):
        try:
            delattr(_GUI_THREAD_CONTROL, name)
        except Exception:
            pass


def _gui_control_event(name: str):
    if getattr(_GUI_THREAD_CONTROL, "active", False):
        return getattr(_GUI_THREAD_CONTROL, name, None)
    return {
        "cancel_event": _GUI_CANCEL_EVENT,
        "pause_event": _GUI_PAUSE_EVENT,
        "skip_event": _GUI_SKIP_EVENT,
    }.get(name)


class SkipCurrentBook(BaseException):
    """GUI 请求仅跳过当前书籍；必须绕过正文内部的 except Exception。"""


def _check_gui_cancel() -> None:
    """GUI 安全检查点：停止、跳过当前与暂停；线程间互不干扰。"""
    cancel_event = _gui_control_event("cancel_event")
    pause_event = _gui_control_event("pause_event")
    skip_event = _gui_control_event("skip_event")
    if cancel_event is not None and cancel_event.is_set():
        raise KeyboardInterrupt("用户已停止任务")
    if skip_event is not None and skip_event.is_set():
        try:
            skip_event.clear()
        except Exception:
            pass
        raise SkipCurrentBook("用户跳过当前书籍")
    while pause_event is not None and pause_event.is_set():
        if cancel_event is not None and cancel_event.is_set():
            raise KeyboardInterrupt("用户已停止任务")
        if skip_event is not None and skip_event.is_set():
            try:
                skip_event.clear()
            except Exception:
                pass
            raise SkipCurrentBook("用户跳过当前书籍")
        time.sleep(0.12)


# ══════════════════════════════════════════════════════════════════════
# 1. _e() 编码 / 签名（端口自 weread/lib/protocol.lua，与 wr_hash 同算法）
#    已验证: _e("695233") == "ce032b305a9bc1ce0b0dd2a"
#    注意: koplugin 版支持非数字输入（type_flag="4", 按字符码转 hex），
#          v1 wr_hash 只支持数字；本章节目录的 chapterUid 是数字，两者一致。
# ══════════════════════════════════════════════════════════════════════
def md5_hex(value) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.md5(value).hexdigest()


def weread_e(value) -> str:
    s = str(value)
    h = md5_hex(s)
    result = h[:3]

    if re.fullmatch(r"\d+", s):
        chunks = [format(int(s[i:i + 9]), "x") for i in range(0, len(s), 9)]
        type_flag = "3"
    else:
        chunks = ["".join(format(ord(ch), "x") for ch in s)]
        type_flag = "4"

    result += type_flag + "2" + h[-2:]
    for index, chunk in enumerate(chunks):
        result += format(len(chunk), "x").zfill(2) + chunk
        if index < len(chunks) - 1:
            result += "g"

    if len(result) < 20:
        result += h[:20 - len(result)]

    result += md5_hex(result)[:3]
    return result


def weread_sign(query: str) -> str:
    """JS 位运算哈希：种子 0x15051505，双通道奇偶异或，0x7fffffff 掩码"""
    a = 0x15051505
    b = a
    length = len(query)
    i = length - 1
    while i > 0:
        a = (a ^ (ord(query[i]) << ((length - i) % 30))) & 0x7FFFFFFF
        b = (b ^ (ord(query[i - 1]) << (i % 30))) & 0x7FFFFFFF
        i -= 2
    return format(a + b, "x").lower()


def _js_string(value) -> str:
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "null"
    return str(value)


def sorted_query(params: Dict[str, Any]) -> str:
    return "&".join(
        "%s=%s" % (k, urllib.parse.quote(_js_string(params[k]), safe=""))
        for k in sorted(params.keys())
    )


def make_content_params(book_id: str, chapter_uid, psvts: str,
                        *, style: bool = False, sc: int = 1) -> Dict[str, Any]:
    ct_value = int(time.time())
    ct = str(ct_value)
    if weread_e(ct) == psvts:      # 避免与 psvts 同值（protocol.lua 同款保护）
        ct_value += 1
        ct = str(ct_value)
    params: Dict[str, Any] = {
        "b": weread_e(book_id),
        "c": weread_e(chapter_uid),
        "r": str(random.randint(0, 9999) ** 2),
        "ct": ct,
        "ps": psvts,
        "pc": weread_e(ct),
        "sc": sc,
        "prevChapter": False,
        "st": 1 if style else 0,
    }
    params["s"] = weread_sign(sorted_query(params))
    return params


def reader_url_for(book_id: str, chapter_uid=None) -> str:
    url = ROOT + "/web/reader/" + weread_e(book_id)
    if chapter_uid is not None:
        url += "k" + weread_e(chapter_uid)
    return url


# ══════════════════════════════════════════════════════════════════════
# 2. 正文分片解码（端口自 content.lua / fetch_weread_epub.py）
#    流程: 校验 MD5 前缀 → 拼接 → 去首字符 → 逆字符交换 → base64url → UTF-8 修复
# ══════════════════════════════════════════════════════════════════════
def checked_body(response_text: str) -> str:
    # v2.4：不能把“过短异常响应”静默当作空分片。旧逻辑 len<=32 直接返回空串，
    # 若某个 e_0/e_1/e_3 临时返回异常短内容，剩余分片仍可能解出只有标题的 XHTML。
    # 现在：不足 32 字符直接报错；恰好 32 字符时也必须是空正文的合法 MD5。
    if len(response_text) < 32:
        raise ParseError("分片响应异常过短：%d 字符" % len(response_text))
    expected = response_text[:32]
    body = response_text[32:]
    actual = md5_hex(body).upper()
    if actual != expected:
        raise ParseError("分片 MD5 校验失败: expected=%s actual=%s" % (expected, actual))
    return body


def swap_positions(encoded: str) -> List[int]:
    length = len(encoded)
    if length < 4:
        return []
    if length < 11:
        return [0, 2]
    n = min(4, (length + 9) // 10)
    tmp = ""
    for i in range(length - 1, length - n - 1, -1):
        tmp += str(int(bin(ord(encoded[i]))[2:], 4))
    result: List[int] = []
    m = length - n - 2
    step = len(str(m))
    i = 0
    while len(result) < 10 and i + step < len(tmp):
        result.append(int(tmp[i:i + step]) % m)
        result.append(int(tmp[i + 1:i + 1 + step]) % m)
        i += step
    return result


def reverse_swaps(encoded: str, positions: List[int]) -> str:
    chars = list(encoded)
    for i in range(len(positions) - 1, -1, -2):
        for k in (1, 0):
            left = positions[i] + k
            right = positions[i - 1] + k
            chars[left], chars[right] = chars[right], chars[left]
    return "".join(chars)


def repair_utf8(binary_text: str) -> str:
    """base64 解出的字节按 latin-1 读成了 str，这里把多字节序列拼回 Unicode"""
    out: List[str] = []
    i = 0
    n = len(binary_text)
    while i < n:
        b0 = ord(binary_text[i])
        if 0xC0 <= b0 <= 0xDF and i + 1 < n:
            b1 = ord(binary_text[i + 1])
            if 0x80 <= b1 <= 0xBF:
                out.append(chr(((b0 & 0x1F) << 6) | (b1 & 0x3F)))
                i += 2
                continue
        if 0xE0 <= b0 <= 0xEF and i + 2 < n:
            b1 = ord(binary_text[i + 1])
            b2 = ord(binary_text[i + 2])
            if 0x80 <= b1 <= 0xBF and 0x80 <= b2 <= 0xBF:
                out.append(chr(((b0 & 0x0F) << 12) | ((b1 & 0x3F) << 6) | (b2 & 0x3F)))
                i += 3
                continue
        # 合法 UTF-8 的 4 字节序列首字节只能是 0xF0-0xF4（U+10000–U+10FFFF）；
        # 0xF5-0xF7 非法，若强行拼码点会超过 0x10FFFF 导致 chr() 抛错。
        if 0xF0 <= b0 <= 0xF4 and i + 3 < n:
            b1 = ord(binary_text[i + 1])
            b2 = ord(binary_text[i + 2])
            b3 = ord(binary_text[i + 3])
            if 0x80 <= b1 <= 0xBF and 0x80 <= b2 <= 0xBF and 0x80 <= b3 <= 0xBF:
                cp = ((b0 & 0x07) << 18) | ((b1 & 0x3F) << 12) | \
                     ((b2 & 0x3F) << 6) | (b3 & 0x3F)
                if cp <= 0x10FFFF:
                    out.append(chr(cp))
                    i += 4
                    continue
        out.append(binary_text[i])
        i += 1
    return "".join(out)


def decode_encoded_payload(encoded_payload: str) -> str:
    if not encoded_payload:
        return ""
    encoded_payload = encoded_payload[1:]
    reordered = reverse_swaps(encoded_payload, swap_positions(encoded_payload))
    b64 = re.sub(r"[^A-Za-z0-9+/]", "", reordered.replace("-", "+").replace("_", "/"))
    padding = "=" * (-len(b64) % 4)
    binary = base64.b64decode(b64 + padding).decode("latin-1")
    return repair_utf8(binary)


def decode_content_shards(*shards: str) -> str:
    payload = "".join(checked_body(s) for s in shards if s)
    return decode_encoded_payload(payload)


def txt_to_xhtml(text: str) -> str:
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    paragraphs = ["<p>%s</p>" % html.escape(line.rstrip())
                  for line in lines if line.strip()]
    return "\n".join(paragraphs)


# CSS font-size:0 安全处理（v1.5）
#
# 旧版使用正则 `font-size\s*:\s*0...` 直接删除，存在两个问题：
# 1) 会把合法的 0.75em / 0.9em 等误识别为 0；
# 2) font-size:0 有时是 inline-block 消缝等正常布局技巧，不能一刀切删除。
#
# 新版只识别“数值确实为 0”的声明，并采用保守策略：
# - 明显属于正文/章节文本容器，且没有子元素字号恢复规则时：改为 1em；
# - 布局/图标/伪元素用途，或存在后代非零字号规则时：原样保留。
_FONT_SIZE_DECL_RE = re.compile(
    r"(?P<prefix>\bfont-size\s*:\s*)(?P<value>[^;{}]+)(?P<semi>;?)",
    flags=re.I,
)
_ZERO_FONT_SIZE_VALUE_RE = re.compile(
    r"^\s*[+-]?0+(?:\.0+)?(?:px|pt|pc|in|cm|mm|q|em|rem|ex|ch|vw|vh|vmin|vmax|%|lh|rlh)?"
    r"\s*(?:!important\s*)?$",
    flags=re.I,
)
_CSS_SIMPLE_BLOCK_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}", flags=re.S)
_CSS_LAYOUT_HINT_RE = re.compile(
    r"(?:^|[-_#.])(?:icon|ico|spacer|gap|clear|clearfix|hidden|mask|placeholder|bullet|dot|"
    r"separator|sep|toolbar|button|btn|svg|image|img|figure|cover|logo)(?:$|[-_:#.])",
    flags=re.I,
)
_CSS_TEXT_HINT_RE = re.compile(
    r"(?:content|chapter|reader|text|paragraph|para|article|body|book|main|page|正文)",
    flags=re.I,
)


def _is_exact_zero_font_size(value: str) -> bool:
    """只把 0 / 0px / 0.0em 等判定为零；0.75em、0.9em 必须保留。"""
    return bool(_ZERO_FONT_SIZE_VALUE_RE.fullmatch(value or ""))


def _has_nonzero_font_size(body: str) -> bool:
    for m in _FONT_SIZE_DECL_RE.finditer(body):
        if not _is_exact_zero_font_size(m.group("value")):
            return True
    return False


def _selector_has_descendant_font_restore(css: str, selector_text: str) -> bool:
    """检测 `.wrapper {font-size:0}` + `.wrapper span {font-size:1em}` 这类正常消缝写法。"""
    anchors = re.findall(r"[.#][A-Za-z0-9_-]+", selector_text)
    if not anchors:
        return False
    # 优先最后一个 class/id，它通常最能代表当前容器。
    anchor = anchors[-1]
    base = " ".join(selector_text.split())
    for bm in _CSS_SIMPLE_BLOCK_RE.finditer(css):
        other_sel = " ".join(bm.group("selectors").split())
        if other_sel == base or anchor not in other_sel:
            continue
        # 必须看起来是后代/子元素规则，而不是完全无关的同名片段。
        if not re.search(re.escape(anchor) + r"(?:\s+|\s*[>+~]\s*)", other_sel):
            continue
        if _has_nonzero_font_size(bm.group("body")):
            return True
    return False


def _font_zero_risk(selector_text: str, body: str, css: str) -> tuple[bool, str]:
    sel = " ".join(selector_text.split())
    low = sel.lower()

    # 伪元素、图标、占位/分隔类通常故意使用 0，不动。
    if "::before" in low or "::after" in low or _CSS_LAYOUT_HINT_RE.search(low):
        return False, "布局/图标用途"

    # 常见 inline-block / flex / grid 容器可能用 0 消除空隙；保守保留。
    if re.search(r"\bdisplay\s*:\s*(?:inline-block|inline-flex|flex|grid)\b", body, flags=re.I):
        return False, "布局容器"
    if re.search(r"\b(?:width|height)\s*:\s*0(?:px|em|rem|%)?\b", body, flags=re.I):
        return False, "零尺寸辅助元素"

    # 如果有后代元素重新设置了非零字号，这是典型的父级 font-size:0 消缝技巧。
    if _selector_has_descendant_font_restore(css, selector_text):
        return False, "检测到后代字号恢复规则"

    # 明确文本标签，或类/id 名称带正文语义，才视为高风险。
    if re.search(r"(?:^|[,\s>+~])(?:html|body|p|article|section|main|blockquote|li|td|th)(?=[.#:\[\s>+~,]|$)", low):
        return True, "文本元素可能被整体隐藏"
    if _CSS_TEXT_HINT_RE.search(low):
        return True, "正文/章节容器可能被整体隐藏"

    return False, "用途不明确，按保守策略保留"


def sanitize_book_css(css: str) -> str:
    """保守修复真正危险的 font-size:0；不再全局删除。"""
    if not css or "font-size" not in css.lower():
        return css

    fixed: List[Tuple[str, str]] = []
    kept: List[Tuple[str, str]] = []

    def _block_repl(bm: "re.Match[str]") -> str:
        selectors = bm.group("selectors")
        body = bm.group("body")
        if not any(_is_exact_zero_font_size(m.group("value")) for m in _FONT_SIZE_DECL_RE.finditer(body)):
            return bm.group(0)

        risk, reason = _font_zero_risk(selectors, body, css)
        short_sel = " ".join(selectors.split())[:160]
        if not risk:
            kept.append((short_sel, reason))
            return bm.group(0)

        def _decl_repl(dm: "re.Match[str]") -> str:
            value = dm.group("value")
            if not _is_exact_zero_font_size(value):
                return dm.group(0)
            important = " !important" if "!important" in value.lower() else ""
            return dm.group("prefix") + "1em" + important + dm.group("semi")

        fixed.append((short_sel, reason))
        return selectors + "{" + _FONT_SIZE_DECL_RE.sub(_decl_repl, body) + "}"

    cleaned = _CSS_SIMPLE_BLOCK_RE.sub(_block_repl, css)

    if fixed or kept:
        print("      [css] font-size:0 保守检查：修复 %d 处，保留 %d 处" % (len(fixed), len(kept)))
        for sel, reason in fixed[:8]:
            print("        [修复] %s -> 1em（%s）" % (sel, reason))
        if len(fixed) > 8:
            print("        [修复] 其余 %d 处省略" % (len(fixed) - 8))
        for sel, reason in kept[:8]:
            print("        [保留] %s（%s）" % (sel, reason))
        if len(kept) > 8:
            print("        [保留] 其余 %d 处省略" % (len(kept) - 8))

    return cleaned


# ══════════════════════════════════════════════════════════════════════
# 3. HTTP 客户端（urllib + Netscape cookie jar，零第三方依赖）
# ══════════════════════════════════════════════════════════════════════
class WeReadClient:
    def __init__(self, cookie_file: Optional[str], cookie_string: Optional[str],
                 save_cookies: Optional[str] = None) -> None:
        import http.cookiejar
        self.cookie_jar = http.cookiejar.MozillaCookieJar()
        self.save_cookies = save_cookies or cookie_file

        if cookie_file and os.path.isfile(cookie_file):
            self.cookie_jar.load(cookie_file, ignore_discard=True, ignore_expires=True)
            # Netscape 文件里 expiry=0 会被 Python CookieJar 视为“1970 年已过期”，
            # 即使 load(ignore_expires=True) 能加载，真正发请求时仍不会发送。
            # 将这类条目恢复为 session cookie，兼容浏览器导出的会话 Cookie。
            for cookie in self.cookie_jar:
                if cookie.expires == 0:
                    cookie.expires = None
                    cookie.discard = True
        if cookie_string:
            self._load_cookie_string(cookie_string)

        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.cookie_jar))

    def _load_cookie_string(self, cookie_string: str) -> None:
        import http.cookiejar
        simple = SimpleCookie()
        simple.load(cookie_string)
        for morsel in simple.values():
            self.cookie_jar.set_cookie(http.cookiejar.Cookie(
                version=0, name=morsel.key, value=morsel.value,
                port=None, port_specified=False,
                domain=".weread.qq.com", domain_specified=True,
                domain_initial_dot=True, path="/", path_specified=True,
                secure=False, expires=None, discard=True,
                comment=None, comment_url=None, rest={}, rfc2109=False))

    def persist_cookies(self) -> None:
        if not self.save_cookies:
            return
        os.makedirs(os.path.dirname(os.path.abspath(self.save_cookies)), exist_ok=True)
        self.cookie_jar.save(self.save_cookies, ignore_discard=True, ignore_expires=True)

    def request(self, url: str, *, method: str = "GET",
                data: Optional[Dict[str, Any]] = None,
                referer: str = ROOT + "/",
                accept: str = "application/json, text/plain, */*",
                max_bytes: Optional[int] = None) -> bytes:
        """统一 HTTP 请求入口（v3.6）。

        408/425/429/499/5xx 与连接超时采用指数退避自动重试；401/403
        直接分类为登录/权限问题，避免无意义重复请求。所有正文、封面、图片、
        分类页等经 WeReadClient 发出的请求都共享这一策略。
        """
        body = None
        headers = {
            "accept": accept,
            "origin": ROOT,
            "referer": referer,
            "user-agent": UA,
        }
        if data is not None:
            body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            headers["content-type"] = "application/json;charset=UTF-8"

        last_exc: Optional[BaseException] = None
        for attempt in range(1, NETWORK_MAX_ATTEMPTS + 1):
            _check_gui_cancel()
            req = urllib.request.Request(url, data=body, headers=headers, method=method)
            try:
                with self.opener.open(req, timeout=60) as resp:
                    if max_bytes is None:
                        return resp.read()
                    out = resp.read(max_bytes + 1)
                    if len(out) > max_bytes:
                        raise NetworkError("响应超过大小上限 (%d bytes): %s" % (max_bytes, url))
                    return out
            except urllib.error.HTTPError as exc:
                last_exc = exc
                try:
                    payload = exc.read().decode("utf-8", "replace")
                except Exception:
                    payload = ""
                detail = payload[:300].replace("\n", " ")
                if exc.code == 401:
                    raise AuthError("HTTP 401，Cookie/登录状态可能已失效：%s" % url) from exc
                if exc.code == 403:
                    raise PermissionDeniedError("HTTP 403，请检查阅读权限或登录状态：%s" % url) from exc
                retryable = exc.code in RETRYABLE_HTTP_CODES or 500 <= int(exc.code) <= 599
                if not retryable:
                    raise NetworkError("HTTP %d: %s%s" % (
                        exc.code, url, (" — " + detail) if detail else "")) from exc
                if attempt >= NETWORK_MAX_ATTEMPTS:
                    err_cls = RateLimitError if exc.code in (429, 499) else NetworkError
                    raise err_cls("HTTP %d 连续 %d 次失败：%s%s" % (
                        exc.code, NETWORK_MAX_ATTEMPTS, url,
                        (" — " + detail) if detail else "")) from exc
                retry_after = exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None
                wait_s = _retry_delay(attempt, retry_after)
                print("  [network] HTTP %d，%.1fs 后自动重试 %d/%d" % (
                    exc.code, wait_s, attempt + 1, NETWORK_MAX_ATTEMPTS))
                deadline = time.time() + wait_s
                while time.time() < deadline:
                    _check_gui_cancel()
                    time.sleep(min(0.2, max(0.0, deadline - time.time())))
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
                if attempt >= NETWORK_MAX_ATTEMPTS:
                    reason = getattr(exc, "reason", exc)
                    raise NetworkError("网络连接连续 %d 次失败：%s" % (
                        NETWORK_MAX_ATTEMPTS, reason)) from exc
                wait_s = _retry_delay(attempt)
                reason = getattr(exc, "reason", exc)
                print("  [network] %s；%.1fs 后自动重试 %d/%d" % (
                    str(reason)[:100], wait_s, attempt + 1, NETWORK_MAX_ATTEMPTS))
                deadline = time.time() + wait_s
                while time.time() < deadline:
                    _check_gui_cancel()
                    time.sleep(min(0.2, max(0.0, deadline - time.time())))

        raise NetworkError("网络请求失败：%s" % (last_exc or url))

    def get_text(self, url: str, *, referer: str = ROOT + "/") -> str:
        return self.request(
            url, referer=referer,
            accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        ).decode("utf-8", "replace")

    def post_json(self, url: str, data: Dict[str, Any], *,
                  referer: str = ROOT + "/") -> Any:
        raw = self.request(url, method="POST", data=data, referer=referer)
        try:
            return json.loads(raw.decode("utf-8", "replace"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ParseError("服务器返回的不是有效 JSON：%s" % raw[:200].decode("utf-8", "replace")) from exc

    def renew(self, rq: str = "%2Fweb%2Fbook%2Fread") -> bool:
        """Cookie 续期。只有明确成功才持久化（失败不破坏当前凭据）"""
        result = self.post_json(ROOT + "/web/login/renewal", {"rq": rq, "ql": False})
        ok = bool(result.get("succ"))
        if ok:
            self.persist_cookies()
        return ok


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
    return ReaderState(
        book_id=book_id,
        book_title=book_info.get("title") or book_id,
        author=book_info.get("author") or "",
        cover=book_info.get("cover") or "",
        psvts=psvts,
        pclts=reader.get("pclts") or "",
        token=reader.get("token") or "",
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
        print("    ⚠ Reader 页面缺少 psvts，尝试续期 Cookie 后重新打开一次")

    renewed = False
    try:
        renewed = bool(client.renew())
    except Exception as renew_exc:
        print("    ↻ Cookie 续期失败：%s" % str(renew_exc)[:100])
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
# 5. 图片处理（magic bytes 识别 + tar/zip 提取 + 远程图下载 + URL 重写）
# ══════════════════════════════════════════════════════════════════════
def image_extension_and_type(data: bytes) -> Tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if data.startswith(b"<svg") or data.startswith(b"<?xml"):
        return ".svg", "image/svg+xml"
    return "", ""


def _is_note_asset_name(name: str) -> bool:
    """微信读书角标图通常形如 CB_25790440_note.png，统一识别为 note.png。"""
    return "note.png" in posixpath.basename(name or "").lower()


def save_image(images_dir: str, stem: str, data: bytes,
               src_map: Dict[str, str], written: Dict[str, str]) -> Optional[str]:
    """按 magic bytes 补扩展名落盘；所有 *note.png 角标资源统一保存为 note.png。"""
    ext, _mime = image_extension_and_type(data)
    if not ext:
        return None

    original = posixpath.basename(stem) or ("img_%s" % md5_hex(data)[:12])
    original_filename = original if original.lower().endswith(ext) else original + ext
    is_note = _is_note_asset_name(original_filename)

    # 微信读书角标文件常见：CB_25790440_note.png、CB_xxx_note.png。
    # EPUB 正文/转换后的 noteref 固定引用 ../images/note.png，故统一归一化。
    filename = "note.png" if is_note else original_filename
    digest = md5_hex(data)

    if filename in written:
        if is_note:
            # 角标始终保持唯一 canonical 文件名 note.png。即使不同章节携带的
            # 图标内容略有差异，也直接更新 note.png，绝不生成 note_xxxxx.png。
            if written[filename] != digest:
                with open(os.path.join(images_dir, filename), "wb") as fp:
                    fp.write(data)
                written[filename] = digest
        elif written[filename] != digest:
            filename = "%s_%s%s" % (os.path.splitext(filename)[0], digest[:8], ext)
        else:
            href = "images/" + filename
            src_map[original] = "../" + href
            src_map[original_filename] = "../" + href
            src_map[filename] = "../" + href
            return href

    if filename not in written:
        with open(os.path.join(images_dir, filename), "wb") as fp:
            fp.write(data)
        written[filename] = digest

    href = "images/" + filename
    # 同时记录“原始文件名 → note.png”的映射，确保正文里仍写
    # ../Images/CB_25790440_note.png 时也会被正确重写。
    src_map[original] = "../" + href
    src_map[original_filename] = "../" + href
    src_map[filename] = "../" + href
    return href


def download_chapter_assets(client: WeReadClient, chapter: Chapter, referer: str,
                            images_dir: str, src_map: Dict[str, str],
                            written: Dict[str, str]) -> int:
    """下载 chapter.tar（字段名叫 tar，实际可能是 ZIP——按 PK 魔数分辨）"""
    if not chapter.tar:
        return 0
    raw = client.request(chapter.tar, referer=referer)
    count = 0

    def _handle(name: str, data: bytes) -> None:
        nonlocal count
        if len(data) > MAX_TAR_ENTRY_BYTES:
            print("      [assets] 跳过超大 entry %s (%d bytes)" % (name, len(data)))
            return
        if save_image(images_dir, posixpath.basename(name), data, src_map, written):
            count += 1

    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                _handle(info.filename, zf.read(info))
    else:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                f = tf.extractfile(member)
                if f is not None:
                    _handle(member.name, f.read())
    return count


_REMOTE_IMG_RE = re.compile(r'src=(["\'])((?:https?:)?//[^"\']+)\1')


def download_remote_images(client: WeReadClient, xhtml: str, referer: str,
                           images_dir: str, src_map: Dict[str, str],
                           written: Dict[str, str]) -> Tuple[str, int]:
    """扫描 XHTML 里剩余的远程图片，逐个下载（失败保留原 URL，不让整章失败）"""
    count = 0

    def _replace(m: "re.Match[str]") -> str:
        nonlocal count
        quote, url = m.group(1), html.unescape(m.group(2))
        request_url = "https:" + url if url.startswith("//") else url
        stem = posixpath.basename(urllib.parse.urlparse(request_url).path)
        if stem in src_map:                     # tar 里已有
            return "src=%s%s%s" % (quote, src_map[stem], quote)
        try:
            data = client.request(request_url, referer=referer, max_bytes=MAX_IMAGE_BYTES)
            href = save_image(images_dir, stem or None, data, src_map, written)
            if href:
                count += 1
                return "src=%s../%s%s" % (quote, href, quote)
        except Exception as e:
            print("      [img] 下载失败（保留远程 URL）: %s — %s" % (url[:80], str(e)[:80]))
        return m.group(0)

    return _REMOTE_IMG_RE.sub(_replace, xhtml), count


def rewrite_image_sources(xhtml: str, src_map: Dict[str, str]) -> str:
    """把 tar 已落地的图片 URL 重写为 ../images/ 本地路径"""
    if not src_map:
        return xhtml

    def _rep(m: "re.Match[str]") -> str:
        quote = m.group(1)
        src = html.unescape(m.group(2))
        if src.startswith(("http://", "https://")):
            key = posixpath.basename(urllib.parse.urlparse(src).path)
        else:
            key = posixpath.basename(src)
        href = src_map.get(key)
        if not href:
            return m.group(0)
        return "src=%s%s%s" % (quote, href, quote)

    return re.sub(r"src=(['\"])(.*?)\1", _rep, xhtml)


# ── 章节正文完整性检测（v2.5）────────────────────────────────────────────
# 微信读书偶发会返回“MD5 正确、可正常解码，但正文实际只有标题”的短响应。
# 旧版 checkpoint 只校验 uid / length / sha256，因此这种残缺章一旦落盘，
# 后续续传还会一直命中 checkpoint，导致残缺内容被永久保留。
# v2.4 使用 chapterInfos.wordCount + 可见正文字符数做二次语义校验。
_BODY_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.I | re.S)
_BODY_TAG_RE = re.compile(r"<[^>]+>", re.S)
_BODY_IMG_RE = re.compile(r"<img\b", re.I)


def _normalize_visible_text(text: str) -> str:
    """去掉标签/脚本/空白，得到用于完整性判断的可见文本。"""
    text = _BODY_SCRIPT_STYLE_RE.sub(" ", text or "")
    text = _BODY_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    # 去掉普通空白、全角空格、零宽字符；标点保留（wordCount 本身也只是近似值）。
    return re.sub(r"[\s\u3000\u200b\ufeff]+", "", text)


def chapter_body_quality(chapter: Chapter, body: str) -> Tuple[bool, int, int, str]:
    """判断章节正文是否足够完整。

    v2.5 在 v2.4 的长度校验上加入两类结构例外：
    1) 封面页：本来就可能只有极少文字 + 图片；
    2) 父级标题页：目录下一条 level 更深时，当前条目可能合法地只有文章总标题。

    真正的叶子章节若 wordCount 较大、却只剩标题，仍会判为失败并重试。
    """
    expected = max(0, int(chapter.words or 0))
    visible_text = _normalize_visible_text(body)
    visible = len(visible_text)
    img_count = len(_BODY_IMG_RE.findall(body or ""))

    title_text = _normalize_visible_text(chapter.title or "")
    residual = visible_text
    if title_text:
        residual = residual.replace(title_text, "", 1)

    if (chapter.title or "").strip() in ("封面", "封皮", "书封"):
        if img_count >= 1 or visible >= 1:
            return True, visible, expected, "封面页"

    if expected <= 0:
        return True, visible, expected, "目录结构章（wordCount=0）"

    # 父级条目允许是纯标题壳；真正正文通常位于其子节。
    if bool(getattr(chapter, "has_children", False)) and len(residual) <= 48:
        return True, visible, expected, "父级标题页（正文在子节）"

    # 极短且以图片为主的章节允许通过（如扉页、图版页）。
    # v4.16.1：图片计数修复后才真正生效；须放在“只有标题”判断之前，
    # 否则“标题 + 一张图 + 图注”的图版页仍会被误判为残缺。
    if img_count >= 1 and expected <= 180 and visible >= 4:
        return True, visible, expected, "短图文章"

    # 明显只有章节标题（或标题外只剩少量标点/页码）。
    if expected >= 50 and len(residual) <= 18:
        return False, visible, expected, "正文几乎只有章节标题"

    # 对极短章节不再强制至少 48 字；v2.4 的硬下限会把 7 字、20 字一类
    # 合法短页误报。长章仍采用约 12% 的保守完整性底线。
    min_visible = max(8, min(1000, int(expected * 0.12)))

    if visible < min_visible:
        ratio = (visible / expected) if expected else 1.0
        return False, visible, expected, (
            "可见正文过短：%d 字，目录标注 %d 字（%.1f%%，最低需约 %d 字）"
            % (visible, expected, ratio * 100.0, min_visible)
        )

    return True, visible, expected, "正文长度正常"


# ══════════════════════════════════════════════════════════════════════
# 6. 断点续传工作区
#    <outdir>/.resume/
#      ├── text/chapter-001.xhtml          原始章节（图片 URL 已重写）
#      ├── checkpoints/chapter-001.xhtml.meta   uid / length / sha256
#      ├── images/                          全部图片
#      └── style.css                        书籍 CSS（只取一次）
# ══════════════════════════════════════════════════════════════════════
class Workspace:
    def __init__(self, root: str) -> None:
        self.root = root
        self.text_dir = os.path.join(root, "text")
        self.ckpt_dir = os.path.join(root, "checkpoints")
        self.images_dir = os.path.join(root, "images")
        self.css_path = os.path.join(root, "style.css")
        for d in (self.text_dir, self.ckpt_dir, self.images_dir):
            os.makedirs(d, exist_ok=True)
        self.src_map: Dict[str, str] = {}
        self.written: Dict[str, str] = {}
        # 已有图片重建 src_map（供恢复时继续重写 URL）
        for name in os.listdir(self.images_dir):
            stem = os.path.splitext(name)[0]
            self.src_map[stem] = "../images/" + name
            self.src_map[name] = "../images/" + name
            try:
                with open(os.path.join(self.images_dir, name), "rb") as fp:
                    self.written[name] = md5_hex(fp.read())
            except OSError:
                pass

    @staticmethod
    def fname(index: int) -> str:
        return "chapter-%03d.xhtml" % index

    def chapter_path(self, index: int) -> str:
        return os.path.join(self.text_dir, self.fname(index))

    def meta_path(self, index: int) -> str:
        return os.path.join(self.ckpt_dir, self.fname(index) + ".meta")

    def save_chapter(self, index: int, chapter: Chapter, xhtml: str) -> None:
        data = xhtml.encode("utf-8")
        ok, visible, expected, reason = chapter_body_quality(chapter, xhtml)
        if not ok:
            raise ChapterError("拒绝保存疑似残缺章节：%s" % reason)
        with open(self.chapter_path(index), "wb") as fp:
            fp.write(data)
        with open(self.meta_path(index), "w", encoding="utf-8") as fp:
            fp.write("uid=%s\nlength=%d\nsha256=%s\nvisible=%d\nexpected=%d\nextractor=multi-body-v2\n" % (
                chapter.uid, len(data), hashlib.sha256(data).hexdigest(), visible, expected))

    def chapter_valid(self, index: int, chapter: Chapter) -> bool:
        """存在 ≠ 完整：哈希正确之外，还必须通过正文语义完整性校验。

        这会自动淘汰旧版已经缓存的“只有标题”章节，因此升级后无需手工删除
        .resume，也无需为了这个问题强制 --fresh。
        """
        try:
            with open(self.meta_path(index), encoding="utf-8") as fp:
                meta = dict(line.split("=", 1) for line in fp.read().splitlines() if "=" in line)
            with open(self.chapter_path(index), "rb") as fp:
                data = fp.read()
            basic_ok = (
                meta.get("uid") == chapter.uid
                and int(meta.get("length", "-1")) == len(data)
                and meta.get("sha256") == hashlib.sha256(data).hexdigest()
            )
            if not basic_ok:
                return False
            text = data.decode("utf-8", "replace")

            # v2.5 兼容旧 checkpoint：大多数已完成正文无需重下；但若旧缓存本身
            # 很短/近似只有标题，则强制按“多 body 提取器”重新抓取一次，避免
            # v2.3/v2.4 把第一段标题壳永久缓存下来。
            if meta.get("extractor") != "multi-body-v2":
                vis = _normalize_visible_text(text)
                title = _normalize_visible_text(chapter.title or "")
                residual = vis.replace(title, "", 1) if title else vis
                expected = max(0, int(chapter.words or 0))
                suspicious_legacy = (
                    len(residual) <= 48
                    or (expected >= 300 and len(vis) < max(80, int(expected * 0.20)))
                )
                if suspicious_legacy:
                    return False

            ok, _visible, _expected, _reason = chapter_body_quality(chapter, text)
            return ok
        except (OSError, ValueError):
            return False

    def load_css(self) -> str:
        if os.path.isfile(self.css_path):
            with open(self.css_path, encoding="utf-8") as fp:
                return fp.read()
        return ""

    def save_css(self, css: str) -> None:
        with open(self.css_path, "w", encoding="utf-8") as fp:
            fp.write(css)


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

    css = ""
    if want_css:
        try:
            css = sanitize_book_css(decode_content_shards(post("/web/book/chapter/e_2", style=True)))
        except FetchError:
            pass
    return xhtml, css


def extract_body(source: str) -> str:
    """提取并合并解码结果中的全部 <body>。

    v2.5 关键修复：微信读书部分 EPUB 章节会把多个 XHTML 文档串接在同一次
    e_0/e_1/e_3 解码结果里。第一个 <body> 往往只有文章/章节标题，真正正文在
    第二个、第三个甚至更多 <body> 中。旧版只取第一个 body，因此稳定地产生
    “只有标题没有正文”，无论重试多少次结果都一样。
    """
    source = source or ""
    bodies = [m.group(1).strip() for m in re.finditer(
        r"<body\b[^>]*>(.*?)</body\s*>", source, flags=re.I | re.S)]
    bodies = [b for b in bodies if b]
    if bodies:
        return "\n".join(bodies)

    # 容错：极少数响应的最后一个 body 可能没有闭合标签。
    opens = list(re.finditer(r"<body\b[^>]*>", source, flags=re.I | re.S))
    if opens:
        return source[opens[0].end():].strip()

    # 若本来就不是完整 XHTML 包裹，则保留原片段，但去掉常见 XML/DOCTYPE 壳。
    source = re.sub(r"<\?xml[^>]*\?>", "", source, flags=re.I)
    source = re.sub(r"<!DOCTYPE[^>]*>", "", source, flags=re.I | re.S)
    return source.strip()


def body_fragment_count(source: str) -> int:
    """统计解码结果中完整 <body> 的数量，仅用于诊断日志。"""
    return len(re.findall(r"<body\b[^>]*>.*?</body\s*>", source or "", flags=re.I | re.S))


# 微信读书部分章节的 <img> 标签含重复属性（如 data-w="720px" ... data-w="720px"），
# XML 不允许同名属性，会导致整章 not well-formed。逐标签去重（保留首个出现的值）。
_TAG_RE = re.compile(r"<[a-zA-Z][^<>]*>")
_ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*("[^"]*"|\'[^\']*\')')


def dedup_tag_attributes(xhtml: str) -> str:
    def _fix(m: "re.Match[str]") -> str:
        tag = m.group(0)
        seen = set()
        out = []
        last = 0
        for am in _ATTR_RE.finditer(tag):
            out.append(tag[last:am.start()])
            name = am.group(1).lower()
            if name not in seen:
                seen.add(name)
                out.append(am.group(0))
            last = am.end()
        out.append(tag[last:])
        return "".join(out)
    return _TAG_RE.sub(_fix, xhtml)


# 微信读书正文含 HTML 命名实体（如 &nbsp; &mdash;），但 XHTML/XML 只预定义
# 5 个（amp/lt/gt/quot/apos），其余都是 undefined entity 导致整章解析失败。
# 把所有未定义命名实体转成对应 Unicode 字符（数字实体 &#NNN; 本就合法，不动）。
_XML_PREDEFINED = {"amp", "lt", "gt", "quot", "apos"}
_ENTITY_RE = re.compile(r"&([a-zA-Z][a-zA-Z0-9]*);")


def fix_undefined_entities(xhtml: str) -> str:
    def _rep(m: "re.Match[str]") -> str:
        name = m.group(1)
        if name in _XML_PREDEFINED:
            return m.group(0)
        ch = html.unescape("&%s;" % name)
        # html.unescape 认不出就原样保留（理论上不该发生）
        return ch if ch != "&%s;" % name else m.group(0)
    return _ENTITY_RE.sub(_rep, xhtml)


# 微信读书阅读器内置脚注图标（<img class="qqreader-footnote" src="../Images/note.png">）。
# 这是阅读器 UI 资源而非书籍内容，不在章节 tar 包里，直接引用会产生失效链接。
# 替换为内联 data URI 小图标（一个 1x1 透明点 + CSS 上标样式由 class 控制），
# 既消除失效引用，又不增加 EPUB 文件数。
# 用户提供的脚注图标（note_icon.png，48x48 棕色圆形"注"字），base64 内联。
# base64 只含 [A-Za-z0-9+/=]，在 XML 属性值里完全安全（不像 SVG 含 < > '）。
_FOOTNOTE_IMG_RE = re.compile(
    r'<img([^>]*?\bclass="[^"]*qqreader-footnote[^"]*"[^>]*?)\bsrc="[^"]*"((?:(?!/?>)[^>])*)/?>',
    flags=re.I)
_NOTE_ICON_PATH = os.path.join(HERE, "note_icon.png")

# 内置 48×48 PNG 兜底图标。即使发布包/EXE 旁边没有 note_icon.png，
# 只要正文引用 ../images/note.png，打包前也能保证 OEBPS/images/note.png 存在。
_FALLBACK_NOTE_ICON_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAYAAABXAvmHAAAEG0lEQVR4nO2aXWwUVRTHfzu0u11pu91+2S2NiNSwbZWmimlNa8SqNBGLhL4bQ4gPjY2mNhFjGiWCxkaC+gAkfkRriA0q1IdihBZEg8FUEj8KtimbiqmoFZGWpfs94wPZypaZnZm7s7sx+k/mZebcc/7/e+49986dgf+RXdisdjjYeZuiZ7Nx95hlcS1xZIS0FlIVI9w4FdJaEBEjiQRKB3lRv6YUp4u4Goxmw3AGMkneTDxDAjJN3kxcXQFaTmw2Y8nLc5WR6ywwZGsm/gIP0cZNnXuQoyEmDu1ldnpc1UbKsXPP0/043RX88OEr/HLqU0Ok1aA1JzS7MRn5wspbKVnZgKf+ftZu3c9dW3aS5yq/zs5Z7CEnLx9HQQlrNvdx9xN7uaGkUkiAFh+hMjp3fpLhFx5i6vgHyHKMyoZ1tPZ+gqe+NcHuysw5Pn+pA9/RfhRFprymmbXPfkzF6vtEwqpCNS1mJm2Bp5o7H3sZV5WXySPvcGZwl6pd8S0NrNnch9NdAYrC6YM7OTvynmnCi4fSdQJEKo6U68C7vpOJod3EIiFNO0dhKY2Pv457xWoCF39l5MUNxMJBs+ESRAgNocWQIyHODO5KSh4gNHeBE29s4Y/xk4y+3SNEfjFyUvawCOt2DOMsulHXrszbpHr/1LtbmR4dMhwvIQNGho9NklhaWqX5PBYOEg3Nq15GbBQ5pkv6Wp6mM7Cy9VHqNnYz8+MJpo4P8NvpL0D5R/fItoc127a/9g1SroPhbesJXpoxG1oVpgUssTuJBP2U17ZQXtvC7PQ4Ywde5cLE15YQMouFIWS0+kwc2sPh5x5g7KM+Qpcv4qry0tz1JoWV1eljqYI4X6FJHA3N4zv2Pj+fPEjNI0/hyHczd/6stQwNIqUqFAn4+X5gO9ISy4uZYVizDsSiVrgRgmVdZ5MkFFkG9NeCth0jqve/3fc85746YCquJRko8FTT0t2PPd8NgCLHVK84FFlWt1HMvzdZkoGa9i6KV9SzvLmDyc/e4khvm6pdfB043PugZetAyhlw33w7nvpWokE/P3253wpOppCygNoNTwLgO7aPyPxcyoTMYkGAyKFSmbeJ0lWNRIN+fEf7rWWmgzhf4QzYbBJ1m3qA7PU+pCBgeXMHrmWrCF+5hE/gzcoqJAgwOozsS4uoae8Cru6NIoHLaaCmjWt5CpXRuk092PPd+H+fSqg89z4zQNFNdbrttRYyuLrPGupuNMxFSMCfk6Msu6ON7wa2J2wjIgE/Yf9fIi4XEA0HTNkLn0rkucoJzlqzGJmB7qlEHNk6D00GtTlqyV4om9AUYOV3LCtg+mw0WaNMIxkP3SGUbRF68Q3NgWyJMBLX8CTOtAij8YRIpbPEmu0ooTKarmyI+P3vfqnXQqb/lfjX42/49b19sXTcEgAAAABJRU5ErkJggg=="
)


def _load_note_icon() -> bytes:
    """优先读取外部 note_icon.png；不存在时使用程序内置的 PNG 兜底。"""
    try:
        with open(_NOTE_ICON_PATH, "rb") as fp:
            data = fp.read()
        if image_extension_and_type(data)[0] == ".png":
            return data
    except OSError:
        pass
    try:
        return base64.b64decode(_FALLBACK_NOTE_ICON_B64)
    except Exception:
        return b""


def replace_reader_builtin_images(xhtml: str) -> str:
    """把微信读书的脚注 <img> 转成参考书（朱鎔基傳）的双向跳转注释。

    微信读书形态:  <img alt="注释全文" class="qqreader-footnote" src="../Images/note.png"/>
                   （注释内容在 alt 属性里，章末没有注释列表）
    目标形态（多看/参考书风格）:
      正文: <sup><a epub:type="noteref" class="duokan-footnote"
                  href="#note_N" id="noteref_N"><img src="..."/></a></sup>
      章末: <ol class="duokan-footnote-content">
              <li class="duokan-footnote-item" id="note_N">
                <p class="footnote"><a href="#noteref_N">◎</a>注释全文</p></li>
            </ol>
    返回 (转换后 xhtml, 章末注释块 HTML 或 "")。
    """
    notes: List[str] = []

    def _rep(m: "re.Match[str]") -> str:
        attrs = m.group(1) + m.group(2)
        alt_m = re.search(r'alt="([^"]*)"', attrs)
        note_text = html.unescape(alt_m.group(1)).strip() if alt_m else ""
        notes.append(note_text)
        n = len(notes)
        return (
            '<sup><a epub:type="noteref" class="duokan-footnote" '
            'href="#note_%d" id="noteref_%d">'
            '<img alt="" src="../images/note.png"/></a></sup>'
            % (n, n))

    body = _FOOTNOTE_IMG_RE.sub(_rep, xhtml)

    if not notes:
        return body, ""
    items = "\n".join(
        '  <li class="duokan-footnote-item" id="note_%d">'
        '<p class="footnote"><a href="#noteref_%d">◎</a>%s</p></li>'
        % (i, i, html.escape(t))
        for i, t in enumerate(notes, 1))
    return body, '<ol class="duokan-footnote-content">\n%s\n</ol>' % items


# ── 第二种注释形态：数字编号注释 ──
#   正文引用: <a href="#{note_hash}" id="{ref_hash}"><span class="text-sup">[7]</span></a>
#   章末定义: <p class="content"><a href="#{ref_hash}" id="{note_hash}"><span class="">[7]</span></a> 注释全文</p>
#   章末还有 <p class="content"><span class="bold">【注释】</span></p> 标题段。
# 两者通过 32 位 hash 互指（正文 href→章末 id，章末 href→正文 id）。
# 转成与上面一致的 noteref_N ↔ note_N 标准双向结构。
_NUM_NOTEREF_RE = re.compile(
    r'<a href="#([0-9a-f]{32})" id="([0-9a-f]{32})">'
    r'<span class="text-sup">\[(\d+)\]</span></a>')
_NUM_NOTEDEF_RE = re.compile(
    r'<p class="content"><a href="#([0-9a-f]{32})" id="([0-9a-f]{32})">'
    r'<span class="[^"]*">\[(\d+)\]</span></a>\s?(.*?)</p>',
    flags=re.S)
_NUM_NOTEHEAD_RE = re.compile(
    r'<p class="content"><span class="bold">【注释】</span></p>')


def convert_numeric_footnotes(xhtml: str) -> str:
    """把数字编号注释转成标准 noteref_N ↔ note_N。无此形态则原样返回。

    v4.16.1 修正：
    1) N 改为本章内唯一的递增序号（按正文引用出现顺序），不再直接用原注号。
       多个 <body> 合并后各段注号都从 [1] 开始时，旧版会产生重复 id；
       显示的 [7] 等原注号保持不变。若本章已有 qqreader-footnote 转换出的
       note_1…note_k，则从 k+1 起编，互不冲突。
    2) <ol class="duokan-footnote-content"> 只包住连续的注释条目，并保证成对闭合。
       旧版在没有【注释】标题时会只写 </ol> 不写 <ol>，导致整章 XML 不合法；
       有标题时则闭合到全章最后一个 </li>，可能把无关列表也包进去。
    3) 正文引用找不到章末定义时保留原样；章末定义没有正文引用时不生成回链，
       避免产生指向不存在锚点的链接。
    """
    if "text-sup" not in xhtml:
        return xhtml

    # ① 收集章末定义: note_hash → (原注号, 内容)
    defs: Dict[str, Tuple[str, str]] = {}
    for m in _NUM_NOTEDEF_RE.finditer(xhtml):
        _ref_hash, note_hash, num, content = m.groups()
        defs[note_hash] = (num, content.strip())

    if not defs:
        return xhtml

    used = [int(x) for x in re.findall(r'\bid="(?:note|noteref)_(\d+)"', xhtml)]
    next_seq = [max(used) if used else 0]
    seq_of: Dict[str, int] = {}

    def _seq(note_hash: str) -> int:
        if note_hash not in seq_of:
            next_seq[0] += 1
            seq_of[note_hash] = next_seq[0]
        return seq_of[note_hash]

    # ② 替换正文引用（按出现顺序编号）
    referenced = set()

    def _rep_ref(m: "re.Match[str]") -> str:
        note_hash, _ref_hash, num = m.groups()
        if note_hash not in defs:
            return m.group(0)
        n = _seq(note_hash)
        referenced.add(note_hash)
        return (
            '<sup><a epub:type="noteref" class="duokan-footnote" '
            'href="#note_%d" id="noteref_%d">[%s]</a></sup>'
            % (n, n, num))

    body = _NUM_NOTEREF_RE.sub(_rep_ref, xhtml)

    # ③ 替换章末定义；先打临时标记，便于下一步只包住这些条目
    marker = ' data-wr-numnote="1"'

    def _rep_def(m: "re.Match[str]") -> str:
        _ref_hash, note_hash, num, content = m.groups()
        n = _seq(note_hash)
        if note_hash in referenced:
            back = '<a href="#noteref_%d">◎</a>' % n
        else:
            back = "◎"
        return (
            '<li class="duokan-footnote-item"%s id="note_%d">'
            '<p class="footnote">%s[%s] %s</p></li>'
            % (marker, n, back, num, content.strip()))

    body = _NUM_NOTEDEF_RE.sub(_rep_def, body)

    # ④ 每一段连续的注释条目各自包进一个 <ol>，成对闭合
    run_re = re.compile(
        r'(?:<li class="duokan-footnote-item"%s id="note_\d+">.*?</li>\s*)+' % re.escape(marker),
        flags=re.S)

    def _wrap(m: "re.Match[str]") -> str:
        block = m.group(0)
        tail = block[len(block.rstrip()):]
        return ('<ol class="duokan-footnote-content">\n%s\n</ol>%s'
                % (block.rstrip(), tail))

    body = run_re.sub(_wrap, body)
    return body.replace(marker, "")


# ══════════════════════════════════════════════════════════════════════
# 8. EPUB3 组装（mimetype 第一条且 STORED；nav.xhtml + toc.ncx 双目录；多级 TOC）
# ══════════════════════════════════════════════════════════════════════
CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

FALLBACK_CSS = """@charset "utf-8";
body { font-family: "Songti SC", "Source Han Serif CN", "Noto Serif CJK SC", SimSun, serif;
       line-height: 1.75; text-align: justify; }
h1, h2, h3 { font-weight: bold; }
img { max-width: 100%; height: auto; }
"""

# 注释样式（参考朱鎔基傳 EPUB 的多看/duokan 写法）。
# 无论书籍自带 CSS 如何都追加，确保注释图标与章末注释块渲染正确。
COVER_CSS = """
/* 封面：避免原始 HTML 的小尺寸 width/style 把高清封面缩成小图 */
img.wr-epub-cover {
  display: block !important;
  width: 100% !important;
  max-width: 100% !important;
  height: auto !important;
  margin: 0 auto !important;
  padding: 0 !important;
  border: 0 !important;
}
"""

FOOTNOTE_CSS = """
/* 脚注：正文上标小图标 */
a.duokan-footnote img { width: 0.8em; height: 0.8em; border: 0; vertical-align: middle; }
sup { font-size: 0.75em; line-height: 0; }
/* 章末注释块 */
ol.duokan-footnote-content {
  clear: both; text-align: left; padding: 5px !important;
  list-style-position: outside; list-style-type: none;
  color: #999; border: 1px dashed #CCC; box-shadow: 5px 5px 2px #CCC;
}
li.duokan-footnote-item { margin: 0.3em 0; }
p.footnote {
  margin: 0; text-indent: 0; font-size: 0.9em; line-height: 1.5em; color: #000;
}
p.footnote a { text-decoration: none; color: #b06a2c; }
"""


def _xe(value: str) -> str:
    return html.escape(value, quote=True)


def _chapter_href(index: int) -> str:
    return "text/chapter-%03d.xhtml" % index


def _build_toc_tree(chapters: List[Chapter]) -> List[dict]:
    """按 chapter.level 组装层级目录（content.lua build_chapter_tree 同款思路）"""
    root: List[dict] = []
    stack: List[Tuple[int, List[dict]]] = [(0, root)]
    for i, ch in enumerate(chapters, 1):
        node = {"chapter": ch, "index": i, "children": []}
        level = max(1, ch.level)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack[-1][1].append(node)
        stack.append((level, node["children"]))
    return root


def _nav_items(nodes: List[dict], depth: int = 0) -> str:
    out = []
    pad = "  " * (depth + 3)
    for node in nodes:
        ch, href = node["chapter"], _chapter_href(node["index"])
        if node["children"]:
            out.append("%s<li>\n%s  <a href=\"%s\">%s</a>\n%s  <ol>\n%s\n%s  </ol>\n%s</li>" % (
                pad, pad, href, _xe(ch.title), pad,
                _nav_items(node["children"], depth + 1), pad, pad))
        else:
            out.append('%s<li><a href="%s">%s</a></li>' % (pad, href, _xe(ch.title)))
    return "\n".join(out)


def _ncx_points(nodes: List[dict], counter: List[int], depth: int = 1) -> str:
    out = []
    for node in nodes:
        counter[0] += 1
        n = counter[0]
        ch, href = node["chapter"], _chapter_href(node["index"])
        inner = _ncx_points(node["children"], counter, depth + 1) if node["children"] else ""
        out.append(
            '    <navPoint id="navPoint-%d" playOrder="%d">\n'
            "      <navLabel><text>%s</text></navLabel>\n"
            '      <content src="%s"/>\n%s\n    </navPoint>' % (
                n, n, _xe(ch.title), href, inner))
    return "\n".join(out)



# ══════════════════════════════════════════════════════════════════════
# 8A. 跨章节链接重写
# 微信读书原 XHTML 可能保留 ../Text/chapter03_0005.xhtml#B1 这类链接，
# 但本工具打包时统一改名为 text/chapter-014.xhtml。若不重写，脚注/返回链接会失效。
# 这里不依赖旧文件名与新序号的固定算式，而是综合：
#   1) 目标锚点唯一性；
#   2) B1/BT1 等双向链接的互指关系；
#   3) 同一旧文件组（如 chapter13_0001~0005）的稳定序号偏移
# 自动建立“旧文件名 → 新 chapter-NNN.xhtml”映射。
# ══════════════════════════════════════════════════════════════════════
_LOCAL_HREF_RE = re.compile(r'\bhref\s*=\s*(["\'])([^"\']+)\1', flags=re.I)
_ID_ATTR_RE = re.compile(r'\bid\s*=\s*(["\'])([^"\']+)\1', flags=re.I)


def _split_local_xhtml_ref(ref: str) -> Optional[Tuple[str, str]]:
    """返回 (旧文件 basename.lower(), fragment)。非本地 HTML/XHTML 链接返回 None。"""
    raw = html.unescape(ref or "").strip()
    if not raw or raw.startswith("#"):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    path = urllib.parse.unquote(parts.path or "").replace("\\", "/")
    ext = posixpath.splitext(path)[1].lower()
    if ext not in (".xhtml", ".html", ".htm"):
        return None
    return posixpath.basename(path).lower(), urllib.parse.unquote(parts.fragment or "")


def _old_chapter_group(old_name: str) -> Optional[Tuple[str, int]]:
    """chapter13_0005.xhtml -> ('chapter13', 5)，用于同组偏移推断。"""
    m = re.match(r"^(.*?)[_-](\d+)\.(?:xhtml|html|htm)$", old_name or "", flags=re.I)
    if not m:
        return None
    return m.group(1).lower(), int(m.group(2))


def _collect_cross_link_meta(chapters: List[Chapter], workspace) -> Tuple[List[set], List[List[Tuple[str, str]]]]:
    ids_by_chapter: List[set] = []
    refs_by_chapter: List[List[Tuple[str, str]]] = []
    for i, _ch in enumerate(chapters, 1):
        try:
            with open(workspace.chapter_path(i), encoding="utf-8") as fp:
                text = fp.read()
        except OSError:
            text = ""
        ids = {m.group(2) for m in _ID_ATTR_RE.finditer(text)}
        refs: List[Tuple[str, str]] = []
        for m in _LOCAL_HREF_RE.finditer(text):
            parsed = _split_local_xhtml_ref(m.group(2))
            if parsed:
                refs.append(parsed)
        ids_by_chapter.append(ids)
        refs_by_chapter.append(refs)
    return ids_by_chapter, refs_by_chapter


def build_cross_chapter_link_map(chapters: List[Chapter], workspace) -> Tuple[Dict[str, int], int, int]:
    """建立旧章节文件名 → 当前打包序号(1-based) 映射。

    返回 (mapping, observed_old_ref_count, unresolved_old_name_count)。
    """
    ids_by_chapter, refs_by_chapter = _collect_cross_link_meta(chapters, workspace)
    n = len(chapters)
    final_names = {posixpath.basename(_chapter_href(i)).lower() for i in range(1, n + 1)}

    anchor_index: Dict[str, List[int]] = {}
    for i, ids in enumerate(ids_by_chapter, 1):
        for anchor in ids:
            anchor_index.setdefault(anchor, []).append(i)

    observed_old: set = set()
    observed_ref_count = 0
    for refs in refs_by_chapter:
        for old_name, _frag in refs:
            if old_name not in final_names:
                observed_old.add(old_name)
                observed_ref_count += 1

    mapping: Dict[str, int] = {}
    conflicts: set = set()

    def set_map(old_name: str, target_i: int) -> bool:
        if old_name in final_names or not (1 <= target_i <= n):
            return False
        prev = mapping.get(old_name)
        if prev is None:
            mapping[old_name] = target_i
            return True
        if prev != target_i:
            conflicts.add(old_name)
            mapping.pop(old_name, None)
        return False

    # ① 锚点在整本书中唯一：可直接确定目标章节。
    for src_i, refs in enumerate(refs_by_chapter, 1):
        for old_name, frag in refs:
            if old_name in final_names or not frag:
                continue
            candidates = anchor_index.get(frag, [])
            if len(candidates) == 1:
                set_map(old_name, candidates[0])

    # ② 双向链接：正文 BT1 -> 注释 B1，同时注释 B1 -> 正文 BT1。
    # B1/BT1 往往在整本书重复，因此再用旧文件组（chapter03 / chapter13）消歧。
    changed = True
    while changed:
        changed = False
        for src_i, refs in enumerate(refs_by_chapter, 1):
            src_ids = ids_by_chapter[src_i - 1]
            for old_name, frag in refs:
                if old_name in final_names or old_name in mapping or old_name in conflicts or not frag:
                    continue
                group_info = _old_chapter_group(old_name)
                group = group_info[0] if group_info else None
                candidates = anchor_index.get(frag, [])
                good: List[Tuple[int, str]] = []
                for cand_i in candidates:
                    if cand_i == src_i:
                        continue
                    for back_old, back_frag in refs_by_chapter[cand_i - 1]:
                        if not back_frag or back_frag not in src_ids:
                            continue
                        back_group_info = _old_chapter_group(back_old)
                        back_group = back_group_info[0] if back_group_info else None
                        if group and back_group == group:
                            good.append((cand_i, back_old))
                            break
                cand_set = {x[0] for x in good}
                if len(cand_set) == 1:
                    target_i = next(iter(cand_set))
                    if set_map(old_name, target_i):
                        changed = True
                    # 同时反推目标章节中“返回正文”的旧文件名就是当前 src_i。
                    for cand_i, back_old in good:
                        if cand_i == target_i and set_map(back_old, src_i):
                            changed = True

    # ③ 同组稳定偏移兜底：若同一组已有至少两条可靠映射，且偏移一致，
    # 则可推断该组其他被引用旧文件名。例如 chapter13_0001 -> 60、0002 -> 61，
    # 可知该组 offset=59，因此 chapter13_0005 -> 64。
    group_offsets: Dict[str, List[int]] = {}
    for old_name, target_i in list(mapping.items()):
        gi = _old_chapter_group(old_name)
        if gi:
            group, old_no = gi
            group_offsets.setdefault(group, []).append(target_i - old_no)
    stable_offsets = {
        group: vals[0]
        for group, vals in group_offsets.items()
        if len(vals) >= 2 and len(set(vals)) == 1
    }
    for old_name in sorted(observed_old):
        if old_name in mapping or old_name in conflicts:
            continue
        gi = _old_chapter_group(old_name)
        if not gi:
            continue
        group, old_no = gi
        if group in stable_offsets:
            set_map(old_name, old_no + stable_offsets[group])

    unresolved = len([x for x in observed_old if x not in mapping])
    return mapping, observed_ref_count, unresolved


def rewrite_cross_chapter_hrefs(text: str, mapping: Dict[str, int], current_i: int) -> Tuple[str, int]:
    """把 ../Text/chapterXX_XXXX.xhtml#锚点 改成当前 EPUB 中的 chapter-NNN.xhtml#锚点。"""
    fixed = 0

    def _rep(m: "re.Match[str]") -> str:
        nonlocal fixed
        quote, raw_ref = m.group(1), m.group(2)
        parsed = _split_local_xhtml_ref(raw_ref)
        if not parsed:
            return m.group(0)
        old_name, _frag_decoded = parsed
        target_i = mapping.get(old_name)
        if not target_i:
            return m.group(0)
        try:
            parts = urllib.parse.urlsplit(html.unescape(raw_ref))
        except ValueError:
            return m.group(0)
        target_name = posixpath.basename(_chapter_href(target_i))
        # 同一文件时优先缩成 #anchor；跨文件则只保留同目录 basename。
        if target_i == current_i and parts.fragment and not parts.query:
            new_ref = "#" + parts.fragment
        else:
            new_ref = urllib.parse.urlunsplit(("", "", target_name, parts.query, parts.fragment))
        new_ref = new_ref.replace("&", "&amp;")
        if new_ref == raw_ref:
            return m.group(0)
        fixed += 1
        return "href=%s%s%s" % (quote, new_ref, quote)

    return _LOCAL_HREF_RE.sub(_rep, text), fixed

def stable_book_uuid(book_id: str) -> str:
    """同一微信读书 bookId 永远得到相同 EPUB identifier。"""
    value = uuid.uuid5(uuid.NAMESPACE_URL, "https://weread.qq.com/book/" + str(book_id))
    return "urn:uuid:" + str(value)


def _epub_matches_book(path: str, book_id: str) -> bool:
    """判断已有 EPUB 是否就是同一本微信读书，供同名冲突处理。"""
    if not os.path.isfile(path):
        return False
    expected_uuid = stable_book_uuid(book_id)
    expected_source = reader_url_for(book_id)
    try:
        with zipfile.ZipFile(path) as z:
            if "OEBPS/content.opf" not in z.namelist():
                return False
            opf = z.read("OEBPS/content.opf").decode("utf-8", "ignore")
        return expected_uuid in opf or expected_source in opf
    except (OSError, zipfile.BadZipFile, KeyError):
        return False


def choose_epub_output_path(outdir: str, title: str, book_id: str) -> Tuple[str, bool]:
    """同名书不覆盖：同一本可更新原文件，不同 bookId 自动追加 [bookId]。"""
    safe_title = re.sub(r'[\\/:*?"<>|]', "_", str(title or "")).strip().rstrip(". ")[:80] or str(book_id)
    base = os.path.join(outdir, safe_title + ".epub")
    if not os.path.exists(base) or _epub_matches_book(base, book_id):
        return base, False

    candidate = os.path.join(outdir, "%s [%s].epub" % (safe_title, book_id))
    if not os.path.exists(candidate) or _epub_matches_book(candidate, book_id):
        return candidate, True

    n = 2
    while True:
        candidate = os.path.join(outdir, "%s [%s]-%d.epub" % (safe_title, book_id, n))
        if not os.path.exists(candidate) or _epub_matches_book(candidate, book_id):
            return candidate, True
        n += 1


def build_epub(out_path: str, title: str, author: str, book_id: str, book_url: str,
               chapters: List[Chapter], workspace: Workspace,
               css: str, cover_data: Optional[bytes]) -> Tuple[str, List[str]]:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    book_uuid = stable_book_uuid(book_id)
    tree = _build_toc_tree(chapters)

    manifest: List[str] = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="toc" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="style" href="styles/style.css" media-type="text/css"/>',
    ]
    spine: List[str] = []

    # 在真正写 ZIP 前先解析整本书的旧章节互链，建立旧文件名 → 新序号映射。
    cross_link_map, old_ref_count, unresolved_old_names = build_cross_chapter_link_map(
        chapters, workspace)
    if cross_link_map:
        print("  [link] 已建立跨章节映射: %d 个旧文件名（检测到 %d 处旧式链接）" %
              (len(cross_link_map), old_ref_count))
    if unresolved_old_names:
        print("  [link] 尚有 %d 个旧章节文件名无法安全映射，将在 EPUB 校验中继续报告" %
              unresolved_old_names)
    fixed_cross_links = 0
    fixed_cover_refs = 0

    tmp = out_path + ".tmp"
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                   compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", CONTAINER_XML,
                   compress_type=zipfile.ZIP_DEFLATED)
        final_css = (css or FALLBACK_CSS) + COVER_CSS + FOOTNOTE_CSS
        z.writestr("OEBPS/styles/style.css", final_css.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

        # v3.6：最终封面使用保留文件名，并在写图片前先选一个工作区中不存在的路径，
        # 从根源避免 ZIP 里出现两个 OEBPS/images/cover.jpg 同名 entry。
        cover_href = ""
        cover_mime = ""
        if cover_data:
            cover_ext, cover_mime = image_extension_and_type(cover_data)
            if not cover_ext:
                cover_ext, cover_mime = ".jpg", "image/jpeg"
            stem = "wr-cover-final"
            cover_href = stem + cover_ext
            suffix = 2
            while os.path.exists(os.path.join(workspace.images_dir, cover_href)):
                cover_href = "%s_%d%s" % (stem, suffix, cover_ext)
                suffix += 1

        # 图片（已压缩格式直接 STORED，避免无意义 Deflate）
        img_count = 0
        for name in sorted(os.listdir(workspace.images_dir)):
            ext = os.path.splitext(name)[1].lower().lstrip(".")
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                    "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"}.get(ext)
            if not mime:
                continue
            compress = zipfile.ZIP_STORED if ext in ("jpg", "jpeg", "png", "webp") \
                else zipfile.ZIP_DEFLATED
            z.write(os.path.join(workspace.images_dir, name), "OEBPS/images/" + name,
                    compress_type=compress)
            manifest.append('<item id="img_%04d" href="images/%s" media-type="%s"/>' % (
                img_count, _xe(name), mime))
            img_count += 1

        # 最终封面单独写入一个唯一保留路径。
        if cover_data and cover_href:
            z.writestr(zipfile.ZipInfo("OEBPS/images/" + cover_href), cover_data,
                       compress_type=zipfile.ZIP_STORED)
            manifest.append(
                '<item id="cover-image" href="images/%s" media-type="%s" '
                'properties="cover-image"/>' % (cover_href, cover_mime))

        # 章节（两遍扫描：前面只取链接/锚点元数据，这里再流式写入）
        for i, ch in enumerate(chapters, 1):
            href = _chapter_href(i)
            with open(workspace.chapter_path(i), "rb") as fp:
                body_text = fp.read().decode("utf-8", "replace")

            # 修复微信读书原文件名在章节重命名后失效的问题。
            body_text, fixed_here = rewrite_cross_chapter_hrefs(
                body_text, cross_link_map, i)
            fixed_cross_links += fixed_here

            # 封面占位图修复：大小写不敏感，并兼容封面章里任意首图占位。
            if cover_href:
                body_text, cover_fixed_here = _rewrite_cover_page_image(
                    body_text, cover_href, ch.title)
                fixed_cover_refs += cover_fixed_here
            body = body_text.encode("utf-8")
            doc = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<!DOCTYPE html>\n'
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops" lang="zh-CN" xml:lang="zh-CN">\n'
                "<head>\n  <meta charset=\"utf-8\"/>\n  <title>%s</title>\n"
                '  <link rel="stylesheet" type="text/css" href="../styles/style.css"/>\n'
                "</head>\n<body>\n" % _xe(ch.title)
            ).encode("utf-8") + body + b"\n</body>\n</html>\n"
            z.writestr(zipfile.ZipInfo("OEBPS/" + href), doc,
                       compress_type=zipfile.ZIP_DEFLATED)
            cid = "chapter_%03d" % i
            manifest.append('<item id="%s" href="%s" media-type="application/xhtml+xml"/>' % (cid, href))
            spine.append('<itemref idref="%s"/>' % cid)

        nav = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops" lang="zh-CN" xml:lang="zh-CN">\n'
            '<head><meta charset="utf-8"/><title>目录</title>'
            '<link rel="stylesheet" type="text/css" href="styles/style.css"/></head>\n'
            '<body>\n<nav epub:type="toc" id="toc">\n  <h2>目录</h2>\n  <ol>\n'
            + _nav_items(tree) +
            '\n  </ol>\n</nav>\n</body>\n</html>\n'
        )
        z.writestr("OEBPS/nav.xhtml", nav.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

        ncx = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
            "  <head>\n"
            '    <meta name="dtb:uid" content="%s"/>\n'
            '    <meta name="dtb:depth" content="1"/>\n'
            '    <meta name="dtb:totalPageCount" content="0"/>\n'
            '    <meta name="dtb:maxPageNumber" content="0"/>\n'
            "  </head>\n"
            "  <docTitle><text>%s</text></docTitle>\n"
            "  <navMap>\n%s\n  </navMap>\n</ncx>\n"
        ) % (_xe(book_uuid), _xe(title), _ncx_points(tree, [0]))
        z.writestr("OEBPS/toc.ncx", ncx.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

        opf = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
            'unique-identifier="bookid" xml:lang="zh-CN">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            '    <dc:identifier id="bookid">%s</dc:identifier>\n'
            "    <dc:title>%s</dc:title>\n"
            "    <dc:creator>%s</dc:creator>\n"
            "    <dc:language>zh-CN</dc:language>\n"
            "    <dc:source>%s</dc:source>\n"
            "%s"
            '    <meta property="dcterms:modified">%s</meta>\n'
            "  </metadata>\n  <manifest>\n    %s\n  </manifest>\n"
            '  <spine toc="toc">\n    %s\n  </spine>\n</package>\n'
        ) % (
            _xe(book_uuid), _xe(title), _xe(author), _xe(book_url),
            ('    <meta name="cover" content="cover-image"/>\n' if cover_href else ''),
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "\n    ".join(manifest), "\n    ".join(spine),
        )
        z.writestr("OEBPS/content.opf", opf.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

    if fixed_cross_links:
        print("  [link] 已修复跨章节链接: %d 处" % fixed_cross_links)
    if cover_href:
        if fixed_cover_refs:
            print("  [cover] 已修复封面页图片引用: %d 处 -> images/%s"
                  % (fixed_cover_refs, cover_href))
        else:
            print("  [cover] 已写入 OPF cover-image: images/%s" % cover_href)

    os.replace(tmp, out_path)
    return out_path, validate_epub(out_path)


def validate_epub(path: str) -> List[str]:
    """基础 EPUB 校验 + 本地链接/锚点校验。

    与旧版不同：文件存在性检查会先去掉 #fragment；若目标是 XHTML，
    还会进一步确认 fragment 对应的 id/name 锚点确实存在。
    """
    problems: List[str] = []
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        seen_names: Dict[str, int] = {}
        for info in infos:
            seen_names[info.filename] = seen_names.get(info.filename, 0) + 1
        duplicate_names = [name for name, count in seen_names.items() if count > 1]
        if duplicate_names:
            problems.append("ZIP 存在重复条目: %s" % ", ".join(duplicate_names[:8]))
        if not infos or infos[0].filename != "mimetype":
            problems.append("mimetype 不是第一个条目")
        elif infos[0].compress_type != zipfile.ZIP_STORED:
            problems.append("mimetype 未使用 STORED 存储")
        if z.read("mimetype") != b"application/epub+zip":
            problems.append("mimetype 内容不正确")

        names = {i.filename for i in infos}
        for req in ("META-INF/container.xml", "OEBPS/content.opf", "OEBPS/nav.xhtml"):
            if req not in names:
                problems.append("缺少 %s" % req)

        # 封面专项校验：cover-image 必须真实存在，且不允许残留 frontcover 占位引用。
        opf_text = z.read("OEBPS/content.opf").decode("utf-8", "ignore") \
            if "OEBPS/content.opf" in names else ""
        cover_item = re.search(
            r'<item\b[^>]*\bid=["\']cover-image["\'][^>]*\bhref=["\']([^"\']+)["\'][^>]*/?>',
            opf_text, flags=re.I)
        if cover_item:
            cover_target = posixpath.normpath("OEBPS/" + cover_item.group(1))
            if cover_target not in names:
                problems.append("OPF cover-image 指向不存在的文件: %s" % cover_target)

        import xml.etree.ElementTree as ET
        xhtml_text: Dict[str, str] = {}
        anchors: Dict[str, set] = {}

        for n in infos:
            if not n.filename.endswith(".xhtml"):
                continue
            raw = z.read(n.filename)
            try:
                root = ET.fromstring(raw)
            except Exception as e:
                problems.append("%s 不是合法 XML: %s" % (n.filename, str(e)[:80]))
                continue
            txt = raw.decode("utf-8", "ignore")
            xhtml_text[n.filename] = txt
            if re.search(r'\bsrc\s*=\s*["\'][^"\']*frontcover[^"\']*["\']', txt, flags=re.I):
                problems.append("%s 仍引用未重写的 frontcover 封面占位图" % n.filename)
            aset = set()
            for elem in root.iter():
                for key in ("id", "name", "{http://www.w3.org/XML/1998/namespace}id"):
                    val = elem.attrib.get(key)
                    if val:
                        aset.add(val)
            anchors[n.filename] = aset

        for filename, txt in xhtml_text.items():
            base = posixpath.dirname(filename)
            for _attr, ref in re.findall(r'\b(src|href)\s*=\s*["\']([^"\']+)["\']', txt, flags=re.I):
                raw_ref = html.unescape(ref)
                try:
                    parts = urllib.parse.urlsplit(raw_ref)
                except ValueError:
                    problems.append("%s 含无法解析的链接 %s" % (filename, ref))
                    continue

                # 任何带 scheme / //host 的资源都由网络或 data URI 负责，不做 ZIP 内校验。
                if parts.scheme or parts.netloc:
                    continue

                frag = urllib.parse.unquote(parts.fragment or "")
                path_part = urllib.parse.unquote(parts.path or "").replace("\\", "/")
                if path_part:
                    target = posixpath.normpath(posixpath.join(base, path_part))
                else:
                    target = filename

                if target not in names:
                    problems.append("%s 引用了不存在的 %s（→ %s）" % (filename, ref, target))
                    continue

                # 对本地 XHTML 的 #fragment 再做锚点存在性检查。
                if frag and target.endswith(".xhtml") and target in anchors:
                    if frag not in anchors[target]:
                        problems.append("%s 链接锚点不存在: %s（→ %s#%s）" %
                                        (filename, ref, target, frag))
    return problems


# ══════════════════════════════════════════════════════════════════════
# 9. 书籍标识解析（与 v1 一致：支持数字 ID / reader URL / bookDetail URL）
# ══════════════════════════════════════════════════════════════════════
_RE_READER = re.compile(r"/web/reader/([0-9a-zA-Z]+)")
_RE_DETAIL = re.compile(r"/web/bookDetail/([0-9a-zA-Z]+)")
_RE_BOOKID = re.compile(r"[?&]bookId=(\d+)")


def unwr_hash(encoded: str) -> str:
    """从编码 ID 反解十进制 bookId（穷举切分 + wr_hash 验证，与 v1 同算法）"""
    import itertools
    enc = (encoded or "").strip()
    if len(enc) < 12 or not re.fullmatch(r"[0-9a-fg]+", enc):
        return ""

    def _parse(parts: str) -> Optional[List[int]]:
        chunks: List[int] = []
        i = 0
        while i < len(parts):
            if parts[i] == "g":
                i += 1
                if i >= len(parts) or not chunks:
                    return None
                continue
            if i + 2 > len(parts):
                return None
            try:
                n = int(parts[i:i + 2], 16)
            except ValueError:
                return None
            if n <= 0 or i + 2 + n > len(parts):
                return None
            try:
                chunks.append(int(parts[i + 2:i + 2 + n], 16))
            except ValueError:
                return None
            i += 2 + n
        return chunks or None

    def _variants(chunks: List[int]) -> Iterable[str]:
        opts: List[List[str]] = []
        for c in chunks:
            base = str(c)
            cand = [base] + [base.zfill(k) for k in range(len(base) + 1, 10)]
            opts.append(cand)
        yield "".join(str(c) for c in chunks)
        yield "".join(str(c).zfill(9) for c in chunks)
        if len(opts) > 1:
            for combo in itertools.product(*opts):
                yield "".join(combo)

    for total in range(20, len(enc) - 3 + 1):
        body = enc[7:total]
        if not body or len(body) > 40:
            continue
        for cut in range(len(body), 0, -1):
            chunks = _parse(body[:cut])
            if not chunks or len(chunks) > 6:
                continue
            for cand in _variants(chunks):
                if cand and weread_e(cand) == enc:
                    return cand
    return ""


def parse_book_ref(ref: str) -> str:
    if not ref:
        return ""
    s = ref.strip().strip("\"'").split("#")[0]
    m = _RE_BOOKID.search(s)
    if m:
        return m.group(1)
    for rx in (_RE_READER, _RE_DETAIL):
        m = rx.search(s)
        if m:
            v = m.group(1).split("k", 1)[0]
            num = unwr_hash(v)
            return num or v
    if re.fullmatch(r"\d+", s):
        return s
    if re.fullmatch(r"[0-9a-zA-Z]{5,}", s):
        return unwr_hash(s) or s
    return ""


def weread_book_detail_url(book_id: str, preferred_url: str = "") -> str:
    """返回可在浏览器打开的微信读书书目详情页。

    微信读书 Web 的 bookDetail 路由需要 encodeId，不能直接使用数字 bookId。
    对正常数字 bookId 始终现场生成 /web/bookDetail/<encodeId>；只有无法得到
    数字 bookId 时才尝试复用已有的 Reader/bookDetail URL。
    """
    bid = str(book_id or "").strip()
    if bid.isdigit():
        return ROOT + "/web/bookDetail/" + weread_e(bid)

    raw = html.unescape(str(preferred_url or "").strip())
    if not raw:
        return ""
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = ROOT + raw

    # 若只有 encodeId Reader 链接，转换成同一 encodeId 的书目详情页。
    m = _RE_DETAIL.search(raw)
    if m and m.group(1):
        return ROOT + "/web/bookDetail/" + m.group(1)
    m = _RE_READER.search(raw)
    if m and m.group(1):
        return ROOT + "/web/bookDetail/" + m.group(1).split("k", 1)[0]
    return raw


# ══════════════════════════════════════════════════════════════════════
# 10. 主流程
# ══════════════════════════════════════════════════════════════════════
def normalize_cover_url(url: str) -> str:
    """规范 Reader 封面 URL，并尽量升级到 t9 高清版本。"""
    if not url:
        return ""
    url = html.unescape(str(url).strip())
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = ROOT + url
    return re.sub(r"/t\d+_", "/t9_", url)


def _cover_url_variants(raw_url: str) -> List[str]:
    """返回封面候选 URL：优先高清 t9，其次原始 URL，自动去重。"""
    if not raw_url:
        return []
    raw = html.unescape(str(raw_url).strip())
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = ROOT + raw
    upgraded = normalize_cover_url(raw)
    out: List[str] = []
    for u in (upgraded, raw):
        if u and u not in out:
            out.append(u)
    return out


def _valid_image_bytes(data: bytes) -> bool:
    """只接受真实可识别的图片，避免把 HTML/错误页误写成 cover。"""
    if not data or len(data) < 64:
        return False
    return bool(image_extension_and_type(data)[0])


def _read_local_image(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as fp:
            data = fp.read()
        return data if _valid_image_bytes(data) else None
    except OSError:
        return None


def _image_dimensions(data: bytes) -> Tuple[int, int]:
    """尽量无第三方依赖读取常见图片尺寸；失败返回 (0, 0)。"""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:3] in (b"GIF",) and len(data) >= 10:
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
        if data.startswith(b"\xff\xd8"):
            i = 2
            sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                   0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                while i < len(data) and data[i] == 0xFF:
                    i += 1
                if i >= len(data):
                    break
                marker = data[i]
                i += 1
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    continue
                if i + 2 > len(data):
                    break
                seg_len = int.from_bytes(data[i:i + 2], "big")
                if seg_len < 2 or i + seg_len > len(data):
                    break
                if marker in sof and seg_len >= 7:
                    h = int.from_bytes(data[i + 3:i + 5], "big")
                    w = int.from_bytes(data[i + 5:i + 7], "big")
                    return w, h
                i += seg_len
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
            kind = data[12:16]
            if kind == b"VP8X":
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
    except Exception:
        pass
    return 0, 0


def _cover_filename_rank(name: str) -> int:
    """文件名语义分：仅作为综合评分的一部分，不再单独决定封面。"""
    low = posixpath.basename(name or "").lower()
    if "device_phone_frontcover" in low:
        return 140
    if "phone_frontcover" in low:
        return 130
    if "device_pad_frontcover" in low or "tablet_frontcover" in low:
        return 120
    if "frontcover" in low:
        return 110
    if re.search(r'(?:^|[_\-.])cover(?:[_\-.]|$)', low):
        return 80
    return 0


def _is_explicit_cover_chapter(title: str) -> bool:
    """判断章节标题是否明确表示封面。"""
    t = re.sub(r"\s+", "", str(title or "")).strip().lower()
    return t in ("封面", "封皮", "书封", "封面页", "cover", "frontcover", "front-cover")


def _cover_ratio_points(w: int, h: int) -> int:
    """按常见电子书竖版封面比例评分；横图和极端比例明显降分。"""
    if w <= 0 or h <= 0:
        return -180
    ratio = w / float(h)
    if ratio >= 1.0:
        return -220

    # 典型书封常见在 5:8、2:3、3:4 一带，取最近者。
    targets = (5.0 / 8.0, 2.0 / 3.0, 3.0 / 4.0)
    diff = min(abs(ratio - x) for x in targets)

    if 0.60 <= ratio <= 0.78:
        base = 180
    elif 0.52 <= ratio <= 0.85:
        base = 115
    elif 0.45 <= ratio <= 0.95:
        base = 55
    else:
        base = -100

    if diff <= 0.025:
        base += 70
    elif diff <= 0.055:
        base += 45
    elif diff <= 0.10:
        base += 20
    return base


def _cover_resolution_points(w: int, h: int, byte_len: int) -> int:
    """综合像素面积、最短边与文件体积，抑制 70x101 之类缩略封面。"""
    if w <= 0 or h <= 0:
        return -300
    area = w * h
    if area >= 3000000:
        pts = 360
    elif area >= 1600000:
        pts = 325
    elif area >= 1000000:
        pts = 290
    elif area >= 600000:
        pts = 250
    elif area >= 300000:
        pts = 210
    elif area >= 150000:
        pts = 165
    elif area >= 80000:
        pts = 115
    elif area >= 40000:
        pts = 65
    else:
        pts = 20

    if byte_len >= 700000:
        pts += 60
    elif byte_len >= 300000:
        pts += 50
    elif byte_len >= 150000:
        pts += 38
    elif byte_len >= 70000:
        pts += 25
    elif byte_len >= 25000:
        pts += 10

    # 对肉眼明显属于缩略图的尺寸施加硬惩罚。
    if area < 20000 or min(w, h) < 90:
        pts -= 700
    elif area < 60000 or min(w, h) < 160:
        pts -= 320
    elif w < 280 or h < 380:
        pts -= 120
    return pts


def _first_chapter_image_candidates(ws: Workspace, first_title: str) -> List[Tuple[str, str, int]]:
    """按原 XHTML 顺序返回首章本地图。

    明确为“封面”章节时，首图 index=0 会获得最高语义权重；
    若首章并非封面章，则只保留文件名明确含 cover/frontcover 的候选。
    """
    out: List[Tuple[str, str, int]] = []
    path = ws.chapter_path(1)
    if not os.path.isfile(path):
        return out
    try:
        with open(path, encoding="utf-8") as fp:
            body = fp.read()
    except OSError:
        return out

    srcs = [html.unescape(m.group(2)) for m in re.finditer(
        r'<img\b[^>]*?\bsrc\s*=\s*(["\'])(.*?)\1', body, flags=re.I | re.S)]
    explicit = _is_explicit_cover_chapter(first_title)
    seen = set()
    local_index = 0

    for src in srcs:
        name = posixpath.basename(urllib.parse.urlparse(src).path)
        if not name or name.lower() == "note.png":
            continue
        p = os.path.join(ws.images_dir, name)
        if not os.path.isfile(p) or p in seen:
            continue
        data = _read_local_image(p)
        if not data:
            continue

        low = name.lower()
        named = bool("frontcover" in low or re.search(r'(?:^|[_\-.])cover(?:[_\-.]|$)', low))
        if not explicit and not named:
            continue

        if explicit and local_index == 0:
            label = "封面章节首图"
        elif explicit:
            label = "封面章节第%d张图" % (local_index + 1)
        else:
            label = "首章中的 frontcover/cover 图片"
        out.append((p, label, local_index))
        seen.add(p)
        local_index += 1
    return out


def _best_local_cover(ws: Workspace, first_title: str) -> Optional[Tuple[str, bytes, str]]:
    """v2.2：封面章节首图优先 + 分辨率/比例/命名综合评分。

    规则：
    1) 明确“封面”章节的首张有效本地图获得最高语义加分；
    2) 但若首图只是超小缩略图，会被尺寸硬惩罚压下去；
    3) 其余候选综合比较像素面积、文件体积、竖版书封比例和命名特征；
    4) 不再用“最大正文插图”猜封面。
    """
    # path -> (总分, 语义分, 分辨率分, 比例分, 命名分, 面积, 字节数, label, w, h)
    candidates: Dict[str, Tuple[int, int, int, int, int, int, int, str, int, int]] = {}

    def add(path: str, label: str, semantic: int = 0) -> None:
        name = os.path.basename(path)
        if name.lower() == "note.png":
            return
        data = _read_local_image(path)
        if not data:
            return
        w, h = _image_dimensions(data)
        name_pts = _cover_filename_rank(name)
        res_pts = _cover_resolution_points(w, h, len(data))
        ratio_pts = _cover_ratio_points(w, h)

        # 首图强优先，但只有达到基本清晰度时才给满额语义分。
        if semantic >= 600 and (w < 280 or h < 380 or w * h < 100000):
            semantic = 260

        total = semantic + name_pts + res_pts + ratio_pts
        score = (total, semantic, res_pts, ratio_pts, name_pts,
                 w * h, len(data), label, w, h)
        prev = candidates.get(path)
        if prev is None or score[:7] > prev[:7]:
            candidates[path] = score

    explicit = _is_explicit_cover_chapter(first_title)

    # A. 封面章节：严格按 XHTML 顺序读取，首图最高语义权重。
    for path, label, idx in _first_chapter_image_candidates(ws, first_title):
        if explicit:
            semantic = 620 if idx == 0 else max(360 - idx * 20, 260)
        else:
            semantic = 180
        add(path, label, semantic=semantic)

    # B. 全工作区明确命名的封面资源，作为高可信候选参与综合评分。
    try:
        for name in os.listdir(ws.images_dir):
            name_pts = _cover_filename_rank(name)
            if not name_pts:
                continue
            path = os.path.join(ws.images_dir, name)
            low = name.lower()
            if "device_phone_frontcover" in low:
                label = "微信读书 device_phone_frontcover"
                semantic = 260
            elif "phone_frontcover" in low:
                label = "微信读书 phone_frontcover"
                semantic = 230
            elif "frontcover" in low:
                label = "微信读书 frontcover"
                semantic = 200
            else:
                label = "明确命名的 cover 图片"
                semantic = 120
            add(path, label, semantic=semantic)
    except OSError:
        pass

    if not candidates:
        return None

    path, meta = max(candidates.items(), key=lambda kv: kv[1][:7])
    data = _read_local_image(path)
    if not data:
        return None
    total, semantic, res_pts, ratio_pts, name_pts, area, byte_len, label, w, h = meta
    ratio = (w / float(h)) if h else 0.0
    detail = ("%s；综合分=%d（语义%d/分辨率%d/比例%d/命名%d），"
              "%dx%d，宽高比=%.3f，%.1f KiB" %
              (label, total, semantic, res_pts, ratio_pts, name_pts,
               w, h, ratio, byte_len / 1024.0))
    return path, data, detail


def select_cover_data(client: WeReadClient, ws: Workspace, chapters: List[Chapter],
                      cover_url_raw: str, referer: str) -> Tuple[Optional[bytes], str, str]:
    """选择最终 EPUB 封面。

    v2.2 规则：封面章节首图优先，并综合分辨率、宽高比和封面命名特征；
    只有没有真实 frontcover 时，才退回 Reader/chapterInfos 的详情页封面 URL。
    这样可避免缩略图被误当作 EPUB 主封面。
    """
    first_title = chapters[0].title if chapters else ""
    local = _best_local_cover(ws, first_title)
    if local:
        path, data, label = local
        return data, os.path.basename(path), label

    for candidate_url in _cover_url_variants(cover_url_raw):
        try:
            data = client.request(candidate_url, referer=referer, max_bytes=MAX_IMAGE_BYTES)
            if not _valid_image_bytes(data):
                print("  [cover] 官方封面响应不是有效图片，跳过: %s" % candidate_url[:100])
                continue
            return data, candidate_url, "Reader/chapterInfos 官方封面（无原始 frontcover 时回退）"
        except Exception as e:
            print("  [cover] 官方封面下载失败，尝试下一候选: %s" % str(e)[:100])
    return None, "", ""


def _named_cover_candidates(ws: Workspace) -> List[Tuple[str, str]]:
    """最后回退只接受文件名明确像封面的图片，绝不再选最大正文插图。"""
    out: List[Tuple[str, str]] = []
    try:
        names = os.listdir(ws.images_dir)
    except OSError:
        return out
    for name in names:
        low = name.lower()
        if name.lower() == "note.png":
            continue
        if "frontcover" not in low and not re.search(r'(?:^|[_\-.])cover(?:[_\-.]|$)', low):
            continue
        p = os.path.join(ws.images_dir, name)
        if _read_local_image(p):
            out.append((p, "工作区中明确命名的封面图片"))
    return out


def _rewrite_cover_page_image(body_text: str, cover_href: str, chapter_title: str) -> Tuple[str, int]:
    """把封面页图片改成最终 cover.*，并强制使用可用页面宽度，避免原始小尺寸样式残留。"""
    if not cover_href:
        return body_text, 0
    target = "../images/" + cover_href
    count = 0

    def _promote_tag(tag: str) -> str:
        # 添加专用 class。
        cm = re.search(r'\bclass\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
        if cm:
            classes = cm.group(2).split()
            if "wr-epub-cover" not in classes:
                repl = 'class=%s%s wr-epub-cover%s' % (cm.group(1), cm.group(2), cm.group(1))
                tag = tag[:cm.start()] + repl + tag[cm.end():]
        else:
            tag = re.sub(r'<img\b', '<img class="wr-epub-cover"', tag, count=1, flags=re.I)

        force = ('display:block !important; width:100% !important; max-width:100% !important; '
                 'height:auto !important; margin:0 auto !important;')
        sm = re.search(r'\bstyle\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
        if sm:
            style = sm.group(2).rstrip().rstrip(';') + '; ' + force
            repl = 'style=%s%s%s' % (sm.group(1), style, sm.group(1))
            tag = tag[:sm.start()] + repl + tag[sm.end():]
        else:
            tag = re.sub(r'<img\b', '<img style="%s"' % force, tag, count=1, flags=re.I)
        return tag

    img_re = re.compile(r'<img\b[^>]*>', flags=re.I | re.S)

    def _rewrite_frontcover_tag(m: "re.Match[str]") -> str:
        nonlocal count
        tag = m.group(0)
        sm = re.search(r'\bsrc\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
        if not sm or "frontcover" not in html.unescape(sm.group(2)).lower():
            return tag
        q = sm.group(1)
        tag = tag[:sm.start()] + 'src=%s%s%s' % (q, target, q) + tag[sm.end():]
        count += 1
        return _promote_tag(tag)

    body_text = img_re.sub(_rewrite_frontcover_tag, body_text)

    # 若章节明确就是“封面”，但原文件名不含 frontcover，则把首个 img 指向最终封面。
    if count == 0 and str(chapter_title).strip() in ("封面", "封皮", "书封"):
        def _rewrite_first(m: "re.Match[str]") -> str:
            nonlocal count
            tag = m.group(0)
            sm = re.search(r'\bsrc\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
            if sm:
                q = sm.group(1)
                tag = tag[:sm.start()] + 'src=%s%s%s' % (q, target, q) + tag[sm.end():]
            else:
                tag = re.sub(r'<img\b', '<img src="%s"' % target, tag, count=1, flags=re.I)
            count += 1
            return _promote_tag(tag)
        body_text = img_re.sub(_rewrite_first, body_text, count=1)

    return body_text, count


def main(argv: List[str]) -> int:
    ap = argparse.ArgumentParser(
        description="微信读书下载器 v%s（精确书名优先匹配版）" % APP_VERSION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    ap.add_argument("book", nargs="?",
                    help="数字 bookId / reader URL / bookDetail URL（省略时进入交互式输入）")
    ap.add_argument("-b", "--book-id", dest="book_opt",
                    help="同位置参数（等价写法，可选）")
    ap.add_argument("--cookie-file", default=DEFAULT_COOKIE,
                    help="Netscape cookie 文件（默认: %(default)s）")
    ap.add_argument("--cookie-string", help="直接给 Cookie 头字符串")
    ap.add_argument("--out-root", default=DEFAULT_OUT_ROOT,
                    help="输出根目录（默认: %(default)s）")
    ap.add_argument("--list", action="store_true", help="只列目录，不下载")
    ap.add_argument("--limit", type=int, default=0, help="只下载前 N 章")
    ap.add_argument("--skip", type=int, default=0, help="跳过前 N 章")
    ap.add_argument("--sleep", type=float, default=0.3,
                    help="分片请求间隔秒数（默认: %(default)s，防风控）")
    ap.add_argument("--chapter-sleep", type=float, default=0.8,
                    help="章节间隔秒数（默认: %(default)s）")
    ap.add_argument("--fresh", action="store_true", help="忽略 checkpoint 全部重下")
    ap.add_argument("--no-renew", action="store_true", help="跳过 cookie 续期")
    ap.add_argument("--keep-workspace", action="store_true",
                    help="打包成功后保留 .resume 工作区（默认成功后删除）")
    ap.add_argument("--dump-meta", action="store_true",
                    help="额外导出 meta.json（默认不落地，输出目录只留 .epub）")
    args = ap.parse_args(argv)

    ref = args.book_opt or args.book
    if not ref:
        # 交互式输入：无参数时提示用户输入书籍 ID 或链接
        try:
            ref = input("请输入微信读书书籍 ID 或 Reader 链接: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            ap.error("未提供书籍 ID 或 URL")
        if not ref:
            ap.error("未提供书籍 ID 或 URL")
    book_id = parse_book_ref(ref)
    if not book_id or not book_id.isdigit():
        ap.error("无法从 %r 解析出数字 bookId" % ref)

    # 输出直接放 out_root 根目录（不建 bookId 子文件夹）；
    # 断点续传工作区用隐藏的 .resume-{bookId}（成功后删除）。
    outdir = args.out_root
    os.makedirs(outdir, exist_ok=True)
    ws = Workspace(os.path.join(outdir, ".resume-%s" % book_id))

    client = WeReadClient(args.cookie_file, args.cookie_string)

    # ── cookie 续期 ──
    if not args.no_renew:
        try:
            if client.renew():
                print("  [cookie] 续期成功")
            else:
                print("  [cookie] 续期返回非成功，继续使用现有 cookie")
        except Exception as e:
            print("  [cookie] 续期失败（继续使用现有 cookie）: %s" % str(e)[:120])

    # ── 建立 Reader 会话 ──
    first_reader_url = reader_url_for(book_id)
    print("  打开 Reader: %s" % first_reader_url)
    state = open_reader_state(client, first_reader_url)
    book_id = book_id or state.book_id
    print("  《%s》 %s (bookId=%s)" % (state.book_title, state.author, book_id))

    # ── 目录 ──
    record, chapters = fetch_catalog(client, book_id, first_reader_url)
    chapters = readable_chapters(chapters)
    if not chapters:
        raise ParseError("目录为空")
    title = (record.get("book", {}) or {}).get("title") or record.get("title") or state.book_title
    author = (record.get("book", {}) or {}).get("author") or record.get("author") or state.author
    cover_url_raw = (record.get("book", {}) or {}).get("cover") or record.get("cover") or state.cover or ""
    cover_url = normalize_cover_url(cover_url_raw)
    total_words = sum(c.words for c in chapters)
    print("  共 %d 章 / 约 %s 字" % (len(chapters), format(total_words, ",")))

    if args.list:
        for i, c in enumerate(chapters, 1):
            print("  %3d. %s%s (%s 字)" % (i, "  " * (c.level - 1), c.title,
                                           format(c.words, ",")))
        return 0

    selected = chapters[args.skip:]
    if args.limit:
        selected = selected[:args.limit]
    if not selected:
        raise RuntimeError("没有选中任何章节")

    # 下载范围与全局索引的映射（checkpoint 用全局序号，保证 --skip 续传一致）
    start_index = chapters.index(selected[0]) + 1
    index_of = {id(c): i for i, c in enumerate(chapters, 1)}

    # ── 逐章下载 ──
    content_format = ["auto"]
    css = ws.load_css()
    # v4.16.1：取到一份 CSS 后不再请求 e_2；封面等前几章可能没有样式，
    # 因此最多在 3 章上尝试，之后全书不再请求（有缓存 CSS 时完全不请求）。
    css_tries = 0
    failed: List[Tuple[int, Chapter, str]] = []
    done = skipped = 0
    t_start = time.time()

    if args.fresh:
        shutil.rmtree(ws.root, ignore_errors=True)
        ws = Workspace(ws.root)
        css = ""
        css_tries = 0

    for seq, chapter in enumerate(selected, 1):
        _check_gui_cancel()
        gi = index_of[id(chapter)]
        label = "[%d/%d] %s" % (gi, len(chapters), chapter.title[:40])
        print("  → %s" % label)

        if ws.chapter_valid(gi, chapter):
            skipped += 1
            print("  ✓ %s（checkpoint 命中，跳过）" % label)
            continue

        try:
            # v2.5：同一章最多抓 4 次。每次 fetch_chapter_xhtml 都会重新 GET
            # Reader 页取得新的 psvts；若正文只有标题/明显过短，则不落 checkpoint，
            # 自动刷新会话后再抓，避免一次短响应把残缺章永久缓存。
            max_attempts = 4
            xhtml = ""
            chapter_css = ""
            body = ""
            visible_chars = 0
            expected_words = int(chapter.words or 0)
            last_reason = ""

            for attempt in range(1, max_attempts + 1):
                try:
                    want_css = (not css) and css_tries < 3
                    xhtml, chapter_css = fetch_chapter_xhtml(
                        client, book_id, chapter, content_format, args.sleep,
                        want_css=want_css)
                    if want_css:
                        css_tries += 1
                    # 立即保存：同章后续重试不再请求 e_2，不能让空值覆盖已取得的 CSS。
                    if chapter_css and not css:
                        css = chapter_css
                        ws.save_css(css)
                    body_count = body_fragment_count(xhtml)
                    body = extract_body(xhtml)
                    if body_count > 1:
                        print("    ↳ 检出 %d 个 XHTML body，已全部合并（首段常为标题壳）" % body_count)
                    body = dedup_tag_attributes(body)
                    body = fix_undefined_entities(body)
                    ok, visible_chars, expected_words, last_reason = chapter_body_quality(chapter, body)
                    if not ok:
                        raise FetchError(last_reason)
                except Exception as attempt_exc:
                    last_reason = str(attempt_exc)[:240]
                    if attempt >= max_attempts:
                        raise FetchError(
                            "连续 %d 次抓取均失败/疑似残缺：%s" % (max_attempts, last_reason)) from attempt_exc

                    print("    ⚠ 第 %d 次抓取失败/疑似残缺：%s；刷新 Reader/psvts 后重试" % (
                        attempt, last_reason))
                    # 首次异常后顺便续期一次 Cookie；失败不终止，仍可继续用当前会话。
                    if attempt == 1:
                        try:
                            if client.renew():
                                print("    ↻ Cookie 已续期")
                        except Exception as renew_exc:
                            print("    ↻ Cookie 续期失败，继续刷新 Reader：%s" % str(renew_exc)[:100])
                    time.sleep(max(1.05, float(args.sleep or 0)))
                    continue

                if attempt > 1:
                    print("    ↻ 第 %d 次抓取恢复完整：可见正文 %d / 目录 %d 字" % (
                        attempt, visible_chars, expected_words))
                break

            if chapter_css and not css:
                css = chapter_css
                ws.save_css(css)

            # 图片必须先于脚注结构转换处理：
            # 原始角标常形如 CB_25790440_note.png，甚至直接是 CDN URL。
            # 先下载/本地化它，save_image() 会统一命名为 images/note.png；
            # 再把 qqreader-footnote 转成标准 noteref，避免先替换 src 后丢失真实图标来源。
            n_tar = download_chapter_assets(
                client, chapter, reader_url_for(book_id, chapter.uid),
                ws.images_dir, ws.src_map, ws.written)
            body = rewrite_image_sources(body, ws.src_map)
            body, n_remote = download_remote_images(
                client, body, reader_url_for(book_id, chapter.uid),
                ws.images_dir, ws.src_map, ws.written)

            body, note_block = replace_reader_builtin_images(body)
            if note_block:
                body = body.rstrip() + "\n" + note_block
            body = convert_numeric_footnotes(body)

            # 图片/脚注改写后再做一次最终校验，防后处理意外清空正文。
            ok_final, visible_final, expected_final, reason_final = chapter_body_quality(chapter, body)
            if not ok_final:
                raise FetchError("章节后处理后完整性校验失败：%s" % reason_final)

            ws.save_chapter(gi, chapter, body)
            done += 1
            imgs = (" / 图 %d+%d" % (n_tar, n_remote)) if (n_tar or n_remote) else ""
            if expected_final > 0:
                quality = " / 正文 %d/%d" % (visible_final, expected_final)
            else:
                quality = " / 结构章"
            print("  ✓ %s（%s%s）" % (label, quality.lstrip(" /"), imgs))
        except Exception as e:
            failed.append((gi, chapter, str(e)[:160]))
            print("  ✗ %s — %s" % (label, str(e)[:160]))
        if args.chapter_sleep and seq < len(selected):
            time.sleep(args.chapter_sleep)

    # ── 完整性校验：有失败章不打包残缺 EPUB（downloader.lua 同款保护）──
    if failed:
        print("\n  ⚠️ %d 章失败，不生成残缺 EPUB。修复后重跑即可断点续传：" % len(failed))
        for gi, ch, err in failed[:20]:
            print("     - [%d] %s: %s" % (gi, ch.title[:40], err))
        return 2

    # 打包前从磁盘重新全量校验（防外部删文件/checkpoint 损坏）
    missing = [gi for gi, c in enumerate(chapters, 1)
               if c in selected and not ws.chapter_valid(gi, c)]
    if missing:
        print("\n  ⚠️ 磁盘校验发现 %d 章不完整: %s，请重跑续传" % (len(missing), missing[:10]))
        return 2

    # ── 脚注图标完整性保证 ──
    # 只要任一已下载章节引用 ../images/note.png，就必须保证最终 EPUB 内存在
    # OEBPS/images/note.png。优先使用从微信读书原资源中抓到并重命名的真实图标；
    # 若原资源没有随章节返回，则使用外部/内置 note_icon.png 兜底。
    note_path = os.path.join(ws.images_dir, "note.png")
    note_ref_count = 0
    for c in selected:
        gi = chapters.index(c) + 1
        try:
            with open(ws.chapter_path(gi), encoding="utf-8") as fp:
                note_ref_count += fp.read().count("../images/note.png")
        except OSError:
            pass

    if note_ref_count and not os.path.isfile(note_path):
        note_icon = _load_note_icon()
        if not note_icon:
            raise EpubBuildError("正文存在脚注角标引用，但无法生成 images/note.png")
        with open(note_path, "wb") as fp:
            fp.write(note_icon)
        ws.written["note.png"] = md5_hex(note_icon)
        ws.src_map["note.png"] = "../images/note.png"
        print("  [note] 未取得原始角标资源，已生成兜底 images/note.png")
    elif note_ref_count and os.path.isfile(note_path):
        print("  [note] 已确认角标图片: images/note.png（正文引用 %d 处）" % note_ref_count)

    # ── 封面（v2.2：封面章节首图 + 分辨率/比例/命名综合评分）──
    cover_data, cover_src, cover_source_label = select_cover_data(
        client, ws, chapters, cover_url_raw, first_reader_url)

    if cover_data is not None:
        ext, _mime = image_extension_and_type(cover_data)
        w, h = _image_dimensions(cover_data)
        print("  [cover] 来源：%s" % cover_source_label)
        size_info = (" / %dx%d" % (w, h)) if w and h else ""
        print("  [cover] 已取得封面：%s / %d KB%s / 将写入独立最终封面文件"
              % (cover_src[:100], len(cover_data) // 1024, size_info))
        if "device_phone_frontcover" in cover_src.lower():
            print("  [cover] ✓ 已优先采用微信读书原始 device_phone_frontcover")
    else:
        print("  [cover] ⚠ 未取得有效封面；为避免误用正文插图，本次不猜测封面")
    # 封面只进 EPUB，不单独落地 cover.jpg（输出目录只留 .epub）

    # ── 打包（只打包 selected 范围；若是续传全集则 selected==chapters）──
    pack_chapters = selected if (args.skip or args.limit) else chapters
    out_path, renamed_for_conflict = choose_epub_output_path(outdir, title, book_id)
    if renamed_for_conflict:
        print("  [output] 检测到同名但不同 bookId 的 EPUB，已避免覆盖：%s" % os.path.basename(out_path))
    # 打包索引必须与 chapter_path 的全局索引一致：临时重映射
    if pack_chapters is not chapters:
        # 部分打包：把 selected 的章节文件复制成连续序号太绕——直接按全局索引读
        pass

    # build_epub 期望章节的 chapter-NUM 与列表序号一致；
    # 这里全局索引本就连续（1..N），selected 是其中一段时按全局文件名读取
    # → 用一个适配：构造"打包用 workspace 视图"
    class _PackView:
        def __init__(self, ws_: Workspace, chapters_all: List[Chapter], subset: List[Chapter]):
            self._ws = ws_
            self._map = {i: chapters_all.index(c) + 1 for i, c in enumerate(subset, 1)}
            self.images_dir = ws_.images_dir

        def chapter_path(self, i: int) -> str:
            return self._ws.chapter_path(self._map[i])

    view = _PackView(ws, chapters, pack_chapters)
    try:
        out_path, problems = build_epub(out_path, title, author, book_id,
                                        reader_url_for(book_id), pack_chapters,
                                        view, css, cover_data)
    except WeReadError:
        raise
    except Exception as exc:
        raise EpubBuildError(str(exc)) from exc

    # 元数据不单独落地 meta.json（书名/作者/封面/目录已写入 EPUB 的 OPF 与 nav，
    # 输出目录只留 .epub；调试时可加 --dump-meta 导出）
    if getattr(args, "dump_meta", False):
        with open(os.path.join(outdir, "meta.json"), "w", encoding="utf-8") as fp:
            json.dump({
                "bookId": book_id, "title": title, "author": author,
                "cover": cover_url, "readerUrl": reader_url_for(book_id),
                "chapters": [{"uid": c.uid, "title": c.title, "level": c.level,
                              "words": c.words} for c in chapters],
                "epub": out_path,
            }, fp, ensure_ascii=False, indent=2)

    size = os.path.getsize(out_path)
    elapsed = time.time() - t_start
    print("\n  ✅ 完成: %s" % out_path)
    print("     %d 章（新下 %d / 续传跳过 %d）/ %.1f KB / 用时 %ds" % (
        len(pack_chapters), done, skipped, size / 1024, elapsed))
    if problems:
        print("  ⚠️ EPUB 校验发现 %d 个问题:" % len(problems))
        for p in problems[:10]:
            print("     - %s" % p)
    else:
        print("  ✓ EPUB 结构校验通过")
        if not args.keep_workspace:
            shutil.rmtree(ws.root, ignore_errors=True)
            print("  ✓ 已清理工作区（--keep-workspace 可保留）")

    client.persist_cookies()
    return 0


# ══════════════════════════════════════════════════════════════════════
# 11. 用户书架（v1.8：Skill + Web Cookie 双通道，失败可回退缓存）
#
# 附件的“书架读取”与正文下载是两套鉴权：
#   1) Cookie 登录态 -> /api/skills/apikeyGet 自动取得 WeRead Skill API Key
#   2) Bearer API Key -> i.weread.qq.com/api/agent/gateway -> /shelf/sync
#
# 本程序只复用这条“读书架”链路；正文仍使用当前已经验证稳定的 HTTP
# 分片下载/解码/EPUB 打包流程，避免把失败作品的正文实现带进来。
# ══════════════════════════════════════════════════════════════════════
SKILL_PAGE_URL = ROOT + "/r/weread-skills"
SKILL_APIKEY_URL = ROOT + "/api/skills/apikeyGet?only_show=1"
SKILL_GATEWAY_URL = "https://i.weread.qq.com/api/agent/gateway"
SKILL_VERSION = "1.0.4"


def _load_cookie_jar_dict(cookie_file: str):
    """读取现有 Netscape Cookie 文件，同时返回 MozillaCookieJar 与 name->value。"""
    import http.cookiejar
    if not cookie_file or not os.path.isfile(cookie_file):
        raise FileNotFoundError("Cookie 文件不存在：%s" % cookie_file)
    jar = http.cookiejar.MozillaCookieJar()
    jar.load(cookie_file, ignore_discard=True, ignore_expires=True)
    result: Dict[str, str] = {}
    for cookie in jar:
        # 兼容旧版曾写出的 expiry=0：加载虽成功，但真正发请求时会被视为过期。
        if cookie.expires == 0:
            cookie.expires = None
            cookie.discard = True
        result[cookie.name] = cookie.value
    if not result:
        raise AuthError("Cookie 文件中没有读取到任何 Cookie。")
    return jar, result


def _read_json_response(opener, request, *, timeout: float = 30.0):
    """书架/Skill 请求也使用与正文一致的瞬时故障重试策略。"""
    last_exc: Optional[BaseException] = None
    for attempt in range(1, NETWORK_MAX_ATTEMPTS + 1):
        _check_gui_cancel()
        try:
            with opener.open(request, timeout=timeout) as resp:
                raw = resp.read()
            try:
                return json.loads(raw.decode("utf-8", "replace"))
            except Exception as exc:
                raise ParseError("服务器返回的不是有效 JSON：%s" % raw[:200].decode("utf-8", "replace")) from exc
        except urllib.error.HTTPError as exc:
            last_exc = exc
            raw = exc.read() if hasattr(exc, "read") else b""
            detail = raw.decode("utf-8", "replace")[:300].replace("\n", " ")
            if exc.code == 401:
                raise AuthError("HTTP 401，书架登录状态已失效") from exc
            if exc.code == 403:
                raise PermissionDeniedError("HTTP 403，书架接口拒绝访问") from exc
            retryable = exc.code in RETRYABLE_HTTP_CODES or 500 <= int(exc.code) <= 599
            if not retryable or attempt >= NETWORK_MAX_ATTEMPTS:
                err_cls = RateLimitError if exc.code in (429, 499) else NetworkError
                raise err_cls("HTTP %d%s" % (exc.code, ("：" + detail) if detail else "")) from exc
            wait_s = _retry_delay(attempt, exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None)
            time.sleep(wait_s)
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            last_exc = exc
            if attempt >= NETWORK_MAX_ATTEMPTS:
                raise NetworkError("网络请求连续 %d 次失败：%s" % (
                    NETWORK_MAX_ATTEMPTS, getattr(exc, "reason", exc))) from exc
            time.sleep(_retry_delay(attempt))
    raise NetworkError("网络请求失败：%s" % (last_exc or "未知错误"))


def _skill_auth_headers(cookies: Dict[str, str]) -> Dict[str, str]:
    """附件项目采用的 /api/* 鉴权头：Cookie + X-Vid + X-Skey。"""
    headers = {
        "accept": "application/json, text/plain, */*",
        "referer": SKILL_PAGE_URL,
        "user-agent": UA,
    }
    vid = str(cookies.get("wr_vid") or "").strip()
    skey = str(cookies.get("wr_skey") or "").strip()
    if vid:
        headers["X-Vid"] = vid
    if skey:
        headers["X-Skey"] = skey
    return headers


def fetch_skill_api_key(cookie_file: str) -> str:
    """用当前网页 Cookie 自动取得官方 WeRead Skill API Key；不会输出 Key。"""
    jar, cookies = _load_cookie_jar_dict(cookie_file)
    vid = str(cookies.get("wr_vid") or "").strip()
    if not vid:
        raise AuthError("Cookie 中缺少 wr_vid，无法读取用户书架。")
    if not (cookies.get("wr_skey") or cookies.get("wr_gid")):
        raise AuthError("Cookie 中缺少 wr_skey/wr_gid，登录态可能已经失效。")

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    headers = _skill_auth_headers(cookies)
    request = urllib.request.Request(SKILL_APIKEY_URL, headers=headers, method="GET")
    payload = _read_json_response(opener, request)
    if isinstance(payload, dict):
        key = payload.get("apikey") or payload.get("apiKey")
        if isinstance(key, str) and key.strip():
            return key.strip()
        # 常见错误字段直接透出，避免只报“读取失败”。
        msg = payload.get("errMsg") or payload.get("errmsg") or payload.get("message") or payload.get("msg")
        if msg:
            raise ApiError("自动获取 API Key 失败：%s" % msg)
    raise AuthError(
        "账号没有返回 WeRead Skill API Key。请先在微信读书 App 中进入“我 → 设置 → 微信读书 Skill”，获取/启用 API Key。"
    )


def _normalize_shelf_books(payload: Any) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """把 /shelf/sync 的可下载电子书整理成 GUI 记录。

    官方 Skill 目前把：
      books[]   = 可枚举电子书/导入书/公众号类书籍条目
      albums[]  = 有声书/专辑（不是 EPUB）
      archive[] = 书单/归档分组，通常只有 bookIds，不是完整书籍元数据
    因此 GUI 下载列表只展示 books[]；其它项仅计数，避免把 archive 分组误当书。
    """
    if not isinstance(payload, dict):
        return [], {"books": 0, "archive": 0, "albums": 0, "unsupported": 0}

    result: List[Dict[str, Any]] = []
    seen = set()
    raw_books = payload.get("books") or []
    archives = payload.get("archive") or []
    albums = payload.get("albums") or []
    stats: Dict[str, Any] = {
        "books": len(raw_books) if isinstance(raw_books, list) else 0,
        "archive": len(archives) if isinstance(archives, list) else 0,
        "albums": len(albums) if isinstance(albums, list) else 0,
        "unsupported": 0,
    }

    if isinstance(raw_books, list):
        for entry in raw_books:
            if not isinstance(entry, dict):
                continue
            info = entry.get("bookInfo") if isinstance(entry.get("bookInfo"), dict) else entry
            book_id = entry.get("bookId") or info.get("bookId") or entry.get("id") or info.get("id")
            if not book_id:
                continue
            book_id = str(book_id)
            if book_id in seen:
                continue
            seen.add(book_id)
            supported = book_id.isdigit()
            if not supported:
                stats["unsupported"] += 1
            progress = entry.get("readingProgress")
            if progress is None:
                progress = info.get("readingProgress")
            result.append({
                "book_id": book_id,
                "title": str(entry.get("title") or info.get("title") or book_id),
                "author": str(entry.get("author") or info.get("author") or ""),
                "category": str(info.get("category") or entry.get("category") or ""),
                "section": "书架",
                "progress": progress if progress is not None else "",
                "supported": supported,
            })
    return result, stats


def _shelf_cache_path(cookie_file: str) -> str:
    # 缓存只存书名/bookId 等书架元数据，不保存 Cookie 或 API Key。
    base = os.path.dirname(os.path.abspath(cookie_file)) if cookie_file else _program_dir()
    return os.path.join(base, ".weread_bookshelf_cache.json")


def _save_shelf_cache(cookie_file: str, books: List[Dict[str, Any]], stats: Dict[str, Any]) -> None:
    path = _shelf_cache_path(cookie_file)
    payload = {"savedAt": int(time.time()), "books": books, "stats": stats}
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _load_shelf_cache(cookie_file: str) -> Optional[Tuple[List[Dict[str, Any]], Dict[str, Any]]]:
    path = _shelf_cache_path(cookie_file)
    try:
        with open(path, encoding="utf-8") as fp:
            payload = json.load(fp)
        books = payload.get("books") or []
        stats = payload.get("stats") or {}
        if not isinstance(books, list) or not isinstance(stats, dict):
            return None
        stats = dict(stats)
        stats["cached"] = True
        stats["cache_saved_at"] = int(payload.get("savedAt") or 0)
        stats["source"] = "本地缓存"
        return books, stats
    except Exception:
        return None


def _retryable_shelf_error(text: str) -> bool:
    t = str(text or "").lower()
    needles = (
        "http 499", '"errcode":-202', '"errcode": -202', "errcode=-202",
        "-10100", "timeout", "timed out", "429", "too many", "频率", "限流",
        "temporarily", "temporary",
    )
    return any(x in t for x in needles)


def _gateway_shelf_once(cookie_file: str) -> Dict[str, Any]:
    """官方 Skill Gateway 书架；API Key 从当前 Cookie 自动读取。"""
    api_key = fetch_skill_api_key(cookie_file)
    payload = {"api_name": "/shelf/sync", "skill_version": SKILL_VERSION}
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    # 按腾讯当前 Skill 文档只发送 Bearer + JSON 必需头，避免夹带 Web Cookie。
    headers = {
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json",
        "user-agent": UA,
        "authorization": "Bearer " + api_key,
    }
    opener = urllib.request.build_opener()
    request = urllib.request.Request(SKILL_GATEWAY_URL, data=body, headers=headers, method="POST")
    response = _read_json_response(opener, request)
    if not isinstance(response, dict):
        raise ParseError("书架接口返回结构异常。")

    upgrade = response.get("upgrade_info")
    if isinstance(upgrade, dict) and upgrade:
        msg = upgrade.get("message") or upgrade.get("msg") or str(upgrade)
        raise RuntimeError("微信读书 Skill 要求升级：%s" % msg)

    err = response.get("errcode")
    if err is None:
        err = response.get("errCode")
    if err not in (None, 0, "0"):
        msg = response.get("errmsg") or response.get("errMsg") or response.get("message") or response.get("msg")
        raise RuntimeError("Skill 书架接口失败：errcode=%s%s" % (
            err, ("，" + str(msg)) if msg else ""))
    succ = response.get("succ")
    if succ is not None and succ not in (True, 1, "1"):
        msg = response.get("errMsg") or response.get("errmsg") or response.get("message") or response.get("msg")
        raise RuntimeError("Skill 书架接口返回失败%s" % (("：" + str(msg)) if msg else ""))
    return response


def _renew_web_cookie_jar(jar, cookie_file: str) -> None:
    """尽力续期 Web Cookie；失败不阻断后续书架回退请求。"""
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    body = json.dumps({"rq": "%2Fweb%2Fbook%2Fread", "ql": False}, separators=(",", ":")).encode("utf-8")
    headers = {
        "accept": "application/json, text/plain, */*",
        "content-type": "application/json;charset=UTF-8",
        "origin": ROOT,
        "referer": ROOT + "/",
        "user-agent": UA,
    }
    req = urllib.request.Request(ROOT + "/web/login/renewal", data=body, headers=headers, method="POST")
    try:
        payload = _read_json_response(opener, req, timeout=20.0)
        if isinstance(payload, dict) and payload.get("succ"):
            try:
                jar.save(cookie_file, ignore_discard=True, ignore_expires=True)
            except Exception:
                pass
    except Exception:
        pass


def _web_shelf_once(cookie_file: str) -> Dict[str, Any]:
    """回退到微信读书网页版自身的 /web/shelf/sync，不需要 Skill API Key。"""
    jar, cookies = _load_cookie_jar_dict(cookie_file)
    _renew_web_cookie_jar(jar, cookie_file)
    # renewal 可能刷新值，重新整理 header 辅助字段
    cookies = {c.name: c.value for c in jar}
    vid = str(cookies.get("wr_vid") or "")
    query = urllib.parse.urlencode({"userVid": vid, "synckey": 0, "lectureSynckey": 0})
    url = ROOT + "/web/shelf/sync?" + query
    headers = {
        "accept": "application/json, text/plain, */*",
        "referer": ROOT + "/web/shelf",
        "user-agent": UA,
    }
    headers.update(_skill_auth_headers(cookies))
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(url, headers=headers, method="GET")
    payload = _read_json_response(opener, req, timeout=30.0)
    if not isinstance(payload, dict):
        raise RuntimeError("网页版书架接口返回结构异常。")
    err = payload.get("errCode")
    if err is None:
        err = payload.get("errcode")
    if err not in (None, 0, "0"):
        msg = payload.get("errMsg") or payload.get("errmsg") or payload.get("message") or payload.get("msg")
        raise RuntimeError("网页版书架接口失败：errCode=%s%s" % (
            err, ("，" + str(msg)) if msg else ""))
    return payload


def fetch_user_bookshelf(cookie_file: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """双通道读取书架：官方 Skill → 网页 Cookie 回退 → 本地缓存。

    HTTP 499 / errcode -202 属于 /shelf/sync 已知的服务端限流/超时类失败，
    因而自动重试，而不是提示用户反复更换 Cookie。
    """
    errors: List[str] = []

    # ① 官方 Skill Gateway：最多 3 次，指数退避。
    for attempt in range(1, 4):
        try:
            response = _gateway_shelf_once(cookie_file)
            books, stats = _normalize_shelf_books(response)
            stats["source"] = "官方 Skill"
            stats["attempts"] = attempt
            _save_shelf_cache(cookie_file, books, stats)
            return books, stats
        except Exception as exc:
            msg = str(exc)
            errors.append("Skill[%d]: %s" % (attempt, msg))
            if attempt >= 3 or not _retryable_shelf_error(msg):
                break
            time.sleep(0.8 * (2 ** (attempt - 1)))

    # ② Web Cookie 书架接口：与正文下载同一登录态，绕开 Skill Gateway。
    for attempt in range(1, 3):
        try:
            response = _web_shelf_once(cookie_file)
            books, stats = _normalize_shelf_books(response)
            stats["source"] = "网页版 Cookie 回退"
            stats["attempts"] = attempt
            _save_shelf_cache(cookie_file, books, stats)
            return books, stats
        except Exception as exc:
            msg = str(exc)
            errors.append("Web[%d]: %s" % (attempt, msg))
            if attempt >= 2 or not _retryable_shelf_error(msg):
                break
            time.sleep(1.0 * attempt)

    # ③ 两条在线链路都失败时，如果以前成功读过书架，仍允许用缓存选书下载。
    cached = _load_shelf_cache(cookie_file)
    if cached is not None:
        books, stats = cached
        stats["online_error"] = " | ".join(errors[-3:])
        return books, stats

    detail = " | ".join(errors[-4:]) if errors else "未知错误"
    if "499" in detail or "-202" in detail or "-10100" in detail or "timeout" in detail.lower():
        raise RuntimeError(
            "微信读书书架同步服务暂时超时/限流（HTTP 499 / -202）。程序已自动重试并尝试网页版回退，"
            "但本次仍未成功。这个错误通常不是 Cookie 格式问题；请稍后再点“读取书架”。\n\n" + detail
        )
    raise RuntimeError("读取书架失败：" + detail)


# ══════════════════════════════════════════════════════════════════════
# 12. Windows 桌面 GUI（Tkinter，标准库，无额外运行依赖）
# ══════════════════════════════════════════════════════════════════════
def _program_dir() -> str:
    """GUI 默认文件目录：打包 EXE 时取 EXE 所在目录，源码运行时取脚本目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))


def _settings_file_path() -> str:
    """GUI 配置使用用户可写目录，避免 EXE 放在 Program Files 时保存失败。"""
    if os.name == "nt":
        root = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(root, "WeReadDownloader", "settings.json")
    root = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(root, "WeReadDownloader", "settings.json")


def _load_gui_settings() -> Dict[str, Any]:
    path = _settings_file_path()
    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_gui_settings(data: Dict[str, Any]) -> None:
    path = _settings_file_path()
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _download_queue_path() -> str:
    """v3.7：统一下载队列保存在用户配置目录，和具体输出目录解耦。"""
    return os.path.join(os.path.dirname(_settings_file_path()), "download_queue.json")


def _saved_results_dir() -> str:
    """v4.7：榜单/书单解析与匹配结果的持久化目录。"""
    return os.path.join(os.path.dirname(_settings_file_path()), "saved_results")


def _booklist_shortcuts_path() -> str:
    """v4.7：用户自定义的微信/豆瓣书单快捷入口，并记录左栏分组。"""
    return os.path.join(os.path.dirname(_settings_file_path()), "booklist_shortcuts.json")


class BooklistShortcutStore:
    """持久化用户自定义书单快捷入口；内置入口只读。"""

    BUILTINS = {
        "weread": WEREAD_BUILTIN_SHORTCUTS,
        "douban": DOUBAN_BUILTIN_SHORTCUTS,
    }

    def __init__(self, path: str) -> None:
        self.path = path
        self.custom: Dict[str, List[Dict[str, Any]]] = {"weread": [], "douban": []}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fp:
                obj = json.load(fp)
            if not isinstance(obj, dict):
                return
            for kind in ("weread", "douban"):
                rows = obj.get(kind)
                if not isinstance(rows, list):
                    continue
                clean = []
                seen = set()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    url = str(row.get("url") or "").strip()
                    name = str(row.get("name") or "").strip()
                    rid = str(row.get("id") or uuid.uuid4().hex)
                    if not url or not name or url in seen:
                        continue
                    seen.add(url)
                    group = str(row.get("group") or "custom")
                    if group not in ("builtin", "custom"):
                        group = "custom"
                    clean.append({
                        "id": rid, "name": name, "url": url,
                        "builtin": False, "group": group,
                    })
                self.custom[kind] = clean
        except (OSError, ValueError, TypeError):
            pass

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        payload = {
            "version": 2,
            "weread": [{k: r.get(k) for k in ("id", "name", "url", "group")} for r in self.custom["weread"]],
            "douban": [{k: r.get(k) for k in ("id", "name", "url", "group")} for r in self.custom["douban"]],
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def rows(self, kind: str) -> List[Dict[str, Any]]:
        kind = "douban" if kind == "douban" else "weread"
        builtins = [dict(x, id="builtin_%s" % i, builtin=True, group="builtin")
                    for i, x in enumerate(self.BUILTINS[kind])]
        return builtins + [dict(x) for x in self.custom[kind]]

    def find_by_url(self, kind: str, url: str) -> Optional[Dict[str, Any]]:
        target = str(url or "").strip()
        for row in self.rows(kind):
            if str(row.get("url") or "").strip() == target:
                return row
        return None

    def is_fixed(self, kind: str, url: str) -> bool:
        return self.find_by_url(kind, url) is not None

    def get_custom(self, kind: str, item_id: str) -> Optional[Dict[str, Any]]:
        kind = "douban" if kind == "douban" else "weread"
        for row in self.custom[kind]:
            if str(row.get("id")) == str(item_id):
                return row
        return None

    def add(self, kind: str, name: str, url: str, group: str = "custom") -> Tuple[Optional[Dict[str, Any]], bool]:
        kind = "douban" if kind == "douban" else "weread"
        existing = self.find_by_url(kind, url)
        if existing is not None:
            return existing, False
        group = "builtin" if str(group) == "builtin" else "custom"
        row = {
            "id": uuid.uuid4().hex, "name": str(name).strip(),
            "url": str(url).strip(), "builtin": False, "group": group,
        }
        self.custom[kind].append(row)
        self.save()
        return row, True

    def update(self, kind: str, item_id: str, name: str, url: str,
               group: Optional[str] = None) -> Dict[str, Any]:
        kind = "douban" if kind == "douban" else "weread"
        row = self.get_custom(kind, item_id)
        if row is None:
            raise ValueError("只能修改用户自定义书单")
        conflict = self.find_by_url(kind, url)
        if conflict is not None and str(conflict.get("id")) != str(item_id):
            raise ValueError("该链接已经存在于左侧书单中")
        row["name"] = str(name).strip()
        row["url"] = str(url).strip()
        if group is not None:
            row["group"] = "builtin" if str(group) == "builtin" else "custom"
        elif str(row.get("group") or "") not in ("builtin", "custom"):
            row["group"] = "custom"
        self.save()
        return row

    def rename_existing(self, kind: str, url: str, name: str) -> bool:
        row = self.find_by_url(kind, url)
        if not row or row.get("builtin"):
            return False
        custom = self.get_custom(kind, str(row.get("id") or ""))
        if not custom:
            return False
        custom["name"] = str(name).strip()
        self.save()
        return True

    def delete(self, kind: str, item_id: str) -> bool:
        kind = "douban" if kind == "douban" else "weread"
        before = len(self.custom[kind])
        self.custom[kind] = [r for r in self.custom[kind] if str(r.get("id")) != str(item_id)]
        changed = len(self.custom[kind]) != before
        if changed:
            self.save()
        return changed


class SavedResultStore:
    """保存可重复调用的榜单/书单结果。

    同一来源 + 同一结果类型 + 同一匹配策略使用稳定文件名，重新保存会原子覆盖最新版本。
    """

    TYPE_LABELS = {
        "weread_category": "微信榜单/分类页",
        "douban_match": "豆瓣→微信读书匹配",
    }

    def __init__(self, folder: str) -> None:
        self.folder = folder
        os.makedirs(self.folder, exist_ok=True)

    def _path(self, kind: str, source_url: str, options: Optional[Dict[str, Any]] = None) -> str:
        mode = str((options or {}).get("mode") or "")
        digest = hashlib.sha1((str(kind) + "\n" + str(source_url) + "\n" + mode).encode("utf-8")).hexdigest()[:16]
        return os.path.join(self.folder, "%s_%s.json" % (kind, digest))

    def save(self, kind: str, source_url: str, title: str, data: Any,
             meta: Optional[Dict[str, Any]] = None,
             options: Optional[Dict[str, Any]] = None) -> str:
        path = self._path(kind, source_url, options)
        payload = {
            "version": 1,
            "kind": str(kind),
            "type_label": self.TYPE_LABELS.get(str(kind), str(kind)),
            "source_url": str(source_url or ""),
            "title": str(title or ""),
            "saved_at": int(time.time()),
            "meta": dict(meta or {}),
            "options": dict(options or {}),
            "data": data,
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return path

    def list(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        try:
            names = [n for n in os.listdir(self.folder) if n.lower().endswith(".json")]
        except OSError:
            names = []
        for name in names:
            path = os.path.join(self.folder, name)
            try:
                with open(path, encoding="utf-8") as fp:
                    obj = json.load(fp)
                if not isinstance(obj, dict):
                    continue
                data = obj.get("data")
                count = len(data) if isinstance(data, list) else 0
                rows.append({
                    "path": path,
                    "kind": str(obj.get("kind") or ""),
                    "type_label": str(obj.get("type_label") or self.TYPE_LABELS.get(str(obj.get("kind") or ""), "")),
                    "source_url": str(obj.get("source_url") or ""),
                    "title": str(obj.get("title") or ""),
                    "saved_at": int(obj.get("saved_at") or 0),
                    "count": count,
                    "options": obj.get("options") if isinstance(obj.get("options"), dict) else {},
                })
            except Exception:
                continue
        rows.sort(key=lambda x: int(x.get("saved_at") or 0), reverse=True)
        return rows

    def load(self, path: str) -> Dict[str, Any]:
        with open(path, encoding="utf-8") as fp:
            obj = json.load(fp)
        if not isinstance(obj, dict) or not isinstance(obj.get("data"), list):
            raise ValueError("保存结果文件格式无效")
        return obj

    def delete(self, path: str) -> bool:
        try:
            os.remove(path)
            return True
        except OSError:
            return False


class PersistentDownloadQueue:
    """跨重启持久化的统一下载任务队列。

    所有下载入口（单本、剪贴板、批量、书架、分类页、失败重试）最终都写入这里。
    GUI 事件队列仍使用 WeReadDownloaderApp.queue，两者职责完全分离。
    """
    VALID_STATUSES = {"queued", "running", "completed", "failed", "stopped"}

    def __init__(self, path: str) -> None:
        self.path = path
        self.items: List[Dict[str, Any]] = []
        self._load()

    @staticmethod
    def _book_id(ref: str) -> str:
        raw = str(ref or "").strip()
        try:
            parsed = parse_book_ref(raw)
        except Exception:
            parsed = ""
        return str(parsed or raw).strip()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fp:
                payload = json.load(fp)
            items = payload.get("items") if isinstance(payload, dict) else []
            if not isinstance(items, list):
                items = []
        except (OSError, ValueError, TypeError):
            items = []

        normalized: List[Dict[str, Any]] = []
        seen = set()
        changed = False
        for row in items:
            if not isinstance(row, dict):
                continue
            book_id = self._book_id(row.get("book_id") or row.get("ref") or "")
            if not book_id or book_id in seen:
                continue
            seen.add(book_id)
            status = str(row.get("status") or "queued")
            if status not in self.VALID_STATUSES:
                status = "queued"
                changed = True
            # 程序异常退出时，running 不能永久卡死；下次启动自动回到待下载。
            if status == "running":
                status = "queued"
                changed = True
                row = dict(row)
                row["last_error"] = "上次程序退出时任务尚未完成，已自动恢复到待下载"
            now = int(time.time())
            normalized.append({
                "book_id": book_id,
                "ref": str(row.get("ref") or book_id),
                "title": str(row.get("title") or ""),
                "source": str(row.get("source") or "历史任务"),
                "sources": list(row.get("sources") or []),
                "status": status,
                "added_at": int(row.get("added_at") or now),
                "updated_at": int(row.get("updated_at") or now),
                "last_code": row.get("last_code"),
                "last_error": str(row.get("last_error") or ""),
            })
        self.items = normalized
        if changed:
            self.save()

    def save(self) -> None:
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        tmp = self.path + ".tmp"
        payload = {
            "version": 1,
            "saved_at": int(time.time()),
            "items": self.items,
        }
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def get(self, book_id: str) -> Optional[Dict[str, Any]]:
        bid = self._book_id(book_id)
        for row in self.items:
            if row.get("book_id") == bid:
                return row
        return None

    def add(self, ref: str, title: str = "", source: str = "",
            reactivate_completed: bool = False, _save_now: bool = True) -> Tuple[Dict[str, Any], bool]:
        book_id = self._book_id(ref)
        if not book_id:
            raise ValueError("空 bookId")
        now = int(time.time())
        row = self.get(book_id)
        created = row is None
        source = str(source or "未知来源")
        if row is None:
            row = {
                "book_id": book_id,
                "ref": str(ref or book_id).strip() or book_id,
                "title": str(title or ""),
                "source": source,
                "sources": [source] if source else [],
                "status": "queued",
                "added_at": now,
                "updated_at": now,
                "last_code": None,
                "last_error": "",
            }
            self.items.append(row)
        else:
            if title:
                row["title"] = str(title)
            sources = list(row.get("sources") or [])
            if source and source not in sources:
                sources.append(source)
            row["sources"] = sources
            if source:
                row["source"] = source
            status = str(row.get("status") or "queued")
            if status in ("failed", "stopped"):
                row["status"] = "queued"
                row["last_error"] = ""
                row["last_code"] = None
            elif status == "completed" and reactivate_completed:
                row["status"] = "queued"
                row["last_error"] = ""
                row["last_code"] = None
            row["updated_at"] = now
        if _save_now:
            self.save()
        return row, created

    def add_many(self, refs: Iterable[str], title_map: Optional[Dict[str, str]] = None,
                 source: str = "", reactivate_completed: bool = False) -> List[str]:
        title_map = title_map or {}
        added: List[str] = []
        changed = False
        for ref in refs:
            raw = str(ref or "").strip()
            if not raw:
                continue
            bid = self._book_id(raw)
            before = self.get(bid)
            before_status = str(before.get("status")) if before else ""
            row, created = self.add(
                raw, title=title_map.get(bid, ""), source=source,
                reactivate_completed=reactivate_completed, _save_now=False)
            # “added”表示这次确实进入可下载状态，而非仅命中已完成/运行项。
            if row.get("status") == "queued" and (created or before_status != "queued"):
                added.append(bid)
            elif created:
                added.append(bid)
            changed = True
        if changed:
            self.save()
        return added

    def refs(self, statuses: Iterable[str] = ("queued",)) -> List[str]:
        wanted = set(statuses)
        return [str(x.get("book_id")) for x in self.items if x.get("status") in wanted]

    def mark(self, book_id: str, status: str, code: Any = None, error: str = "") -> None:
        if status not in self.VALID_STATUSES:
            raise ValueError("invalid queue status: %s" % status)
        row = self.get(book_id)
        if row is None:
            row, _ = self.add(book_id, source="运行时恢复")
        row["status"] = status
        row["updated_at"] = int(time.time())
        if code is not None:
            row["last_code"] = code
        if error:
            row["last_error"] = str(error)
        elif status in ("queued", "running", "completed"):
            row["last_error"] = ""
            if status in ("queued", "running", "completed"):
                row["last_code"] = None if status != "failed" else row.get("last_code")
        self.save()

    def update_title(self, book_id: str, title: str) -> None:
        if not title:
            return
        row = self.get(book_id)
        if row is None:
            row, _ = self.add(book_id, title=title, source="运行时识别")
        elif row.get("title") != title:
            row["title"] = title
            row["updated_at"] = int(time.time())
            self.save()

    def retry_failed(self) -> List[str]:
        refs = []
        now = int(time.time())
        for row in self.items:
            if row.get("status") in ("failed", "stopped"):
                row["status"] = "queued"
                row["updated_at"] = now
                row["last_error"] = ""
                row["last_code"] = None
                refs.append(str(row.get("book_id")))
        if refs:
            self.save()
        return refs

    def remove(self, book_ids: Iterable[str]) -> int:
        ids = {self._book_id(x) for x in book_ids}
        before = len(self.items)
        self.items = [x for x in self.items if x.get("book_id") not in ids or x.get("status") == "running"]
        removed = before - len(self.items)
        if removed:
            self.save()
        return removed

    def clear_completed(self) -> int:
        before = len(self.items)
        self.items = [x for x in self.items if x.get("status") != "completed"]
        removed = before - len(self.items)
        if removed:
            self.save()
        return removed

    def clear_all(self) -> Tuple[int, int]:
        """清空全部非运行任务；返回 (removed, running_kept)。"""
        running = [x for x in self.items if x.get("status") == "running"]
        removed = len(self.items) - len(running)
        self.items = running
        if removed:
            self.save()
        return removed, len(running)

    def counts(self) -> Dict[str, int]:
        out = {s: 0 for s in self.VALID_STATUSES}
        for row in self.items:
            st = str(row.get("status") or "")
            if st in out:
                out[st] += 1
        out["total"] = len(self.items)
        return out




def _download_history_path() -> str:
    return os.path.join(os.path.dirname(_settings_file_path()), "download_history.json")


class DownloadHistory:
    """轻量持久化下载历史。只记录终态，不参与下载调度。"""

    def __init__(self, path: str, max_items: int = 2000) -> None:
        self.path = path
        self.max_items = max_items
        self.items: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fp:
                payload = json.load(fp)
            rows = payload.get("items") if isinstance(payload, dict) else []
            self.items = [x for x in (rows or []) if isinstance(x, dict)][-self.max_items:]
        except (OSError, ValueError, TypeError):
            self.items = []

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump({"version": 1, "items": self.items[-self.max_items:]}, fp,
                      ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def add(self, book_id: str, title: str, source: str, status: str,
            code: Any = None, error: str = "") -> None:
        now = int(time.time())
        row = {
            "time": now,
            "book_id": str(book_id or ""),
            "title": str(title or ""),
            "source": str(source or ""),
            "status": str(status or ""),
            "code": code,
            "error": str(error or ""),
        }
        # 同一本书同一终态在 2 秒内重复上报时去重，避免 task_status + 收尾重复记两次。
        if self.items:
            prev = self.items[-1]
            if (prev.get("book_id") == row["book_id"] and
                    prev.get("status") == row["status"] and
                    now - int(prev.get("time") or 0) <= 2):
                self.items[-1] = row
                self.save()
                return
        self.items.append(row)
        self.items = self.items[-self.max_items:]
        self.save()

    def clear(self) -> None:
        self.items = []
        self.save()

APP_USER_MODEL_ID = "WeReadDownloader.Desktop"
APP_ICON_ICO = "app_icon.ico"
APP_ICON_PNG = "app_icon.png"


def _resource_path(name: str) -> str:
    """返回程序资源路径；兼容源码运行与 PyInstaller --onefile。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return os.path.join(str(base), name)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), name)


def _set_windows_app_identity() -> None:
    """为 Windows 任务栏设置稳定 AppUserModelID，避免显示 Python/Tk 默认图标。"""
    if os.name != "nt":
        return
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(APP_USER_MODEL_ID)
    except Exception:
        pass


def _apply_window_icon(root) -> None:
    """强制统一 Tk 主窗口的标题栏、Alt-Tab 与任务栏图标。

    v3.2 修正：Windows/Tk 的 ``winfo_id()`` 有时返回内部 client HWND，
    直接对它发送 WM_SETICON 不会改变真正标题栏图标。这里先用 GA_ROOT
    取得最外层顶级 HWND，再同时设置 WM_SETICON、GCLP_HICON 和
    GCLP_HICONSM。Tk 图标另外从 PNG 字节直接载入，避免中文路径导致
    Tcl/Tk 读取资源失败。
    """
    ico = _resource_path(APP_ICON_ICO)
    png = _resource_path(APP_ICON_PNG)

    # 1) Tk 层：直接从 PNG 字节加载，不依赖文件路径编码。
    try:
        if os.path.isfile(png):
            import base64
            import tkinter as _tk
            with open(png, "rb") as fp:
                encoded = base64.b64encode(fp.read()).decode("ascii")
            photo = _tk.PhotoImage(data=encoded, format="png")
            root.iconphoto(True, photo)
            root._app_icon_photo = photo  # 防止 PhotoImage 被垃圾回收
    except Exception:
        pass

    if os.name != "nt" or not os.path.isfile(ico):
        return

    # 2) Tk 的 Windows ICO 接口仍保留，作为第一层原生回退。
    try:
        root.iconbitmap(default=ico)
    except Exception:
        try:
            root.tk.call("wm", "iconbitmap", root._w, "-default", ico)
        except Exception:
            pass

    def _native_top_hwnd():
        """返回真正拥有标题栏的最外层 HWND，而不是 Tk client HWND。"""
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            user32.GetAncestor.restype = wintypes.HWND
            child = wintypes.HWND(int(root.winfo_id()))
            GA_ROOT = 2
            top = user32.GetAncestor(child, GA_ROOT)
            return int(top or child.value or 0)
        except Exception:
            return 0

    def _force_native_icon() -> None:
        try:
            import ctypes
            from ctypes import wintypes

            # 窗口尚未映射时 HWND 可能还没完整建立，先刷新一次几何/窗口状态。
            try:
                root.update_idletasks()
            except Exception:
                pass

            hwnd = _native_top_hwnd()
            if not hwnd:
                return

            user32 = ctypes.windll.user32
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            ICON_SMALL = 0
            ICON_BIG = 1
            GCLP_HICON = -14
            GCLP_HICONSM = -34
            SM_CXICON, SM_CYICON = 11, 12
            SM_CXSMICON, SM_CYSMICON = 49, 50

            user32.LoadImageW.argtypes = [
                wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
                ctypes.c_int, ctypes.c_int, wintypes.UINT
            ]
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.SendMessageW.argtypes = [
                wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
            ]
            user32.SendMessageW.restype = ctypes.c_ssize_t

            cx_big = int(user32.GetSystemMetrics(SM_CXICON)) or 32
            cy_big = int(user32.GetSystemMetrics(SM_CYICON)) or 32
            cx_small = int(user32.GetSystemMetrics(SM_CXSMICON)) or 16
            cy_small = int(user32.GetSystemMetrics(SM_CYSMICON)) or 16

            # 每个 root 只加载一次 HICON，后续 Map/延时校正复用，避免句柄泄漏。
            hbig = getattr(root, "_native_hicon_big", None)
            hsmall = getattr(root, "_native_hicon_small", None)
            if not hbig:
                hbig = user32.LoadImageW(None, ico, IMAGE_ICON,
                                         cx_big, cy_big, LR_LOADFROMFILE)
                if hbig:
                    root._native_hicon_big = hbig
            if not hsmall:
                hsmall = user32.LoadImageW(None, ico, IMAGE_ICON,
                                           cx_small, cy_small, LR_LOADFROMFILE)
                if hsmall:
                    root._native_hicon_small = hsmall

            if hbig:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, int(hbig))
            if hsmall:
                user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, int(hsmall))

            # Windows 11 某些情况下标题栏会重新取窗口类图标；同步写入类图标。
            ptr_type = ctypes.c_ssize_t
            if ctypes.sizeof(ctypes.c_void_p) == 8:
                set_class = user32.SetClassLongPtrW
            else:
                set_class = user32.SetClassLongW
            set_class.argtypes = [wintypes.HWND, ctypes.c_int, ptr_type]
            set_class.restype = ptr_type
            if hbig:
                set_class(hwnd, GCLP_HICON, int(hbig))
            if hsmall:
                set_class(hwnd, GCLP_HICONSM, int(hsmall))

            # 触发非客户区重绘，让标题栏立即刷新小图标。
            RDW_INVALIDATE = 0x0001
            RDW_FRAME = 0x0400
            RDW_UPDATENOW = 0x0100
            try:
                user32.RedrawWindow(
                    wintypes.HWND(hwnd), None, None,
                    RDW_INVALIDATE | RDW_FRAME | RDW_UPDATENOW)
            except Exception:
                pass

            root._native_icon_hwnd = hwnd
        except Exception:
            pass

    # 3) 标题栏真正创建/映射后再校正。多次执行是为了规避 ttk/Windows
    #    主题初始化重新写回默认图标。
    try:
        root.after_idle(_force_native_icon)
        root.after(80, _force_native_icon)
        root.after(350, _force_native_icon)
        root.after(1200, _force_native_icon)
        if not getattr(root, "_app_icon_map_bound", False):
            root.bind("<Map>", lambda _event: root.after_idle(_force_native_icon), add="+")
            root._app_icon_map_bound = True
    except Exception:
        pass


class _WindowsTrayIcon:
    """零第三方依赖的 Windows 系统托盘图标。

    托盘线程只投递事件到 GUI 队列，不直接操作 Tk；这样避免跨线程 Tk 调用。
    """
    def __init__(self, event_queue, icon_path: str) -> None:
        self.event_queue = event_queue
        self.icon_path = icon_path
        self.thread = None
        self.hwnd = None
        self._ready = __import__("threading").Event()

    def start(self) -> bool:
        if os.name != "nt" or not os.path.isfile(self.icon_path):
            return False
        if self.thread and self.thread.is_alive():
            return True
        self.thread = __import__("threading").Thread(
            target=self._run, name="WeReadTray", daemon=True)
        self.thread.start()
        self._ready.wait(1.5)
        return bool(self.hwnd)

    def stop(self) -> None:
        if os.name != "nt":
            return
        hwnd = self.hwnd
        if hwnd:
            try:
                import ctypes
                ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            except Exception:
                pass
        t = self.thread
        if t and t.is_alive() and t is not __import__("threading").current_thread():
            t.join(timeout=1.0)

    def _run(self) -> None:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        shell32 = ctypes.windll.shell32
        kernel32 = ctypes.windll.kernel32

        # 64 位 Python 必须显式声明这些返回值，否则 HWND/HICON 可能被截断。
        user32.CreateWindowExW.restype = wintypes.HWND
        user32.LoadImageW.restype = wintypes.HANDLE
        user32.DefWindowProcW.restype = ctypes.c_ssize_t
        kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        WM_DESTROY = 0x0002
        WM_CLOSE = 0x0010
        WM_USER = 0x0400
        WM_TRAY = WM_USER + 38
        WM_LBUTTONDBLCLK = 0x0203
        WM_LBUTTONUP = 0x0202
        WM_RBUTTONUP = 0x0205
        IMAGE_ICON = 1
        LR_LOADFROMFILE = 0x0010
        LR_DEFAULTSIZE = 0x0040
        NIM_ADD = 0x00000000
        NIM_DELETE = 0x00000002
        NIF_MESSAGE = 0x00000001
        NIF_ICON = 0x00000002
        NIF_TIP = 0x00000004
        MF_STRING = 0x00000000
        MF_SEPARATOR = 0x00000800
        TPM_RIGHTBUTTON = 0x0002
        TPM_RETURNCMD = 0x0100
        TPM_NONOTIFY = 0x0080
        ID_SHOW = 1001
        ID_EXIT = 1002

        LRESULT = ctypes.c_ssize_t
        WNDPROC = ctypes.WINFUNCTYPE(
            LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [
                ("style", wintypes.UINT),
                ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int),
                ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON),
                ("hCursor", wintypes.HANDLE),
                ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR),
                ("lpszClassName", wintypes.LPCWSTR),
            ]

        class GUID(ctypes.Structure):
            _fields_ = [
                ("Data1", wintypes.DWORD),
                ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD),
                ("Data4", ctypes.c_ubyte * 8),
            ]

        class NOTIFYICONDATAW(ctypes.Structure):
            _fields_ = [
                ("cbSize", wintypes.DWORD),
                ("hWnd", wintypes.HWND),
                ("uID", wintypes.UINT),
                ("uFlags", wintypes.UINT),
                ("uCallbackMessage", wintypes.UINT),
                ("hIcon", wintypes.HICON),
                ("szTip", wintypes.WCHAR * 128),
                ("dwState", wintypes.DWORD),
                ("dwStateMask", wintypes.DWORD),
                ("szInfo", wintypes.WCHAR * 256),
                ("uTimeoutOrVersion", wintypes.UINT),
                ("szInfoTitle", wintypes.WCHAR * 64),
                ("dwInfoFlags", wintypes.DWORD),
                ("guidItem", GUID),
                ("hBalloonIcon", wintypes.HICON),
            ]

        nid = None
        hicon = None
        hinstance = kernel32.GetModuleHandleW(None)
        class_name = "WeReadDownloaderTrayWindow"

        def wnd_proc(hwnd, msg, wparam, lparam):
            if msg == WM_TRAY:
                event = int(lparam) & 0xFFFF
                if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self.event_queue.put(("tray_show", None))
                    return 0
                if event == WM_RBUTTONUP:
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    menu = user32.CreatePopupMenu()
                    if menu:
                        user32.AppendMenuW(menu, MF_STRING, ID_SHOW, "显示主窗口")
                        user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
                        user32.AppendMenuW(menu, MF_STRING, ID_EXIT, "退出")
                        user32.SetForegroundWindow(hwnd)
                        cmd = user32.TrackPopupMenu(
                            menu,
                            TPM_RIGHTBUTTON | TPM_RETURNCMD | TPM_NONOTIFY,
                            pt.x, pt.y, 0, hwnd, None)
                        user32.DestroyMenu(menu)
                        if cmd == ID_SHOW:
                            self.event_queue.put(("tray_show", None))
                        elif cmd == ID_EXIT:
                            self.event_queue.put(("tray_exit", None))
                    return 0
            elif msg == WM_CLOSE:
                user32.DestroyWindow(hwnd)
                return 0
            elif msg == WM_DESTROY:
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        wnd_proc_cb = WNDPROC(wnd_proc)  # 必须持有引用直到消息循环结束
        wc = WNDCLASSW()
        wc.lpfnWndProc = wnd_proc_cb
        wc.hInstance = hinstance
        wc.lpszClassName = class_name

        try:
            user32.RegisterClassW(ctypes.byref(wc))
            hwnd = user32.CreateWindowExW(
                0, class_name, "WeReadDownloaderTray", 0,
                0, 0, 0, 0, None, None, hinstance, None)
            if not hwnd:
                return
            self.hwnd = hwnd

            hicon = user32.LoadImageW(
                None, self.icon_path, IMAGE_ICON, 0, 0,
                LR_LOADFROMFILE | LR_DEFAULTSIZE)
            if not hicon:
                return

            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            nid.uCallbackMessage = WM_TRAY
            nid.hIcon = hicon
            nid.szTip = "微信读书 EPUB 下载器"
            if not shell32.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid)):
                return

            self._ready.set()
            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if nid is not None:
                try:
                    shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
                except Exception:
                    pass
            if hicon:
                try:
                    user32.DestroyIcon(hicon)
                except Exception:
                    pass
            self.hwnd = None
            self._ready.set()


def _write_netscape_cookie_file(cookie_header: str, path: str) -> int:
    """把浏览器 Cookie Header 转成 MozillaCookieJar 可直接读取的 Netscape 文件。"""
    simple = SimpleCookie()
    simple.load(cookie_header.strip())
    if not simple:
        raise ValueError("没有解析到 Cookie，请确认粘贴的是形如 name=value; name2=value2 的内容。")
    lines = [
        "# Netscape HTTP Cookie File",
        "# Generated by WeReadDownloader GUI. Session cookies use a blank expiry field.",
        "",
    ]
    for morsel in simple.values():
        # expiry 留空，避免 Python 把 0 解释为 1970 年过期。
        lines.append("\t".join([
            ".weread.qq.com", "TRUE", "/", "FALSE", "",
            morsel.key, morsel.value,
        ]))
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fp:
        fp.write("\n".join(lines) + "\n")
    return len(simple)


def _parse_batch_book_refs(raw: str) -> Tuple[List[str], List[str]]:
    """解析批量输入，一行可写一个 bookId / Reader / bookDetail 链接。

    返回 (有效引用, 无法识别的非空行)。有效项按解析后的数字 bookId 去重并保持原顺序。
    同时兼容用户从 Markdown、聊天窗口等位置直接复制的链接文本。
    """
    refs: List[str] = []
    invalid: List[str] = []
    seen_ids = set()
    for raw_line in re.split(r"[\r\n]+", raw or ""):
        line = raw_line.strip().strip("\\")
        if not line:
            continue
        # 一行里若含 weread URL，优先把 URL 单独抽出来，避免标题/Markdown 符号干扰。
        urls = re.findall(r"https?://weread\.qq\.com/[^\s\)\]＞>，,;]+", line, flags=re.I)
        candidates = urls or [line]
        matched = False
        for candidate in candidates:
            book_id = parse_book_ref(candidate)
            if not book_id or not book_id.isdigit():
                continue
            matched = True
            if book_id in seen_ids:
                continue
            seen_ids.add(book_id)
            # 统一成数字 bookId，避免同一本书不同 URL 形式重复排队。
            refs.append(book_id)
        if not matched:
            invalid.append(line)
    return refs, invalid


# v2.8：剪贴板只自动捕获 Reader 链接，不把普通数字、bookDetail 或其它文本误加入队列。
_RE_CLIPBOARD_READER_URL = re.compile(
    r"https?://weread\.qq\.com/web/reader/[0-9A-Za-z]+(?:[^\s<>'\"]*)?",
    flags=re.I,
)


def _extract_clipboard_reader_refs(raw: str) -> Tuple[List[str], List[str]]:
    """从任意剪贴板文本中提取微信读书 Reader 链接。

    返回 (数字 bookId 列表, 对应原始链接列表)，按 bookId 去重并保持出现顺序。
    支持：
      https://weread.qq.com/web/reader/<encodedId>
      https://weread.qq.com/web/reader/<encodedId>#outline?noScroll=1
    以及聊天/Markdown 文本中混排的同类链接。
    """
    refs: List[str] = []
    links: List[str] = []
    seen = set()
    for match in _RE_CLIPBOARD_READER_URL.finditer(raw or ""):
        # 清掉复制自中文/Markdown 文本时可能黏在 URL 尾部的常见标点。
        url = match.group(0).rstrip("\\)]}＞>，,。；;！!？?")
        book_id = parse_book_ref(url)
        if not book_id or not book_id.isdigit() or book_id in seen:
            continue
        seen.add(book_id)
        refs.append(book_id)
        links.append(url)
    return refs, links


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


def _strip_html_text(fragment: str) -> str:
    fragment = re.sub(r"(?is)<script\b.*?</script>|<style\b.*?</style>", " ", str(fragment or ""))
    fragment = re.sub(r"(?s)<[^>]+>", " ", fragment)
    fragment = html.unescape(fragment)
    fragment = re.sub(r"[\t\r\n\xa0]+", " ", fragment)
    return re.sub(r"\s+", " ", fragment).strip()


def _douban_biblio_part_kind(part: str) -> str:
    text = str(part or "").strip()
    if not text:
        return "empty"
    if re.search(r"(?:出版社|出版公司|书局|Press|Publishing|出版社)", text, flags=re.I):
        return "publisher"
    if re.fullmatch(r"(?:19|20)\d{2}(?:[-./年]\d{1,2})?", text):
        return "year"
    if re.search(r"(?:元|CNY|RMB|定价|页|装帧|ISBN)", text, flags=re.I):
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


def _external_request(url: str, *, referer: str = "", accept: str = "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8", max_bytes: int = 20 * 1024 * 1024) -> bytes:
    """豆瓣等外部公开页面的 GET 请求，不携带微信读书 Cookie/Origin。"""
    headers = {
        "User-Agent": UA,
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
        "Cache-Control": "no-cache",
    }
    if referer:
        headers["Referer"] = referer
    last_exc: Optional[BaseException] = None
    for attempt in range(1, NETWORK_MAX_ATTEMPTS + 1):
        _check_gui_cancel()
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=45) as resp:
                data = resp.read(max_bytes + 1)
                if len(data) > max_bytes:
                    raise NetworkError("外部页面响应超过大小上限：%s" % url)
                return data
        except urllib.error.HTTPError as exc:
            last_exc = exc
            retryable = exc.code in RETRYABLE_HTTP_CODES or 500 <= int(exc.code) <= 599
            if exc.code in (403, 418):
                if attempt >= min(2, NETWORK_MAX_ATTEMPTS):
                    raise NetworkError("豆瓣拒绝访问（HTTP %d）。可能触发访问频率限制，请稍后重试：%s" % (exc.code, url)) from exc
                retryable = True
            if not retryable or attempt >= NETWORK_MAX_ATTEMPTS:
                raise NetworkError("外部页面 HTTP %d：%s" % (exc.code, url)) from exc
            wait_s = _retry_delay(attempt, exc.headers.get("Retry-After") if getattr(exc, "headers", None) else None)
            deadline = time.time() + wait_s
            while time.time() < deadline:
                _check_gui_cancel()
                time.sleep(min(0.2, max(0.0, deadline - time.time())))
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            last_exc = exc
            if attempt >= NETWORK_MAX_ATTEMPTS:
                raise NetworkError("外部页面网络请求连续失败：%s" % getattr(exc, "reason", exc)) from exc
            wait_s = _retry_delay(attempt)
            deadline = time.time() + wait_s
            while time.time() < deadline:
                _check_gui_cancel()
                time.sleep(min(0.2, max(0.0, deadline - time.time())))
    raise NetworkError("外部页面请求失败：%s" % (last_exc or url))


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


def _normalize_match_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", html.unescape(str(value or ""))).lower()
    return re.sub(r"[^0-9a-z\u3400-\u9fff]+", "", value)


def _title_core(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or "")).strip()
    parts = re.split(r"\s*[:：]\s*|\s*[（(]\s*(?:第?\d+版|修订版|新版|全\d+册).*", value, maxsplit=1)
    return _normalize_match_text(parts[0] if parts else value)


def _similarity(a: str, b: str) -> float:
    a = _normalize_match_text(a)
    b = _normalize_match_text(b)
    if not a or not b:
        return 0.0
    return 1.0 if a == b else difflib.SequenceMatcher(None, a, b).ratio()


def _author_parts(value: str) -> List[str]:
    value = unicodedata.normalize("NFKC", html.unescape(str(value or "")))
    # 豆瓣常见：[美]作者 / 译者；微信读书通常只保留作者本名。
    value = re.sub(r"[\[【（(][^\]】）)]{1,12}[\]】）)]", " ", value)
    value = re.sub(r"(?i)\b(?:author|translator|editor)\b", " ", value)
    value = re.sub(r"(?:著|编著|主编|编|译|翻译)\s*$", "", value)
    raw_parts = re.split(r"\s*(?:/|／|、|,|，|;|；|&|和|与)\s*", value)
    parts: List[str] = []
    for part in raw_parts:
        cleaned = _normalize_match_text(re.sub(r"(?:著|编著|主编|编|译|翻译)", "", part))
        if len(cleaned) >= 2 and cleaned not in parts:
            parts.append(cleaned)
    whole = _normalize_match_text(value)
    if whole and whole not in parts:
        parts.append(whole)
    return parts


def _author_similarity(a: str, b: str) -> float:
    aa, bb = _author_parts(a), _author_parts(b)
    if not aa or not bb:
        return 0.0
    best = 0.0
    for x in aa:
        for y in bb:
            if x == y:
                return 1.0
            if len(x) >= 3 and len(y) >= 3 and (x in y or y in x):
                best = max(best, 0.96)
            else:
                best = max(best, difflib.SequenceMatcher(None, x, y).ratio())
    return best


def _author_coverage(a: str, b: str) -> float:
    """严格模式使用：豆瓣列出的作者/译者中，有多少能在微信读书作者字段找到对应。"""
    aa = _author_parts(a)
    bb = _author_parts(b)
    if not aa or not bb:
        return 0.0
    # _author_parts 最后可能包含“所有名字拼接后的整体”；剔除包含其它短项的整体项。
    def atomic(parts: List[str]) -> List[str]:
        out=[]
        for x in parts:
            if any(y != x and len(y) >= 2 and y in x for y in parts):
                continue
            if x not in out:
                out.append(x)
        return out or parts[:1]
    aa = atomic(aa); bb = atomic(bb)
    matched = 0
    for x in aa:
        best = 0.0
        for y in bb:
            if x == y:
                best = 1.0; break
            if len(x) >= 3 and len(y) >= 3 and (x in y or y in x):
                best = max(best, 0.96)
            else:
                best = max(best, difflib.SequenceMatcher(None, x, y).ratio())
        if best >= 0.72:
            matched += 1
    return matched / float(len(aa)) if aa else 0.0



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
            deadline = time.time() + wait_s
            while time.time() < deadline:
                _check_gui_cancel()
                time.sleep(min(0.2, max(0.0, deadline - time.time())))
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
            last_exc = exc
            if attempt >= NETWORK_MAX_ATTEMPTS:
                raise SearchServiceError(
                    "微信读书公共搜索网络请求连续失败：%s" %
                    str(getattr(exc, "reason", exc))[:180]
                ) from exc
            wait_s = _retry_delay(attempt)
            deadline = time.time() + wait_s
            while time.time() < deadline:
                _check_gui_cancel()
                time.sleep(min(0.2, max(0.0, deadline - time.time())))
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


def _weread_search_candidates(client: WeReadClient, keyword: str, limit: int = 8) -> List[Dict[str, str]]:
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



READABILITY_VERSION = 4
DOUBAN_MATCH_VERSION = 2
CATEGORY_RESULT_VERSION = 2  # v4.14：分类解析/缓存版本沿用；豆瓣可读性缓存版本单独升级。


def _douban_match_cache_stale(meta: Optional[Dict[str, Any]]) -> bool:
    meta = meta if isinstance(meta, dict) else {}
    return (
        int(meta.get("readability_version") or 0) < READABILITY_VERSION
        or int(meta.get("match_algorithm_version") or 0) < DOUBAN_MATCH_VERSION
    )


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

    return max(0.0, min(100.0, score)), {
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
        core_raw = re.split(r"\s*[:：]\s*", title, maxsplit=1)[0].strip()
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
    auto_ok = bool(metadata_auto_ok or content_confirmed_ok)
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

def _parse_index_ranges(expr: str, total: int) -> Tuple[List[int], List[str]]:
    """解析 1-50,60-80,95 这类序号范围，返回 1-based 序号列表和无效片段。"""
    total = max(0, int(total or 0))
    selected = set()
    invalid: List[str] = []
    raw = (expr or "").strip()
    if not raw:
        return [], []
    parts = [x.strip() for x in re.split(r"[,，;；\s]+", raw) if x.strip()]
    for part in parts:
        m = re.fullmatch(r"(\d+)\s*(?:-|–|—|~|～)\s*(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            if a > b:
                a, b = b, a
            if b < 1 or a > total:
                invalid.append(part)
                continue
            a = max(1, a)
            b = min(total, b)
            selected.update(range(a, b + 1))
            continue
        if re.fullmatch(r"\d+", part):
            n = int(part)
            if 1 <= n <= total:
                selected.add(n)
            else:
                invalid.append(part)
            continue
        invalid.append(part)
    return sorted(selected), invalid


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


class _QueueWriter:
    """把 print 输出按行送回 Tk 主线程。"""
    def __init__(self, q) -> None:
        self.q = q
        self._buf = ""

    def write(self, s) -> int:
        if not s:
            return 0
        self._buf += str(s)
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self.q.put(("log", line + "\n"))
        return len(str(s))

    def flush(self) -> None:
        if self._buf:
            self.q.put(("log", self._buf))
            self._buf = ""


class WeReadDownloaderApp:
    def __init__(self, root) -> None:
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.saved_settings = _load_gui_settings()
        # v4.6：微信/豆瓣两个工作区分别记住位置与尺寸。
        self._workspace_geometry: Dict[str, str] = {
            "weread": str(self.saved_settings.get("weread_workspace_geometry") or ""),
            "douban": str(self.saved_settings.get("douban_workspace_geometry") or ""),
        }
        self.root.title("微信读书 EPUB 下载器 v%s" % APP_VERSION)
        geometry = str(self.saved_settings.get("window_geometry") or "1180x900")
        if not re.match(r"^\d+x\d+(?:[+-]\d+[+-]\d+)?$", geometry):
            geometry = "1180x900"
        self.root.geometry(geometry)
        self.root.minsize(980, 720)
        # v3.1：标题设置/主题初始化后再次应用统一图标，防止 Windows/Tk 回退为默认图标。
        _apply_window_icon(self.root)

        # Windows 高 DPI 尽量清晰。
        if os.name == "nt":
            try:
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:
                pass

        self.queue = __import__("queue").Queue()
        # self.worker 只代表“正文下载”线程；豆瓣匹配、分类抓取、书架读取、书名解析
        # 分别进入 aux_workers，从而允许下载期间继续操作其它功能。
        self.worker = None
        self.aux_workers: Dict[str, Any] = {}
        self.aux_lock = threading.RLock()
        threading_mod = __import__("threading")
        self.cancel_event = threading_mod.Event()
        self.pause_event = threading_mod.Event()
        self.skip_event = threading_mod.Event()
        self.paused = False
        self.remove_after_skip_ids = set()
        self.removed_during_batch_ids = set()
        self.batch_excluded_ids = set()
        self.active_download_book_id = ""
        self.title_resolve_pending = set()
        self.title_resolve_lock = threading.RLock()
        self.last_epub = ""

        base = _program_dir()
        default_cookie = os.path.join(base, "weread.qq.com_cookies.txt")
        if not os.path.isfile(default_cookie):
            alt = os.path.join(os.path.dirname(base), "weread.qq.com_cookies.txt")
            if os.path.isfile(alt):
                default_cookie = alt
        self.book_var = tk.StringVar()
        saved_cookie = str(self.saved_settings.get("cookie_file") or "").strip()
        if saved_cookie:
            default_cookie = saved_cookie
        self.cookie_var = tk.StringVar(value=default_cookie)
        self.out_var = tk.StringVar(value=str(self.saved_settings.get("output_dir") or os.path.join(base, "downloads")))
        self.limit_var = tk.StringVar(value=str(self.saved_settings.get("limit") or "0"))
        self.skip_var = tk.StringVar(value=str(self.saved_settings.get("skip") or "0"))
        self.sleep_var = tk.StringVar(value=str(self.saved_settings.get("sleep") or "0.3"))
        self.chapter_sleep_var = tk.StringVar(value=str(self.saved_settings.get("chapter_sleep") or "0.8"))
        self.fresh_var = tk.BooleanVar(value=bool(self.saved_settings.get("fresh", False)))
        self.no_renew_var = tk.BooleanVar(value=bool(self.saved_settings.get("no_renew", False)))
        self.keep_workspace_var = tk.BooleanVar(value=bool(self.saved_settings.get("keep_workspace", False)))
        self.dump_meta_var = tk.BooleanVar(value=bool(self.saved_settings.get("dump_meta", False)))
        self.status_var = tk.StringVar(value="就绪")
        self.progress_var = tk.DoubleVar(value=0)
        # v3.3：显眼显示当前下载书名，并持续保留本次批量统计。
        self.current_book_var = tk.StringVar(value="当前下载：尚未开始")
        self.batch_stats_var = tk.StringVar(value="批量统计：—")
        # v4.16：可折叠的章节下载详情面板，默认隐藏。
        self.download_detail_visible = False
        self.download_detail_summary_var = tk.StringVar(value="尚未开始下载")
        self.download_detail_filter_var = tk.StringVar(value="全部")
        self.download_detail_follow_var = tk.BooleanVar(value=True)
        self.download_detail_rows: Dict[int, Dict[str, Any]] = {}
        self.download_detail_total = 0
        self.download_detail_book_id = ""
        self.current_book_id = ""
        self.batch_book_titles: Dict[str, str] = {}
        self.shelf_books: List[Dict[str, Any]] = []
        self.shelf_item_map: Dict[str, Dict[str, Any]] = {}
        self.shelf_filter_var = tk.StringVar()
        self.shelf_status_var = tk.StringVar(value="尚未读取书架")
        self.shelf_visible = False
        self.batch_mode = False
        self.batch_current = 0
        self.batch_total = 0
        self.batch_success = 0
        self.batch_failed = 0
        self.batch_excluded = 0
        # v2.7：批量失败/未完成队列。完成后保留，程序重启后也可从输出目录恢复。
        self.batch_retry_refs: List[str] = []
        self.batch_retry_file = ""

        # v3.0：剪贴板自动探测与统一“待下载”队列。默认关闭，只有用户主动开启后才读取剪贴板。
        clip_saved = bool(self.saved_settings.get("clipboard_watch", False))
        self.clipboard_watch_var = tk.BooleanVar(value=clip_saved)
        self.clipboard_watch_status_var = tk.StringVar(value="剪贴板：监听中" if clip_saved else "剪贴板：关闭")
        self._clipboard_last_text: Optional[str] = None
        self.batch_pending_refs: List[str] = []  # v3.7：兼容镜像，事实来源为 download_tasks
        self.batch_active_refs = set()
        # 自动探测仅 1 本并由“开始下载”走单本流程时，用于失败后进入统一“重试失败”队列。
        self.smart_single_ref = ""
        self._batch_dialog_window = None
        self._batch_dialog_text = None
        # v3.4：榜单/分类页解析与选书窗口。
        self._category_selector_window = None
        # v4.7：豆瓣书单匹配结果窗口 + 保存结果库 + 左栏分组快捷入口。
        self._douban_selector_window = None
        self._saved_results_window = None
        self.douban_match_mode = str(self.saved_settings.get("douban_match_mode") or "balanced")
        if self.douban_match_mode not in DOUBAN_MATCH_PROFILES:
            self.douban_match_mode = "balanced"
        default_profile = DOUBAN_MATCH_PROFILES[self.douban_match_mode]
        self.douban_enforce_author = bool(self.saved_settings.get(
            "douban_enforce_author", default_profile.get("enforce_author", False)))
        self.douban_enforce_publisher = bool(self.saved_settings.get(
            "douban_enforce_publisher", default_profile.get("enforce_publisher", False)))

        # v3.7：统一、可持久化的下载任务队列。所有下载入口最终汇入这里。
        self.download_tasks = PersistentDownloadQueue(_download_queue_path())
        self.download_history = DownloadHistory(_download_history_path())
        self.saved_results = SavedResultStore(_saved_results_dir())
        self.booklist_shortcuts = BooklistShortcutStore(_booklist_shortcuts_path())
        self.download_queue_item_map: Dict[str, str] = {}
        self.download_queue_status_var = tk.StringVar(value="下载队列：正在载入…")
        self.advanced_visible = bool(self.saved_settings.get("advanced_visible", False))
        self.log_visible = bool(self.saved_settings.get("log_visible", False))
        # 兼容旧字段：它只作为“queued 状态”的内存镜像，不再是事实来源。
        self.batch_pending_refs = self.download_tasks.refs(("queued",))

        self._build_ui()

        # v3.7：启动时自动迁移 v2.7-v3.6 遗留的 .weread_batch_retry.json，
        # 避免升级后“重试失败”项目看似消失。迁移成功后删除旧队列文件。
        try:
            legacy_retry = self._load_batch_retry_refs()
            if legacy_retry:
                self._enqueue_download_refs(legacy_retry, source="旧版失败队列迁移")
                self._save_batch_retry_refs([])
                self._append_log("[queue] 已自动迁移旧版失败/未完成队列：%d 本。\n" % len(legacy_retry))
        except Exception as e:
            self._append_log("[queue] 旧版失败队列迁移跳过：%s\n" % e)
        self._refresh_download_queue_ui()

        # v2.9：统一应用图标 + Windows 系统托盘。
        self.tray_icon = None
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        if os.name == "nt":
            try:
                self.tray_icon = _WindowsTrayIcon(
                    self.queue, _resource_path(APP_ICON_ICO))
                if not self.tray_icon.start():
                    self.tray_icon = None
            except Exception:
                self.tray_icon = None

        self.root.after(100, self._poll_queue)
        self.root.after(650, self._poll_clipboard_watch)

    def _save_settings(self) -> None:
        """保存常用 GUI 选项；失败不影响下载器退出/运行。"""
        try:
            try:
                self.root.update_idletasks()
                geometry = self.root.winfo_geometry()
            except Exception:
                geometry = str(self.saved_settings.get("window_geometry") or "1180x900")
            data = {
                "version": APP_VERSION,
                "cookie_file": self.cookie_var.get().strip(),
                "output_dir": self.out_var.get().strip(),
                "limit": self.limit_var.get().strip(),
                "skip": self.skip_var.get().strip(),
                "sleep": self.sleep_var.get().strip(),
                "chapter_sleep": self.chapter_sleep_var.get().strip(),
                "fresh": bool(self.fresh_var.get()),
                "no_renew": bool(self.no_renew_var.get()),
                "keep_workspace": bool(self.keep_workspace_var.get()),
                "dump_meta": bool(self.dump_meta_var.get()),
                "clipboard_watch": bool(self.clipboard_watch_var.get()),
                "advanced_visible": bool(getattr(self, "advanced_visible", False)),
                "log_visible": bool(getattr(self, "log_visible", False)),
                "douban_match_mode": str(getattr(self, "douban_match_mode", "balanced")),
                "douban_enforce_author": bool(getattr(self, "douban_enforce_author", True)),
                "douban_enforce_publisher": bool(getattr(self, "douban_enforce_publisher", False)),
                "window_geometry": geometry,
                "weread_workspace_geometry": str(
                    getattr(self, "_workspace_geometry", {}).get("weread") or ""),
                "douban_workspace_geometry": str(
                    getattr(self, "_workspace_geometry", {}).get("douban") or ""),
            }
            _save_gui_settings(data)
            self.saved_settings = data
        except Exception:
            pass

    # ------------------------------------------------------ v4.16 并行辅助任务 / 下载详情
    def _download_running(self) -> bool:
        return bool(self.worker is not None and self.worker.is_alive())

    def _aux_running(self, key: str) -> bool:
        with self.aux_lock:
            worker = self.aux_workers.get(str(key))
            return bool(worker is not None and worker.is_alive())

    def _start_aux_thread(self, key: str, target, args=(), *, daemon: bool = True) -> bool:
        """启动与正文下载相互独立的辅助线程。同类任务同一时刻只运行一个。"""
        key = str(key)
        with self.aux_lock:
            current = self.aux_workers.get(key)
            if current is not None and current.is_alive():
                return False
            t = threading.Thread(target=target, args=tuple(args), daemon=daemon, name="WeReadAux-%s" % key)
            self.aux_workers[key] = t
            t.start()
            return True

    def _finish_aux_thread(self, key: str) -> None:
        with self.aux_lock:
            self.aux_workers.pop(str(key), None)

    def _schedule_queue_title_resolution(self, book_ids: Iterable[str]) -> None:
        """新加入队列但尚无书名时，后台解析 Reader 元数据；不阻断正在下载的任务。"""
        todo = []
        for raw in book_ids:
            bid = str(parse_book_ref(str(raw)) or str(raw)).strip()
            if not bid.isdigit():
                continue
            row = self.download_tasks.get(bid) or {}
            if str(row.get("title") or "").strip():
                continue
            todo.append(bid)
        if not todo:
            return
        with self.title_resolve_lock:
            self.title_resolve_pending.update(todo)
        if not self._aux_running("titles"):
            cookie = str(self.cookie_var.get() or "").strip()
            self._start_aux_thread("titles", self._worker_resolve_queue_titles, args=(cookie,))

    def _worker_resolve_queue_titles(self, cookie: str = "") -> None:
        _set_gui_thread_control(None, None, None)
        try:
            cookie = str(cookie or "").strip()
            client = WeReadClient(cookie if cookie and os.path.isfile(cookie) else None, None)
            while True:
                with self.title_resolve_lock:
                    if not self.title_resolve_pending:
                        break
                    bid = sorted(self.title_resolve_pending)[0]
                    self.title_resolve_pending.discard(bid)
                title = ""
                try:
                    reader_url = ROOT + "/web/reader/" + weread_e(bid)
                    page = client.get_text(reader_url, referer=ROOT + "/")
                    try:
                        state = extract_initial_state(page)
                        reader = state.get("reader", {}) if isinstance(state, dict) else {}
                        info = reader.get("bookInfo", {}) if isinstance(reader, dict) else {}
                        if isinstance(info, dict) and str(info.get("bookId") or "") == bid:
                            title = str(info.get("title") or "").strip()
                    except Exception:
                        pass
                    if not title:
                        # 页面结构变化时，从 bookInfo 附近做一次保守兜底。
                        m = re.search(r'"bookId"\s*:\s*"?%s"?.{0,1500}?"title"\s*:\s*"((?:\\.|[^"\\])*)"' % re.escape(bid), page, re.S)
                        if m:
                            title = _decode_json_string_fragment(m.group(1)).strip()
                except Exception as exc:
                    self.queue.put(("log", "[queue] 后台读取书名失败 bookId=%s：%s\n" % (bid, str(exc)[:120])))
                if title:
                    self.queue.put(("queue_title", {"book_id": bid, "title": title}))
                time.sleep(0.05)
        finally:
            _clear_gui_thread_control()
            self.queue.put(("title_resolver_done", None))

    def _toggle_download_detail(self) -> None:
        self.download_detail_visible = not bool(self.download_detail_visible)
        if self.download_detail_visible:
            self.download_detail_frame.grid()
            self.download_detail_toggle_btn.configure(text="下载详情 ◂")
            self._refresh_download_detail_tree()
        else:
            self.download_detail_frame.grid_remove()
            self.download_detail_toggle_btn.configure(text="下载详情 ▸")

    def _reset_download_detail(self, book_id: str = "", title: str = "") -> None:
        self.download_detail_rows.clear()
        self.download_detail_total = 0
        self.download_detail_book_id = str(book_id or "")
        label = str(title or "").strip()
        if label:
            self.download_detail_summary_var.set("当前：《%s》" % label)
        elif book_id:
            self.download_detail_summary_var.set("当前：bookId %s" % book_id)
        else:
            self.download_detail_summary_var.set("尚未开始下载")
        self._refresh_download_detail_tree()

    def _update_download_detail_chapter(self, index: int, total: int, title: str, status: str) -> None:
        try:
            index = int(index)
            total = int(total)
        except Exception:
            return
        if index <= 0:
            return
        self.download_detail_total = max(self.download_detail_total, total)
        self.download_detail_rows[index] = {
            "index": index, "total": total, "title": str(title or "").strip(), "status": str(status or "待处理")
        }
        self.download_detail_summary_var.set(
            "章节进度：%d/%d · %s" % (index, total, str(title or "")[:36]))
        self._refresh_download_detail_tree(current_index=index)

    def _refresh_download_detail_tree(self, current_index: Optional[int] = None) -> None:
        tree = getattr(self, "download_detail_tree", None)
        if tree is None:
            return
        filt = str(self.download_detail_filter_var.get() or "全部")
        try:
            tree.delete(*tree.get_children(""))
        except Exception:
            return
        status_map = {
            "当前": {"当前"},
            "已完成": {"已完成", "断点跳过"},
            "失败/跳过": {"失败", "已跳过"},
        }
        for idx in sorted(self.download_detail_rows):
            row = self.download_detail_rows[idx]
            st = str(row.get("status") or "")
            if filt in status_map and st not in status_map[filt]:
                continue
            iid = "ch_%05d" % idx
            tree.insert("", "end", iid=iid, values=(idx, st, row.get("title") or ""))
        if current_index and self.download_detail_follow_var.get():
            iid = "ch_%05d" % int(current_index)
            try:
                if tree.exists(iid):
                    tree.selection_set(iid)
                    tree.focus(iid)
                    tree.see(iid)
            except Exception:
                pass

    def _queue_context_right_click(self, event):
        tree = self.download_queue_tree
        iid = tree.identify_row(event.y)
        if not iid:
            return "break"
        selected = set(tree.selection())
        if iid not in selected:
            tree.selection_set(iid)
        else:
            tree.focus(iid)
        count = len(tree.selection())
        try:
            self.queue_context_menu.entryconfigure(0, label="从队列剔除（%d 项）" % count)
            self.queue_context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.queue_context_menu.grab_release()
            except Exception:
                pass
        return "break"

    def _exclude_selected_queue_tasks(self) -> None:
        """下载进行中也可把待下载项剔除；当前运行项则请求跳过并在停止后删除。"""
        from tkinter import messagebox
        tree = getattr(self, "download_queue_tree", None)
        if tree is None:
            return
        ids = [self.download_queue_item_map.get(iid, "") for iid in tree.selection()]
        ids = [x for x in ids if x]
        if not ids:
            return
        running, removable = [], []
        active_bid = str(getattr(self, "active_download_book_id", "") or "")
        for bid in ids:
            status = str((self.download_tasks.get(bid) or {}).get("status") or "")
            if status == "running" or bid == active_bid:
                running.append(bid)
            else:
                removable.append(bid)
        if removable and self._download_running():
            self.batch_excluded_ids.update(removable)
        removed = self.download_tasks.remove(removable) if removable else 0
        if running:
            if not self.batch_mode:
                messagebox.showinfo("当前任务正在运行", "当前单本下载不能直接删除；可先点击停止。", parent=self.root)
            else:
                self.remove_after_skip_ids.update(running)
                self.skip_event.set()
                self._append_log("[queue] 已请求跳过并剔除当前下载项：%s\n" % "、".join(running))
        if removed:
            self._append_log("[queue] 已从正在运行的批次中剔除 %d 个尚未开始的任务。\n" % removed)
        self._refresh_download_queue_ui()

    def _show_catalog_result_window(self, payload: Dict[str, Any]) -> None:
        tk, ttk = self.tk, self.ttk
        chapters = list((payload or {}).get("chapters") or [])
        title = str((payload or {}).get("title") or (payload or {}).get("book_id") or "目录")
        author = str((payload or {}).get("author") or "")
        win = tk.Toplevel(self.root)
        win.title("目录：%s" % title)
        win.geometry("760x620")
        win.transient(self.root)
        _apply_window_icon(win)
        frm = ttk.Frame(win, padding=10)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(1, weight=1)
        ttk.Label(frm, text="《%s》%s · 共 %d 章" % (
            title, (" · %s" % author) if author else "", len(chapters)),
            font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="ew", pady=(0, 6))
        tree = ttk.Treeview(frm, columns=("idx", "title", "words"), show="headings")
        tree.heading("idx", text="#")
        tree.heading("title", text="章节")
        tree.heading("words", text="字数")
        tree.column("idx", width=55, stretch=False, anchor="center")
        tree.column("title", width=520, stretch=True)
        tree.column("words", width=90, stretch=False, anchor="e")
        sb = ttk.Scrollbar(frm, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.grid(row=1, column=0, sticky="nsew")
        sb.grid(row=1, column=1, sticky="ns")
        for ch in chapters:
            idx = int(ch.get("index") or 0)
            indent = "  " * max(0, int(ch.get("level") or 1) - 1)
            tree.insert("", "end", values=(idx, indent + str(ch.get("title") or ""), ch.get("words") or 0))
        ttk.Button(frm, text="关闭", command=win.destroy).grid(row=2, column=0, sticky="e", pady=(8, 0))

    def _build_ui(self) -> None:
        """v4.0：以持久化下载队列为界面主体，日志与高级设置默认折叠。"""
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(5, weight=4)   # 下载队列是主体
        outer.rowconfigure(8, weight=2)   # 日志展开后占次要空间

        # ---------- 标题 -------------------------------------------------
        titlebar = ttk.Frame(outer)
        titlebar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        titlebar.columnconfigure(0, weight=1)
        ttk.Label(titlebar, text="微信读书 EPUB 下载器",
                  font=("Microsoft YaHei UI", 19, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(titlebar, text="v%s · 精确书名优先匹配版" % APP_VERSION,
                  font=("Microsoft YaHei UI", 10)).grid(row=0, column=1, sticky="e")

        # ---------- 来源 -------------------------------------------------
        source = ttk.LabelFrame(outer, text="添加下载任务", padding=8)
        source.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        source.columnconfigure(1, weight=1)
        ttk.Label(source, text="书籍 ID / Reader / 微信榜单 / 豆瓣书单").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.book_entry = ttk.Entry(source, textvariable=self.book_var)
        self.book_entry.grid(row=0, column=1, sticky="ew")
        self.book_entry.focus_set()
        ttk.Button(source, text="加入队列", command=self._add_input_to_queue).grid(row=0, column=2, padx=(8, 0))
        self.start_btn = ttk.Button(source, text="开始下载", command=lambda: self._start_job(False))
        self.start_btn.grid(row=0, column=3, padx=(6, 0))

        source_actions = ttk.Frame(source)
        source_actions.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(7, 0))
        self.batch_btn = ttk.Button(source_actions, text="批量添加…", command=self._open_batch_dialog)
        self.batch_btn.pack(side="left")
        self.category_btn = ttk.Button(source_actions, text="微信榜单选书…", command=self._category_button_action)
        self.category_btn.pack(side="left", padx=(6, 0))
        self.douban_btn = ttk.Button(source_actions, text="豆瓣书单匹配…", command=self._douban_button_action)
        self.douban_btn.pack(side="left", padx=(6, 0))
        self.shelf_toggle_btn = ttk.Button(source_actions, text="显示书架", command=self._toggle_shelf)
        self.shelf_toggle_btn.pack(side="left", padx=(6, 0))
        self.list_btn = ttk.Button(source_actions, text="读取目录", command=lambda: self._start_job(True))
        self.list_btn.pack(side="left", padx=(6, 0))
        self.history_btn = ttk.Button(source_actions, text="历史记录", command=self._open_history_window)
        self.history_btn.pack(side="left", padx=(6, 0))
        self.saved_results_btn = ttk.Button(source_actions, text="已保存结果…", command=self._open_saved_results_window)
        self.saved_results_btn.pack(side="left", padx=(6, 0))
        self.advanced_toggle_btn = ttk.Button(source_actions, text="高级设置 ▸", command=self._toggle_advanced)
        self.advanced_toggle_btn.pack(side="right")
        self.log_toggle_btn = ttk.Button(source_actions, text="详细日志 ▸", command=self._toggle_log)
        self.log_toggle_btn.pack(side="right", padx=(0, 6))

        # 链接输入框右键菜单：粘贴始终覆盖旧内容。
        self.book_entry_menu = tk.Menu(self.root, tearoff=0)
        self.book_entry_menu.add_command(label="粘贴（覆盖原内容）", command=self._paste_book_link_overwrite)
        self.book_entry_menu.add_separator()
        self.book_entry_menu.add_command(label="复制", command=lambda: self.book_entry.event_generate("<<Copy>>"))
        self.book_entry_menu.add_command(label="剪切", command=lambda: self.book_entry.event_generate("<<Cut>>"))
        self.book_entry_menu.add_command(label="全选", command=self._select_all_book_link)
        self.book_entry.bind("<Button-3>", self._show_book_entry_menu)
        self.book_entry.bind("<Shift-F10>", self._show_book_entry_menu)
        self.book_entry.bind("<Control-v>", self._paste_book_link_overwrite_event)
        self.book_entry.bind("<Control-V>", self._paste_book_link_overwrite_event)
        self.book_entry.bind("<Shift-Insert>", self._paste_book_link_overwrite_event)
        self.book_entry.bind("<Return>", lambda _e: self._add_input_to_queue())

        # ---------- 环境 -------------------------------------------------
        env = ttk.LabelFrame(outer, text="下载环境", padding=8)
        env.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        env.columnconfigure(1, weight=1)
        env.columnconfigure(5, weight=1)
        ttk.Label(env, text="Cookie").grid(row=0, column=0, sticky="w")
        ttk.Entry(env, textvariable=self.cookie_var).grid(row=0, column=1, sticky="ew", padx=(6, 6))
        ttk.Button(env, text="浏览…", command=self._browse_cookie).grid(row=0, column=2)
        ttk.Button(env, text="粘贴…", command=self._paste_cookie_dialog).grid(row=0, column=3, padx=(6, 12))
        ttk.Label(env, text="输出目录").grid(row=0, column=4, sticky="w")
        ttk.Entry(env, textvariable=self.out_var).grid(row=0, column=5, sticky="ew", padx=(6, 6))
        ttk.Button(env, text="浏览…", command=self._browse_out).grid(row=0, column=6)
        ttk.Button(env, text="打开", command=self._open_out).grid(row=0, column=7, padx=(6, 0))
        self.clipboard_watch_btn = ttk.Checkbutton(
            env, text="剪贴板自动探测", variable=self.clipboard_watch_var,
            command=self._on_clipboard_watch_toggle)
        self.clipboard_watch_btn.grid(row=1, column=0, columnspan=2, sticky="w", pady=(7, 0))
        ttk.Label(env, textvariable=self.clipboard_watch_status_var).grid(
            row=1, column=2, columnspan=6, sticky="w", pady=(7, 0))

        # ---------- 高级设置（默认折叠） ---------------------------------
        self.advanced_frame = ttk.LabelFrame(outer, text="高级下载设置", padding=8)
        self.advanced_frame.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        opts = self.advanced_frame
        for i in range(8):
            opts.columnconfigure(i, weight=0)
        opts.columnconfigure(7, weight=1)
        ttk.Label(opts, text="跳过前").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(opts, from_=0, to=99999, width=7, textvariable=self.skip_var).grid(row=0, column=1, padx=(4, 12))
        ttk.Label(opts, text="只取前").grid(row=0, column=2, sticky="w")
        ttk.Spinbox(opts, from_=0, to=99999, width=7, textvariable=self.limit_var).grid(row=0, column=3, padx=(4, 12))
        ttk.Label(opts, text="分片间隔(s)").grid(row=0, column=4, sticky="w")
        ttk.Entry(opts, width=7, textvariable=self.sleep_var).grid(row=0, column=5, padx=(4, 12))
        ttk.Label(opts, text="章节间隔(s)").grid(row=0, column=6, sticky="w")
        ttk.Entry(opts, width=7, textvariable=self.chapter_sleep_var).grid(row=0, column=7, sticky="w", padx=(4, 0))
        ttk.Checkbutton(opts, text="全部重下（忽略断点）", variable=self.fresh_var).grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(opts, text="跳过 Cookie 续期", variable=self.no_renew_var).grid(row=1, column=2, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(opts, text="保留 .resume 工作区", variable=self.keep_workspace_var).grid(row=1, column=4, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(opts, text="导出 meta.json", variable=self.dump_meta_var).grid(row=1, column=6, columnspan=2, sticky="w", pady=(8, 0))
        if not self.advanced_visible:
            self.advanced_frame.grid_remove()
        else:
            self.advanced_toggle_btn.configure(text="高级设置 ▾")

        # ---------- 当前任务 ---------------------------------------------
        current = ttk.LabelFrame(outer, text="当前任务", padding=(10, 7))
        current.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        current.columnconfigure(0, weight=1)
        ttk.Label(current, textvariable=self.current_book_var,
                  font=("Microsoft YaHei UI", 14, "bold"), anchor="w").grid(row=0, column=0, sticky="ew")
        ttk.Label(current, textvariable=self.batch_stats_var,
                  font=("Microsoft YaHei UI", 10, "bold"), anchor="e").grid(row=0, column=1, sticky="e", padx=(12, 0))

        # ---------- 下载队列：界面主体 -----------------------------------
        qframe = ttk.LabelFrame(outer, text="下载队列（自动保存，重启后继续保留）", padding=6)
        qframe.grid(row=5, column=0, sticky="nsew", pady=(0, 8))
        qframe.columnconfigure(0, weight=0)
        qframe.columnconfigure(1, weight=1)
        qframe.rowconfigure(0, weight=1)

        # v4.16：左侧可折叠“当前下载章节详情”，默认隐藏。
        self.download_detail_frame = ttk.LabelFrame(qframe, text="当前下载详情", padding=6)
        self.download_detail_frame.grid(row=0, column=0, sticky="nsw", padx=(0, 7))
        self.download_detail_frame.configure(width=330)
        self.download_detail_frame.grid_propagate(False)
        self.download_detail_frame.columnconfigure(0, weight=1)
        self.download_detail_frame.rowconfigure(2, weight=1)
        ttk.Label(self.download_detail_frame, textvariable=self.download_detail_summary_var,
                  wraplength=305, font=("Microsoft YaHei UI", 9, "bold")).grid(row=0, column=0, sticky="ew", pady=(0, 5))
        detail_tools = ttk.Frame(self.download_detail_frame)
        detail_tools.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(detail_tools, text="显示").pack(side="left")
        detail_filter = ttk.Combobox(
            detail_tools, textvariable=self.download_detail_filter_var,
            values=("全部", "当前", "已完成", "失败/跳过"), state="readonly", width=10)
        detail_filter.pack(side="left", padx=(4, 8))
        detail_filter.bind("<<ComboboxSelected>>", lambda _e: self._refresh_download_detail_tree())
        ttk.Checkbutton(detail_tools, text="自动跟随", variable=self.download_detail_follow_var).pack(side="left")
        self.download_detail_tree = ttk.Treeview(
            self.download_detail_frame, columns=("index", "status", "chapter"),
            show="headings", height=12, selectmode="browse")
        self.download_detail_tree.heading("index", text="#")
        self.download_detail_tree.heading("status", text="状态")
        self.download_detail_tree.heading("chapter", text="章节")
        self.download_detail_tree.column("index", width=45, stretch=False, anchor="center")
        self.download_detail_tree.column("status", width=78, stretch=False, anchor="center")
        self.download_detail_tree.column("chapter", width=195, stretch=True)
        detail_sb = ttk.Scrollbar(self.download_detail_frame, orient="vertical", command=self.download_detail_tree.yview)
        self.download_detail_tree.configure(yscrollcommand=detail_sb.set)
        self.download_detail_tree.grid(row=2, column=0, sticky="nsew")
        detail_sb.grid(row=2, column=1, sticky="ns")
        self.download_detail_frame.grid_remove()

        qtree_box = ttk.Frame(qframe)
        qtree_box.grid(row=0, column=1, sticky="nsew")
        qtree_box.columnconfigure(0, weight=1)
        qtree_box.rowconfigure(0, weight=1)
        self.download_queue_tree = ttk.Treeview(
            qtree_box, columns=("status", "title", "bookid", "source", "detail"),
            show="headings", height=11, selectmode="extended")
        self.download_queue_tree.heading("status", text="状态")
        self.download_queue_tree.heading("title", text="书名")
        self.download_queue_tree.heading("bookid", text="bookId")
        self.download_queue_tree.heading("source", text="来源")
        self.download_queue_tree.heading("detail", text="状态详情")
        self.download_queue_tree.column("status", width=105, minwidth=90, stretch=False, anchor="center")
        self.download_queue_tree.column("title", width=500, minwidth=250, stretch=True)
        self.download_queue_tree.column("bookid", width=140, minwidth=100, stretch=False)
        self.download_queue_tree.column("source", width=160, minwidth=100, stretch=True)
        self.download_queue_tree.column("detail", width=210, minwidth=120, stretch=True)
        qsb = ttk.Scrollbar(qtree_box, orient="vertical", command=self.download_queue_tree.yview)
        self.download_queue_tree.configure(yscrollcommand=qsb.set)
        self.download_queue_tree.grid(row=0, column=0, sticky="nsew")
        qsb.grid(row=0, column=1, sticky="ns")

        qtools = ttk.Frame(qframe)
        qtools.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        ttk.Label(qtools, textvariable=self.download_queue_status_var,
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        self.queue_start_btn = ttk.Button(qtools, text="开始队列", command=self._start_persistent_queue)
        self.queue_start_btn.pack(side="right")
        self.retry_batch_btn = ttk.Button(qtools, text="重试失败", command=self._retry_failed_batch)
        self.retry_batch_btn.pack(side="right", padx=6)
        self.queue_remove_btn = ttk.Button(qtools, text="删除所选", command=self._remove_selected_queue_tasks)
        self.queue_remove_btn.pack(side="right")
        self.queue_clear_btn = ttk.Button(qtools, text="清理已完成", command=self._clear_completed_queue_tasks)
        self.queue_clear_btn.pack(side="right", padx=6)
        self.queue_clear_all_btn = ttk.Button(qtools, text="清空队列", command=self._clear_all_queue_tasks)
        self.queue_clear_all_btn.pack(side="right", padx=(0, 6))
        self.download_queue_tree.bind("<Control-a>", self._select_all_queue_tasks)
        self.download_queue_tree.bind("<Control-A>", self._select_all_queue_tasks)
        self.download_queue_tree.bind("<Button-3>", self._queue_context_right_click)
        self.download_queue_tree.bind("<Shift-F10>", self._queue_context_right_click)
        self.queue_context_menu = tk.Menu(self.root, tearoff=0)
        self.queue_context_menu.add_command(label="从队列剔除", command=self._exclude_selected_queue_tasks)
        self.queue_context_menu.add_command(label="复制书名", command=self._copy_selected_queue_titles)

        # ---------- 进度与运行控制 ---------------------------------------
        control = ttk.Frame(outer)
        control.grid(row=6, column=0, sticky="ew", pady=(0, 8))
        control.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(control, variable=self.progress_var, maximum=100)
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(control, textvariable=self.status_var, width=26, anchor="e").grid(row=0, column=1, padx=(10, 8))
        self.download_detail_toggle_btn = ttk.Button(control, text="下载详情 ▸", command=self._toggle_download_detail)
        self.download_detail_toggle_btn.grid(row=0, column=2, padx=(0, 6))
        self.pause_btn = ttk.Button(control, text="暂停", command=self._pause_resume_job, state="disabled")
        self.pause_btn.grid(row=0, column=3, padx=(0, 6))
        self.skip_btn = ttk.Button(control, text="跳过当前", command=self._skip_current_job, state="disabled")
        self.skip_btn.grid(row=0, column=4, padx=(0, 6))
        self.stop_btn = ttk.Button(control, text="停止全部", command=self._stop_job, state="disabled")
        self.stop_btn.grid(row=0, column=5)

        # ---------- 详细日志（默认折叠） ---------------------------------
        self.logframe = ttk.LabelFrame(outer, text="详细运行日志", padding=4)
        self.logframe.grid(row=8, column=0, sticky="nsew", pady=(0, 8))
        self.logframe.rowconfigure(0, weight=1)
        self.logframe.columnconfigure(0, weight=1)
        self.log = tk.Text(self.logframe, wrap="word", font=("Consolas", 11), undo=False, height=10)
        self.log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(self.logframe, orient="vertical", command=self.log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log.configure(yscrollcommand=sb.set)
        logtools = ttk.Frame(self.logframe)
        logtools.grid(row=1, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(logtools, text="清空日志", command=self._clear_log).pack(side="right")
        ttk.Button(logtools, text="打开 EPUB", command=self._open_last_epub).pack(side="right", padx=(0, 6))
        if not self.log_visible:
            self.logframe.grid_remove()
        else:
            self.log_toggle_btn.configure(text="详细日志 ▾")

        # ---------- 用户书架（默认隐藏） ---------------------------------
        self.shelf_frame = ttk.LabelFrame(outer, text="我的书架（Ctrl / Shift 多选）", padding=8)
        self.shelf_frame.grid(row=9, column=0, sticky="nsew", pady=(0, 8))
        self.shelf_frame.columnconfigure(2, weight=1)
        self.shelf_frame.rowconfigure(1, weight=1)
        shelf_actions = ttk.Frame(self.shelf_frame)
        shelf_actions.grid(row=0, column=0, sticky="w", padx=(0, 8), pady=(0, 6))
        self.shelf_btn = ttk.Button(shelf_actions, text="读取书架", command=self._load_shelf)
        self.shelf_btn.pack(side="left")
        self.shelf_batch_btn = ttk.Button(shelf_actions, text="加入/下载所选", command=self._batch_download_shelf_selection)
        self.shelf_batch_btn.pack(side="left", padx=(6, 0))
        ttk.Label(self.shelf_frame, text="筛选").grid(row=0, column=1, sticky="e", padx=(0, 6), pady=(0, 6))
        shelf_filter = ttk.Entry(self.shelf_frame, textvariable=self.shelf_filter_var, width=30)
        shelf_filter.grid(row=0, column=2, sticky="ew", pady=(0, 6))
        ttk.Label(self.shelf_frame, textvariable=self.shelf_status_var, anchor="e").grid(
            row=0, column=3, sticky="e", padx=(12, 0), pady=(0, 6))
        tree_frame = ttk.Frame(self.shelf_frame)
        tree_frame.grid(row=1, column=0, columnspan=4, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        self.shelf_tree = ttk.Treeview(
            tree_frame, columns=("author", "section", "category", "bookid"),
            show="tree headings", height=7, selectmode="extended")
        self.shelf_tree.heading("#0", text="书名")
        self.shelf_tree.heading("author", text="作者")
        self.shelf_tree.heading("section", text="位置")
        self.shelf_tree.heading("category", text="分类")
        self.shelf_tree.heading("bookid", text="bookId")
        self.shelf_tree.column("#0", width=430, minwidth=220, stretch=True)
        self.shelf_tree.column("author", width=210, minwidth=120, stretch=True)
        self.shelf_tree.column("section", width=90, minwidth=70, stretch=False, anchor="center")
        self.shelf_tree.column("category", width=150, minwidth=90, stretch=True)
        self.shelf_tree.column("bookid", width=130, minwidth=90, stretch=False)
        shelf_sb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.shelf_tree.yview)
        self.shelf_tree.configure(yscrollcommand=shelf_sb.set)
        self.shelf_tree.grid(row=0, column=0, sticky="nsew")
        shelf_sb.grid(row=0, column=1, sticky="ns")
        self.shelf_filter_var.trace_add("write", lambda *_: self._refresh_shelf_tree())
        self.shelf_tree.bind("<Button-3>", self._on_shelf_right_click)
        self.shelf_tree.bind("<Double-Button-1>", self._on_shelf_double_click)
        self.shelf_menu = tk.Menu(self.root, tearoff=0)
        self.shelf_menu.add_command(label="下载这本书", command=lambda: self._shelf_action("download"))
        self.shelf_menu.add_command(label="批量下载所选书籍", command=self._batch_download_shelf_selection)
        self.shelf_menu.add_command(label="读取这本书的目录", command=lambda: self._shelf_action("list"))
        self.shelf_menu.add_separator()
        self.shelf_menu.add_command(label="填入上方书籍 ID", command=lambda: self._shelf_action("fill"))
        self.shelf_context_item = ""
        self.shelf_frame.grid_remove()

        hint = "支持微信读书单本/榜单与豆瓣系列、豆列、Top250/热门榜单匹配；匹配后的书统一进入持久化下载队列。"
        ttk.Label(outer, text=hint).grid(row=10, column=0, sticky="w", pady=(2, 0))

    def _add_input_to_queue(self) -> None:
        """把主输入框中的单本/多本加入统一队列；分类页进入选书流程。"""
        from tkinter import messagebox
        raw = self.book_var.get().strip()
        if not raw:
            messagebox.showinfo("没有输入", "请先输入微信读书 bookId/Reader/榜单链接，或豆瓣图书书单链接。")
            return
        douban_url = _normalize_douban_booklist_url(raw)
        if douban_url:
            self._start_douban_fetch(douban_url)
            return
        category_url = _normalize_category_url(raw)
        if category_url:
            self._start_category_fetch(category_url)
            return
        refs, invalid = _parse_batch_book_refs(raw)
        if not refs:
            messagebox.showwarning("无法识别", "没有解析到有效的微信读书 bookId / Reader 链接。")
            return
        added = self._enqueue_download_refs(refs, source="单本输入")
        if added:
            self._append_log("[queue] 已从输入框加入 %d 本。\n" % len(added))
            self.status_var.set("已加入队列 %d 本" % len(added))
        else:
            self.status_var.set("这些书已在队列中")
        if invalid:
            self._append_log("[queue] 已忽略 %d 条无法识别的输入。\n" % len(invalid))

    def _toggle_advanced(self) -> None:
        self.advanced_visible = not bool(getattr(self, "advanced_visible", False))
        if self.advanced_visible:
            self.advanced_frame.grid()
            self.advanced_toggle_btn.configure(text="高级设置 ▾")
        else:
            self.advanced_frame.grid_remove()
            self.advanced_toggle_btn.configure(text="高级设置 ▸")
        self._save_settings()

    def _toggle_log(self) -> None:
        self.log_visible = not bool(getattr(self, "log_visible", False))
        if self.log_visible:
            self.logframe.grid()
            self.log_toggle_btn.configure(text="详细日志 ▾")
        else:
            self.logframe.grid_remove()
            self.log_toggle_btn.configure(text="详细日志 ▸")
        self._save_settings()

    def _pause_resume_job(self) -> None:
        """真正暂停/继续后台任务；在下一个安全检查点生效。"""
        if not (self.worker and self.worker.is_alive()):
            return
        if self.paused:
            self.pause_event.clear()
            self.paused = False
            self.pause_btn.configure(text="暂停")
            self.status_var.set("继续下载中…")
            self._append_log("[control] 已继续下载。\n")
        else:
            self.pause_event.set()
            self.paused = True
            self.pause_btn.configure(text="继续")
            self.status_var.set("正在暂停…")
            self._append_log("[control] 已请求暂停；当前网络请求结束后在安全检查点暂停。\n")

    def _skip_current_job(self) -> None:
        """只跳过当前书，保留其断点并继续队列下一本。"""
        from tkinter import messagebox
        if not (self.worker and self.worker.is_alive()) or not self.batch_mode:
            messagebox.showinfo("当前不可跳过", "当前没有正在运行的下载队列。")
            return
        if not self.current_book_id:
            messagebox.showinfo("尚未开始当前书", "队列正在切换任务，请稍后再试。")
            return
        # 若处于暂停，先放行后台线程，使 SkipCurrentBook 能在检查点抛出。
        self.pause_event.clear()
        self.paused = False
        self.pause_btn.configure(text="暂停")
        self.skip_event.set()
        self.status_var.set("正在跳过当前书…")
        self._append_log("[control] 已请求跳过当前书：%s；将保留 .resume 并继续下一本。\n" % self.current_book_id)

    def _open_history_window(self) -> None:
        """显示持久化下载历史，可将历史项目重新加入队列。"""
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        win = tk.Toplevel(self.root)
        win.title("下载历史 - WeReadDownloader")
        win.geometry("1050x620")
        win.minsize(820, 480)
        win.transient(self.root)
        _apply_window_icon(win)
        frm = ttk.Frame(win, padding=10)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(0, weight=1)
        tree = ttk.Treeview(
            frm, columns=("time", "status", "title", "bookid", "source", "detail"),
            show="headings", selectmode="extended")
        for key, label, width in (
            ("time", "时间", 145), ("status", "结果", 90), ("title", "书名", 280),
            ("bookid", "bookId", 130), ("source", "来源", 150), ("detail", "详情", 230)):
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=80, stretch=(key in ("title", "detail")))
        sb = ttk.Scrollbar(frm, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=sb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        sb.grid(row=0, column=1, sticky="ns")

        iid_map: Dict[str, Dict[str, Any]] = {}
        def refresh():
            for iid in tree.get_children(""):
                tree.delete(iid)
            iid_map.clear()
            rows = list(reversed(self.download_history.items))
            for i, row in enumerate(rows):
                iid = "hist_%05d" % i
                iid_map[iid] = row
                ts = int(row.get("time") or 0)
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""
                status = self._queue_status_text(str(row.get("status") or ""))
                detail = str(row.get("error") or "")
                if not detail and row.get("code") not in (None, 0):
                    detail = "code=%s" % row.get("code")
                tree.insert("", "end", iid=iid, values=(
                    when, status, str(row.get("title") or "（未知书名）"),
                    str(row.get("book_id") or ""), str(row.get("source") or ""), detail))

        def requeue_selected():
            sel = list(tree.selection())
            if not sel:
                messagebox.showinfo("未选择", "请先选择要重新加入下载队列的历史项目。", parent=win)
                return
            refs = []
            title_map = {}
            for iid in sel:
                row = iid_map.get(iid) or {}
                bid = str(row.get("book_id") or "")
                if bid:
                    refs.append(bid)
                    title_map[bid] = str(row.get("title") or "")
            self._enqueue_download_refs(
                refs, source="历史记录重新加入", title_map=title_map,
                reactivate_completed=True)
            self._append_log("[history] 已从历史记录重新加入 %d 本。\n" % len(refs))
            messagebox.showinfo("已加入", "已重新加入下载队列：%d 本。" % len(refs), parent=win)

        def clear_history():
            if not messagebox.askyesno("清空历史", "确认清空全部下载历史吗？\n不会删除 EPUB 或下载队列。", parent=win):
                return
            self.download_history.clear()
            refresh()

        tools = ttk.Frame(frm)
        tools.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(tools, text="历史记录最多保留最近 %d 条" % self.download_history.max_items).pack(side="left")
        ttk.Button(tools, text="关闭", command=win.destroy).pack(side="right")
        ttk.Button(tools, text="清空历史", command=clear_history).pack(side="right", padx=6)
        ttk.Button(tools, text="重新加入队列", command=requeue_selected).pack(side="right")
        refresh()

    def _open_saved_results_window(self) -> None:
        """保存结果工作台：左侧结果库，右侧实时预览；可直接入队或更新来源。"""
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        try:
            if self._saved_results_window is not None and self._saved_results_window.winfo_exists():
                self._saved_results_window.lift()
                self._saved_results_window.focus_force()
                return
        except Exception:
            pass

        win = tk.Toplevel(self.root)
        self._saved_results_window = win
        win.title("已保存的榜单 / 书单结果")
        win.geometry("1380x720")
        win.minsize(980, 540)
        win.transient(self.root)
        _apply_window_icon(win)

        def close():
            self._saved_results_window = None
            self._saved_results_refresh = None
            win.destroy()
        win.protocol("WM_DELETE_WINDOW", close)

        outer = ttk.Frame(win, padding=10)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(0, weight=1)
        pane = ttk.Panedwindow(outer, orient="horizontal")
        pane.grid(row=0, column=0, sticky="nsew")

        # ---------- 左：保存结果列表 ---------------------------------
        left = ttk.LabelFrame(pane, text="已保存结果", padding=6)
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        pane.add(left, weight=2)
        tree = ttk.Treeview(
            left, columns=("type", "time", "title", "count", "strategy"),
            show="headings", selectmode="extended")
        for key, label, width in (
            ("type", "类型", 135), ("time", "保存时间", 125), ("title", "名称", 245),
            ("count", "数量", 60), ("strategy", "匹配策略", 100)):
            tree.heading(key, text=label)
            tree.column(key, width=width, minwidth=55, stretch=(key == "title"))
        lsb = ttk.Scrollbar(left, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=lsb.set)
        tree.grid(row=0, column=0, sticky="nsew")
        lsb.grid(row=0, column=1, sticky="ns")
        row_map: Dict[str, Dict[str, Any]] = {}

        # ---------- 右：选中保存结果的条目预览 ------------------------
        right = ttk.LabelFrame(pane, text="结果预览（右键可加入下载队列）", padding=6)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(2, weight=1)
        pane.add(right, weight=3)
        preview_title_var = tk.StringVar(value="左键选择一个保存结果以预览")
        preview_meta_var = tk.StringVar(value="")
        ttk.Label(right, textvariable=preview_title_var,
                  font=("Microsoft YaHei UI", 11, "bold")).grid(row=0, column=0, sticky="ew")
        ttk.Label(right, textvariable=preview_meta_var, wraplength=760).grid(
            row=1, column=0, sticky="ew", pady=(2, 6))
        preview_tree = ttk.Treeview(
            right, columns=("state", "title", "author", "bookid", "extra"),
            show="headings", selectmode="extended")
        for key, label, width in (
            ("state", "状态/序号", 105), ("title", "书名", 290), ("author", "作者", 210),
            ("bookid", "bookId", 105), ("extra", "附加信息", 130)):
            preview_tree.heading(key, text=label)
            preview_tree.column(key, width=width, minwidth=70, stretch=(key in ("title", "author")))
        psb = ttk.Scrollbar(right, orient="vertical", command=preview_tree.yview)
        preview_tree.configure(yscrollcommand=psb.set)
        preview_tree.grid(row=2, column=0, sticky="nsew")
        psb.grid(row=2, column=1, sticky="ns")
        preview_rows: Dict[str, Dict[str, Any]] = {}
        preview_obj: Dict[str, Any] = {}

        def refresh(preserve_path: str = ""):
            current_path = preserve_path
            if not current_path:
                sel = tree.selection()
                if sel:
                    current_path = str((row_map.get(sel[0]) or {}).get("path") or "")
            tree.delete(*tree.get_children(""))
            row_map.clear()
            select_iid = ""
            for i, row in enumerate(self.saved_results.list()):
                iid = "saved_%04d" % i
                row_map[iid] = row
                ts = int(row.get("saved_at") or 0)
                when = time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else ""
                mode = str((row.get("options") or {}).get("mode") or "")
                strategy = _douban_match_profile_label(mode) if mode else "—"
                tree.insert("", "end", iid=iid, values=(
                    row.get("type_label") or row.get("kind") or "", when,
                    row.get("title") or "", row.get("count") or 0, strategy))
                if current_path and str(row.get("path") or "") == current_path:
                    select_iid = iid
            if select_iid:
                tree.selection_set(select_iid)
                tree.focus(select_iid)
                tree.see(select_iid)
                load_preview(select_iid)
            elif tree.get_children(""):
                first = tree.get_children("")[0]
                tree.selection_set(first)
                tree.focus(first)
                load_preview(first)
            else:
                preview_tree.delete(*preview_tree.get_children(""))
                preview_rows.clear()
                preview_title_var.set("尚无保存结果")
                preview_meta_var.set("")

        def focused_saved_row() -> Dict[str, Any]:
            sel = tree.selection()
            iid = tree.focus() or (sel[0] if sel else "")
            return row_map.get(iid) or {}

        def load_saved_obj(row: Dict[str, Any]) -> Optional[Dict[str, Any]]:
            path = str(row.get("path") or "")
            if not path:
                return None
            try:
                return self.saved_results.load(path)
            except Exception as exc:
                messagebox.showerror("打开失败", str(exc), parent=win)
                return None

        def load_preview(iid: str = ""):
            nonlocal preview_obj
            if not iid:
                row = focused_saved_row()
            else:
                row = row_map.get(iid) or {}
            obj = load_saved_obj(row)
            if obj is None:
                return
            preview_obj = obj
            preview_tree.delete(*preview_tree.get_children(""))
            preview_rows.clear()
            kind = str(obj.get("kind") or "")
            data = list(obj.get("data") or [])
            title = str(obj.get("title") or row.get("title") or "保存结果")
            url = str(obj.get("source_url") or "")
            preview_title_var.set("%s · %d 项" % (title, len(data)))
            preview_meta_var.set(url)
            for idx, item in enumerate(data, 1):
                iid2 = "pv_%05d" % idx
                preview_rows[iid2] = item
                if kind == "douban_match":
                    state = str(item.get("match_label") or item.get("match_status") or "")
                    book_title = str(item.get("weread_title") or item.get("title") or "")
                    author = str(item.get("weread_author") or item.get("author") or "")
                    bid = str(item.get("weread_book_id") or "")
                    score = item.get("match_score")
                    readability = str(item.get("readability_label") or "")
                    extra = (("%.1f" % float(score)) if score not in (None, "") else "")
                    if readability:
                        extra = (extra + " / " if extra else "") + readability
                else:
                    state = "#%s" % str(item.get("rank") or idx)
                    book_title = str(item.get("title") or "")
                    author = str(item.get("author") or "")
                    bid = str(item.get("book_id") or "")
                    extra = ""
                preview_tree.insert("", "end", iid=iid2, values=(state, book_title, author, bid, extra))

        def open_selected(_event=None):
            row = focused_saved_row()
            obj = load_saved_obj(row)
            if obj is None:
                return
            kind = str(obj.get("kind") or "")
            data = list(obj.get("data") or [])
            title = str(obj.get("title") or "已保存结果")
            url = str(obj.get("source_url") or "")
            meta = dict(obj.get("meta") if isinstance(obj.get("meta"), dict) else {})
            meta["open_origin"] = "saved"
            options = obj.get("options") if isinstance(obj.get("options"), dict) else {}
            if kind == "douban_match":
                if _douban_match_cache_stale(meta):
                    self._append_log("[results] 旧豆瓣缓存需要按 v4.16 精确书名优先规则重新匹配：%s。\n" % title)
                    self._start_douban_rematch(url, title, data, options, meta)
                else:
                    self._show_douban_match_selector(url, title, data, meta, match_options=options)
            elif kind == "weread_category":
                if _category_cache_needs_refresh(data, meta):
                    try:
                        self.saved_results.delete(str(row.get("path") or ""))
                    except Exception:
                        pass
                    refresh()
                    self._start_category_fetch(url, origin="saved_cache_upgrade")
                else:
                    self._show_category_selector(url, title, data, meta)
            else:
                messagebox.showwarning("不支持", "未知保存结果类型：%s" % kind, parent=win)

        def update_saved_result():
            row = focused_saved_row()
            obj = load_saved_obj(row)
            if obj is None:
                return
            kind = str(obj.get("kind") or "")
            url = str(obj.get("source_url") or "")
            title = str(obj.get("title") or row.get("title") or "保存结果")
            if not url:
                messagebox.showwarning("没有来源地址", "当前保存结果没有可更新的来源地址。", parent=win)
                return
            if kind == "douban_match":
                if self._aux_running("douban"):
                    messagebox.showinfo("正在更新", "已有豆瓣匹配任务正在后台运行。", parent=win)
                    return
                saved_options = obj.get("options") if isinstance(obj.get("options"), dict) else {}
                if saved_options:
                    self._apply_douban_match_options(saved_options)
                self._append_log("[results] 更新豆瓣保存结果：%s（沿用原匹配策略）。\n" % title)
                self._start_douban_fetch(url, origin="saved_update")
            elif kind == "weread_category":
                if self._aux_running("category"):
                    messagebox.showinfo("正在更新", "已有微信榜单/分类更新任务正在后台运行。", parent=win)
                    return
                self._append_log("[results] 更新微信榜单/分类保存结果：%s\n" % title)
                self._start_category_fetch(url, origin="saved_update")
            else:
                messagebox.showwarning("不支持", "未知保存结果类型：%s" % kind, parent=win)

        def delete_selected():
            sel = list(tree.selection())
            if not sel:
                return
            if not messagebox.askyesno("删除保存结果", "确认删除所选 %d 条保存结果吗？" % len(sel), parent=win):
                return
            removed = 0
            for iid in sel:
                row = row_map.get(iid) or {}
                if self.saved_results.delete(str(row.get("path") or "")):
                    removed += 1
            refresh()
            self._append_log("[results] 已删除 %d 条保存结果。\n" % removed)

        def selected_preview_rows() -> List[Dict[str, Any]]:
            rows = []
            for iid in preview_tree.selection():
                row = preview_rows.get(iid)
                if row:
                    rows.append(row)
            return rows

        def enqueue_preview_selection():
            rows = selected_preview_rows()
            if not rows:
                return
            kind = str(preview_obj.get("kind") or "")
            title_map: Dict[str, str] = {}
            refs: List[str] = []
            for row in rows:
                if kind == "douban_match":
                    bid = str(row.get("weread_book_id") or "").strip()
                    title = str(row.get("weread_title") or row.get("title") or "").strip()
                else:
                    bid = str(row.get("book_id") or "").strip()
                    title = str(row.get("title") or "").strip()
                if bid.isdigit():
                    refs.append(bid)
                    title_map[bid] = title
            refs = list(dict.fromkeys(refs))
            if not refs:
                messagebox.showinfo("没有可下载条目", "当前选择中没有有效的微信读书 bookId。", parent=win)
                return
            source_title = str(preview_obj.get("title") or "保存结果")
            added = self._enqueue_download_refs(refs, source="保存结果：%s" % source_title, title_map=title_map)
            messagebox.showinfo(
                "已加入下载队列",
                "选择 %d 本；新增 %d 本；重复/已存在 %d 本。\n当前保存结果窗口保持打开。" %
                (len(refs), len(added), max(0, len(refs) - len(added))), parent=win)

        def copy_preview_titles():
            rows = selected_preview_rows()
            if not rows:
                return
            kind = str(preview_obj.get("kind") or "")
            titles = []
            for row in rows:
                title = str((row.get("weread_title") if kind == "douban_match" else row.get("title")) or row.get("title") or "").strip()
                if title:
                    titles.append(title)
            if titles:
                self.root.clipboard_clear()
                self.root.clipboard_append("\n".join(titles))
                self.root.update_idletasks()

        def on_preview_right(event):
            iid = preview_tree.identify_row(event.y)
            if not iid:
                return "break"
            selected = set(preview_tree.selection())
            if iid not in selected:
                preview_tree.selection_set(iid)
            preview_tree.focus(iid)
            count = len(preview_tree.selection())
            try:
                preview_menu.entryconfigure(0, label="加入下载队列（%d 项）" % count)
                preview_menu.entryconfigure(1, label="复制书名（%d 项）" % count)
                preview_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    preview_menu.grab_release()
                except Exception:
                    pass
            return "break"

        preview_menu = tk.Menu(win, tearoff=0)
        preview_menu.add_command(label="加入下载队列", command=enqueue_preview_selection)
        preview_menu.add_command(label="复制书名", command=copy_preview_titles)
        preview_tree.bind("<Button-3>", on_preview_right)
        preview_tree.bind("<Shift-F10>", on_preview_right)
        preview_tree.bind("<Control-a>", lambda _e: (preview_tree.selection_set(preview_tree.get_children("")), "break")[1])
        preview_tree.bind("<Control-A>", lambda _e: (preview_tree.selection_set(preview_tree.get_children("")), "break")[1])

        def on_saved_right(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return "break"
            if iid not in set(tree.selection()):
                tree.selection_set(iid)
            tree.focus(iid)
            load_preview(iid)
            try:
                saved_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    saved_menu.grab_release()
                except Exception:
                    pass
            return "break"

        saved_menu = tk.Menu(win, tearoff=0)
        saved_menu.add_command(label="更新此书单 / 书榜", command=update_saved_result)
        saved_menu.add_command(label="打开完整结果", command=open_selected)
        saved_menu.add_separator()
        saved_menu.add_command(label="删除此保存结果", command=delete_selected)

        def on_saved_select(_event=None):
            iid = tree.focus() or (tree.selection()[0] if tree.selection() else "")
            if iid:
                load_preview(iid)

        tree.bind("<<TreeviewSelect>>", on_saved_select)
        tree.bind("<Double-1>", open_selected)
        tree.bind("<Button-3>", on_saved_right)
        tree.bind("<Shift-F10>", on_saved_right)
        tree.bind("<Control-a>", lambda _e: (tree.selection_set(tree.get_children("")), "break")[1])
        tree.bind("<Control-A>", lambda _e: (tree.selection_set(tree.get_children("")), "break")[1])

        tools = ttk.Frame(outer)
        tools.grid(row=1, column=0, sticky="ew", pady=(8, 0))
        ttk.Label(tools, text="左键选择保存结果即可在右侧预览；右键左侧可更新来源，右键右侧书目可加入下载队列。" ).pack(side="left")
        ttk.Button(tools, text="关闭", command=close).pack(side="right")
        ttk.Button(tools, text="删除所选", command=delete_selected).pack(side="right", padx=6)
        ttk.Button(tools, text="更新所选", command=update_saved_result).pack(side="right", padx=(0, 6))
        ttk.Button(tools, text="打开完整结果", command=open_selected).pack(side="right", padx=(0, 6))

        self._saved_results_refresh = refresh
        refresh()


    def _paste_book_link_overwrite(self) -> None:
        """从剪贴板粘贴书籍链接/ID，并无条件覆盖输入框旧内容。"""
        try:
            value = self.root.clipboard_get().strip()
        except Exception:
            value = ""
        if not value:
            return
        self.book_var.set(value)
        try:
            self.book_entry.icursor("end")
            self.book_entry.selection_clear()
            self.book_entry.focus_set()
        except Exception:
            pass

    def _paste_book_link_overwrite_event(self, _event=None):
        self._paste_book_link_overwrite()
        return "break"

    def _select_all_book_link(self) -> None:
        try:
            self.book_entry.focus_set()
            self.book_entry.selection_range(0, "end")
            self.book_entry.icursor("end")
        except Exception:
            pass

    def _show_book_entry_menu(self, event) -> str:
        try:
            self.book_entry.focus_set()
            self.book_entry_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.book_entry_menu.grab_release()
            except Exception:
                pass
        return "break"

    def _toggle_shelf(self) -> None:
        self.shelf_visible = not self.shelf_visible
        if self.shelf_visible:
            self.shelf_frame.grid()
            self.shelf_toggle_btn.configure(text="隐藏书架")
        else:
            self.shelf_frame.grid_remove()
            self.shelf_toggle_btn.configure(text="显示书架")

    def _browse_cookie(self) -> None:
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选择 Netscape Cookie 文件",
            filetypes=[("Cookie 文本", "*.txt"), ("所有文件", "*.*")])
        if p:
            self.cookie_var.set(p)
            self._save_settings()

    def _browse_out(self) -> None:
        from tkinter import filedialog
        p = filedialog.askdirectory(title="选择 EPUB 输出目录", initialdir=self.out_var.get() or _program_dir())
        if p:
            self.out_var.set(p)
            self._save_settings()

    def _paste_cookie_dialog(self) -> None:
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox, filedialog
        win = tk.Toplevel(self.root)
        win.title("粘贴浏览器 Cookie")
        win.geometry("860x430")
        win.transient(self.root)
        win.grab_set()
        frm = ttk.Frame(win, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="粘贴形如  wr_gid=...; wr_skey=...  的 Cookie 字符串：").pack(anchor="w")
        txt = tk.Text(frm, wrap="word", height=12, font=("Microsoft YaHei UI", 12))
        txt.pack(fill="both", expand=True, pady=8)
        try:
            clip = self.root.clipboard_get()
            if "=" in clip:
                txt.insert("1.0", clip)
        except Exception:
            pass

        def save_cookie():
            raw = txt.get("1.0", "end").strip()
            if not raw:
                messagebox.showwarning("Cookie 为空", "请先粘贴 Cookie 字符串。", parent=win)
                return
            default = self.cookie_var.get() or os.path.join(_program_dir(), "weread.qq.com_cookies.txt")
            p = filedialog.asksaveasfilename(
                parent=win, title="保存 Netscape Cookie 文件",
                defaultextension=".txt",
                initialdir=os.path.dirname(default),
                initialfile=os.path.basename(default),
                filetypes=[("Cookie 文本", "*.txt"), ("所有文件", "*.*")])
            if not p:
                return
            try:
                n = _write_netscape_cookie_file(raw, p)
            except Exception as e:
                messagebox.showerror("转换失败", str(e), parent=win)
                return
            self.cookie_var.set(p)
            self._save_settings()
            messagebox.showinfo("已保存", "已转换并保存 %d 个 Cookie。" % n, parent=win)
            win.destroy()

        row = ttk.Frame(frm)
        row.pack(fill="x")
        ttk.Button(row, text="保存为 Netscape Cookie", command=save_cookie).pack(side="right")
        ttk.Button(row, text="取消", command=win.destroy).pack(side="right", padx=8)

    # ---------------------------------------------------------- 用户书架
    def _load_shelf(self) -> None:
        """后台读取用户书架；不改变现有正文下载实现。"""
        import threading
        from tkinter import messagebox
        if self._aux_running("shelf"):
            messagebox.showinfo("正在读取", "书架正在后台读取中，请稍候。")
            return
        cookie = self.cookie_var.get().strip()
        if not cookie or not os.path.isfile(cookie):
            messagebox.showwarning("缺少 Cookie", "请先选择有效的 Netscape Cookie 文件。")
            return
        self.shelf_btn.configure(state="disabled")
        self.shelf_status_var.set("正在后台读取书架…")
        self._append_log("\n[shelf] 正在后台读取用户书架；正文下载不会被暂停。\n")
        self._start_aux_thread("shelf", self._worker_load_shelf, args=(cookie,))

    def _worker_load_shelf(self, cookie: str) -> None:
        try:
            books, stats = fetch_user_bookshelf(cookie)
            self.queue.put(("shelf", {"books": books, "stats": stats}))
        except Exception as exc:
            self.queue.put(("shelf_error", str(exc)))
        finally:
            self.queue.put(("shelf_done", None))

    def _refresh_shelf_tree(self) -> None:
        if not hasattr(self, "shelf_tree"):
            return
        q = self.shelf_filter_var.get().strip().lower()
        self.shelf_tree.delete(*self.shelf_tree.get_children())
        self.shelf_item_map.clear()
        shown = 0
        for book in self.shelf_books:
            hay = " ".join([
                str(book.get("title") or ""), str(book.get("author") or ""),
                str(book.get("category") or ""), str(book.get("book_id") or ""),
                str(book.get("section") or ""),
            ]).lower()
            if q and q not in hay:
                continue
            title = str(book.get("title") or book.get("book_id") or "")
            if not book.get("supported", True):
                title += "  [当前下载器暂不支持]"
            iid = self.shelf_tree.insert(
                "", "end", text=title,
                values=(book.get("author") or "", book.get("section") or "",
                        book.get("category") or "", book.get("book_id") or ""),
            )
            self.shelf_item_map[iid] = book
            shown += 1
        if q:
            self.shelf_status_var.set("筛选显示 %d / %d 本" % (shown, len(self.shelf_books)))

    def _selected_shelf_book(self):
        iid = self.shelf_context_item
        if not iid:
            sel = self.shelf_tree.selection()
            iid = sel[0] if sel else ""
        return self.shelf_item_map.get(iid)

    def _on_shelf_right_click(self, event) -> None:
        iid = self.shelf_tree.identify_row(event.y)
        if not iid:
            return
        # 若右键点在已多选的项目上，保留整个选择集合；否则改为单选当前行。
        if iid not in self.shelf_tree.selection():
            self.shelf_tree.selection_set(iid)
        self.shelf_tree.focus(iid)
        self.shelf_context_item = iid
        try:
            self.shelf_menu.tk_popup(event.x_root, event.y_root)
        finally:
            self.shelf_menu.grab_release()

    def _on_shelf_double_click(self, event) -> None:
        iid = self.shelf_tree.identify_row(event.y)
        if not iid:
            return
        self.shelf_tree.selection_set(iid)
        self.shelf_context_item = iid
        # 双击只填入，不直接下载，避免误触；右键菜单明确执行下载。
        self._shelf_action("fill")

    def _shelf_action(self, action: str) -> None:
        from tkinter import messagebox
        book = self._selected_shelf_book()
        if not book:
            return
        book_id = str(book.get("book_id") or "")
        if action == "fill":
            self.book_var.set(book_id)
            self.status_var.set("已选择《%s》" % (book.get("title") or book_id))
            return
        if not book.get("supported", book_id.isdigit()):
            messagebox.showwarning(
                "暂不支持",
                "《%s》的 bookId=%s 不是数字书籍 ID。\n"
                "当前稳定正文下载流程暂不支持公众号合集/特殊资源。"
                % (book.get("title") or book_id, book_id),
            )
            return
        self.book_var.set(book_id)
        self._append_log("\n[shelf] 已选择《%s》（bookId=%s）\n" % (book.get("title") or book_id, book_id))
        if action == "download":
            self._enqueue_download_refs(
                [book_id], source="书架",
                title_map={book_id: str(book.get("title") or "")})
            if self._download_running():
                self._append_log("[shelf] 《%s》已追加到正在运行的下载队列。\n" % (book.get("title") or book_id))
            else:
                self._start_persistent_queue(source="书架")
        elif action == "list":
            self._start_job(True)

    # ---------------------------------------------------- 统一持久化下载队列 v3.7
    @staticmethod
    def _queue_status_text(status: str) -> str:
        return {
            "queued": "⏳ 待下载",
            "running": "⬇ 下载中",
            "completed": "✓ 已完成",
            "failed": "✗ 失败",
            "stopped": "⏸ 已停止",
        }.get(str(status), str(status))

    def _refresh_download_queue_ui(self) -> None:
        """刷新队列表格与所有依赖队列数量的按钮/状态。"""
        self.batch_pending_refs = self.download_tasks.refs(("queued",))
        tree = getattr(self, "download_queue_tree", None)
        if tree is not None:
            try:
                for iid in tree.get_children(""):
                    tree.delete(iid)
                self.download_queue_item_map.clear()
                for idx, row in enumerate(self.download_tasks.items, 1):
                    iid = "dq_%04d" % idx
                    bid = str(row.get("book_id") or "")
                    self.download_queue_item_map[iid] = bid
                    title = str(row.get("title") or "")
                    if not title:
                        title = "（尚未读取书名）"
                    detail = str(row.get("last_error") or "")
                    if not detail and row.get("last_code") not in (None, 0):
                        detail = "code=%s" % row.get("last_code")
                    tree.insert("", "end", iid=iid, values=(
                        self._queue_status_text(str(row.get("status") or "")),
                        title, bid, str(row.get("source") or ""), detail,
                    ))
            except Exception:
                pass
        counts = self.download_tasks.counts()
        status_text = "下载队列：待下载 %d｜下载中 %d｜失败/停止 %d｜已完成 %d｜总计 %d" % (
            counts.get("queued", 0), counts.get("running", 0),
            counts.get("failed", 0) + counts.get("stopped", 0),
            counts.get("completed", 0), counts.get("total", 0))
        try:
            self.download_queue_status_var.set(status_text)
        except Exception:
            pass
        self._update_batch_button_text()
        if self.clipboard_watch_var.get():
            queued = counts.get("queued", 0)
            self.clipboard_watch_status_var.set(
                "剪贴板：监听中" if not queued else "剪贴板：队列待下载 %d 本" % queued)

    def _enqueue_download_refs(self, refs: List[str], source: str,
                               title_map: Optional[Dict[str, str]] = None,
                               reactivate_completed: bool = False) -> List[str]:
        """所有入口统一调用：加入持久队列并去重。"""
        clean: List[str] = []
        seen = set()
        for ref in refs:
            raw = str(ref or "").strip()
            if not raw:
                continue
            bid = parse_book_ref(raw) or raw
            if not str(bid).isdigit() or str(bid) in seen:
                continue
            clean.append(str(bid))
            seen.add(str(bid))
        before = set(self.download_tasks.refs(("queued",)))
        # 用户显式勾选“全部重下”时，允许把已完成项目重新激活；
        # 否则剪贴板重复复制/重复加入不会让已完成书再次下载。
        reactivate_completed = bool(reactivate_completed or self.fresh_var.get())
        self.download_tasks.add_many(
            clean, title_map=title_map or {}, source=source,
            reactivate_completed=reactivate_completed)
        after = set(self.download_tasks.refs(("queued",)))
        newly_ready = [x for x in clean if x in after and x not in before]
        self._refresh_download_queue_ui()
        # v4.16：即使正文正在下载，新入队任务也后台解析书名，不再长期显示“尚未读取书名”。
        self._schedule_queue_title_resolution(clean)
        return newly_ready

    def _start_persistent_queue(self, source: str = "统一下载队列") -> None:
        """运行持久化队列中所有 queued 项。"""
        from tkinter import messagebox
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在运行", "请等待当前任务结束，或先点击‘停止’。")
            return
        refs = self.download_tasks.refs(("queued",))
        if not refs:
            messagebox.showinfo("队列为空", "当前没有处于“待下载”状态的任务。")
            return
        title_map = {
            str(row.get("book_id")): str(row.get("title") or "")
            for row in self.download_tasks.items if row.get("book_id") in refs
        }
        self._start_batch(refs, source=source, title_map=title_map, queue_managed=True)

    def _copy_selected_queue_titles(self) -> None:
        tree = getattr(self, "download_queue_tree", None)
        if tree is None:
            return
        titles = []
        for iid in tree.selection():
            bid = self.download_queue_item_map.get(iid, "")
            row = self.download_tasks.get(bid) or {}
            title = str(row.get("title") or bid).strip()
            if title:
                titles.append(title)
        if not titles:
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append("\n".join(titles))
            self.root.update_idletasks()
        except Exception:
            pass

    def _remove_selected_queue_tasks(self) -> None:
        self._exclude_selected_queue_tasks()


    def _clear_completed_queue_tasks(self) -> None:
        n = self.download_tasks.clear_completed()
        self._refresh_download_queue_ui()
        if n:
            self._append_log("[queue] 已从任务队列清理 %d 个已完成项目。\n" % n)

    def _select_all_queue_tasks(self, _event=None):
        tree = getattr(self, "download_queue_tree", None)
        if tree is not None:
            tree.selection_set(tree.get_children(""))
            tree.focus(tree.get_children("")[0] if tree.get_children("") else "")
        return "break"

    def _clear_all_queue_tasks(self) -> None:
        from tkinter import messagebox
        if not self.download_tasks.items:
            return
        if not messagebox.askyesno("清空下载队列", "确认清空下载队列中的全部任务吗？\n不会删除已经生成的 EPUB、历史记录或保存结果。"):
            return
        removed, running_kept = self.download_tasks.clear_all()
        self._refresh_download_queue_ui()
        self._append_log("[queue] 已一键清空 %d 个任务。\n" % removed)
        if running_kept:
            messagebox.showinfo("当前下载保留", "已清空其它任务；当前正在下载的 %d 个任务被保留。" % running_kept)

    # ---------------------------------------------------- 剪贴板自动探测 v2.8
    def _on_clipboard_watch_toggle(self) -> None:
        """用户显式开关剪贴板监听；关闭时完全不读取剪贴板。"""
        if self.clipboard_watch_var.get():
            self._clipboard_last_text = None
            self.clipboard_watch_status_var.set("剪贴板：监听中")
            self._append_log("\n[clipboard] 已开启自动探测：复制微信读书 Reader 链接将加入待下载队列；点‘开始下载’或‘批量下载’即可执行。\n")
            self._scan_clipboard_once()
        else:
            self.clipboard_watch_status_var.set("剪贴板：关闭")
            self._append_log("\n[clipboard] 已关闭自动探测。\n")
        self._save_settings()

    def _poll_clipboard_watch(self) -> None:
        """Tk 主线程周期轮询。只有开关开启时才访问系统剪贴板。"""
        try:
            if self.clipboard_watch_var.get():
                self._scan_clipboard_once()
        finally:
            try:
                self.root.after(650, self._poll_clipboard_watch)
            except Exception:
                pass

    def _scan_clipboard_once(self) -> None:
        try:
            clip = self.root.clipboard_get()
        except Exception:
            return
        if not isinstance(clip, str):
            return
        if clip == self._clipboard_last_text:
            return
        self._clipboard_last_text = clip
        refs, _links = _extract_clipboard_reader_refs(clip)
        if not refs:
            return
        added = self._add_pending_batch_refs(refs)
        if not added:
            return
        self._sync_pending_refs_to_batch_dialog(added)
        preview = "、".join(added[:5]) + ("……" if len(added) > 5 else "")
        self._append_log("[clipboard] 自动加入待批量列表：%d 本（bookId：%s）\n" % (len(added), preview))
        self.clipboard_watch_status_var.set("剪贴板：待下载 %d 本" % len(self.batch_pending_refs))

    def _add_pending_batch_refs(self, refs: List[str]) -> List[str]:
        """v3.7：剪贴板探测直接进入统一持久化队列。"""
        return self._enqueue_download_refs(refs, source="剪贴板探测")

    def _consume_pending_batch_refs(self, refs: List[str]) -> None:
        """兼容旧调用：统一队列不在启动时删除任务，而是通过状态流转管理。"""
        self._refresh_download_queue_ui()

    def _update_batch_button_text(self) -> None:
        # v4.4：批量按钮只负责“添加来源”，队列数量统一由队列状态栏显示。
        if hasattr(self, "batch_btn"):
            self.batch_btn.configure(text="批量添加…")

    def _collect_ready_download_refs(self, include_input: bool = True) -> List[str]:
        """返回统一队列中的待下载任务；可先把主输入框内容加入队列。"""
        if include_input:
            current = self.book_var.get().strip()
            if current and not _normalize_category_url(current) and not _normalize_douban_booklist_url(current):
                parsed, _invalid = _parse_batch_book_refs(current)
                if parsed:
                    self._enqueue_download_refs(parsed, source="单本输入")
        return self.download_tasks.refs(("queued",))

    def _batch_button_action(self) -> None:
        """批量按钮：有分类页先选书；有队列则直接执行；否则打开手工批量输入。"""
        from tkinter import messagebox
        douban_url = _normalize_douban_booklist_url(self.book_var.get())
        if douban_url:
            self._start_douban_fetch(douban_url)
            return
        category_url = _normalize_category_url(self.book_var.get())
        if category_url:
            self._start_category_fetch(category_url)
            return
        refs = self._collect_ready_download_refs(include_input=True)
        if refs:
            if self._download_running():
                self._append_log("\n[queue] 当前正在下载；批量输入/探测到的 %d 本继续保留在统一队列，当前批次结束后自动续跑。\n" % len(refs))
            else:
                self._append_log("\n[queue] ‘批量下载’启动统一队列：%d 本。\n" % len(refs))
                self._start_persistent_queue(source="批量按钮")
            return
        self._open_batch_dialog()

    def _sync_pending_refs_to_batch_dialog(self, refs: List[str]) -> None:
        txt = self._batch_dialog_text
        win = self._batch_dialog_window
        try:
            if not txt or not win or not win.winfo_exists():
                return
            existing, _invalid = _parse_batch_book_refs(txt.get("1.0", "end"))
            have = set(existing)
            append = [x for x in refs if x not in have]
            if not append:
                return
            current = txt.get("1.0", "end-1c")
            if current and not current.endswith("\n"):
                txt.insert("end", "\n")
            txt.insert("end", "\n".join(append) + "\n")
            txt.see("end")
        except Exception:
            pass

    def _close_batch_dialog(self) -> None:
        win = self._batch_dialog_window
        self._batch_dialog_window = None
        self._batch_dialog_text = None
        try:
            if win is not None and win.winfo_exists():
                win.destroy()
        except Exception:
            pass

    # ------------------------------------------------------ 工作区窗口定位 / 宽版书单编辑器 v4.6
    def _remember_workspace_geometry(self, kind: str, win) -> None:
        kind = "douban" if kind == "douban" else "weread"
        try:
            if win is not None and win.winfo_exists():
                win.update_idletasks()
                geo = str(win.winfo_geometry() or "")
                if re.match(r"^\d+x\d+[+-]\d+[+-]\d+$", geo):
                    self._workspace_geometry[kind] = geo
        except Exception:
            pass

    def _apply_workspace_geometry(self, kind: str, win, default_size: str) -> None:
        kind = "douban" if kind == "douban" else "weread"
        geo = str(getattr(self, "_workspace_geometry", {}).get(kind) or "")
        if re.match(r"^\d+x\d+[+-]\d+[+-]\d+$", geo):
            try:
                win.geometry(geo)
                try:
                    win.after_idle(lambda g=geo, w=win: w.geometry(g) if w.winfo_exists() else None)
                except Exception:
                    pass
                return
            except Exception:
                pass
        try:
            m = re.match(r"^(\d+)x(\d+)$", default_size)
            w, h = (int(m.group(1)), int(m.group(2))) if m else (1180, 760)
            self.root.update_idletasks()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = max(1, self.root.winfo_width()), max(1, self.root.winfo_height())
            x = max(0, rx + (rw - w) // 2)
            y = max(0, ry + (rh - h) // 2)
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            win.geometry(default_size)

    def _shortcut_editor_dialog(self, kind: str, parent, *,
                                default_name: str = "",
                                default_url: str = "",
                                title: str = "添加自定义书单") -> Optional[Tuple[str, str]]:
        """宽版名称+链接编辑器；保存仅固定到左栏，不自动加载/匹配。"""
        tk, ttk = self.tk, self.ttk
        top = tk.Toplevel(parent)
        top.title(title)
        top.transient(parent)
        top.resizable(True, False)
        top.minsize(720, 220)
        _apply_window_icon(top)

        result: Dict[str, Optional[Tuple[str, str]]] = {"value": None}
        frm = ttk.Frame(top, padding=18)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)

        ttk.Label(frm, text="书单名称：").grid(row=0, column=0, sticky="e", padx=(0, 8), pady=(2, 8))
        name_var = tk.StringVar(value=str(default_name or ""))
        name_entry = ttk.Entry(frm, textvariable=name_var, width=72)
        name_entry.grid(row=0, column=1, sticky="ew", pady=(2, 8))

        ttk.Label(frm, text="书单链接：").grid(row=1, column=0, sticky="e", padx=(0, 8), pady=(2, 8))
        url_var = tk.StringVar(value=str(default_url or ""))
        url_entry = ttk.Entry(frm, textvariable=url_var, width=92)
        url_entry.grid(row=1, column=1, sticky="ew", pady=(2, 8))

        ttk.Label(
            frm,
            text="保存后只加入左侧导航，不会马上加载、搜索或匹配；可继续添加其它自定义书单。",
            wraplength=760).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 12))

        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=2, sticky="e")

        def cancel():
            result["value"] = None
            top.destroy()

        def save():
            name = name_var.get().strip()
            raw_url = url_var.get().strip()
            if not name:
                from tkinter import messagebox
                messagebox.showwarning("名称为空", "书单名称不能为空。", parent=top)
                name_entry.focus_set()
                return
            if not raw_url:
                from tkinter import messagebox
                messagebox.showwarning("链接为空", "请填写书单链接。", parent=top)
                url_entry.focus_set()
                return
            result["value"] = (name, raw_url)
            top.destroy()

        ttk.Button(btns, text="取消", command=cancel).pack(side="right")
        ttk.Button(btns, text="保存到左栏", command=save).pack(side="right", padx=(0, 8))
        top.protocol("WM_DELETE_WINDOW", cancel)
        top.bind("<Escape>", lambda _e: cancel())
        top.bind("<Control-Return>", lambda _e: save())

        try:
            parent.update_idletasks()
            w, h = 820, 240
            px, py = parent.winfo_rootx(), parent.winfo_rooty()
            pw, ph = max(1, parent.winfo_width()), max(1, parent.winfo_height())
            x = max(0, px + (pw - w) // 2)
            y = max(0, py + (ph - h) // 2)
            top.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            top.geometry("820x240")

        (url_entry if default_name else name_entry).focus_set()
        top.grab_set()
        top.wait_window()
        return result["value"]

    # ------------------------------------------------------ 书单导航 / 固定快捷入口 v4.6
    def _normalize_shortcut_url(self, kind: str, raw: str) -> str:
        return (_normalize_douban_booklist_url(raw) if kind == "douban"
                else _normalize_category_url(raw))

    def _shortcut_kind_label(self, kind: str) -> str:
        return "豆瓣书单" if kind == "douban" else "微信榜单/分类"

    def _open_cached_shortcut_result(self, kind: str, url: str, parent=None) -> bool:
        """左栏选择书单时，如已有缓存，默认直接加载最新结果，不再弹窗确认。"""
        wanted_kind = "douban_match" if kind == "douban" else "weread_category"
        candidates = [
            r for r in self.saved_results.list()
            if r.get("kind") == wanted_kind and str(r.get("source_url") or "") == str(url)
        ]
        if kind == "douban":
            mode = str(self._get_douban_match_options().get("mode") or "balanced")
            same_mode = [
                r for r in candidates
                if str((r.get("options") or {}).get("mode") or "balanced") == mode
            ]
            if same_mode:
                candidates = same_mode
        if not candidates:
            return False

        row = candidates[0]  # SavedResultStore.list 已按 saved_at 倒序。
        try:
            obj = self.saved_results.load(str(row.get("path") or ""))
            data = list(obj.get("data") or [])
            title = str(obj.get("title") or row.get("title") or "保存结果")
            meta = dict(obj.get("meta") if isinstance(obj.get("meta"), dict) else {})
            meta["open_origin"] = "sidebar_cache"
            if kind == "douban":
                options = obj.get("options") if isinstance(obj.get("options"), dict) else {}
                if _douban_match_cache_stale(meta):
                    self._append_log(
                        "[results] 豆瓣缓存来自旧匹配算法；自动按 v4.16 精确书名优先规则重新匹配：%s。\n" % title)
                    self._start_douban_rematch(url, title, data, options, meta)
                    return True
                self._append_log(
                    "[results] 左栏直接载入豆瓣缓存：%s（%d 本，已做正文可读性校验）。\n" % (title, len(data)))
                self._show_douban_match_selector(url, title, data, meta, match_options=options)
            else:
                if _category_cache_needs_refresh(data, meta):
                    self._append_log(
                        "[results] 微信分类缓存来自旧解析器或检测到字段错位；自动作废并重新联网解析：%s。\n" % title)
                    try:
                        self.saved_results.delete(str(row.get("path") or ""))
                    except Exception:
                        pass
                    self._start_category_fetch(url, origin="cache_upgrade")
                    return True
                self._append_log(
                    "[results] 左栏直接载入微信榜单缓存：%s（%d 本，解析器 v%d）。\n" % (
                        title, len(data), CATEGORY_RESULT_VERSION))
                self._show_category_selector(url, title, data, meta)
            return True
        except Exception as exc:
            # 缓存损坏才提示，之后让调用方自动重新联网。
            try:
                from tkinter import messagebox
                messagebox.showwarning(
                    "缓存打开失败",
                    "已有结果缓存无法打开，将重新联网加载。\n\n%s" % exc,
                    parent=parent or self.root)
            except Exception:
                pass
            return False

    def _save_shortcut_interactive(self, kind: str, parent, *, current_url: str = "",
                                   current_title: str = "", existing: Optional[Dict[str, Any]] = None,
                                   target_group: str = "custom") -> bool:
        """添加/修改书单快捷入口；保存后仅进入左栏，不自动加载或匹配。"""
        from tkinter import messagebox
        label = self._shortcut_kind_label(kind)
        default_name = str((existing or {}).get("name") or current_title or "").strip()
        default_url = str((existing or {}).get("url") or current_url or "").strip()

        edited = self._shortcut_editor_dialog(
            kind, parent,
            default_name=default_name,
            default_url=default_url,
            title=("修改自定义书单" if existing is not None else "添加自定义书单"))
        if edited is None:
            return False

        name, raw_url = edited
        name = str(name or "").strip()
        raw_url = str(raw_url or "").strip()
        url = self._normalize_shortcut_url(kind, raw_url)
        if not url:
            messagebox.showwarning(
                "链接无效",
                "这不是当前程序支持的%s链接：\n%s" % (label, raw_url),
                parent=parent)
            return False

        try:
            if existing is not None:
                if existing.get("builtin"):
                    messagebox.showinfo(
                        "内置项目",
                        "真正的内置项目不能修改；可以另存一个自定义书单。",
                        parent=parent)
                    return False
                self.booklist_shortcuts.update(
                    kind, str(existing.get("id") or ""), name, url,
                    group=str(existing.get("group") or "custom"))
                messagebox.showinfo(
                    "已保存",
                    "自定义书单已经更新。\n\n本次只更新左侧导航，不会自动加载或匹配。",
                    parent=parent)
                return True

            found = self.booklist_shortcuts.find_by_url(kind, url)
            if found is not None:
                if found.get("builtin"):
                    messagebox.showinfo(
                        "已经存在",
                        "该链接已经是内置项目：%s" % found.get("name"),
                        parent=parent)
                    return True
                if str(found.get("name") or "") == name:
                    messagebox.showinfo(
                        "已经存在",
                        "该链接已经固定在左栏；没有创建重复项目。",
                        parent=parent)
                    return True
                if messagebox.askyesno(
                        "链接已存在",
                        "该链接已经以“%s”保存。\n\n是否把名称修改为“%s”？" %
                        (found.get("name"), name),
                        parent=parent):
                    self.booklist_shortcuts.rename_existing(kind, url, name)
                    moved = self.booklist_shortcuts.find_by_url(kind, url)
                    if moved is not None and not moved.get("builtin"):
                        self.booklist_shortcuts.update(
                            kind, str(moved.get("id") or ""), name, url,
                            group=("builtin" if str(target_group) == "builtin" else "custom"))
                    messagebox.showinfo(
                        "已修改",
                        "已修改现有快捷入口的名称/分组。\n\n不会自动加载或匹配。",
                        parent=parent)
                return True

            self.booklist_shortcuts.add(
                kind, name, url,
                group=("builtin" if str(target_group) == "builtin" else "custom"))
            messagebox.showinfo(
                "已固定",
                "已将“%s”保存到左侧书单。\n\n你可以继续添加其它书单；需要加载时再单击左栏项目。" % name,
                parent=parent)
            return True
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=parent)
            return False

    def _build_shortcut_nav(self, parent, kind: str, *, current_url: str = "",
                            current_title: str = "", on_load=None) -> None:
        """构建左侧书单导航。

        v4.6：
        - 父节点“内置书单 / 我的固定书单”本身也可选中；
        - 选中父节点后，“添加自定义”会明确添加到该分组；
        - 右键父节点可直接“在此分组下添加自定义项目”；
        - 用户自定义项目即使放在“内置书单”分组下仍保持可修改/删除。
        """
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)
        top = parent.winfo_toplevel()
        ttk.Label(parent, text=("豆瓣书单" if kind == "douban" else "微信读书榜单 / 分类"),
                  font=("Microsoft YaHei UI", 12, "bold")).grid(
                      row=0, column=0, sticky="w", pady=(0, 6))
        tree = ttk.Treeview(parent, show="tree", selectmode="browse", height=20)
        tree.grid(row=1, column=0, sticky="nsew")
        sb = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        sb.grid(row=1, column=1, sticky="ns")
        tree.configure(yscrollcommand=sb.set)

        row_map: Dict[str, Dict[str, Any]] = {}
        selected_group = {"value": "custom"}
        add_label_var = tk.StringVar(value="在“我的固定书单”下添加…")
        group_hint_var = tk.StringVar(value="当前添加位置：我的固定书单")

        def group_name(group: str) -> str:
            return "内置书单" if group == "builtin" else "我的固定书单"

        def group_from_iid(iid: str) -> str:
            if iid == "nav_builtin":
                return "builtin"
            if iid == "nav_custom":
                return "custom"
            row = row_map.get(iid) or {}
            return "builtin" if str(row.get("group") or "") == "builtin" else "custom"

        def set_group(group: str) -> None:
            group = "builtin" if group == "builtin" else "custom"
            selected_group["value"] = group
            add_label_var.set("在“%s”下添加…" % group_name(group))
            group_hint_var.set("当前添加位置：%s" % group_name(group))

        def refresh():
            tree.delete(*tree.get_children(""))
            row_map.clear()
            b_root = tree.insert("", "end", iid="nav_builtin", text="内置书单", open=True)
            c_root = tree.insert("", "end", iid="nav_custom", text="我的固定书单", open=True)

            normalized_current = self._normalize_shortcut_url(kind, current_url) or str(current_url or "").strip()
            current_iid = ""
            current_group = ""

            for idx, row in enumerate(self.booklist_shortcuts.rows(kind)):
                iid = "nav_%s_%04d" % ("b" if row.get("builtin") else "c", idx)
                row_map[iid] = row
                group = "builtin" if row.get("builtin") else (
                    "builtin" if str(row.get("group") or "") == "builtin" else "custom")
                parent_iid = b_root if group == "builtin" else c_root
                display = str(row.get("name") or row.get("url") or "")
                if not row.get("builtin") and group == "builtin":
                    display = "★ " + display
                tree.insert(parent_iid, "end", iid=iid, text=display)

                row_url = self._normalize_shortcut_url(kind, str(row.get("url") or "")) or str(row.get("url") or "").strip()
                if normalized_current and row_url == normalized_current:
                    current_iid = iid
                    current_group = group

            if not tree.get_children(c_root):
                tree.insert(c_root, "end", iid="nav_custom_empty", text="（暂无自定义书单）")

            # 右侧已经显示某个书单时，蓝色高亮必须严格跟随该书单。
            # 只有当前 URL 不在左栏时，才退回到当前“添加分组”的父节点。
            if current_iid:
                set_group(current_group)
                focus_iid = current_iid
            else:
                focus_iid = "nav_builtin" if selected_group["value"] == "builtin" else "nav_custom"
            try:
                tree.selection_set(focus_iid)
                tree.focus(focus_iid)
                tree.see(focus_iid)
            except Exception:
                pass

        def load_row(iid: str):
            row = row_map.get(iid)
            if not row or not callable(on_load):
                return
            on_load(str(row.get("url") or ""), str(row.get("name") or ""))

        def add_custom_to(group: Optional[str] = None):
            target = group or selected_group["value"]
            if self._save_shortcut_interactive(
                    kind, top, target_group=target):
                set_group(target)
                refresh()

        def on_left(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return
            tree.selection_set(iid)
            tree.focus(iid)
            if iid in ("nav_builtin", "nav_custom"):
                # 单击父节点只切换“添加到哪个分组”，不加载任何链接。
                set_group(group_from_iid(iid))
                return
            if iid == "nav_custom_empty":
                set_group("custom")
                return
            if iid in row_map:
                set_group(group_from_iid(iid))
                parent.after(30, lambda x=iid: load_row(x))

        item_menu = tk.Menu(parent, tearoff=0)
        context_iid = {"iid": ""}

        def edit_context():
            row = row_map.get(context_iid["iid"])
            if not row:
                return
            if row.get("builtin"):
                messagebox.showinfo(
                    "内置项目",
                    "真正的内置书单不可修改；可以在“内置书单”分组下另加自定义项目。",
                    parent=top)
                return
            if self._save_shortcut_interactive(
                    kind, top, existing=row,
                    target_group=group_from_iid(context_iid["iid"])):
                refresh()

        def delete_context():
            row = row_map.get(context_iid["iid"])
            if not row or row.get("builtin"):
                return
            if not messagebox.askyesno(
                    "删除快捷入口",
                    "仅从左栏删除“%s”？\n不会删除下载队列、EPUB 或匹配缓存。" % row.get("name"),
                    parent=top):
                return
            self.booklist_shortcuts.delete(kind, str(row.get("id") or ""))
            refresh()

        def rematch_context():
            """右键豆瓣书单可强制重新匹配，绕过“直接打开缓存”。"""
            if kind != "douban":
                return
            row = row_map.get(context_iid["iid"])
            if not row:
                return
            if self._aux_running("douban"):
                messagebox.showinfo("正在匹配", "已有豆瓣匹配任务在后台运行，请稍候。", parent=top)
                return
            url = _normalize_douban_booklist_url(str(row.get("url") or ""))
            if not url:
                messagebox.showwarning("链接无效", "当前书单链接无法识别。", parent=top)
                return

            # 优先复用保存的豆瓣原始行，省去再次抓豆瓣网页；没有缓存则重新抓取并匹配。
            cached = [
                x for x in self.saved_results.list()
                if x.get("kind") == "douban_match" and str(x.get("source_url") or "") == url
            ]
            if cached:
                try:
                    obj = self.saved_results.load(str(cached[0].get("path") or ""))
                    rows = list(obj.get("data") or [])
                    title = str(obj.get("title") or row.get("name") or "豆瓣书单")
                    options = obj.get("options") if isinstance(obj.get("options"), dict) else self._get_douban_match_options()
                    meta = dict(obj.get("meta") if isinstance(obj.get("meta"), dict) else {})
                    meta["open_origin"] = "sidebar_rematch"
                    self._append_log(
                        "[douban] 右键重新匹配：%s（复用 %d 条豆瓣书目，强制重新执行微信搜索/Reader正文校验）。\\n" %
                        (title, len(rows)))
                    self._close_douban_selector(force=True)
                    self._start_douban_rematch(url, title, rows, options, meta)
                    return
                except Exception as exc:
                    self._append_log("[douban] 复用缓存重新匹配失败，改为重新读取豆瓣书单：%s\\n" % str(exc)[:160])

            self._close_douban_selector(force=True)
            self._start_douban_fetch(url, origin="sidebar_rematch")

        if kind == "douban":
            item_menu.add_command(label="重新匹配此书单", command=rematch_context)
            item_menu.add_separator()
        item_menu.add_command(label="修改名称 / 链接…", command=edit_context)
        item_menu.add_command(label="删除此快捷入口", command=delete_context)

        group_menu = tk.Menu(parent, tearoff=0)
        group_context = {"group": "custom"}

        def add_to_context_group():
            add_custom_to(group_context["group"])

        group_menu.add_command(
            label="在此分组下添加自定义项目…",
            command=add_to_context_group)

        def on_right(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return
            tree.selection_set(iid)
            tree.focus(iid)
            if iid in ("nav_builtin", "nav_custom"):
                group = group_from_iid(iid)
                set_group(group)
                group_context["group"] = group
                try:
                    group_menu.tk_popup(event.x_root, event.y_root)
                finally:
                    try:
                        group_menu.grab_release()
                    except Exception:
                        pass
                return
            if iid not in row_map:
                return
            set_group(group_from_iid(iid))
            context_iid["iid"] = iid
            try:
                item_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    item_menu.grab_release()
                except Exception:
                    pass

        tree.bind("<ButtonRelease-1>", on_left)
        tree.bind("<Button-3>", on_right)
        tree.bind("<Return>", lambda _e: load_row(tree.focus()))

        tools = ttk.Frame(parent)
        tools.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        ttk.Button(
            tools, textvariable=add_label_var,
            command=lambda: add_custom_to()).pack(side="left")

        if current_url:
            def pin_current():
                if self._save_shortcut_interactive(
                        kind, top, current_url=current_url,
                        current_title=current_title,
                        target_group=selected_group["value"]):
                    refresh()
            fixed = self.booklist_shortcuts.is_fixed(kind, current_url)
            ttk.Button(
                tools, text=("当前已固定" if fixed else "固定当前…"),
                command=pin_current,
                state=("disabled" if fixed else "normal")).pack(side="left", padx=(6, 0))

        ttk.Label(
            parent, textvariable=group_hint_var,
            wraplength=245).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(
            parent,
            text="提示：单击父节点可选择添加分组；右键父节点可直接添加。★ 表示用户项目。",
            wraplength=245).grid(row=4, column=0, columnspan=2, sticky="w", pady=(3, 0))
        refresh()


    def _open_category_workspace(self, message: str = "") -> None:
        """输入框为空或不匹配时，直接打开微信榜单工作区。"""
        tk, ttk = self.tk, self.ttk
        try:
            if self._category_selector_window is not None and self._category_selector_window.winfo_exists():
                self._category_selector_window.destroy()
        except Exception:
            pass
        win = tk.Toplevel(self.root); self._category_selector_window = win
        win.title("微信读书榜单 / 分类选书")
        self._apply_workspace_geometry("weread", win, "1180x760")
        win.minsize(900, 600); win.transient(self.root); _apply_window_icon(win)
        win.protocol("WM_DELETE_WINDOW", self._close_category_selector)
        pane = ttk.Panedwindow(win, orient="horizontal"); pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=260, padding=(0, 0, 8, 0)); right = ttk.Frame(pane, padding=(12, 20))
        pane.add(nav, weight=0); pane.add(right, weight=1)
        def load(url, name):
            if self._open_cached_shortcut_result("weread", url, parent=win):
                return
            self._close_category_selector()
            self._start_category_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "weread", on_load=load)
        ttk.Label(right, text="从左侧选择微信读书榜单或分类",
                  font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w", pady=(40, 10))
        ttk.Label(right, text=(message or "无需在主界面输入链接。点击左侧项目即可加载；也可以添加自己的分类/榜单链接。"),
                  wraplength=700).pack(anchor="w")

    def _open_douban_workspace(self, message: str = "") -> None:
        """输入框为空或不匹配时，直接打开豆瓣书单匹配工作区。"""
        tk, ttk = self.tk, self.ttk
        try:
            if self._douban_selector_window is not None and self._douban_selector_window.winfo_exists():
                self._douban_selector_window.destroy()
        except Exception:
            pass
        win = tk.Toplevel(self.root); self._douban_selector_window = win
        win.title("豆瓣书单 → 微信读书匹配")
        self._apply_workspace_geometry("douban", win, "1180x760")
        win.minsize(900, 600); win.transient(self.root); _apply_window_icon(win)
        win.protocol("WM_DELETE_WINDOW", lambda: self._close_douban_selector(force=True))
        pane = ttk.Panedwindow(win, orient="horizontal"); pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=260, padding=(0, 0, 8, 0)); right = ttk.Frame(pane, padding=(12, 20))
        pane.add(nav, weight=0); pane.add(right, weight=1)
        def load(url, name):
            if self._open_cached_shortcut_result("douban", url, parent=win):
                return
            self._close_douban_selector(force=True)
            self._start_douban_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "douban", on_load=load)
        ttk.Label(right, text="从左侧选择豆瓣书单",
                  font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w", pady=(40, 10))
        ttk.Label(right, text=(message or "无需先输入链接。点击左侧豆瓣书单即可解析并调用已有缓存/重新匹配；也可添加自己的豆瓣书单。"),
                  wraplength=700).pack(anchor="w")

    def _request_close_douban_selector(self, source_url: str, page_title: str,
                                       open_origin: str = "") -> None:
        """输入链接打开且尚未固定时，关闭前按三选项询问是否固定。"""
        from tkinter import messagebox
        url = _normalize_douban_booklist_url(source_url)
        if (open_origin == "input" and url and not self.booklist_shortcuts.is_fixed("douban", url)):
            ans = messagebox.askyesnocancel(
                "固定当前书单",
                "当前豆瓣书单尚未固定到左侧。\n\n是否将当前书单保存到左侧固定书单？\n\n"
                "是：保存并退出\n否：不保存并退出\n取消：返回当前界面",
                parent=getattr(self, "_douban_selector_window", None) or self.root)
            if ans is None:
                return
            if ans is True:
                if not self._save_shortcut_interactive(
                        "douban", getattr(self, "_douban_selector_window", None) or self.root,
                        current_url=url, current_title=page_title):
                    return
        self._close_douban_selector(force=True)

    # ------------------------------------------------------ 豆瓣书单匹配 v4.4
    def _douban_button_action(self) -> None:
        from tkinter import messagebox
        raw = self.book_var.get().strip()
        if not raw:
            self._open_douban_workspace()
            return
        url = _normalize_douban_booklist_url(raw)
        if not url:
            messagebox.showwarning(
                "不是豆瓣书单链接",
                "当前输入无法识别为支持的豆瓣书单。仍可在左侧内置/自定义书单中选择。",
                parent=self.root)
            self._open_douban_workspace("当前输入不是支持的豆瓣书单链接；请从左侧选择，或添加自己的豆瓣书单。")
            return
        self._start_douban_fetch(url, origin="input")

    def _get_douban_match_options(self) -> Dict[str, Any]:
        return _normalize_douban_match_options({
            "mode": getattr(self, "douban_match_mode", "balanced"),
            "enforce_author": getattr(self, "douban_enforce_author", True),
            "enforce_publisher": getattr(self, "douban_enforce_publisher", False),
        })

    def _apply_douban_match_options(self, options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        opt = _normalize_douban_match_options(options)
        self.douban_match_mode = str(opt.get("mode") or "balanced")
        self.douban_enforce_author = bool(opt.get("enforce_author"))
        self.douban_enforce_publisher = bool(opt.get("enforce_publisher"))
        self._save_settings()
        return opt

    def _run_douban_match_loop(self, books: List[Dict[str, Any]],
                               match_options: Optional[Dict[str, Any]] = None,
                               cookie_path: str = "", renew_cookie: bool = True) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """按给定策略匹配一组豆瓣书目；后台线程不直接读取 Tk 变量。"""
        opt = _normalize_douban_match_options(match_options)
        cookie_path = str(cookie_path or "").strip()
        client = WeReadClient(cookie_path if cookie_path and os.path.isfile(cookie_path) else None, None)
        # 可读性探测尽量使用现有登录态；匹配开始前可选续期。
        if cookie_path and os.path.isfile(cookie_path) and bool(renew_cookie):
            try:
                if client.renew():
                    self.queue.put(("log", "[douban] 可读性校验 Cookie 续期成功。\n"))
                else:
                    self.queue.put(("log", "[douban] Cookie 续期未返回成功，继续使用现有登录态。\n"))
            except Exception as exc:
                self.queue.put(("log", "[douban] Cookie 续期失败，继续使用现有登录态：%s\n" % str(exc)[:140]))
        results: List[Dict[str, Any]] = []
        matched = review = not_found = search_error = empty_books = 0
        total_books = len(books)
        consecutive_search_errors = 0
        consecutive_empty_searches = 0
        for idx, book in enumerate(books, 1):
            _check_gui_cancel()
            self.queue.put(("douban_progress", {
                "stage": "match", "current": idx, "total": total_books,
                "title": book.get("title", ""), "matched": matched,
                "review": review, "not_found": not_found, "search_error": search_error,
                "empty_books": empty_books, "mode": opt.get("mode"),
            }))
            try:
                result = _match_one_douban_book(client, book, opt)
                consecutive_search_errors = 0
            except (AuthError, PermissionDeniedError):
                raise
            except SearchServiceError as exc:
                consecutive_search_errors += 1
                self.queue.put(("log",
                    "[douban] ✗ 微信读书搜索系统异常 %d/3：《%s》— %s\n" %
                    (consecutive_search_errors, book.get("title", ""), str(exc)[:220])))
                if consecutive_search_errors >= 3:
                    raise SearchServiceError(
                        "微信读书搜索连续 3 本发生系统错误，已停止本轮匹配。"
                        "这不是‘书籍不存在’，而是搜索接口/网络异常。最后错误：%s" % str(exc))
                result = dict(book)
                result.update({
                    "match_status": "search_error", "match_label": "搜索异常", "match_score": 0.0,
                    "weread_book_id": "", "weread_title": "", "weread_author": "",
                    "match_note": str(exc)[:220], "candidates": [],
                })
            except Exception as exc:
                result = dict(book)
                result.update({
                    "match_status": "search_error", "match_label": "搜索异常", "match_score": 0.0,
                    "weread_book_id": "", "weread_title": "", "weread_author": "",
                    "match_note": "程序异常：%s" % str(exc)[:180], "candidates": [],
                })

            status = result.get("match_status")
            if status == "matched":
                matched += 1
            elif status == "review":
                review += 1
            elif status == "not_found":
                not_found += 1
                if str(result.get("readability") or "") == "empty" or "空书" in str(result.get("match_label") or ""):
                    empty_books += 1
            else:
                search_error += 1

            if status == "not_found" and not result.get("candidates"):
                consecutive_empty_searches += 1
            else:
                consecutive_empty_searches = 0
            if total_books >= 20 and consecutive_empty_searches >= 5:
                health = _weread_search_candidates(client, "三体", limit=3)
                if not health:
                    raise SearchServiceError(
                        "连续 5 本搜索均无任何微信读书候选，且健康检查‘三体’也返回空结果。"
                        "判定为微信读书搜索通道异常，已停止匹配，避免把整份书单误报为‘未找到’。")
                self.queue.put(("log",
                    "[douban] 搜索健康检查正常（‘三体’有候选）；前 5 本可能确实未收录，继续匹配。\n"))
                consecutive_empty_searches = 0
            results.append(result)
            time.sleep(0.12)
        return results, {
            "total": total_books, "matched": matched, "review": review,
            "not_found": not_found, "search_error": search_error,
            "empty_books": empty_books,
            "readability_version": READABILITY_VERSION,
            "match_algorithm_version": DOUBAN_MATCH_VERSION,
        }

    @staticmethod
    def _douban_base_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        keys = ("rank", "douban_id", "douban_url", "title", "author", "publisher", "isbn")
        return [{k: row.get(k, "") for k in keys} for row in rows]

    def _start_douban_rematch(self, source_url: str, page_title: str,
                              rows: List[Dict[str, Any]], match_options: Dict[str, Any],
                              meta: Optional[Dict[str, Any]] = None) -> None:
        import threading
        from tkinter import messagebox
        if self._aux_running("douban"):
            messagebox.showinfo("正在匹配", "已有豆瓣匹配任务在后台运行，请稍候。", parent=self.root)
            return
        opt = self._apply_douban_match_options(match_options)
        books = self._douban_base_rows(rows)
        if not books:
            return
        if not self._download_running():
            self.progress_var.set(0)
            self.status_var.set("正在重新匹配豆瓣书单…")
            self.current_book_var.set("重新匹配：%s（%s）" % (page_title, _douban_match_profile_label(opt.get("mode", "balanced"))))
            self.batch_stats_var.set("匹配统计：—")
        self._append_log("\n[douban] 后台重新匹配 %d 本；策略：%s。正文下载可继续。\n" % (
            len(books), _douban_match_profile_label(opt.get("mode", "balanced"))))
        cookie_path = str(self.cookie_var.get() or "").strip()
        renew_cookie = not bool(self.no_renew_var.get())
        self._start_aux_thread(
            "douban", self._worker_rematch_douban,
            args=(source_url, page_title, books, opt, dict(meta or {}), cookie_path, renew_cookie))

    def _worker_rematch_douban(self, source_url: str, page_title: str,
                               books: List[Dict[str, Any]], match_options: Dict[str, Any],
                               meta: Dict[str, Any], cookie_path: str = "",
                               renew_cookie: bool = True) -> None:
        import traceback
        _set_gui_thread_control(None, None, None)
        try:
            results, stats = self._run_douban_match_loop(
                books, match_options, cookie_path=cookie_path, renew_cookie=renew_cookie)
            out_meta = dict(meta or {})
            out_meta.update(stats)
            out_meta["rematched"] = True
            out_meta["readability_version"] = READABILITY_VERSION
            out_meta["match_algorithm_version"] = DOUBAN_MATCH_VERSION
            out_meta["match_mode"] = str(match_options.get("mode") or "balanced")
            self.queue.put(("douban_match_results", {
                "url": source_url, "title": page_title, "results": results,
                "meta": out_meta, "match_options": match_options,
            }))
        except KeyboardInterrupt:
            self.queue.put(("douban_cancelled", None))
        except Exception as exc:
            self.queue.put(("douban_error", "%s\n\n%s" % (exc, traceback.format_exc(limit=3))))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("douban_done", None))

    def _start_douban_fetch(self, url: str, origin: str = "input") -> None:
        """读取豆瓣书单并逐本匹配微信读书，完成后弹出选择器。"""
        import threading
        if self._aux_running("douban"):
            return
        url = _normalize_douban_booklist_url(url)
        if not url:
            return
        cookie = self.cookie_var.get().strip()
        if not (cookie and os.path.isfile(cookie)):
            cookie = ""
        if not self._download_running():
            self.progress_var.set(0)
            self.status_var.set("正在读取豆瓣书单…")
            self.current_book_var.set("正在读取豆瓣书单：%s" % url)
            self.batch_stats_var.set("匹配统计：—")
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("[douban] 后台读取并匹配：%s；正文下载可继续。\n" % url)
        match_options = self._get_douban_match_options()
        renew_cookie = not bool(self.no_renew_var.get())
        self._start_aux_thread(
            "douban", self._worker_fetch_douban_match,
            args=(url, cookie, match_options, origin, renew_cookie))

    def _worker_fetch_douban_match(self, url: str, cookie_file: str,
                                   match_options: Optional[Dict[str, Any]] = None,
                                   open_origin: str = "input",
                                   renew_cookie: bool = True) -> None:
        import traceback
        _set_gui_thread_control(None, None, None)
        try:
            kind, key = _douban_list_kind(url)
            if not kind:
                raise ParseError("不支持的豆瓣书单链接")
            books: List[Dict[str, str]] = []
            seen_ids = set()
            page_title = "豆瓣书单"
            pages_loaded = 0

            if kind in ("series", "doulist"):
                current_url = url
                visited = set()
                for page_no in range(1, 101):
                    _check_gui_cancel()
                    if not current_url or current_url in visited:
                        break
                    visited.add(current_url)
                    raw = _external_request(current_url, referer=url)
                    page_html = raw.decode("utf-8", "replace")
                    title_here, page_books, next_url = _extract_douban_subject_books(
                        page_html, current_url, start_rank=len(books) + 1)
                    if page_no == 1 and title_here:
                        page_title = title_here
                    added = 0
                    for book in page_books:
                        sid = str(book.get("douban_id") or "")
                        dedupe_key = sid or _normalize_match_text(book.get("title", ""))
                        if not dedupe_key or dedupe_key in seen_ids:
                            continue
                        seen_ids.add(dedupe_key)
                        book = dict(book)
                        book["rank"] = str(len(books) + 1)
                        books.append(book)
                        added += 1
                    pages_loaded += 1
                    self.queue.put(("douban_progress", {
                        "stage": "parse", "page": page_no, "loaded": len(books),
                        "message": "豆瓣第 %d 页：新增 %d，本次累计 %d" % (page_no, added, len(books)),
                    }))
                    self.queue.put(("log", "[douban] 第 %d 页：新增 %d 本，累计 %d 本。\n" % (
                        page_no, added, len(books))))
                    if not next_url or next_url in visited or added == 0:
                        break
                    current_url = next_url
                    time.sleep(0.18)
            else:
                # m.douban.com 的榜单/热门页本身是前端壳，数据来自 subject_collection API。
                page_title = key
                try:
                    shell = _external_request(url, referer="https://m.douban.com/")
                    tm = re.search(r"(?is)<title[^>]*>(.*?)</title>", shell.decode("utf-8", "replace"))
                    if tm and _strip_html_text(tm.group(1)):
                        page_title = _strip_html_text(tm.group(1))
                except Exception:
                    pass
                start = 0
                count = 50
                for page_no in range(1, 101):
                    _check_gui_cancel()
                    api = (
                        "https://m.douban.com/rexxar/api/v2/subject_collection/%s/items?"
                        "start=%d&count=%d&items_only=1&for_mobile=1"
                    ) % (urllib.parse.quote(key, safe=""), start, count)
                    raw = _external_request(api, referer=url, accept="application/json,text/plain,*/*")
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except Exception as exc:
                        raise ParseError("豆瓣榜单 API 返回了无效 JSON") from exc
                    raw_items = _collection_item_candidates(payload)
                    if not raw_items:
                        break
                    added = 0
                    for item in raw_items:
                        book = _douban_collection_item_to_book(item, len(books) + 1)
                        if not book:
                            continue
                        sid = str(book.get("douban_id") or "")
                        dedupe_key = sid or _normalize_match_text(book.get("title", ""))
                        if not dedupe_key or dedupe_key in seen_ids:
                            continue
                        seen_ids.add(dedupe_key)
                        book["rank"] = str(len(books) + 1)
                        books.append(book)
                        added += 1
                    pages_loaded += 1
                    self.queue.put(("douban_progress", {
                        "stage": "parse", "page": page_no, "loaded": len(books),
                        "message": "豆瓣动态榜单第 %d 页：新增 %d，累计 %d" % (page_no, added, len(books)),
                    }))
                    start += len(raw_items)
                    total = 0
                    if isinstance(payload, dict):
                        total = int(payload.get("total") or 0)
                        sc = payload.get("subject_collection")
                        if isinstance(sc, dict):
                            total = max(total, int(sc.get("total") or sc.get("subject_count") or 0))
                    if total and start >= total:
                        break
                    if len(raw_items) < count or added == 0:
                        break
                    time.sleep(0.18)

            if not books:
                raise ParseError("豆瓣页面没有解析到图书。页面结构可能已变化，或豆瓣限制了当前访问。")

            match_options = _normalize_douban_match_options(match_options)
            self.queue.put(("log", "[douban] 书单解析完成：%s，共 %d 本；开始逐本匹配微信读书。策略：%s。\n" % (
                page_title, len(books), _douban_match_profile_label(match_options.get("mode", "balanced")))))
            results, stats = self._run_douban_match_loop(
                books, match_options, cookie_path=cookie_file, renew_cookie=renew_cookie)
            out_meta = {
                "kind": kind, "key": key, "pages": pages_loaded,
                "total": stats.get("total", len(books)), "matched": stats.get("matched", 0),
                "review": stats.get("review", 0), "not_found": stats.get("not_found", 0),
                "search_error": stats.get("search_error", 0),
                "empty_books": stats.get("empty_books", 0),
                "readability_version": READABILITY_VERSION,
                "match_algorithm_version": DOUBAN_MATCH_VERSION,
                "match_mode": str(match_options.get("mode") or "balanced"),
                "open_origin": str(open_origin or ""),
            }
            self.queue.put(("douban_match_results", {
                "url": url, "title": page_title, "results": results,
                "meta": out_meta, "match_options": match_options,
            }))
        except KeyboardInterrupt:
            self.queue.put(("douban_cancelled", None))
        except Exception as exc:
            self.queue.put(("douban_error", "%s\n\n%s" % (exc, traceback.format_exc(limit=3))))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("douban_done", None))

    def _close_douban_selector(self, force: bool = True) -> None:
        win = getattr(self, "_douban_selector_window", None)
        self._douban_selector_window = None
        try:
            if win is not None and win.winfo_exists():
                self._remember_workspace_geometry("douban", win)
                win.destroy()
        except Exception:
            pass

    def _show_douban_match_selector(self, source_url: str, page_title: str,
                                    results: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None,
                                    match_options: Optional[Dict[str, Any]] = None) -> None:
        """豆瓣→微信读书匹配工作台：筛选、导出、分批入队、保存与重新匹配。"""
        from tkinter import messagebox, filedialog
        tk, ttk = self.tk, self.ttk
        try:
            if self._douban_selector_window is not None and self._douban_selector_window.winfo_exists():
                self._remember_workspace_geometry("douban", self._douban_selector_window)
                self._douban_selector_window.destroy()
        except Exception:
            pass
        meta = meta or {}
        open_origin = str(meta.get("open_origin") or "saved")
        win = tk.Toplevel(self.root)
        self._douban_selector_window = win
        win.title("豆瓣书单 → 微信读书匹配 - %s" % page_title)
        self._apply_workspace_geometry("douban", win, "1500x860")
        win.minsize(1120, 680)
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", lambda: self._request_close_douban_selector(source_url, page_title, open_origin))
        _apply_window_icon(win)

        pane = ttk.Panedwindow(win, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=270, padding=(0, 0, 8, 0))
        frm = ttk.Frame(pane, padding=(10, 0, 0, 0))
        pane.add(nav, weight=0); pane.add(frm, weight=1)
        def nav_load(url, name):
            if self._open_cached_shortcut_result("douban", url, parent=win):
                return
            self._close_douban_selector(force=True)
            self._start_douban_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "douban", current_url=source_url, current_title=page_title, on_load=nav_load)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(3, weight=1)
        ttk.Label(frm, text="豆瓣书单：%s" % page_title,
                  font=("Microsoft YaHei UI", 14, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(frm, text=source_url).grid(row=1, column=0, sticky="w", pady=(2, 6))

        # ---------- 匹配策略 -------------------------------------------------
        opt = _normalize_douban_match_options(match_options or self._get_douban_match_options())
        active_options = dict(opt)  # 当前表格真正使用的匹配策略；界面修改只有重新匹配后才生效。
        mode_to_label = {k: str(v.get("label") or k) for k, v in DOUBAN_MATCH_PROFILES.items()}
        label_to_mode = {v: k for k, v in mode_to_label.items()}
        strategy_var = tk.StringVar(value=mode_to_label.get(str(opt.get("mode")), mode_to_label["balanced"]))
        enforce_author_var = tk.BooleanVar(value=bool(opt.get("enforce_author")))
        enforce_publisher_var = tk.BooleanVar(value=bool(opt.get("enforce_publisher")))
        strategy_desc_var = tk.StringVar()
        match_box = ttk.LabelFrame(frm, text="匹配选项（可修改后重新匹配）", padding=7)
        match_box.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(match_box, text="策略").pack(side="left")
        strategy_box = ttk.Combobox(
            match_box, textvariable=strategy_var, state="readonly", width=12,
            values=tuple(mode_to_label.values()))
        strategy_box.pack(side="left", padx=(5, 10))
        author_check = ttk.Checkbutton(match_box, text="作者/译者冲突时不自动匹配",
                                       variable=enforce_author_var)
        author_check.pack(side="left", padx=(0, 10))
        publisher_check = ttk.Checkbutton(match_box, text="出版社冲突时不自动匹配",
                                          variable=enforce_publisher_var)
        publisher_check.pack(side="left", padx=(0, 10))
        ttk.Label(match_box, textvariable=strategy_desc_var).pack(side="left", padx=(4, 8))

        def current_options() -> Dict[str, Any]:
            mode = label_to_mode.get(strategy_var.get(), "balanced")
            return _normalize_douban_match_options({
                "mode": mode,
                "enforce_author": bool(enforce_author_var.get()),
                "enforce_publisher": bool(enforce_publisher_var.get()),
            })

        def update_strategy_defaults(_event=None):
            mode = label_to_mode.get(strategy_var.get(), "balanced")
            profile = DOUBAN_MATCH_PROFILES[mode]
            if _event is not None:
                enforce_author_var.set(bool(profile.get("enforce_author")))
                enforce_publisher_var.set(bool(profile.get("enforce_publisher")))
            strategy_desc_var.set(str(profile.get("description") or ""))
        strategy_box.bind("<<ComboboxSelected>>", update_strategy_defaults)
        update_strategy_defaults()

        # ---------- 结果表 ---------------------------------------------------
        tree_box = ttk.Frame(frm)
        tree_box.grid(row=3, column=0, sticky="nsew")
        tree_box.columnconfigure(0, weight=1); tree_box.rowconfigure(0, weight=1)
        cols = ("checked","rank","status","readability","dtitle","dauthor","wtitle","wauthor","bookid","score")
        tree = ttk.Treeview(tree_box, columns=cols, show="headings", selectmode="browse")
        labels = {
            "checked":"选择", "rank":"序号", "status":"匹配状态", "readability":"正文",
            "dtitle":"豆瓣书名", "dauthor":"豆瓣作者", "wtitle":"微信读书书名", "wauthor":"微信读书作者",
            "bookid":"bookId", "score":"匹配分",
        }
        for c in cols: tree.heading(c, text=labels[c])
        tree.column("checked",width=52,stretch=False,anchor="center"); tree.column("rank",width=55,stretch=False,anchor="center")
        tree.column("status",width=105,stretch=False,anchor="center"); tree.column("readability",width=72,stretch=False,anchor="center"); tree.column("dtitle",width=270); tree.column("dauthor",width=170)
        tree.column("wtitle",width=290); tree.column("wauthor",width=180); tree.column("bookid",width=120,stretch=False)
        tree.column("score",width=72,stretch=False,anchor="center")
        vsb=ttk.Scrollbar(tree_box,orient="vertical",command=tree.yview); hsb=ttk.Scrollbar(tree_box,orient="horizontal",command=tree.xview)
        tree.configure(yscrollcommand=vsb.set,xscrollcommand=hsb.set); tree.grid(row=0,column=0,sticky="nsew"); vsb.grid(row=0,column=1,sticky="ns"); hsb.grid(row=1,column=0,sticky="ew")

        selected = {i for i,r in enumerate(results,1) if r.get("match_status") == "matched" and r.get("weread_book_id")}
        visible_indices: List[int] = []
        filter_var = tk.StringVar(value="全部")
        status_var = tk.StringVar()
        action_var = tk.StringVar(value="可按分类多次加入下载队列，本窗口不会因加入队列而关闭。")

        def row_values(idx: int):
            r=results[idx-1]
            return ("☑" if idx in selected else "☐", idx, r.get("match_label",""), r.get("readability_label","") or "—",
                    r.get("title",""), r.get("author",""), r.get("weread_title",""), r.get("weread_author",""), r.get("weread_book_id",""),
                    "%.1f" % float(r.get("match_score") or 0.0))

        def update_status():
            counts={k:sum(1 for r in results if r.get("match_status")==k) for k in ("matched","review","not_found","search_error")}
            empty_n=sum(1 for r in results if str(r.get("readability") or "")=="empty" or "空书" in str(r.get("match_label") or ""))
            status_var.set("共 %d｜已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜搜索异常 %d｜已勾选 %d" %
                           (len(results),counts["matched"],counts["review"],counts["not_found"],empty_n,counts["search_error"],len(selected)))

        def refresh_tree(*_args):
            tree.delete(*tree.get_children("")); visible_indices.clear()
            want=filter_var.get(); mapping={"已匹配":"matched","待复核":"review","未找到":"not_found","搜索异常":"search_error"}; want_status=mapping.get(want)
            for idx,r in enumerate(results,1):
                if want_status and r.get("match_status") != want_status: continue
                visible_indices.append(idx); tree.insert("","end",iid="db_%04d"%idx,values=row_values(idx))
            update_status()

        def refresh_one(idx:int):
            iid="db_%04d"%idx
            if tree.exists(iid): tree.item(iid,values=row_values(idx))
            update_status()

        def toggle_idx(idx:int):
            if not results[idx-1].get("weread_book_id"): return
            if idx in selected: selected.remove(idx)
            else: selected.add(idx)
            refresh_one(idx)

        def on_click(event):
            iid=tree.identify_row(event.y); col=tree.identify_column(event.x)
            if iid and col=="#1":
                try: toggle_idx(int(iid.split("_")[-1]))
                except Exception: pass
                return "break"

        def choose_candidate(idx:int):
            r=results[idx-1]; candidates=list(r.get("candidates") or [])
            if not candidates:
                messagebox.showinfo("没有候选","微信读书没有返回可供人工选择的候选。",parent=win); return
            cw=tk.Toplevel(win); cw.title("选择微信读书候选 - %s"%r.get("title","")); cw.geometry("940x450"); cw.transient(win); _apply_window_icon(cw)
            cf=ttk.Frame(cw,padding=10); cf.pack(fill="both",expand=True); cf.rowconfigure(1,weight=1); cf.columnconfigure(0,weight=1)
            ttk.Label(cf,text="豆瓣：《%s》 / %s"%(r.get("title",""),r.get("author","")),font=("Microsoft YaHei UI",11,"bold")).grid(row=0,column=0,sticky="w",pady=(0,8))
            ct=ttk.Treeview(cf,columns=("score","readability","title","author","bookid","publisher"),show="headings",selectmode="browse")
            for c,l in (("score","匹配分"),("readability","正文"),("title","微信读书书名"),("author","作者"),("bookid","bookId"),("publisher","出版社")): ct.heading(c,text=l)
            ct.column("score",width=70,stretch=False,anchor="center"); ct.column("readability",width=72,stretch=False,anchor="center"); ct.column("title",width=290); ct.column("author",width=175); ct.column("bookid",width=120,stretch=False); ct.column("publisher",width=175)
            for ci,c in enumerate(candidates): ct.insert("","end",iid="c_%03d"%ci,values=("%.1f"%float(c.get("score") or 0),c.get("readability_label","") or "未检查",c.get("title",""),c.get("author",""),c.get("book_id",""),c.get("publisher","")))
            ct.grid(row=1,column=0,sticky="nsew")
            def confirm():
                iid=ct.focus() or (ct.selection()[0] if ct.selection() else "")
                if not iid:return
                c=candidates[int(iid.split("_")[-1])]
                if str(c.get("readability") or "") == "empty":
                    messagebox.showwarning(
                        "这是空书候选",
                        "该微信读书条目只有书目信息，没有可下载正文，不能作为有效匹配。\n\n%s" %
                        str(c.get("readability_note") or "无正文"), parent=cw)
                    return
                if str(c.get("readability") or "") in ("unknown", "unchecked", ""):
                    if not messagebox.askyesno(
                            "正文尚未确认",
                            "这个候选的正文可读性尚未确认。仍要人工指定它吗？",
                            parent=cw):
                        return
                r["match_status"]="matched"; r["match_label"]="人工确认"; r["match_score"]=float(c.get("score") or 0.0)
                r["weread_book_id"]=str(c.get("book_id") or ""); r["weread_title"]=str(c.get("title") or ""); r["weread_author"]=str(c.get("author") or "")
                r["weread_url"]=str(c.get("web_url") or (ROOT+"/web/reader/"+weread_e(str(c.get("book_id") or "")) if str(c.get("book_id") or "").isdigit() else ""))
                r["readability"]=str(c.get("readability") or "unknown"); r["readability_label"]=str(c.get("readability_label") or "未确认"); r["readability_note"]=str(c.get("readability_note") or "")
                r["match_note"]="用户人工选择微信读书候选"
                if r["weread_book_id"]: selected.add(idx)
                refresh_tree(); cw.destroy()
            btn=ttk.Frame(cf); btn.grid(row=2,column=0,sticky="e",pady=(8,0)); ttk.Button(btn,text="取消",command=cw.destroy).pack(side="right"); ttk.Button(btn,text="使用此候选",command=confirm).pack(side="right",padx=(0,6)); ct.bind("<Double-1>",lambda _e:confirm())

        def on_double(_event):
            iid=tree.focus()
            if iid:
                try: choose_candidate(int(iid.split("_")[-1]))
                except Exception: pass
            return "break"
        tree.bind("<Button-1>",on_click); tree.bind("<Double-1>",on_double)

        # ---------- 右键复制 / 导出 -----------------------------------------
        context_idx = {"value": 0}
        menu = tk.Menu(win, tearoff=0)
        def copy_current_title():
            idx=context_idx["value"]
            if not idx:return
            title=str(results[idx-1].get("title") or "")
            self.root.clipboard_clear(); self.root.clipboard_append(title)
            action_var.set("已复制豆瓣书名：《%s》" % title)
        def copy_current_weread_title():
            idx=context_idx["value"]
            if not idx:return
            title=str(results[idx-1].get("weread_title") or "")
            if not title:return
            self.root.clipboard_clear(); self.root.clipboard_append(title)
            action_var.set("已复制微信读书书名：《%s》" % title)
        def export_titles(status: Optional[str], label: str):
            rows=[r for r in results if status is None or r.get("match_status")==status]
            if not rows:
                messagebox.showinfo("没有可导出条目","当前没有%s条目。"%label,parent=win); return
            safe=re.sub(r'[\\/:*?"<>|]+','_',page_title).strip() or "豆瓣书单"
            path=filedialog.asksaveasfilename(parent=win,title="导出%s书名"%label,defaultextension=".txt",
                initialfile="%s_%s.txt"%(safe,label),filetypes=[("文本文件","*.txt"),("所有文件","*.*")])
            if not path:return
            with open(path,"w",encoding="utf-8-sig") as fp:
                for r in rows: fp.write("%s\n" % str(r.get("title") or ""))
            action_var.set("已导出%s：%d 本 → %s"%(label,len(rows),path))
        def enqueue_current_item():
            idx=context_idx["value"]
            if not idx:
                return
            r=results[idx-1]
            bid=str(r.get("weread_book_id") or "").strip()
            if not bid or not bid.isdigit():
                messagebox.showinfo(
                    "尚无可下载书目",
                    "当前条目还没有确定的微信读书 bookId。\n"
                    "若为“待复核”，可先双击该条目人工选择正确候选。",
                    parent=win)
                return
            title=str(r.get("weread_title") or r.get("title") or "").strip()
            source_name="豆瓣书单：%s"%page_title
            added=self._enqueue_download_refs(
                [bid], source=source_name,
                title_map={bid:title})
            if added:
                action_var.set("已从右键菜单加入队列：《%s》（bookId=%s）；当前窗口保持打开。"%(title,bid))
                self._append_log("[douban] 右键单条入队：《%s》 bookId=%s，来源=%s。\n"%(title,bid,source_name))
            else:
                action_var.set("《%s》已在下载队列中，本次未重复添加。"%title)

        def open_current_weread():
            idx=context_idx["value"]
            if not idx:
                return
            r=results[idx-1]
            bid=str(r.get("weread_book_id") or "").strip()
            title=str(r.get("weread_title") or r.get("title") or "").strip()
            if bid and bid.isdigit():
                # v4.10：统一跳转到 encodeId 形式的微信读书书目详情页。
                url=weread_book_detail_url(bid, str(r.get("weread_url") or ""))
            elif title:
                url=ROOT+"/web/search/books?keyword="+urllib.parse.quote(title)
            else:
                messagebox.showinfo("没有链接","当前条目没有可用的微信读书链接。",parent=win)
                return
            try:
                import webbrowser
                webbrowser.open_new_tab(url)
                action_var.set("已在浏览器打开微信读书：%s"%url)
            except Exception as exc:
                messagebox.showerror("打开网页失败",str(exc),parent=win)

        def open_current_douban():
            idx=context_idx["value"]
            if not idx:
                return
            r=results[idx-1]
            url=str(r.get("douban_url") or "").strip()
            if not url:
                sid=str(r.get("douban_id") or "").strip()
                if sid:
                    url="https://book.douban.com/subject/%s/"%urllib.parse.quote(sid,safe="")
            if not url:
                messagebox.showinfo("没有链接","当前条目没有可用的豆瓣书目链接。",parent=win)
                return
            try:
                import webbrowser
                webbrowser.open_new_tab(url)
                action_var.set("已在浏览器打开豆瓣书目：%s"%url)
            except Exception as exc:
                messagebox.showerror("打开网页失败",str(exc),parent=win)

        menu.add_command(label="加入下载队列",command=enqueue_current_item)
        menu.add_command(label="打开微信读书书目页面",command=open_current_weread)
        menu.add_command(label="打开豆瓣原始书目页面",command=open_current_douban)
        menu.add_separator()
        menu.add_command(label="复制此条豆瓣书名",command=copy_current_title)
        menu.add_command(label="复制此条微信读书书名",command=copy_current_weread_title)
        menu.add_separator()
        menu.add_command(label="导出全部书名…",command=lambda:export_titles(None,"全部"))
        menu.add_command(label="导出已匹配书名…",command=lambda:export_titles("matched","已匹配"))
        menu.add_command(label="导出待复核书名…",command=lambda:export_titles("review","待复核"))
        menu.add_command(label="导出未找到书名…",command=lambda:export_titles("not_found","未找到"))
        menu.add_command(label="导出搜索异常书名…",command=lambda:export_titles("search_error","搜索异常"))
        def on_right_click(event):
            iid=tree.identify_row(event.y)
            if not iid:return "break"
            tree.focus(iid); tree.selection_set(iid)
            try: context_idx["value"]=int(iid.split("_")[-1])
            except Exception: context_idx["value"]=0
            try: menu.tk_popup(event.x_root,event.y_root)
            finally:
                try: menu.grab_release()
                except Exception: pass
            return "break"
        tree.bind("<Button-3>",on_right_click); tree.bind("<Shift-F10>",on_right_click)

        # ---------- 筛选 / 选择 ---------------------------------------------
        tools=ttk.Frame(frm); tools.grid(row=4,column=0,sticky="ew",pady=(8,0))
        ttk.Label(tools,textvariable=status_var,font=("Microsoft YaHei UI",10,"bold")).pack(side="left")
        ttk.Label(tools,text="显示：").pack(side="left",padx=(14,3))
        filt=ttk.Combobox(tools,textvariable=filter_var,values=("全部","已匹配","待复核","未找到","搜索异常"),state="readonly",width=9); filt.pack(side="left"); filt.bind("<<ComboboxSelected>>",refresh_tree)
        def select_status(statuses):
            selected.clear()
            for i,r in enumerate(results,1):
                if r.get("match_status") in statuses and r.get("weread_book_id"): selected.add(i)
            refresh_tree()
        ttk.Button(tools,text="全选已匹配",command=lambda:select_status({"matched"})).pack(side="left",padx=(10,3))
        ttk.Button(tools,text="全选待复核",command=lambda:select_status({"review"})).pack(side="left",padx=3)
        ttk.Button(tools,text="全选可用",command=lambda:select_status({"matched","review"})).pack(side="left",padx=3)
        ttk.Button(tools,text="全不选",command=lambda:(selected.clear(),refresh_tree())).pack(side="left",padx=3)
        def invert():
            for i,r in enumerate(results,1):
                if r.get("weread_book_id"):
                    if i in selected:selected.remove(i)
                    else:selected.add(i)
            refresh_tree()
        ttk.Button(tools,text="反选可用",command=invert).pack(side="left",padx=3)

        range_box=ttk.Frame(frm); range_box.grid(row=5,column=0,sticky="ew",pady=(7,0)); ttk.Label(range_box,text="按豆瓣序号范围：").pack(side="left")
        range_var=tk.StringVar(); range_entry=ttk.Entry(range_box,textvariable=range_var,width=28); range_entry.pack(side="left",padx=(4,6)); ttk.Label(range_box,text="例：1-50,70-90,105").pack(side="left")
        def select_range():
            indices,invalid=_parse_index_ranges(range_var.get(),len(results))
            if not indices:messagebox.showwarning("范围无效","没有解析到有效序号。",parent=win);return
            selected.clear()
            for i in indices:
                if results[i-1].get("weread_book_id"):selected.add(i)
            refresh_tree()
            if invalid:messagebox.showinfo("部分范围不可用","以下片段无效或超出范围：\n%s"%"、".join(invalid[:15]),parent=win)
        ttk.Button(range_box,text="按范围勾选",command=select_range).pack(side="left",padx=(8,0)); range_entry.bind("<Return>",lambda _e:select_range())

        # ---------- 保存 / 重新匹配 / 入队 ----------------------------------
        bottom=ttk.Frame(frm); bottom.grid(row=6,column=0,sticky="ew",pady=(10,0)); bottom.columnconfigure(0,weight=1)
        ttk.Label(bottom,textvariable=action_var).grid(row=0,column=0,sticky="w")
        def recompute_meta() -> Dict[str,Any]:
            out=dict(meta or {})
            out.update({
                "total":len(results),
                "matched":sum(1 for r in results if r.get("match_status")=="matched"),
                "review":sum(1 for r in results if r.get("match_status")=="review"),
                "not_found":sum(1 for r in results if r.get("match_status")=="not_found"),
                "search_error":sum(1 for r in results if r.get("match_status")=="search_error"),
                "empty_books":sum(1 for r in results if str(r.get("readability") or "")=="empty" or "空书" in str(r.get("match_label") or "")),
                "readability_version":READABILITY_VERSION,
                "match_algorithm_version":DOUBAN_MATCH_VERSION,
                "match_mode":active_options.get("mode"),
            })
            return out
        def save_current_result(show_message=True):
            options=dict(active_options)
            path=self.saved_results.save("douban_match",source_url,page_title,results,meta=recompute_meta(),options=options)
            changed = current_options() != active_options
            action_var.set("匹配结果已保存到结果库：%s%s"%(os.path.basename(path), "；当前选项尚未重新匹配" if changed else ""))
            self._append_log("[results] 已保存豆瓣匹配结果：%s（%d 本，%s）。\n"%(page_title,len(results),_douban_match_profile_label(options.get("mode","balanced"))))
            if show_message: messagebox.showinfo("已保存","当前匹配结果已保存，可从主界面的“已保存结果…”重复打开。",parent=win)
        def rematch_all():
            options=current_options(); self._apply_douban_match_options(options)
            self._close_douban_selector()
            self._start_douban_rematch(source_url,page_title,results,options,recompute_meta())
        def enqueue(start_now=False):
            indices=sorted(selected); refs=[]; title_map={}
            for i in indices:
                r=results[i-1]; bid=str(r.get("weread_book_id") or "")
                if bid: refs.append(bid); title_map[bid]=str(r.get("weread_title") or r.get("title") or "")
            if not refs: messagebox.showwarning("尚未选择","请先勾选至少一本已匹配/待复核的微信读书书籍。",parent=win); return
            source_name="豆瓣书单：%s"%page_title
            added=self._enqueue_download_refs(refs,source=source_name,title_map=title_map)
            self._append_log("[douban] 从匹配结果选择 %d 本，新增进入队列 %d 本。\n"%(len(refs),len(added)))
            action_var.set("已追加到下载队列：选择 %d 本，本次新增 %d 本；可继续切换分类再次加入。"%(len(refs),len(added)))
            if start_now:
                if self.worker and self.worker.is_alive():
                    action_var.set(action_var.get()+" 当前已有任务运行，新加入书籍将保留在队列中。")
                else:
                    self._start_persistent_queue(source=source_name)
        btns=ttk.Frame(bottom); btns.grid(row=0,column=1,sticky="e")
        ttk.Button(btns,text="保存匹配结果",command=save_current_result).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="按当前策略重新匹配",command=rematch_all).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="加入并开始下载",command=lambda:enqueue(True)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="加入队列",command=lambda:enqueue(False)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="关闭",command=lambda:self._request_close_douban_selector(source_url,page_title,open_origin)).pack(side="left")
        refresh_tree()

    # ------------------------------------------------------ 分类页/榜单选书
    def _category_button_action(self) -> None:
        from tkinter import messagebox
        raw = self.book_var.get().strip()
        if not raw:
            self._open_category_workspace()
            return
        url = _normalize_category_url(raw)
        if not url:
            messagebox.showwarning(
                "不是微信榜单/分类链接",
                "当前输入无法识别为微信读书榜单/分类页。仍可在左侧内置/自定义书单中选择。",
                parent=self.root)
            self._open_category_workspace("当前输入不是支持的微信读书榜单/分类链接；请从左侧选择，或添加自己的分类/榜单。")
            return
        self._start_category_fetch(url, origin="input")

    def _start_category_fetch(self, url: str, origin: str = "input") -> None:
        """后台抓取分类页 HTML，完成后在主线程弹出可勾选列表。"""
        import threading
        if self._aux_running("category"):
            return
        url = _normalize_category_url(url)
        if not url:
            return
        cookie = self.cookie_var.get().strip()
        if not (cookie and os.path.isfile(cookie)):
            cookie = ""
        if not self._download_running():
            self.progress_var.set(0)
            self.status_var.set("正在解析分类页…")
            self.current_book_var.set("正在读取分类/榜单页：%s" % url)
            self.batch_stats_var.set("批量统计：—")
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("[category] 后台读取页面：%s；正文下载可继续。\n" % url)
        self._start_aux_thread(
            "category", self._worker_fetch_category,
            args=(url, cookie, origin))

    def _worker_fetch_category(self, url: str, cookie_file: str, open_origin: str = "input") -> None:
        """读取分类/榜单页，并跟随网页的无限滚动数据源自动分页抓取。"""
        import traceback
        _set_gui_thread_control(None, None, None)
        try:
            client = WeReadClient(cookie_file or None, None, save_cookies=cookie_file or None)

            # 先取页面本身：用于标题识别，也作为动态接口异常时的 20 本兜底。
            raw = client.request(
                url,
                referer=url,
                accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                max_bytes=16 * 1024 * 1024,
            )
            _check_gui_cancel()
            text = raw.decode("utf-8", "replace")
            page_title, html_books = _parse_category_books_html(text, url)

            category_key = _category_key_from_url(url)
            all_books: List[Dict[str, str]] = []
            seen_ids = set()
            total_count = 0
            pages_loaded = 0
            complete = False
            stop_reason = ""

            if category_key:
                # 网页向下滚动时实际会继续请求 bookListInCategory；这里直接复现分页。
                # v4.10：数字分类不再附加 rank=1，避免历史/文学/计算机等分类字段错位。
                api_mode = "数字分类 maxIndex" if category_key.isdigit() else "榜单 rank=1 + maxIndex"
                self.queue.put(("log", "[category] 分类接口模式：%s（key=%s）。\n" % (api_mode, category_key)))
                offset = 0
                previous_signature = None
                max_pages = 100  # 安全上限；通常官方接口会更早以空页/重复页结束。
                for page_no in range(1, max_pages + 1):
                    _check_gui_cancel()
                    api_url = _category_api_url(category_key, offset)
                    try:
                        api_raw = client.request(
                            api_url,
                            referer=url,
                            accept="application/json,text/plain,*/*",
                            max_bytes=16 * 1024 * 1024,
                        )
                        payload = json.loads(api_raw.decode("utf-8", "replace"))
                    except Exception as page_error:
                        if all_books:
                            stop_reason = "第 %d 页请求失败：%s" % (page_no, str(page_error)[:160])
                            self.queue.put(("log", "[category] ⚠ %s；保留已加载的 %d 本。\n" % (stop_reason, len(all_books))))
                            break
                        raise

                    # 原始页长度必须单独读取，用它推进 maxIndex；过滤掉特殊条目后数量可能变少。
                    payload_obj = payload if isinstance(payload, dict) else {}
                    data_obj = payload_obj.get("data") if isinstance(payload_obj.get("data"), dict) else {}
                    raw_page = payload_obj.get("books")
                    if not isinstance(raw_page, list):
                        raw_page = data_obj.get("books")
                    if not isinstance(raw_page, list):
                        raw_page = []

                    page_books, reported_total, has_more = _category_api_page_to_books(
                        payload, start_rank=offset + 1)
                    if reported_total:
                        total_count = max(total_count, reported_total)

                    signature = tuple(b.get("book_id", "") for b in page_books)
                    if not raw_page:
                        complete = True
                        stop_reason = "接口返回空页"
                        break
                    if signature and signature == previous_signature:
                        complete = True
                        stop_reason = "接口开始重复上一页"
                        break
                    previous_signature = signature

                    added = 0
                    for book in page_books:
                        book_id = book.get("book_id", "")
                        if not book_id or book_id in seen_ids:
                            continue
                        seen_ids.add(book_id)
                        # 统一用最终列表顺序作为序号，避免接口 rank 字段偶发缺失/重复。
                        book = dict(book)
                        book["rank"] = str(len(all_books) + 1)
                        all_books.append(book)
                        added += 1

                    pages_loaded += 1
                    offset += len(raw_page)
                    total_text = (" / 官方报告 %d" % total_count) if total_count else ""
                    self.queue.put((
                        "category_progress",
                        {
                            "loaded": len(all_books),
                            "offset": offset,
                            "page": page_no,
                            "total": total_count,
                        },
                    ))
                    self.queue.put(("log", "[category] 动态加载第 %d 页：新增 %d，本次累计 %d%s。\n" % (
                        page_no, added, len(all_books), total_text)))

                    if total_count and offset >= total_count:
                        complete = True
                        stop_reason = "已达到 totalCount"
                        break
                    if has_more is False:
                        complete = True
                        stop_reason = "hasMore=0"
                        break
                    if added == 0:
                        complete = True
                        stop_reason = "本页没有新书"
                        break
                    # 微信读书常见每页 20 条；不足一页且没有明确 hasMore 时可视为末页。
                    if len(raw_page) < 20 and has_more is not True:
                        complete = True
                        stop_reason = "最后一页不足 20 条"
                        break

                    # 略作间隔，降低连续请求触发限流的概率。
                    time.sleep(0.15)
                else:
                    stop_reason = "达到安全分页上限 %d 页" % max_pages

            # 分类 API 成功时仍用首屏 HTML 按 bookId 补齐缺失作者/异常书名。
            if all_books and html_books:
                all_books = _merge_category_html_metadata(all_books, html_books)

            # 动态接口不可用时，仍保留 HTML 首屏解析作为回退。
            if not all_books:
                all_books = html_books
                seen_ids = {b.get("book_id", "") for b in all_books if b.get("book_id")}
                pages_loaded = 1 if all_books else 0
                stop_reason = "动态分页接口不可用，已回退到页面 HTML"
                complete = False
                if all_books:
                    self.queue.put(("log", "[category] ⚠ %s，仅解析到当前 HTML 中的 %d 本。\n" % (
                        stop_reason, len(all_books))))

            if not all_books:
                raise RuntimeError(
                    "当前分类/榜单页没有解析到可下载书籍。页面结构或动态接口可能已更新。"
                )

            # 最终展示前再次阻断列错位；坏数据不能进入 GUI 或新缓存。
            invalid_rows = [b for b in all_books if _category_row_is_malformed(b)]
            if invalid_rows:
                self.queue.put(("log", "[category] ⚠ 最终校验发现 %d 条字段异常，尝试用 HTML 元数据修复。\n" % len(invalid_rows)))
                all_books = _merge_category_html_metadata(all_books, html_books)
                invalid_rows = [b for b in all_books if _category_row_is_malformed(b)]
            if invalid_rows:
                raise ParseError(
                    "分类结果仍有 %d 条字段错位；为避免继续显示错误书名，已停止展示并拒绝写入缓存。" % len(invalid_rows))

            self.queue.put(("category_books", {
                "url": url,
                "title": page_title,
                "books": all_books,
                "meta": {
                    "category_result_version": CATEGORY_RESULT_VERSION,
                    "source": "动态分页 API" if category_key and pages_loaded else "页面 HTML",
                    "category": category_key,
                    "pages": pages_loaded,
                    "total_count": total_count,
                    "complete": bool(complete),
                    "stop_reason": stop_reason,
                    "open_origin": str(open_origin or ""),
                },
            }))
        except KeyboardInterrupt:
            self.queue.put(("category_cancelled", None))
        except Exception as e:
            self.queue.put(("category_error", "%s\n\n%s" % (e, traceback.format_exc(limit=2))))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("category_done", None))

    def _close_category_selector(self) -> None:
        win = self._category_selector_window
        self._category_selector_window = None
        try:
            if win is not None and win.winfo_exists():
                self._remember_workspace_geometry("weread", win)
                win.destroy()
        except Exception:
            pass

    def _show_category_selector(self, page_url: str, page_title: str,
                                books: List[Dict[str, str]], meta: Optional[Dict[str, Any]] = None) -> None:
        """v4.12 微信读书选书工作台：导航同步、多选、右键单条操作并统一入队。"""
        from tkinter import messagebox
        tk, ttk = self.tk, self.ttk
        try:
            if self._category_selector_window is not None and self._category_selector_window.winfo_exists():
                self._remember_workspace_geometry("weread", self._category_selector_window)
                self._category_selector_window.destroy()
        except Exception:
            pass

        meta = meta or {}
        win = tk.Toplevel(self.root)
        self._category_selector_window = win
        win.title("微信读书榜单 / 分类选书 - %s" % page_title)
        self._apply_workspace_geometry("weread", win, "1380x800")
        win.minsize(1040, 620); win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", self._close_category_selector); _apply_window_icon(win)

        pane = ttk.Panedwindow(win, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=270, padding=(0, 0, 8, 0))
        frm = ttk.Frame(pane, padding=(10, 0, 0, 0))
        pane.add(nav, weight=0); pane.add(frm, weight=1)
        def nav_load(url, name):
            if self._open_cached_shortcut_result("weread", url, parent=win):
                return
            self._close_category_selector(); self._start_category_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "weread", current_url=page_url,
                                 current_title=page_title, on_load=nav_load)
        frm.columnconfigure(0, weight=1); frm.rowconfigure(2, weight=1)

        total_count = int(meta.get("total_count") or 0); complete = bool(meta.get("complete"))
        source = str(meta.get("source") or "")
        heading = "%s｜已加载 %d 本" % (page_title, len(books))
        if total_count: heading += " / 官方报告 %d 本" % total_count
        if source: heading += "｜%s" % source
        if not complete: heading += "（可能未完全加载）"
        ttk.Label(frm, text=heading, font=("Microsoft YaHei UI", 14, "bold")).grid(row=0,column=0,sticky="w")
        ttk.Label(frm, text=page_url).grid(row=1,column=0,sticky="w",pady=(2,8))

        box=ttk.Frame(frm); box.grid(row=2,column=0,sticky="nsew"); box.columnconfigure(0,weight=1); box.rowconfigure(0,weight=1)
        cols=("rank","title","author","bookid","url")
        tree=ttk.Treeview(box,columns=cols,show="headings",selectmode="extended")
        for c,l in (("rank","序号"),("title","书名"),("author","作者"),("bookid","bookId"),("url","Reader 地址")): tree.heading(c,text=l)
        tree.column("rank",width=60,stretch=False,anchor="center"); tree.column("title",width=390); tree.column("author",width=190)
        tree.column("bookid",width=125,stretch=False); tree.column("url",width=300)
        vsb=ttk.Scrollbar(box,orient="vertical",command=tree.yview); hsb=ttk.Scrollbar(box,orient="horizontal",command=tree.xview)
        tree.configure(yscrollcommand=vsb.set,xscrollcommand=hsb.set); tree.grid(row=0,column=0,sticky="nsew"); vsb.grid(row=0,column=1,sticky="ns"); hsb.grid(row=1,column=0,sticky="ew")
        iid_to_index={}
        for idx,book in enumerate(books,1):
            iid="wr_%05d"%idx; iid_to_index[iid]=idx
            rank_value = str(book.get("rank") or idx)
            tree.insert("","end",iid=iid,values=(rank_value,book.get("title",""),book.get("author",""),book.get("book_id",""),book.get("reader_url","")))

        status_var=tk.StringVar(value="已选择 0 / %d 本"%len(books)); action_var=tk.StringVar(value="可在当前窗口多次选择并追加到统一下载队列。")
        def update_status(_e=None): status_var.set("已选择 %d / %d 本"%(len(tree.selection()),len(books)))
        tree.bind("<<TreeviewSelect>>",update_status)
        def ctrl_a(_e=None):
            tree.selection_set(tree.get_children("")); update_status(); return "break"
        tree.bind("<Control-a>",ctrl_a); tree.bind("<Control-A>",ctrl_a)

        # 右键以“当前多选集合”为操作对象。
        # 右键已选中的任意一行时保持其它选中项；右键未选中行时才切换为单选。
        context_iid = {"value": ""}
        context_menu = tk.Menu(win, tearoff=0)

        def current_context_books():
            iids = [iid for iid in tree.selection() if iid in iid_to_index]
            if not iids:
                iid = str(context_iid.get("value") or "")
                if iid in iid_to_index:
                    iids = [iid]
            indices = sorted({iid_to_index[iid] for iid in iids if iid in iid_to_index})
            return [books[idx - 1] for idx in indices if 1 <= idx <= len(books)]

        def enqueue_context_books():
            rows = current_context_books()
            if not rows:
                return
            refs = []
            title_map = {}
            invalid = 0
            for b in rows:
                bid = str(b.get("book_id") or "").strip()
                title = str(b.get("title") or "").strip()
                if not bid or not bid.isdigit():
                    invalid += 1
                    continue
                refs.append(bid)
                title_map[bid] = title
            if not refs:
                messagebox.showinfo("无法加入队列", "所选条目没有有效的数字 bookId。", parent=win)
                return
            source_name = "微信榜单/分类：%s" % page_title
            added = self._enqueue_download_refs(refs, source=source_name, title_map=title_map)
            added_n = len(added)
            skipped = max(0, len(refs) - added_n)
            msg = "右键批量入队：选择 %d 本，新增 %d 本，重复/已存在 %d 本" % (
                len(rows), added_n, skipped)
            if invalid:
                msg += "，无有效 bookId %d 本" % invalid
            action_var.set(msg)
            self._append_log("[category] %s，来源=%s。\n" % (msg, source_name))

        def open_context_weread_books():
            rows = current_context_books()
            if not rows:
                return
            urls = []
            for b in rows:
                bid = str(b.get("book_id") or "").strip()
                title = str(b.get("title") or "").strip()
                url = weread_book_detail_url(bid, str(b.get("reader_url") or ""))
                if not url and title:
                    url = ROOT + "/web/search/books?keyword=" + urllib.parse.quote(title)
                if url and url not in urls:
                    urls.append(url)
            if not urls:
                messagebox.showinfo("没有链接", "所选条目没有可用的微信读书网页地址。", parent=win)
                return
            if len(urls) > 10:
                if not messagebox.askyesno(
                        "打开多个网页",
                        "当前选择 %d 本，将在浏览器中打开 %d 个标签页。是否继续？" %
                        (len(rows), len(urls)), parent=win):
                    return
            try:
                import webbrowser
                opened = 0
                for url in urls:
                    if webbrowser.open_new_tab(url):
                        opened += 1
                    else:
                        # 某些浏览器返回 False 但实际上仍会打开；仍继续后续项目。
                        opened += 1
                action_var.set("已请求打开 %d 个微信读书书目页面。" % opened)
            except Exception as exc:
                messagebox.showerror("打开网页失败", str(exc), parent=win)

        def copy_context_titles():
            rows = current_context_books()
            if not rows:
                return
            titles = [str(b.get("title") or "").strip() for b in rows]
            titles = [x for x in titles if x]
            if not titles:
                return
            text_value = "\n".join(titles)
            self.root.clipboard_clear()
            self.root.clipboard_append(text_value)
            if len(titles) == 1:
                action_var.set("已复制书名：《%s》" % titles[0])
            else:
                action_var.set("已复制 %d 本书名（每行一本）。" % len(titles))

        context_menu.add_command(label="加入下载队列", command=enqueue_context_books)
        context_menu.add_command(label="打开微信读书书目页面", command=open_context_weread_books)
        context_menu.add_separator()
        context_menu.add_command(label="复制书名", command=copy_context_titles)

        def on_category_right_click(event):
            iid = tree.identify_row(event.y)
            if not iid or iid not in iid_to_index:
                return "break"
            current = set(tree.selection())
            tree.focus(iid)
            # Windows 常规列表习惯：右键当前多选中的项目，不破坏已有多选；
            # 右键一个未选择项目时，才把它变成唯一选择。
            if iid not in current:
                tree.selection_set(iid)
            context_iid["value"] = iid
            update_status()
            count = max(1, len([x for x in tree.selection() if x in iid_to_index]))
            try:
                context_menu.entryconfig(0, label="加入下载队列（%d 本）" % count)
                context_menu.entryconfig(1, label="打开微信读书页面（%d 本）" % count)
                context_menu.entryconfig(3, label="复制书名（%d 本）" % count)
            except Exception:
                pass
            try:
                context_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    context_menu.grab_release()
                except Exception:
                    pass
            return "break"

        tree.bind("<Button-3>", on_category_right_click)

        tools=ttk.Frame(frm); tools.grid(row=3,column=0,sticky="ew",pady=(8,0)); ttk.Label(tools,textvariable=status_var,font=("Microsoft YaHei UI",10,"bold")).pack(side="left")
        ttk.Button(tools,text="全选",command=lambda:ctrl_a()).pack(side="left",padx=(12,4))
        ttk.Button(tools,text="全不选",command=lambda:(tree.selection_remove(tree.get_children("")),update_status())).pack(side="left",padx=4)
        def invert():
            cur=set(tree.selection()); all_iids=list(tree.get_children("")); tree.selection_set([x for x in all_iids if x not in cur]); update_status()
        ttk.Button(tools,text="反选",command=invert).pack(side="left",padx=4)
        ttk.Label(tools,text="支持 Ctrl 多选 / Shift 连选 / Ctrl+A").pack(side="left",padx=(12,0))

        range_box=ttk.Frame(frm); range_box.grid(row=4,column=0,sticky="ew",pady=(7,0)); ttk.Label(range_box,text="按序号范围：").pack(side="left")
        range_var=tk.StringVar(); range_entry=ttk.Entry(range_box,textvariable=range_var,width=30); range_entry.pack(side="left",padx=(4,6)); ttk.Label(range_box,text="例：1-50,70-90,105").pack(side="left")
        def select_range():
            indices,invalid=_parse_index_ranges(range_var.get(),len(books))
            if not indices: messagebox.showwarning("范围无效","没有解析到有效序号。",parent=win); return
            tree.selection_set(["wr_%05d"%i for i in indices if "wr_%05d"%i in iid_to_index]); update_status()
            if invalid: messagebox.showinfo("部分范围不可用","以下片段无效或超出范围：\n%s"%"、".join(invalid[:15]),parent=win)
        ttk.Button(range_box,text="按范围选择",command=select_range).pack(side="left",padx=(8,0)); range_entry.bind("<Return>",lambda _e:select_range())

        bottom=ttk.Frame(frm); bottom.grid(row=5,column=0,sticky="ew",pady=(10,0)); bottom.columnconfigure(0,weight=1)
        ttk.Label(bottom,textvariable=action_var).grid(row=0,column=0,sticky="w")
        stop_reason=str(meta.get("stop_reason") or "")
        if stop_reason and not complete: action_var.set("当前结果可能未完全加载：%s"%stop_reason)

        def selected_payload():
            indices=sorted(iid_to_index[i] for i in tree.selection() if i in iid_to_index)
            refs=[]; title_map={}
            for i in indices:
                b=books[i-1]; bid=str(b.get("book_id") or "")
                if bid and bid.isdigit(): refs.append(bid); title_map[bid]=str(b.get("title") or "")
            return indices,refs,title_map
        def enqueue(start_now=False):
            indices,refs,title_map=selected_payload()
            if not refs: messagebox.showwarning("尚未选择","请先选择至少一本可下载书籍。",parent=win); return
            source_name="微信榜单/分类：%s"%page_title
            added=self._enqueue_download_refs(refs,source=source_name,title_map=title_map)
            skipped=max(0,len(set(refs))-len(added))
            action_var.set("本次选择 %d 本：新增 %d，本已存在/重复跳过 %d；窗口保持打开。"%(len(set(refs)),len(added),skipped))
            self._append_log("[category] %s：选择 %d，本次新增 %d，重复/已存在 %d。\n"%(page_title,len(set(refs)),len(added),skipped))
            if start_now:
                if self.worker and self.worker.is_alive(): action_var.set(action_var.get()+" 当前已有任务运行，新任务已保留在队列。")
                else: self._start_persistent_queue(source=source_name)
        def save_result():
            try:
                save_meta=dict(meta or {})
                save_meta["category_result_version"] = CATEGORY_RESULT_VERSION
                path=self.saved_results.save("weread_category",page_url,page_title,books,meta=save_meta)
                action_var.set("结果已保存：%s"%os.path.basename(path)); self._append_log("[results] 已保存微信榜单/分类结果：%s\n"%path)
                messagebox.showinfo("已保存","当前榜单/分类结果已保存，可从主界面“已保存结果…”再次打开。",parent=win)
            except Exception as exc: messagebox.showerror("保存失败",str(exc),parent=win)
        btns=ttk.Frame(bottom); btns.grid(row=0,column=1,sticky="e")
        ttk.Button(btns,text="保存结果",command=save_result).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="加入并开始下载",command=lambda:enqueue(True)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="将选中书籍加入队列",command=lambda:enqueue(False)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="关闭",command=self._close_category_selector).pack(side="left")

    # ---------------------------------------------------------- 批量下载
    def _open_batch_dialog(self) -> None:
        """打开批量输入窗口：每行一个 Reader/bookDetail 链接或 bookId。"""
        from tkinter import messagebox
        # 下载进行中也允许继续批量添加；新增项目先进入统一队列。
        # 已经打开时直接置前，避免出现多个彼此不同步的批量窗口。
        try:
            if self._batch_dialog_window is not None and self._batch_dialog_window.winfo_exists():
                self._batch_dialog_window.lift()
                self._batch_dialog_window.focus_force()
                return
        except Exception:
            self._batch_dialog_window = None
            self._batch_dialog_text = None
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        self._batch_dialog_window = win
        win.title("批量下载（待批量 %d 本）" % len(self.batch_pending_refs))
        win.geometry("820x560")
        win.minsize(680, 440)
        win.transient(self.root)
        frm = ttk.Frame(win, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(
            frm,
            text="每行一个微信读书 bookId、Reader 链接或 bookDetail 链接；重复书籍会自动去重。",
        ).pack(anchor="w")
        ttk.Label(
            frm,
            text="批量任务顺序执行；单本失败会记录后继续下一本；开启剪贴板自动探测时，新 Reader 链接会实时追加到此列表。",
        ).pack(anchor="w", pady=(2, 6))
        txt = tk.Text(frm, wrap="none", height=18, font=("Consolas", 11), undo=True)
        txt.pack(fill="both", expand=True)
        self._batch_dialog_text = txt
        win.protocol("WM_DELETE_WINDOW", self._close_batch_dialog)

        # 自动探测到的待批量项目优先回填；上方当前输入也一并保留。
        prefill: List[str] = list(self.batch_pending_refs)
        current = self.book_var.get().strip()
        if current:
            cur_refs, _ = _parse_batch_book_refs(current)
            cur_id = cur_refs[0] if cur_refs else ""
            if not cur_id or cur_id not in set(prefill):
                prefill.append(current)
        if prefill:
            txt.insert("1.0", "\n".join(prefill) + "\n")

        count_var = tk.StringVar(value="0 本")
        def refresh_count(_event=None):
            refs, invalid = _parse_batch_book_refs(txt.get("1.0", "end"))
            extra = "；%d 行无法识别" % len(invalid) if invalid else ""
            count_var.set("有效 %d 本%s" % (len(refs), extra))
        txt.bind("<<Modified>>", lambda e: (txt.edit_modified(False), refresh_count()))
        txt.edit_modified(False)
        refresh_count()

        tools = ttk.Frame(frm)
        tools.pack(fill="x", pady=(8, 0))
        ttk.Label(tools, textvariable=count_var).pack(side="left")

        def paste_overwrite():
            try:
                clip = self.root.clipboard_get()
            except Exception:
                clip = ""
            if clip:
                txt.delete("1.0", "end")
                txt.insert("1.0", clip)
                refresh_count()

        def start_batch():
            raw = txt.get("1.0", "end")
            refs, invalid = _parse_batch_book_refs(raw)
            if not refs:
                messagebox.showwarning("没有有效书籍", "没有解析到有效的微信读书链接或 bookId。", parent=win)
                return
            if invalid:
                preview = "\n".join("- " + x[:120] for x in invalid[:8])
                if len(invalid) > 8:
                    preview += "\n- ……另 %d 行" % (len(invalid) - 8)
                ok = messagebox.askyesno(
                    "存在无法识别的行",
                    "以下内容将跳过：\n%s\n\n继续下载其余 %d 本吗？" % (preview, len(refs)),
                    parent=win,
                )
                if not ok:
                    return
            self._enqueue_download_refs(refs, source="批量输入")
            self._close_batch_dialog()
            if self._download_running():
                self._append_log("[batch] 正在下载中，本次新增 %d 本已追加到统一队列；当前批次结束后自动继续。\n" % len(refs))
            else:
                self._start_persistent_queue(source="批量输入")

        ttk.Button(tools, text="从剪贴板覆盖", command=paste_overwrite).pack(side="right")
        ttk.Button(tools, text="清空", command=lambda: (txt.delete("1.0", "end"), refresh_count())).pack(side="right", padx=6)
        ttk.Button(tools, text="取消", command=self._close_batch_dialog).pack(side="right", padx=6)
        ttk.Button(tools, text="开始批量下载", command=start_batch).pack(side="right", padx=6)
        txt.focus_set()

    def _batch_download_shelf_selection(self) -> None:
        from tkinter import messagebox
        sel = list(self.shelf_tree.selection()) if hasattr(self, "shelf_tree") else []
        if not sel:
            messagebox.showinfo("未选择书籍", "请在书架中用 Ctrl / Shift 选择一本或多本书。")
            return
        refs: List[str] = []
        unsupported: List[str] = []
        for iid in sel:
            book = self.shelf_item_map.get(iid) or {}
            book_id = str(book.get("book_id") or "").strip()
            if book.get("supported", book_id.isdigit()) and book_id.isdigit():
                refs.append(book_id)
            else:
                unsupported.append(str(book.get("title") or book_id or "未知项目"))
        refs = list(dict.fromkeys(refs))
        if not refs:
            messagebox.showwarning("没有可下载书籍", "所选项目都不是当前正文流程支持的数字 bookId。")
            return
        if unsupported:
            self._append_log("\n[batch] 已跳过 %d 个暂不支持的书架项目：%s\n" % (
                len(unsupported), "、".join(unsupported[:6]) + ("……" if len(unsupported) > 6 else "")))
        title_map = {
            str((self.shelf_item_map.get(iid) or {}).get("book_id") or ""):
            str((self.shelf_item_map.get(iid) or {}).get("title") or "")
            for iid in sel
        }
        self._enqueue_download_refs(refs, source="书架多选", title_map=title_map)
        if self._download_running():
            self._append_log("[shelf] 正在下载中，书架所选 %d 本已追加到队列；当前批次结束后自动继续。\n" % len(refs))
        else:
            self._start_persistent_queue(source="书架多选")

    def _batch_retry_path(self, out_root: Optional[str] = None) -> str:
        out = (out_root or self.out_var.get().strip() or "").strip()
        return os.path.join(out, ".weread_batch_retry.json") if out else ""

    def _save_batch_retry_refs(self, refs: List[str], out_root: Optional[str] = None) -> None:
        refs = list(dict.fromkeys(str(x).strip() for x in refs if str(x).strip()))
        path = self._batch_retry_path(out_root)
        self.batch_retry_refs = refs
        self.batch_retry_file = path
        if not path:
            return
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if refs:
                payload = {
                    "version": 1,
                    "savedAt": int(time.time()),
                    "books": refs,
                }
                with open(path, "w", encoding="utf-8") as fp:
                    json.dump(payload, fp, ensure_ascii=False, indent=2)
            elif os.path.isfile(path):
                os.remove(path)
        except Exception as e:
            self._append_log("[batch] 保存失败续传队列失败：%s\n" % e)

    def _load_batch_retry_refs(self) -> List[str]:
        # 内存里已有时优先；否则从当前输出目录恢复，支持程序重启后继续。
        if self.batch_retry_refs:
            return list(self.batch_retry_refs)
        path = self._batch_retry_path()
        if not path or not os.path.isfile(path):
            return []
        try:
            with open(path, "r", encoding="utf-8") as fp:
                payload = json.load(fp)
            refs = payload.get("books") if isinstance(payload, dict) else []
            refs = list(dict.fromkeys(str(x).strip() for x in (refs or []) if str(x).strip()))
            self.batch_retry_refs = refs
            self.batch_retry_file = path
            return refs
        except Exception as e:
            self._append_log("[batch] 读取失败续传队列失败：%s\n" % e)
            return []

    def _retry_failed_batch(self) -> None:
        from tkinter import messagebox
        if self.worker and self.worker.is_alive():
            messagebox.showinfo("正在运行", "请等待当前任务结束，或先点击‘停止’。")
            return

        # 先导入 v2.7-v3.6 的旧失败队列，完成一次向 v3.7 统一队列的迁移。
        legacy = self._load_batch_retry_refs()
        if legacy:
            self._enqueue_download_refs(legacy, source="旧版失败队列迁移")
            self._save_batch_retry_refs([])

        refs = self.download_tasks.retry_failed()
        # 迁移进来的旧任务可能已经是 queued；一并执行所有待下载项。
        queued = self.download_tasks.refs(("queued",))
        if not queued:
            messagebox.showinfo("没有待续传书籍", "当前统一队列中没有失败、停止或待下载的书籍。")
            return
        self._refresh_download_queue_ui()
        self._append_log("\n[queue] 重试失败/未完成：%d 本；统一队列当前待下载 %d 本。将保留 .resume 断点。\n" % (
            len(refs), len(queued)))
        self._start_batch(
            queued, source="失败/未完成续传", force_resume=True,
            title_map={str(x.get("book_id")): str(x.get("title") or "") for x in self.download_tasks.items},
            queue_managed=True)

    def _validate_common_inputs(self):
        from tkinter import messagebox
        cookie = self.cookie_var.get().strip()
        out = self.out_var.get().strip()
        if not cookie or not os.path.isfile(cookie):
            messagebox.showwarning("缺少 Cookie", "请选择有效的 Netscape Cookie 文件。")
            return None
        if not out:
            messagebox.showwarning("缺少输出目录", "请选择输出目录。")
            return None
        try:
            limit = int(self.limit_var.get() or "0")
            skip = int(self.skip_var.get() or "0")
            sleep_s = float(self.sleep_var.get() or "0.3")
            chapter_sleep = float(self.chapter_sleep_var.get() or "0.8")
            if min(limit, skip) < 0 or sleep_s < 0 or chapter_sleep < 0:
                raise ValueError
        except ValueError:
            messagebox.showwarning("参数错误", "章节数量和时间间隔必须是非负数字。")
            return None
        self._save_settings()
        return cookie, out, limit, skip, sleep_s, chapter_sleep

    def _make_job_args(self, book: str, common, list_only: bool = False, force_resume: bool = False) -> List[str]:
        cookie, out, limit, skip, sleep_s, chapter_sleep = common
        args = [
            book,
            "--cookie-file", cookie,
            "--out-root", out,
            "--limit", str(limit),
            "--skip", str(skip),
            "--sleep", str(sleep_s),
            "--chapter-sleep", str(chapter_sleep),
        ]
        if list_only:
            args.append("--list")
        # “重试失败”必须续用已有 .resume；即使界面仍勾着“全部重下”，也不传 --fresh。
        if self.fresh_var.get() and not force_resume:
            args.append("--fresh")
        if self.no_renew_var.get():
            args.append("--no-renew")
        if self.keep_workspace_var.get():
            args.append("--keep-workspace")
        if self.dump_meta_var.get():
            args.append("--dump-meta")
        return args

    def _set_running_controls(self, running: bool) -> None:
        """只锁定“第二个正文下载”入口；辅助浏览/匹配/书架/批量添加保持可用。"""
        self.start_btn.configure(state="disabled" if running else "normal")
        # 读取目录、批量添加、分类/豆瓣工作区、书架读取均允许与正文下载并行。
        for name in ("list_btn", "batch_btn", "category_btn", "douban_btn",
                     "shelf_batch_btn", "queue_remove_btn", "queue_clear_btn",
                     "queue_clear_all_btn"):
            btn = getattr(self, name, None)
            if btn is not None:
                try:
                    btn.configure(state="normal")
                except Exception:
                    pass
        # shelf_btn 仅由书架自己的后台任务决定是否暂时禁用。
        if hasattr(self, "shelf_btn") and not self._aux_running("shelf"):
            self.shelf_btn.configure(state="normal")
        if hasattr(self, "retry_batch_btn"):
            self.retry_batch_btn.configure(state="disabled" if running else "normal")
        if hasattr(self, "queue_start_btn"):
            self.queue_start_btn.configure(state="disabled" if running else "normal")
        if hasattr(self, "pause_btn"):
            self.pause_btn.configure(state="normal" if running else "disabled")
        if hasattr(self, "skip_btn"):
            self.skip_btn.configure(state="normal" if (running and self.batch_mode) else "disabled")
        self.stop_btn.configure(state="normal" if running else "disabled")
        if not running:
            self.pause_event.clear()
            self.skip_event.clear()
            self.paused = False
            if hasattr(self, "pause_btn"):
                self.pause_btn.configure(text="暂停")


    def _start_batch(self, refs: List[str], source: str = "批量输入", force_resume: bool = False,
                     title_map: Optional[Dict[str, str]] = None, queue_managed: bool = False) -> None:
        import threading
        from tkinter import messagebox
        if self.worker and self.worker.is_alive():
            return
        common = self._validate_common_inputs()
        if not common:
            return
        refs = list(dict.fromkeys(str(x).strip() for x in refs if str(x).strip()))
        if not refs:
            messagebox.showwarning("没有有效书籍", "批量队列为空。")
            return
        if not queue_managed:
            self._enqueue_download_refs(refs, source=source, title_map=title_map or {})
        self.batch_active_refs = set(refs)
        self.batch_excluded_ids.clear()
        self.removed_during_batch_ids.clear()
        self.remove_after_skip_ids.clear()
        os.makedirs(common[1], exist_ok=True)
        self.cancel_event.clear()
        self.pause_event.clear()
        self.skip_event.clear()
        self.paused = False
        self.batch_mode = True
        self.batch_current = 0
        self.batch_total = len(refs)
        self.batch_success = 0
        self.batch_failed = 0
        self.batch_excluded = 0
        self.batch_book_titles = dict(title_map or {})
        self.current_book_id = ""
        self.progress_var.set(0)
        self.status_var.set("批量 0/%d" % self.batch_total)
        self.current_book_var.set("当前下载：等待开始（共 %d 本）" % self.batch_total)
        self.batch_stats_var.set("批量统计：总计 %d｜成功 0｜失败 0｜待处理 %d" % (self.batch_total, self.batch_total))
        self._set_running_controls(True)
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("[batch] %s：共 %d 本，按顺序下载。\n" % (source, len(refs)))
        # 所有 Tk 变量都在主线程读取并固化为参数，后台线程不直接访问 Tk。
        # 普通新批次遵从“全部重下”；失败续传批次强制保留断点。
        jobs = [(book, self._make_job_args(book, common, False, force_resume=force_resume)) for book in refs]
        self.worker = threading.Thread(
            target=self._worker_run_batch,
            args=(jobs, common),
            daemon=True,
        )
        self.worker.start()

    def _worker_run_batch(self, jobs: List[Tuple[str, List[str]]], common) -> None:
        import contextlib
        import traceback
        _set_gui_thread_control(self.cancel_event, self.pause_event, self.skip_event)
        writer = _QueueWriter(self.queue)
        success = 0
        failed: List[Tuple[str, int]] = []
        excluded = 0
        cancelled = False
        current_idx = 0
        last_completed_idx = 0
        current_book_started = False
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                for idx, (book, args) in enumerate(jobs, 1):
                    current_idx = idx
                    # v4.16：批次运行期间允许从队列剔除尚未开始的书。
                    # 工作线程在真正开始前再次核对持久队列/排除集合，避免快照中的旧任务继续下载。
                    row = self.download_tasks.get(book)
                    if book in self.batch_excluded_ids or row is None:
                        excluded += 1
                        self.batch_excluded_ids.discard(book)
                        self.queue.put(("batch_book_excluded", {
                            "current": idx, "total": len(jobs), "book": book, "excluded": excluded,
                        }))
                        writer.write("[batch %d/%d] ⊘ 已从队列剔除，跳过：%s\n" % (idx, len(jobs), book))
                        last_completed_idx = idx
                        continue
                    # 若上一书恰好在用户点击“跳过”前已经自行结束，不能误跳过下一本。
                    if self.skip_event.is_set():
                        self.skip_event.clear()
                    _check_gui_cancel()
                    self.active_download_book_id = book
                    current_book_started = True
                    self.queue.put(("task_status", {"book": book, "status": "running"}))
                    self.queue.put(("batch_book_start", {"current": idx, "total": len(jobs), "book": book}))
                    writer.write("\n" + "=" * 72 + "\n")
                    writer.write("[batch %d/%d] 开始：%s\n" % (idx, len(jobs), book))
                    code = 1
                    skipped_current = False
                    try:
                        code = main(args)
                    except SkipCurrentBook:
                        skipped_current = True
                        code = 125
                        writer.write("\n[batch] 用户跳过当前书；已保留 .resume，继续下一本。\n")
                    except KeyboardInterrupt:
                        raise
                    except SystemExit as e:
                        code = int(e.code or 0) if isinstance(e.code, (int, type(None))) else 2
                    except WeReadError as exc:
                        writer.write("\n[batch] 本书失败 [%s]：%s\n" % (exc.category, str(exc)))
                        code = 1
                    except Exception:
                        writer.write("\n[batch] 本书发生内部异常：\n" + traceback.format_exc() + "\n")
                        code = 1
                    if code == 0:
                        success += 1
                        self.queue.put(("task_status", {"book": book, "status": "completed", "code": 0}))
                        writer.write("[batch %d/%d] ✓ 本书完成\n" % (idx, len(jobs)))
                    elif skipped_current:
                        failed.append((book, code))
                        self.queue.put(("task_status", {
                            "book": book, "status": "stopped", "code": code,
                            "error": "用户跳过当前书籍",
                        }))
                        writer.write("[batch %d/%d] ↷ 已跳过当前书，继续下一本\n" % (idx, len(jobs)))
                    else:
                        failed.append((book, code))
                        self.queue.put(("task_status", {
                            "book": book, "status": "failed", "code": code,
                            "error": "下载失败（code=%s）" % code,
                        }))
                        writer.write("[batch %d/%d] ✗ 本书失败（code=%s），已保留在统一队列，继续下一本\n" % (idx, len(jobs), code))
                    self.queue.put(("batch_book_done", {
                        "current": idx, "total": len(jobs), "book": book,
                        "code": code, "success": success, "failed": len(failed),
                    }))
                    last_completed_idx = idx
                    current_book_started = False
                    self.active_download_book_id = ""
                    if idx < len(jobs):
                        wait_s = max(1.0, float(common[5] or 0.0))
                        deadline = time.time() + wait_s
                        while time.time() < deadline:
                            if self.skip_event.is_set():
                                self.skip_event.clear()
                            _check_gui_cancel()
                            time.sleep(min(0.2, max(0.0, deadline - time.time())))
        except KeyboardInterrupt:
            cancelled = True
            # 当前书可能已写入一部分 checkpoint；当前书 + 尚未开始的书都应进入续传队列。
            # last_completed_idx 是已经完整跑完（成功或失败）的书数。若在某本书内部停止，
            # 它尚未计入 completed，因此 jobs[last_completed_idx:] 正好从当前书开始；
            # 若在两本书之间停止，则从下一本开始，不重复已经完成的书。
            start = max(0, last_completed_idx)
            already_failed = {b for b, _ in failed}
            for offset, (book, _args) in enumerate(jobs[start:]):
                # 用户在下载期间已经从队列剔除的未来任务不能因“停止全部”被重新加回来。
                if book in self.batch_excluded_ids or self.download_tasks.get(book) is None:
                    continue
                # 若确实在某本书内部中断，只有第一本属于“停止中的任务”；
                # 尚未开始的任务不是失败，不放进 failed_items，继续保持 queued。
                is_interrupted_book = bool(current_book_started and offset == 0)
                if is_interrupted_book and book not in already_failed:
                    failed.append((book, 130))
                    already_failed.add(book)
                status = "stopped" if is_interrupted_book else "queued"
                self.queue.put(("task_status", {
                    "book": book, "status": status,
                    "code": 130 if is_interrupted_book else None,
                    "error": "用户停止任务" if is_interrupted_book else "",
                }))
            writer.write("\n  ⏸ 批量任务已停止；正在下载的书保留断点，尚未开始的任务继续保留为待下载。\n")
        finally:
            self.active_download_book_id = ""
            writer.flush()
            _clear_gui_thread_control()
            final_code = 130 if cancelled else (0 if not failed else 2)
            self.queue.put(("done", {
                "code": final_code,
                "cancelled": cancelled,
                "list_only": False,
                "batch": True,
                "total": len(jobs),
                "success": success,
                "failed": len(failed),
                "excluded": excluded,
                "failed_items": failed,
                "out_root": common[1],
            }))

    def _validate_inputs(self):
        from tkinter import messagebox
        book = self.book_var.get().strip()
        if not book:
            messagebox.showwarning("缺少书籍", "请输入微信读书 bookId、Reader 链接或分类页链接。")
            return None
        common = self._validate_common_inputs()
        if not common:
            return None
        return (book,) + common

    def _start_single_job(self, book: str, list_only: bool = False, source: str = "单本输入",
                          common=None, track_retry: bool = False) -> None:
        """启动一个确定 bookId/链接的单本任务；供普通输入和智能队列共同调用。"""
        import threading
        if self.worker and self.worker.is_alive():
            return
        if common is None:
            common = self._validate_common_inputs()
        if not common:
            return
        cookie, out, limit, skip, sleep_s, chapter_sleep = common
        os.makedirs(out, exist_ok=True)
        args = self._make_job_args(book, common, list_only)

        if not list_only:
            self._enqueue_download_refs([book], source=source or "单本输入")
            bid = parse_book_ref(str(book)) or str(book).strip()
            try:
                self.download_tasks.mark(bid, "running")
                self._refresh_download_queue_ui()
            except Exception:
                pass
        self.smart_single_ref = str(book).strip() if (track_retry and not list_only) else ""
        self.cancel_event.clear()
        self.pause_event.clear()
        self.skip_event.clear()
        self.paused = False
        self.progress_var.set(0)
        self.status_var.set("读取目录…" if list_only else "正在下载…")
        self.current_book_id = parse_book_ref(str(book)) or str(book).strip()
        if not list_only:
            self._reset_download_detail(self.current_book_id, "")
        self.current_book_var.set(("正在读取目录：" if list_only else "正在读取书籍信息：") + str(book).strip())
        self.batch_stats_var.set("批量统计：—")
        self.batch_mode = False
        self._set_running_controls(True)
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("开始：%s%s\n" % (book, ("（%s）" % source) if source else ""))

        self.worker = threading.Thread(target=self._worker_run, args=(args, list_only), daemon=True)
        self.worker.start()

    def _start_list_only_aux(self, book: str, common) -> None:
        """正文下载进行中也可独立读取另一书的目录。"""
        from tkinter import messagebox
        if self._aux_running("catalog"):
            messagebox.showinfo("正在读取目录", "已有目录读取任务正在后台运行，请稍候。", parent=self.root)
            return
        cookie = str(common[0] or "")
        bid = str(parse_book_ref(str(book)) or str(book)).strip()
        if not bid.isdigit():
            messagebox.showwarning("无法识别书籍", "请输入有效的微信读书 bookId 或 Reader 链接。", parent=self.root)
            return
        self._append_log("[catalog] 后台读取目录：bookId=%s；当前正文下载不会暂停。\n" % bid)
        self._start_aux_thread("catalog", self._worker_list_catalog, args=(bid, cookie))

    def _worker_list_catalog(self, book_id: str, cookie_file: str) -> None:
        _set_gui_thread_control(None, None, None)
        try:
            client = WeReadClient(cookie_file if cookie_file and os.path.isfile(cookie_file) else None, None)
            reader_url = ROOT + "/web/reader/" + weread_e(book_id)
            page = client.get_text(reader_url, referer=ROOT + "/")
            title = book_id
            author = ""
            try:
                state_obj = extract_initial_state(page)
                reader = state_obj.get("reader", {}) if isinstance(state_obj, dict) else {}
                info = reader.get("bookInfo", {}) if isinstance(reader, dict) else {}
                if isinstance(info, dict):
                    title = str(info.get("title") or title)
                    author = str(info.get("author") or "")
            except Exception:
                pass
            record, chapters = fetch_catalog(client, book_id, reader_url)
            chapters = readable_chapters(chapters)
            book_obj = (record.get("book", {}) if isinstance(record, dict) else {}) or {}
            title = str(book_obj.get("title") or (record.get("title") if isinstance(record, dict) else "") or title)
            author = str(book_obj.get("author") or (record.get("author") if isinstance(record, dict) else "") or author)
            self.queue.put(("catalog_result", {
                "book_id": book_id, "title": title, "author": author,
                "chapters": [{"index": i, "title": c.title, "level": c.level, "words": c.words}
                             for i, c in enumerate(chapters, 1)]
            }))
        except Exception as exc:
            self.queue.put(("catalog_error", {"book_id": book_id, "error": str(exc)}))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("catalog_done", None))

    def _start_job(self, list_only: bool) -> None:
        """统一入口：下载任务全部进入持久化队列；“读取目录”仍是只读单本操作。"""
        if self.worker and self.worker.is_alive() and not list_only:
            return

        douban_url = _normalize_douban_booklist_url(self.book_var.get())
        if douban_url:
            self._start_douban_fetch(douban_url)
            return
        category_url = _normalize_category_url(self.book_var.get())
        if category_url:
            self._start_category_fetch(category_url)
            return

        if list_only:
            v = self._validate_inputs()
            if not v:
                return
            book, cookie, out, limit, skip, sleep_s, chapter_sleep = v
            common = (cookie, out, limit, skip, sleep_s, chapter_sleep)
            if self._download_running():
                self._start_list_only_aux(book, common)
            else:
                self._start_single_job(book, True, source="单本目录", common=common)
            return

        current = self.book_var.get().strip()
        if current:
            refs, invalid = _parse_batch_book_refs(current)
            if refs:
                self._enqueue_download_refs(refs, source="单本输入")
            elif invalid:
                from tkinter import messagebox
                messagebox.showwarning("无法识别书籍", "请输入有效的微信读书 bookId 或 Reader 链接。")
                return

        refs = self.download_tasks.refs(("queued",))
        if not refs:
            from tkinter import messagebox
            messagebox.showwarning("没有待下载任务", "请输入书籍链接/ID，或先通过剪贴板、书架、分类页加入下载队列。")
            return
        self._append_log("\\n[queue] ‘开始下载’启动统一持久化队列：%d 本。\\n" % len(refs))
        self._start_persistent_queue(source="开始下载")

    def _worker_run(self, args, list_only: bool) -> None:
        import contextlib
        import traceback
        _set_gui_thread_control(self.cancel_event, self.pause_event, self.skip_event)
        writer = _QueueWriter(self.queue)
        code = 1
        cancelled = False
        try:
            with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
                code = main(args)
        except KeyboardInterrupt:
            cancelled = True
            writer.write("\n  ⏸ 已停止。当前断点工作区已保留，可稍后继续。\n")
            code = 130
        except SystemExit as e:
            code = int(e.code or 0) if isinstance(e.code, (int, type(None))) else 2
        except WeReadError as exc:
            writer.write("\n[错误][%s] %s\n" % (exc.category, str(exc)))
            code = 1
        except Exception:
            writer.write("\n[错误][程序内部错误]\n" + traceback.format_exc() + "\n")
            code = 1
        finally:
            writer.flush()
            _clear_gui_thread_control()
            self.queue.put(("done", {"code": code, "cancelled": cancelled, "list_only": list_only}))

    def _stop_job(self) -> None:
        if self.worker and self.worker.is_alive():
            self.pause_event.clear()
            self.paused = False
            self.cancel_event.set()
            self.status_var.set("正在停止…")
            self.stop_btn.configure(state="disabled")
            self._append_log("\n[GUI] 已请求停止；当前网络请求结束后停止。\n")

    def _poll_queue(self) -> None:
        import queue as _queue
        try:
            while True:
                kind, payload = self.queue.get_nowait()
                if kind == "tray_show":
                    self._show_from_tray()
                elif kind == "tray_exit":
                    self._on_close()
                    return
                elif kind == "log":
                    self._append_log(payload)
                    self._parse_progress(payload)
                elif kind == "task_status":
                    book_id = str((payload or {}).get("book") or "").strip()
                    status = str((payload or {}).get("status") or "").strip()
                    if book_id and status:
                        try:
                            self.download_tasks.mark(
                                book_id, status,
                                code=(payload or {}).get("code"),
                                error=str((payload or {}).get("error") or ""))
                            if status in ("completed", "failed", "stopped"):
                                row = self.download_tasks.get(book_id) or {}
                                self.download_history.add(
                                    book_id=book_id,
                                    title=str(row.get("title") or self.batch_book_titles.get(book_id, "")),
                                    source=str(row.get("source") or ""),
                                    status=status,
                                    code=(payload or {}).get("code"),
                                    error=str((payload or {}).get("error") or ""))
                        except Exception as e:
                            self._append_log("[queue] 更新任务状态失败：%s\n" % e)
                        if status == "stopped" and book_id in self.remove_after_skip_ids:
                            try:
                                self.download_tasks.remove([book_id])
                                self.remove_after_skip_ids.discard(book_id)
                                self.removed_during_batch_ids.add(book_id)
                                self._append_log("[queue] 当前书已跳过并从队列剔除：%s\n" % book_id)
                            except Exception as exc:
                                self._append_log("[queue] 跳过后剔除失败：%s\n" % exc)
                        self._refresh_download_queue_ui()
                elif kind == "queue_title":
                    bid = str((payload or {}).get("book_id") or "")
                    title = str((payload or {}).get("title") or "").strip()
                    if bid and title:
                        try:
                            self.download_tasks.update_title(bid, title)
                            self.batch_book_titles[bid] = title
                            self._refresh_download_queue_ui()
                        except Exception as exc:
                            self._append_log("[queue] 更新后台书名失败：%s\n" % exc)
                elif kind == "title_resolver_done":
                    self._finish_aux_thread("titles")
                    with self.title_resolve_lock:
                        has_more_titles = bool(self.title_resolve_pending)
                    if has_more_titles:
                        cookie = str(self.cookie_var.get() or "").strip()
                        self._start_aux_thread("titles", self._worker_resolve_queue_titles, args=(cookie,))
                elif kind == "done":
                    self._job_done(payload)
                elif kind == "batch_book_start":
                    self.batch_current = int(payload.get("current") or 0)
                    self.batch_total = int(payload.get("total") or self.batch_total or 0)
                    self.current_book_id = str(payload.get("book") or "").strip()
                    known_title = self.batch_book_titles.get(self.current_book_id, "")
                    self._reset_download_detail(self.current_book_id, known_title)
                    if known_title:
                        self.current_book_var.set("正在下载 [%d/%d]：《%s》" % (
                            self.batch_current, self.batch_total, known_title))
                    else:
                        self.current_book_var.set("正在下载 [%d/%d]：bookId %s（正在读取书名）" % (
                            self.batch_current, self.batch_total, self.current_book_id))
                    self.status_var.set("批量 %d/%d · 准备中" % (self.batch_current, self.batch_total))
                    pending = max(0, self.batch_total - self.batch_success - self.batch_failed - self.batch_excluded)
                    self.batch_stats_var.set("批量统计：总计 %d｜成功 %d｜失败 %d｜剔除 %d｜待处理 %d" % (
                        self.batch_total, self.batch_success, self.batch_failed, self.batch_excluded, pending))
                    if self.batch_total:
                        self.progress_var.set((self.batch_current - 1) * 100.0 / self.batch_total)
                elif kind == "batch_book_excluded":
                    book_id = str((payload or {}).get("book") or "")
                    current = int((payload or {}).get("current") or 0)
                    total = int((payload or {}).get("total") or self.batch_total or 0)
                    self.batch_excluded = max(self.batch_excluded, int((payload or {}).get("excluded") or 0))
                    pending = max(0, self.batch_total - self.batch_success - self.batch_failed - self.batch_excluded)
                    self.batch_stats_var.set("批量统计：总计 %d｜成功 %d｜失败/跳过 %d｜剔除 %d｜待处理 %d" % (
                        self.batch_total, self.batch_success, self.batch_failed, self.batch_excluded, pending))
                    self._append_log("[queue] 批次执行时检测到任务已被剔除：%s（%d/%d）。\n" % (book_id, current, total))
                    self._refresh_download_queue_ui()
                elif kind == "batch_book_done":
                    self.batch_current = int(payload.get("current") or self.batch_current)
                    self.batch_success = int(payload.get("success") or 0)
                    self.batch_failed = int(payload.get("failed") or 0)
                    book_id = str(payload.get("book") or self.current_book_id or "").strip()
                    code = int(payload.get("code") or 0)
                    title = self.batch_book_titles.get(book_id, "")
                    result_word = "已完成" if code == 0 else ("已跳过" if code == 125 else "失败")
                    if code == 125:
                        for row in self.download_detail_rows.values():
                            if row.get("status") == "当前":
                                row["status"] = "已跳过"
                        self._refresh_download_detail_tree()
                    elif code not in (0, 125):
                        for row in self.download_detail_rows.values():
                            if row.get("status") == "当前":
                                row["status"] = "失败"
                        self._refresh_download_detail_tree()
                    if title:
                        self.current_book_var.set("%s [%d/%d]：《%s》" % (
                            result_word, self.batch_current, self.batch_total, title))
                    elif book_id:
                        self.current_book_var.set("%s [%d/%d]：bookId %s" % (
                            result_word, self.batch_current, self.batch_total, book_id))
                    if self.batch_total:
                        self.progress_var.set(self.batch_current * 100.0 / self.batch_total)
                    pending = max(0, self.batch_total - self.batch_success - self.batch_failed - self.batch_excluded)
                    self.batch_stats_var.set("批量统计：总计 %d｜成功 %d｜失败/跳过 %d｜剔除 %d｜待处理 %d" % (
                        self.batch_total, self.batch_success, self.batch_failed, self.batch_excluded, pending))
                    self.status_var.set("批量 %d/%d · 成功%d 异常/跳过%d" % (
                        self.batch_current, self.batch_total, self.batch_success, self.batch_failed))
                    self.current_book_id = ""
                elif kind == "douban_progress":
                    stage = str((payload or {}).get("stage") or "")
                    if not self._download_running():
                        if stage == "parse":
                            loaded = int((payload or {}).get("loaded") or 0)
                            page_no = int((payload or {}).get("page") or 0)
                            self.status_var.set("豆瓣书单解析 · 已加载 %d 本" % loaded)
                            self.current_book_var.set("正在读取豆瓣书单：第 %d 页 · 累计 %d 本" % (page_no, loaded))
                        else:
                            cur = int((payload or {}).get("current") or 0)
                            total = int((payload or {}).get("total") or 0)
                            title = str((payload or {}).get("title") or "")
                            matched = int((payload or {}).get("matched") or 0)
                            review = int((payload or {}).get("review") or 0)
                            missing = int((payload or {}).get("not_found") or 0)
                            search_error = int((payload or {}).get("search_error") or 0)
                            empty_books = int((payload or {}).get("empty_books") or 0)
                            self.status_var.set("豆瓣→微信读书匹配 %d/%d" % (cur, total))
                            self.current_book_var.set("正在匹配 [%d/%d]：《%s》" % (cur, total, title))
                            self.batch_stats_var.set("匹配统计：已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜异常 %d" % (
                                matched, review, missing, empty_books, search_error))
                            if total:
                                self.progress_var.set(cur * 100.0 / total)
                elif kind == "douban_match_results":
                    results = list((payload or {}).get("results") or [])
                    page_title = str((payload or {}).get("title") or "豆瓣书单")
                    source_url = str((payload or {}).get("url") or "")
                    meta = (payload or {}).get("meta") or {}
                    options = _normalize_douban_match_options((payload or {}).get("match_options") or {
                        "mode": meta.get("match_mode") or getattr(self, "douban_match_mode", "balanced")
                    })
                    matched = int(meta.get("matched") or 0)
                    review = int(meta.get("review") or 0)
                    missing = int(meta.get("not_found") or 0)
                    search_error = int(meta.get("search_error") or 0)
                    empty_books = int(meta.get("empty_books") or 0)
                    self._apply_douban_match_options(options)
                    try:
                        saved_path = self.saved_results.save(
                            "douban_match", source_url, page_title, results, meta=meta, options=options)
                        self._append_log("[results] 已自动保存豆瓣匹配结果：%s。\n" % saved_path)
                    except Exception as exc:
                        self._append_log("[results] 自动保存豆瓣匹配结果失败：%s\n" % exc)
                    cb = getattr(self, "_saved_results_refresh", None)
                    if callable(cb):
                        try:
                            cb()
                        except Exception:
                            pass
                    if not self._download_running():
                        self.progress_var.set(100)
                        self.status_var.set("豆瓣匹配完成 · %d 本" % len(results))
                        self.current_book_var.set("豆瓣书单：%s（等待选择）" % page_title)
                        self.batch_stats_var.set("匹配统计：已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜异常 %d" % (
                            matched, review, missing, empty_books, search_error))
                    self._append_log("[douban] 匹配完成：总计 %d｜已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜搜索异常 %d｜策略 %s。\n" % (
                        len(results), matched, review, missing, empty_books, search_error,
                        _douban_match_profile_label(options.get("mode", "balanced"))))
                    if str(meta.get("open_origin") or "") != "saved_update":
                        self._show_douban_match_selector(source_url, page_title, results, meta, match_options=options)
                    else:
                        self._append_log("[results] 已在后台更新保存的豆瓣书单；右侧预览已刷新。\n")
                elif kind == "douban_error":
                    if not self._download_running():
                        self.status_var.set("豆瓣书单匹配失败")
                        self.current_book_var.set("豆瓣书单匹配失败")
                    self._append_log("[douban] 匹配失败：%s\n" % payload)
                    try:
                        from tkinter import messagebox
                        messagebox.showerror("豆瓣书单匹配失败", str(payload).split("\n\n", 1)[0], parent=self.root)
                    except Exception:
                        pass
                elif kind == "douban_cancelled":
                    if not self._download_running():
                        self.status_var.set("豆瓣书单匹配已停止")
                        self.current_book_var.set("豆瓣书单匹配已停止")
                    self._append_log("[douban] 用户已停止豆瓣书单匹配。\n")
                elif kind == "douban_done":
                    self._finish_aux_thread("douban")
                elif kind == "category_progress":
                    loaded = int(payload.get("loaded") or 0)
                    page_no = int(payload.get("page") or 0)
                    total = int(payload.get("total") or 0)
                    if not self._download_running():
                        if total:
                            self.status_var.set("分类页动态加载 · %d/%d 本" % (loaded, total))
                            self.current_book_var.set("正在加载分类/榜单：第 %d 页 · %d/%d 本" % (page_no, loaded, total))
                        else:
                            self.status_var.set("分类页动态加载 · 已加载 %d 本" % loaded)
                            self.current_book_var.set("正在加载分类/榜单：第 %d 页 · 已加载 %d 本" % (page_no, loaded))
                elif kind == "category_books":
                    books = payload.get("books") or []
                    page_title = str(payload.get("title") or "微信读书分类页")
                    page_url = str(payload.get("url") or "")
                    meta = payload.get("meta") or {}
                    try:
                        saved_path = self.saved_results.save(
                            "weread_category", page_url, page_title, books, meta=meta)
                        self._append_log("[results] 已自动保存微信榜单/分类结果：%s。\n" % saved_path)
                    except Exception as exc:
                        self._append_log("[results] 自动保存微信榜单结果失败：%s\n" % exc)
                    cb = getattr(self, "_saved_results_refresh", None)
                    if callable(cb):
                        try:
                            cb()
                        except Exception:
                            pass
                    self._append_log("[category] 解析完成：%s，共加载 %d 本可下载书籍。来源：%s。\n" % (
                        page_title, len(books), meta.get("source") or "未知"))
                    if meta.get("total_count"):
                        self._append_log("[category] 官方 totalCount=%s；分页 %s 页；停止原因：%s。\n" % (
                            meta.get("total_count"), meta.get("pages"), meta.get("stop_reason") or "—"))
                    if not self._download_running():
                        self.status_var.set("分类页解析完成 · %d 本" % len(books))
                        self.current_book_var.set("分类页：%s（%d 本，等待选择）" % (page_title, len(books)))
                    if str(meta.get("open_origin") or "") != "saved_update":
                        self._show_category_selector(page_url, page_title, books, meta)
                    else:
                        self._append_log("[results] 已在后台更新保存的微信书榜/分类；右侧预览已刷新。\n")
                elif kind == "category_error":
                    if not self._download_running():
                        self.status_var.set("分类页解析失败")
                        self.current_book_var.set("分类页解析失败")
                    self._append_log("[category] 解析失败：%s\n" % payload)
                    try:
                        from tkinter import messagebox
                        messagebox.showerror("分类页解析失败", str(payload).split("\n\n", 1)[0], parent=self.root)
                    except Exception:
                        pass
                elif kind == "category_cancelled":
                    if not self._download_running():
                        self.status_var.set("分类页解析已停止")
                        self.current_book_var.set("分类页解析已停止")
                    self._append_log("[category] 用户已停止分类页解析。\n")
                elif kind == "category_done":
                    self._finish_aux_thread("category")
                elif kind == "catalog_result":
                    bid = str((payload or {}).get("book_id") or "")
                    title = str((payload or {}).get("title") or bid)
                    chapters = list((payload or {}).get("chapters") or [])
                    try:
                        if bid and title:
                            self.download_tasks.update_title(bid, title)
                            self._refresh_download_queue_ui()
                    except Exception:
                        pass
                    self._append_log("[catalog] 《%s》目录读取完成，共 %d 章。\n" % (title, len(chapters)))
                    for ch in chapters:
                        self._append_log("  %3s. %s (%s 字)\n" % (
                            ch.get("index") or "", ch.get("title") or "", ch.get("words") or 0))
                    self._show_catalog_result_window(payload or {})
                elif kind == "catalog_error":
                    self._append_log("[catalog] 目录读取失败 bookId=%s：%s\n" % (
                        str((payload or {}).get("book_id") or ""), str((payload or {}).get("error") or "")))
                    try:
                        from tkinter import messagebox
                        messagebox.showerror("读取目录失败", str((payload or {}).get("error") or "未知错误"), parent=self.root)
                    except Exception:
                        pass
                elif kind == "catalog_done":
                    self._finish_aux_thread("catalog")
                elif kind == "shelf":
                    self.shelf_books = payload.get("books") or []
                    stats = payload.get("stats") or {}
                    self._refresh_shelf_tree()
                    source = stats.get("source") or "在线"
                    cached = bool(stats.get("cached"))
                    self.shelf_status_var.set("共 %d 本%s" % (
                        len(self.shelf_books), "（缓存）" if cached else ""))
                    self._append_log(
                        "[shelf] 读取完成：电子书 %d，归档分组 %d，有声书/专辑 %d；共显示 %d 本。来源：%s。\n"
                        % (stats.get("books", 0), stats.get("archive", 0),
                           stats.get("albums", 0), len(self.shelf_books), source)
                    )
                    if cached:
                        self._append_log(
                            "[shelf] 在线同步失败，当前显示上一次成功读取的本地缓存；仍可右键下载。\n"
                        )
                    if stats.get("unsupported", 0):
                        self._append_log(
                            "[shelf] 其中 %d 项为公众号/特殊 ID，当前仅展示，不走普通 EPUB 下载。\n"
                            % stats.get("unsupported", 0)
                        )
                elif kind == "shelf_error":
                    self.shelf_status_var.set("书架读取失败")
                    self._append_log("[shelf] 读取失败：%s\n" % payload)
                    try:
                        from tkinter import messagebox
                        messagebox.showerror("读取书架失败", str(payload))
                    except Exception:
                        pass
                elif kind == "shelf_done":
                    self._finish_aux_thread("shelf")
                    self.shelf_btn.configure(state="normal")
        except _queue.Empty:
            pass
        self.root.after(100, self._poll_queue)

    def _parse_progress(self, text: str) -> None:
        # v3.3：主流程打印 Reader 元数据后，立即把真实书名同步到醒目的“当前任务”区域。
        ident = re.search(r"《(.+?)》.*?\(bookId=([0-9]+)\)", text)
        if ident:
            title = ident.group(1).strip()
            book_id = ident.group(2).strip()
            self.current_book_id = book_id
            if self.download_detail_book_id != book_id:
                self._reset_download_detail(book_id, title)
            else:
                self.download_detail_summary_var.set("当前：《%s》" % title)
            try:
                self.download_tasks.update_title(book_id, title)
                self._refresh_download_queue_ui()
            except Exception:
                pass
            if self.batch_mode:
                self.batch_book_titles[book_id] = title
                self.current_book_var.set("正在下载 [%d/%d]：《%s》" % (
                    self.batch_current or 1, self.batch_total or 1, title))
            else:
                self.current_book_var.set("正在下载：《%s》" % title)

        # v4.16：结构化解析章节日志，驱动左侧可折叠下载详情。
        total_match = re.search(r"共\s*(\d+)\s*章", text)
        if total_match:
            try:
                self.download_detail_total = int(total_match.group(1))
            except Exception:
                pass
        for line in str(text or "").splitlines():
            line = line.strip()
            m_ch = re.search(r"→\s*\[(\d+)/(\d+)\]\s*(.+)$", line)
            if m_ch:
                self._update_download_detail_chapter(
                    int(m_ch.group(1)), int(m_ch.group(2)), m_ch.group(3).strip(), "当前")
                continue
            m_ok = re.search(r"✓\s*\[(\d+)/(\d+)\]\s*(.+?)(?:（|$)", line)
            if m_ok:
                st = "断点跳过" if "checkpoint" in line else "已完成"
                self._update_download_detail_chapter(
                    int(m_ok.group(1)), int(m_ok.group(2)), m_ok.group(3).strip(), st)
                continue
            m_fail = re.search(r"✗\s*\[(\d+)/(\d+)\]\s*(.+?)(?:\s+—|$)", line)
            if m_fail:
                self._update_download_detail_chapter(
                    int(m_fail.group(1)), int(m_fail.group(2)), m_fail.group(3).strip(), "失败")

        m = re.search(r"\[(\d+)/(\d+)\]", text)
        if m:
            cur, total = int(m.group(1)), int(m.group(2))
            if total:
                if self.batch_mode and self.batch_total and self.batch_current:
                    frac = (self.batch_current - 1) + (cur / float(total))
                    self.progress_var.set(frac * 100.0 / self.batch_total)
                    self.status_var.set("批量 %d/%d · 章节 %d/%d" % (
                        self.batch_current, self.batch_total, cur, total))
                else:
                    self.progress_var.set(cur * 100.0 / total)
                    self.status_var.set("进度 %d/%d" % (cur, total))
        m = re.search(r"✅\s*完成:\s*(.+?\.epub)\s*$", text.strip())
        if m:
            self.last_epub = m.group(1).strip()
            self.progress_var.set(100)

    def _job_done(self, result) -> None:
        self._set_running_controls(False)
        is_batch = bool(result.get("batch"))
        if is_batch:
            total = int(result.get("total") or self.batch_total or 0)
            success = int(result.get("success") or 0)
            failed = int(result.get("failed") or 0)
            excluded = int(result.get("excluded") or 0)
            raw_items = list(result.get("failed_items") or [])
            removed_ids = set(self.removed_during_batch_ids)
            removed_running = sum(1 for book, _code in raw_items if str(book) in removed_ids)
            if removed_running:
                excluded += removed_running
                failed = max(0, failed - removed_running)
            items = [(book, code) for book, code in raw_items if str(book) not in removed_ids]
            effective_total = max(0, total - excluded)
            skipped_count = sum(1 for _book, code in items if int(code or 0) == 125)
            stopped_count = sum(1 for _book, code in items if int(code or 0) == 130)
            real_failed = max(0, failed - skipped_count - stopped_count)
            retry_refs = list(dict.fromkeys(str(book).strip() for book, _code in items if str(book).strip()))
            # v3.7：失败/停止状态以统一队列为准；旧 retry 文件仅作为向后兼容备份。
            for book, code in items:
                try:
                    stop_code = int(code or 0) in (125, 130)
                    self.download_tasks.mark(
                        str(book),
                        "stopped" if stop_code else "failed",
                        code=code,
                        error=("用户跳过当前书籍" if int(code or 0) == 125 else
                               "用户停止任务" if int(code or 0) == 130 else
                               "下载失败（code=%s）" % code))
                except Exception:
                    pass
            self._refresh_download_queue_ui()
            self._save_batch_retry_refs(retry_refs, result.get("out_root"))

            # 主界面永久保留本轮统计；完成后用户无需翻日志即可看到结果。
            self.batch_stats_var.set("批量统计：执行 %d｜成功 %d｜失败 %d｜跳过 %d｜剔除 %d" % (
                effective_total, success, real_failed, skipped_count, excluded))
            if result.get("cancelled"):
                remaining_refs = self.download_tasks.refs(("queued", "failed", "stopped"))
                self.status_var.set("批量已停止 · 待继续%d" % len(remaining_refs))
                self.current_book_var.set("批量下载已停止（队列已保存，可继续）")
                if remaining_refs:
                    self._append_log(
                        "\n[queue] 当前仍有 %d 本待下载/失败/停止任务；可点‘开始队列’或‘重试失败’继续。\n"
                        % len(remaining_refs))
            elif failed:
                self.status_var.set("批量完成 · 成功%d 失败%d 跳过%d" % (success, real_failed, skipped_count))
                self.current_book_var.set("批量下载完成：成功 %d 本，失败 %d 本，跳过 %d 本" % (
                    success, real_failed, skipped_count))
                self.progress_var.set(100)
                if items:
                    self._append_log("\n[batch] 失败清单（已保存；点击‘重试失败’自动断点续传）：\n")
                    for book, code in items:
                        title = self.batch_book_titles.get(str(book), "")
                        name = ("《%s》 / %s" % (title, book)) if title else str(book)
                        self._append_log("  - %s (code=%s)\n" % (name, code))
                    self._append_log("[batch] 待续传队列：%s\n" % self._batch_retry_path(result.get("out_root")))
            else:
                self._save_batch_retry_refs([], result.get("out_root"))
                self.status_var.set("批量完成 · %d/%d" % (success, total))
                self.current_book_var.set("批量下载完成：全部 %d 本成功" % total)
                self.progress_var.set(100)

            # 批量统计同时写入日志，并在完成时弹出一次摘要窗口。
            rate = (success * 100.0 / effective_total) if effective_total else 0.0
            queued_remaining = self.download_tasks.refs(("queued",))
            self._append_log("\n" + "=" * 72 + "\n")
            self._append_log("[batch] 下载统计：计划 %d 本｜实际执行 %d 本｜成功 %d 本｜失败 %d 本｜跳过 %d 本｜剔除 %d 本｜成功率 %.1f%%\n" % (
                total, effective_total, success, real_failed, skipped_count, excluded, rate))
            if failed and items:
                self._append_log("[batch] 异常/跳过书籍：\n")
                for book, code in items:
                    title = self.batch_book_titles.get(str(book), "")
                    name = ("《%s》 (bookId=%s)" % (title, book)) if title else ("bookId=%s" % book)
                    state_name = "跳过" if int(code or 0) == 125 else ("停止" if int(code or 0) == 130 else "失败")
                    self._append_log("  • %s，%s，code=%s\n" % (name, state_name, code))

            if not result.get("cancelled") and not queued_remaining:
                try:
                    from tkinter import messagebox
                    summary = "批量下载完成\n\n计划：%d 本\n实际执行：%d 本\n成功：%d 本\n失败：%d 本\n跳过：%d 本\n剔除：%d 本\n成功率：%.1f%%" % (
                        total, effective_total, success, real_failed, skipped_count, excluded, rate)
                    if failed and items:
                        rows = []
                        for book, code in items[:12]:
                            title = self.batch_book_titles.get(str(book), "")
                            state_name = "跳过" if int(code or 0) == 125 else ("停止" if int(code or 0) == 130 else "失败")
                            if title:
                                rows.append("• 《%s》 (bookId=%s, %s, code=%s)" % (title, book, state_name, code))
                            else:
                                rows.append("• bookId=%s (%s, code=%s)" % (book, state_name, code))
                        if len(items) > 12:
                            rows.append("• ……另 %d 本" % (len(items) - 12))
                        summary += "\n\n异常/跳过列表：\n" + "\n".join(rows)
                        summary += "\n\n可点击‘重试失败’从断点继续。"
                        messagebox.showwarning("批量下载统计", summary, parent=self.root)
                    else:
                        messagebox.showinfo("批量下载统计", summary, parent=self.root)
                except Exception:
                    pass

            self.batch_mode = False
            self.batch_active_refs = set()
            self.batch_excluded_ids.clear()
            self.removed_during_batch_ids.clear()
            self.remove_after_skip_ids.clear()
            self.current_book_id = ""
            self.active_download_book_id = ""
            if not result.get("cancelled") and queued_remaining:
                self._append_log("[queue] 下载期间新增了 %d 本待下载任务，当前批次结束后自动继续。\n" % len(queued_remaining))
                self.status_var.set("发现运行中追加任务 · 即将继续 %d 本" % len(queued_remaining))
                self.root.after(180, lambda: self._start_persistent_queue(source="运行中追加"))
            return

        self.batch_mode = False
        # v3.7：若仍有直接单本流程（主要用于兼容调用），状态也写回统一队列。
        if not result.get("list_only") and self.current_book_id:
            try:
                if result.get("cancelled"):
                    self.download_tasks.mark(self.current_book_id, "stopped", code=130, error="用户停止任务")
                elif result.get("code") == 0:
                    self.download_tasks.mark(self.current_book_id, "completed", code=0)
                else:
                    self.download_tasks.mark(
                        self.current_book_id, "failed", code=result.get("code"),
                        error="下载失败（code=%s）" % result.get("code"))
                self._refresh_download_queue_ui()
            except Exception:
                pass
        # v3.0：自动探测单本虽然走单本 UI，但失败/停止时仍进入统一“重试失败”队列，
        # 避免从待下载队列消费后因异常而丢失。成功则从历史重试队列中移除该书。
        smart_ref = str(getattr(self, "smart_single_ref", "") or "").strip()
        if smart_ref and not result.get("list_only"):
            retry_refs = self._load_batch_retry_refs()
            if result.get("cancelled") or result.get("code") != 0:
                if smart_ref not in retry_refs:
                    retry_refs.append(smart_ref)
                self._save_batch_retry_refs(retry_refs)
                self._append_log("\n[smart] 自动探测单本未完成，已加入‘重试失败’：%s\n" % smart_ref)
            elif smart_ref in retry_refs:
                self._save_batch_retry_refs([x for x in retry_refs if x != smart_ref])
            self.smart_single_ref = ""
        if result.get("cancelled"):
            self.status_var.set("已停止，可断点续传")
            self.current_book_var.set("当前任务已停止，可稍后续传")
        elif result.get("code") == 0:
            self.status_var.set("目录读取完成" if result.get("list_only") else "下载完成")
            if result.get("list_only"):
                self.current_book_var.set("目录读取完成")
            else:
                shown = self.current_book_var.get()
                if shown.startswith("正在下载："):
                    self.current_book_var.set(shown.replace("正在下载：", "下载完成：", 1))
                else:
                    self.current_book_var.set("下载完成")
                self.progress_var.set(100)
        elif result.get("code") == 2:
            self.status_var.set("部分章节失败，可重试续传")
            self.current_book_var.set("当前书籍部分章节失败，可重试续传")
        else:
            self.status_var.set("运行失败，请查看日志")
            self.current_book_var.set("当前书籍下载失败，请查看日志")
        self.current_book_id = ""

    def _show_from_tray(self) -> None:
        """从系统托盘恢复并激活主窗口。"""
        try:
            self.root.deiconify()
            try:
                self.root.state("normal")
            except Exception:
                pass
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    def _on_close(self) -> None:
        """关闭程序并可靠移除系统托盘图标。"""
        self._save_settings()
        try:
            self.download_tasks.save()
        except Exception:
            pass
        try:
            self.cancel_event.set()
        except Exception:
            pass
        tray = getattr(self, "tray_icon", None)
        self.tray_icon = None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def _append_log(self, s: str) -> None:
        self.log.insert("end", s)
        self.log.see("end")

    def _clear_log(self) -> None:
        self.log.delete("1.0", "end")

    def _open_path(self, path: str) -> None:
        from tkinter import messagebox
        if not path or not os.path.exists(path):
            messagebox.showwarning("文件不存在", "目标不存在：\n%s" % path)
            return
        try:
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                __import__("subprocess").Popen(["open", path])
            else:
                __import__("subprocess").Popen(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def _open_out(self) -> None:
        path = self.out_var.get().strip()
        if path:
            os.makedirs(path, exist_ok=True)
        self._open_path(path)

    def _open_last_epub(self) -> None:
        from tkinter import messagebox
        if self.last_epub and os.path.isfile(self.last_epub):
            self._open_path(self.last_epub)
            return
        out = self.out_var.get().strip()
        try:
            epubs = [os.path.join(out, n) for n in os.listdir(out) if n.lower().endswith(".epub")]
            if epubs:
                self._open_path(max(epubs, key=os.path.getmtime))
                return
        except OSError:
            pass
        messagebox.showinfo("暂无 EPUB", "还没有找到已生成的 EPUB 文件。")


def launch_gui() -> None:
    try:
        import tkinter as tk
        from tkinter import messagebox
    except Exception as e:
        raise RuntimeError("当前 Python 缺少 Tkinter，无法启动图形界面：%s" % e)
    _set_windows_app_identity()
    root = tk.Tk()
    _apply_window_icon(root)
    try:
        # 使用 Windows 原生主题（可用时）。
        from tkinter import ttk
        style = ttk.Style(root)
        for theme in ("vista", "xpnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
    except Exception:
        pass

    # 更适合高分辨率 Windows 屏幕的默认字号。
    # ttk 控件使用微软雅黑 UI 12pt；日志使用 Consolas 12pt。
    try:
        import tkinter.font as tkfont
        ui_family = "Microsoft YaHei UI"
        ui_size = 12
        for font_name in (
            "TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
            "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"
        ):
            try:
                f = tkfont.nametofont(font_name)
                f.configure(family=ui_family, size=ui_size)
            except Exception:
                pass
        try:
            tkfont.nametofont("TkFixedFont").configure(family="Consolas", size=12)
        except Exception:
            pass

        # 某些 Windows 原生 ttk 主题不会完全继承 TkDefaultFont，显式设置常用控件。
        style.configure("TLabel", font=(ui_family, ui_size))
        style.configure("TButton", font=(ui_family, ui_size), padding=(10, 5))
        style.configure("TEntry", font=(ui_family, ui_size), padding=3)
        style.configure("TCheckbutton", font=(ui_family, ui_size))
        style.configure("TRadiobutton", font=(ui_family, ui_size))
        style.configure("TSpinbox", font=(ui_family, ui_size), padding=2)
        style.configure("TLabelframe.Label", font=(ui_family, ui_size, "bold"))
        style.configure("Treeview", font=(ui_family, ui_size), rowheight=30)
        style.configure("Treeview.Heading", font=(ui_family, ui_size, "bold"))
        root.option_add("*Font", (ui_family, ui_size))
    except Exception:
        pass

    WeReadDownloaderApp(root)
    root.mainloop()


if __name__ == "__main__":
    # 无参数：桌面 GUI；有参数：保留原 CLI 用法。
    if len(sys.argv) == 1 or sys.argv[1:] == ["--gui"]:
        launch_gui()
    else:
        try:
            raise SystemExit(main(sys.argv[1:]))
        except KeyboardInterrupt:
            print("\n  ⏸ 已中断。工作区保留在 .resume/，重跑自动续传。")
            raise SystemExit(130)
