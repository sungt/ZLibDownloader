# -*- coding: utf-8 -*-
"""域名健康状态与熔断器：按“能力”分别记录，持久化到 config/domain_health.json。

设计要点（对应网络可靠性升级需求）：
- 一个域名分别记录 search / authentication / profile / download_link / download_transfer，
  某个接口异常不会把整个域名判死；
- 每种能力各自一个熔断器（CLOSED / OPEN / HALF_OPEN），连续失败后短暂停用，
  冷却后只允许有限次探测（半开），成功才恢复；
- 熔断状态持久化（含 open_until 的绝对时间），程序重启后不会立即形成重试风暴；
- 只保存域名与状态，绝不保存 Cookie、账号令牌等凭据；
- 探测记录带缓存有效期，健康结果可强制重新验证。

本模块不发起网络请求，也不 import tkinter：纯状态机，便于单测与故障注入。
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, Iterable, List, Optional

from .storage import atomic_write_json, read_json

# 能力标识（持久化用，不随界面文字变化）
SEARCH = "search"
AUTHENTICATION = "authentication"
PROFILE = "profile"
DOWNLOAD_LINK = "download_link"
DOWNLOAD_TRANSFER = "download_transfer"

CAPABILITIES = (SEARCH, AUTHENTICATION, PROFILE, DOWNLOAD_LINK, DOWNLOAD_TRANSFER)

CAPABILITY_LABELS = {
    SEARCH: "搜索 API",
    AUTHENTICATION: "登录/会话",
    PROFILE: "账户信息",
    DOWNLOAD_LINK: "下载链接解析",
    DOWNLOAD_TRANSFER: "文件传输",
}

# 能力健康状态
HEALTHY = "healthy"
DEGRADED = "degraded"
UNHEALTHY = "unhealthy"
UNKNOWN = "unknown"

_HEALTH_LABELS = {
    HEALTHY: "正常",
    DEGRADED: "受限",
    UNHEALTHY: "异常",
    UNKNOWN: "未检测",
}


class CircuitState(str, Enum):
    CLOSED = "closed"       # 正常，允许请求
    OPEN = "open"           # 熔断，暂停访问
    HALF_OPEN = "half_open"  # 冷却结束，只允许有限探测


@dataclass
class BreakerPolicy:
    """熔断参数（有合理默认值，可通过设置覆盖）。"""

    failure_threshold: int = 3          # 连续失败多少次后熔断
    open_seconds: float = 60.0          # 首次熔断冷却时间（秒）
    max_open_seconds: float = 900.0     # 反复熔断时的冷却上限（指数增长）
    half_open_probes: int = 1           # 半开状态允许的并发探测数

    def normalized(self) -> "BreakerPolicy":
        return BreakerPolicy(
            failure_threshold=max(1, int(self.failure_threshold)),
            open_seconds=max(1.0, float(self.open_seconds)),
            max_open_seconds=max(self.open_seconds, float(self.max_open_seconds)),
            half_open_probes=max(1, int(self.half_open_probes)),
        )


class CircuitBreaker:
    """单个（域名, 能力）的熔断状态机。线程安全由调用方的锁保证。"""

    def __init__(self, policy: Optional[BreakerPolicy] = None, *, state: str = CircuitState.CLOSED.value,
                 failures: int = 0, opened_at: float = 0.0, open_until: float = 0.0,
                 open_count: int = 0, half_open_in_flight: int = 0) -> None:
        self.policy = (policy or BreakerPolicy()).normalized()
        self.state = CircuitState(state) if state in {s.value for s in CircuitState} else CircuitState.CLOSED
        self.failures = max(0, int(failures))
        self.opened_at = float(opened_at or 0.0)
        self.open_until = float(open_until or 0.0)
        self.open_count = max(0, int(open_count))
        self.half_open_in_flight = max(0, int(half_open_in_flight))

    # —— 决策 ——

    def allow(self, now: Optional[float] = None) -> bool:
        """是否可以发起请求。OPEN 到期后自动转 HALF_OPEN 并放行有限探测。"""
        now = time.time() if now is None else now
        if self.state == CircuitState.OPEN:
            if now < self.open_until:
                return False
            self.state = CircuitState.HALF_OPEN
            self.half_open_in_flight = 0
        if self.state == CircuitState.HALF_OPEN:
            if self.half_open_in_flight >= self.policy.half_open_probes:
                return False
            self.half_open_in_flight += 1
            return True
        return True

    def wait_seconds(self, now: Optional[float] = None) -> float:
        """还要等多少秒才允许探测（CLOSED 为 0）。"""
        if self.state != CircuitState.OPEN:
            return 0.0
        now = time.time() if now is None else now
        return max(0.0, self.open_until - now)

    def peek(self, now: Optional[float] = None) -> bool:
        """只读判断“现在是否允许访问”，不消耗半开探测名额。

        用于选域名/预检查；真正发起请求前应调用 allow() 占位，
        避免多个线程同时把半开名额用光。
        """
        now = time.time() if now is None else now
        if self.state == CircuitState.OPEN:
            return now >= self.open_until
        if self.state == CircuitState.HALF_OPEN:
            return self.half_open_in_flight < self.policy.half_open_probes
        return True

    # —— 结果 ——

    def record_success(self, now: Optional[float] = None) -> None:
        self.state = CircuitState.CLOSED
        self.failures = 0
        self.opened_at = 0.0
        self.open_until = 0.0
        self.open_count = 0
        self.half_open_in_flight = 0

    def record_failure(self, now: Optional[float] = None) -> None:
        now = time.time() if now is None else now
        self.failures += 1
        if self.state == CircuitState.HALF_OPEN:
            # 半开探测失败：立刻回到 OPEN，并按次数指数延长冷却。
            self._open(now)
            return
        if self.failures >= self.policy.failure_threshold:
            self._open(now)

    def _open(self, now: float) -> None:
        self.state = CircuitState.OPEN
        self.opened_at = now
        self.open_count += 1
        delay = min(self.policy.max_open_seconds,
                    self.policy.open_seconds * (2 ** max(0, self.open_count - 1)))
        self.open_until = now + delay
        self.half_open_in_flight = 0

    def snapshot(self) -> Dict[str, Any]:
        return {"state": self.state.value, "failures": self.failures, "opened_at": self.opened_at,
                "open_until": self.open_until, "open_count": self.open_count}

    @property
    def label(self) -> str:
        if self.state == CircuitState.OPEN:
            return "熔断中"
        if self.state == CircuitState.HALF_OPEN:
            return "恢复探测"
        return "正常"


@dataclass
class CapabilityHealth:
    """单个能力的健康记录。"""

    status: str = UNKNOWN
    checked_at: float = 0.0
    latency_ms: int = 0
    detail: str = ""
    consecutive_failures: int = 0
    last_success_at: float = 0.0
    last_error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @property
    def label(self) -> str:
        return _HEALTH_LABELS.get(self.status, self.status)


@dataclass
class DomainHealth:
    """一个域名的整体健康记录。"""

    domain: str = ""
    source: str = "builtin"          # builtin / env / user / dynamic / account
    trusted: bool = False            # 动态发现的域名默认为 False，验证后才为 True
    added_at: float = 0.0
    verified_at: float = 0.0
    last_success_at: float = 0.0
    last_failure_at: float = 0.0
    last_failure: str = ""
    latency_ms: int = 0
    avg_latency_ms: float = 0.0
    tls_error: str = ""              # 最近一次 TLS 错误类型（见 errors.classify_tls_error）
    tls_error_at: float = 0.0
    capabilities: Dict[str, CapabilityHealth] = field(default_factory=dict)
    breakers: Dict[str, CircuitBreaker] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for capability in CAPABILITIES:
            self.capabilities.setdefault(capability, CapabilityHealth())
            self.breakers.setdefault(capability, CircuitBreaker())
        if not self.added_at:
            self.added_at = time.time()

    # —— 记录 ——

    def capability(self, capability: str) -> CapabilityHealth:
        return self.capabilities.setdefault(capability, CapabilityHealth())

    def breaker(self, capability: str) -> CircuitBreaker:
        return self.breakers.setdefault(capability, CircuitBreaker())

    def record_success(self, capability: str = "", *, latency_ms: int = 0) -> None:
        now = time.time()
        self.last_success_at = now
        if latency_ms > 0:
            self.latency_ms = int(latency_ms)
            self.avg_latency_ms = (self.avg_latency_ms * 0.7 + latency_ms * 0.3
                                   if self.avg_latency_ms else float(latency_ms))
        targets = [capability] if capability else list(CAPABILITIES)
        for name in targets:
            health = self.capability(name)
            health.status = HEALTHY
            health.checked_at = now
            health.latency_ms = int(latency_ms)
            health.detail = ""
            health.last_error = ""
            health.consecutive_failures = 0
            health.last_success_at = now
            self.breaker(name).record_success(now)

    def record_failure(self, capability: str = "", *, error: str = "", status: str = UNHEALTHY,
                       domain_wide: bool = False, tls_kind: str = "") -> None:
        now = time.time()
        self.last_failure_at = now
        self.last_failure = str(error or "")[:300]
        if tls_kind:
            self.tls_error = tls_kind
            self.tls_error_at = now
        targets = list(CAPABILITIES) if (domain_wide or not capability) else [capability]
        for name in targets:
            health = self.capability(name)
            health.status = status
            health.checked_at = now
            health.detail = str(error or "")[:300]
            health.last_error = str(error or "")[:300]
            health.consecutive_failures += 1
            self.breaker(name).record_failure(now)

    # —— 判断 ——

    def is_usable(self, capability: str, *, now: Optional[float] = None) -> bool:
        """能力当前是否可尝试：未熔断且最近结果不是明确的硬失败。"""
        breaker = self.breaker(capability)
        if not breaker.allow(now):
            return False
        health = self.capability(capability)
        return health.status != UNHEALTHY

    def status_label(self) -> str:
        states = [c.status for c in self.capabilities.values()]
        if HEALTHY in states:
            return "可用"
        if DEGRADED in states:
            return "受限"
        if UNHEALTHY in states:
            return "异常"
        return "未检测"

    def health_score(self) -> int:
        """0–100 的粗略健康分：成功越近、延迟越低、失败越少分越高。"""
        score = 60
        if self.capability(SEARCH).status == HEALTHY:
            score += 25
        elif self.capability(SEARCH).status == DEGRADED:
            score += 10
        if self.last_success_at:
            age = time.time() - self.last_success_at
            score += 15 if age < 600 else (7 if age < 3600 else 0)
        score -= min(20, sum(c.consecutive_failures for c in self.capabilities.values()) * 2)
        if self.tls_error:
            score -= 25
        if self.avg_latency_ms:
            score -= min(15, int(self.avg_latency_ms / 200))
        return max(0, min(100, score))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "domain": self.domain, "source": self.source, "trusted": self.trusted,
            "added_at": self.added_at, "verified_at": self.verified_at,
            "last_success_at": self.last_success_at, "last_failure_at": self.last_failure_at,
            "last_failure": self.last_failure, "latency_ms": self.latency_ms,
            "avg_latency_ms": round(self.avg_latency_ms, 1),
            "tls_error": self.tls_error, "tls_error_at": self.tls_error_at,
            "capabilities": {name: health.to_dict() for name, health in self.capabilities.items()},
            "breakers": {name: breaker.snapshot() for name, breaker in self.breakers.items()},
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "DomainHealth":
        health = cls(domain=str(raw.get("domain") or ""), source=str(raw.get("source") or "builtin"),
                     trusted=bool(raw.get("trusted")), added_at=float(raw.get("added_at") or 0.0),
                     verified_at=float(raw.get("verified_at") or 0.0),
                     last_success_at=float(raw.get("last_success_at") or 0.0),
                     last_failure_at=float(raw.get("last_failure_at") or 0.0),
                     last_failure=str(raw.get("last_failure") or ""),
                     latency_ms=int(raw.get("latency_ms") or 0),
                     avg_latency_ms=float(raw.get("avg_latency_ms") or 0.0),
                     tls_error=str(raw.get("tls_error") or ""),
                     tls_error_at=float(raw.get("tls_error_at") or 0.0))
        for name, payload in (raw.get("capabilities") or {}).items():
            if name not in CAPABILITIES or not isinstance(payload, dict):
                continue
            health.capabilities[name] = CapabilityHealth(
                status=str(payload.get("status") or UNKNOWN),
                checked_at=float(payload.get("checked_at") or 0.0),
                latency_ms=int(payload.get("latency_ms") or 0),
                detail=str(payload.get("detail") or ""),
                consecutive_failures=int(payload.get("consecutive_failures") or 0),
                last_success_at=float(payload.get("last_success_at") or 0.0),
                last_error=str(payload.get("last_error") or ""),
            )
        for name, payload in (raw.get("breakers") or {}).items():
            if name not in CAPABILITIES or not isinstance(payload, dict):
                continue
            health.breakers[name] = CircuitBreaker(
                state=str(payload.get("state") or CircuitState.CLOSED.value),
                failures=int(payload.get("failures") or 0),
                opened_at=float(payload.get("opened_at") or 0.0),
                open_until=float(payload.get("open_until") or 0.0),
                open_count=int(payload.get("open_count") or 0),
            )
        return health


@dataclass
class SwitchRecord:
    """一次域名切换（诊断与回滚依据）。"""

    at: float = 0.0
    from_domain: str = ""
    to_domain: str = ""
    reason: str = ""
    verified: bool = False
    account_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "SwitchRecord":
        return cls(at=float(raw.get("at") or 0.0), from_domain=str(raw.get("from_domain") or ""),
                   to_domain=str(raw.get("to_domain") or ""), reason=str(raw.get("reason") or ""),
                   verified=bool(raw.get("verified")), account_id=str(raw.get("account_id") or ""))

    @property
    def text(self) -> str:
        import time as _time
        stamp = _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(self.at)) if self.at else "-"
        return "%s：%s → %s（%s）" % (stamp, self.from_domain or "自动", self.to_domain,
                                     "已验证" if self.verified else "未验证，仅供排查")


class HealthStore:
    """domain_health.json 的读写：原子写、损坏不致命、只存域名与状态。"""

    VERSION = 1
    MAX_SWITCHES = 50

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()

    def load(self) -> Dict[str, Any]:
        raw = read_json(self.path, {})
        if not isinstance(raw, dict):
            return {}
        if int(raw.get("version") or 0) > self.VERSION:
            return {}   # 未来版本：不猜测，重新开始探测
        return raw

    def save(self, *, candidates: Iterable[DomainHealth], switches: Iterable[SwitchRecord]) -> None:
        payload = {
            "version": self.VERSION,
            "saved_at": time.time(),
            "candidates": [h.to_dict() for h in candidates],
            "switches": [s.to_dict() for s in list(switches)[-self.MAX_SWITCHES:]],
        }
        with self._lock:
            try:
                os.makedirs(os.path.dirname(os.path.abspath(self.path)), exist_ok=True)
                atomic_write_json(self.path, payload)
            except OSError:
                # 健康状态只是诊断信息，写失败不能影响搜索与下载。
                pass

    @staticmethod
    def load_records(raw: Dict[str, Any]):
        """返回 (healths, switches)。"""
        healths: List[DomainHealth] = []
        for item in raw.get("candidates") or []:
            if isinstance(item, dict) and item.get("domain"):
                healths.append(DomainHealth.from_dict(item))
        switches = [SwitchRecord.from_dict(item) for item in (raw.get("switches") or [])
                    if isinstance(item, dict)]
        return healths, switches
