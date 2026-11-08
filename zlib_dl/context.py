# -*- coding: utf-8 -*-
"""组合根：把配置、数据库、缓存、账户、服务装配成一个 AppContext。

GUI 只依赖这个对象；测试可以替换 AppPaths 与注入假客户端。
"""

from __future__ import annotations

import concurrent.futures
import os
import threading
from datetime import date
from typing import Callable, Dict, Optional

from . import config
from .accounts import AccountManager
from .cache import CoverCache, SearchCache
from .db import DatabaseManager
from .domains import DomainManager
from .logs import log, setup_file_logging
from .models import DomainCheck, Settings, TaskStatus
from .notices import NotificationCenter
from .services.download import DownloadManager
from .services.douban import DoubanService
from .services.douban_access import DoubanRecovery
from .services.newbooks import NewBookService
from .services.search import SearchService
from .storage import AppPaths, ConfigManager
from .network import NetworkState


def _verify_database_file(path: str) -> None:
    """恢复前验证备份里的数据库能打开、能查询。

    损坏的备份不能直接装进数据目录（由 restore_data 的回滚逻辑兜底）；
    注意不能依赖 DatabaseManager 的损坏自动重建——那会把“恢复失败”变成“恢复成一个空库”。
    """
    import sqlite3

    connection = sqlite3.connect(path)
    try:
        connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
    finally:
        connection.close()


