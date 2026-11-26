# -*- coding: utf-8 -*-
"""域名管理：白名单校验、分层健康探测、能力级健康状态、熔断与选择。

关键约束（来自参考项目与本次故障复盘）：
- 只能 HTTPS 源站、无端口/路径/查询/凭据；hostname 必须等于白名单后缀或其子域名；
- 探测只做未登录请求，不修改任何账户状态；
- `challenged` 是可用状态（客户端会自动解挑战）；只有 blocked/loop/http_error/network_error 不可用；
- 动态域名列表只能作为候选补充，仍须过白名单，且默认“未受信任”；
- **首页 503 不代表搜索 API 失效，搜索路径 GET 400 也不代表可用**：
  搜索能力必须用正确的匿名 POST（message/page/limit）并按 JSON 结构判定；
- 一个接口异常不把整个域名判死：健康状态按能力分别记录（见 health.py）。

本模块不 import tkinter；网络层可注入 session / tcp_probe 便于故障注入测试。
"""

from __future__ import annotations

import concurrent.futures
import json
import random
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlparse

import requests

from . import config
from .challenge import is_bot_protection_response, is_challenge_page, is_login_page, solve_challenge
from .errors import (
    DomainError,
    ProxyConnectionError,
    TLSError,
    classify_tls_error,
)
from .health import (
    AUTHENTICATION,
    CAPABILITIES,
    CAPABILITY_LABELS,
    DOWNLOAD_LINK,
    DOWNLOAD_TRANSFER,
    HEALTHY,
    PROFILE,
    SEARCH,
    UNHEALTHY,
    UNKNOWN,
    BreakerPolicy,
    DomainHealth,
    HealthStore,
    SwitchRecord,
)
from .logs import log
from .models import DomainCheck, DomainStatus

PROBE_TIMEOUT = 10.0
MAX_PROBE_REDIRECTS = 3
MAX_PROBE_BODY = 64 * 1024
# 匿名搜索探测词。2026-11-09 实测：新后端（z-lib.by 等）把 the/a/of/and 等停用词当作
# “Search query is incorrect!”（HTTP 400）拒绝，用 the 会让所有候选域名都验证失败、无法切换。
SEARCH_PROBE_QUERY = "history"
# 服务端对探测词本身的拒绝：接口是活的，只是不接受这个词，不能据此判定域名不可用。
_QUERY_REJECTED_MARKERS = ("search query is incorrect", "query is too short", "query is incorrect")
# 2026-11-25：网站停用 EAPI 搜索后，这条路由对所有人回 400 {"success":0,"error":"Access denied"}。
# 域名本身是好的（网页版 /s/ 正常），只是搜索换了通道，不能因此把域名判成不可用。
_SEARCH_CLOSED_MARKERS = ("access denied",)
SEARCH_PROBE_LIMIT = 1              # 只取 1 条，尽量少占用服务器带宽
DEFAULT_PROBE_JITTER = 0.25         # 批量探测前的随机抖动，避免同时打满所有域名


def normalize_domain(domain: str) -> str:
    return (domain or "").strip().rstrip("/")


def parse_allowed_domain(raw: str) -> str:
    """校验并规范化域名；不在白名单时抛 DomainError。"""
    raw = normalize_domain(raw)
    parsed = urlparse(raw)
    if parsed.scheme != "https" or not parsed.hostname:
        raise DomainError("域名必须是 HTTPS 源站：%s" % raw)
    if parsed.username or parsed.password or parsed.port or parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise DomainError("域名不能包含端口、路径、查询或凭据：%s" % raw)
    host = parsed.hostname.lower().rstrip(".")
    for suffix in config.ALLOWED_DOMAIN_SUFFIXES:
        if host == suffix or host.endswith("." + suffix):
            return "https://" + host
    raise DomainError("域名 %s 不在 Z-Library 白名单内" % host)


def is_allowed_domain(raw: str) -> bool:
    try:
        parse_allowed_domain(raw)
        return True
    except DomainError:
        return False


# —— 分层探测结果 ——

@dataclass
class LayerResult:
    """单层探测结果（L1 网络/代理、L2 TLS、L3 HTTP、L4 搜索 API）。"""

    layer: str = ""
    name: str = ""
    ok: bool = False
    status: str = ""          # ok / proxy_unreachable / dns_error / tcp_timeout / tls_expired / http_503 / ...
    detail: str = ""
    latency_ms: int = 0
    http_status: int = 0

    @property
    def label(self) -> str:
        if self.ok:
            return "需验证" if self.status == "challenge" else "正常"
        return "异常" if self.status else "未检测"

    def to_dict(self) -> Dict[str, Any]:
        return {"layer": self.layer, "name": self.name, "ok": self.ok, "status": self.status,
                "detail": self.detail, "latency_ms": self.latency_ms, "http_status": self.http_status}


@dataclass
class SearchProbe:
    """L4 搜索 API 功能验证结果。"""

    domain: str = ""
    ok: bool = False
    status: int = 0
    kind: str = ""            # ok / search_closed / http_error / tls / network / proxy / login_page / challenge / diamwall / bad_json / protocol / eapi_error
    detail: str = ""
    latency_ms: int = 0
    book_count: int = 0
    checked_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {"domain": self.domain, "ok": self.ok, "status": self.status, "kind": self.kind,
                "detail": self.detail, "latency_ms": self.latency_ms, "book_count": self.book_count,
                "checked_at": self.checked_at}


