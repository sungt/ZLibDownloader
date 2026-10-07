# -*- coding: utf-8 -*-
"""错误分类：移植参考项目 errors.go，并补充下载/磁盘/取消。

分类的目的是让上层能正确决策：
- NetworkError / HTTP 5xx / Cloudflare 52x  → 网络重试，不切换账号
- AuthError / SessionExpired / QuotaExceeded → 账户问题，切换账号
- BotProtection / Challenge / DomainError → 域名问题，换域名
- ParseError / 参数错误 → 不重试、不切换，直接失败
"""

from __future__ import annotations


class ZlibError(Exception):
    """所有内核错误的基类。"""


# —— 网络与 HTTP ——

class NetworkError(ZlibError):
    """连接失败、超时、DNS/TLS 错误、读取中断。"""

    def __init__(self, message: str, *, retryable: bool = True) -> None:
        super().__init__(message)
        self.retryable = retryable


_STATUS_TEXT = {
    408: "请求超时",
    429: "请求过于频繁，被服务器限流",
    500: "服务器内部错误",
    502: "网关错误，下载服务器暂时不可用",
    503: "服务器繁忙或维护中",
    504: "网关超时，下载服务器响应太慢",
    520: "下载服务器返回了异常响应",
    521: "下载服务器已离线",
    522: "下载服务器连接超时",
    523: "下载服务器暂时无法访问",
    524: "下载服务器处理超时",
    525: "下载服务器安全连接失败",
    526: "下载服务器证书无效",
    527: "下载服务器连接中断",
    530: "下载服务器暂时无法访问",
}


def describe_status(status_code: int) -> str:
    """HTTP 状态码的中文说明；未知状态码只给数字。"""
    text = _STATUS_TEXT.get(status_code)
    if not text:
        return "HTTP %d" % status_code
    source = "Cloudflare" if 520 <= status_code <= 530 else "HTTP"
    return "%s（%s %d）" % (text, source, status_code)


class HTTPStatusError(ZlibError):
    def __init__(self, status_code: int, url: str = "") -> None:
        message = describe_status(status_code)
        super().__init__(message)
        self.status_code = status_code
        self.url = url

    @property
    def retryable(self) -> bool:
        from .config import RETRYABLE_STATUS

        return self.status_code in RETRYABLE_STATUS


class RedirectLoopError(ZlibError):
    pass


class BotProtectionError(ZlibError):
    """被 DiamWall 拦截（513/517 或 diamwall 标题页）。"""

    def __init__(self, status_code: int, url: str = "") -> None:
        super().__init__("被反爬拦截（DiamWall HTTP %d）%s" % (status_code, url))
        self.status_code = status_code
        self.url = url


class ChallengeError(ZlibError):
    """无法在预算内清除 JS 挑战页。"""


# —— 账户与鉴权 ——

class AuthError(ZlibError):
    """登录失败 / 凭据无效。"""


class SessionExpiredError(ZlibError):
    """会话失效：服务端返回 Please login 或登录页。"""


class QuotaExceededError(ZlibError):
    """当日下载额度用完。"""

    def __init__(self, message: str = "今日下载额度已用完") -> None:
        super().__init__(message)


class NotLoggedInError(AuthError):
    def __init__(self, message: str = "未登录") -> None:
        super().__init__(message)


# —— 域名 ——

class DomainError(ZlibError):
    pass


class NoWorkingDomainError(DomainError):
    def __init__(self, message: str = "没有可用域名") -> None:
        super().__init__(message)


# —— 数据与下载 ——

class ParseError(ZlibError):
    """响应格式不符合预期：非 JSON、字段缺失、页面结构变化。"""

    def __init__(self, message: str, *, status_code: int = 0, content_type: str = "", snippet: str = "") -> None:
        super().__init__(message)
        self.status_code = status_code
        self.content_type = content_type
        self.snippet = snippet


class DownloadError(ZlibError):
    pass


class DownloadContentError(DownloadError):
    """内容与声明格式不符；不进行网络重试，也不切换账户。"""


class DownloadIncompleteError(DownloadError):
    """字节数/大小校验不通过；.part 保留可续传。"""


class DownloadCancelledError(DownloadError):
    pass


class DiskSpaceError(DownloadError):
    pass


