# -*- coding: utf-8 -*-
"""多账户（账户池）：Account + AccountManager。

职责：
- 每账户独立 session 文件（sessions/account_NNN.json）与独立 ZLibraryClient；
- 额度刷新与状态机（正常/未登录/Session 失效/额度用完/网络异常/域名异常/禁用）；
- 每日额度自动重置（按本地日期）；
- select_available_account()：下载任务开始时挑选可用账户，任务不长期绑定账户；
- 绝不保存密码：密码只在 login 调用中透传。
"""

from __future__ import annotations

import concurrent.futures
import threading
import time
from datetime import date
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from . import config
from . import errors as error_kinds
from .client import ZLibraryClient
from .domains import DomainManager, normalize_domain, parse_allowed_domain
from .errors import (
    AuthError,
    NotLoggedInError,
    ZlibError,
)
from .synchronization import account_operation
from .logs import log
from .models import AccountRecord, AccountStatus, DownloadLimit, Settings
from .session import SessionRecord, SessionStore
from .storage import AppPaths, load_accounts_document, save_accounts_document


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _today() -> str:
    return date.today().isoformat()


class Account:
    """运行时账户对象：元数据 + 会话文件 + 独占客户端。"""

    def __init__(self, record: AccountRecord, session: Optional[SessionRecord] = None) -> None:
        self.record = record
        self.session = session or SessionRecord(domain=record.domain, mode=record.mode)
        self.client: Optional[ZLibraryClient] = None
        self.lock = threading.RLock()

    # —— 状态 ——

    @property
    def status(self) -> AccountStatus:
        try:
            return AccountStatus(self.record.status)
        except ValueError:
            return AccountStatus.NOT_LOGGED_IN

    def set_status(self, status: AccountStatus, error: str = "") -> None:
        self.record.status = status.value
        self.record.last_error = error or ""

    @property
    def has_session(self) -> bool:
        return bool(self.session.cookies.get("remix_userid") and self.session.cookies.get("remix_userkey"))

    @property
    def display_name(self) -> str:
        return self.record.name or self.record.email or self.record.id

    @property
    def quota_known(self) -> bool:
        return self.record.downloads_remaining >= 0

    @property
    def quota_available(self) -> bool:
        return self.record.downloads_remaining != 0

    @property
    def label(self) -> str:
        return "%s（%s）" % (self.display_name, self.record.id)

    # —— 客户端 ——

    def ensure_client(self, domain: str, factory: Callable[["Account", str, dict], ZLibraryClient]) -> ZLibraryClient:
        with self.lock:
            same_domain = self.client is not None and normalize_domain(self.client.domain) == normalize_domain(domain)
            if same_domain:
                return self.client
            self.close_client()
            cookies = dict(self.session.cookies)
            client = factory(self, domain, cookies)
            if cookies:
                client.set_cookies(cookies, domain=domain)
            client.user_id = self.session.user_id or client.user_id
            client.email = self.session.email or client.email
            self.client = client
            return client

    def close_client(self) -> None:
        with self.lock:
            if self.client is not None:
                try:
                    self.client.close()
                except Exception:
                    pass
                self.client = None

    def session_snapshot(self) -> SessionRecord:
        record = SessionRecord(
            cookies=dict(self.client.cookies) if self.client else dict(self.session.cookies),
            domain=normalize_domain(self.client.domain) if self.client else self.session.domain,
            mode=self.record.mode,
            user_id=(self.client.user_id if self.client else self.session.user_id) or self.record.user_id,
            email=(self.client.email if self.client else self.session.email) or self.record.email,
        )
        return record

    def summary(self) -> Dict[str, str]:
        """界面/日志安全的摘要：不含任何凭据。"""
        return {
            "id": self.record.id,
            "name": self.display_name,
            "email": self.record.email,
            "status": self.status.label,
            "status_code": self.status.value,
            "today": str(self.record.downloads_today),
            "remaining": ("未知" if self.record.downloads_remaining < 0 else str(self.record.downloads_remaining)),
            "limit": str(self.record.downloads_limit),
            "domain": self.record.domain or self.session.domain or "",
            "last_used": self.record.last_used_at or "",
            "last_success": self.record.last_success_at or "",
            "last_error": self.record.last_error,
        }


