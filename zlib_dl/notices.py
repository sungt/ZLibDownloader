# -*- coding: utf-8 -*-
"""通知中心：把散落的“下载完成 / 失败 / 额度 / 收录”提示集中成一条时间线。

设计要点：
- 纯内存环形缓冲（默认保留最近 200 条），不写数据库、不写文件：通知是过程信息，
  重启后没必要保留，也不该污染用户数据目录。
- 线程安全：下载 worker 在后台线程产生通知，界面在主线程读取。
- 未读数用于侧栏角标；界面打开通知中心即清零。
- 只记录“值得回看”的事件：完成、失败、额度耗尽、新书、程序级错误。
  进度类事件不进通知中心，否则会被刷屏。
"""
from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Callable, Dict, List, Optional

KINDS = {
    "complete": "完成",
    "failed": "失败",
    "quota": "额度",
    "newbooks": "收录",
    "watch": "关注",
    "info": "提示",
    "network": "网络",
}


@dataclass
class Notice:
    kind: str = "info"
    title: str = ""
    detail: str = ""
    at: float = field(default_factory=time.time)
    # 与下载任务关联时填 task_id，便于“点通知跳到队列里那一行”
    task_id: str = ""
    page: str = ""          # 点击通知后要跳转的页面（可空）
    read: bool = False

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)

    @property
    def kind_label(self) -> str:
        return KINDS.get(self.kind, self.kind)

    def time_text(self) -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.at))


class NotificationCenter:
    """通知环形缓冲。线程安全，所有写操作不阻塞界面。"""

    def __init__(self, *, capacity: int = 200, on_change: Optional[Callable[[], None]] = None) -> None:
        self.capacity = max(10, int(capacity))
        self._items: deque = deque(maxlen=self.capacity)
        self._lock = threading.RLock()
        self._unread = 0
        self._on_change = on_change

    # —— 写入 ——

    def add(self, kind: str, title: str, detail: str = "", *, task_id: str = "", page: str = "",
            read: bool = False) -> Notice:
        notice = Notice(kind=kind if kind in KINDS else "info", title=str(title or "").strip() or "（无标题）",
                        detail=str(detail or ""), task_id=str(task_id or ""), page=str(page or ""), read=read)
        with self._lock:
            if len(self._items) == self.capacity and not self._items[-1].read:
                self._unread -= 1
            self._items.appendleft(notice)
            if not notice.read:
                self._unread += 1
        self._notify_change()
        return notice

    def complete(self, title: str, detail: str = "", **kwargs) -> Notice:
        return self.add("complete", title, detail, page="history", **kwargs)

    def failed(self, title: str, detail: str = "", **kwargs) -> Notice:
        return self.add("failed", title, detail, page="queue", **kwargs)

    def quota(self, title: str, detail: str = "", **kwargs) -> Notice:
        return self.add("quota", title, detail, page="accounts", **kwargs)

    def newbooks(self, title: str, detail: str = "", **kwargs) -> Notice:
        return self.add("newbooks", title, detail, page="newbooks", **kwargs)

    # —— 读取 ——

    def items(self, *, kind: str = "", limit: int = 0) -> List[Notice]:
        with self._lock:
            values = list(self._items)
        if kind:
            values = [item for item in values if item.kind == kind]
        return values[:int(limit)] if limit else values

    def count(self) -> int:
        with self._lock:
            return len(self._items)

    def unread(self) -> int:
        with self._lock:
            return self._unread

    def mark_all_read(self) -> int:
        with self._lock:
            changed = self._unread
            for item in self._items:
                item.read = True
            self._unread = 0
        if changed:
            self._notify_change()
        return changed

    def clear(self) -> int:
        with self._lock:
            count = len(self._items)
            self._items.clear()
            self._unread = 0
        if count:
            self._notify_change()
        return count

    def _notify_change(self) -> None:
        callback = self._on_change
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001 - 界面回调异常不能影响下载线程
            pass