@dataclass
class DomainProbe:
    """一次完整的分层探测（L1–L4）。"""

    domain: str = ""
    layers: List[LayerResult] = field(default_factory=list)
    search: SearchProbe = field(default_factory=SearchProbe)
    checked_at: float = 0.0
    challenged: bool = False     # 首页返回 JS 挑战页（真实客户端会自动求解，不算网站不可达）

    def layer(self, name: str) -> Optional[LayerResult]:
        return next((item for item in self.layers if item.layer == name), None)

    @property
    def usable_for_search(self) -> bool:
        return self.search.ok

    def to_dict(self) -> Dict[str, Any]:
        return {"domain": self.domain, "layers": [item.to_dict() for item in self.layers],
                "search": self.search.to_dict(), "checked_at": self.checked_at}


# —— 基础工具 ——

def _response_body(resp) -> bytes:
    try:
        data = resp.content
    except Exception:
        data = b""
    if isinstance(data, str):
        data = data.encode("utf-8", errors="replace")
    return (data or b"")[:MAX_PROBE_BODY]


def _has_diamwall_cookie(resp) -> bool:
    values = []
    try:
        values = resp.raw.headers.getlist("Set-Cookie") if getattr(resp, "raw", None) is not None else []
    except Exception:
        values = []
    if not values:
        try:
            single = resp.headers.get("Set-Cookie") or ""
            values = [single] if single else []
        except Exception:
            values = []
    return any("__diamwall" in str(v).lower() for v in values)


def _network_detail(exc: BaseException) -> str:
    name = type(exc).__name__
    text = str(exc).strip().replace("\n", " ")
    return ("%s: %s" % (name, text))[:300] if text else name


def _classify_request_exception(exc: requests.RequestException, host: str = "") -> Tuple[str, bool, str]:
    """把 requests 异常转成 (kind, ok_retry, 中文说明)。kind 供界面与健康状态使用。

    说明里保留原始错误文本，便于 classify_tls_error 进一步细分证书过期/域名不匹配。
    """
    if isinstance(exc, requests.exceptions.SSLError):
        error = TLSError.from_requests(exc)
        return "tls", False, "HTTPS 证书验证失败（%s）：%s" % (error.label, str(exc).strip()[:200])
    if isinstance(exc, requests.exceptions.ProxyError):
        return "proxy", True, "无法连接本地代理，请检查 v2rayN 是否运行及端口：%s" % str(exc).strip()[:150]
    if isinstance(exc, requests.Timeout):
        return "timeout", True, "连接超时"
    if isinstance(exc, requests.exceptions.ConnectionError):
        text = str(exc).lower()
        if "name or service not known" in text or "getaddrinfo" in text or "nodename nor servname" in text:
            return "dns_error", True, "DNS 解析失败，请检查网络或代理"
        return "connect_error", True, "连接失败"
    return "network", True, _network_detail(exc)


def tcp_probe(host: str, port: int = 443, *, timeout: float = 5.0,
              cancel_event: Optional[threading.Event] = None) -> Tuple[bool, str, int, str]:
    """L1 连接探测：DNS 解析 + TCP 连接。返回 (ok, status, latency_ms, detail)。

    可注入（测试用）；只建立连接立即关闭，不发送任何数据。
    """
    if cancel_event is not None and cancel_event.is_set():
        return False, "cancelled", 0, "已取消"
    started = time.monotonic()
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        if not infos:
            return False, "dns_error", 0, "DNS 未返回任何地址"
        family, socktype, proto, _canon, sockaddr = infos[0]
        sock = socket.socket(family, socktype, proto)
        try:
            sock.settimeout(max(0.5, float(timeout)))
            sock.connect(sockaddr)
        finally:
            try:
                sock.close()
            except OSError:
                pass
    except socket.gaierror as exc:
        return False, "dns_error", 0, "DNS 解析失败：%s" % exc
    except socket.timeout:
        return False, "tcp_timeout", int((time.monotonic() - started) * 1000), "TCP 连接超时"
    except (ConnectionRefusedError, ConnectionResetError, OSError) as exc:
        status = "tcp_refused" if isinstance(exc, ConnectionRefusedError) else "tcp_error"
        return False, status, int((time.monotonic() - started) * 1000), "TCP 连接失败：%s" % exc
    return True, "ok", int((time.monotonic() - started) * 1000), "已建立 TCP 连接"