class AccountManager:
    def __init__(self, *, paths: Optional[AppPaths] = None, settings: Optional[Settings] = None,
                 domain_manager: Optional[DomainManager] = None,
                 client_factory: Optional[Callable[[Account, str, dict], ZLibraryClient]] = None) -> None:
        self.paths = (paths or AppPaths()).ensure()
        self.settings = settings or Settings()
        self.domain_manager = domain_manager if domain_manager is not None else DomainManager(
            proxy=self.settings.proxy, session_factory=None)
        self.session_store = SessionStore(self.paths.root)
        self._accounts: Dict[str, Account] = {}
        self._client_factory = client_factory
        self._lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._reservations = {}
        self._reset_markers = set()
        self._last_save = 0.0
        self._dirty = False
        self.load()

    # —— 持久化 ——

    def load(self) -> None:
        with self._lock:
            self._accounts.clear()
            document = load_accounts_document(self.paths)
            for raw in document.get("accounts") or []:
                if not isinstance(raw, dict) or not raw.get("id"):
                    continue
                record = AccountRecord.from_dict(raw)
                if not record.domain and not record.mode:
                    record.mode = "eapi"
                session = self.session_store.load(record.id)
                if session is None and record.id in self.session_store.errors:
                    record.status = AccountStatus.SESSION_EXPIRED.value
                    record.last_error = self.session_store.errors[record.id]
                if session is not None:
                    if not record.domain:
                        record.domain = session.domain
                    if not record.user_id:
                        record.user_id = session.user_id
                    if not record.email:
                        record.email = session.email
                self._accounts[record.id] = Account(record, session)
            log.info("已加载 %d 个账户", len(self._accounts))

    def save(self) -> None:
        with self._lock:
            document = {"version": 1, "accounts": [a.record.to_dict() for a in self._accounts.values()]}
        with self._write_lock:
            save_accounts_document(document, self.paths)
        self._last_save = time.monotonic()
        self._dirty = False

    # 高频的“最近使用时间”不逐次落盘：批量任务开始时避免几十次原子写。
    SAVE_THROTTLE = 3.0

    def save_throttled(self) -> None:
        if time.monotonic() - self._last_save < self.SAVE_THROTTLE:
            self._dirty = True
            return
        self.save()

    def _save_session(self, account: Account) -> None:
        snapshot = account.session_snapshot()
        account.session = snapshot
        with self._write_lock:
            self.session_store.save(account.record.id, snapshot)

    # —— 查询 ——

    def accounts(self) -> List[Account]:
        with self._lock:
            return list(self._accounts.values())

    def get(self, account_id: str) -> Optional[Account]:
        with self._lock:
            return self._accounts.get(account_id)

    def count(self) -> int:
        return len(self._accounts)

    def enabled_accounts(self) -> List[Account]:
        return [a for a in self.accounts() if a.record.enabled]

    def _factory(self, account: Account, domain: str, cookies: dict) -> ZLibraryClient:
        if self._client_factory is not None:
            client = self._client_factory(account, domain, cookies)
        else:
            client = ZLibraryClient(domain=domain, mode=account.record.mode or "eapi", cookies=cookies,
                proxy=self.settings.proxy, timeout=self.settings.network_timeout,
                download_retries=self.settings.max_retries)
        client.network_observer = getattr(self, "network_observer", None)
        return client

    def client_for(self, account: Account, *, domain: str = "", force_domain: bool = False) -> ZLibraryClient:
        resolved = domain or self.resolve_domain(account, force=force_domain)
        client = account.ensure_client(resolved, self._factory)
        client.network_observer = getattr(self, "network_observer", None)
        return client

    # —— 域名 ——

    def resolve_domain(self, account: Account, *, force: bool = False) -> str:
        """按设置与账户状态选择域名；绝不修改其它账户的域名。"""
        configured = (self.settings.domain or "").strip()
        if configured:
            try:
                return parse_allowed_domain(configured)
            except Exception as exc:
                log.warning("设置里的域名无效（%s），改为自动选择", exc)
        current = normalize_domain(account.record.domain or account.session.domain)
        if current:
            if not force:
                return current
            if self.domain_manager is not None:
                check = self.domain_manager.domain_health(current, force=True)
                if check.usable:
                    return current
                log.warning("账户 %s 的域名 %s 不可用（%s），尝试切换", account.record.id, current, check.status.value)
        if self.domain_manager is not None:
            best = self.domain_manager.best(force=force)
            if best is not None:
                return best.domain
        if current:
            return current
        return config.env_domain() or config.DEFAULT_DOMAIN

    # —— 账户 CRUD ——

    def _next_id(self) -> str:
        index = 1
        while ("account_%03d" % index) in self._accounts:
            index += 1
        return "account_%03d" % index

    def add_account(self, *, name: str = "", email: str = "", password: str = "",
                    cookies: Optional[Dict[str, str]] = None, domain: str = "",
                    enabled: bool = True, auto_refresh: bool = True) -> Account:
        """新增账户。password 只用于本次登录，不写入任何文件。"""
        with self._lock:
            account_id = self._next_id()
            record = AccountRecord(
                id=account_id,
                name=(name or email or account_id).strip(),
                email=(email or "").strip(),
                enabled=enabled,
                mode="eapi",
                status=AccountStatus.NOT_LOGGED_IN.value,
                domain=normalize_domain(domain),
                created_at=_now(),
            )
            session = SessionRecord(domain=record.domain, mode="eapi", email=record.email)
            account = Account(record, session)
            self._accounts[account_id] = account
        try:
            if cookies:
                if not (cookies.get("remix_userid") and cookies.get("remix_userkey")):
                    raise AuthError("Cookie 缺少 remix_userid 或 remix_userkey")
                account.session.cookies = {str(k): str(v) for k, v in cookies.items()}
                account.record.user_id = account.session.cookies.get("remix_userid", "")
                account.session.user_id = account.record.user_id
                if auto_refresh:
                    self.refresh_status(account_id, force=True)
                else:
                    self._save_session(account)
            elif password:
                self.login_account(account_id, email, password, domain=domain)
            self.save()
        except Exception:
            # 仅撤销本次创建的账户；失败重试不会积累未登录占位账户。
            with self._lock:
                self._accounts.pop(account_id, None)
            account.close_client()
            self.session_store.delete(account_id)
            self.save()
            raise
        log.info("已添加账户：%s（%s）", account.display_name, account_id)
        return account

    def delete_account(self, account_id: str) -> bool:
        with self._lock:
            account = self._accounts.pop(account_id, None)
            if account is None:
                return False
            account.close_client()
        self.session_store.delete(account_id)
        self.save()
        log.info("已删除账户：%s", account_id)
        return True

    def rename_account(self, account_id: str, name: str) -> bool:
        account = self.get(account_id)
        if account is None:
            return False
        account.record.name = name.strip() or account.record.id
        self.save()
        return True

    def set_enabled(self, account_id: str, enabled: bool) -> bool:
        account = self.get(account_id)
        if account is None:
            return False
        account.record.enabled = bool(enabled)
        if not enabled:
            account.set_status(AccountStatus.DISABLED)
        elif account.status == AccountStatus.DISABLED:
            account.set_status(AccountStatus.OK if account.has_session else AccountStatus.NOT_LOGGED_IN)
        self.save()
        log.info("账户 %s 已%s", account_id, "启用" if enabled else "禁用")
        return True

    def update_note(self, account_id: str, note: str) -> bool:
        return self.rename_account(account_id, note)

    # —— 登录 ——

    @account_operation
    def login_account(self, account_id: str, email: str = "", password: str = "",
                      domain: str = "", proxy: str = "") -> DownloadLimit:
        account = self.get(account_id)
        if account is None:
            raise NotLoggedInError("账户不存在：%s" % account_id)
        if proxy:
            self.settings.proxy = proxy
        email = (email or account.record.email or "").strip()
        if not email:
            raise AuthError("缺少邮箱")
        target_domain = normalize_domain(domain) or self.resolve_domain(account, force=False)
        with account.lock:
            account.close_client()
            client = account.ensure_client(target_domain, self._factory)
            client.login(email, password)  # 失败抛 AuthError；密码不落盘
            account.record.email = email
            account.record.user_id = client.user_id
            account.record.domain = normalize_domain(client.domain)
            account.session = SessionRecord(
                cookies=client.cookies,
                domain=client.domain,
                mode=client.mode,
                user_id=client.user_id,
                email=client.email,
            )
            account.set_status(AccountStatus.OK)
            self.session_store.save(account_id, account.session)
        self.save()
        try:
            return self.refresh_status(account_id, force=True)
        except ZlibError as exc:
            log.warning("账户 %s 登录成功但额度刷新失败：%s", account_id, exc)
            return DownloadLimit()

    def relogin(self, account_id: str, password: str, domain: str = "") -> DownloadLimit:
        account = self.get(account_id)
        if account is None:
            raise AuthError("账户不存在：%s" % account_id)
        return self.login_account(account_id, account.record.email, password, domain=domain)

    @account_operation
    def login_cookie_account(self, account_id, cookies, *, domain=""):
        account = self.get(account_id)
        if account is None:
            raise AuthError("账户不存在")
        with account.lock:
            account.close_client()
            client = self.client_for(account, domain=domain or self.resolve_domain(account))
            try:
                limit = client.login_with_cookies(cookies, verify=True, domain=client.domain)
            except Exception:
                account.close_client()
                raise
            account.session = account.session_snapshot()
            self._save_session(account)
            account.record.downloads_today = limit.daily_amount
            account.record.downloads_limit = limit.daily_allowed
            account.record.downloads_remaining = limit.daily_remaining
            account.record.quota_refreshed_at = _now()
            account.record.user_id = client.user_id
            account.record.email = client.email or account.record.email
            account.record.domain = client.domain
            account.set_status(AccountStatus.QUOTA_EXHAUSTED if limit.daily_remaining == 0 and limit.daily_allowed > 0 else AccountStatus.OK)
            self.save()
        return limit

    # —— 状态与额度 ——

    def _apply_error_status(self, account: Account, exc: BaseException) -> None:
        kind = error_kinds.classify(exc)
        if kind == "auth":
            status = AccountStatus.SESSION_EXPIRED if account.has_session else AccountStatus.NOT_LOGGED_IN
        elif kind == "quota":
            status = AccountStatus.QUOTA_EXHAUSTED
        elif kind == "domain":
            status = AccountStatus.DOMAIN_ERROR
        elif kind == "network":
            status = AccountStatus.NETWORK_ERROR
        else:
            log.warning("账户 %s 刷新失败（%s）：%s", account.record.id, kind, exc)
            account.record.last_error = str(exc)
            return
        account.set_status(status, str(exc))
        log.warning("账户 %s 状态更新为 %s：%s", account.record.id, status.label, exc)

    def mark_error(self, account: Account, exc: BaseException) -> None:
        """任务过程中出错时，由下载管理器调用，按错误类别更新账户状态。"""
        self._apply_error_status(account, exc)
        self.save()

    def apply_settings(self, settings: Settings) -> None:
        """设置变更：代理变化时销毁已有客户端，下次使用时按新设置重建。"""
        network_changed = any(getattr(self.settings, key) != getattr(settings, key)
                              for key in ('proxy', 'domain', 'network_timeout'))
        self.settings = settings
        if network_changed:
            for account in self.accounts():
                account.close_client()
            if self.domain_manager is not None:
                self.domain_manager.proxy = settings.proxy

    @account_operation
    def refresh_status(self, account_id: str, *, force: bool = True) -> DownloadLimit:
        account = self.get(account_id)
        if account is None:
            raise NotLoggedInError("账户不存在：%s" % account_id)
        if not account.record.enabled and not force:
            raise NotLoggedInError("账户已禁用")
        domain = self.resolve_domain(account, force=False)
        client = self.client_for(account, domain=domain)
        if not client.logged_in:
            self._apply_error_status(account, NotLoggedInError("账户没有可用会话，请重新登录"))
            self.save()
            raise NotLoggedInError("账户 %s 没有可用会话，请重新登录" % account.display_name)
        try:
            limit = client.profile(force=True)
        except ZlibError as exc:
            # 域名问题：只重试一次“换域名 + 刷新”，不影响其它账户
            if error_kinds.is_domain_error(exc):
                account.close_client()
                new_domain = self.resolve_domain(account, force=True)
                if normalize_domain(new_domain) != normalize_domain(domain):
                    account.record.domain = new_domain
                    try:
                        client = self.client_for(account, domain=new_domain)
                        limit = client.profile(force=True)
                    except ZlibError as retry_exc:
                        self._apply_error_status(account, retry_exc)
                        self.save()
                        raise
                else:
                    self._apply_error_status(account, exc)
                    self.save()
                    raise
            else:
                self._apply_error_status(account, exc)
                self.save()
                raise
        account.record.downloads_today = limit.daily_amount
        account.record.downloads_limit = limit.daily_allowed
        account.record.downloads_remaining = limit.daily_remaining
        account.record.quota_refreshed_at = _now()
        account.record.domain = normalize_domain(client.domain)
        account.record.user_id = account.record.user_id or client.user_id
        if client.email:
            account.record.email = account.record.email or client.email
        if limit.daily_remaining <= 0 and limit.daily_allowed > 0:
            account.set_status(AccountStatus.QUOTA_EXHAUSTED)
        else:
            account.set_status(AccountStatus.OK)
        self._save_session(account)
        self.save()
        log.info("账户 %s：今日 %d/%d，剩余 %s", account.display_name,
                 limit.daily_amount, limit.daily_allowed, limit.daily_remaining)
        return limit

    def refresh_all(self, *, force: bool = True, only_enabled: bool = True,
                    max_workers: int = 4) -> Dict[str, str]:
        """并发刷新多个账户；单个账户失败不影响其它账户。返回 {账户 id: 状态/错误文本}。"""
        targets = [account for account in self.accounts()
                   if not (only_enabled and not account.record.enabled)]
        if not targets:
            return {}

        def one(account: Account) -> Tuple[str, str]:
            if not account.has_session:
                account.set_status(AccountStatus.NOT_LOGGED_IN)
                return account.record.id, AccountStatus.NOT_LOGGED_IN.label
            try:
                self.refresh_status(account.record.id, force=force)
                return account.record.id, account.status.label
            except BaseException as exc:  # noqa: BLE001 - 单个账户失败不影响其它账户
                return account.record.id, error_kinds.friendly_message(exc)

        workers = max(1, min(int(max_workers), len(targets)))
        if workers == 1:
            pairs = [one(account) for account in targets]
        else:
            with concurrent.futures.ThreadPoolExecutor(
                    max_workers=workers, thread_name_prefix="zlib-refresh") as pool:
                pairs = list(pool.map(one, targets))
        results: Dict[str, str] = {}
        for account_id, label in pairs:
            results[account_id] = label
        self.save()
        return results

    def apply_daily_reset(self) -> bool:
        """跨天后恢复“今日额度用完”的账户，剩余额度标记为未知。"""
        today = _today()
        changed = False
        with self._lock:
            for account in self._accounts.values():
                refreshed = (account.record.quota_refreshed_at or "")[:10]
                marker = (account.record.id, refreshed, today)
                if refreshed == today or marker in self._reset_markers:
                    continue
                self._reset_markers.add(marker)
                account.record.downloads_remaining = -1
                if account.status == AccountStatus.QUOTA_EXHAUSTED:
                    account.set_status(AccountStatus.OK)
                    log.info("账户 %s 进入新的一天，额度恢复待刷新", account.record.id)
                changed = True
        if changed:
            self.save()
        return changed

    # —— 调度 ——

    def select_available_account(self, *, exclude: Iterable[str] = ()) -> Optional[Account]:
        """下载任务开始前调用。返回 None 表示当前没有可用账户。"""
        self.apply_daily_reset()
        excluded = set(exclude) | set(self._reservations.values())
        with self._lock:
            candidates = [
                a for a in self._accounts.values()
                if a.record.enabled and a.record.id not in excluded
                and a.status in (AccountStatus.OK, AccountStatus.NETWORK_ERROR)
                and a.has_session
            ]
        # 额度用完的当场标记
        usable = []
        for account in candidates:
            if account.record.downloads_remaining == 0:
                account.set_status(AccountStatus.QUOTA_EXHAUSTED)
                continue
            usable.append(account)
        if not usable:
            # 没有正常的，退而求其次：状态未知/网络异常（可能已恢复）但仍有会话的账户
            with self._lock:
                fallback = [
                    a for a in self._accounts.values()
                    if a.record.enabled and a.record.id not in excluded and a.has_session
                    and a.status in (AccountStatus.NETWORK_ERROR, AccountStatus.DOMAIN_ERROR)
                ]
            usable = fallback
        if not usable:
            return None
        # 最近最少使用优先；额度多的优先
        usable.sort(key=lambda a: (
            a.record.last_used_at or "0000-00-00 00:00:00",
            -(a.record.downloads_remaining if a.record.downloads_remaining > 0 else 0),
        ))
        return usable[0]

    def reserve_available_account(self, task_id, *, exclude=(), preferred_id=""):
        """每账户最多一个在途下载，原子预约最后一个名额。"""
        with self._lock:
            if task_id in self._reservations:
                return self._accounts.get(self._reservations[task_id])
            preferred = self.get(preferred_id) if preferred_id and preferred_id not in exclude else None
            if (preferred and preferred.record.id not in self._reservations.values()
                    and preferred.record.enabled and preferred.has_session and preferred.quota_available
                    and preferred.status in (AccountStatus.OK, AccountStatus.NETWORK_ERROR)):
                account = preferred
            else:
                account = self.select_available_account(exclude=exclude)
            if account is not None:
                self._reservations[task_id] = account.record.id
            return account

    def release_reservation(self, task_id):
        with self._lock:
            self._reservations.pop(task_id, None)

    def mark_used(self, account: Account) -> None:
        account.record.last_used_at = _now()
        self.save_throttled()

    def mark_download_success(self, account: Account, *, extension: str = "") -> None:
        account.record.last_success_at = _now()
        account.record.downloads_today = max(0, account.record.downloads_today) + 1
        if account.record.downloads_remaining > 0:
            account.record.downloads_remaining -= 1
        elif account.record.downloads_remaining < 0:
            pass  # 未知额度保持未知，等下一次 profile 刷新
        if account.record.downloads_remaining == 0:
            account.set_status(AccountStatus.QUOTA_EXHAUSTED)
        else:
            account.set_status(AccountStatus.OK)
        if account.client is not None and account.client.email:
            account.record.email = account.record.email or account.client.email
        self._save_session(account)
        self.save()

    def quota_summary(self) -> Tuple[int, int, int]:
        """返回 (启用账户数, 可用账户数, 今日剩余总额)，-1 表示未知。"""
        enabled = [a for a in self.accounts() if a.record.enabled]
        usable = [a for a in enabled if a.status == AccountStatus.OK and a.quota_available]
        remaining = -1 if any(not a.quota_known for a in usable) else 0
        for account in usable:
            if account.record.downloads_remaining > 0 and remaining >= 0:
                remaining += account.record.downloads_remaining
        return len(enabled), len(usable), remaining

    def close(self) -> None:
        if self._dirty:
            try:
                self.save()
            except Exception:  # noqa: BLE001 - 退出时落盘失败不阻塞关闭
                pass
        for account in self.accounts():
            account.close_client()
