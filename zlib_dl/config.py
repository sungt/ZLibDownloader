# -*- coding: utf-8 -*-
"""全局常量：域名白名单、EAPI 路径、超时与重试、用户目录。

所有取值必须有依据：白名单与路径来自 heartleo/zlib 源码（domain_policy.go、
urls.go、eapi.go）；可用性结论来自真实响应实测（见 docs/ZLIB_ANALYSIS.md）。
"""

from __future__ import annotations

import os

APP_NAME = "ZLibraryDownloader"
APP_VERSION = "1.37.2"
BUILD_DATE = "2026-11-26"

# 参考项目 client.go 的固定 UA（EAPI 与网页请求共用的默认值）。
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 参考项目 domain_policy.go allowedDomainSuffixes（2026-09-04 实测维护）。
# 2026-10-06 本机实测：官方 /eapi/info/domains 还返回 z-library.sk（contentAvailable=true），
# 该域名同样属于官方镜像，加入白名单。
ALLOWED_DOMAIN_SUFFIXES = (
    "1lib.sk",
    "article.sk",
    "articles.sk",
    "z-lib.by",
    "z-lib.fm",
    "z-lib.gd",
    "z-lib.gl",
    "z-lib.sk",
    "z-library.ec",
    "z-library.sk",
    "zlib.bz",
    "zliba.ru",
)

# 2026-10-06 本机实测：zlib.bz 的 EAPI 全部可用（搜索免登录可用）。
DEFAULT_DOMAIN = "https://zlib.bz"

# doctor 的候选域名（白名单生成，顺序即探测顺序）。
DEFAULT_PROBE_DOMAINS = tuple("https://" + suffix for suffix in ALLOWED_DOMAIN_SUFFIXES)

# —— EAPI 端点（参考项目 eapi.go / eapi_book.go / eapi_profile.go / docs/eapi.md）——
EAPI_LOGIN_PATH = "/eapi/user/login"
EAPI_SEARCH_PATH = "/eapi/book/search"
EAPI_PROFILE_PATH = "/eapi/user/profile"
EAPI_RECENTLY_PATH = "/eapi/book/recently"
EAPI_DOWNLOADED_PATH = "/eapi/user/book/downloaded"
EAPI_DOMAINS_PATH = "/eapi/info/domains"
EAPI_BOOK_PATH_FORMAT = "/eapi/book/{id}/{hash}"
EAPI_FORMATS_PATH_FORMAT = "/eapi/book/{id}/{hash}/formats"
EAPI_FILE_PATH_FORMAT = "/eapi/book/{id}/{hash}/file"

# 登录表单回退（参考项目 client.go Login / buildLoginURL）。
RPC_LOGIN_PATH = "/rpc.php"

# 会话失效检测：Z-Library 在会话过期时用 HTTP 200 返回登录页。
LOGIN_PAGE_MARKER = 'id="loginForm"'

# —— 网页版备用通道（2026-11-25 起 EAPI 搜索被网站关闭后启用）——
# 实测：新后端把书目渲染成 <z-bookcard>，搜索入口是 /s/，下载入口是 /dl/{token}（302 跳 CDN）。
WEB_SEARCH_PATH = "/s/"
WEB_DOWNLOAD_PREFIX = "/dl/"
WEB_SEARCH_PAGE_SIZE = 50        # 网页版固定每页 50 条，不受 limit 参数影响
# 判定“EAPI 搜索被关闭”后，多久之内不再白试一次 EAPI 搜索（秒）。
EAPI_SEARCH_BLOCK_TTL = 1800

# —— 网络参数 ——
DEFAULT_TIMEOUT = 30.0            # API 请求总超时（秒）
DOWNLOAD_CONNECT_TIMEOUT = 10.0   # 下载连接超时
DOWNLOAD_READ_TIMEOUT = 60.0      # 下载单次读取超时（长下载按块续期，不是总时长）
MAX_REDIRECTS = 10                # 参考 client.go maxRedirects
DOWNLOAD_RETRIES = 3              # 参考 download.go DefaultDownloadRetries
API_RETRIES = 2                   # API 请求额外重试次数（仅网络错误/可重试状态码）
API_RETRY_JITTER = 0.35           # API 重试等待的随机抖动上限（秒），避免多任务同时重试
MAX_RETRY_AFTER = 120.0           # 遵守服务端 Retry-After 的上限；超过时按上限等待后重试
# 服务器临时故障：网关错误，以及 Cloudflare 520–527/530（源站无响应、连接超时等，过一会儿通常恢复）。
# 429/408 为限流和请求超时。这些错误换个时间再试即可，不切换账户、不判失败。
CLOUDFLARE_STATUS = frozenset({520, 521, 522, 523, 524, 525, 526, 527, 530})
RETRYABLE_STATUS = frozenset({408, 429, 502, 503, 504}) | CLOUDFLARE_STATUS   # 500 多为接口错误，不重试
# 服务器临时故障的任务级重试间隔：30s、60s、120s…封顶 5 分钟（网络断开仍按原来的短间隔）
SERVER_RETRY_BASE = 30.0
SERVER_RETRY_MAX = 300.0

