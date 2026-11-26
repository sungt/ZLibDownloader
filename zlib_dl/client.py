# -*- coding: utf-8 -*-
"""ZLibraryClient：全程序唯一的 Z-Library 网络出口。

移植自参考项目 client.go / eapi.go / eapi_book.go / eapi_profile.go / download.go：
- EAPI 鉴权：remix_userid/remix_userkey 同时以 Cookie 与自定义 Header 发送；
- 登录：POST /eapi/user/login，被拒时回退 POST /rpc.php（表单）并保持 EAPI 模式；
- 每个实例持有独立 requests.Session（多账户 cookie 完全隔离）；
- 重定向手动跟随：跨主机剥掉 remix 凭据，上限 10 跳；
- 响应判定：DiamWall（513/517 或 diamwall 标题）、EAPI JSON 信封、登录页 = 会话失效；
- 下载：先用 /file 解析新鲜 downloadLink，再流式写入 ".part"，支持 Range 续传与大小校验。

本模块不 import tkinter、不 print。
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import random
import re
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import quote, urljoin, urlparse

import requests

from . import config
from . import web_book
from . import web_search
from .challenge import (
    is_bot_protection_response,
    is_challenge_page,
    is_login_page,
    solve_challenge,
)
from .errors import (
    describe_status,
    AuthError,
    BotProtectionError,
    ChallengeError,
    DownloadCancelledError,
    DownloadContentError,
    DownloadError,
    DownloadIncompleteError,
    MissingLinkError,
    DiskSpaceError,
    EAPIError,
    HTTPStatusError,
    NetworkError,
    ParseError,
    ProxyConnectionError,
    RedirectLoopError,
    SessionExpiredError,
    TLSError,
)
from .synchronization import serialized
from .ratelimit import SpeedLimitCancelled
from .logs import log
from .models import (
    Book,
    BookFormat,
    DownloadLimit,
    DownloadResult,
    FileLink,
    SearchPage,
)
from .netutil import (
    filename_from_url,
    has_enough_space,
    retry_delay,
    sanitize_filename,
    sleep_cancelable,
    unique_path,
)
from .domains import normalize_domain
from .file_validation import reject_webpage, validate_download, verify_md5

_TRANSFER_GUARD = threading.RLock()
_TRANSFER_LOCKS = {}
_FINALIZE_GUARD = threading.RLock()


@contextmanager
def _transfer_lock(path, cancel_event):
    key = os.path.normcase(os.path.abspath(path))
    with _TRANSFER_GUARD:
        lock, count = _TRANSFER_LOCKS.get(key, (threading.Lock(), 0))
        _TRANSFER_LOCKS[key] = (lock, count + 1)
    acquired = False
    try:
        while not acquired:
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("下载取消")
            acquired = lock.acquire(timeout=0.2)
        yield
    finally:
        if acquired:
            lock.release()
        with _TRANSFER_GUARD:
            _, count = _TRANSFER_LOCKS[key]
            if count == 1:
                del _TRANSFER_LOCKS[key]
            else:
                _TRANSFER_LOCKS[key] = (lock, count - 1)


class ClientMode(str):
    EAPI = "eapi"
    HTML = "html"


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _body_summary(snippet: str) -> str:
    """错误响应正文的简短说明：网页只取标题，不把 HTML 源码塞进错误提示。"""
    text = (snippet or "").strip()
    if not text:
        return ""
    if text.startswith("<") or "<html" in text[:300].lower():
        match = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        title = html.unescape(re.sub(r"\s+", " ", match.group(1))).strip() if match else ""
        return title[:80]
    return re.sub(r"\s+", " ", text)[:120]


def _to_int(value: Any) -> int:
    if value is None:
        return 0
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        return int(value)
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return 0


def _is_access_denied(exc: BaseException) -> bool:
    """是否就是“网站把搜索路由关了”的响应：400 + {"success":0,"error":"Access denied"}。

    只认整句匹配：账户被限时服务端会回 "Access denied by policy" 这类带限定的文案，
    那种情况换网页版也没用，必须原样抛出去。
    """
    return re.fullmatch(r"access\s+denied\.?", str(exc or "").strip(), re.IGNORECASE) is not None


def mask_secret(value: str, keep: int = 4) -> str:
    """日志用脱敏：只保留末尾几位。"""
    value = str(value or "")
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * (len(value) - keep) + value[-keep:]


def _wrap_request_exception(exc: requests.RequestException) -> NetworkError:
    """把 requests 异常映射为可重试/不可重试的网络错误。

    关键区分（本次真实故障复盘）：
    - TLS 证书错误 → TLSError（按域名问题隔离，不关闭证书校验、不原地无限重试）；
    - 代理错误 → ProxyConnectionError（本机环境问题，不误判为网站失效）；
    - 超时/断流/连接重置 → 可重试 NetworkError。
    """
    if isinstance(exc, requests.exceptions.SSLError):
        return TLSError.from_requests(exc)
    if isinstance(exc, requests.exceptions.ProxyError):
        text = str(exc).strip().replace("\n", " ")
        return ProxyConnectionError("代理错误：%s" % text[:200])
    if isinstance(exc, requests.Timeout):
        return NetworkError("请求超时：%s" % exc, retryable=True)
    if isinstance(exc, (requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError)):
        return NetworkError("响应流中断：%s" % exc, retryable=True)
    if isinstance(exc, requests.exceptions.ConnectionError):
        return NetworkError("连接失败：%s" % exc, retryable=True)
    return NetworkError("网络请求失败：%s" % exc, retryable=True)


def _retry_after_seconds(headers) -> float:
    """解析 Retry-After（秒数或 HTTP 日期）；无效时返回 0。只用于节流等待，不信任其内容。"""
    value = str((headers or {}).get("Retry-After") or "").strip()
    if not value:
        return 0.0
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        import datetime
        from email.utils import parsedate_to_datetime

        when = parsedate_to_datetime(value)
        if when.tzinfo is None:
            when = when.replace(tzinfo=datetime.timezone.utc)
        return max(0.0, (when - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        return 0.0


def _api_retry_sleep(attempt: int, exc: Optional[BaseException] = None) -> None:
    """API 瞬时错误的重试等待：0.5s、1s…封顶 2s。测试可以替换以省时。

    - 429/503 等带 Retry-After 的响应优先遵守服务端要求（封顶 MAX_RETRY_AFTER）；
    - 普通瞬时错误加少量随机抖动，避免多账户/多任务同时重试造成尖峰。
    """
    retry_after = float(getattr(exc, "retry_after", 0.0) or 0.0)
    if retry_after > 0:
        time.sleep(min(retry_after, config.MAX_RETRY_AFTER))
        return
    base = min(0.5 * (2 ** (max(1, attempt) - 1)), 2.0)
    time.sleep(base + random.uniform(0, config.API_RETRY_JITTER))


# 网站登录接口的英文提示 → 中文；/rpc.php 有时只回 validationError=1（数字），这时用 EAPI 给出的原因
_LOGIN_MESSAGES = (
    ("incorrect email or password", "邮箱或密码错误"),
    ("user not found", "账户不存在"),
    ("too many", "尝试次数过多，请稍后再试"),
    ("captcha", "网站要求人机验证，请改用浏览器登录后导入 Cookie"),
    ("email", "邮箱格式不正确"),
)


def _origin(url: str) -> str:
    try:
        parsed = urlparse(url)
        return "%s://%s" % (parsed.scheme, parsed.hostname or "")
    except ValueError:
        return url


def login_error_text(raw, fallback: str = "") -> str:
    """把登录接口的错误换成看得懂的中文；数字/布尔类的错误码改用 fallback（通常是 EAPI 的原因）。"""
    text = _to_text(raw).strip()
    if not text or text.isdigit() or text.lower() in ("true", "false"):
        text = str(fallback or "").strip()
    lowered = text.lower()
    for needle, message in _LOGIN_MESSAGES:
        if needle in lowered:
            return "%s（%s）" % (message, text)   # 保留网站原文，便于对照排查
    return text or "网站拒绝登录（未给出原因），请检查邮箱和密码"


class ZLibraryClient:
    """一个账户一个实例。所有需要登录的调用都基于实例内置的凭据快照。"""

    def __init__(
        self,
        *,
        domain: str = "",
        mode: str = ClientMode.EAPI,
        cookies: Optional[Dict[str, str]] = None,
        proxy: str = "",
        timeout: float = config.DEFAULT_TIMEOUT,
        download_retries: int = config.DOWNLOAD_RETRIES,
        session=None,
        user_agent: str = config.DEFAULT_USER_AGENT,
    ) -> None:
        self._io_lock = threading.RLock()
        self._session = session if session is not None else requests.Session()
        self.domain = normalize_domain(domain) or normalize_domain(config.env_domain()) or config.DEFAULT_DOMAIN
        self.mode = mode or ClientMode.EAPI
        self.timeout = float(timeout or config.DEFAULT_TIMEOUT)
        self.download_retries = max(0, int(download_retries))
        self.user_agent = user_agent

        self._cookies: Dict[str, str] = {}
        self.user_id = ""
        self.email = ""
        self.name = ""
        self.kindle_email = ""
        self._profile_cache: Tuple[float, DownloadLimit] = (0.0, DownloadLimit())
        # 书目页详情缓存：href → (抓取时间, 解析字段)；见 _book_page_fields()
        self._book_page_cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        # EAPI 搜索被网站关闭的判定有效期；见 search()/_search_via_web()
        self._eapi_search_blocked_until = 0.0

        if proxy:
            self._session.proxies.update({"http": proxy, "https": proxy})
        if cookies:
            self.set_cookies(dict(cookies))

    # —— 会话与凭据 ——

    @property
    def cookies(self) -> Dict[str, str]:
        return dict(self._cookies)

    @property
    def logged_in(self) -> bool:
        return bool(self._cookies.get("remix_userid") and self._cookies.get("remix_userkey"))

    @serialized
    def set_cookies(self, cookies: Dict[str, str], *, domain: str = "") -> None:
        target = normalize_domain(domain) or self.domain
        host = urlparse(target).hostname or ""
        for name, value in dict(cookies).items():
            name, value = str(name), str(value)
            self._cookies[name] = value
            try:
                self._session.cookies.set(name, value, domain=host, path="/")
            except Exception:
                pass

    def set_domain(self, domain: str, *, validate: bool = True) -> str:
        """切换本实例域名并把已有 cookie 重新绑定到新域（参考 SetDomain）。

        域名切换后必须作废本实例的 Profile 缓存：凭据/额度都是按域名会话缓存的，
        继续使用旧域名的缓存会把切换后的状态误报成正常。
        """
        from .domains import parse_allowed_domain

        domain = normalize_domain(domain)
        if validate and domain:
            domain = parse_allowed_domain(domain)  # 非法直接抛 DomainError
        if not domain:
            domain = config.DEFAULT_DOMAIN
        if normalize_domain(domain) != self.domain:
            self._profile_cache = (0.0, DownloadLimit())
        self.domain = domain
        if self._cookies:
            self.set_cookies(self._cookies, domain=domain)
        return domain

    @serialized
    def set_proxy(self, proxy: str) -> None:
        """更新代理设置（设置变更后新建请求必须使用新代理，不复用旧连接配置）。"""
        self._session.proxies.clear()
        proxy = (proxy or "").strip()
        if proxy:
            self._session.proxies.update({"http": proxy, "https": proxy})
        # 连接池里可能残留按旧代理建立的连接：重建 requests.Session 的成本高，
        # 但至少清掉 keep-alive 连接头，让下一次请求重新建连。
        try:
            self._session.headers.pop("Connection", None)
        except Exception:
            pass

    def _absorb_jar_cookies(self) -> None:
        """把服务端通过 Set-Cookie 下发的 cookie 收进快照（rpc.php 登录必需）。"""
        host = urlparse(self.domain).hostname or ""
        jar = getattr(self._session, "cookies", None)
        if jar is None:
            return
        try:
            found = jar.get_dict(domain=host)
        except Exception:
            found = {}
        if not found:
            try:
                for cookie in jar:
                    cookie_domain = (cookie.domain or "").lstrip(".")
                    if host == cookie_domain or host.endswith("." + cookie_domain):
                        found[cookie.name] = cookie.value
            except Exception:
                found = {}
        for name, value in found.items():
            self._cookies[str(name)] = str(value)

    @staticmethod
    def _is_mirror_url(url: str) -> bool:
        """是否为 Z-Library 官方白名单域名（HTTPS）。镜像间跳转时可以保留请求方法与凭据。"""
        try:
            parsed = urlparse(url)
        except ValueError:
            return False
        host = (parsed.hostname or "").lower().rstrip(".")
        if parsed.scheme != "https" or not host:
            return False
        return any(host == suffix or host.endswith("." + suffix) for suffix in config.ALLOWED_DOMAIN_SUFFIXES)

    @staticmethod
    def _host_equal(a: str, b: str) -> bool:
        try:
            return (urlparse(a).hostname or "").lower() == (urlparse(b).hostname or "").lower()
        except ValueError:
            return False

    def _same_host(self, url: str) -> bool:
        try:
            return (urlparse(url).hostname or "").lower() == (urlparse(self.domain).hostname or "").lower()
        except ValueError:
            return False

    def _credential_headers(self) -> Dict[str, str]:
        headers = {}
        user_id = self._cookies.get("remix_userid", "")
        user_key = self._cookies.get("remix_userkey", "")
        if user_id:
            headers["remix-userid"] = user_id
        if user_key:
            headers["remix-userkey"] = user_key
        return headers

    def _base_headers(self) -> Dict[str, str]:
        return {
            "User-Agent": self.user_agent,
            "Accept-Language": "en-US,en;q=0.9",
        }

    # —— HTTP 基础 ——

    def _observe_network(self, url, *, status=0, error=None, kind="api"):
        observer = getattr(self, "network_observer", None)
        if observer:
            try:
                observer(url, status=status, error=error, kind=kind)
            except Exception:
                pass

    def _request(self, method: str, url: str, *, headers: Optional[Dict[str, str]] = None,
                 data=None, params=None, credentials: bool = False, allow_redirects: bool = True,
                 timeout=None, stream: bool = False, max_redirects: int = config.MAX_REDIRECTS):
        """带手动重定向的请求。跨主机自动剥掉 remix 凭据。"""
        current_url = url
        current_method = method
        current_data = data
        mirror_hop = False   # 已跟随“官方镜像 → 官方镜像”的整站跳转（如 zliba.ru → z-lib.by）
        request_timeout = timeout
        if request_timeout is None:
            connect = min(10.0, self.timeout)
            request_timeout = (connect, self.timeout)

        for redirect_count in range(max_redirects + 1):
            request_headers = self._base_headers()
            if headers:
                request_headers.update(headers)
            if credentials and (self._same_host(current_url)
                                or (mirror_hop and self._is_mirror_url(current_url))):
                request_headers.update(self._credential_headers())
            try:
                response = self._session.request(
                    current_method, current_url,
                    headers=request_headers, data=current_data,
                    params=params if redirect_count == 0 else None,
                    allow_redirects=False, timeout=request_timeout, stream=stream,
                )
            except requests.RequestException as exc:
                self._observe_network(current_url, error=exc)
                raise _wrap_request_exception(exc) from exc

            self._observe_network(current_url, status=response.status_code)

            if not allow_redirects:
                return response
            status = response.status_code
            location = response.headers.get("Location")
            if status in (301, 302, 303, 307, 308) and location:
                if not stream:
                    _ = response.content
                response.close()
                target_url = urljoin(current_url, location)
                # 官方镜像整站迁移（同一路径跳到另一个白名单域名）：保留 POST 与表单，
                # 否则搜索 POST 会被降级成 GET，服务端回“Requested book not found”。
                same_path = (urlparse(target_url).path or "/") == (urlparse(current_url).path or "/")
                cross_mirror = (same_path and not self._host_equal(current_url, target_url)
                                and self._is_mirror_url(current_url) and self._is_mirror_url(target_url))
                if cross_mirror:
                    if not mirror_hop:
                        log.info("域名 %s 已跳转到 %s，按原请求方式继续",
                                 _origin(current_url), _origin(target_url))
                    mirror_hop = True
                elif status in (301, 302, 303) and current_method != "GET":
                    current_method = "GET"
                    current_data = None
                current_url = target_url
                continue
            return response
        raise RedirectLoopError("超过 %d 次重定向：%s" % (max_redirects, url))

    def _eapi_request(self, method: str, path: str, *, params=None, data=None) -> Dict[str, Any]:
        url = self.domain + path
        headers = {"Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        # 只对瞬时故障重试；登录不重试，避免重复提交凭据。
        retries = 0 if path == config.EAPI_LOGIN_PATH else max(0, int(config.API_RETRIES))
        for attempt in range(retries + 1):
            try:
                return self._eapi_request_once(method, url, headers=headers, params=params, data=data)
            except (NetworkError, HTTPStatusError) as exc:
                if not getattr(exc, "retryable", False) or attempt >= retries:
                    raise
                log.debug("接口 %s 瞬时失败，将重试（%d/%d）：%s",
                          path, attempt + 1, retries, exc)
                _api_retry_sleep(attempt + 1, exc)
        raise AssertionError("unreachable")

    def _eapi_request_once(self, method: str, url: str, *, headers, params, data) -> Dict[str, Any]:
        response = self._request(method, url, headers=headers, data=data, params=params, credentials=True)
        body = response.content or b""
        content_type = response.headers.get("Content-Type", "")
        final_url = getattr(response, "url", url) or url
        status = response.status_code
        response.close()

        if is_bot_protection_response(status, content_type, body):
            raise BotProtectionError(status, final_url)

        payload = None
        if body:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                payload = None

        if not isinstance(payload, dict):
            if status >= 300:
                raise HTTPStatusError(status, final_url, retry_after=_retry_after_seconds(response.headers))
            text = body.decode("utf-8", errors="replace")
            if is_login_page(text):
                raise SessionExpiredError("会话已失效（服务端返回登录页）")
            raise ParseError(
                "接口返回的不是 JSON（可能被拦截或接口已变化）",
                status_code=status, content_type=content_type, snippet=text[:200],
            )

        if "success" in payload and _to_int(payload.get("success")) != 1:
            message = _to_text(payload.get("error")) or "请求被服务端拒绝"
            raise EAPIError(message, status_code=status, payload=payload)
        if status >= 300:
            raise HTTPStatusError(status, final_url, retry_after=_retry_after_seconds(response.headers))
        return payload

    def _html_request(self, method: str, url: str, *, data=None, headers=None,
                      allow_redirects: bool = True):
        """HTML 请求 + JS 挑战自动求解（移植 Client.get 的有界重试）。

        allow_redirects=False 用于只要跳转地址、不想把文件本体读进内存的场合（/dl/{token}）。
        """
        wait = config.CHALLENGE_RETRY_BASE
        request_headers = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                           "Accept-Encoding": "gzip",
                           "Sec-Fetch-Dest": "document", "Sec-Fetch-Mode": "navigate",
                           "Sec-Fetch-Site": "none", "Sec-Fetch-User": "?1",
                           "Upgrade-Insecure-Requests": "1"}
        if headers:
            request_headers.update(headers)
        for attempt in range(1, config.MAX_CHALLENGE_ATTEMPTS + 1):
            response = self._request(method, url, headers=request_headers, data=data,
                                     credentials=False, allow_redirects=allow_redirects)
            body = response.content or b""
            status = response.status_code
            content_type = response.headers.get("Content-Type", "")
            text = body.decode("utf-8", errors="replace")

            if is_bot_protection_response(status, content_type, body):
                response.close()
                raise BotProtectionError(status, url)

            if is_challenge_page(text):
                if attempt >= config.MAX_CHALLENGE_ATTEMPTS:
                    response.close()
                    raise ChallengeError("仍被挑战页拦截（已尝试 %d 次）" % attempt)
                token, error = solve_challenge(text)
                if not token:
                    response.close()
                    raise ChallengeError(error or "挑战求解失败")
                self.set_cookies({"c_token": token})
                response.close()
                log.debug("已求解 JS 挑战，等待 %.1fs 后重试（第 %d 次）", wait, attempt)
                if not sleep_cancelable(wait):
                    raise DownloadCancelledError("挑战重试被取消")
                wait = min(wait * 2, config.CHALLENGE_RETRY_MAX)
                continue

            if is_login_page(text) and "/rpc.php" not in url:
                response.close()
                raise SessionExpiredError("会话已失效（服务端返回登录页）")
            if not allow_redirects and 300 <= status < 400:
                return response
            if status >= 300:
                response.close()
                raise HTTPStatusError(status, url)
            return response
        raise ChallengeError("挑战重试次数耗尽")

    # —— 登录 ——

    @serialized
    def login(self, email: str, password: str) -> Dict[str, Any]:
        """EAPI 登录；被拒时回退 /rpc.php。失败抛 AuthError（密码绝不落盘/落日志）。"""
        email = (email or "").strip()
        if not email or not password:
            raise AuthError("邮箱和密码不能为空")
        try:
            payload = self._eapi_request("POST", config.EAPI_LOGIN_PATH,
                                         data={"email": email, "password": password})
        except EAPIError as exc:
            log.warning("/eapi/user/login 被拒（%s），回退 /rpc.php 登录", exc)
            return self._login_via_html(email, password, eapi_error=str(exc))

        user = payload.get("user") or {}
        user_id = _to_text(user.get("id"))
        user_key = _to_text(user.get("remix_userkey")) or _to_text(user.get("remix_user_key"))
        if not user_id or not user_key:
            return self._login_via_html(email, password, eapi_error="EAPI 未返回 remix 凭据")

        self.set_cookies({"remix_userid": user_id, "remix_userkey": user_key})
        self.user_id = user_id
        self.email = _to_text(user.get("email")) or email
        self.name = _to_text(user.get("name"))
        self.kindle_email = _to_text(user.get("kindle_email"))
        self.mode = ClientMode.EAPI
        log.info("登录成功：%s（user_id=%s）", self.email, mask_secret(user_id))
        return payload

    def _login_via_html(self, email: str, password: str, *, eapi_error: str = "") -> Dict[str, Any]:
        data = {
            "isModal": "true",
            "email": email,
            "password": password,
            "site_mode": "books",
            "action": "login",
            "isSingleLogin": "1",
            "redirectUrl": "",
            "gg_json_mode": "1",
        }
        response = self._html_request("POST", self.domain + config.RPC_LOGIN_PATH, data=data)
        body = response.content or b""
        response.close()
        try:
            payload = json.loads(body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = {}
        validation_error = ((payload.get("response") or {}).get("validationError")
                            if isinstance(payload, dict) else None)
        if validation_error:
            raise AuthError("登录失败：%s" % login_error_text(validation_error, eapi_error))
        error_text = _to_text(payload.get("error")) if isinstance(payload, dict) else ""
        if error_text:
            raise AuthError("登录失败：%s" % login_error_text(error_text, eapi_error))

        self._absorb_jar_cookies()
        if not self.logged_in:
            detail = eapi_error or "登录被拒绝"
            raise AuthError("EAPI 登录失败（%s），/rpc.php 也未返回 remix 凭据" % detail)
        self.email = self.email or email
        self.user_id = self._cookies.get("remix_userid", "")
        self.mode = ClientMode.EAPI
        log.info("登录成功（经 /rpc.php）：%s（user_id=%s）", self.email, mask_secret(self.user_id))
        return {"success": 1, "user": {"id": self.user_id, "remix_userkey": self._cookies.get("remix_userkey", "")}}

    @serialized
    def login_with_cookies(self, cookies: Dict[str, str], *, verify: bool = True,
                           domain: str = "") -> DownloadLimit:
        """恢复已有会话。verify=True 时调用 profile 验证有效性。"""
        self.set_cookies(dict(cookies), domain=domain)
        self.user_id = self._cookies.get("remix_userid", "")
        if verify:
            return self.profile(force=True)
        return DownloadLimit()

    # —— Profile / 额度 ——

    @serialized
    def profile(self, *, force: bool = False) -> DownloadLimit:
        if not force and self._profile_cache[0] and (time.time() - self._profile_cache[0]) < config.PROFILE_CACHE_TTL:
            return self._profile_cache[1]
        payload = self._eapi_request("GET", config.EAPI_PROFILE_PATH)
        user = payload.get("user") or {}
        daily = _to_int(user.get("downloads_today")) or _to_int(user.get("dailyDownloadsCount"))
        allowed = _to_int(user.get("downloads_limit")) or _to_int(user.get("dailyDownloadLimit"))
        remaining = max(0, allowed - daily)
        limit = DownloadLimit(daily_amount=daily, daily_allowed=allowed, daily_remaining=remaining,
                              daily_reset=_to_text(user.get("downloads_reset")))
        self.email = _to_text(user.get("email")) or self.email
        self.name = _to_text(user.get("name")) or self.name
        self.kindle_email = _to_text(user.get("kindle_email")) or self.kindle_email
        self.user_id = _to_text(user.get("id")) or self.user_id
        self._profile_cache = (time.time(), limit)
        return limit

    # —— 搜索 / 详情 / 格式 ——

    @serialized
    def search(self, query: str, *, page: int = 1, limit: int = config.SEARCH_PAGE_SIZE,
               exact: bool = False, year_from: int = 0, year_to: int = 0,
               languages: Optional[Sequence[str]] = None, extensions: Optional[Sequence[str]] = None,
               order: str = "") -> SearchPage:
        query = (query or "").strip()
        if not query and not (year_from or year_to or languages or extensions):
            raise ParseError("搜索关键词为空")
        page = max(1, int(page or 1))
        limit = max(1, min(50, int(limit or config.SEARCH_PAGE_SIZE)))
        data: List[Tuple[str, str]] = [
            ("page", str(page)),
            ("limit", str(limit)),
        ]
        if query:
            data.append(("message", query))
        if exact:
            data.append(("e", "1"))
        if year_from:
            data.append(("yearFrom", str(int(year_from))))
        if year_to:
            data.append(("yearTo", str(int(year_to))))
        for language in languages or ():
            if language:
                data.append(("languages[]", str(language).lower()))
        for extension in extensions or ():
            if extension:
                data.append(("extensions[]", str(extension).lower()))
        if order:
            data.append(("order", str(order)))

        if time.time() < self._eapi_search_blocked_until:
            return self._search_via_web(query, page=page, limit=limit, exact=exact, year_from=year_from,
                                        year_to=year_to, languages=languages, extensions=extensions,
                                        order=order)

        try:
            payload = self._eapi_request("POST", config.EAPI_SEARCH_PATH, data=data)
        except EAPIError as exc:
            if not _is_access_denied(exc):
                raise
            # 2026-11-25：网站关掉了 EAPI 搜索路由（匿名请求同样被拒），改走网页版；
            # 记一个期限，期限内不必再白试一次 EAPI。
            self._eapi_search_blocked_until = time.time() + config.EAPI_SEARCH_BLOCK_TTL
            log.warning("EAPI 搜索接口被网站关闭（%s），改用网页版搜索", exc)
            return self._search_via_web(query, page=page, limit=limit, exact=exact, year_from=year_from,
                                        year_to=year_to, languages=languages, extensions=extensions,
                                        order=order)

        books = [Book.from_api(item, domain=self.domain)
                 for item in (payload.get("books") or []) if isinstance(item, dict)]
        pagination = payload.get("pagination") or {}
        current = _to_int(pagination.get("current")) or page
        total_pages = _to_int(pagination.get("total_pages"))
        total_items = _to_int(pagination.get("total_items"))
        log.debug("搜索「%s」第 %d 页：%d 条结果（共 %s 页）", query, current, len(books), total_pages)
        return SearchPage(books=books, page=current, total_pages=total_pages,
                          total_items=total_items, query=query)

    def _search_via_web(self, query: str, *, page: int, limit: int, exact: bool,
                        year_from: int, year_to: int, languages: Optional[Sequence[str]],
                        extensions: Optional[Sequence[str]], order: str) -> SearchPage:
        """网页版 /s/ 搜索结果。

        网页版每页固定 50 条，不支持 limit；limit 小于 50 时按“全局窗口”换算成网页页抓取，
        这样第 N 页取到的仍然是第 (N-1)*limit+1 到 N*limit 本，翻页不会跳书。
        """
        page = max(1, int(page or 1))
        limit = max(1, min(50, int(limit or config.SEARCH_PAGE_SIZE)))
        per_page = config.WEB_SEARCH_PAGE_SIZE
        first_item = (page - 1) * limit                     # 0 基，本页第一本书的全局序号
        last_item = first_item + limit - 1
        first_web_page = first_item // per_page + 1
        last_web_page = last_item // per_page + 1

        wanted_languages = web_search.web_languages(languages)
        # 网页版一次只认一个 languages 值；没有语言限制时用一个空占位表示“不带该参数”。
        requests_languages: List[str] = wanted_languages or [""]
        books: List[Book] = []
        seen = set()
        total_pages = 0
        for language in requests_languages:
            for web_page in range(first_web_page, last_web_page + 1):
                path = web_search.build_search_path(
                    query, page=web_page, exact=exact, year_from=year_from, year_to=year_to,
                    languages=[language] if language else [], extensions=extensions, order=order)
                response = self._html_request("GET", self.domain + path)
                body = response.content or b""
                response.close()
                parsed = web_search.parse_search_page(body.decode("utf-8", errors="replace"),
                                                      domain=self.domain, query=query)
                total_pages = max(total_pages, parsed.total_pages)
                for book in parsed.books:
                    if book.key in seen:
                        continue
                    seen.add(book.key)
                    books.append(book)

        offset = first_item - (first_web_page - 1) * per_page
        books = books[offset:offset + limit]
        pages_for_limit = 0
        if total_pages:
            pages_for_limit = max(1, -(-(total_pages * per_page) // limit))
        log.debug("网页版搜索「%s」第 %d 页：%d 条结果（网页共 %s 页）", query, page, len(books), total_pages)
        return SearchPage(books=books, page=page, total_pages=pages_for_limit,
                          total_items=0, received_count=len(books), query=query)

    @serialized
    def book(self, book_id: str, book_hash: str = "") -> Book:
        book_id = _to_text(book_id)
        book_hash = _to_text(book_hash)
        if not book_id or not book_hash:
            raise ParseError("图书详情需要 id:hash 引用")
        path = config.EAPI_BOOK_PATH_FORMAT.format(id=quote(book_id, safe=""), hash=quote(book_hash, safe=""))
        payload = self._eapi_request("GET", path)
        raw = payload.get("book") or {}
        if not isinstance(raw, dict):
            raise ParseError("图书详情响应缺少 book 对象")
        raw = dict(raw)
        raw.setdefault("id", book_id)
        raw.setdefault("hash", book_hash)
        return Book.from_api(raw, domain=self.domain)

    @serialized
    def book_from_web(self, book: Book) -> Book:
        """补全网页版书目详情：抓 /book/{短码}/{slug} 页面解析。

        新后端没有详情 JSON 接口（32 位 termshash 走 /eapi/book/{id}/{hash} 会回
        Invalid hash），简介、页数、ISBN、评分只能从书目页取。解析到的字段覆盖原值，
        页面上没有的（简介为空、页数 0）保留搜索结果里已有的内容。

        书目页 100–260 KB，界面里来回点同一本书不必重复抓，按 href 缓存几分钟。
        """
        url = _to_text(book.href)
        if not url:
            raise ParseError("缺少书目页地址，无法补全详情")
        fields = self._book_page_fields(url)
        updates = {key: value for key, value in fields.items() if key in Book.__dataclass_fields__}
        return replace(book, **updates)

    def _book_page_fields(self, url: str) -> Dict[str, Any]:
        """抓并解析书目页；带短时缓存，避免反复点击同一本书重复下载整页。"""
        cached = self._book_page_cache.get(url)
        if cached and (time.time() - cached[0]) < config.BOOK_PAGE_CACHE_TTL:
            return dict(cached[1])
        response = self._html_request("GET", url)
        body = response.content or b""
        response.close()
        fields = web_book.parse_book_page(body.decode("utf-8", errors="replace"), domain=self.domain)
        if not fields:
            raise ParseError("书目页没有解析到任何字段")
        if len(self._book_page_cache) >= config.BOOK_PAGE_CACHE_MAX:
            self._book_page_cache.clear()
        self._book_page_cache[url] = (time.time(), dict(fields))
        return fields

    @serialized
    def book_detail(self, book: Book) -> Book:
        """详情统一入口：网页版书目抓页；旧书先走 EAPI，接口不可用时回退抓页。

        EAPI 的详情路由迟早也会跟着下线（搜索已经下过一次），回退能保证旧书详情
        在接口失效时仍有简介和 ISBN，而不是弹一个“详情请求失败”。
        """
        if self._is_web_download_url(book.download_url):
            return self.book_from_web(book)
        try:
            return self.book(book.id, book.hash)
        except (EAPIError, NetworkError, HTTPStatusError, ParseError, BotProtectionError,
                SessionExpiredError, ChallengeError, RedirectLoopError) as exc:
            if not _to_text(book.href):
                raise
            log.info("详情接口不可用（%s），回退网页版书目页", exc)
            return self.book_from_web(book)

    @serialized
    def formats(self, book_id: str, book_hash: str) -> List[BookFormat]:
        book_id, book_hash = _to_text(book_id), _to_text(book_hash)
        if not book_id or not book_hash:
            return []
        path = config.EAPI_FORMATS_PATH_FORMAT.format(id=quote(book_id, safe=""), hash=quote(book_hash, safe=""))
        payload = self._eapi_request("GET", path)
        return [BookFormat.from_api(item) for item in (payload.get("books") or []) if isinstance(item, dict)]

    @serialized
    def choose_format(self, book_id: str, book_hash: str, preference: Sequence[str],
                      *, fallback_extension: str = "") -> BookFormat:
        """按首选格式顺序挑版本；接口不可用时退回原始版本。"""
        fallback = BookFormat(id=book_id, hash=book_hash, extension=(fallback_extension or "").lower())
        try:
            formats = self.formats(book_id, book_hash)
        except (EAPIError, NetworkError, HTTPStatusError, ParseError, BotProtectionError,
                SessionExpiredError, ChallengeError, RedirectLoopError) as exc:
            log.debug("获取多格式列表失败（%s），使用原版本", exc)
            return fallback
        if not formats:
            return fallback
        by_extension: Dict[str, BookFormat] = {}
        if fallback.extension:
            # 原始版本同样是候选；同格式时保留用户选中的版本。
            by_extension[fallback.extension] = fallback
        for fmt in formats:
            by_extension.setdefault(fmt.extension.lower(), fmt)
        wanted = [str(ext).lower() for ext in preference if str(ext).strip()]
        if fallback.extension and fallback.extension.lower() not in wanted:
            wanted.append(fallback.extension.lower())
        for extension in wanted:
            if extension and extension in by_extension:
                return by_extension[extension]
        return formats[0]

    # —— 今日新书 / 历史 ——

    def recently(self) -> List[Book]:
        payload = self._eapi_request("GET", config.EAPI_RECENTLY_PATH)
        items = (payload.get("books") or payload.get("recently")
                 or payload.get("items") or payload.get("book") or [])
        if isinstance(items, dict):
            items = [items]
        books = [Book.from_api(item, domain=self.domain) for item in items if isinstance(item, dict)]
        log.debug("今日新书接口返回 %d 条", len(books))
        return books

    def history(self, *, page: int = 1, limit: int = config.HISTORY_PAGE_SIZE, order: str = "") -> SearchPage:
        params: List[Tuple[str, str]] = [("page", str(max(1, int(page or 1)))), ("limit", str(max(1, int(limit))))]
        if order:
            params.append(("order", order))
        payload = self._eapi_request("GET", config.EAPI_DOWNLOADED_PATH, params=params)
        books = [Book.from_api(item, domain=self.domain)
                 for item in (payload.get("books") or []) if isinstance(item, dict)]
        pagination = payload.get("pagination") or {}
        return SearchPage(books=books, page=_to_int(pagination.get("current")) or page,
                          total_pages=_to_int(pagination.get("total_pages")),
                          total_items=_to_int(pagination.get("total_items")))

    def available_domains(self) -> List[str]:
        """GET /eapi/info/domains（未登录可用），返回原始域名列表。"""
        payload = self._eapi_request("GET", config.EAPI_DOMAINS_PATH)
        result = []
        for item in payload.get("domains") or []:
            value = item.get("domain") if isinstance(item, dict) else item
            if value:
                result.append(str(value))
        return result

    # —— 下载 ——

    def _is_eapi_file_url(self, url: str) -> bool:
        if not self._same_host(url):
            return False
        path = urlparse(url).path
        return path.startswith("/eapi/book/") and path.endswith("/file")

    def _is_web_download_url(self, url: str) -> bool:
        """是否是网页版卡片上的 /dl/{token}（新后端的新书只有这个入口）。"""
        if not url or not self._same_host(url):
            return False
        return urlparse(url).path.startswith(config.WEB_DOWNLOAD_PREFIX)

    def _resolve_web_download(self, book: Book) -> FileLink:
        """把 /dl/{token} 换成 CDN 直链。

        实测该地址先回 302 到 dln1.ncdn.ec 的签名地址；这里只要 Location，
        所以关掉自动跳转，避免把几百 MB 的文件本体读进内存。
        """
        url = book.download_url
        if url and not url.startswith("http"):
            url = urljoin(self.domain + "/", url)
        if not url:
            raise MissingLinkError("网页版书目缺少下载入口")
        response = self._html_request("GET", url, headers={"Referer": self.domain + "/"},
                                      allow_redirects=False)
        status = response.status_code
        location = response.headers.get("Location") or ""
        content_type = (response.headers.get("Content-Type") or "").lower()
        response.close()
        if 300 <= status < 400 and location:
            # size 留 0：卡片上的 filesize 是四舍五入的展示值，精确长度以 CDN 的 Content-Length 为准。
            return FileLink(url=urljoin(url, location), filename=book.title,
                            extension=book.extension, size=0,
                            description=book.title, author=book.author)
        if status == 200 and "text/html" in content_type:
            # 未登录或会话失效时，站点回的是 HTTP 200 的“Downloading …”登录拦截页，不是文件。
            # 直接当链接用只会得到“下载内容是网页”，这里明确报会话问题，交给上层换账号/重新登录。
            raise SessionExpiredError("下载入口要求登录（服务端返回网页），请刷新账户会话")
        if status == 200:
            return FileLink(url=url, filename=book.title, extension=book.extension,
                            size=0, description=book.title, author=book.author)
        raise DownloadError("下载入口解析失败（HTTP %d）" % status)

    @serialized
    def resolve_file_link(self, book: Book) -> FileLink:
        # 网页版书目（新后端）的 hash 是 32 位 termshash，EAPI 的 /file 会回 “Invalid hash”，
        # 只能走卡片自带的 /dl/{token}。
        if self._is_web_download_url(book.download_url):
            return self._resolve_web_download(book)
        if not book.id or not book.hash:
            raise DownloadError("缺少 id/hash，无法解析下载地址")
        path = config.EAPI_FILE_PATH_FORMAT.format(id=quote(book.id, safe=""), hash=quote(book.hash, safe=""))
        payload = self._eapi_request("GET", path)
        raw = payload.get("file") or {}
        if not isinstance(raw, dict):
            raw = {}
        link = (_to_text(raw.get("downloadLink")) or _to_text(payload.get("downloadLink"))
                or _to_text(payload.get("url")) or _to_text(payload.get("link")))
        if not link:
            raise MissingLinkError("服务端未返回下载链接")
        if not link.startswith("http"):
            link = urljoin(self.domain + "/", link)
        size = _to_int(raw.get("filesize"))
        return FileLink(
            url=link,
            filename=_to_text(raw.get("description")) or book.title,
            extension=_to_text(raw.get("extension")) or book.extension,
            size=size or book.filesize,
            description=_to_text(raw.get("description")),
            author=_to_text(raw.get("author")),
        )

    @serialized
    def download(self, target, dest_dir: str, *, filename: str = "", expected_size: int = 0,
                 progress=None, cancel_event=None, resume: bool = True,
                 max_retries: Optional[int] = None, book: Optional[Book] = None,
                 transfer_id: str = "", on_part_ready=None, required_extension: str = "",
                 limiter=None) -> DownloadResult:
        """下载一本书。target 可以是 Book 或已解析的 URL。

        可靠落盘：写任务独立的 .part，大小和内容校验后再改名。
        支持 HTTP Range 续传；取消/网络错误都会保留 .part。
        limiter 是全局限速器（可为 None = 不限速）。
        """
        if isinstance(target, Book):
            book = target
        if book is not None:
            link = self.resolve_file_link(book)
            url = link.url
            filename = filename or link.filename or book.title
            # 网页版卡片的 filesize 是“755 KB”这种四舍五入后的展示值，差几 KB，
            # 拿来当精确长度校验会让每一本都在收尾时判失败；精确长度交给 CDN 的 Content-Length。
            approximate = self._is_web_download_url(book.download_url)
            expected_size = expected_size or link.size or (0 if approximate else book.filesize)
            extension = link.extension or book.extension
        else:
            url = str(target)
            extension = ""
            if self._is_eapi_file_url(url):
                path = urlparse(url).path
                parts = path.strip("/").split("/")
                if len(parts) >= 5:
                    pseudo = Book(id=parts[2], hash=parts[3])
                    book = pseudo
                    link = self.resolve_file_link(pseudo)
                    url = link.url
                    expected_size = expected_size or link.size
                    extension = link.extension
                    filename = filename or link.filename
            elif book is None:
                extension = ""

        if not url:
            raise DownloadError("没有可用的下载地址")
        if not filename:
            filename = filename_from_url(url) or "download"
        from .netutil import clean_library_suffix

        filename = clean_library_suffix(str(filename))
        extension = str(extension or "").strip().lstrip(".").lower()
        if required_extension and extension != required_extension.strip().lstrip(".").lower():
            raise DownloadContentError("下载接口返回 %s，当前模式要求 %s，未下载文件" %
                                       (extension.upper() or "未知格式", required_extension.upper()))
        if extension:
            stem, suffix = os.path.splitext(filename)
            if suffix.lower() != "." + extension:
                # 服务端 extension 描述真实文件格式；书名里的点号不算文件后缀。
                if suffix.lstrip(".").upper() in config.SUPPORTED_EXTENSIONS:
                    filename = stem
                filename = "%s.%s" % (filename.rstrip(" ."), extension)
        filename = sanitize_filename(filename)
        dest_dir = os.path.abspath(os.path.expanduser(os.path.expandvars(dest_dir)))
        os.makedirs(dest_dir, exist_ok=True)

        # 空间检查用“估算大小”即可（网页版没有精确字节数时退回卡片上的展示值）。
        space_needed = expected_size or (book.filesize if book is not None else 0)
        if space_needed and not has_enough_space(dest_dir, space_needed):
            raise DiskSpaceError("目标磁盘剩余空间不足（需要约 %d 字节）" % space_needed)

        final_path = unique_path(dest_dir, filename)
        part_path = self.partial_path(dest_dir, filename, book=book, transfer_id=transfer_id, url=url)
        os.makedirs(os.path.dirname(part_path), exist_ok=True)
        if on_part_ready:
            on_part_ready(part_path)
        attempts = self.download_retries if max_retries is None else max(0, int(max_retries))

        with _transfer_lock(part_path, cancel_event):
            for attempt in range(attempts + 1):
                if attempt > 0:
                    wait = retry_delay(attempt, base=1.0, cap=15.0)
                    log.warning("下载重试第 %d 次（等待 %.1fs）：%s", attempt, wait, filename)
                    if not sleep_cancelable(wait, cancel_event):
                        raise DownloadCancelledError("下载取消")
                try:
                    return self._download_attempt(
                        url, part_path, final_path, filename,
                        expected_size=expected_size, progress=progress,
                        cancel_event=cancel_event, resume=resume,
                        expected_md5=book.md5 if book is not None else "",
                        limiter=limiter,
                    )
                except DownloadContentError:
                    # 错误网页或错误格式不能当作断点继续拼接。
                    try:
                        os.remove(part_path)
                    except OSError:
                        pass
                    from .resume import ResumeState
                    ResumeState(part_path, "").remove()
                    raise
                except (NetworkError, HTTPStatusError) as exc:
                    retryable = getattr(exc, "retryable", False)
                    if not retryable or attempt >= attempts:
                        raise
                    log.warning("下载遇到可重试错误：%s", exc)
                except DownloadIncompleteError:
                    if attempt >= attempts:
                        raise
                    log.warning("下载未完整，准备续传重试：%s", filename)
        raise DownloadError("下载在 %d 次尝试后仍然失败" % (attempts + 1))

    @staticmethod
    def partial_path(dest_dir: str, filename: str, *, book: Optional[Book] = None,
                     transfer_id: str = "", url: str = "") -> str:
        """断点归属任务和版本，不因同名书或最终文件重命名而互相复用。"""
        identity = [str(transfer_id), str(book.id), str(book.hash)] if book and book.id else [str(transfer_id), url]
        identity.append(os.path.splitext(filename)[1].lower())
        key = hashlib.sha256(json.dumps(identity, ensure_ascii=False).encode("utf-8")).hexdigest()[:32]
        return os.path.join(dest_dir, ".zlib-parts", key + config.PART_SUFFIX)

    def _download_attempt(self, url: str, part_path: str, final_path: str, filename: str, *,
                          expected_size: int, progress, cancel_event, resume: bool,
                          expected_md5: str = "", limiter=None) -> Optional[DownloadResult]:
        from .resume import ResumeState, content_range
        state = ResumeState(part_path, url, expected_size)
        offset = 0
        if resume and os.path.exists(part_path):
            try:
                offset = os.path.getsize(part_path)
            except OSError:
                offset = 0
        verified = state.load(offset) if offset else None
        if offset and verified is None:
            log.info("断点身份或校验标识无法确认，从头下载：%s", filename)
            offset = 0

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": self.domain + "/",
            "Accept-Encoding": "identity",
        }
        if offset > 0:
            headers["Range"] = "bytes=%d-" % offset
            headers["If-Range"] = verified["validator"]

        try:
            response = self._session.request(
                "GET", url, headers=headers, allow_redirects=True, stream=True,
                timeout=(config.DOWNLOAD_CONNECT_TIMEOUT, config.DOWNLOAD_READ_TIMEOUT),
            )
        except requests.RequestException as exc:
            self._observe_network(url, error=exc, kind="download")
            raise _wrap_request_exception(exc) from exc

        status = response.status_code
        self._observe_network(url, status=status, kind="download")
        content_type = response.headers.get("Content-Type", "")
        if is_bot_protection_response(status, content_type, b""):
            response.close()
            raise BotProtectionError(status, url)

        if status == 416 and offset > 0:
            total = self._parse_unsatisfied_total(response.headers.get("Content-Range", ""))
            same_file = state.matches(verified, response.headers)
            response.close()
            if same_file and total == offset and (not verified.get("total") or verified["total"] == total):
                reject_webpage(part_path, filename)
                if expected_size > 0 and offset != expected_size:
                    raise DownloadIncompleteError("文件大小校验失败：实际 %d，预期 %d" % (offset, expected_size))
                return self._finalize(part_path, final_path, filename, offset, resumed=True,
                                      cancel_event=cancel_event, progress=progress)
            return self._download_attempt(url, part_path, final_path, filename,
                expected_size=expected_size, progress=progress, cancel_event=cancel_event, resume=False)

        if status not in (200, 206):
            snippet = self._peek_body(response)
            retry_after = _retry_after_seconds(response.headers)
            response.close()
            if status in (401, 403):
                if "login" in snippet.lower() or "authorization" in snippet.lower():
                    raise SessionExpiredError("下载被拒绝：登录已失效")
                raise DownloadError("下载被拒绝（HTTP %d）" % status)
            if status in config.RETRYABLE_STATUS:
                raise HTTPStatusError(status, url, retry_after=retry_after)
            detail = _body_summary(snippet)
            raise DownloadError("下载失败（%s）%s" % (describe_status(status), ("：" + detail) if detail else ""))

        if status == 200 and offset > 0:
            offset = 0  # 服务器不支持续传，从头写
        if status == 206:
            span = content_range(response.headers.get("Content-Range", ""))
            valid_range = span is not None and span[0] == offset
            if offset:
                valid_range = valid_range and state.matches(verified, response.headers)
                valid_range = valid_range and (not verified.get("total") or span[2] == verified["total"])
            if not valid_range:
                response.close()
                if offset:
                    log.info("服务端文件或续传范围已变化，从头下载：%s", filename)
                    return self._download_attempt(url, part_path, final_path, filename,
                        expected_size=expected_size, progress=progress, cancel_event=cancel_event, resume=False,
                        limiter=limiter)
                raise DownloadError("服务器返回的文件范围无效，未拼接断点")

        if response.headers.get("Content-Encoding", "identity").lower() not in ("", "identity"):
            response.close()
            raise DownloadError("服务器返回了压缩传输内容，无法安全校验或续传")

        length = _to_int(response.headers.get("Content-Length"))
        total = span[2] if status == 206 else length
        if status == 206 and length and length != span[1] - span[0] + 1:
            response.close()
            raise DownloadError("服务器返回的内容长度与文件范围不一致")

        mode = "ab" if (status == 206 and offset > 0) else "wb"
        downloaded = offset
        last_report = time.monotonic()
        reported = downloaded
        speed = 0.0
        try:
            with open(part_path, mode) as handle:
                state.save(response.headers, total)
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("下载取消")
                    if not chunk:
                        continue
                    # 全局限速：按实际写入字节扣令牌（limiter 为 None 或未启用时零开销）
                    if limiter is not None:
                        limiter.consume(len(chunk), cancel_event=cancel_event)
                    handle.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_report >= 0.5:
                        speed = (downloaded - reported) / (now - last_report)
                        reported = downloaded
                        last_report = now
                        if progress:
                            progress(downloaded, total, speed)
                # 改名前确保数据真正写到磁盘，避免断电后留下名字正确、内容残缺的成品。
                handle.flush()
                os.fsync(handle.fileno())
            if progress:
                progress(downloaded, total, 0.0)
        except DownloadCancelledError:
            response.close()
            raise
        except SpeedLimitCancelled:
            response.close()
            raise DownloadCancelledError("下载取消")
        except requests.RequestException as exc:
            response.close()
            self._observe_network(url, error=exc, kind="download")
            raise _wrap_request_exception(exc) from exc
        except OSError as exc:
            response.close()
            raise DownloadError("写入文件失败：%s" % exc)
        finally:
            response.close()

        reject_webpage(part_path, filename)
        if total > 0 and downloaded != total:
            raise DownloadIncompleteError("已下载 %d 字节，预期 %d 字节" % (downloaded, total))
        if expected_size > 0 and downloaded != expected_size:
            raise DownloadIncompleteError("文件大小校验失败：实际 %d，预期 %d" % (downloaded, expected_size))
        if downloaded <= 0:
            raise DownloadIncompleteError("下载得到空文件")
        trusted = verify_md5(part_path, expected_md5, filename, cancel_event=cancel_event)

        return self._finalize(part_path, final_path, filename, downloaded, resumed=offset > 0,
                              cancel_event=cancel_event, progress=progress, trusted=bool(trusted))

    @staticmethod
    def _finalize(part_path: str, final_path: str, filename: str, size: int, *, resumed: bool,
                  cancel_event=None, progress=None, trusted: bool = False) -> DownloadResult:
        warning = ""
        try:
            validate_download(part_path, filename, cancel_event=cancel_event,
                              checkpoint=(lambda: progress(size, size, 0.0)) if progress else None)
        except DownloadContentError as exc:
            # 与网站 MD5 完全一致却通不过结构校验：网站上的文件本身就是这样，重下只会再耗一次额度。
            # 网页 / 格式不符仍然拒绝；结构有损的照样保存，并在队列里提醒。
            if not trusted or str(exc).startswith(("下载内容是网页", "内容与 PDF 格式不符", "ZIP 内容不是 EPUB")):
                raise
            warning = "已保存，但网站上的文件本身结构有损（与网站 MD5 一致）：%s；部分阅读器可能打不开，可换其它版本" % exc
            log.warning("文件与网站 MD5 一致但结构校验未通过，已保留：%s（%s）", filename, exc)
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("下载取消")
        # Windows rename 不覆盖已有文件；其它平台用原子硬链接同样避免覆盖。
        with _FINALIZE_GUARD:
            for _ in range(100):
                target = unique_path(os.path.dirname(final_path), filename)
                try:
                    if os.name == "nt":
                        os.rename(part_path, target)
                    else:
                        os.link(part_path, target)
                        os.unlink(part_path)
                    break
                except FileExistsError:
                    continue
                except OSError as exc:
                    raise DownloadError("保存完成文件失败：%s" % exc) from exc
            else:
                raise DownloadError("同名文件过多，无法安全保存")
        log.info("下载完成：%s（%d 字节）", os.path.basename(target), size)
        from .resume import ResumeState
        ResumeState(part_path, "").remove()
        return DownloadResult(path=target, size=size, filename=os.path.basename(target), resumed=resumed, warning=warning)

    @staticmethod
    def _parse_content_range_start(value: str) -> Optional[int]:
        # bytes 123-456/789
        try:
            unit, _, rest = value.partition(" ")
            if unit.lower() != "bytes":
                return None
            span, _, _total = rest.partition("/")
            start, _, _end = span.partition("-")
            return int(start)
        except (ValueError, AttributeError):
            return None

    @staticmethod
    def _parse_unsatisfied_total(value: str) -> int:
        # bytes */789
        try:
            _span, _, total = value.partition("/")
            return int(total)
        except (ValueError, AttributeError):
            return 0

    @staticmethod
    def _peek_body(response) -> str:
        try:
            data = response.content
            if isinstance(data, bytes):
                return data.decode("utf-8", errors="replace")[:200]
            return str(data)[:200]
        except Exception:
            return ""

    @serialized
    def close(self) -> None:
        try:
            self._session.close()
        except Exception:
            pass

    def __repr__(self) -> str:
        return "<ZLibraryClient domain=%s user=%s logged_in=%s>" % (
            self.domain, mask_secret(self.user_id) or "-", self.logged_in)
