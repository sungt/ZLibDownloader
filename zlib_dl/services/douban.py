# -*- coding: utf-8 -*-
"""豆瓣评分：搜索页内嵌数据解析、书名匹配与结果结构化。

- 只读取豆瓣公开搜索页 `search.douban.com/book/subject_search`，页面里带
  `window.__DATA__` JSON（title / abstract / rating / url / id）；
- 匹配以书名为主、作者和年份为辅，宁缺毋滥：匹配不上返回 missing，不猜；
- 评分缓存由 GUI 管理；HTTP 至少间隔 1.6 秒，GUI 串行查询仍间隔 4 秒。
- 可注入 Chrome 恢复器，通行 Cookie 仅在内存短期保存，恢复后只重试一次。
"""

from __future__ import annotations

import difflib
import json
import re
import threading
import time
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from .. import config
from ..logs import log
from ..models import normalize_year

SEARCH_URL = "https://search.douban.com/book/subject_search"
_DATA_MARKER = "window.__DATA__"

_AUTHOR_SPLIT = re.compile(r"[,，、;；/|]")
_AUTHOR_PARENS = re.compile(r"[（(][^（()）]*[)）]")
_AUTHOR_BRACKETS = re.compile(r"^\s*[\[【][^\]】]{1,10}[\]】]\s*")
_AUTHOR_ROLE = re.compile(r"(著|編著|编著|主编|編|编|译|譯|等|著者|作者|校注|校訂|校订)+$")
_ISBN_CLEAN = re.compile(r"[^0-9Xx]")
_NORMALIZE = re.compile(r"[\s\u3000·・,，。.:：;；!！?？'\"“”‘’()（）\[\]【】<>《》〈〉—\-_/\\|~]+")
_YEAR = re.compile(r"(19\d{2}|20\d{2})")
_TITLE_SPLIT = re.compile(r"\s*[:：]\s*|\s+[—–-]{1,2}\s+|\s*\|\s*")


class DoubanError(Exception):
    """豆瓣查询失败（网络错误、页面格式变化等）；调用方可稍后重试。"""


class DoubanBlocked(DoubanError):
    """豆瓣要求验证或临时拒绝访问：应退避一段时间，不要连续重试。"""


