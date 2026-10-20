# -*- coding: utf-8 -*-
"""代理识别与分层测试：DIRECT / 系统代理 / HTTP(S) / SOCKS5(5H) / 手动地址。

原则：
- 只读地识别系统代理与环境变量，**绝不修改** Windows 系统代理或 v2rayN 配置；
- 不假设 v2rayN 固定端口（10808/10815 只是可能值）；本地端口扫描必须由用户主动触发、
  范围受限、可取消，且只做本机回环连接，不访问外网；
- TUN 模式不要求显式 HTTP 代理：没有系统代理时提示“可能直连/TUN”，而不是报错；
- 测试结果分四层展示：本地代理 / TLS 验证 / 网站连接 / 搜索 API。

本模块不 import tkinter；socket/session 均可注入，便于故障注入测试。
"""

from __future__ import annotations

import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

from .domains import LayerResult, probe_layers, tcp_probe
from .logs import log
from .storage import proxy_host, proxy_parts

# 常见本地代理端口（仅用于用户主动触发的扫描；不是默认值，也不作为信任依据）
COMMON_LOCAL_PROXY_PORTS = (
    10808, 10809, 10810, 10811, 10815, 10816, 10817, 10818, 10819,
    7890, 7891, 7897, 7898, 20171, 20172, 2080, 8889,
)
# 扫描的硬上限：防止配置错误时长时间卡住界面
MAX_SCAN_PORTS = 32
PROXY_SCHEMES = ("http", "https", "socks5", "socks5h")


@dataclass
class ProxyCandidate:
    """一个候选代理地址（来源 + 说明），用于“代理自动检测与测试”。"""

    url: str = ""
    source: str = ""          # settings / env / system / scan / manual
    detail: str = ""

    @property
    def display(self) -> str:
        """界面显示：隐藏认证信息，避免把代理密码显示到屏幕或日志。"""
        parsed = proxy_parts(self.url)
        if not parsed or parsed[1] is None:
            return self.url
        scheme, _user, _password, host, path, query, fragment = parsed
        return "%s://[凭据已隐藏]@%s%s" % (scheme, host, (path or ""))

    @property
    def source_label(self) -> str:
        return {"settings": "已保存设置", "env": "环境变量", "system": "Windows 系统代理",
                "scan": "本机端口探测", "manual": "手动输入"}.get(self.source, self.source)


def normalize_proxy_url(url: str) -> str:
    """校验并规范化代理地址；非法返回空串。不修改用户输入的大小写。"""
    text = str(url or "").strip()
    if not text:
        return ""
    parsed = proxy_parts(text)
    if not parsed:
        return ""
    scheme = (parsed[0] or "").lower()
    if scheme not in PROXY_SCHEMES or not parsed[3]:
        return ""
    return text


def _valid_host_port(text: str) -> str:
    """把 "127.0.0.1:10815" / "host:port" 转成可用的 http:// 地址；非法返回空串。"""
    text = str(text or "").strip()
    if not text or ":" not in text:
        return ""
    host, port = text.rsplit(":", 1)
    try:
        number = int(port)
    except ValueError:
        return ""
    if not host or not (0 < number < 65536):
        return ""
    return "http://%s:%d" % (host, number)


def read_windows_system_proxy() -> Tuple[str, str]:
    """读取 Windows 系统代理（只读，不修改）。返回 (url, 说明)。"""
    if os.name != "nt":
        return "", ""
    try:
        import winreg

        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                             r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        try:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            server, _ = winreg.QueryValueEx(key, "ProxyServer")
        finally:
            winreg.CloseKey(key)
    except (OSError, ImportError, ValueError):
        return "", ""
    if not int(enabled or 0):
        return "", "系统代理未启用（可能是直连或 TUN 模式，无需显式 HTTP 代理）"
    raw = str(server or "").strip()
    if not raw:
        return "", "系统代理已启用但未填写服务器"
    if "=" in raw:   # http=host:port;https=host:port
        parts = dict(item.split("=", 1) for item in raw.split(";") if "=" in item)
        raw = parts.get("https") or parts.get("http") or ""
    url = _valid_host_port(raw)
    return (url, "来自 Windows 设置 → 网络和 Internet → 代理") if url else ("", "系统代理服务器格式无法识别：%s" % raw)


def detect_proxy_candidates(*, configured: str = "", scan: bool = False,
                            cancel_event: Optional[threading.Event] = None,
                            scan_timeout: float = 0.3) -> List[ProxyCandidate]:
    """收集候选代理：已保存设置 → 环境变量 → Windows 系统代理 →（可选）本机端口扫描。"""
    found: List[ProxyCandidate] = []
    seen = set()

    def add(url: str, source: str, detail: str) -> None:
        url = normalize_proxy_url(url)
        if not url:
            return
        key = url.lower()
        if key in seen:
            return
        seen.add(key)
        found.append(ProxyCandidate(url=url, source=source, detail=detail))

    add(configured, "settings", "已保存的代理设置")
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = os.environ.get(name)
        if value:
            add(value, "env", "环境变量 %s" % name)
    system_url, system_detail = read_windows_system_proxy()
    if system_url:
        add(system_url, "system", system_detail)
    if scan:
        for candidate in scan_local_ports(cancel_event=cancel_event, timeout=scan_timeout):
            add(candidate.url, "scan", candidate.detail)
    if not found:
        log.info("未发现显式代理：按直连处理（若使用 TUN 模式这是正常状态）")
    return found