class AppContext:
    def __init__(self, paths: Optional[AppPaths] = None, *, settings: Optional[Settings] = None,
                 enable_logging: bool = True) -> None:
        self.paths = (paths or AppPaths()).ensure()
        if enable_logging:
            setup_file_logging(self.paths.log_path)
        self.config_manager = ConfigManager(self.paths)
        # 只有真实启动（未注入 settings）才允许出现“首次向导 / 更新亮点”：测试与数据恢复不会触发
        self.settings_loaded_from_disk = settings is None
        self.first_run = bool(settings is None and not os.path.isfile(self.paths.settings_path))
        self.settings = self.config_manager.load() if settings is None else settings
        self.config_manager._settings = self.settings
        self.network = NetworkState()
        # 通知中心：下载完成/失败/额度/收录的集中时间线（内存环形缓冲，不落盘）
        self.notices = NotificationCenter(capacity=200)
        self.db = DatabaseManager(self.paths.db_path)
        self._reset_douban_softblock_cache()
        self.cache = SearchCache(self.paths.search_cache_path,
                                 ttl_seconds=self.settings.search_cache_ttl)
        self.covers = CoverCache(self.paths.covers_dir, user_agent=config.DEFAULT_USER_AGENT)
        self.covers.proxy = self.settings.proxy
        self.covers.configure_limits(self.settings.cover_cache_mb, self.settings.cover_cache_days)
        self.douban = DoubanService(timeout_provider=lambda: self.settings.network_timeout,
                                    proxy_provider=lambda: self.settings.proxy,
                                    recovery=DoubanRecovery(enabled=lambda: self.settings.douban_browser_recovery),
                                    recovery_enabled=lambda: self.settings.douban_browser_recovery,
                                    route_provider=lambda: self.settings.douban_route)
        self.covers.douban_fetcher = self.douban.fetch_image
        from .vision import BookVisionService   # 延后导入，避免 models → vision → models 的循环
        self.vision = BookVisionService(settings_provider=self.get_settings,
                                        api_key_provider=self.config_manager.vision_api_key)
        self.domain_manager = DomainManager(proxy=self.settings.proxy,
                                            health_path=os.path.join(self.paths.config_dir, "domain_health.json"),
                                            auto_failover=bool(getattr(self.settings, "auto_failover", True)),
                                            preferred_domains=getattr(self.settings, "preferred_domains", ()) or ())
        self.accounts = AccountManager(paths=self.paths, settings=self.settings,
                                       domain_manager=self.domain_manager)
        self.accounts.network_observer = self.network.record
        self.search = SearchService(accounts=self.accounts, cache=self.cache,
                                    settings_provider=self.get_settings)
        self.search.network_observer = self.network.record
        self.newbooks = NewBookService(accounts=self.accounts, cache=self.cache,
                                       settings_provider=self.get_settings, search_service=self.search, db=self.db)
        self.downloads = DownloadManager(accounts=self.accounts, db=self.db,
                                         settings_provider=self.get_settings)
        # 启动先按上限清理旧的已结束/失败任务，避免重启时把上千条历史失败记录重新装进队列
        try:
            pruned = self.db.prune_tasks()
            if pruned:
                log.info("启动清理了 %d 条已结束/失败的任务记录", pruned)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响启动
            log.warning("启动清理旧任务记录失败：%s", exc)
        restored = self.downloads.queue.load(self.db.load_tasks())
        self.downloads.recover_records()
        if restored:
            log.info("已恢复 %d 个队列任务", len(restored))
        self._domain_executor = concurrent.futures.ThreadPoolExecutor(max_workers=2,
                                                                      thread_name_prefix="zlib-domain")
        self.last_domain_check: Optional[DomainCheck] = None
        self._close_lock = threading.Lock()
        self._closed = False

    # —— 设置 ——

    def get_settings(self) -> Settings:
        return self.settings

    def _reset_douban_softblock_cache(self) -> None:
        """旧版把豆瓣“搜索太频繁”误判为没找到；升级后只清一次这些假阴性缓存。"""
        try:
            if self.db.get_meta("douban_softblock_reset") == "1":
                return
            removed = self.db.clear_douban_missing()
            self.db.set_meta("douban_softblock_reset", "1")
            if removed:
                log.info("已清理 %d 条被豆瓣限流误判的评分缓存，稍后会重新查询", removed)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响启动
            log.warning("清理豆瓣评分缓存失败：%s", exc)

    def update_settings(self, **changes) -> Settings:
        if self._closed:
            raise ValueError('程序正在退出，设置未继续应用')
        network_changed = any(key in changes and getattr(self.settings, key) != changes[key]
                              for key in ("proxy", "domain", "network_timeout", "auto_failover", "preferred_domains"))
        self.settings = self.config_manager.update(**changes)
        self.accounts.apply_settings(self.settings)
        self.covers.proxy = self.settings.proxy
        if network_changed:
            self.search.close()
            self.network = NetworkState()
            self.accounts.network_observer = self.network.record
            self.search.network_observer = self.network.record
            self.last_domain_check = None
            self.domain_manager.proxy = self.settings.proxy
            self.domain_manager.auto_failover = bool(getattr(self.settings, "auto_failover", True))
            add_preferred = getattr(self.domain_manager, "add_preferred_domains", None)
            if add_preferred is not None:
                add_preferred(getattr(self.settings, "preferred_domains", ()) or ())
        self.downloads.apply_settings()
        return self.settings

    # —— 域名 ——

    def probe_domains_async(self, callback: Optional[Callable[[list], None]] = None, *,
                            include_search: bool = True, cancel_event=None) -> "concurrent.futures.Future":
        """后台执行 L1–L4 分层探测（网络诊断中心使用）；耗时工作不在主线程。"""

        def work():
            return self.domain_manager.probe_all(include_search=include_search,
                                                 cancel_event=cancel_event)

        future = self._domain_executor.submit(work)
        if callback is not None:
            future.add_done_callback(lambda f: self._safe_callback(callback, f))
        return future

    def detect_domains_async(self, callback: Optional[Callable[[list], None]] = None,
                             *, eapi: bool = True) -> "concurrent.futures.Future":
        """后台探测全部候选域名，结果回调在主线程之外执行（GUI 需自行投递事件）。"""

        def work():
            checks = self.domain_manager.checks(force=True)
            usable = [c for c in checks if c.usable]
            if usable:
                # 从官方接口补充候选域名（失败不影响），新域名再探一次
                try:
                    import requests

                    session = requests.Session()
                    if self.settings.proxy:
                        session.proxies.update({"http": self.settings.proxy, "https": self.settings.proxy})
                    try:
                        added = self.domain_manager.fetch_dynamic_domains(session, usable[0].domain)
                    finally:
                        session.close()
                    if added:
                        checks = self.domain_manager.checks(force=True)
                        usable = [c for c in checks if c.usable]
                except Exception as exc:  # noqa: BLE001
                    log.debug("动态域名补充失败：%s", exc)
            if usable:
                self.last_domain_check = usable[0]
            if checks:
                self.network.domain_result(next((c for c in checks if c.domain == self.current_domain()), checks[0]))
            return checks

        future = self._domain_executor.submit(work)
        if callback is not None:
            future.add_done_callback(lambda f: self._safe_callback(callback, f))
        return future

    @staticmethod
    def _safe_callback(callback, future) -> None:
        try:
            callback(future.result())
        except Exception as exc:  # noqa: BLE001
            log.warning("域名探测回调失败：%s", exc)

    def current_domain(self) -> str:
        if self.settings.domain:
            return self.settings.domain
        if self.last_domain_check is not None:
            return self.last_domain_check.domain
        for account in self.accounts.accounts():
            if account.record.domain:
                return account.record.domain
        last_good = getattr(self.domain_manager, "last_good", lambda: None)()
        if last_good:
            return last_good
        return config.env_domain() or config.DEFAULT_DOMAIN

    def network_report(self) -> Dict[str, object]:
        """网络诊断中心的一次性快照（不联网，只读当前状态）。"""
        from .diagnostics import build_network_report
        try:
            return build_network_report(self)
        except Exception as exc:  # noqa: BLE001 - 诊断失败不能影响界面
            log.warning("生成网络诊断快照失败：%s", exc)
            return {"ok": False, "error": str(exc), "domains": [], "lines": []}

    # —— 统计（状态栏/首页）——

    def stats(self) -> Dict[str, object]:
        tasks = self.downloads.queue.all()
        counts = {status.value: 0 for status in TaskStatus}
        for task in tasks:
            if task.status in counts:
                counts[task.status] += 1
        enabled, usable, remaining = self.accounts.quota_summary()
        network = self.network.snapshot()
        current = next((task for task in tasks if task.status == TaskStatus.DOWNLOADING.value), None)
        return {
            "accounts_total": self.accounts.count(),
            "accounts_enabled": enabled,
            "accounts_usable": usable,
            "remaining": remaining,
            "queue_total": len(tasks),
            "downloading": counts[TaskStatus.DOWNLOADING.value],
            "waiting": counts[TaskStatus.WAITING.value],
            "paused": counts[TaskStatus.PAUSED.value],
            "completed": counts[TaskStatus.COMPLETED.value] + counts[TaskStatus.RECORD_PENDING.value],
            "record_pending": counts[TaskStatus.RECORD_PENDING.value],
            "skipped": counts[TaskStatus.SKIPPED.value],
            "failed": counts[TaskStatus.FAILED.value],
            "cancelled": counts[TaskStatus.CANCELLED.value],
            "domain": self.current_domain(),
            "network_ok": network["ok"], "network_text": network["text"],
            "program_today": self._program_today(),
            "account_today": sum(a.record.downloads_today for a in self.accounts.enabled_accounts()),
            "quota_refreshed": max((a.record.quota_refreshed_at for a in self.accounts.enabled_accounts()), default="") or "尚未刷新",
            "planned": counts[TaskStatus.PLANNED.value],
            "conditions": sum(counts[s.value] for s in (TaskStatus.WAITING_ACCOUNT, TaskStatus.WAITING_QUOTA, TaskStatus.WAITING_NETWORK)),
            "speed": sum(max(0.0, float(t.speed or 0.0)) for t in tasks
                         if t.status == TaskStatus.DOWNLOADING.value),
            # 底部“当前下载”迷你条：标题、进度、速度（全部页面可见）
            "current": None if current is None else {
                "id": current.id,
                "title": current.title or current.book_id,
                "progress": current.progress,
                "downloaded": current.downloaded,
                "total": current.total,
                "speed": max(0.0, float(current.speed or 0.0)),
            },
        }

    def backfill_years(self) -> int:
        """用本机已有数据为旧的书库/历史记录补出版年份：队列任务记录、搜索与最近收录缓存。不联网。"""
        publishers = self.backfill_publishers()
        missing = self.db.missing_year_ids()
        if not missing:
            return publishers
        found = []
        for payload in self.db.load_tasks():
            for id_key, hash_key in (("book_id", "book_hash"), ("requested_book_id", "requested_book_hash")):
                key = (str(payload.get(id_key) or ""), str(payload.get(hash_key) or ""))
                if key in missing and payload.get("year"):
                    found.append((key[0], key[1], payload.get("year")))
        if self.cache is not None:
            for book in self.cache.iter_books():
                key = (str(book.get("id") or ""), str(book.get("hash") or ""))
                if key in missing and book.get("year"):
                    found.append((key[0], key[1], book.get("year")))
        return self.db.backfill_years(found) + publishers

    def backfill_publishers(self) -> int:
        """用同一版本的本地快照补出版社；不联网，不覆盖已有值。"""
        items = [(p.get("book_id"), p.get("book_hash"), p.get("publisher"))
                 for p in self.db.load_tasks() if p.get("publisher")]
        if self.cache is not None:
            items.extend((b.get("id"), b.get("hash"), b.get("publisher"))
                         for b in self.cache.iter_books() if b.get("publisher"))
        return self.db.backfill_publishers(items)

    def _program_today(self) -> int:
        """今日完成数：状态栏每秒刷新，查询结果缓存 10 秒，下载完成时立即失效。"""
        import time as _time
        today = date.today().isoformat()
        cached = getattr(self, "_today_cache", None)
        if cached and cached[0] == today and _time.monotonic() - cached[1] < 10:
            return cached[2]
        value = self.db.history_count(date_from=today, date_to=today)
        self._today_cache = (today, _time.monotonic(), value)
        return value

    def invalidate_today_count(self) -> None:
        self._today_cache = None
        self.invalidate_library_stats()

    def library_stats(self) -> Dict[str, Any]:
        """首页统计卡片的数据（语言分布 + 当日新增）。

        这是每秒轮询会读的数据：用数据库版本号做缓存，只有真的写入过才重查。
        history_stats 是全表 COUNT，5 万行时约 10ms——放在主线程每秒跑一次会拖界面。
        缓存后：无写入时零查询，有写入时只在下次读取时重算一次。
        """
        revision = self.db.revision()
        cached = getattr(self, "_library_stats_cache", None)
        if cached is not None and cached[0] == revision:
            return cached[1]
        value = dict(self.db.history_stats())
        value.update(self.db.newbook_refresh_summary())
        self._library_stats_cache = (revision, value)
        return value

    def invalidate_library_stats(self) -> None:
        self._library_stats_cache = None

    # —— 生命周期 ——

    def start_downloads(self, *, auto_resume: Optional[bool] = None) -> None:
        if auto_resume is None:
            auto_resume = bool(self.settings.auto_resume)
        if auto_resume:
            self.downloads.resume_all(automatic=True)
        self.downloads.start()

    def restore_data(self, preview):
        """先做可回滚备份，替换自有数据库；账户与书籍均不参与恢复。"""
        import time
        import uuid
        from .data_tools import create_backup, inspect_backup
        if self.stats()['downloading']:
            raise ValueError('仍有活动下载，请先暂停并等待任务停下')
        backup_dir = os.path.join(self.paths.root, 'backups')
        os.makedirs(backup_dir, exist_ok=True)
        backup = os.path.join(backup_dir, 'before-restore-%s-%s.zip' % (time.strftime('%Y%m%d-%H%M%S'), uuid.uuid4().hex[:6]))
        create_backup(self, backup)
        rollback = inspect_backup(backup)
        old_manager = self.downloads
        old_manager.stop(timeout=8)
        if any(w.is_alive() for w in getattr(old_manager, '_workers', [])):
            raise ValueError('下载线程仍未停下，请等待后重试')
        old_manager.event_sink = None
        old_manager.queue.event_sink = None
        self.db.close()
        def replace_data(data):
            tmp = self.paths.db_path + '.restore-tmp'
            try:
                with open(tmp, 'wb') as handle:
                    handle.write(data['database'])
                    handle.flush()
                    os.fsync(handle.fileno())
                _verify_database_file(tmp)
                os.replace(tmp, self.paths.db_path)
            finally:
                if os.path.isfile(tmp):
                    os.remove(tmp)
            self.db = DatabaseManager(self.paths.db_path)
            self.settings = data['settings']
            self.config_manager.save(self.settings)
        try:
            replace_data(preview)
        except Exception:
            try:
                self.db.close()
            except Exception:
                pass
            replace_data(rollback)
            raise
        finally:
            self.downloads = DownloadManager(accounts=self.accounts, db=self.db, settings_provider=self.get_settings)
            payloads = self.db.load_tasks()
            for payload in payloads:
                if payload.get('status') in ('waiting', 'downloading', 'paused', 'waiting_account', 'waiting_quota', 'waiting_network'):
                    payload.update(status=TaskStatus.PAUSED.value, pause_reason='manual', error='从备份恢复，请明确选择继续')
            self.downloads.queue.load(payloads)
            self.accounts.apply_settings(self.settings)
            self.search.close()
            self.covers.proxy = self.settings.proxy
            self.covers.configure_limits(self.settings.cover_cache_mb, self.settings.cover_cache_days)
            self.domain_manager.proxy = self.settings.proxy
            self.network = NetworkState()
            self.accounts.network_observer = self.network.record
            self.search.network_observer = self.network.record
            self.last_domain_check = None
            self.downloads.start()
        return backup

    def close(self) -> None:
        with self._close_lock:
            if self._closed:
                return
            self._closed = True
        try:
            self.douban.cancel_pending()
        except Exception:
            pass
        try:
            self.downloads.stop(timeout=5)
        except Exception:
            pass
        try:
            self._domain_executor.shutdown(wait=False, cancel_futures=True)
        except Exception:
            pass
        workers = [w for w in self.downloads._workers if w.is_alive()]
        # 登录、额度刷新和匿名搜索也可能占用会话锁；清理不阻塞界面退出。
        def later():
            for worker in workers:
                worker.join()
            self._close_resources()
        self._late_cleanup = threading.Thread(target=later, name='zlib-close-resources', daemon=True)
        self._late_cleanup.start()
        if not workers:
            self._late_cleanup.join(.2)

    def _close_resources(self):
        try:
            self.vision.close()
        except Exception:
            pass
        try:
            self.accounts.close()
        except Exception:
            pass
        try:
            self.search.close()
        except Exception:
            pass
        try:
            self.douban.close()
        except Exception:
            pass
        try:
            self.cache.close()
        except Exception:
            pass
        try:
            self.db.close()
        except Exception:
            pass