class DoubanNetworkError(DoubanError):
    """连不上豆瓣（超时、代理连不上、连接被重置、TLS 失败）：换出口或稍后再试。"""

    def __init__(self, message: str, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason or message   # 短原因，例如“直连连接超时”“经代理代理连不上”


# 豆瓣连接方式（设置项 douban_route）
ROUTE_AUTO, ROUTE_DIRECT, ROUTE_PROXY = "auto", "direct", "proxy"
ROUTES = (ROUTE_AUTO, ROUTE_DIRECT, ROUTE_PROXY)


def network_reason(exc) -> str:
    """把 requests 的异常归成一句中文原因，写进提示和日志（不带长 URL）。"""
    import requests
    text = str(exc)
    if isinstance(exc, requests.exceptions.ProxyError) or "ProxyError" in text:
        return "代理连不上"
    if isinstance(exc, (requests.exceptions.ConnectTimeout, requests.exceptions.ReadTimeout, requests.exceptions.Timeout)):
        return "连接超时"
    if isinstance(exc, requests.exceptions.SSLError):
        return "TLS 握手失败"
    if "reset" in text.lower() or "aborted" in text.lower() or "10054" in text:
        return "连接被重置"
    if "Name or service" in text or "getaddrinfo" in text or "NameResolution" in text:
        return "域名解析失败"
    return "连接失败"


@dataclass
class DoubanRating:
    value: str = ""            # 形如 "9.4"；无评分时为空
    count: int = 0             # 评价人数
    status: str = "missing"    # found（有评分）/ unrated（有条目但暂无评分）/ missing（没找到）
    subject_id: str = ""
    subject_url: str = ""
    matched_title: str = ""
    matched_year: str = ""
    matched_author: str = ""

    @property
    def display(self) -> str:
        if self.status == "found" and self.value:
            return self.value
        if self.status == "unrated":
            return "暂无"
        return ""


def normalize_text(text: Any) -> str:
    """书名/作者比较用：全角转半角、去空白与标点、统一小写。"""
    text = unicodedata.normalize("NFKC", str(text or "")).lower()
    return _NORMALIZE.sub("", text)


def author_token(author: Any) -> str:
    """取第一位作者：去掉开头的国别标记、括号里的外文名、逗号后的合著者和“著/编/译”等角色后缀。"""
    first = _AUTHOR_SPLIT.split(str(author or ""), 1)[0].strip()
    for _ in range(3):
        cleaned = _AUTHOR_PARENS.sub("", _AUTHOR_BRACKETS.sub("", first)).strip()
        if cleaned == first:
            break
        first = cleaned
    return _AUTHOR_ROLE.sub("", first).strip()


def isbn_digits(isbn: Any) -> str:
    return _ISBN_CLEAN.sub("", str(isbn or "")).upper()


def rating_key(title: Any, author: Any = "") -> str:
    """缓存键：规范化书名 + 首位作者；豆瓣评分视为作品级，不区分版次（ISBN 只用于搜索）。"""
    normalized = normalize_text(title)
    if not normalized:
        return ""
    return "book:%s|%s" % (normalized[:80], normalize_text(author_token(author))[:40])


def display_text(record: Optional[Dict[str, Any]]) -> str:
    """缓存行 → 列表显示文本：有评分显示分数，有条目无评分显示“暂无”，没找到留空。"""
    if not record:
        return ""
    if str(record.get("status") or "") == "found":
        return str(record.get("value") or "")
    if str(record.get("status") or "") == "unrated":
        return "暂无"
    return ""


# 本次运行已拿到的评分文字：行渲染时直接取，避免队列行每秒重写时评分一闪一闪。
_TEXT_CACHE: Dict[str, str] = {}


def remember_text(key: str, text: str) -> None:
    if key:
        _TEXT_CACHE[str(key)] = str(text or "")


def text_for(title: Any, author: Any = "") -> str:
    return _TEXT_CACHE.get(rating_key(title, author), "")


def clear_text_cache() -> None:
    _TEXT_CACHE.clear()


def parse_search_page(text: str) -> Dict[str, Any]:
    """从搜索页 HTML 取出 __DATA__ JSON；缺少数据块时区分“被封”与“格式变化”。"""
    index = str(text or "").find(_DATA_MARKER)
    if index < 0:
        lowered = str(text or "").lower()
        if "captcha" in lowered or "verify" in lowered or "sec.douban.com" in lowered:
            raise DoubanBlocked("豆瓣要求完成验证")
        raise DoubanError("豆瓣搜索页缺少数据块（页面格式可能已变化）")
    start = str(text).find("{", index)
    try:
        data, _ = json.JSONDecoder().raw_decode(str(text)[start:])
    except ValueError as exc:
        raise DoubanError("豆瓣搜索页数据无法解析：%s" % exc) from exc
    if not isinstance(data, dict):
        raise DoubanError("豆瓣搜索页数据格式异常")
    error = str(data.get("error_info") or "").strip()
    if error:
        # 限流时豆瓣仍返回 HTTP 200 + 空 items（如“搜索太频繁了”）：必须当退避信号，
        # 不能当成“没找到”，否则会把豆瓣有评分的书错误地缓存成缺失。
        raise DoubanBlocked("豆瓣搜索受限：%s" % error)
    return data


def search_items(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    """只保留真正的图书条目（跳过“搜索更多作者”等模板）。"""
    return [item for item in (data.get("items") or [])
            if isinstance(item, dict) and item.get("tpl_name") == "search_subject"]


def _title_variants(text: Any) -> List[str]:
    """书名比较用的候选形式：完整书名 + 去掉副标题后的主标题。

    豆瓣与 Z-Library 对“主标题:副标题”的写法不一致（如“屏幕前的童年:科技产品…”）,
    两边任一取主标题、任一取全名都应能匹配上。
    """
    raw = str(text or "")
    variants = [raw, *(_TITLE_SPLIT.split(raw))]
    seen, result = set(), []
    for variant in variants:
        normalized = normalize_text(variant)
        if normalized and normalized not in seen:
            seen.add(normalized)
            result.append(normalized)
    return result


def _title_score(wanted: List[str], candidate: List[str]) -> float:
    best = 0.0
    for left in wanted:
        for right in candidate:
            if left == right:
                score = 1.0
            else:
                shorter, longer = sorted((left, right), key=len)
                if shorter in longer and len(shorter) / len(longer) >= 0.5:
                    score = 0.85
                else:
                    score = 0.7 * difflib.SequenceMatcher(None, left, right).ratio()
            if score > best:
                best = score
    return best


def pick_match(items: List[Dict[str, Any]], title: Any, author: Any = "", year: Any = "") -> Optional[Dict[str, Any]]:
    """在候选条目里选最像的一本；书名证据不足就返回 None（宁可没有评分也不张冠李戴）。"""
    wanted_title = _title_variants(title)
    if not wanted_title:
        return None
    wanted_author = normalize_text(author_token(author))
    wanted_year = normalize_year(year)
    best: Optional[Dict[str, Any]] = None
    best_score = -1.0
    for item in items:
        title_score = _title_score(wanted_title, _title_variants(item.get("title")))
        if title_score < 0.7:
            continue
        parts = [part.strip() for part in str(item.get("abstract") or "").split("/") if part.strip()]
        item_author = normalize_text(parts[0] if parts else "")
        score = title_score
        if wanted_author and item_author:
            score += 0.25 if (wanted_author in item_author or item_author in wanted_author) else -0.1
        rating = item.get("rating") if isinstance(item.get("rating"), dict) else {}
        try:
            if float(rating.get("value") or 0) > 0:
                score += 0.05
        except (TypeError, ValueError):
            pass
        if wanted_year and _YEAR.search(str(item.get("abstract") or "")):
            if wanted_year == _YEAR.search(str(item.get("abstract") or "")).group(1):
                score += 0.05
        if score > best_score:
            best, best_score = item, score
    return best


def rating_from_item(item: Dict[str, Any]) -> DoubanRating:
    rating = item.get("rating") if isinstance(item.get("rating"), dict) else {}
    try:
        value = float(rating.get("value") or 0)
    except (TypeError, ValueError):
        value = 0.0
    try:
        count = int(rating.get("count") or 0)
    except (TypeError, ValueError):
        count = 0
    parts = [part.strip() for part in str(item.get("abstract") or "").split("/") if part.strip()]
    year_match = _YEAR.search(str(item.get("abstract") or ""))
    return DoubanRating(
        value=("%.1f" % value) if value > 0 else "",
        count=count,
        status="found" if value > 0 else "unrated",
        subject_id=str(item.get("id") or ""),
        subject_url=str(item.get("url") or ""),
        matched_title=str(item.get("title") or ""),
        matched_year=year_match.group(1) if year_match else (parts[2][:4] if len(parts) > 2 else ""),
        matched_author=parts[0] if parts else "",
    )


def query_text(title: Any, author: Any = "", isbn: Any = "") -> str:
    """搜索关键词：优先 ISBN，其次“书名 + 首位作者”。"""
    digits = isbn_digits(isbn)
    if len(digits) in (10, 13):
        return digits
    token = author_token(author)
    title = str(title or "").strip()
    return ("%s %s" % (title, token)).strip() if token else title


class DoubanService:
    """串行 HTTP 通道；恢复器由应用上下文注入，测试可替换会话及浏览器。"""

    def __init__(self, *, timeout_provider=None, proxy_provider=None, session=None,
                 user_agent: str = config.DEFAULT_USER_AGENT, recovery=None,
                 recovery_enabled=None, request_interval=1.6, route_provider=None) -> None:
        self._session = session
        self._lock = threading.RLock()
        self._request_lock = threading.RLock()
        self._shutdown = threading.Event()
        self.user_agent = user_agent
        self.timeout_provider = timeout_provider or (lambda: 12.0)
        self.proxy_provider = proxy_provider or (lambda: "")
        self.recovery = recovery
        self.recovery_enabled = recovery_enabled or (lambda: True)
        self.request_interval = max(0, float(request_interval))
        self._last_request = -100.0
        # 连接方式：默认沿用代理（单独使用本类时与旧行为一致）；应用里按设置传入，默认“自动”
        self.route_provider = route_provider or (lambda: ROUTE_PROXY)
        self._auto_proxy: Optional[str] = None   # “自动”模式上次成功的出口（'' = 直连）
        self.last_route = ""                     # 最近一次成功请求用的出口：直连 / 代理

    def cancel_pending(self):
        self._shutdown.set()
        if self.recovery is not None:
            self.recovery.close()

    def close(self) -> None:
        self.cancel_pending()
        with self._lock:
            session, self._session = self._session, None
        if session is not None:
            try:
                session.close()
            except Exception:
                pass

    def _effective_proxy(self, url):
        import requests
        configured = str(self.proxy_provider() or '')
        if configured:
            return configured
        inherited = requests.utils.get_environ_proxies(url)
        return str(inherited.get('https') or inherited.get('all') or '')

    def _routes(self, url) -> List[str]:
        """本次请求依次尝试的出口（代理地址；'' 表示直连）。

        豆瓣是国内网站：经海外代理出口访问更容易被限流（“搜索访问太频繁”），代理节点也可能根本连不上豆瓣。
        “自动”先直连，连不上再走代理，并记住上次成功的出口；“直连”“走代理”只用一种。
        """
        proxy = self._effective_proxy(url)
        route = str(self.route_provider() or ROUTE_AUTO)
        if route == ROUTE_DIRECT:
            return [""]
        if route == ROUTE_PROXY or not proxy:
            return [proxy]
        first = self._auto_proxy if self._auto_proxy in ("", proxy) else ""
        return [first, proxy if first == "" else ""]

    def _http(self, proxy=None):
        import requests
        with self._lock:
            if self._shutdown.is_set():
                raise DoubanError('豆瓣查询已取消')
            if self._session is None:
                self._session = requests.Session()
            session = self._session
        session.headers.update({"User-Agent": self.user_agent, "Accept-Language": "zh-CN,zh;q=0.9",
                                "Referer": SEARCH_URL})
        # 显式解析代理，浏览器和 HTTP 使用同一出口；不让环境代理覆盖配置。
        session.trust_env = False
        session.proxies.clear()
        proxy = self._effective_proxy(SEARCH_URL) if proxy is None else proxy
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        return session

    @staticmethod
    def _close_response(response):
        close = getattr(response, 'close', None)
        if close:
            close()

    def _get_response(self, url, *, referer, proxy, params=None, image=False):
        import requests
        from urllib.parse import urljoin, urlsplit
        from .douban_browser import BrowserPassError, checked_url
        current = checked_url(url, images=image)
        checked_url(referer)
        session = self._http(proxy)
        for redirect in range(6):
            wait = self.request_interval-(time.monotonic()-self._last_request)
            if self._shutdown.wait(max(0, wait)):
                raise DoubanError('豆瓣查询已取消')
            self._last_request = time.monotonic()
            cookie = self.recovery.header(current, proxy) if self.recovery is not None and self.recovery_enabled() else ''
            headers = {'User-Agent':self.user_agent, 'Referer':referer, 'Cookie':cookie}
            try:
                response = session.get(current, params=params, headers=headers,
                    timeout=float(self.timeout_provider() or 12.0), stream=image, allow_redirects=False)
            except requests.RequestException as exc:
                reason = ('经代理：' if proxy else '直连：') + network_reason(exc)
                raise DoubanNetworkError('豆瓣请求失败（%s），请检查网络与代理后重试' % reason, reason) from None
            status = int(getattr(response, 'status_code', 200))
            location = str((getattr(response, 'headers', {}) or {}).get('Location') or '')
            if status not in (301, 302, 303, 307, 308) or not location:
                return response, False, cookie
            destination = urljoin(current, location)
            if urlsplit(destination).hostname == 'sec.douban.com':
                try:
                    checked_url(destination)
                except BrowserPassError:
                    self._close_response(response)
                    raise
                return response, True, cookie
            self._close_response(response)
            current = checked_url(destination, images=image)
            params = None
        raise DoubanError('豆瓣资源重定向过多')

    @staticmethod
    def _block_kind(response, security_redirect=False, *, image=False):
        from urllib.parse import urlsplit
        if security_redirect or urlsplit(str(getattr(response, 'url', '') or '')).hostname == 'sec.douban.com':
            return 'pow'
        status = int(getattr(response, 'status_code', 200))
        headers = getattr(response, 'headers', {}) or {}
        content_type = str(headers.get('Content-Type') or '').lower()
        if image and status < 300 and content_type.startswith('image/'):
            return ''
        # 不读取图片正文来猜验证；HTML 风控响应才检查页面标记。
        if image and 'image/' not in content_type and hasattr(response,'iter_content'):
            chunks, size = [], 0
            for chunk in response.iter_content(8192):
                if chunk:
                    chunks.append(chunk);size += len(chunk)
                if size >= 65536:
                    break
            text = b''.join(chunks)[:65536].decode('utf-8',errors='replace')
        else:
            text = str(getattr(response, 'text', '') or '') if not image else ''
        lowered = text.lower()
        if not image and status < 400 and _DATA_MARKER in text:
            return ''  # 正常短数据块也能表示空结果，交给解析器判断 error_info。
        if 'sec.douban.com' in lowered or '点我继续浏览' in text:
            return 'pow'
        if status == 429 or 'captcha' in lowered or 'verify' in lowered or '验证码' in text:
            return 'blocked'
        if (not image and (status < 400 or status in (403,418)) and len(text) < 8000 and
                (not text.strip() or text.lstrip().lower().startswith(('<html', '<!doctype')))):
            return 'short'
        if status in (403,418):
            return 'blocked'
        return ''

    def _fetch(self, url, *, referer, params=None, image=False):
        from urllib.parse import urlencode
        from .douban_browser import BrowserPassError, checked_url
        target = checked_url(url, images=image)
        if params:
            target += ('&' if '?' in target else '?')+urlencode(params)
        with self._request_lock:
            if self._shutdown.is_set():
                raise DoubanError('豆瓣查询已取消')
            routes = self._routes(target)
            response = None
            try:
                for index, proxy in enumerate(routes):
                    try:
                        response, redirected, cookie = self._get_response(url, referer=referer, proxy=proxy,
                                                                          params=params, image=image)
                    except DoubanNetworkError as exc:
                        if index + 1 >= len(routes):
                            raise
                        log.info("%s；改用%s再试", exc, "代理" if routes[index + 1] else "直连")
                        continue
                    if len(routes) > 1 and self._auto_proxy != proxy:
                        if self._auto_proxy is not None:
                            log.info("豆瓣查询改为%s", "经代理" if proxy else "直连")
                        self._auto_proxy = proxy
                    self.last_route = "代理" if proxy else "直连"
                    break
                kind = self._block_kind(response, redirected, image=image)
                if kind in ('pow', 'short') and self.recovery is not None and self.recovery_enabled():
                    self._close_response(response);response = None
                    try:
                        self.recovery.recover(target, referer=referer, user_agent=self.user_agent,
                                              proxy=proxy, rejected_cookie=cookie)
                    except BrowserPassError as exc:
                        raise DoubanBlocked('豆瓣验证恢复未完成：'+str(exc)) from None
                    response, redirected, _ = self._get_response(url, referer=referer, proxy=proxy, params=params, image=image)
                    kind = self._block_kind(response, redirected, image=image)
                status = int(getattr(response, 'status_code', 200))
                if kind in ('pow', 'blocked'):
                    raise DoubanBlocked('豆瓣仍要求验证或暂时拒绝访问，已停止重试并退避')
                if status >= 400:
                    raise DoubanError('豆瓣资源返回 HTTP %d' % status)
                if kind == 'short':
                    raise DoubanError('豆瓣页面不完整或格式已变化')
                return response
            except BrowserPassError as exc:
                if response is not None:
                    self._close_response(response)
                raise DoubanError(str(exc)) from None
            except Exception:
                if response is not None:
                    self._close_response(response)
                raise

    def fetch_search(self, query: str) -> str:
        query = str(query or '').strip()
        if not query:
            raise DoubanError('没有可用于搜索的关键词')
        response = self._fetch(SEARCH_URL, referer=SEARCH_URL, params={'search_text':query})
        try:
            return str(getattr(response, 'text', '') or '')
        finally:
            self._close_response(response)

    def fetch_image(self, url, *, referer='https://book.douban.com/'):
        from .douban_browser import checked_url
        checked_url(url, images=True)
        return self._fetch(url, referer=referer, image=True)

    def lookup(self, title: Any, author: Any = "", isbn: Any = "", year: Any = "") -> DoubanRating:
        """查询一本书的豆瓣评分；匹配不上返回 status=missing。"""
        title = str(title or "").strip()
        if not title and not isbn_digits(isbn):
            return DoubanRating()
        html = self.fetch_search(query_text(title, author, isbn))
        items = search_items(parse_search_page(html))
        item = pick_match(items, title, author, year)
        if item is None:
            return DoubanRating()
        return rating_from_item(item)