def probe_domain(domain: str, *, path: str = "", proxy: str = "", timeout: float = PROBE_TIMEOUT,
                 session=None) -> DomainCheck:
    """单域名探测（L3 HTTP 可达性）。session 可注入（测试用），默认新建 requests.Session。"""
    domain = normalize_domain(domain)
    check = DomainCheck(domain=domain, checked_at=time.time())
    current = domain + path if path else domain
    parsed = urlparse(current)
    if parsed.scheme != "https" or not parsed.hostname:
        check.status = DomainStatus.INVALID_DOMAIN
        check.detail = "域名必须是绝对 HTTPS URL"
        return check

    owns_session = session is None
    if session is None:
        session = requests.Session()
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})

    saw_diamwall_cookie = False

    def blocked_or_loop(detail: str) -> DomainCheck:
        if saw_diamwall_cookie:
            check.status = DomainStatus.DIAMWALL_BLOCKED
            check.detail = "DiamWall 反爬重定向最终未落地"
        else:
            check.status = DomainStatus.REDIRECT_LOOP
            check.detail = detail
        return check

    seen = set()
    redirects = 0
    started = time.monotonic()
    try:
        while True:
            current_url = current
            check.final_url = current_url
            if current_url in seen:
                return blocked_or_loop("重定向回到已访问过的地址")
            seen.add(current_url)

            try:
                resp = session.request(
                    "GET", current_url,
                    headers={
                        "User-Agent": config.DEFAULT_USER_AGENT,
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                    allow_redirects=False,
                    timeout=(min(5.0, timeout), timeout),
                )
            except requests.RequestException as exc:
                check.status = DomainStatus.NETWORK_ERROR
                check.detail = _network_detail(exc)
                return check

            body = _response_body(resp)
            status = resp.status_code
            content_type = resp.headers.get("Content-Type", "")
            check.http_status = status
            check.final_url = getattr(resp, "url", current_url) or current_url
            if _has_diamwall_cookie(resp):
                saw_diamwall_cookie = True

            if is_bot_protection_response(status, content_type, body):
                check.status = DomainStatus.DIAMWALL_BLOCKED
                check.detail = "DiamWall 反爬响应（HTTP %d）" % status
                return check

            text = body.decode("utf-8", errors="replace")
            if is_challenge_page(text):
                check.status = DomainStatus.CHALLENGED
                check.detail = "JS 挑战页（客户端会自动求解）"
                return check

            if 200 <= status < 300:
                check.status = DomainStatus.HEALTHY
                return check
            if status < 300 or status >= 400:
                check.status = DomainStatus.HTTP_ERROR
                check.detail = "HTTP %d" % status
                return check

            location = resp.headers.get("Location")
            if not location:
                check.status = DomainStatus.HTTP_ERROR
                check.detail = "HTTP %d 但没有 Location 头" % status
                return check
            if redirects >= MAX_PROBE_REDIRECTS:
                return blocked_or_loop("超过 %d 次重定向" % MAX_PROBE_REDIRECTS)
            current = urljoin(current_url, location)
            redirects += 1
    finally:
        if owns_session:
            try:
                session.close()
            except Exception:
                pass


def probe_domains(domains: Iterable[str], *, path: str = "", proxy: str = "",
                  timeout: float = PROBE_TIMEOUT, session_factory=None, max_workers: int = 10) -> List[DomainCheck]:
    """并发探测多个域名，返回顺序与输入一致。"""
    domains = list(domains)
    results: List[Optional[DomainCheck]] = [None] * len(domains)

    def run(index: int, domain: str) -> None:
        session = session_factory() if session_factory else None
        try:
            results[index] = probe_domain(domain, path=path, proxy=proxy, timeout=timeout, session=session)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass

    workers = max(1, min(max_workers, len(domains) or 1))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(run, i, d) for i, d in enumerate(domains)]
        for future in futures:
            future.result()
    return [r if r is not None else DomainCheck(status=DomainStatus.NETWORK_ERROR, detail="探测未执行")
            for r in results]


def rank_checks(checks: Iterable[DomainCheck]) -> List[DomainCheck]:
    """可用优先、healthy 优先、其次 challenged，其余按状态顺序。"""
    order = {
        DomainStatus.HEALTHY: 0,
        DomainStatus.CHALLENGED: 1,
        DomainStatus.HTTP_ERROR: 2,
        DomainStatus.NETWORK_ERROR: 3,
        DomainStatus.REDIRECT_LOOP: 4,
        DomainStatus.DIAMWALL_BLOCKED: 5,
        DomainStatus.INVALID_DOMAIN: 6,
    }
    return sorted(checks, key=lambda c: (order.get(c.status, 9), c.domain))


# —— L4：搜索 API 功能验证 ——

def validate_search_payload(payload: Any) -> Tuple[bool, str, str, int]:
    """校验匿名搜索响应结构。返回 (ok, kind, detail, book_count)。

    空搜索结果（success=1、books=[]）是有效结果；以下都不算健康：
    非 JSON、HTTP 200 的登录页/挑战页、success!=1、books 不是列表、条目结构明显变化。
    """
    if not isinstance(payload, dict):
        return False, "protocol", "响应 JSON 不是对象", 0
    if "success" in payload and int(payload.get("success") or 0) != 1:
        error = str(payload.get("error") or payload.get("message") or "服务端返回 success=0")
        return False, "eapi_error", error[:200], 0
    if "books" not in payload:
        return False, "protocol", "响应缺少 books 字段（接口可能已变化）", 0
    books = payload.get("books")
    if not isinstance(books, list):
        return False, "protocol", "books 字段不是列表（接口可能已变化）", 0
    for item in books:
        if not isinstance(item, dict):
            return False, "protocol", "books 条目不是对象", 0
        if not (item.get("id") or item.get("hash") or item.get("title")):
            return False, "protocol", "books 条目缺少 id/hash/title（字段名可能已变化）", 0
    return True, "ok", "", len(books)


def _query_rejected(text: str) -> bool:
    """响应是否为“搜索词不被接受”的 JSON 错误（接口本身正常）。"""
    lowered = (text or "").lower()
    if not lowered.lstrip().startswith("{"):
        return False
    return any(marker in lowered for marker in _QUERY_REJECTED_MARKERS)


def _search_closed(text: str) -> bool:
    """响应是否为“搜索路由被关闭”（EAPI 停用，但域名可用）。"""
    lowered = (text or "").lower()
    if not lowered.lstrip().startswith("{"):
        return False
    return any(marker in lowered for marker in _SEARCH_CLOSED_MARKERS)