class EAPIError(ZlibError):
    """服务端返回 {"success":0,"error":"..."}；error 原文必须保留。"""

    def __init__(self, message: str, *, status_code: int = 200, payload: dict | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload or {}


# —— 分类工具 ——

_QUOTA_KEYWORDS = ("limit", "quota", "额度")
_AUTH_KEYWORDS = ("please login", "not logged in", "session", "unauthorized", "authorization failed")
_QUOTA_BLOCK_KEYWORDS = ("reached", "exceeded", "exhausted", "已用完", "已达上限")


def classify(exc: BaseException) -> str:
    """返回以下之一：network / auth / quota / domain / parse / cancelled / other。"""
    if isinstance(exc, DownloadCancelledError):
        return "cancelled"
    if isinstance(exc, DownloadIncompleteError):
        return "incomplete"
    if isinstance(exc, (DiskSpaceError, OSError)):
        return "local"
    if isinstance(exc, QuotaExceededError):
        return "quota"
    if isinstance(exc, (SessionExpiredError, NotLoggedInError)):
        return "auth"
    if isinstance(exc, AuthError):
        return "auth"
    if isinstance(exc, (BotProtectionError, ChallengeError, DomainError, NoWorkingDomainError)):
        return "domain"
    if isinstance(exc, NetworkError):
        return "network"
    if isinstance(exc, HTTPStatusError):
        return "network" if exc.retryable else "other"
    if isinstance(exc, ParseError):
        return "parse"
    if isinstance(exc, EAPIError):
        return "auth" if is_auth_error(exc) else ("quota" if is_quota_error(exc) else "other")
    return "other"


def is_quota_error(exc: BaseException) -> bool:
    if isinstance(exc, QuotaExceededError):
        return True
    if isinstance(exc, EAPIError):
        text = str(exc).lower()
        return any(k in text for k in _QUOTA_KEYWORDS) and any(k in text for k in _QUOTA_BLOCK_KEYWORDS)
    return False


def is_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, (SessionExpiredError, NotLoggedInError)):
        return True
    if isinstance(exc, EAPIError):
        text = str(exc).lower()
        return any(k in text for k in _AUTH_KEYWORDS)
    return False


def is_domain_error(exc: BaseException) -> bool:
    return isinstance(exc, (BotProtectionError, ChallengeError, DomainError, NoWorkingDomainError))


def is_network_error(exc: BaseException) -> bool:
    if isinstance(exc, NetworkError):
        return True
    if isinstance(exc, HTTPStatusError):
        return exc.retryable
    return False


def friendly_message(exc: BaseException) -> str:
    """给界面/日志用的中文说明（不吞掉服务端原文）。"""
    if isinstance(exc, NetworkError):
        return "网络异常：%s" % exc
    if isinstance(exc, HTTPStatusError):
        if exc.retryable:
            return "%s：网站端临时故障，与账户和本机网络无关，稍后自动重试" % describe_status(exc.status_code)
        return "服务端返回 %s" % describe_status(exc.status_code)
    if isinstance(exc, BotProtectionError):
        return "域名被反爬拦截（HTTP %d），请切换域名" % exc.status_code
    if isinstance(exc, ChallengeError):
        return "浏览器挑战未通过：%s" % exc
    if isinstance(exc, SessionExpiredError):
        return "会话已失效，请重新登录该账户"
    if isinstance(exc, NotLoggedInError):
        return "账户未登录"
    if isinstance(exc, QuotaExceededError):
        return "今日下载额度已用完"
    if isinstance(exc, AuthError):
        return "登录失败：%s" % exc
    if isinstance(exc, DiskSpaceError):
        return "磁盘空间不足：%s" % exc
    if isinstance(exc, DownloadIncompleteError):
        return "文件未完整下载：%s" % exc
    if isinstance(exc, OSError):
        return "本地读写失败，请检查磁盘空间和目录权限：%s" % exc
    if isinstance(exc, ParseError):
        return "响应解析失败（接口或页面可能已变化）：%s" % exc
    if isinstance(exc, EAPIError):
        return "服务端拒绝：%s" % exc
    if isinstance(exc, ZlibError):
        return str(exc)
    return "%s: %s" % (type(exc).__name__, exc)
