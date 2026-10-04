# -*- coding: utf-8 -*-
"""书架读取：官方 Skill 接口 → 网页版 Cookie 接口 → 本地缓存 三级回退。"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from .config import NETWORK_MAX_ATTEMPTS, RETRYABLE_HTTP_CODES, ROOT, UA
from .control import _check_gui_cancel
from .errors import ApiError, AuthError, NetworkError, ParseError, PermissionDeniedError, RateLimitError
from .netutil import _retry_delay, throttle
from .storage import _program_dir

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
        throttle(request.full_url)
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