def probe_search_api(domain: str, *, proxy: str = "", timeout: float = PROBE_TIMEOUT,
                     session=None, query: str = SEARCH_PROBE_QUERY,
                     cancel_event: Optional[threading.Event] = None) -> SearchProbe:
    """L4：用正确的匿名 POST 验证搜索接口是否真的可用。绝不携带账户凭据。"""
    domain = normalize_domain(domain)
    probe = SearchProbe(domain=domain, checked_at=time.time())
    parsed = urlparse(domain)
    if parsed.scheme != "https" or not parsed.hostname:
        probe.kind, probe.detail = "protocol", "域名必须是绝对 HTTPS URL"
        return probe

    owns_session = session is None
    if session is None:
        session = requests.Session()
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})

    if cancel_event is not None and cancel_event.is_set():
        probe.kind, probe.detail = "cancelled", "已取消"
        return probe

    started = time.monotonic()
    try:
        try:
            response = session.request(
                "POST", domain + config.EAPI_SEARCH_PATH,
                data=[("message", query), ("page", "1"), ("limit", str(SEARCH_PROBE_LIMIT))],
                headers={
                    "User-Agent": config.DEFAULT_USER_AGENT,
                    "Accept": "application/json",
                    "Content-Type": "application/x-www-form-urlencoded",
                },
                allow_redirects=False,
                timeout=(min(5.0, timeout), timeout),
            )
        except requests.RequestException as exc:
            kind, _retry, detail = _classify_request_exception(exc, parsed.hostname or "")
            probe.kind = kind
            probe.detail = detail
            return probe

        probe.latency_ms = int((time.monotonic() - started) * 1000)
        probe.status = response.status_code
        body = _response_body(response)
        content_type = response.headers.get("Content-Type", "")
        text = body.decode("utf-8", errors="replace")

        if is_bot_protection_response(probe.status, content_type, body):
            probe.kind, probe.detail = "diamwall", "被 DiamWall 反爬拦截（HTTP %d）" % probe.status
            return probe
        if is_challenge_page(text):
            probe.kind, probe.detail = "challenge", "JS 挑战页（客户端可自动求解后重试）"
            return probe
        if is_login_page(text):
            probe.kind, probe.detail = "login_page", "HTTP %d 返回登录页，不能判定搜索接口可用" % probe.status
            return probe
        if probe.status == 400 and _search_closed(text):
            # 域名活着，只是搜索接口被网站停了；客户端会自动改走网页版 /s/。
            probe.ok, probe.kind = True, "search_closed"
            probe.detail = "搜索接口已停止服务（HTTP 400 Access denied），改走网页版搜索"
            return probe
        if probe.status == 400 and _query_rejected(text):
            probe.ok, probe.kind = True, "ok"
            probe.detail = "搜索接口可用（服务端不接受探测词 %r）" % query
            return probe
        if not 200 <= probe.status < 300:
            probe.kind = "http_error"
            probe.detail = "HTTP %d（%s）" % (probe.status, response.headers.get("Reason", "") or "无原因短语")
            return probe

        try:
            payload = json.loads(text)
        except (ValueError, UnicodeDecodeError):
            looks_html = text.lstrip()[:1] == "<" or "text/html" in content_type.lower()
            probe.kind = "bad_json"
            probe.detail = ("HTTP 200 返回 HTML 而不是 JSON（可能被拦截）" if looks_html
                            else "HTTP 200 不是合法 JSON（接口可能已变化）")
            return probe

        if isinstance(payload, dict) and _query_rejected(text):
            probe.ok, probe.kind = True, "ok"
            probe.detail = "搜索接口可用（服务端不接受探测词 %r）" % query
            return probe
        ok, kind, detail, count = validate_search_payload(payload)
        probe.ok, probe.kind, probe.detail, probe.book_count = ok, kind, detail, count
        return probe
    finally:
        if owns_session:
            try:
                session.close()
            except Exception:
                pass


CHALLENGE_NOTE = "需挑战验证（客户端可自动处理）"


def probe_layers(domain: str, *, proxy: str = "", timeout: float = PROBE_TIMEOUT, session=None,
                 tcp_probe_fn: Optional[Callable[..., Tuple[bool, str, int, str]]] = None,
                 skip_search: bool = False, cancel_event: Optional[threading.Event] = None) -> DomainProbe:
    """分层探测 L1–L4：网络/代理 → TLS → HTTP → 搜索 API。

    tcp_probe_fn / session 可注入，测试不需要真实网络。
    """
    domain = normalize_domain(domain)
    result = DomainProbe(domain=domain, checked_at=time.time())
    parsed = urlparse(domain)
    host = parsed.hostname or ""

    # L1：代理端点（若配置）或源站 443
    probe_tcp = tcp_probe_fn or tcp_probe
    target_host, target_port, target_name = host, 443, "源站"
    if proxy:
        try:
            from .storage import proxy_parts
            parts = proxy_parts(proxy)
            if parts:
                netloc = parts[3]
                target_host = netloc.rsplit(":", 1)[0] if ":" in netloc else netloc
                target_port = int(netloc.rsplit(":", 1)[1]) if ":" in netloc else 1080
                target_name = "本地代理"
        except (ValueError, IndexError):
            pass
    ok, status, latency, detail = probe_tcp(target_host, target_port, timeout=min(5.0, timeout),
                                            cancel_event=cancel_event)
    result.layers.append(LayerResult("L1", "网络与代理（%s）" % target_name, ok, status, detail, latency))

    # L2 + L3：一次严格校验的 HTTPS 请求；TLS 错误与 HTTP 结果分开记录
    owns_session = session is None
    if session is None:
        session = requests.Session()
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})
    tls_layer = LayerResult("L2", "TLS 安全连接", False, "", "", 0)
    http_layer = LayerResult("L3", "网站可达性", False, "", "", 0)
    try:
        if cancel_event is not None and cancel_event.is_set():
            tls_layer.status, tls_layer.detail = "cancelled", "已取消"
            http_layer.status, http_layer.detail = "cancelled", "已取消"
        else:
            started = time.monotonic()
            try:
                response = session.request(
                    "GET", domain + "/",
                    headers={"User-Agent": config.DEFAULT_USER_AGENT, "Accept": "text/html,*/*;q=0.8"},
                    allow_redirects=False, timeout=(min(5.0, timeout), timeout),
                )
                latency = int((time.monotonic() - started) * 1000)
                status_code = response.status_code
                tls_layer.ok, tls_layer.status, tls_layer.latency_ms = True, "ok", latency
                http_layer.http_status = status_code
                http_layer.latency_ms = latency
                http_layer.ok = 200 <= status_code < 400
                http_layer.status = "ok" if http_layer.ok else ("http_%d" % status_code)
                http_layer.detail = "HTTP %d" % status_code
                text = _response_body(response).decode("utf-8", errors="replace")
                if is_challenge_page(text):
                    # 首页是 JS 挑战页（通常 HTTP 503）：真实客户端会求解后重试，不能算“网站不可达”。
                    # 这里也照样求解并带上 c_token，让 L4 搜索探测拿到与真实客户端相同的条件。
                    result.challenged = True
                    http_layer.ok, http_layer.status, http_layer.detail = True, "challenge", CHALLENGE_NOTE
                    token, _error = solve_challenge(text)
                    if token:
                        try:
                            session.cookies.set("c_token", token, domain=host, path="/")
                        except Exception:
                            pass
                try:
                    response.close()
                except Exception:
                    pass
            except requests.RequestException as exc:
                kind, _retry, detail = _classify_request_exception(exc, host)
                tls_layer.status, tls_layer.detail = kind, detail
                http_layer.status, http_layer.detail = "skipped", "TLS/连接未建立"
        # L4：搜索 API 功能验证（复用同一个 session，仍未登录）
        if skip_search:
            result.search = SearchProbe(domain=domain, checked_at=time.time(),
                                        kind="skipped", detail="未执行")
        else:
            result.search = probe_search_api(domain, proxy=proxy, timeout=timeout,
                                             session=session, cancel_event=cancel_event)
    finally:
        if owns_session:
            try:
                session.close()
            except Exception:
                pass
    result.layers.extend([tls_layer, http_layer])
    return result


