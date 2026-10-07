# -*- coding: utf-8 -*-
"""假 HTTP 传输层：模拟 requests.Session 的行为，供内核单测使用。

只实现内核真正用到的接口：request/close/cookies/proxies/headers。
支持：路由匹配（字符串包含/正则/可调用）、顺序响应（重试测试）、
Set-Cookie 落 jar、stream 分块、记录每次请求（headers/data/params）以便断言。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlparse

import requests
from requests.structures import CaseInsensitiveDict


class FakeResponse:
    def __init__(self, status_code: int = 200, content: Any = b"", headers: Optional[Dict[str, str]] = None,
                 url: str = "", set_cookies: Optional[Dict[str, str]] = None,
                 chunks: Optional[Sequence[bytes]] = None, reason: str = "") -> None:
        self.status_code = status_code
        self.headers = CaseInsensitiveDict(headers or {})
        if isinstance(content, str):
            content = content.encode("utf-8")
        self._content = bytes(content or b"")
        self.url = url
        self.request = SimpleNamespace(url=url)
        self._set_cookies = dict(set_cookies or {})
        # chunks 可以是 list，也可以是返回迭代器的 callable（用于模拟中途断流）
        self._chunks = chunks
        if self._set_cookies and "Set-Cookie" not in self.headers:
            self.headers["Set-Cookie"] = ", ".join(
                "%s=%s" % (k, v) for k, v in self._set_cookies.items())
        self.reason = reason
        self.closed = False
        self.raw = SimpleNamespace(headers=SimpleNamespace(getlist=lambda name: []))

    @property
    def content(self) -> bytes:
        return self._content

    @property
    def text(self) -> str:
        return self._content.decode("utf-8", errors="replace")

    def json(self):
        return json.loads(self.text)

    def iter_content(self, chunk_size: int = 65536):
        if self._chunks is not None:
            source = self._chunks() if callable(self._chunks) else self._chunks
            for chunk in source:
                yield chunk
            return
        data = self._content
        for index in range(0, len(data), chunk_size):
            yield data[index:index + chunk_size]

    def close(self) -> None:
        self.closed = True


@dataclass
class Route:
    method: str
    matcher: Any                     # str=包含匹配 / re.Pattern / callable(url)->bool
    responder: Any                   # FakeResponse / callable / list[FakeResponse|callable]
    calls: int = 0


@dataclass
class RecordedCall:
    method: str = ""
    url: str = ""
    headers: Dict[str, str] = field(default_factory=dict)
    data: Any = None
    params: Any = None
    stream: bool = False
    allow_redirects: bool = True

    def header(self, name: str) -> str:
        for key, value in self.headers.items():
            if key.lower() == name.lower():
                return value
        return ""

    def form(self) -> Dict[str, Any]:
        """把 data（dict 或 list[tuple]）整理成便于断言的 dict（重复键存 list）。"""
        result: Dict[str, Any] = {}
        if isinstance(self.data, dict):
            items = self.data.items()
        elif isinstance(self.data, (list, tuple)):
            items = self.data
        else:
            return result
        for key, value in items:
            if key in result:
                if not isinstance(result[key], list):
                    result[key] = [result[key]]
                result[key].append(value)
            else:
                result[key] = value
        return result


class FakeSession:
    """requests.Session 的最小替身。"""

    def __init__(self) -> None:
        self.cookies = requests.cookies.RequestsCookieJar()
        self.headers: Dict[str, str] = {}
        self.proxies: Dict[str, str] = {}
        self.routes: List[Route] = []
        self.calls: List[RecordedCall] = []
        self.default = FakeResponse(404, b"no route", url="")

    # —— 配置 ——

    def add(self, method: str, matcher: Any, responder: Any) -> "FakeSession":
        self.routes.append(Route(method=method.upper(), matcher=matcher, responder=responder))
        return self

    def add_json(self, method: str, matcher: Any, payload: Any, status: int = 200,
                 headers: Optional[Dict[str, str]] = None, **kwargs) -> "FakeSession":
        body = payload if isinstance(payload, (bytes, str)) else json.dumps(payload, ensure_ascii=False)
        merged = {"Content-Type": "application/json; charset=utf-8"}
        merged.update(headers or {})
        return self.add(method, matcher, FakeResponse(status, body, merged, **kwargs))

    # —— 请求 ——

    def get(self, url: str, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs):
        return self.request("POST", url, **kwargs)

    def request(self, method: str, url: str, **kwargs):
        call = RecordedCall(
            method=method.upper(),
            url=url,
            headers=dict(kwargs.get("headers") or {}),
            data=kwargs.get("data"),
            params=kwargs.get("params"),
            stream=bool(kwargs.get("stream")),
            allow_redirects=bool(kwargs.get("allow_redirects", True)),
        )
        self.calls.append(call)
        route = self._match(method.upper(), url)
        if route is None:
            response = FakeResponse(self.default.status_code, self.default.content, dict(self.default.headers), url=url)
        else:
            response = self._respond(route, url, kwargs)
        if not isinstance(response, FakeResponse):
            raise response if isinstance(response, BaseException) else RuntimeError("bad responder: %r" % (response,))
        response.url = response.url or url
        response.request = SimpleNamespace(url=response.url)
        self._apply_set_cookies(response, url)
        return response

    def _match(self, method: str, url: str) -> Optional[Route]:
        for route in self.routes:
            if route.method != method:
                continue
            matcher = route.matcher
            if isinstance(matcher, str):
                if matcher in url:
                    return route
            elif isinstance(matcher, re.Pattern):
                if matcher.search(url):
                    return route
            elif callable(matcher):
                if matcher(url):
                    return route
        return None

    def _respond(self, route: Route, url: str, kwargs) -> Any:
        responder = route.responder
        if isinstance(responder, list):
            index = min(route.calls, len(responder) - 1)
            responder = responder[index]
        route.calls += 1
        if callable(responder):
            return responder(url, kwargs, route.calls)
        return responder

    def _apply_set_cookies(self, response: FakeResponse, url: str) -> None:
        if not response._set_cookies:
            return
        host = urlparse(response.url or url).hostname or "localhost"
        for name, value in response._set_cookies.items():
            self.cookies.set(name, value, domain=host, path="/")

    def close(self) -> None:
        pass


def json_response(payload: Any, status: int = 200, **kwargs) -> FakeResponse:
    body = json.dumps(payload, ensure_ascii=False)
    headers = {"Content-Type": "application/json; charset=utf-8"}
    headers.update(kwargs.pop("headers", {}) or {})
    return FakeResponse(status, body, headers, **kwargs)


def html_response(body: str, status: int = 200, **kwargs) -> FakeResponse:
    headers = {"Content-Type": "text/html; charset=utf-8"}
    headers.update(kwargs.pop("headers", {}) or {})
    return FakeResponse(status, body, headers, **kwargs)
