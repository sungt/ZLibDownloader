# -*- coding: utf-8 -*-
"""豆瓣评分加载：读本地缓存 + 按需联网查询，结果回填所有书目列表。

- 缓存保存在 SQLite（douban_ratings 表）：命中缓存立即显示，不发请求；
- 每次只查一个关键词，串行 + 固定间隔；被豆瓣拒绝时进入退避，不连续重试；
- 结果按 rating_key 回填所有列表中的同一本书（搜索/收录/队列/历史/书库/刷新记录）。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from ..logs import log
from ..services.douban import DoubanBlocked, DoubanNetworkError, display_text, rating_key, remember_text

SCHEDULE_DELAY_MS = 250      # 列表刷新后合并触发
QUERY_INTERVAL = 4.0         # 两次联网查询的最小间隔（秒）：豆瓣对搜索频率较敏感，宁可慢一点
FOUND_TTL = 30 * 86400       # 有评分的缓存有效期
MISSING_TTL = 7 * 86400      # “暂无评分/没找到”的缓存有效期
BLOCKED_BACKOFF = 10 * 60    # 首次被豆瓣拒绝后的退避时间（秒）
MAX_BLOCKED_BACKOFF = 60 * 60  # 连续被拒时最长退避（秒）
ERROR_RETRY = 120            # 普通失败后的最短重试间隔（秒）
MAX_PENDING = 400            # 单轮最多挂起的查询数，避免历史上看过的整页无限堆积
LOADING_TEXT = "…"           # 正在查询/等待重试时的占位符（“没查到”显示空）
BLOCKED_PREFIX = "受限"      # 全局限流期间未查到的书显示“受限12分”：说明为什么空着、多久后继续
SLOW_AFTER_BLOCK = 30 * 60   # 限流解除后这段时间内查询间隔加倍，避免刚恢复又被限
OFFLINE_PREFIX = "暂停"      # 连不上豆瓣、整体暂停期间未查到的书显示“暂停3分”
NETWORK_PAUSE_AFTER = 3      # 连续这么多次连不上豆瓣（与书无关的网络错误），就整体暂停
NETWORK_PAUSE = 2 * 60       # 首次整体暂停时长（秒），之后逐次翻倍
MAX_NETWORK_PAUSE = 30 * 60  # 整体暂停最长时长（秒）


class DoubanRatingLoader:
    def __init__(self, app) -> None:
        self.app = app
        self.values: Dict[str, str] = {}              # 缓存键 → 显示文本
        self._pending: Dict[str, Tuple[str, str, str, str]] = {}
        self._extra: List[Tuple[Any, Any]] = []       # 临时弹窗书目表：(table, iid→book)
        self._after: Optional[str] = None
        self._fetching = False
        self._next_at = 0.0
        self._blocked_until = 0.0
        self._blocked_streak = 0
        self._slow_until = 0.0
        self._failures = 0
        self._network_streak = 0                      # 连续“连不上豆瓣”的次数（成功一次清零）
        self._pause_reason = ""                       # 整体暂停的原因：blocked 被豆瓣限流 / offline 连不上
        self._network_reason = ""                     # 最近一次连不上的短原因（如“直连：连接超时”）
        self._closed = False
        # 节流参数做成实例属性：测试可以注入很小的值，不必打补丁改模块常量，
        # 也避免“测试还没装好 mock，定时器已经按真实间隔发起请求”这种偶发失败。
        self.query_interval = QUERY_INTERVAL
        self.error_retry = ERROR_RETRY
        self.schedule_delay_ms = SCHEDULE_DELAY_MS
        self._failed_keys: Dict[str, float] = {}      # 缓存键 → 下次允许重试的时间
        self.last_error = ""                          # 最近一次失败原因，供界面提示

    # —— 对外接口 ——

    def schedule(self, delay_ms: Optional[int] = None) -> None:
        """合并短时间内的多次刷新，稍后统一收集行并补评分。"""
        self._schedule_after(self.schedule_delay_ms if delay_ms is None else delay_ms, self._run)

    def register(self, table, getter) -> None:
        """登记临时弹窗里的书目表（刷新记录/跨页清单/今日完成等）；窗口销毁后自动失效。"""
        if any(existing is table for existing, _ in self._extra):
            return
        self._extra.append((table, getter))
        self.schedule()

    def close(self) -> None:
        self._closed = True
        cancel = getattr(self.app.ctx.douban, "cancel_pending", None)
        if cancel is not None:
            cancel()
        if self._after is not None:
            try:
                self.app.root.after_cancel(self._after)
            except Exception:  # noqa: BLE001
                pass
            self._after = None

    # —— 调度 ——

    def _schedule_after(self, delay_ms: int, callback) -> None:
        if self._closed or getattr(self.app, "_closing", False) or self._after is not None:
            return
        try:
            self._after = self.app.root.after(max(1, int(delay_ms)), callback)
        except Exception:  # noqa: BLE001 - 窗口销毁期间忽略
            self._after = None

    def _wake(self) -> None:
        self._after = None
        self._pump()

    # —— 收集与回填 ——

    def _enabled(self) -> bool:
        return bool(getattr(self.app.ctx.settings, "douban_ratings", True))

    @staticmethod
    def _field(book, name: str) -> str:
        if isinstance(book, dict):
            return str(book.get(name) or "")
        return str(getattr(book, name, "") or "")

    def _row(self, table, iid, book) -> Optional[Dict[str, Any]]:
        title = self._field(book, "title")
        author = self._field(book, "author")
        key = rating_key(title, author)
        if not key:
            return None
        return {"key": key, "table": table, "iid": iid, "book": book, "title": title,
                "author": author, "isbn": self._field(book, "isbn"), "year": self._field(book, "year")}

    def _live_extra(self) -> List[Tuple[Any, Any]]:
        alive = []
        for table, getter in self._extra:
            try:
                if table.tree.winfo_exists():
                    alive.append((table, getter))
            except Exception:  # noqa: BLE001 - 窗口已销毁
                continue
        self._extra = alive
        return alive

    def _rows(self) -> List[Dict[str, Any]]:
        """当前所有列表里的书目行：主列表用 BookActions 注册的数据源，另加临时弹窗。"""
        rows: List[Dict[str, Any]] = []
        for table, getter, _source in getattr(self.app, "_book_tables", ()):
            try:
                books = getter()
            except Exception:  # noqa: BLE001
                continue
            for iid, book in books.items():
                if not table.exists(iid):
                    continue
                row = self._row(table, iid, book)
                if row is not None:
                    rows.append(row)
        for table, getter in self._live_extra():
            try:
                books = getter()
            except Exception:  # noqa: BLE001
                continue
            for iid, book in books.items():
                if not table.exists(iid):
                    continue
                row = self._row(table, iid, book)
                if row is not None:
                    rows.append(row)
        return rows

    def _visible_first(self, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        def visible(row) -> bool:
            try:
                return bool(row["table"].tree.bbox(row["iid"]))
            except Exception:  # noqa: BLE001
                return False
        return sorted(rows, key=lambda row: not visible(row))

    def blocked_minutes(self) -> int:
        """全局限流还剩多少分钟（向上取整）；未限流返回 0。"""
        remaining = self._blocked_until - time.time()
        return int(remaining // 60) + (1 if remaining % 60 else 0) if remaining > 0 else 0

    def blocked_text(self) -> str:
        minutes = self.blocked_minutes()
        prefix = OFFLINE_PREFIX if self._pause_reason == "offline" else BLOCKED_PREFIX
        return "%s%d分" % (prefix, minutes) if minutes else ""

    @staticmethod
    def is_placeholder(text: str) -> bool:
        text = str(text or "")
        return text == LOADING_TEXT or text.startswith(BLOCKED_PREFIX) or text.startswith(OFFLINE_PREFIX)

    def _pause_status(self) -> str:
        if self._pause_reason == "offline":
            return "豆瓣查询状态：连不上豆瓣（%s），约 %d 分钟后自动再试；可换“豆瓣连接方式”后点“立即重试评分查询”" % (
                self._network_reason or "网络错误", self.blocked_minutes())
        return "豆瓣查询状态：豆瓣受限，约 %d 分钟后继续（期间暂停评分查询）" % self.blocked_minutes()

    def _apply(self, rows: List[Dict[str, Any]]) -> None:
        blocked = self.blocked_text() if self._enabled() else ""
        for row in rows:
            text = self.values.get(row["key"], "")
            if not text and self._is_loading(row["key"]):
                # 查询中的书显示省略号：与“没查到”（空）区分开，用户知道还在查
                text = LOADING_TEXT
            elif not text and blocked and row["key"] not in self.values:
                # 豆瓣限流期间：空白会被当成“没有评分”，标出“受限N分”说明原因与恢复时间
                text = blocked
            book = row.get("book")
            if book is not None and hasattr(book, "douban_rating"):
                book.douban_rating = "" if self.is_placeholder(text) else text
            try:
                if row["table"].tree.set(row["iid"], "douban_rating") != text:
                    row["table"].tree.set(row["iid"], "douban_rating", text)
            except Exception:  # noqa: BLE001 - 列不存在或行已删除
                continue

    def _is_loading(self, key: str) -> bool:
        """该键是否“马上会重试”（用于显示占位符）。

        只有单本书的短期失败退避（默认 2 分钟）才显示占位符：用户知道还在查。
        全局限流退避长达 10–60 分钟，显示省略号会让人误以为在推进，保持空白更诚实。
        """
        if not self._enabled() or key in self.values:
            return False
        if time.time() < self._blocked_until:
            return False
        return key in self._pending or key in self._failed_keys

    def retry_now(self) -> None:
        """清掉普通失败的退避并立即重试（设置页“立即重试评分查询”按钮）。

        必须先把已排定的退避定时器取消：_schedule_after 遇到 _after 非空会直接返回，
        否则“立即重试”在退避期间会被静默忽略。
        """
        self._failed_keys.clear()
        self._blocked_until = 0.0
        self._blocked_streak = 0
        self._slow_until = 0.0
        self._failures = 0
        self._network_streak = 0
        self._pause_reason = ""
        self.last_error = ""
        self._next_at = 0.0
        if self._after is not None:
            try:
                self.app.root.after_cancel(self._after)
            except Exception:  # noqa: BLE001 - 窗口销毁期间忽略
                pass
            self._after = None
        self.schedule(delay_ms=1)

    # —— 主流程 ——

    def _run(self) -> None:
        self._after = None
        if self._closed or getattr(self.app, "_closing", False):
            return
        rows = self._rows()
        self._apply(rows)
        keys = {row["key"] for row in rows}
        # 只保留当前列表里的待查项，避免历史上浏览过的整页无限堆积
        self._pending = {key: query for key, query in self._pending.items() if key in keys}
        unknown: Dict[str, Dict[str, Any]] = {}
        for row in self._visible_first(rows):
            if row["key"] not in self.values:
                unknown.setdefault(row["key"], row)
        if unknown:
            now = time.time()
            cached = self.app.ctx.db.douban_ratings(list(unknown))
            fresh = {}
            for key, record in cached.items():
                ttl = FOUND_TTL if str(record.get("status") or "") == "found" else MISSING_TTL
                if now - float(record.get("fetched_at") or 0) < ttl:
                    fresh[key] = record
            if fresh:
                for key, record in fresh.items():
                    text = display_text(record)
                    self.values[key] = text
                    remember_text(key, text)
                self._apply(rows)
                hook = getattr(self.app, "_ratings_changed", None)
                if callable(hook):
                    hook()
            if self._enabled():
                for key, row in list(unknown.items())[:MAX_PENDING]:
                    if key not in self.values and key not in self._pending:
                        self._pending[key] = (row["title"], row["author"], row["isbn"], row["year"])
        self._pump()

    def _pump(self) -> None:
        if self._closed or getattr(self.app, "_closing", False) or not self._enabled() or self._fetching:
            return
        now = time.time()
        self._failed_keys = {key: when for key, when in self._failed_keys.items() if when > now}
        if now < self._blocked_until:
            # 每分钟刷新一次“受限N分”倒计时；到点后自动继续
            self._apply(self._rows())
            status = getattr(self.app, "douban_status_var", None)
            if status is not None:
                status.set(self._pause_status())
            self._schedule_after(min(self._blocked_until - now + 1, 60) * 1000, self._wake)
            return
        if self._blocked_until:
            # 刚从限流 / 暂停恢复：清掉“受限N分”“暂停N分”占位
            self._blocked_until = 0.0
            self._apply(self._rows())
            self._pause_reason = ""
        if not self._pending:
            return
        if now < self._next_at:
            self._schedule_after((self._next_at - now) * 1000 + 10, self._wake)
            return
        # 跳过还在失败退避期内的键，先查其它书；都还在等就等最近的到期时间。
        key = next((candidate for candidate in self._pending if candidate not in self._failed_keys), "")
        if not key:
            waiting = [when for candidate, when in self._failed_keys.items() if candidate in self._pending]
            wait = (min(waiting) if waiting else now) - now
            self._schedule_after(max(50, wait * 1000 + 10), self._wake)
            return
        query = self._pending.pop(key)
        title, author, isbn, year = query
        self._fetching = True
        # 限流刚解除的半小时内放慢一倍，避免一恢复就再次触发限流
        self._next_at = now + self.query_interval * (2 if now < self._slow_until else 1)
        status = getattr(self.app, "douban_status_var", None)
        if status is not None:
            status.set("豆瓣查询状态：正在查询，验证恢复时可能稍久…")

        def work():
            return self.app.ctx.douban.lookup(title, author, isbn=isbn, year=year)

        def done(rating) -> None:
            self._fetching = False
            if self._closed:
                return
            self._failures = 0
            self._blocked_streak = 0
            if self._network_streak >= NETWORK_PAUSE_AFTER:
                log.info("豆瓣已恢复连接（%s）", getattr(self.app.ctx.douban, "last_route", "") or "已连上")
            self._network_streak = 0
            self.last_error = ""
            if status is not None:
                route = getattr(self.app.ctx.douban, "last_route", "")
                status.set("豆瓣查询状态：最近查询成功" + ("（%s）" % route if route else ""))
            self._failed_keys.pop(key, None)
            self._store(key, rating)
            self._apply(self._rows())
            hook = getattr(self.app, "_ratings_changed", None)
            if callable(hook):
                hook()
            self._pump()

        def failed(exc) -> None:
            self._fetching = False
            if self._closed:
                return
            self._failures += 1
            self.last_error = str(exc)
            if status is not None:
                status.set("豆瓣查询状态："+str(exc))
            if not isinstance(exc, DoubanNetworkError):
                self._network_streak = 0
            if isinstance(exc, DoubanBlocked):
                # 限流/验证：指数退避，避免连续请求把限制拖得更长
                self._blocked_streak = min(self._blocked_streak + 1, 4)
                backoff = min(BLOCKED_BACKOFF * (2 ** (self._blocked_streak - 1)), MAX_BLOCKED_BACKOFF)
                self._blocked_until = time.time() + backoff
                self._pause_reason = "blocked"
                self._slow_until = self._blocked_until + SLOW_AFTER_BLOCK
                # 连续限流只在第一次记警告，其后记 info：日志不再被同一原因刷屏
                (log.warning if self._blocked_streak == 1 else log.info)(
                    "豆瓣评分暂时不可用：%s（%d 分钟后继续，期间暂停查询）", exc, backoff // 60)
                if status is not None:
                    status.set("豆瓣查询状态：豆瓣受限，约 %d 分钟后继续（期间暂停评分查询）" % (backoff // 60))
            elif isinstance(exc, DoubanNetworkError):
                # 连不上豆瓣与书无关：一两次当作抖动，只推迟这本书；连续几次就整体暂停并逐次加长，
                # 不再每 4 秒对着断开的网络重试（旧版一天能刷出上万行“豆瓣请求失败”）。
                self._network_streak += 1
                self._network_reason = getattr(exc, "reason", "") or str(exc)
                self._failed_keys[key] = time.time() + self.error_retry
                if self._network_streak >= NETWORK_PAUSE_AFTER:
                    level = self._network_streak - NETWORK_PAUSE_AFTER
                    pause = min(NETWORK_PAUSE * (2 ** min(level, 8)), MAX_NETWORK_PAUSE)
                    self._blocked_until = time.time() + pause
                    self._pause_reason = "offline"
                    (log.warning if level == 0 else log.info)(
                        "豆瓣评分暂停 %d 分钟：连续 %d 次连不上豆瓣（%s）", pause // 60, self._network_streak, exc)
                    if status is not None:
                        status.set(self._pause_status())
                else:
                    log.debug("豆瓣评分查询失败：%s", exc)
            else:
                log.debug("豆瓣评分查询失败：%s", exc)
                # 只推迟这本书，其它书继续查；否则一次网络抖动会让整页评分空白两分钟。
                self._failed_keys[key] = time.time() + self.error_retry
            self._pending.setdefault(key, query)   # 失败不缓存，稍后重试
            self._apply(self._rows())              # 让失败的书显示加载占位符，而不是空白
            self._pump()

        self.app.run_async(work, on_done=done, on_error=failed, name="豆瓣评分", silent_error=True)

    def _store(self, key: str, rating) -> None:
        record = {"value": rating.value, "count": rating.count, "subject_id": rating.subject_id,
                  "subject_url": rating.subject_url, "matched_title": rating.matched_title,
                  "matched_year": rating.matched_year, "status": rating.status, "fetched_at": time.time()}
        text = display_text(record)
        self.values[key] = text
        remember_text(key, text)
        try:
            self.app.ctx.db.save_douban_rating(key, **record)
        except Exception as exc:  # noqa: BLE001 - 缓存写失败不影响显示
            log.debug("豆瓣评分缓存写入失败：%s", exc)
