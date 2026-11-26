# -*- coding: utf-8 -*-
"""纯数据模型：Book / SearchPage / DownloadLimit / 账户 / 任务 / 域名检查 / 设置。

这些类不包含任何网络与 IO，便于测试、缓存与 SQLite 序列化。
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any, Dict, List
from urllib.parse import urljoin

from . import config


def _text(value: Any) -> str:
    """宽松转字符串：API 字段可能是数字/字符串/None。"""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def _int(value: Any) -> int:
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


@dataclass
class BookFormat:
    id: str = ""
    hash: str = ""
    extension: str = ""
    filesize: int = 0
    filesize_string: str = ""

    @classmethod
    def from_api(cls, raw: Dict[str, Any]) -> "BookFormat":
        return cls(
            id=_text(raw.get("id")),
            hash=_text(raw.get("hash")),
            extension=_text(raw.get("extension")).lower(),
            filesize=_int(raw.get("filesize")),
            filesize_string=_text(raw.get("filesizeString")),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "BookFormat":
        return cls(**_pick(raw, cls))


@dataclass
class Book:
    id: str = ""
    hash: str = ""
    title: str = ""
    author: str = ""
    publisher: str = ""
    year: str = ""
    language: str = ""
    language_classified: str = ""   # 本地二次判定：zh-Hans / zh-Hant / zh-unknown / en / other
    extension: str = ""
    filesize: int = 0
    filesize_string: str = ""
    cover: str = ""
    description: str = ""
    href: str = ""
    download_url: str = ""
    isbn: str = ""
    md5: str = ""
    sha256: str = ""
    date: str = ""           # 加入/下载时间（新书与历史用）
    series: str = ""
    edition: str = ""
    pages: str = ""
    rating: str = ""
    douban_rating: str = ""   # 豆瓣评分（联网查询后缓存在本地，本字段用于当前会话显示）
    quality: str = ""
    formats: List[BookFormat] = field(default_factory=list)

    @property
    def key(self) -> str:
        return "%s:%s" % (self.id, self.hash) if self.hash else self.id

    @property
    def display_extension(self) -> str:
        return self.extension.upper()

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["formats"] = [f.to_dict() for f in self.formats]
        return data

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Book":
        data = _pick(raw, cls)
        data["formats"] = [BookFormat.from_dict(f) for f in raw.get("formats") or []]
        return cls(**data)

    @classmethod
    def from_api(cls, raw: Dict[str, Any], *, domain: str = "") -> "Book":
        """映射 /eapi/book/search 与 /eapi/book/{id}/{hash} 的条目字段。

        字段名严格取自参考项目 eapiBook（eapi.go），id/hash 缺失时兜底。
        """
        book_id = _text(raw.get("id"))
        book_hash = _text(raw.get("hash"))
        isbn = _text(raw.get("identifier")) or _text(raw.get("isbn"))
        size = _text(raw.get("filesizeString"))
        if not size:
            size = _text(raw.get("filesize"))
        href = _text(raw.get("href"))
        download_url = ""
        if book_id and book_hash and domain:
            download_url = "%s%s" % (domain, config.EAPI_FILE_PATH_FORMAT.format(id=book_id, hash=book_hash))
        elif raw.get("dl"):
            dl = _text(raw.get("dl"))
            download_url = dl if dl.startswith("http") else (domain + dl if domain else dl)
        return cls(
            id=book_id,
            hash=book_hash,
            title=_text(raw.get("title")),
            author=_text(raw.get("author")),
            publisher=_text(raw.get("publisher")),
            year=_text(raw.get("year")),
            language=_text(raw.get("language")),
            language_classified=_text(raw.get("language_classified")),
            extension=_text(raw.get("extension")).lower(),
            filesize=_int(raw.get("filesize")),
            filesize_string=size,
            cover=_text(raw.get("cover")),
            description=_text(raw.get("description")),
            href=href,
            download_url=download_url,
            isbn=isbn,
            md5=_text(raw.get("md5")),
            sha256=_text(raw.get("sha256")),
            date=_text(raw.get("date")) or _text(raw.get("downloaded_at")),
            series=_text(raw.get("series")),
            edition=_text(raw.get("edition")),
            pages=_text(raw.get("pages")),
            rating=_text(raw.get("interestScore")),
            quality=_text(raw.get("qualityScore")),
        )

    @classmethod
    def from_web(cls, raw: Dict[str, Any], *, domain: str = "") -> "Book":
        """映射网页版 /s/ 页面的 <z-bookcard> 卡片。

        与 EAPI 的两点差异必须保留：hash 是 32 位 termshash（EAPI 的 /file 不认），
        下载入口是卡片自带的 /dl/{token}，所以 download_url 直接指向它，
        不能再像 from_api 那样拼 /eapi/book/{id}/{hash}/file。
        """
        href = _text(raw.get("href"))
        download = _text(raw.get("download"))
        return cls(
            id=_text(raw.get("id")),
            hash=_text(raw.get("hash")),
            title=_text(raw.get("title")),
            author=_text(raw.get("author")),
            publisher=_text(raw.get("publisher")),
            year=normalize_year(raw.get("year")),
            language=_text(raw.get("language")),
            extension=_text(raw.get("extension")).lower(),
            filesize=_int(raw.get("filesize")),
            filesize_string=_text(raw.get("filesize_string")),
            cover=_text(raw.get("cover")),
            href=urljoin(domain + "/", href) if domain and href else href,
            download_url=urljoin(domain + "/", download) if domain and download else download,
            isbn=_text(raw.get("isbn")),
            rating=_text(raw.get("rating")),
            quality=_text(raw.get("quality")),
        )


def normalize_year(value: Any) -> str:
    """出版年份统一为 4 位数字；“0”、空值或无法识别时返回空字符串。"""
    import re
    match = re.search(r"(1[5-9]\d{2}|20\d{2})", str(value or ""))
    return match.group(1) if match else ""


def _pick(raw: Dict[str, Any], cls) -> Dict[str, Any]:
    """只保留 dataclass 声明的字段，忽略未来多出来的键。"""
    names = set(getattr(cls, "__dataclass_fields__", {}).keys())
    return {k: v for k, v in raw.items() if k in names}


@dataclass
class SearchPage:
    books: List[Book] = field(default_factory=list)
    page: int = 1
    total_pages: int = 0
    total_items: int = 0
    received_count: int = 0  # 服务器本页文件数，早于语言和本页筛选
    query: str = ""
    from_cache: bool = False
    # 仅本次联网刷新填写，用于“发现新书”提示；不写入缓存
    new_count: int = 0
    new_titles: List[str] = field(default_factory=list)
    new_ids: List[str] = field(default_factory=list)   # 本次刷新确认新出现的书（收录规则只处理这些）

    def to_dict(self) -> Dict[str, Any]:
        return {
            "books": [b.to_dict() for b in self.books],
            "page": self.page,
            "total_pages": self.total_pages,
            "total_items": self.total_items,
            "received_count": self.received_count,
            "query": self.query,
        }

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "SearchPage":
        page = cls(
            books=[Book.from_dict(b) for b in raw.get("books") or []],
            page=_int(raw.get("page")) or 1,
            total_pages=_int(raw.get("total_pages")),
            total_items=_int(raw.get("total_items")),
            received_count=_int(raw.get("received_count")),
            query=_text(raw.get("query")),
        )
        page.from_cache = True
        return page


@dataclass
class DownloadLimit:
    daily_amount: int = 0
    daily_allowed: int = 0
    daily_remaining: int = 0
    daily_reset: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DownloadResult:
    path: str = ""
    size: int = 0
    filename: str = ""
    resumed: bool = False
    warning: str = ""   # 已保存但需要提醒的情况（如网站上的文件本身结构有损）


@dataclass
class FileLink:
    """`/eapi/book/{id}/{hash}/file` 的解析结果。"""

    url: str = ""
    filename: str = ""
    extension: str = ""
    size: int = 0
    description: str = ""
    author: str = ""


# —— 域名 ——

class DomainStatus(str, Enum):
    HEALTHY = "healthy"
    CHALLENGED = "challenged"
    DIAMWALL_BLOCKED = "diamwall_blocked"
    REDIRECT_LOOP = "redirect_loop"
    HTTP_ERROR = "http_error"
    NETWORK_ERROR = "network_error"
    INVALID_DOMAIN = "invalid_domain"

    @property
    def usable(self) -> bool:
        return self in (DomainStatus.HEALTHY, DomainStatus.CHALLENGED)

    @property
    def label(self) -> str:
        return {
            DomainStatus.HEALTHY: "健康",
            DomainStatus.CHALLENGED: "有挑战（可用）",
            DomainStatus.DIAMWALL_BLOCKED: "被 DiamWall 拦截",
            DomainStatus.REDIRECT_LOOP: "重定向循环",
            DomainStatus.HTTP_ERROR: "HTTP 错误",
            DomainStatus.NETWORK_ERROR: "网络错误",
            DomainStatus.INVALID_DOMAIN: "域名不合法",
        }[self]


@dataclass
class DomainCheck:
    domain: str = ""
    status: DomainStatus = DomainStatus.NETWORK_ERROR
    http_status: int = 0
    final_url: str = ""
    detail: str = ""
    checked_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["status"] = self.status.value
        return data

    @property
    def usable(self) -> bool:
        return self.status.usable


# —— 账户 ——

class AccountStatus(str, Enum):
    OK = "ok"
    NOT_LOGGED_IN = "not_logged_in"
    SESSION_EXPIRED = "session_expired"
    QUOTA_EXHAUSTED = "quota_exhausted"
    NETWORK_ERROR = "network_error"
    DOMAIN_ERROR = "domain_error"
    DISABLED = "disabled"

    @property
    def label(self) -> str:
        return {
            AccountStatus.OK: "正常",
            AccountStatus.NOT_LOGGED_IN: "未登录",
            AccountStatus.SESSION_EXPIRED: "会话失效，请重新登录",
            AccountStatus.QUOTA_EXHAUSTED: "今日额度已用完",
            AccountStatus.NETWORK_ERROR: "网络异常",
            AccountStatus.DOMAIN_ERROR: "域名异常",
            AccountStatus.DISABLED: "暂时禁用",
        }[self]


@dataclass
class AccountRecord:
    """持久化的账户元数据（不含密码，不含 user key）。"""

    id: str = ""
    name: str = ""
    email: str = ""
    enabled: bool = True
    mode: str = "eapi"
    status: str = AccountStatus.NOT_LOGGED_IN.value
    user_id: str = ""
    domain: str = ""
    downloads_today: int = 0
    downloads_limit: int = 0
    downloads_remaining: int = -1        # -1 表示未知
    quota_refreshed_at: str = ""
    last_success_at: str = ""
    last_used_at: str = ""
    last_error: str = ""
    created_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "AccountRecord":
        return cls(**_pick(raw, cls))


# —— 下载任务 ——

class TaskStatus(str, Enum):
    PLANNED = "planned"
    WAITING_ACCOUNT = "waiting_account"
    WAITING_QUOTA = "waiting_quota"
    WAITING_NETWORK = "waiting_network"
    WAITING = "waiting"
    DOWNLOADING = "downloading"
    COMPLETED = "completed"
    FAILED = "failed"
    PAUSED = "paused"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"
    RECORD_PENDING = "record_pending"

    @property
    def label(self) -> str:
        return {
            TaskStatus.WAITING: "等待",
            TaskStatus.PLANNED: "待开始",
            TaskStatus.WAITING_ACCOUNT: "等待账户",
            TaskStatus.WAITING_QUOTA: "等待额度",
            TaskStatus.WAITING_NETWORK: "等待网络",
            TaskStatus.DOWNLOADING: "正在下载",
            TaskStatus.COMPLETED: "完成",
            TaskStatus.FAILED: "失败",
            TaskStatus.PAUSED: "暂停",
            TaskStatus.CANCELLED: "取消",
            TaskStatus.SKIPPED: "跳过",
            TaskStatus.RECORD_PENDING: "记录待修复",
        }[self]


@dataclass
class DownloadTask:
    id: str = ""
    book_id: str = ""
    book_hash: str = ""
    requested_book_id: str = ""
    requested_book_hash: str = ""
    requested_extension: str = ""
    force_download: bool = False
    download_mode: str = "prefer"
    batch_id: str = ""
    has_started: bool = False
    pause_reason: str = ""
    priority: int = 0
    retry_at: float = 0.0
    error_kind: str = ""
    cover: str = ""
    title: str = ""
    author: str = ""
    language: str = ""
    language_classified: str = ""   # 本地语言/简繁归类（zh-Hans / zh-Hant / en / …）
    extension: str = ""
    filesize: int = 0
    md5: str = ""                    # 网站记录的原版本 MD5；仅当实际下载的就是该版本时用于校验
    publisher: str = ""              # 命名模板用
    isbn: str = ""                   # 书库高级筛选用；网站接口提供时才非空
    year: str = ""
    source: str = "manual"           # search / newbooks / history / manual
    status: str = TaskStatus.WAITING.value
    account_id: str = ""
    account_name: str = ""
    downloaded: int = 0
    total: int = 0
    speed: float = 0.0
    error: str = ""
    retries: int = 0
    file_path: str = ""
    part_path: str = ""
    download_url: str = ""
    created_at: str = ""
    updated_at: str = ""
    completed_at: str = ""   # 下载完成（文件落盘）的时间；旧任务记录可能为空

    @property
    def progress(self) -> float:
        if self.total > 0:
            return min(1.0, max(0.0, self.downloaded / self.total))
        return 0.0

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "DownloadTask":
        data = _pick(raw, cls)
        for key in ("downloaded", "total", "retries"):
            data[key] = _int(data.get(key))
        try:
            data["speed"] = float(data.get("speed") or 0.0)
        except (TypeError, ValueError):
            data["speed"] = 0.0
        return cls(**data)


@dataclass
class HistoryEntry:
    """下载历史（本地 SQLite）。"""

    id: int = 0
    book_id: str = ""
    book_hash: str = ""
    title: str = ""
    author: str = ""
    language: str = ""
    extension: str = ""
    filesize: int = 0
    file_path: str = ""
    account_id: str = ""
    account_name: str = ""
    downloaded_at: str = ""
    year: str = ""
    publisher: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "HistoryEntry":
        data = _pick(raw, cls)
        data["id"] = _int(data.get("id"))
        data["filesize"] = _int(data.get("filesize"))
        return cls(**data)


# —— 设置 ——

@dataclass
class Settings:
    download_dir: str = ""
    download_mode: str = "prefer"
    newbooks_filter: Dict[str, Any] = field(default_factory=dict)
    newbooks_auto_refresh: int = 0   # 最近收录自动刷新间隔（分钟），0 = 关闭
    newbooks_sort: str = "默认"      # 最近收录本页排序，选项见 gui/newbooks_tools.py
    format_preference: List[str] = field(default_factory=lambda: list(config.DEFAULT_FORMAT_PREFERENCE))
    language_filter: str = config.LANGUAGE_ALL
    max_concurrent: int = 1
    speed_limit_kbps: int = 0      # 全局下载限速（KB/s），0 = 不限速
    queue_archive_days: int = 7    # 已完成任务在队列里保留的天数，超过自动移出（历史保留）；0 = 一直保留
    network_timeout: float = config.DEFAULT_TIMEOUT
    max_retries: int = config.DOWNLOAD_RETRIES
    proxy: str = ""
    domain: str = ""
    auto_detect_domain: bool = True
    # 网络可靠性升级（1.20.0）：域名级自动熔断/故障切换；用户可关闭，只保留手动选择。
    auto_failover: bool = True
    # 用户手动配置的可信候选域名（必须通过白名单校验；动态发现的域名不会写入这里）。
    preferred_domains: List[str] = field(default_factory=list)
    refresh_quota_on_start: bool = True
    notify_on_complete: bool = True
    notify_on_newbooks: bool = True
    cache_enabled: bool = True
    search_cache_ttl: int = config.SEARCH_CACHE_TTL
    resume_enabled: bool = True
    auto_resume: bool = True
    table_layouts: Dict[str, Any] = field(default_factory=dict)
    table_sorts: Dict[str, Any] = field(default_factory=dict)   # 本地列表（书库/历史）按页保存的排序：{页: {key, desc}}
    font_size: int = 10
    density: str = "comfortable"
    compact_nav: bool = False
    # 点击书目行的选择方式：row = 点击整行即勾选 / 取消（默认，所有列表生效）；
    # locate = 点击行只定位，仍需点复选框或按空格勾选（旧版默认，可在设置里改回）
    selection_click_mode: str = "row"
    double_click_action: str = "select"  # select = 再次切换勾选；open = 打开详情/本地预览
    open_queue_on_start: bool = True     # 开始下载后是否跳到队列
    search_availability: str = "records"  # records = 隐藏下载记录；available = 只隐藏可用文件
    queue_view: str = "全部"
    double_line_rows: bool = False
    # Del 删除真实文件前是否确认；默认为 True，避免“点一行 + Del”误删已下载的电子书。
    # 关闭后与旧版一致（不弹确认），只删记录的操作始终不弹确认。
    confirm_delete_files: bool = True
    theme: str = "light"            # light / dark / system（跟随 Windows 应用模式）
    window_geometry: str = ""       # 上次关闭时的窗口尺寸与位置，WxH+X+Y
    window_zoomed: bool = False     # 上次关闭时是否最大化
    today_done_geometry: str = ""   # “本程序今日完成”弹窗尺寸与位置，WxH+X+Y
    refresh_log_geometry: str = ""  # “刷新记录”弹窗尺寸与位置，WxH+X+Y
    rename_plan_geometry: str = ""  # “按模板重排”弹窗尺寸与位置，WxH+X+Y
    epub_preview_geometry: str = ""  # EPUB 预览弹窗尺寸与位置，WxH+X+Y
    cover_grid_geometry: str = ""   # 封面墙弹窗尺寸与位置，WxH+X+Y
    library_groups_geometry: str = ""  # 分组浏览弹窗尺寸与位置，WxH+X+Y
    downloaded_files_geometry: str = ""  # “已下载的文件”弹窗尺寸与位置，WxH+X+Y
    recognition_history_image_geometry: str = ""     # 识别历史（图片找书）弹窗尺寸与位置
    recognition_history_booklist_geometry: str = ""  # 识别历史（书单找书）弹窗尺寸与位置
    filename_template: str = ""     # 文件命名模板，空 = 网站原文件名；见 naming.py
    search_group_versions: bool = False  # 搜索结果合并同书不同文件
    search_only_undownloaded: bool = False  # 搜索结果只看未下载（隐藏已有下载记录的书）
    after_download_action: str = "none"  # none / calibre / command；见 post_actions.py
    calibre_library: str = ""            # 空 = Calibre 当前默认书库
    after_download_command: str = ""
    system_notifications: bool = False
    show_batch_plan: bool = True
    recent_searches: List[str] = field(default_factory=list)
    saved_searches: List[Dict[str, Any]] = field(default_factory=list)
    watches: List[Dict[str, Any]] = field(default_factory=list)   # 关注作者 / 关键词（见 watches.py）
    newbook_rules: List[Dict[str, Any]] = field(default_factory=list)   # 收录规则（见 newbook_rules.py）
    newbooks_rule_only: bool = False   # 最近收录只看符合规则的书
    external_tools: List[Dict[str, Any]] = field(default_factory=list)   # 书库右键“外部工具”（见 external_tools.py）
    cover_cache_mb: int = 100
    cover_cache_days: int = 30
    douban_ratings: bool = True   # 书单中的豆瓣评分（联网获取，结果缓存在本地）
    douban_browser_recovery: bool = True  # 仅 sec.douban.com PoW 的 Chrome 自动恢复
    douban_route: str = "auto"   # 豆瓣连接方式：auto 先直连、连不上再走代理；direct 只直连；proxy 只走代理
    # 书架照片 AI 识别（OpenAI 兼容视觉接口）。密钥在 settings.json 里只显示 ***，密文单独保存。
    vision_base_url: str = "https://api.deepseek.com"
    vision_model: str = "deepseek-flash"
    vision_api_key: str = ""
    vision_timeout: float = 120.0
    vision_max_side: int = 3000
    vision_split: bool = True      # 宽幅书架照切成左右两半，提高竖排书脊识别率
    vision_use_proxy: bool = False  # 是否让 AI 请求走「网络」页设置的代理（默认直连，国内 DeepSeek 更快）
    vision_json_mode: bool = True   # 默认强制 JSON 输出；部分中转站报 400 / 422 时可关闭
    vision_auto_match: bool = True  # 识别后自动开始逐条到 Z-Library 匹配
    # 多套 AI 配置：每套保存地址/模型/开关/密钥密文；active 为当前套的索引。
    vision_profiles: List[Dict[str, Any]] = field(
        default_factory=lambda: [{"name": "DeepSeek 官方", "vision_base_url": "https://api.deepseek.com",
                                  "vision_model": "deepseek-flash", "vision_timeout": 120.0,
                                  "vision_max_side": 3000, "vision_split": True,
                                  "vision_use_proxy": False, "vision_json_mode": True,
                                  "vision_auto_match": True, "key_blob": "", "has_key": False}])
    vision_active_profile: int = 0
    vision_profile_name: str = "DeepSeek 官方"
    # 图片找书页可拖动分隔条：左栏宽度（px）、上下两块的高度比例（0.2–0.8）。
    vision_preview_width: int = 270
    vision_top_ratio: float = 0.36
    vision_photo_geometry: str = ""       # 大图预览弹窗尺寸与位置，WxH+X+Y
    booklist_text_ratio: float = 0.56     # 「书单找书」左右并列：原始书单栏宽度占比（0.25–0.75）
    queue_status_filter: str = "全部"   # 下载队列状态筛选，重进页面/重启后保留
    queue_year_filter: str = "全部"     # 下载队列年份筛选
    # 各列表每页条数，见 config.PAGE_SIZE_*；键：search / newbooks / history / library
    page_sizes: Dict[str, int] = field(default_factory=lambda: dict(config.PAGE_SIZE_DEFAULTS))
    # 首次启动向导与“本次更新亮点”：只在全新数据目录 / 版本升级后的第一次启动自动出现
    first_run_done: bool = False
    nav_more_open: bool = False   # 侧栏“更多”（网络诊断 / 日志 / 帮助）是否展开
    seen_version: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, raw: Dict[str, Any]) -> "Settings":
        data = _pick(raw, cls)
        pref = data.get("format_preference")
        if not isinstance(pref, (list, tuple)) or not pref:
            data["format_preference"] = list(config.DEFAULT_FORMAT_PREFERENCE)
        else:
            data["format_preference"] = [str(x).upper() for x in pref if str(x).strip()]
        try:
            data["max_concurrent"] = max(1, min(3, int(data.get("max_concurrent", 1))))
        except (TypeError, ValueError):
            data["max_concurrent"] = 1
        try:
            # 0 = 不限速；上限 100 MB/s，避免误填超大数字让令牌桶失去意义
            data["speed_limit_kbps"] = max(0, min(100 * 1024, int(data.get("speed_limit_kbps", 0) or 0)))
        except (TypeError, ValueError):
            data["speed_limit_kbps"] = 0
        try:
            data["queue_archive_days"] = max(0, min(365, int(data.get("queue_archive_days", 7))))
        except (TypeError, ValueError):
            data["queue_archive_days"] = 7
        try:
            data["network_timeout"] = max(5.0, float(data.get("network_timeout", config.DEFAULT_TIMEOUT)))
        except (TypeError, ValueError):
            data["network_timeout"] = config.DEFAULT_TIMEOUT
        try:
            data["max_retries"] = max(0, min(10, int(data.get("max_retries", config.DOWNLOAD_RETRIES))))
        except (TypeError, ValueError):
            data["max_retries"] = config.DOWNLOAD_RETRIES
        defaults = cls()
        if data.get("download_mode") not in config.DOWNLOAD_MODES:
            data["download_mode"] = "prefer"
        if not isinstance(data.get("newbooks_filter"), dict):
            data["newbooks_filter"] = {}
        data["newbooks_sort"] = str(data.get("newbooks_sort") or "默认")
        try:
            data["newbooks_auto_refresh"] = max(0, min(1440, int(data.get("newbooks_auto_refresh", 0))))
        except (TypeError, ValueError):
            data["newbooks_auto_refresh"] = 0
        if not isinstance(data.get("table_layouts"), dict):
            data["table_layouts"] = {}
        if not isinstance(data.get("table_sorts"), dict):
            data["table_sorts"] = {}
        # 每页条数：只接受界面提供的选项，损坏/手改的值回落到默认值
        raw_sizes = data.get("page_sizes")
        raw_sizes = raw_sizes if isinstance(raw_sizes, dict) else {}
        clean_sizes = {}
        for page, choices in config.PAGE_SIZE_CHOICES.items():
            try:
                value = int(raw_sizes.get(page))
            except (TypeError, ValueError):
                value = config.PAGE_SIZE_DEFAULTS[page]
            clean_sizes[page] = value if value in choices else config.PAGE_SIZE_DEFAULTS[page]
        data["page_sizes"] = clean_sizes
        data["first_run_done"] = bool(data.get("first_run_done", False))
        data["seen_version"] = str(data.get("seen_version") or "")
        data["auto_failover"] = bool(data.get("auto_failover", True))
        raw_domains = data.get("preferred_domains")
        if not isinstance(raw_domains, (list, tuple)):
            raw_domains = []
        clean_domains = []
        for item in raw_domains:
            text = str(item or "").strip().rstrip("/")
            if text and text not in clean_domains:
                clean_domains.append(text)
        data["preferred_domains"] = clean_domains[:20]
        data.setdefault("download_dir", defaults.download_dir)
        for key, low, high in (("font_size", 9, 16), ("cover_cache_mb", 20, 500), ("cover_cache_days", 1, 365)):
            try:
                data[key] = max(low, min(high, int(data.get(key, getattr(defaults, key)))))
            except (ValueError, TypeError):
                data[key] = getattr(defaults, key)
        if data.get("density") not in ("comfortable", "compact"):
            data["density"] = "comfortable"
        if data.get("theme") not in ("light", "dark", "system"):
            data["theme"] = "light"
        import re as _re
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("window_geometry") or "")):
            data["window_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("vision_photo_geometry") or "")):
            data["vision_photo_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("today_done_geometry") or "")):
            data["today_done_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("refresh_log_geometry") or "")):
            data["refresh_log_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("rename_plan_geometry") or "")):
            data["rename_plan_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("epub_preview_geometry") or "")):
            data["epub_preview_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("cover_grid_geometry") or "")):
            data["cover_grid_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("library_groups_geometry") or "")):
            data["library_groups_geometry"] = ""
        if not _re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", str(data.get("downloaded_files_geometry") or "")):
            data["downloaded_files_geometry"] = ""
        data["window_zoomed"] = bool(data.get("window_zoomed", False))
        data["search_group_versions"] = bool(data.get("search_group_versions", False))
        data["search_only_undownloaded"] = bool(data.get("search_only_undownloaded", False))
        if data.get("after_download_action") not in ("none", "calibre", "command"):
            data["after_download_action"] = "none"
        try:
            from .naming import validate_template
            data["filename_template"] = validate_template(data.get("filename_template") or "")
        except ValueError:
            data["filename_template"] = ""
        if data.get("selection_click_mode") not in ("locate", "row"):
            # 旧版默认值 "checkbox"（点击行仅定位）统一升级为点击整行即勾选；
            # 需要旧习惯的用户可在设置里选“点击行仅定位”。
            data["selection_click_mode"] = "row"
        if data.get("double_click_action") not in ("select", "open"):
            data["double_click_action"] = "select"
        if data.get("search_availability") not in ("records", "available"):
            data["search_availability"] = "records"
        if data.get("queue_view") not in ("全部", "进行中", "待处理", "已结束"):
            data["queue_view"] = "全部"
        data["open_queue_on_start"] = bool(data.get("open_queue_on_start", True))
        data["confirm_delete_files"] = bool(data.get("confirm_delete_files", True))
        data["douban_browser_recovery"] = bool(data.get("douban_browser_recovery", True))
        if data.get("douban_route") not in ("auto", "direct", "proxy"):
            data["douban_route"] = "auto"
        from .vision import normalize_vision_settings
        from .vision_profiles import normalize_profiles
        data = normalize_vision_settings(data)
        profiles, active = normalize_profiles(data.get("vision_profiles"),
                                              active=data.get("vision_active_profile"))
        data["vision_profiles"] = profiles
        data["vision_active_profile"] = active
        data["vision_profile_name"] = profiles[active]["name"]
        try:
            width = int(float(data.get("vision_preview_width", 270)))
        except (TypeError, ValueError):
            width = 270
        data["vision_preview_width"] = max(180, min(700, width))
        try:
            ratio = float(data.get("vision_top_ratio", 0.36))
        except (TypeError, ValueError):
            ratio = 0.36
        data["vision_top_ratio"] = max(0.20, min(0.80, ratio))
        try:
            ratio = float(data.get("booklist_text_ratio", 0.56))
        except (TypeError, ValueError):
            ratio = 0.56
        data["booklist_text_ratio"] = max(0.25, min(0.75, ratio))
        for key in ("recent_searches", "saved_searches"):
            if not isinstance(data.get(key), list):
                data[key] = []
            data[key] = data[key][:50]
        from .watches import normalize_watches
        data["watches"] = normalize_watches(data.get("watches"))
        from .newbook_rules import normalize_rules
        data["newbook_rules"] = normalize_rules(data.get("newbook_rules"))
        data["newbooks_rule_only"] = bool(data.get("newbooks_rule_only", False))
        from .external_tools import normalize_tools
        data["external_tools"] = normalize_tools(data.get("external_tools"))
        data["queue_status_filter"] = str(data.get("queue_status_filter") or "全部")
        data["queue_year_filter"] = str(data.get("queue_year_filter") or "全部")
        return cls(**data)