def _probe_proxy_protocol(sock: socket.socket) -> str:
    """判断本地端口更像 SOCKS5 还是 HTTP 代理；两者都不是返回空串。只发本机回环请求。"""
    try:
        sock.settimeout(0.4)
        try:
            sock.sendall(b"\x05\x01\x00")
            if sock.recv(2)[:1] == b"\x05":
                return "socks5"
        except OSError:
            pass
        try:
            sock.sendall(b"GET http://127.0.0.1:1/ HTTP/1.0\r\nHost: 127.0.0.1\r\n\r\n")
            head = sock.recv(8)
            if head[:5].upper() == b"HTTP/":
                return "http"
        except OSError:
            pass
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return ""


def scan_local_ports(ports=None, *, host: str = "127.0.0.1", timeout: float = 0.3,
                     cancel_event: Optional[threading.Event] = None) -> List[ProxyCandidate]:
    """受限、可取消的本机回环端口扫描；只连接 127.0.0.1，不发送外部请求。"""
    ports = tuple(ports or COMMON_LOCAL_PROXY_PORTS)[:MAX_SCAN_PORTS]
    results: List[ProxyCandidate] = []
    for port in ports:
        if cancel_event is not None and cancel_event.is_set():
            break
        if port in (80, 443):
            continue
        started = time.monotonic()
        try:
            with socket.create_connection((host, int(port)), timeout=max(0.1, timeout)):
                pass
        except OSError:
            continue
        latency = int((time.monotonic() - started) * 1000)
        kind = ""
        try:
            with socket.create_connection((host, int(port)), timeout=max(0.1, timeout)) as sock:
                kind = _probe_proxy_protocol(sock)
        except OSError:
            pass
        scheme = "socks5h" if kind == "socks5" else "http"
        note = ("识别为 %s 代理" % ("SOCKS5" if kind == "socks5" else "HTTP")) if kind else "端口开放，协议未识别"
        results.append(ProxyCandidate(url="%s://%s:%d" % (scheme, host, int(port)), source="scan",
                                      detail="%s（%d ms）；需要用户确认后再使用" % (note, latency)))
    if results:
        log.info("本机端口探测发现 %d 个候选代理端口（均需用户确认）", len(results))
    return results


@dataclass
class ProxyTestReport:
    """代理测试结果：四层状态 + 是否整体可用。"""

    proxy: str = ""
    using_proxy: bool = False
    layers: List[LayerResult] = field(default_factory=list)
    domain: str = ""
    checked_at: float = 0.0

    # 界面顺序固定：本地代理 / TLS 验证 / 网站连接 / 搜索 API
    LINE_LABELS = ("本地代理", "TLS 验证", "网站连接", "搜索 API")

    @property
    def ok(self) -> bool:
        search = self.layers[-1] if self.layers else None
        return bool(search is not None and search.ok)

    def line(self, index: int) -> LayerResult:
        return self.layers[index] if index < len(self.layers) else LayerResult()

    def lines(self) -> List[Tuple[str, LayerResult]]:
        return list(zip(self.LINE_LABELS, self.layers))

    @staticmethod
    def state_text(layer: LayerResult) -> str:
        """每层的结果文字：挑战页单独显示为“需验证”，算通过但与“正常”区分。"""
        if layer.ok:
            return "需验证" if layer.status == "challenge" else "正常"
        return "异常" if layer.status else "未检测"

    def summary_text(self) -> str:
        return "；".join("%s：%s" % (name, self.state_text(layer)) for name, layer in self.lines())

    def detail_text(self) -> str:
        rows = []
        for name, layer in self.lines():
            rows.append("%s：%s%s" % (name, self.state_text(layer),
                                      ("（%s）" % layer.detail) if layer.detail else ""))
        return "\n".join(rows)


def test_proxy(proxy: str = "", *, domain: str = "", timeout: float = 8.0,
               session=None, tcp_probe_fn: Optional[Callable[..., Tuple[bool, str, int, str]]] = None,
               cancel_event: Optional[threading.Event] = None) -> ProxyTestReport:
    """对指定代理（或直连）做四层测试：本地代理 → TLS → 网站 → 搜索 API。"""
    from . import config

    proxy = normalize_proxy_url(proxy)
    target = (domain or config.env_domain() or config.DEFAULT_DOMAIN).strip()
    report = ProxyTestReport(proxy=proxy, using_proxy=bool(proxy), domain=target, checked_at=time.time())
    probe = probe_layers(target, proxy=proxy, timeout=timeout, session=session,
                         tcp_probe_fn=tcp_probe_fn, cancel_event=cancel_event)
    layers = list(probe.layers)
    # L1 的显示名按是否配置代理区分：TUN/直连时不该显示“本地代理异常”。
    if layers and not proxy:
        layers[0].name = "网络连接（未使用显式代理）"
        layers[0].detail = layers[0].detail or "未配置显式代理：按直连或 TUN 处理"
    search = LayerResult(layer="L4", name="搜索 API", ok=probe.search.ok,
                         status=probe.search.kind, detail=probe.search.detail,
                         latency_ms=probe.search.latency_ms, http_status=probe.search.status)
    # 搜索接口被 JS 挑战拦下（或首页已是挑战页、接口因缺少挑战凭据返回 400/403/503）：
    # 代理本身是通的，真实客户端会自动求解后重试，因此不算失败。
    if not search.ok and (search.status == "challenge" or (
            probe.challenged and search.status == "http_error" and search.http_status in (400, 403, 503))):
        from .domains import CHALLENGE_NOTE
        search.ok, search.status, search.detail = True, "challenge", CHALLENGE_NOTE
    report.layers = layers[:3] + [search]
    return report
