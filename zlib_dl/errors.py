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


# TLS 错误的细分：决定中文提示与“是否隔离该域名”。
TLS_EXPIRED = "expired"
TLS_HOSTNAME = "hostname_mismatch"
TLS_SELF_SIGNED = "self_signed"
TLS_UNKNOWN_CA = "unknown_ca"
TLS_CLOCK = "clock_skew"
TLS_HANDSHAKE = "handshake"
TLS_OTHER = "other"

_TLS_LABELS = {
    TLS_EXPIRED: "证书已过期",
    TLS_HOSTNAME: "证书与域名不匹配",
    TLS_SELF_SIGNED: "自签名证书",
    TLS_UNKNOWN_CA: "证书链不受信任",
    TLS_CLOCK: "系统时间异常导致证书校验失败",
    TLS_HANDSHAKE: "TLS 握手失败",
    TLS_OTHER: "TLS 校验失败",
}

# 中文修复建议（只提示，不代替用户做信任决策）。
_TLS_HINTS = {
    TLS_EXPIRED: "证书过期通常由网站侧更换证书解决；请等待官网更新或改用其他可信域名，不要关闭 HTTPS 校验。",
    TLS_HOSTNAME: "请确认所选域名与官方地址完全一致，不要接受证书不匹配的地址。",
    TLS_SELF_SIGNED: "自签名证书可能来自代理或中间设备，本程序不会绕过校验；请检查代理设置。",
    TLS_UNKNOWN_CA: "若本机安装了企业或代理根证书，请在系统中正确安装；本程序不会忽略证书链错误。",
    TLS_CLOCK: "请在 Windows 设置中校准系统时间后重试。",
    TLS_HANDSHAKE: "可能是代理不支持 TLS 隧道；请检查代理端口与协议类型。",
    TLS_OTHER: "请检查系统时间、代理与证书环境后重试。",
}


def classify_tls_error(text: str) -> str:
    """按错误原文判断 TLS 故障类型；只用于诊断提示，绝不用于关闭证书校验。"""
    lowered = str(text or "").lower()
    if "has expired" in lowered or "certificate expired" in lowered or "expired certificate" in lowered:
        return TLS_EXPIRED
    if "hostname mismatch" in lowered or "doesn't match" in lowered or "does not match" in lowered:
        return TLS_HOSTNAME
    if "self signed" in lowered or "self-signed" in lowered:
        return TLS_SELF_SIGNED
    if "unable to get local issuer" in lowered or "unknown ca" in lowered or "unable to get issuer" in lowered:
        return TLS_UNKNOWN_CA
    if "not yet valid" in lowered or "not valid yet" in lowered or "certificate is not valid" in lowered:
        return TLS_CLOCK
    if "handshake" in lowered or "tlsv1" in lowered or "ssl3" in lowered or "wrong version number" in lowered:
        return TLS_HANDSHAKE
    return TLS_OTHER


class TLSError(NetworkError):
    """TLS 证书/握手错误：不重试、不关闭校验，按域名问题隔离并诊断。

    常见来源：证书过期（本次真实故障）、域名不匹配、企业/代理中间人证书、
    本机系统时间异常。默认 retryable=False：同一连接上原地重试通常没有意义，
    应由上层换可信域名或提示用户修时钟/代理。
    """

    def __init__(self, message: str, *, kind: str = TLS_OTHER, host: str = "", retryable: bool = False) -> None:
        super().__init__(message, retryable=retryable)
        self.kind = kind
        self.host = host

    @property
    def label(self) -> str:
        return _TLS_LABELS.get(self.kind, _TLS_LABELS[TLS_OTHER])

    @classmethod
    def from_requests(cls, exc: BaseException) -> "TLSError":
        text = str(exc).strip().replace("\n", " ")
        host = ""
        # requests/urllib3 的原文里通常带 host='xxx'；仅用于提示，不做信任决策。
        import re
        match = re.search(r"host=['\"]([^'\"]+)", text)
        if match:
            host = match.group(1)
        return cls("TLS 错误：%s" % text, kind=classify_tls_error(text), host=host)


class ProxyConnectionError(NetworkError):
    """本地代理不可用（端口没开、v2rayN 未启动、代理认证失败）。

    与源站网络故障区分开：代理问题是本机环境问题，不切换账户、不误判域名失效。
    """

    def __init__(self, message: str, *, kind: str = "unreachable", retryable: bool = True) -> None:
        super().__init__(message, retryable=retryable)
        self.kind = kind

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
    def __init__(self, status_code: int, url: str = "", *, retry_after: float = 0.0) -> None:
        message = describe_status(status_code)
        super().__init__(message)
        self.status_code = status_code
        self.url = url
        # 服务端 Retry-After（秒）；429/503 时优先遵守，0 表示未提供。
        self.retry_after = max(0.0, float(retry_after or 0.0))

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


class MissingLinkError(DownloadError):
    """接口未返回下载链接：多为该账户/节点一时拿不到，换账户或稍后再取一次通常就好。"""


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
    """返回以下之一：network / auth / quota / domain / parse / cancelled / other。

    TLSError 归入 domain：证书过期/域名不匹配的正确处置是隔离该域名并另选可信域名，
    而不是在同一域名上无限重试，也不是关闭证书校验。
    """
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
    if isinstance(exc, (TLSError, BotProtectionError, ChallengeError, DomainError, NoWorkingDomainError)):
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
    return isinstance(exc, (TLSError, BotProtectionError, ChallengeError, DomainError, NoWorkingDomainError))


def is_network_error(exc: BaseException) -> bool:
    if isinstance(exc, NetworkError):
        return True
    if isinstance(exc, HTTPStatusError):
        return exc.retryable
    return False


def friendly_message(exc: BaseException) -> str:
    """给界面/日志用的中文说明（不吞掉服务端原文）。"""
    if isinstance(exc, TLSError):
        return ("当前 API 域名 HTTPS 证书验证失败（%s），已暂停对该域名的连接，"
                "并检查其他可信地址。%s" % (exc.label, _TLS_HINTS.get(exc.kind, "")))
    if isinstance(exc, ProxyConnectionError):
        return ("无法连接到本地代理，请检查 v2rayN 是否正在运行及端口是否正确。"
                "%s" % ("（%s）" % exc if str(exc) else ""))
    if isinstance(exc, NetworkError):
        return "网络异常：%s" % exc
    if isinstance(exc, HTTPStatusError):
        if exc.retryable:
            suffix = ""
            if exc.retry_after:
                suffix = "（服务端要求 %d 秒后重试，已遵守）" % int(round(exc.retry_after))
            return "%s：网站端临时故障，与账户和本机网络无关，稍后自动重试%s" % (
                describe_status(exc.status_code), suffix)
        if exc.status_code == 400:
            return "服务端返回 HTTP 400：请求参数或接口协议可能已变化，不切换域名、不重复提交"
        if exc.status_code == 403:
            # 403 多数是网站按出口 IP 拒绝（换了代理节点、节点被拦），不一定是账户的问题
            return ("服务端返回 %s：网站拒绝访问。多个账户同时出现多半是代理节点 IP 被拦，换个节点即可；"
                    "只有这一个账户出现才需要检查账户" % describe_status(exc.status_code))
        if exc.status_code == 401:
            return "服务端返回 %s：凭据被拒，请重新登录该账户" % describe_status(exc.status_code)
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
    if isinstance(exc, MissingLinkError):
        return "服务端暂未返回下载链接，已换账户/稍后重新获取"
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
