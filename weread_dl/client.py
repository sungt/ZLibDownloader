# -*- coding: utf-8 -*-
"""HTTP 客户端：Cookie 管理、统一重试/退避/限速、Cookie 续期。"""

from __future__ import annotations

import json
import os
import socket
import threading
import urllib.request
from http.cookies import SimpleCookie
from typing import Any, Dict, Optional

from .config import NETWORK_MAX_ATTEMPTS, RETRYABLE_HTTP_CODES, ROOT, UA
from .control import _check_gui_cancel, interruptible_sleep
from .errors import AuthError, NetworkError, ParseError, PermissionDeniedError, RateLimitError
from .logs import log
from .netutil import _retry_delay, throttle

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

        self._persist_lock = threading.Lock()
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
        with self._persist_lock:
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
            throttle(url)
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
                log.info("  [network] HTTP %d，%.1fs 后自动重试 %d/%d" % (
                    exc.code, wait_s, attempt + 1, NETWORK_MAX_ATTEMPTS))
                interruptible_sleep(wait_s)
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
                last_exc = exc
                if attempt >= NETWORK_MAX_ATTEMPTS:
                    reason = getattr(exc, "reason", exc)
                    raise NetworkError("网络连接连续 %d 次失败：%s" % (
                        NETWORK_MAX_ATTEMPTS, reason)) from exc
                wait_s = _retry_delay(attempt)
                reason = getattr(exc, "reason", exc)
                log.info("  [network] %s；%.1fs 后自动重试 %d/%d" % (
                    str(reason)[:100], wait_s, attempt + 1, NETWORK_MAX_ATTEMPTS))
                interruptible_sleep(wait_s)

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
        ok = bool(isinstance(result, dict) and result.get("succ"))
        # 只记录诊断用字段（不含任何凭据），续期失败时日志能说明服务器给出的原因。
        if isinstance(result, dict):
            self.last_renew_result = {k: result.get(k) for k in ("succ", "errCode", "errcode", "errMsg", "errmsg")
                                      if k in result}
        else:
            self.last_renew_result = {"raw": str(result)[:80]}
        if ok:
            self.persist_cookies()
        return ok
