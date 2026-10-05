# -*- coding: utf-8 -*-
"""HTTP 客户端：Cookie 管理、统一重试/退避/限速、Cookie 续期。"""

from __future__ import annotations

import http.client
import json
import os
import socket
import tempfile
import threading
import time
import urllib.request
from http.cookies import SimpleCookie
from typing import Any, Dict, Optional

from .config import NETWORK_MAX_ATTEMPTS, RETRYABLE_HTTP_CODES, ROOT, UA
from .control import _check_gui_cancel, interruptible_sleep
from .errors import AuthError, NetworkError, ParseError, PermissionDeniedError, RateLimitError
from .logs import log
from .netutil import _retry_delay, throttle

# ══════════════════════════════════════════════════════════════════════
# v4.19.1：Cookie 文件读写
#   - 按文件路径共用一把锁：下载线程、登录检查、豆瓣匹配、书架可能同时续期并回写同一个文件；
#   - 写：先写临时文件再原子替换（MozillaCookieJar.save 是“先清空再写”，撞车或中途退出会留下空文件）；
#   - 读：格式不对时给出明确说明；兼容缺少 Netscape 头的文件、带 BOM 的文件、Cookie-Editor 导出的 JSON。
# ══════════════════════════════════════════════════════════════════════
_COOKIE_LOCKS: Dict[str, threading.Lock] = {}
_COOKIE_LOCKS_GUARD = threading.Lock()


def cookie_file_lock(path: str) -> threading.Lock:
    key = os.path.normcase(os.path.abspath(path or ""))
    with _COOKIE_LOCKS_GUARD:
        lock = _COOKIE_LOCKS.get(key)
        if lock is None:
            lock = _COOKIE_LOCKS[key] = threading.Lock()
        return lock


def write_text_atomic(path: str, text: str) -> None:
    folder = os.path.dirname(os.path.abspath(path))
    os.makedirs(folder, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".cookies-", suffix=".tmp", dir=folder)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fp:
            fp.write(text)
            fp.flush()
            os.fsync(fp.fileno())
        _replace_retry(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _replace_retry(src: str, dst: str) -> None:
    for attempt in range(6):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 5:
                raise
            time.sleep(0.05 * (attempt + 1))


def save_cookie_jar(jar: Any, path: str) -> None:
    """原子地把 cookie jar 写成 Netscape 文件。"""
    with cookie_file_lock(path):
        folder = os.path.dirname(os.path.abspath(path))
        os.makedirs(folder, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".cookies-", suffix=".tmp", dir=folder)
        os.close(fd)
        try:
            jar.save(tmp, ignore_discard=True, ignore_expires=True)
            _replace_retry(tmp, path)
        finally:
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass


_NETSCAPE_HEADER = "# Netscape HTTP Cookie File\n"


def _netscape_from_json(text: str) -> str:
    """Cookie-Editor / EditThisCookie 导出的 JSON 数组 → Netscape 文本。"""
    rows = json.loads(text)
    if isinstance(rows, dict):
        rows = rows.get("cookies") or []
    lines = [_NETSCAPE_HEADER.rstrip("\n")]
    for c in rows if isinstance(rows, list) else []:
        if not isinstance(c, dict) or not c.get("name"):
            continue
        domain = str(c.get("domain") or ".weread.qq.com")
        exp = c.get("expirationDate") or c.get("expires") or ""
        try:
            exp = str(int(float(exp))) if exp and not c.get("session") else ""
        except (TypeError, ValueError):
            exp = ""
        lines.append("\t".join([
            domain, "TRUE" if domain.startswith(".") else "FALSE", str(c.get("path") or "/"),
            "TRUE" if c.get("secure") else "FALSE", exp, str(c["name"]), str(c.get("value") or "")]))
    return "\n".join(lines) + "\n"


def load_cookie_jar(jar: Any, path: str) -> None:
    """读取 Cookie 文件；格式不对时抛出能看懂的 AuthError。"""
    import http.cookiejar
    with cookie_file_lock(path):
        try:
            jar.load(path, ignore_discard=True, ignore_expires=True)
            return
        except (http.cookiejar.LoadError, UnicodeDecodeError, ValueError) as first_exc:
            try:
                with open(path, encoding="utf-8-sig") as fp:
                    text = fp.read()
            except (OSError, UnicodeDecodeError):
                text = ""
            fixed = ""
            stripped = text.strip()
            try:
                if stripped.startswith(("[", "{")):
                    fixed = _netscape_from_json(stripped)
                elif any(len(ln.split("\t")) == 7 for ln in stripped.splitlines()):
                    fixed = _NETSCAPE_HEADER + text           # 只是缺了第一行的文件头
            except ValueError:
                fixed = ""
            if fixed:
                fd, tmp = tempfile.mkstemp(suffix=".txt")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as fp:
                        fp.write(fixed)
                    jar.load(tmp, ignore_discard=True, ignore_expires=True)
                    return
                except (http.cookiejar.LoadError, ValueError):
                    pass
                finally:
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
            raise AuthError("Cookie 文件格式不对，无法读取（%s）。请在“下载环境”点“粘贴…”重新粘贴浏览器 Cookie，"
                            "或用浏览器扩展按 Netscape 格式导出后再选择：%s"
                            % (str(first_exc)[:80], path)) from first_exc


# v4.20：单次请求超时由 60 秒降到 25 秒——点“停止”时最多等这么久（重试之间随时可停）
REQUEST_TIMEOUT_S = 25


def _check_login_redirect(url: str, resp: Any) -> None:
    """请求被重定向到登录页 = 登录失效。以前会被误报成“不是有效 JSON / 页面结构变了”。"""
    try:
        final = str(resp.geturl() or "")
    except Exception:
        return
    if final and final != url:
        import urllib.parse as _up
        path = _up.urlsplit(final).path.lower()
        if "/login" in path or (path in ("", "/", "/web", "/web/") and "/web/reader/" in url):
            raise AuthError("请求被跳转到登录页（%s），Cookie 已失效，请重新导出或粘贴 Cookie。" % final[:80])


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
            load_cookie_jar(self.cookie_jar, cookie_file)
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
            save_cookie_jar(self.cookie_jar, self.save_cookies)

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
                with self.opener.open(req, timeout=REQUEST_TIMEOUT_S) as resp:
                    _check_login_redirect(url, resp)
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
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError,
                    http.client.HTTPException) as exc:
                # v4.20：IncompleteRead / BadStatusLine 等（连接中途被断开）也按网络错误重试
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
            self.renewed = True
            self.persist_cookies()
        return ok