class DomainManager:
    """候选域名集合 + 分层探测 + 能力级健康状态 + 熔断 + 选择。

    注意：本类不保存“全局当前域名”。当前域名属于每个账户（Account.domain），
    由调用方写回对应账户的 session，避免多账户互相污染。
    """

    def __init__(self, *, proxy: str = "", timeout: float = PROBE_TIMEOUT,
                 cache_ttl: float = config.DOMAIN_CACHE_TTL, session_factory=None,
                 health_path: str = "", auto_failover: bool = True,
                 preferred_domains: Iterable[str] = (), policy: Optional[BreakerPolicy] = None,
                 auto_save: bool = True) -> None:
        self.proxy = proxy
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self.session_factory = session_factory
        self.auto_failover = bool(auto_failover)
        self.policy = (policy or BreakerPolicy()).normalized()
        self._candidates: List[str] = list(config.DEFAULT_PROBE_DOMAINS)
        self._checks: Dict[str, DomainCheck] = {}
        self._last_refresh = 0.0
        # 能力级健康记录 + 熔断器（域名为键）
        self._health: Dict[str, DomainHealth] = {}
        for domain in self._candidates:
            self._health[domain] = DomainHealth(domain=domain, source="builtin", trusted=True)
        self._switches: List[SwitchRecord] = []
        self._store = HealthStore(health_path) if health_path else None
        self._auto_save = bool(auto_save and self._store is not None)
        self._save_lock = threading.RLock()
        self._last_save = 0.0
        self._dirty = False
        # 单飞：同一 (域名, 能力) 的并发探测只发一次
        self._inflight_guard = threading.RLock()
        self._inflight: Dict[str, threading.Event] = {}
        self._probe_results: Dict[str, Tuple[float, DomainProbe]] = {}
        self._lock = threading.RLock()
        self._load_health()

    # —— 健康状态持久化 ——

    def _load_health(self) -> None:
        if self._store is None:
            return
        try:
            raw = self._store.load()
            healths, switches = HealthStore.load_records(raw)
        except Exception as exc:  # noqa: BLE001 - 健康文件损坏不影响启动
            log.warning("域名健康记录读取失败（%s），重新开始探测", exc)
            return
        for health in healths:
            if not is_allowed_domain(health.domain):
                continue
            if health.domain in self._health:
                # 内置域名：保留受信任标记与来源，合并持久化的状态
                current = self._health[health.domain]
                health.trusted = True
                health.source = current.source
                health.added_at = current.added_at
            self._health[health.domain] = health
            if health.domain not in self._candidates:
                self._candidates.append(health.domain)
        self._switches = switches[-HealthStore.MAX_SWITCHES:]
        if healths or switches:
            log.info("已载入 %d 个域名的健康记录、%d 条切换历史", len(healths), len(switches))

    def save_health(self, *, force: bool = False) -> None:
        if not self._auto_save:
            return
        with self._save_lock:
            now = time.monotonic()
            if not force and not self._dirty and (now - self._last_save) < 5.0:
                return
            try:
                self._store.save(candidates=list(self._health.values()), switches=self._switches)
            except Exception as exc:  # noqa: BLE001 - 诊断信息写失败不影响网络
                log.debug("保存域名健康记录失败：%s", exc)
                return
            self._last_save = now
            self._dirty = False

    # —— 候选管理 ——

    def candidates(self) -> List[str]:
        env = config.env_domain()
        result = []
        for domain in ([env] if env else []) + self._candidates:
            domain = normalize_domain(domain)
            if domain and domain not in result:
                result.append(domain)
        return result

    def health(self, domain: str) -> DomainHealth:
        """返回（必要时创建）某域名的健康记录。"""
        domain = normalize_domain(domain)
        with self._lock:
            record = self._health.get(domain)
            if record is None:
                record = DomainHealth(domain=domain, source="unknown", trusted=False)
                self._health[domain] = record
            return record

    def add_candidate(self, domain: str, *, source: str = "dynamic", trusted: bool = False) -> bool:
        """加入候选（必须过白名单）；重复或非法返回 False。

        动态获取到的新域名默认不受信任：必须先通过分层验证（trusted=True）才允许
        承载账户凭据；内置/用户手动配置的域名经白名单校验后视为可信。
        """
        try:
            normalized = parse_allowed_domain(domain)
        except DomainError:
            log.debug("忽略不在白名单内的候选域名：%s", domain)
            return False
        with self._lock:
            if normalized in self._candidates:
                return False
            self._candidates.append(normalized)
            record = self._health.get(normalized) or DomainHealth(domain=normalized)
            record.domain = normalized
            record.source = source
            record.trusted = bool(trusted or source in ("builtin", "user", "env", "account"))
            self._health[normalized] = record
        self._dirty = True
        self.save_health()
        return True

    def set_trusted(self, domain: str, trusted: bool) -> bool:
        """用户手动把某域名标记为可信/不可信（只能操作白名单内的域名）。"""
        domain = normalize_domain(domain)
        if not is_allowed_domain(domain):
            return False
        record = self.health(domain)
        record.trusted = bool(trusted)
        if trusted:
            record.source = "user"
            if record.verified_at == 0.0:
                record.verified_at = time.time()
        self._dirty = True
        self.save_health()
        return True

    def trusted_candidates(self) -> List[str]:
        return [domain for domain in self.candidates() if self.health(domain).trusted]

    def add_preferred_domains(self, domains: Iterable[str]) -> List[str]:
        """用户配置的可信域名（设置里保存），加入候选并标记受信任。"""
        added = []
        for domain in domains or ():
            domain = normalize_domain(domain)
            if not domain:
                continue
            try:
                parse_allowed_domain(domain)
            except DomainError as exc:
                log.warning("设置里的候选域名无效（%s）", exc)
                continue
            self.health(domain).trusted = True
            self.health(domain).source = "user"
            if self.add_candidate(domain, source="user", trusted=True):
                added.append(domain)
            else:
                self._dirty = True
        self.save_health()
        return added

    # —— 探测与选择 ——

    def checks(self, *, force: bool = False) -> List[DomainCheck]:
        """L3 首页可达性批量探测（快速，不含搜索 API 验证）。"""
        if not force and self._checks and (time.time() - self._last_refresh) < self.cache_ttl:
            return rank_checks(self._checks.values())
        result = probe_domains(self.candidates(), proxy=self.proxy, timeout=self.timeout,
                               session_factory=self.session_factory)
        self._checks = {c.domain: c for c in result}
        self._last_refresh = time.time()
        for check in rank_checks(result):
            log.info("域名探测：%s → %s%s", check.domain, check.status.value,
                     ("（%s）" % check.detail) if check.detail else "")
        return rank_checks(result)

    def best(self, *, force: bool = False, capability: str = SEARCH) -> Optional[DomainCheck]:
        """选出一个可用于该能力的域名（优先真实请求验证过的健康记录）。"""
        healthy = self.best_verified(capability=capability)
        if healthy is not None and healthy.capability(capability).status == HEALTHY:
            return DomainCheck(domain=healthy.domain, status=DomainStatus.HEALTHY,
                               checked_at=healthy.capability(capability).checked_at or time.time())
        for check in self.checks(force=force):
            if check.usable:
                return check
        return None

    def best_verified(self, *, capability: str = SEARCH, require_trusted: bool = True,
                      now: Optional[float] = None) -> Optional[DomainHealth]:
        """从能力健康记录里挑最优域名；跳过熔断中/明确不可用的域名。

        只有“真实请求或探测留下过证据”的域名参与（checked_at > 0），否则
        首次启动时 best() 仍然先用一次 L3 可达性探测来选域名。
        """
        now = time.time() if now is None else now
        candidates = []
        for domain in self.candidates():
            record = self.health(domain)
            if require_trusted and not record.trusted:
                continue
            health = record.capability(capability)
            if health.checked_at <= 0:
                continue
            if health.status == UNHEALTHY:
                continue
            if not record.breaker(capability).peek(now):
                continue
            score = (0 if health.status == HEALTHY else 1, -record.health_score(), record.domain)
            candidates.append((score, record))
        if not candidates:
            return None
        candidates.sort(key=lambda pair: pair[0])
        return candidates[0][1]

    def check_one(self, domain: str, *, path: str = "") -> DomainCheck:
        session = self.session_factory() if self.session_factory else None
        try:
            check = probe_domain(domain, path=path, proxy=self.proxy, timeout=self.timeout, session=session)
        finally:
            if session is not None:
                try:
                    session.close()
                except Exception:
                    pass
        self._checks[check.domain] = check
        return check

    # —— 单飞与分层探测 ——

    def _single_flight(self, key: str, work: Callable[[], DomainProbe]) -> DomainProbe:
        with self._inflight_guard:
            event = self._inflight.get(key)
            if event is None:
                event = threading.Event()
                self._inflight[key] = event
                owner = True
            else:
                owner = False
        if owner:
            try:
                result = work()
            finally:
                with self._inflight_guard:
                    self._inflight.pop(key, None)
                event.set()
            with self._inflight_guard:
                self._probe_results[key] = (time.time(), result)
            return result
        # 跟随者等待发起者结果，避免同一故障地址被多个线程重复探测。
        event.wait(timeout=self.timeout + 10.0)
        with self._inflight_guard:
            cached = self._probe_results.get(key)
        if cached is not None:
            return cached[1]
        return self.probe_health(key, force=True, _skip_flight=True)

    def probe_health(self, domain: str, *, force: bool = False, include_search: bool = True,
                     cancel_event: Optional[threading.Event] = None,
                     _skip_flight: bool = False) -> DomainProbe:
        """对一个域名做完整分层探测（L1–L4），遵守熔断与缓存，并把结果写回健康状态。"""
        domain = normalize_domain(domain)
        now = time.time()
        cached = self._probe_results.get(domain)
        if not force and cached and (now - cached[0]) < min(self.cache_ttl, 300.0):
            return cached[1]
        record = self.health(domain)
        capability = SEARCH if include_search else DOWNLOAD_LINK
        breaker = record.breaker(capability)
        if not force and not breaker.allow(now):
            wait = breaker.wait_seconds(now)
            probe = DomainProbe(domain=domain, checked_at=now)
            probe.layers.append(LayerResult("L0", "熔断状态", False, "circuit_open",
                                            "该域名最近连续失败，%.0f 秒后才允许探测" % wait))
            probe.search = SearchProbe(domain=domain, ok=False, kind="circuit_open",
                                       detail="熔断中，暂不访问", checked_at=now)
            return probe

        def work() -> DomainProbe:
            return probe_layers(domain, proxy=self.proxy, timeout=self.timeout,
                                session=self.session_factory() if self.session_factory else None,
                                skip_search=not include_search, cancel_event=cancel_event)

        if _skip_flight:
            probe = work()
        else:
            try:
                probe = self._single_flight(domain, work)
            except BaseException:
                # 探测过程本身出错：必须把半开探测名额记回失败，避免熔断器卡在 HALF_OPEN。
                record.record_failure(capability, error="探测过程异常")
                self._dirty = True
                raise
        self._apply_probe(probe, record, include_search=include_search)
        self._dirty = True
        self.save_health()
        return probe

    def _apply_probe(self, probe: DomainProbe, record: DomainHealth, *, include_search: bool) -> None:
        """把分层探测结果写回能力健康状态与熔断器。

        L1 失败时 L2/L3 必然跟着失败（同一个连接路径），只记一次域名级失败，
        避免一次探测把连续失败次数翻倍、提前熔断。
        """
        with self._lock:
            l1 = probe.layer("L1")
            l2 = probe.layer("L2")
            link_failed = False
            if l1 is not None and not l1.ok:
                link_failed = True
                if l1.status == "dns_error":
                    detail = "L1 DNS 解析失败：%s" % l1.detail
                elif l1.status == "tcp_refused":
                    detail = "L1 连接被拒绝（可能是代理端口未开）：%s" % l1.detail
                else:
                    detail = "L1 连接失败：%s" % l1.detail
                record.record_failure("", error=detail, domain_wide=True)
                self._checks.pop(record.domain, None)
            if l2 is not None and not l2.ok and not link_failed:
                tls_kind = classify_tls_error(l2.detail) if l2.status == "tls" else ""
                record.record_failure("", error="L2 %s" % l2.detail, domain_wide=True, tls_kind=tls_kind)
                self._checks.pop(record.domain, None)
            if include_search:
                search = probe.search
                if search.ok:
                    record.record_success(SEARCH, latency_ms=search.latency_ms)
                    record.verified_at = time.time()
                    if not record.trusted:
                        # 只有通过功能级验证的动态域名才允许承载账户凭据。
                        record.trusted = True
                        log.info("动态域名 %s 已通过搜索接口验证，标记为可信", record.domain)
                    self._checks[record.domain] = DomainCheck(
                        domain=record.domain, status=DomainStatus.HEALTHY,
                        http_status=search.status, checked_at=time.time())
                else:
                    degraded = search.kind in ("challenge", "login_page", "eapi_error", "bad_json")
                    record.record_failure(SEARCH, error="L4 %s" % search.detail,
                                          status=UNHEALTHY if not degraded else "degraded")
                    self._checks.pop(record.domain, None)

    # —— 结果记录（真实请求后回写） ——

    def record_outcome(self, domain: str, capability: str, ok: bool, *, latency_ms: int = 0,
                       error: str = "", exc: Optional[BaseException] = None) -> None:
        """业务请求完成后回写健康状态；异常类型决定是否按域名级失败处理。"""
        if not domain:
            return
        record = self.health(domain)
        tls_kind = ""
        if exc is not None:
            if isinstance(exc, TLSError):
                tls_kind = exc.kind
                error = error or str(exc)
            elif isinstance(exc, ProxyConnectionError):
                # 代理故障是本机环境问题：不改域名信任，只记录诊断信息。
                record.last_failure_at = time.time()
                record.last_failure = str(exc)[:300]
                self._dirty = True
                self.save_health()
                return
            elif isinstance(exc, Exception) and not error:
                error = str(exc)
        if ok:
            record.record_success(capability, latency_ms=latency_ms)
        else:
            domain_wide = capability in ("", SEARCH) and bool(tls_kind)
            record.record_failure(capability, error=error, domain_wide=domain_wide, tls_kind=tls_kind)
        self._dirty = True
        self.save_health()

    def should_use(self, domain: str, capability: str = SEARCH) -> bool:
        """该域名在该能力上是否还允许访问（熔断器决定，不消耗半开名额）。"""
        return self.health(domain).breaker(capability).peek()

    def breaker_label(self, domain: str, capability: str = SEARCH) -> str:
        return self.health(domain).breaker(capability).label

    # —— 自动切换与历史 ——

    def record_switch(self, from_domain: str, to_domain: str, *, reason: str = "",
                      verified: bool = False, account_id: str = "") -> SwitchRecord:
        entry = SwitchRecord(at=time.time(), from_domain=normalize_domain(from_domain),
                             to_domain=normalize_domain(to_domain), reason=reason,
                             verified=bool(verified), account_id=account_id)
        self._switches.append(entry)
        self._switches = self._switches[-HealthStore.MAX_SWITCHES:]
        self._dirty = True
        self.save_health(force=True)
        log.info("域名切换：%s → %s（%s，%s）", entry.from_domain or "-", entry.to_domain,
                 reason or "未说明", "已验证" if verified else "未验证")
        return entry

    def switches(self, limit: int = 20) -> List[SwitchRecord]:
        return list(self._switches[-limit:])

    def last_good(self) -> Optional[str]:
        """最近一次通过搜索验证的域名（用于“恢复上一次正常配置”）。"""
        best: Optional[DomainHealth] = None
        for record in self._health.values():
            if not record.verified_at:
                continue
            if best is None or record.verified_at > best.verified_at:
                best = record
        return best.domain if best is not None else None

    def probe_all(self, *, include_search: bool = True, max_workers: int = 4,
                  jitter: float = DEFAULT_PROBE_JITTER,
                  cancel_event: Optional[threading.Event] = None) -> List[DomainProbe]:
        """并发探测全部可信候选（有界线程池 + 抖动），返回顺序与候选一致。"""
        domains = self.trusted_candidates() or self.candidates()
        results: List[Optional[DomainProbe]] = [None] * len(domains)

        def run(index: int, domain: str) -> None:
            if jitter > 0:
                time.sleep(random.uniform(0, jitter))
            try:
                results[index] = self.probe_health(domain, force=True, include_search=include_search,
                                                   cancel_event=cancel_event)
            except Exception as exc:  # noqa: BLE001 - 单个域名失败不能影响整体检测
                log.debug("探测 %s 失败：%s", domain, exc)
                probe = DomainProbe(domain=domain, checked_at=time.time())
                probe.search = SearchProbe(domain=domain, kind="error", detail=str(exc)[:200])
                results[index] = probe

        workers = max(1, min(int(max_workers), len(domains) or 1))
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers, thread_name_prefix="zlib-probe") as pool:
            futures = [pool.submit(run, i, d) for i, d in enumerate(domains)]
            for future in futures:
                future.result()
        self.save_health(force=True)
        return [item if item is not None else DomainProbe(domain=d, checked_at=time.time())
                for item, d in zip(results, domains)]

    def fetch_dynamic_domains(self, session, base_domain: str) -> List[str]:
        """从 /eapi/info/domains 读取官方域名列表（候选补充，仍须过白名单，默认不受信任）。"""
        url = normalize_domain(base_domain) + config.EAPI_DOMAINS_PATH
        try:
            resp = session.request("GET", url, headers={
                "User-Agent": config.DEFAULT_USER_AGENT,
                "Accept": "application/json",
            }, timeout=(5.0, self.timeout), allow_redirects=True)
            payload = json.loads(resp.content.decode("utf-8"))
        except (requests.RequestException, ValueError, UnicodeDecodeError) as exc:
            log.debug("获取动态域名列表失败：%s", exc)
            return []
        if not isinstance(payload, dict) or not payload.get("success"):
            return []
        added = []
        for item in payload.get("domains") or []:
            raw = item.get("domain") if isinstance(item, dict) else item
            if not raw:
                continue
            if self.add_candidate("https://" + str(raw), source="dynamic", trusted=False):
                added.append("https://" + str(raw))
        if added:
            log.info("发现新的候选域名（等待验证后才可用于账户请求）：%s", "、".join(added))
        return added

    def domain_health(self, domain: str, *, force: bool = False) -> DomainCheck:
        domain = normalize_domain(domain)
        if not force and (time.time() - self._last_refresh) < self.cache_ttl and domain in self._checks:
            return self._checks[domain]
        check = probe_domain(domain, proxy=self.proxy, timeout=self.timeout)
        self._checks[domain] = check
        return check

    # —— 诊断快照（GUI / 日志共用） ——

    def snapshot(self, *, capability: str = SEARCH) -> Dict[str, Any]:
        rows = []
        for domain in self.candidates():
            record = self.health(domain)
            health = record.capability(capability)
            check = self._checks.get(domain)
            rows.append({
                "domain": domain,
                "trusted": record.trusted,
                "source": record.source,
                "score": record.health_score(),
                "status": health.label,
                "capability_status": health.status,
                "latency_ms": health.latency_ms or record.latency_ms,
                "avg_latency_ms": round(record.avg_latency_ms),
                "http_status": check.http_status if check is not None else 0,
                "homepage": check.status.label if check is not None else "",
                "breaker": record.breaker(capability).label,
                "tls_error": record.tls_error,
                "last_success_at": record.last_success_at,
                "last_failure": record.last_failure,
                "last_failure_at": record.last_failure_at,
                "capabilities": {name: record.capability(name).label for name in CAPABILITIES},
            })
        rows.sort(key=lambda row: (-row["score"], row["domain"]))
        return {"capability": capability, "capability_label": CAPABILITY_LABELS.get(capability, capability),
                "domains": rows, "last_good": self.last_good(),
                "switches": [entry.to_dict() for entry in self.switches(10)]}


# 需求里提到的名字：DomainManager 即统一实现，保留别名便于调用方使用新名称。
DomainHealthManager = DomainManager
