# -*- coding: utf-8 -*-
"""下载队列与下载管理器。

- DownloadQueue：任务表（线程安全）+ 状态机 + 持久化 + 全局暂停；
- DownloadManager：worker 线程池，负责“选账户 → 解析格式 → 下载 → 记账 → 异常处理”。

关键规则：
- 任务创建时不绑定账户；每次开始前 select_available_account()；
- 网络问题（超时/502/503/504）只重试，不切换账户；
- 账户问题（Session 失效/额度用完）标记账户并换账户重试；
- 域名问题（DiamWall/挑战）先给该账户换域名再重试；
- 下载中断保留 .part，重启后可续传；完成后才写数据库与改名。
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from collections import OrderedDict
from typing import Any, Callable, Dict, List, Optional, Tuple

from .. import config
from .. import errors as error_kinds
from ..errors import (
    DownloadCancelledError,
    DownloadContentError,
    HTTPStatusError,
    MissingLinkError,
    ZlibError,
)
from ..logs import log, with_task_logging
from ..models import AccountStatus, Book, DownloadTask, Settings, TaskStatus
from ..netutil import retry_delay, sleep_cancelable
from .queue_controls import DownloadControlsMixin

MAX_ACCOUNT_SWITCHES = 3
# 下载节点故障（Cloudflare 52x / 未返回下载链接）时换账户的快速重试间隔与“缺链接”的重试上限
NODE_SWITCH_DELAY = 8.0
MISSING_LINK_RETRIES = 3
SERVER_MIN_RETRIES = 5   # 网站端临时故障至少自动重试的次数


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class DownloadQueue:
    """任务表 + 持久化。所有方法线程安全。"""

    def __init__(self, *, db=None, event_sink: Optional[Callable[[str, Dict[str, Any]], None]] = None) -> None:
        self.db = db
        self.event_sink = event_sink
        self._tasks: "OrderedDict[str, DownloadTask]" = OrderedDict()
        self._cond = threading.Condition(threading.RLock())
        self._paused = False
        self._running: set = set()

    # —— 事件 ——

    def _emit(self, kind: str, task: DownloadTask, **extra) -> None:
        if self.event_sink is None:
            return
        payload = {"task": task.to_dict()}
        payload.update(extra)
        try:
            self.event_sink(kind, payload)
        except Exception:
            pass

    # —— 读写 ——

    @staticmethod
    def _book_key(book_id, book_hash, extension):
        return (str(book_id or ""), str(book_hash or ""), str(extension or "").strip().lstrip(".").lower())

    def find_active_book(self, book: Book, *, exclude_id: str = "") -> Optional[DownloadTask]:
        if not book.id:
            return None
        wanted = self._book_key(book.id, book.hash, book.extension)
        with self._cond:
            for task in self._tasks.values():
                active = task.status in (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.DOWNLOADING.value,
                    TaskStatus.PAUSED.value, TaskStatus.WAITING_ACCOUNT.value, TaskStatus.WAITING_QUOTA.value, TaskStatus.WAITING_NETWORK.value)
                active = active or (task.status == TaskStatus.CANCELLED.value and task.id in self._running)
                if task.id == exclude_id or not active:
                    continue
                keys = [self._book_key(task.book_id, task.book_hash, task.extension)]
                if task.requested_book_id:
                    keys.append(self._book_key(task.requested_book_id, task.requested_book_hash, task.requested_extension))
                if wanted in keys:
                    return task
        return None

    def add(self, task: DownloadTask, *, persist: bool = True) -> DownloadTask:
        with self._cond:
            existing = self.find_active_book(Book(id=task.book_id, hash=task.book_hash, extension=task.extension),
                                             exclude_id=task.id)
            if existing is not None:
                return existing
            if not task.id:
                task.id = uuid.uuid4().hex[:12]
            if not task.created_at:
                task.created_at = _now()
            if not task.priority:
                task.priority = max((t.priority for t in self._tasks.values()), default=0) + 1
            task.updated_at = _now()
            # 全局暂停期间新加入的任务保持暂停，继续时一起开始
            if self._paused and task.status == TaskStatus.WAITING.value:
                task.status = TaskStatus.PAUSED.value
                task.pause_reason = "global"
            if persist and self.db is not None:
                self.db.save_task(task.to_dict())
            self._tasks[task.id] = task
            self._cond.notify_all()
        self._emit("task_added", task)
        return task

    def get(self, task_id: str) -> Optional[DownloadTask]:
        with self._cond:
            return self._tasks.get(task_id)

    def all(self) -> List[DownloadTask]:
        with self._cond:
            return list(self._tasks.values())

    def running_ids(self) -> List[str]:
        with self._cond:
            return list(self._running)

    def is_paused(self) -> bool:
        with self._cond:
            return self._paused

    def update(self, task_id: str, *, persist: bool = True, **fields) -> Optional[DownloadTask]:
        with self._cond:
            task = self._tasks.get(task_id)
            if task is None:
                return None
            previous = task.to_dict()
            for key, value in fields.items():
                if hasattr(task, key):
                    setattr(task, key, value)
            task.updated_at = _now()
            if persist and self.db is not None:
                try:
                    self.db.save_task(task.to_dict())
                except Exception:
                    for key, value in previous.items():
                        setattr(task, key, value)
                    raise
            self._cond.notify_all()
        self._emit("task_updated", task)
        return task

    def remove(self, task_id: str) -> bool:
        with self._cond:
            task = self._tasks.get(task_id)
            if task is None:
                return False
            if self.db is not None:
                self.db.delete_task(task_id)
            self._tasks.pop(task_id, None)
            self._running.discard(task_id)
            self._cond.notify_all()
        self._emit("task_removed", task)
        return True

    def load(self, payloads: List[Dict[str, Any]]) -> List[DownloadTask]:
        loaded = []
        for payload in payloads:
            task = DownloadTask.from_dict(payload)
            if not task.id:
                continue
            status = task.status
            if status == TaskStatus.DOWNLOADING.value:
                task.status = TaskStatus.PAUSED.value   # 退出时的未完成任务：下次继续
                task.pause_reason = "shutdown"
                task.speed = 0.0
                task.error = task.error or "程序退出时中断，可继续"
            elif status == TaskStatus.COMPLETED.value and not task.file_path:
                task.status = TaskStatus.WAITING.value
                task.completed_at = ""   # 重新排队的旧任务不应带着上次完成时间
            elif status == TaskStatus.FAILED.value and (task.error.startswith("书籍内容校验失败")
                                                        or "下载内容是网页" in task.error):
                # 内容校验失败会删除 .part；旧版本把进度留在 100%，这里归零避免误解
                task.downloaded = 0
                task.speed = 0.0
            with self._cond:
                duplicate = self.find_active_book(Book(id=task.book_id, hash=task.book_hash, extension=task.extension))
                if duplicate is not None and task.status in (TaskStatus.WAITING.value, TaskStatus.PAUSED.value):
                    task.status = TaskStatus.CANCELLED.value
                    task.error = "重复任务，已保留队列中的任务 %s" % duplicate.id
                self._tasks[task.id] = task
            if self.db is not None:
                self.db.save_task(task.to_dict())
            loaded.append(task)
        return loaded

    # —— 调度原语 ——

    def _next_waiting_locked(self) -> Optional[DownloadTask]:
        for task in sorted(self._tasks.values(), key=lambda item: item.priority):
            if task.status == TaskStatus.WAITING.value and task.id not in self._running and task.retry_at <= time.time():
                return task
        return None

    def claim_waiting(self, stop_event: threading.Event) -> Optional[DownloadTask]:
        """阻塞直到有可领取的任务；被暂停/停止时返回 None。"""
        with self._cond:
            while True:
                if stop_event.is_set():
                    return None
                if not self._paused:
                    task = self._next_waiting_locked()
                    if task is not None:
                        task.status = TaskStatus.DOWNLOADING.value
                        task.updated_at = _now()
                        self._running.add(task.id)
                        if self.db is not None:
                            self.db.save_task(task.to_dict())
                        self._emit("task_updated", task)
                        return task
                self._cond.wait(0.4)
                if self._next_waiting_locked() is None:
                    return None

    def release(self, task_id: str) -> None:
        with self._cond:
            self._running.discard(task_id)

    def pause_all(self) -> None:
        with self._cond:
            self._paused = True
            for task in self._tasks.values():
                if task.status == TaskStatus.WAITING.value:
                    task.status = TaskStatus.PAUSED.value
                    task.pause_reason = "global"
                    task.updated_at = _now()
                    if self.db is not None:
                        self.db.save_task(task.to_dict())
                    self._emit("task_updated", task)
            self._cond.notify_all()

    def resume_all(self, *, automatic: bool = False) -> None:
        with self._cond:
            self._paused = False
            for task in self._tasks.values():
                if task.status == TaskStatus.PAUSED.value and (not automatic or task.pause_reason == "shutdown"):
                    task.status = TaskStatus.WAITING.value
                    task.pause_reason = ""
                    task.error = ""
                    task.updated_at = _now()
                    if self.db is not None:
                        self.db.save_task(task.to_dict())
                    self._emit("task_updated", task)
            self._cond.notify_all()

    def clear_finished(self) -> int:
        with self._cond:
            ids = [t.id for t in self._tasks.values()
                   if t.status in (TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value, TaskStatus.SKIPPED.value)]
            for task_id in ids:
                self._tasks.pop(task_id, None)
            self._cond.notify_all()
        for task_id in ids:
            if self.db is not None:
                self.db.delete_task(task_id)
        return len(ids)

    def archive_finished(self, cutoff: str) -> List[str]:
        """移出“完成时间早于 cutoff”的已完成 / 已取消 / 已跳过任务，返回被移出的任务 ID。

        cutoff 为 "YYYY-MM-DD HH:MM:SS"（与任务时间戳同格式，可直接按字符串比较）。
        只动队列与任务表：下载历史、书库与文件都不受影响；“记录待修复”的任务不会被移出。
        """
        finished = (TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value, TaskStatus.SKIPPED.value)
        with self._cond:
            ids = [t.id for t in self._tasks.values()
                   if t.status in finished and (t.completed_at or t.updated_at or t.created_at or "9999") < cutoff]
            for task_id in ids:
                self._tasks.pop(task_id, None)
            self._cond.notify_all()
        for task_id in ids:
            if self.db is not None:
                self.db.delete_task(task_id)
        return ids

    def clear_failed(self) -> int:
        """清空失败记录（不影响已完成/取消的任务与已下载文件、历史记录）。"""
        with self._cond:
            ids = [t.id for t in self._tasks.values() if t.status == TaskStatus.FAILED.value]
            for task_id in ids:
                self._tasks.pop(task_id, None)
            self._cond.notify_all()
        for task_id in ids:
            if self.db is not None:
                self.db.delete_task(task_id)
        return len(ids)


class DownloadManager(DownloadControlsMixin):
    """下载编排：worker 池 + 账户调度 + 记账。"""

    def __init__(self, *, accounts, db=None, settings_provider: Optional[Callable[[], Settings]] = None,
                 event_sink: Optional[Callable[[str, Dict[str, Any]], None]] = None) -> None:
        self.accounts = accounts
        self.db = db
        self._settings_provider = settings_provider or (lambda: Settings())
        self.event_sink = event_sink
        self.queue = DownloadQueue(db=db, event_sink=event_sink)
        self._stop = threading.Event()
        self._workers: List[threading.Thread] = []
        self._worker_lock = threading.RLock()
        self._cancel_events: Dict[str, threading.Event] = {}
        self._pause_events: Dict[str, threading.Event] = {}
        self._tried_accounts: Dict[str, List[str]] = {}
        # 下载节点故障后“下一次尽量换个账户”：软排除，没有其它账户时仍用原账户
        self._avoid_accounts: Dict[str, str] = {}
        self._target_workers = 1
        self._next_serial = 0
        self._active_worker_serials = set()
        # 全局限速：多个 worker 共享同一个令牌桶；设置变化时在 apply_settings 里同步
        from ..ratelimit import SpeedLimiter
        self.limiter = SpeedLimiter(getattr(self.settings, "speed_limit_kbps", 0))

    # —— 生命周期 ——

    @property
    def settings(self) -> Settings:
        return self._settings_provider()

    def start(self) -> None:
        if self._stop.is_set() and any(w.is_alive() for w in self._workers):
            raise RuntimeError("下载线程尚未退出，请等待后再启动")
        self._stop.clear()
        self.apply_settings()

    def stop(self, *, timeout: float = 8.0) -> None:
        self._stop.set()
        for event in list(self._cancel_events.values()):
            event.set()
        with self.queue._cond:
            for task in self.queue.all():
                if task.status == TaskStatus.DOWNLOADING.value:
                    self.queue.update(task.id, status=TaskStatus.PAUSED.value, pause_reason='shutdown', speed=0.0)
            self.queue._cond.notify_all()
        for worker in list(self._workers):
            worker.join(timeout=timeout / max(1, len(self._workers)) if self._workers else timeout)
        with self._worker_lock:
            self._workers = [worker for worker in self._workers if worker.is_alive()]
        log.info("下载管理器已停止")

    def apply_settings(self) -> None:
        """按设置调整 worker 数量（默认 1，最多 3）与全局限速。"""

        wanted = max(1, min(3, int(self.settings.max_concurrent or 1)))
        # 限速在运行中改变也要立刻生效，不必重启任务
        limiter = getattr(self, "limiter", None)
        if limiter is not None:
            limiter.set_limit(getattr(self.settings, "speed_limit_kbps", 0))
        with self._worker_lock:
            if self._stop.is_set():
                return
            self._jobs: List[Tuple[int, threading.Thread]] = getattr(self, "_jobs", [])
            self._jobs = [(serial, w) for serial, w in self._jobs if w.is_alive()]
            self._workers = [w for _s, w in self._jobs]
            self._target_workers = wanted
            self._active_worker_serials = {serial for serial, _ in self._jobs[:wanted]}
            while len(self._active_worker_serials) < wanted:
                serial = self._next_serial
                self._next_serial += 1
                worker = threading.Thread(target=self._worker_loop, args=(serial,),
                                          name="zlib-dl-%d" % serial, daemon=True)
                self._active_worker_serials.add(serial)
                worker.start()
                self._jobs.append((serial, worker))
            self._workers = [w for _s, w in self._jobs]

    def running_workers(self) -> int:
        with self._worker_lock:
            return len([w for w in self._workers if w.is_alive()])

    # —— 任务创建 ——

    def prepare_task(self, book: Book, *, source: str = "search") -> DownloadTask:
        if str(book.id).startswith('local:'):
            raise ValueError('本地导入书目没有网站下载版本；请使用打开文件或预览')
        task = DownloadTask(
            id=uuid.uuid4().hex[:12],
            book_id=book.id,
            book_hash=book.hash,
            requested_book_id=book.id,
            requested_book_hash=book.hash,
            requested_extension=book.extension,
            title=book.title,
            author=book.author,
            language=book.language,
            language_classified=book.language_classified,
            extension=book.extension,
            filesize=book.filesize,
            md5=book.md5,
            publisher=book.publisher,
            isbn=str(getattr(book, "isbn", "") or ""),
            year=str(book.year or ""),
            total=book.filesize,
            source=source,
            cover=book.cover,
            # 新后端的书只有卡片自带的 /dl/{token} 能下载（hash 是 32 位 termshash，EAPI 不认），
            # 必须随任务存下来，否则重建 Book 时丢了这个入口就下不了。
            download_url=book.download_url,
            download_mode=self.settings.download_mode,
            status=TaskStatus.WAITING.value,
            created_at=_now(),
        )
        return task

    def add_book(self, book: Book, *, source: str = "search", force: bool = False,
                 check_duplicate: bool = True, download_mode: str = "", batch_id: str = "", planned: bool = False) -> Tuple[DownloadTask, Optional[Dict[str, Any]]]:
        """加入队列。返回 (任务, 重复记录)。重复且 force=False 时不入队，由界面询问用户。"""
        task = self.prepare_task(book, source=source)
        task.force_download = force
        task.download_mode = download_mode if download_mode in config.DOWNLOAD_MODES else task.download_mode
        task.batch_id = batch_id
        if planned:
            task.status = TaskStatus.PLANNED.value
        with self.queue._cond:
            existing = self.queue.find_active_book(book)
            if existing is not None:
                return existing, {"duplicate_kind": "queued", "task_id": existing.id,
                                  "title": existing.title, "status": existing.status}
            check_record = check_duplicate and (task.download_mode == "selected" or book.extension.lower().lstrip(".") == "epub")
            duplicate = self.db.find_download(book.id, book.hash, book.extension, exact=True) if check_record and self.db else None
            if duplicate is None and check_record:
                duplicate = self.find_saved_task(book)
            if duplicate is None and check_record and self.db is not None:
                # 同一本书常被不同用户重复上传：book_id/hash 不同但 ISBN 相同，视为已下载（评审 §4.8）
                duplicate = self.db.find_download_by_isbn(
                    getattr(book, "isbn", ""), exclude_key=(book.id, book.hash, book.extension))
            if duplicate is not None and os.path.isfile(duplicate.get("file_path") or "") and not force:
                return task, duplicate
            self.queue.add(task)
        log.info("加入队列：%s（%s，%s）", book.title or book.id, book.id, (book.extension or "?").upper())
        return task, None

    def add_books(self, books: List[Book], *, source: str = "search",
                  check_duplicate: bool = True) -> List[Tuple[DownloadTask, Optional[Dict[str, Any]]]]:
        return [self.add_book(book, source=source, check_duplicate=check_duplicate) for book in books]

    def enqueue(self, task: DownloadTask) -> DownloadTask:
        return self.queue.add(task)

    # —— 队列控制 ——

    def pause_all(self) -> None:
        with self.queue._cond:
            self.queue.pause_all()
            for task_id in self.queue.running_ids():
                self._pause_events.setdefault(task_id, threading.Event()).set()
                task = self.queue.get(task_id)
                if task and task.status == TaskStatus.DOWNLOADING.value:
                    self.queue.update(task_id, status=TaskStatus.PAUSED.value, pause_reason='global', speed=0.0)
        log.info("已暂停全部下载")

    def resume_all(self, *, automatic: bool = False) -> None:
        # 先清空“已试过的账户”，再唤醒 worker；否则 worker 可能在清空前领取任务，
        # 看到旧排除列表后再次把任务暂停。
        for task in self.queue.all():
            self._tried_accounts.pop(task.id, None)
            self._avoid_accounts.pop(task.id, None)
        for event in self._pause_events.values():
            event.clear()
        self.queue.resume_all(automatic=automatic)
        log.info("已继续全部下载")

    def cancel(self, task_id: str) -> None:
        with self.queue._cond:
            task = self.queue.get(task_id)
            if task is None:
                return
            self._cancel_events.setdefault(task_id, threading.Event()).set()
            if task.status in (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.PAUSED.value,
                              TaskStatus.WAITING_ACCOUNT.value, TaskStatus.WAITING_QUOTA.value, TaskStatus.WAITING_NETWORK.value):
                self.queue.update(task_id, status=TaskStatus.CANCELLED.value, speed=0.0)
        log.info("取消任务：%s", task.title or task_id)

    def remove(self, task_id: str) -> bool:
        with self.queue._cond:
            task = self.queue.get(task_id)
            if task is None:
                return False
            running = task_id in self.queue._running
            self.cancel(task_id)
            removed = self.queue.remove(task_id)
            if not running:
                self._forget_task_controls(task_id)
        if removed and task.status == TaskStatus.RECORD_PENDING.value:
            from ..record_recovery import remove
            remove(task)
        return removed

    def _forget_task_controls(self, task_id):
        self._cancel_events.pop(task_id, None)
        self._pause_events.pop(task_id, None)
        self._tried_accounts.pop(task_id, None)
        self._avoid_accounts.pop(task_id, None)

    def retry_failed(self, task_ids=None) -> int:
        count = 0
        for task in self.queue.all():
            if task.status == TaskStatus.FAILED.value and (task_ids is None or task.id in task_ids):
                self._tried_accounts.pop(task.id, None)
                self._avoid_accounts.pop(task.id, None)
                self._cancel_events.pop(task.id, None)
                self._pause_events.pop(task.id, None)
                self.queue.update(task.id, status=TaskStatus.WAITING.value, error="", retries=0,
                                  speed=0.0, retry_at=0.0, error_kind="")
                count += 1
        if count:
            log.info("重新加入 %d 个失败任务", count)
        return count

    def clear_finished(self) -> int:
        return self.queue.clear_finished()

    def archive_finished(self, days: int, *, now=None) -> int:
        """自动归档：已完成超过 days 天的任务移出队列（下载历史保留）。days <= 0 时不做任何事。"""
        if days <= 0:
            return 0
        from datetime import datetime, timedelta
        cutoff = ((now or datetime.now()) - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")
        ids = self.queue.archive_finished(cutoff)
        if ids:
            log.info("自动归档：%d 个完成超过 %d 天的任务已移出队列（下载历史保留）", len(ids), days)
        return len(ids)

    def clear_failed(self) -> int:
        """清空失败记录：失败原因分类统计随之清零，已下载文件与历史记录不受影响。"""
        count = self.queue.clear_failed()
        if count:
            log.info("清空 %d 条失败任务记录", count)
        return count

    def find_saved_task(self, book: Book):
        key = self.queue._book_key(book.id, book.hash, book.extension)
        for task in self.queue.all():
            if task.status not in (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value):
                continue
            if key == self.queue._book_key(task.book_id, task.book_hash, task.extension) and os.path.isfile(task.file_path):
                data = task.to_dict()
                data["record_pending"] = task.status == TaskStatus.RECORD_PENDING.value
                return data
        return None

    def _record_file(self, task):
        if self.db is None:
            return
        self.db.record_download(
            book_id=task.book_id, book_hash=task.book_hash, extension=task.extension,
            title=task.title, author=task.author, language=task.language,
            language_classified=getattr(task, "language_classified", ""),
            filesize=task.downloaded or task.filesize, file_path=task.file_path,
            account_id=task.account_id, account_name=task.account_name, task_id=task.id, cover=task.cover,
            isbn=getattr(task, "isbn", ""), publisher=getattr(task, "publisher", ""),
            year=getattr(task, "year", ""))

    def repair_records(self, task_ids=None):
        wanted = set(task_ids) if task_ids else None
        repaired, failures = 0, []
        with self.queue._cond:
            for task in self.queue.all():
                if task.status != TaskStatus.RECORD_PENDING.value or (wanted is not None and task.id not in wanted):
                    continue
                try:
                    if not os.path.isfile(task.file_path) or os.path.getsize(task.file_path) != task.downloaded:
                        raise ValueError("已保存的文件缺失或大小改变，请先重新定位文件")
                    self._record_file(task)
                    self.queue.update(task.id, status=TaskStatus.COMPLETED.value, error="",
                                      completed_at=task.completed_at or _now())
                    from ..record_recovery import remove
                    remove(task)
                    repaired += 1
                except Exception as exc:
                    self.queue.update(task.id, persist=False, status=TaskStatus.RECORD_PENDING.value,
                                      error="记录修复失败：%s" % exc)
                    failures.append({"task_id": task.id, "error": str(exc)})
        return {"repaired": repaired, "failures": failures}

    def recover_records(self):
        from ..record_recovery import load
        directories = {self.settings.download_dir or config.default_download_dir()}
        directories.update(os.path.dirname(task.file_path) for task in self.queue.all() if task.file_path)
        for directory in directories:
            for task in load(directory):
                if self.queue.get(task.id):
                    self.queue.update(task.id, **{key: value for key, value in task.to_dict().items() if key != "id"})
                else:
                    self.queue.add(task)

    def _save_record_recovery(self, task):
        from ..record_recovery import save
        try:
            save(task)
        except Exception as exc:
            task.error += "；恢复文件也无法写入，请保留成品并检查磁盘或目录权限"
            log.warning("写入下载记录恢复文件失败：%s", exc)

    def undo_batch(self, batch_id):
        cancelled = []
        with self.queue._cond:
            for task in self.queue.all():
                if (task.batch_id == batch_id and task.status in (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.PAUSED.value)
                        and task.id not in self.queue._running and not task.downloaded and not task.part_path
                        and not task.has_started):
                    self.queue.update(task.id, status=TaskStatus.CANCELLED.value, error="已撤销本批尚未开始的任务")
                    cancelled.append(task.id)
        return cancelled

    # —— worker ——

    def _worker_loop(self, serial: int) -> None:
        while not self._stop.is_set():
            self.wake_conditions()
            with self._worker_lock:
                if serial not in self._active_worker_serials:
                    return
            try:
                task = self.queue.claim_waiting(self._stop)
            except Exception as exc:  # noqa: BLE001 - 领取失败不能让 worker 静默死亡
                log.error("领取任务失败：%s", exc)
                if self._stop.is_set():
                    return
                time.sleep(0.5)
                continue
            if task is None:
                if not self._stop.is_set():
                    continue
                return
            try:
                self._run_task(task)
            except Exception as exc:  # noqa: BLE001 - worker 绝不能死
                log.error("任务 %s 出现未预期错误：%s", task.id, exc)
                try:
                    self.queue.update(task.id, status=TaskStatus.FAILED.value,
                        error=error_kinds.friendly_message(exc), error_kind=error_kinds.classify(exc), speed=0.0)
                except Exception:
                    self.queue.update(task.id, persist=False, status=TaskStatus.FAILED.value,
                        error="本地记录无法写入，请检查磁盘空间和数据目录权限", error_kind="local", speed=0.0)
            finally:
                self.queue.release(task.id)
                if self.queue.get(task.id) is None:
                    self._forget_task_controls(task.id)

    def _emit_progress(self, task: DownloadTask, force: bool = False) -> None:
        if self.event_sink is None:
            return
        try:
            self.event_sink("task_progress", {"task": task.to_dict()})
        except Exception:
            pass

    def _progress_callback(self, task: DownloadTask):
        last_emit = [0.0]
        last_persist = [0.0]
        pause_event = self._pause_events[task.id]
        cancel_event = self._cancel_events[task.id]

        def callback(downloaded: int, total: int, speed: float) -> None:
            persist = None
            with self.queue._cond:
                if self.queue.get(task.id) is not task or cancel_event.is_set():
                    raise DownloadCancelledError('任务已取消或移出队列')
                if self._stop.is_set():
                    raise DownloadCancelledError("程序退出")
                if pause_event.is_set():
                    raise DownloadCancelledError("暂停")
                now = time.monotonic()
                task.downloaded = int(downloaded or 0)
                if total:
                    task.total = int(total)
                task.speed = float(speed or 0.0)
                if now - last_emit[0] >= 0.5:
                    last_emit[0] = now
                    self._emit_progress(task)
                if now - last_persist[0] >= 5.0:
                    last_persist[0] = now
                    persist = (task.downloaded, task.total, task.speed)
            # 磁盘写入放在队列锁之外：杀毒软件拖慢 SQLite 提交时，界面线程读取队列不会被卡住。
            if persist is not None and self.db is not None:
                try:
                    self.db.save_progress(task.id, *persist)
                except Exception as exc:  # noqa: BLE001 - 进度只是断点提示，写失败不影响下载
                    log.debug("保存下载进度失败：%s", exc)

        return callback

    @with_task_logging
    def _run_task(self, task: DownloadTask) -> None:
        with self.queue._cond:
            if self.queue.get(task.id) is not task:
                return
            self._cancel_events.setdefault(task.id, threading.Event())
            self._pause_events.setdefault(task.id, threading.Event())
            if self._cancel_events[task.id].is_set():
                self.queue.update(task.id, status=TaskStatus.CANCELLED.value, speed=0.0)
                return
            if task.status in (TaskStatus.PAUSED.value, TaskStatus.CANCELLED.value, TaskStatus.PLANNED.value):
                return
        tried = self._tried_accounts.setdefault(task.id, [])
        avoid = self._avoid_accounts.get(task.id, "")
        account = None
        if avoid:
            # 上次是下载节点故障：先试其它账户（拿到的是另一条下载链接/节点）
            account = self.accounts.reserve_available_account(task.id, exclude=list(tried) + [avoid])
        if account is None:
            account = self.accounts.reserve_available_account(task.id, exclude=tried,
                preferred_id=task.account_id if task.error_kind in ("network", "incomplete") else "")
        if account is None:
            enabled = self.accounts.enabled_accounts()
            quota = enabled and all(a.record.downloads_remaining == 0 or a.status == AccountStatus.QUOTA_EXHAUSTED for a in enabled)
            network = enabled and all(a.status == AccountStatus.NETWORK_ERROR for a in enabled)
            status = TaskStatus.WAITING_QUOTA if quota else (TaskStatus.WAITING_NETWORK if network else TaskStatus.WAITING_ACCOUNT)
            with self.queue._cond:
                if task.status not in (TaskStatus.PAUSED.value, TaskStatus.CANCELLED.value):
                    self.queue.update(task.id, status=status.value, retry_at=time.time() + 60 if network else 0.0,
                        speed=0.0, error="今日额度已用完：次日 0:00 恢复，届时自动继续" if quota else (
                            "等待网络恢复；也可手动继续" if network else "等待可用账户：请登录、刷新状态，或等待当前任务完成"))
            return
        try:
            with account.lock:
                return self._run_with_account(task, account)
        finally:
            self.accounts.release_reservation(task.id)

    def _run_with_account(self, task, account):
        settings = self.settings
        transfer_started = False
        with self.queue._cond:
            if self.queue.get(task.id) is not task:
                return
            if self._cancel_events[task.id].is_set():
                self.queue.update(task.id, status=TaskStatus.CANCELLED.value, speed=0.0)
                return
            if self._pause_events[task.id].is_set():
                return

        self._safe_mark_used(account)
        task.account_id = account.record.id
        task.account_name = account.display_name
        self.queue.update(task.id, status=TaskStatus.DOWNLOADING.value, error="", speed=0.0,
                          has_started=True,
                          account_id=account.record.id, account_name=account.display_name)
        log.info("使用账户：%s 下载「%s」", account.display_name, task.title or task.book_id)

        book = Book(id=task.book_id, hash=task.book_hash, title=task.title, author=task.author,
                    language=task.language, extension=task.extension, filesize=task.filesize,
                    download_url=task.download_url,
                    md5=task.md5 if (task.book_id, task.book_hash) == (
                        task.requested_book_id or task.book_id, task.requested_book_hash or task.book_hash) else "")
        try:
            client = self.accounts.client_for(account)
            # 首选格式：多版本时按用户偏好挑一个
            mode = task.download_mode if task.download_mode in config.DOWNLOAD_MODES else "prefer"
            preference = ["EPUB"] + [p for p in settings.format_preference or () if str(p).upper() != "EPUB"]
            if mode == "epub_only":
                preference = ["EPUB"]
            # 网页版书目（卡片 /dl/{token}）没有多格式接口，硬查只会白拿一个 Invalid hash，
            # 直接用卡片上标注的版本下载。
            web_entry = config.WEB_DOWNLOAD_PREFIX in str(task.download_url or "")
            if (mode != "selected" and not web_entry
                    and not (mode == "epub_only" and task.extension.lower() == "epub")):
                chosen = client.choose_format(task.book_id, task.book_hash, preference,
                                              fallback_extension=task.extension)
                if chosen.id and chosen.hash and (chosen.id, chosen.hash, chosen.extension) != (
                        task.book_id, task.book_hash, task.extension):
                    log.info("「%s」按首选格式选择 %s 版本（%s）", task.title, chosen.extension.upper(),
                             chosen.filesize_string or chosen.filesize)
                    book = Book(id=chosen.id, hash=chosen.hash, title=task.title, author=task.author,
                                language=task.language, extension=chosen.extension or task.extension,
                                filesize=chosen.filesize)
            if mode == "epub_only" and book.extension.lower().lstrip(".") != "epub":
                self.queue.update(task.id, status=TaskStatus.SKIPPED.value,
                                  error="仅 EPUB：未找到可用的 EPUB 版本，已跳过", speed=0.0)
                return

            # 两个不同版本可能按偏好解析为同一版本；解析后再次原子预约。
            with self.queue._cond:
                if not task.requested_book_id:
                    self.queue.update(task.id, requested_book_id=task.book_id,
                                      requested_book_hash=task.book_hash, requested_extension=task.extension)
                existing = self.queue.find_active_book(book, exclude_id=task.id)
                duplicate = self.db.find_download(book.id, book.hash, book.extension, exact=True) if self.db else None
                duplicate = duplicate or self.find_saved_task(book)
                if existing is not None or (duplicate and not task.force_download and os.path.isfile(duplicate.get("file_path") or "")):
                    reason = "该版本已在队列中（%s），已跳过重复任务" % existing.id if existing else "该版本本地文件已存在，已跳过重复任务"
                    self.queue.update(task.id, status=TaskStatus.CANCELLED.value, speed=0.0, error=reason)
                    log.info("跳过重复下载：%s", task.title or task.book_id)
                    return
                changed = (book.id, book.hash, book.extension) != (task.book_id, task.book_hash, task.extension)
                self.queue.update(task.id, book_id=book.id, book_hash=book.hash, extension=book.extension,
                                  filesize=book.filesize, total=book.filesize or task.total,
                                  # 换了版本，卡片上的 /dl/{token} 就作废了
                                  download_url="" if changed else task.download_url,
                                  downloaded=0 if changed else task.downloaded)

            log.info("开始下载：%s", task.title or task.book_id)
            if self.queue.get(task.id) is not task:
                return
            target_dir, filename = self._target_location(task, book, settings)
            transfer_started = True
            result = client.download(
                book, target_dir, filename=filename,
                progress=self._progress_callback(task),
                cancel_event=self._cancel_events[task.id],
                resume=bool(settings.resume_enabled),
                max_retries=0,  # 任务级预算统一由下载管理器控制。
                transfer_id=task.id,
                on_part_ready=lambda path: self.queue.update(task.id, part_path=path),
                required_extension="epub" if mode == "epub_only" else "",
                limiter=self.limiter,
            )
        except DownloadCancelledError:
            if self.queue.get(task.id) is not task:
                return
            if self._stop.is_set():
                self.queue.update(task.id, status=TaskStatus.PAUSED.value, pause_reason="shutdown", speed=0.0)
            elif self._cancel_events[task.id].is_set():
                self.queue.update(task.id, status=TaskStatus.CANCELLED.value, speed=0.0)
                log.info("任务已取消：%s", task.title or task.id)
            else:
                # 暂停后立即继续时，旧请求退出不能覆盖新的继续意图。
                if self._pause_events[task.id].is_set():
                    self.queue.update(task.id, status=TaskStatus.PAUSED.value, speed=0.0)
                    log.info("任务已暂停（断点保留）：%s", task.title or task.id)
                else:
                    self.queue.update(task.id, status=TaskStatus.WAITING.value, speed=0.0)
            return
        except ZlibError as exc:
            self._handle_task_error(task, account, exc, transfer_started=transfer_started)
            return

        file_path = result.path
        with self.queue._cond:
            if self.queue.get(task.id) is not task:
                return
            task.file_path, task.downloaded = file_path, result.size
            task.extension = os.path.splitext(getattr(result, "filename", "") or file_path)[1].lstrip(".").lower() or task.extension
            status, error = TaskStatus.COMPLETED.value, str(getattr(result, "warning", "") or "")
            try:
                self._record_file(task)
            except Exception as exc:
                status = TaskStatus.RECORD_PENDING.value
                error = "文件已保存，记录待修复：%s；点击“修复记录”可重试，无需重新下载" % exc
                log.warning("写入下载历史失败，文件已保存：%s", exc)
            # 与入队检测共用队列锁，避免完成状态和记录之间的重复入队窗口。
            task.status, task.error = status, error
            if status == TaskStatus.COMPLETED.value:
                task.completed_at = task.completed_at or _now()
            if status == TaskStatus.RECORD_PENDING.value:
                self._save_record_recovery(task)
            try:
                self.queue.update(task.id, status=task.status, speed=0.0,
                                  downloaded=result.size, total=result.size or task.total,
                                  file_path=file_path, extension=task.extension, error=task.error,
                                  completed_at=task.completed_at)
            except Exception as exc:
                task.status = TaskStatus.RECORD_PENDING.value
                task.error = "文件已保存，任务记录待修复：%s" % exc
                self._save_record_recovery(task)
                self.queue.update(task.id, status=task.status, error=task.error, persist=False)
        try:
            self.accounts.mark_download_success(account)
        except Exception as exc:  # noqa: BLE001 - 记账失败不影响下载结果
            log.warning("更新账户额度失败：%s", exc)
        log.info("下载完成：%s → %s", task.title or task.id, file_path)
        self._start_post_action(task, file_path, settings)
        self.start_quality_check(file_path)
        if self.db is not None:
            try:
                self.db.prune_tasks()
            except Exception as exc:
                log.warning("清理旧任务记录失败：%s", exc)

    def start_quality_check(self, file_path: str, *, record_id: int = 0, on_done=None) -> bool:
        """EPUB 底本质量检查（目录、封面、注释、简繁、扫描版）：后台线程执行，结果写进书库。"""
        if self.db is None or not str(file_path).lower().endswith(".epub") or not os.path.isfile(file_path):
            return False

        def work():
            from ..epub_quality import analyze_epub, dumps
            try:
                result = analyze_epub(file_path)
            except Exception as exc:  # noqa: BLE001 - 检查失败只记一笔，不影响下载
                result = {"error": str(exc)[:200], "labels": []}
                log.debug("底本质量检查失败：%s（%s）", file_path, exc)
            text = dumps(result)
            try:
                if record_id:
                    self.db.set_quality(record_id, text)
                else:
                    self.db.set_quality_for_file(file_path, text)
            except Exception as exc:  # noqa: BLE001
                log.debug("写入底本质量失败：%s", exc)
            if on_done is not None:
                on_done(file_path, result)
        threading.Thread(target=work, name="zlib-quality", daemon=True).start()
        return True

    def _start_post_action(self, task, file_path, settings) -> None:
        """下载完成后的 Calibre / 自定义命令：独立线程执行，不占用下载 worker。"""
        if getattr(settings, "after_download_action", "none") == "none" or not os.path.isfile(file_path):
            return
        snapshot = DownloadTask.from_dict(task.to_dict())

        def work():
            from ..post_actions import run
            ok, message = run(settings, snapshot, file_path)
            (log.info if ok else log.warning)("下载后动作「%s」：%s", snapshot.title or snapshot.id, message)
            sink = self.event_sink
            if sink is not None:
                try:
                    sink("async", {"handler": "_post_action_done",
                                   "data": {"ok": ok, "message": message, "title": snapshot.title}})
                except Exception:
                    pass
        threading.Thread(target=work, daemon=True, name="zlib-post-%s" % task.id).start()

    def _safe_mark_used(self, account) -> bool:
        try:
            self.accounts.mark_used(account)
            return True
        except Exception as exc:  # noqa: BLE001 - 写盘失败不影响下载
            log.warning("记录账户使用时间失败：%s", exc)
            return False

    @staticmethod
    def _target_location(task, book, settings):
        """按命名模板得到（保存目录, 文件名主干）；模板为空时沿用网站文件名。"""
        base = settings.download_dir or config.default_download_dir()
        template = getattr(settings, "filename_template", "") or ""
        if not template:
            return base, ""
        from ..naming import book_fields, render
        try:
            fields = book_fields(title=task.title or book.title, author=task.author or book.author,
                                 publisher=task.publisher, year=task.year, language=task.language,
                                 extension=book.extension or task.extension, id=book.id)
            folders, stem = render(template, fields)
        except ValueError as exc:
            log.warning("命名模板无效，改用网站文件名：%s", exc)
            return base, ""
        return os.path.join(base, *folders), stem

    def _has_alternative_account(self, task: DownloadTask, account) -> bool:
        """除当前账户和已试过的账户外，是否还有能下载的账户（只读判断，不预约）。"""
        skip = set(self._tried_accounts.get(task.id, [])) | {account.record.id}
        try:
            candidates = self.accounts.enabled_accounts()
        except Exception:  # noqa: BLE001 - 判断失败就当没有，保持原账户
            return False
        return any(a.record.id not in skip and a.has_session and a.quota_available
                   and a.status in (AccountStatus.OK, AccountStatus.NETWORK_ERROR) for a in candidates)

    def _handle_task_error(self, task: DownloadTask, account, exc: ZlibError,
                           *, transfer_started: bool = False) -> None:
        with self.queue._cond:
            if self.queue.get(task.id) is not task:
                return
            if self._stop.is_set():
                self.queue.update(task.id, status=TaskStatus.PAUSED.value, pause_reason='shutdown', speed=0.0)
                return
            if self._cancel_events.get(task.id) and self._cancel_events[task.id].is_set():
                self.queue.update(task.id, status=TaskStatus.CANCELLED.value, speed=0.0)
                return
            if self._pause_events.get(task.id) and self._pause_events[task.id].is_set():
                self.queue.update(task.id, status=TaskStatus.PAUSED.value, speed=0.0)
                return
        settings = self.settings
        kind = error_kinds.classify(exc)
        message = error_kinds.friendly_message(exc)
        task.error_kind = kind
        task.error = message
        log.warning("任务「%s」出错（%s）：%s", task.title or task.id, kind, message)
        if transfer_started or task.downloaded > 0 or task.part_path:
            # 传输阶段真实失败：回写该域名的下载能力健康（代理故障只记诊断）。
            self.accounts.mark_download_failure(account, exc)

        node_fault = isinstance(exc, MissingLinkError) or (
            isinstance(exc, HTTPStatusError) and exc.status_code in config.CLOUDFLARE_STATUS)
        alternative = False
        if node_fault:
            alternative = self._has_alternative_account(task, account)
            if alternative:
                self._avoid_accounts[task.id] = account.record.id
            else:
                self._avoid_accounts.pop(task.id, None)

        if isinstance(exc, MissingLinkError):
            budget = max(1, min(settings.max_retries or MISSING_LINK_RETRIES, MISSING_LINK_RETRIES))
            if task.retries < budget:
                task.retries += 1
                delay = NODE_SWITCH_DELAY if alternative else retry_delay(task.retries, base=20.0, cap=120.0)
                message = "服务端未返回下载链接，%s（第 %d 次）" % (
                    "换个账户重新获取" if alternative else "约 %d 秒后重新获取" % int(delay), task.retries)
                log.info("任务「%s」%s", task.title or task.id, message)
                self.queue.update(task.id, status=TaskStatus.WAITING_NETWORK.value, error=message,
                                  retries=task.retries, speed=0.0, retry_at=time.time() + delay)
                return
            self.queue.update(task.id, status=TaskStatus.FAILED.value, speed=0.0,
                              error="服务端多次未返回下载链接：该文件可能暂不可用，可稍后在队列中右键重试")
            return

        if kind in ("network", "incomplete"):
            # 网站端临时故障（Cloudflare 52x、网关错误、限流）往往持续几分钟：间隔拉长、至少重试 5 次
            server = isinstance(exc, HTTPStatusError)
            budget = max(settings.max_retries, SERVER_MIN_RETRIES) if server else settings.max_retries
            if task.retries < budget and getattr(exc, "retryable", True):
                task.retries += 1
                delay = retry_delay(task.retries, base=config.SERVER_RETRY_BASE, cap=config.SERVER_RETRY_MAX) \
                    if server else retry_delay(task.retries)
                if node_fault and alternative and task.retries <= 2:
                    # 换账户等于换下载节点：头两次快速换，之后仍按服务端故障的长间隔退避
                    delay = min(delay, NODE_SWITCH_DELAY)
                if server:
                    message = "%s（第 %d 次，%s约 %d 秒后重试）" % (
                        message, task.retries, "换账户/下载节点，" if alternative else "", int(delay))
                self.queue.update(task.id, status=TaskStatus.WAITING_NETWORK.value, error=message,
                                  retries=task.retries, speed=0.0, retry_at=time.time() + delay)
                return
            if server:
                message = "%s。已自动重试 %d 次仍未恢复，可稍后在队列中右键“重试所指失败任务”" % (
                    error_kinds.describe_status(exc.status_code), task.retries)
            self.queue.update(task.id, status=TaskStatus.FAILED.value, error=message, speed=0.0)
            return

        if kind in ("auth", "quota"):
            self.accounts.mark_error(account, exc)
            tried = self._tried_accounts.setdefault(task.id, [])
            if account.record.id not in tried:
                tried.append(account.record.id)
            switches = len(tried)
            if switches < MAX_ACCOUNT_SWITCHES:
                log.info("账户 %s 不可用，切换其它账户继续任务（已尝试 %d 个）", account.display_name, switches)
                self.queue.update(task.id, status=TaskStatus.WAITING.value, error=message,
                                  speed=0.0, retries=task.retries)
                sleep_cancelable(1.0, self._stop)
                return
            self.queue.update(task.id, status=TaskStatus.FAILED.value, error=message, speed=0.0)
            return

        if kind == "domain":
            account.set_status(AccountStatus.DOMAIN_ERROR, str(exc))
            old_domain = account.record.domain
            if task.retries < settings.max_retries:
                try:
                    # 验证通过才切换：新域名必须先通过匿名搜索探测，避免把任务送上又一个坏域名
                    new_domain = self.accounts.switch_domain(
                        account, reason=str(exc)[:120], exclude=[old_domain])
                except Exception as switch_error:  # noqa: BLE001 - 切换失败保留原配置
                    log.warning("自动切换域名失败：%s", switch_error)
                    new_domain = ""
                if new_domain:
                    task.retries += 1
                    account.set_status(AccountStatus.OK if account.has_session else AccountStatus.NOT_LOGGED_IN)
                    log.info("账户 %s 域名切换为 %s（已验证），重试任务", account.display_name, new_domain)
                    self.queue.update(task.id, status=TaskStatus.WAITING.value, error=message, speed=0.0)
                    sleep_cancelable(1.0, self._stop)
                    return
            self.queue.update(task.id, status=TaskStatus.FAILED.value, error=message, speed=0.0)
            return

        # parse / other：不重试；内容错误会删除 .part，进度不能停在 100% 让人误以为已完成
        self.queue.update(task.id, status=TaskStatus.FAILED.value, error=message, speed=0.0,
                          downloaded=0 if isinstance(exc, DownloadContentError) else task.downloaded)
