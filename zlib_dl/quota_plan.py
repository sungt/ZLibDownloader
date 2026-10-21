# -*- coding: utf-8 -*-
"""额度规划：所有账户今天合计还能下几本、每天大约能下几本、按当前队列预计几天下完（不依赖 Tk）。

额度按本地日期在 0:00 恢复（与 apply_daily_reset 一致）。网站没告诉剩余额度的账户，
按“每日上限 − 今日已下载”估算；连上限也不知道时按 DEFAULT_DAILY_LIMIT 估算，并在文字里标“约”。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Iterable, Optional

from .models import AccountStatus, TaskStatus

DEFAULT_DAILY_LIMIT = 10
# 还要占用额度的任务：等待、待开始、正在下载、各种条件等待、暂停（暂停的迟早也要下）
PENDING_STATUSES = frozenset({TaskStatus.WAITING.value, TaskStatus.PLANNED.value, TaskStatus.DOWNLOADING.value,
                              TaskStatus.WAITING_ACCOUNT.value, TaskStatus.WAITING_QUOTA.value,
                              TaskStatus.WAITING_NETWORK.value, TaskStatus.PAUSED.value})


@dataclass
class QuotaPlan:
    accounts: int = 0          # 参与计算的账户（启用且有登录会话）
    remaining_today: int = 0
    daily_capacity: int = 0
    pending: int = 0
    estimated: bool = False    # 有账户的额度是估算的
    days_left: int = 0         # 0 = 今天就能下完；n = 还要再等 n 天
    finish_date: Optional[date] = None

    def text(self) -> str:
        """一行说明，例：“合计今日还能下 35 本，每天约 50 本；队列 120 本，预计 3 天后（10-24）下完”。"""
        if not self.accounts:
            return "还没有可用账户，无法规划额度"
        about = "约 " if self.estimated else ""
        head = "合计今日还能下 %s%d 本，每天%s %d 本" % (about, self.remaining_today, "约" if self.estimated else "",
                                                 self.daily_capacity)
        if not self.pending:
            return head + "；队列里没有待下载的书"
        if self.days_left <= 0:
            return head + "；队列 %d 本，今天就能下完" % self.pending
        when = self.finish_date.strftime("%m-%d") if self.finish_date else ""
        return head + "；队列 %d 本，预计 %d 天后（%s）下完" % (self.pending, self.days_left, when)


    def short(self) -> str:
        """窄处用的短文字：“队列 120 本 · 约 3 天下完”。"""
        if not self.accounts or not self.pending:
            return ""
        if self.days_left < 0:
            return "队列 %d 本 · 额度不足，无法估计" % self.pending
        if self.days_left == 0:
            return "队列 %d 本 · 今天能下完" % self.pending
        return "队列 %d 本 · %s%d 天下完" % (self.pending, "约 " if self.estimated else "", self.days_left)


def plan(accounts: Iterable, tasks: Iterable, *, today: Optional[date] = None) -> QuotaPlan:
    today = today or date.today()
    result = QuotaPlan()
    for account in accounts:
        record = account.record
        if not record.enabled or not getattr(account, "has_session", False):
            continue
        # 会话失效、未登录、域名故障的账户今天指望不上；网络抖动的仍算（恢复后就能下）
        if account.status not in (AccountStatus.OK, AccountStatus.NETWORK_ERROR, AccountStatus.QUOTA_EXHAUSTED):
            continue
        result.accounts += 1
        limit = int(record.downloads_limit or 0)
        used = max(0, int(record.downloads_today or 0))
        remaining = int(record.downloads_remaining)
        if limit <= 0:
            if remaining >= 0:
                limit = used + remaining
            else:
                limit = DEFAULT_DAILY_LIMIT
                result.estimated = True
        if remaining < 0:
            remaining = max(0, limit - used)
            result.estimated = True
        if account.status == AccountStatus.QUOTA_EXHAUSTED:
            remaining = 0
        result.remaining_today += remaining
        result.daily_capacity += limit
    result.pending = sum(1 for task in tasks if task.status in PENDING_STATUSES)
    if result.pending > result.remaining_today and result.daily_capacity > 0:
        result.days_left = int(math.ceil((result.pending - result.remaining_today) / float(result.daily_capacity)))
        result.finish_date = today + timedelta(days=result.days_left)
    elif result.pending > result.remaining_today:
        result.days_left = -1
    return result