# —— JS 挑战（参考 challenge.go / client.go）——
MAX_CHALLENGE_ATTEMPTS = 10
CHALLENGE_RETRY_BASE = 1.5
CHALLENGE_RETRY_MAX = 15.0

# —— DiamWall（参考 client.go）——
DIAMWALL_STATUS = frozenset({513, 517})

# —— 分页 ——
SEARCH_PAGE_SIZE = 50
HISTORY_PAGE_SIZE = 50

# —— 各列表“每页条数”——
# 搜索 / 收录走服务器分页（单页上限 50）；历史 / 书库是本地查询，可以更大。
PAGE_SIZE_CHOICES = {"search": (20, 30, 50), "newbooks": (20, 30, 50),
                     "history": (50, 100, 200), "library": (50, 100, 200)}
PAGE_SIZE_DEFAULTS = {"search": 50, "newbooks": 50, "history": 100, "library": 100}

# —— 格式与语言 ——
SUPPORTED_EXTENSIONS = ("EPUB", "PDF", "MOBI", "AZW3", "TXT", "AZW", "FB2", "DJVU", "RTF", "LIT")
DEFAULT_FORMAT_PREFERENCE = ("EPUB", "AZW3", "PDF", "MOBI", "TXT")
DOWNLOAD_MODES = {"selected": "按所选版本", "prefer": "优先 EPUB（可回退）", "epub_only": "仅 EPUB"}

# "最近收录"刷新来源（数据库存码，界面显示中文）
REFRESH_SOURCE_LABELS = {"manual": "手动", "auto": "自动", "filter": "筛选", "page": "翻页", "offline": "离线", "home": "首页"}

LANGUAGE_ALL = "all"
LANGUAGE_ZH_HANS = "zh-Hans"
LANGUAGE_ZH_HANT = "zh-Hant"
LANGUAGE_ZH_UNKNOWN = "zh-unknown"
LANGUAGE_EN = "en"
LANGUAGE_JA = "ja"
LANGUAGE_DE = "de"
LANGUAGE_FR = "fr"
LANGUAGE_ES = "es"
LANGUAGE_KO = "ko"
LANGUAGE_OTHER = "other"

LANGUAGE_LABELS = {
    LANGUAGE_ALL: "全部",
    LANGUAGE_ZH_HANS: "简体中文",
    LANGUAGE_ZH_HANT: "繁体中文",
    LANGUAGE_ZH_UNKNOWN: "中文（未确定简繁）",
    LANGUAGE_EN: "英文",
    LANGUAGE_JA: "日文",
    LANGUAGE_DE: "德文",
    LANGUAGE_FR: "法文",
    LANGUAGE_ES: "西班牙文",
    LANGUAGE_KO: "韩文",
    LANGUAGE_OTHER: "其他",
}

# EAPI languages[] 使用的语言名称，与显示名称、ISO 语言代码分开。
LANGUAGE_API_NAMES = {
    LANGUAGE_ZH_HANS: "chinese",
    LANGUAGE_ZH_HANT: "traditional chinese",
    LANGUAGE_EN: "english",
    LANGUAGE_JA: "japanese",
    LANGUAGE_DE: "german",
    LANGUAGE_FR: "french",
    LANGUAGE_ES: "spanish",
    LANGUAGE_KO: "korean",
}

# —— 本地文件 ——
PART_SUFFIX = ".part"
MAX_FILENAME_LENGTH = 150        # Windows 扩展名之外的主干上限（字符数）
SEARCH_CACHE_TTL = 300           # 搜索结果短时缓存（秒）
PROFILE_CACHE_TTL = 120          # 账户 Profile 短时缓存（秒）
DOMAIN_CACHE_TTL = 600           # 域名探测结果缓存（秒）
BOOK_PAGE_CACHE_TTL = 300        # 书目页详情缓存（秒）；界面反复点同一本书不必重复抓 100KB+ 页面
BOOK_PAGE_CACHE_MAX = 64         # 详情缓存条数上限，超出整体清空（书目页字段小，不需要精细淘汰）


def user_data_root() -> str:
    """用户数据根目录：%APPDATA%\\ZLibraryDownloader（非 Windows 退化为 ~/.config）。"""
    appdata = os.environ.get("APPDATA")
    if appdata:
        return os.path.join(appdata, APP_NAME)
    return os.path.join(os.path.expanduser("~"), ".config", APP_NAME.lower())


def default_download_dir() -> str:
    return os.path.join(os.path.expanduser("~"), "Downloads", "ZLibrary")


def env_domain() -> str:
    """环境变量 ZLIB_DOMAIN（与参考项目同名，兼容其 .env 习惯）。"""
    return (os.environ.get("ZLIB_DOMAIN") or "").strip()


def env_proxy() -> str:
    return (os.environ.get("ZLIB_PROXY") or "").strip()
