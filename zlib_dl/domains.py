# -*- coding: utf-8 -*-
"""域名管理：白名单校验、健康探测（移植 domain_probe.go）、候选域名与选择。

关键约束（来自参考项目）：
- 只能 HTTPS 源站、无端口/路径/查询/凭据；hostname 必须等于白名单后缀或其子域名；
- 探测只做未登录 GET，不修改任何客户端状态；
- `challenged` 是可用状态（客户端会自动解挑战）；只有 blocked/loop/http_error/network_error 不可用；
- 动态域名列表只能作为候选补充，仍须过白名单。
"""

from __future__ import annotations

import concurrent.futures
import json
import time
from typing import Dict, Iterable, List, Optional
from urllib.parse import urljoin, urlparse

import requests

from . import config
from .challenge import is_bot_protection_response, is_challenge_page
from .errors import DomainError
from .logs import log
from .models import DomainCheck, DomainStatus

PROBE_TIMEOUT = 10.0
MAX_PROBE_REDIRECTS = 3
MAX_PROBE_BODY = 64 * 1024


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


def probe_domain(domain: str, *, path: str = "", proxy: str = "", timeout: float = PROBE_TIMEOUT,
                 session=None) -> DomainCheck:
    """单域名探测。session 可注入（测试用），默认新建 requests.Session。"""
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


def _network_detail(exc: BaseException) -> str:
    name = type(exc).__name__
    text = str(exc).strip().replace("\n", " ")
    return ("%s: %s" % (name, text))[:300] if text else name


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


class DomainManager:
    """候选域名集合 + 探测缓存 + 选择。

    注意：本类不保存“全局当前域名”。当前域名属于每个账户（Account.domain），
    由调用方写回对应账户的 session，避免多账户互相污染。
    """

    def __init__(self, *, proxy: str = "", timeout: float = PROBE_TIMEOUT,
                 cache_ttl: float = config.DOMAIN_CACHE_TTL, session_factory=None) -> None:
        self.proxy = proxy
        self.timeout = timeout
        self.cache_ttl = cache_ttl
        self.session_factory = session_factory
        self._candidates: List[str] = list(config.DEFAULT_PROBE_DOMAINS)
        self._checks: Dict[str, DomainCheck] = {}
        self._last_refresh = 0.0

    # —— 候选管理 ——

    def candidates(self) -> List[str]:
        env = config.env_domain()
        result = []
        for domain in ([env] if env else []) + self._candidates:
            domain = normalize_domain(domain)
            if domain and domain not in result:
                result.append(domain)
        return result

    def add_candidate(self, domain: str) -> bool:
        """加入候选（必须过白名单）；重复或非法返回 False。"""
        try:
            normalized = parse_allowed_domain(domain)
        except DomainError:
            log.debug("忽略不在白名单内的候选域名：%s", domain)
            return False
        if normalized in self._candidates:
            return False
        self._candidates.append(normalized)
        return True

    # —— 探测与选择 ——

    def checks(self, *, force: bool = False) -> List[DomainCheck]:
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

    def best(self, *, force: bool = False) -> Optional[DomainCheck]:
        for check in self.checks(force=force):
            if check.usable:
                return check
        return None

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

    def fetch_dynamic_domains(self, session, base_domain: str) -> List[str]:
        """从 /eapi/info/domains 读取官方域名列表（候选补充，仍须过白名单）。"""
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
            if self.add_candidate("https://" + str(raw)):
                added.append("https://" + str(raw))
        if added:
            log.info("发现新的候选域名：%s", "、".join(added))
        return added

    def domain_health(self, domain: str, *, force: bool = False) -> DomainCheck:
        domain = normalize_domain(domain)
        if not force and (time.time() - self._last_refresh) < self.cache_ttl and domain in self._checks:
            return self._checks[domain]
        check = probe_domain(domain, proxy=self.proxy, timeout=self.timeout)
        self._checks[domain] = check
        return check
