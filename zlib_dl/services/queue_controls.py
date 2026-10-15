"""逐任务控制、条件等待唤醒、优先级和可解释的汇总进度。"""
from __future__ import annotations

import threading
import time
from typing import Any, Dict, List

from ..models import TaskStatus

CONDITION_STATUSES = (TaskStatus.WAITING_ACCOUNT.value, TaskStatus.WAITING_QUOTA.value, TaskStatus.WAITING_NETWORK.value)
LIVE_STATUSES = (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.DOWNLOADING.value,
                 TaskStatus.PAUSED.value, *CONDITION_STATUSES)


FAILURE_LABELS = {
    "network": "网络 / 网站端故障",
    "auth": "登录失效",
    "quota": "额度不足",
    "domain": "域名不可用",
    "parse": "页面解析失败",
    "incomplete": "内容不完整",
    "local": "本地磁盘 / 权限",
    "other": "其它原因",
}

# “状态筛选”里的失败原因筛选项：短标签 → error_kind
FILTER_FAILURE_KINDS = {
    "网络": "network",
    "登录": "auth",
    "额度": "quota",
    "域名": "domain",
    "解析": "parse",
    "本地": "local",
}


def failure_breakdown(tasks) -> List[Dict[str, Any]]:
    """把失败任务按原因归类，供队列汇总显示（评审 §4.6：失败原因分类统计）。

    返回按数量倒序的 [{kind, label, count}]，只统计失败状态的任务。
    """
    counts: Dict[str, int] = {}
    for task in tasks:
        if task.status != TaskStatus.FAILED.value:
            continue
        kind = str(getattr(task, "error_kind", "") or "other")
        counts[kind] = counts.get(kind, 0) + 1
    return [{"kind": kind, "label": FAILURE_LABELS.get(kind, kind), "count": count}
            for kind, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))]


class DownloadControlsMixin:
    def pause(self, task_id):
        with self.queue._cond:
            task = self.queue.get(task_id)
            if task and task.status in (TaskStatus.WAITING.value, TaskStatus.DOWNLOADING.value, *CONDITION_STATUSES):
                self.queue.update(task_id, pause_reason="manual", status=TaskStatus.PAUSED.value, speed=0.0)
                self._pause_events.setdefault(task_id, threading.Event()).set()

    def resume(self, task_id):
        with self.queue._cond:
            task = self.queue.get(task_id)
            if task and task.status in (TaskStatus.PLANNED.value, TaskStatus.PAUSED.value, *CONDITION_STATUSES):
                self._tried_accounts.pop(task_id, None)
                if task_id in self._pause_events:
                    self._pause_events[task_id].clear()
                self.queue.update(task_id, status=TaskStatus.WAITING.value, pause_reason="", error="", retry_at=0.0)

    MOVABLE_STATUSES = (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.PAUSED.value)

    def movable_tasks(self):
        """可调整顺序的任务：未开始、未在运行、状态为待开始/等待/暂停，按当前优先级。"""
        with self.queue._cond:
            return self._movable_tasks_locked()

    def _movable_tasks_locked(self):
        return sorted((t for t in self.queue.all() if not t.has_started and t.id not in self.queue._running
                       and t.status in self.MOVABLE_STATUSES), key=lambda t: t.priority)

    def movable_ids(self):
        return [task.id for task in self.movable_tasks()]

    def reorder(self, task_ids, direction):
        with self.queue._cond:
            movable = self._movable_tasks_locked()
            wanted = set(task_ids)
            if direction == "top":
                movable = [t for t in movable if t.id in wanted] + [t for t in movable if t.id not in wanted]
            elif direction == "up":
                for i in range(1, len(movable)):
                    if movable[i].id in wanted and movable[i - 1].id not in wanted:
                        movable[i - 1], movable[i] = movable[i], movable[i - 1]
            elif direction == "down":
                for i in range(len(movable) - 2, -1, -1):
                    if movable[i].id in wanted and movable[i + 1].id not in wanted:
                        movable[i + 1], movable[i] = movable[i], movable[i + 1]
            else:
                raise ValueError("无效的队列调整方向")
            for index, task in enumerate(movable, 1):
                self.queue.update(task.id, priority=index)

    def move_tasks(self, task_ids, anchor_id=None) -> int:
        """拖拽排序：把选中任务整体插到 anchor 任务之前（anchor 为空、不可用或在选中集内时放到可移动区末尾），
        选中项保持它们在队列中的相对顺序；只动未开始的任务，规则与“上移/下移”一致。返回移动的任务数。"""
        wanted = [i for i in dict.fromkeys(task_ids)]
        with self.queue._cond:
            movable = self._movable_tasks_locked()
            wanted_set = set(wanted)
            chosen = [task for task in movable if task.id in wanted_set]
            if not chosen:
                return 0
            rest = [task for task in movable if task.id not in wanted_set]
            index = len(rest)
            if anchor_id and anchor_id not in wanted_set:
                index = next((i for i, task in enumerate(rest) if task.id == anchor_id), len(rest))
            for position, task in enumerate(rest[:index] + chosen + rest[index:], 1):
                self.queue.update(task.id, priority=position)
            return len(chosen)

    JUMPABLE = (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.PAUSED.value, *CONDITION_STATUSES)

    def can_jump(self, task_id) -> bool:
        task = self.queue.get(task_id)
        return bool(task) and task.status in self.JUMPABLE and task.id not in self.queue._running

    def jump_queue(self, task_ids):
        """插队优先下载：把所选任务排到正在下载的任务后面、其他等待任务之前，
        保持所选顺序；不跑到整个队列（含已完成记录）的最上面，也不打断正在下载的任务。
        待开始、暂停或等待条件的任务同时改为等待，空出下载位时最先开始。返回实际插队的任务数。"""
        with self.queue._cond:
            chosen = [self.queue.get(i) for i in dict.fromkeys(task_ids)]
            chosen = [t for t in chosen if t is not None and t.status in self.JUMPABLE and t.id not in self.queue._running]
            if not chosen:
                return 0
            chosen_ids = {task.id for task in chosen}
            order = [t for t in sorted(self.queue.all(), key=lambda item: item.priority) if t.id not in chosen_ids]
            # 插到正在下载的任务后面、其他等待任务之前（并发下载时跟在最后一本之后）；
            # 当前没有任务在下载时插到待下载队列的最前。已完成的历史记录留在上面，
            # 插队任务不会跑到整个列表的最顶端。
            downloading = (lambda task: task.status == TaskStatus.DOWNLOADING.value
                           or task.id in self.queue._running)
            running = [index for index, task in enumerate(order) if downloading(task)]
            if running:
                anchor = running[-1] + 1
            else:
                anchor = next((index for index, task in enumerate(order) if task.status in self.JUMPABLE), len(order))
            order[anchor:anchor] = chosen
            for position, task in enumerate(order, 1):
                if task.priority != position:
                    self.queue.update(task.id, priority=position)
            for task in chosen:
                self.queue.update(task.id, retry_at=0.0)   # 用户明确要现在下载：不再等重试间隔
                if task.status != TaskStatus.WAITING.value:
                    self.resume(task.id)
            self.queue._cond.notify_all()
        return len(chosen)

    def free_slots(self) -> int:
        limit = max(1, int(getattr(self.settings, "max_concurrent", 1) or 1))
        return max(0, limit - len(self.queue.running_ids()))

    def wake_conditions(self):
        now = time.time()
        if now - getattr(self, "_last_condition_check", 0.0) < 2.0:
            return
        self._last_condition_check = now
        for task in self.queue.all():
            if task.status == TaskStatus.WAITING_NETWORK.value and now >= task.retry_at:
                self.queue.update(task.id, status=TaskStatus.WAITING.value, retry_at=0.0)
            elif task.status in (TaskStatus.WAITING_ACCOUNT.value, TaskStatus.WAITING_QUOTA.value):
                if self.accounts.select_available_account() is not None:
                    self.resume(task.id)

    def progress_summary(self, batch_id=""):
        tasks = [t for t in self.queue.all() if not batch_id or t.batch_id == batch_id]
        active = [t for t in tasks if t.status == TaskStatus.DOWNLOADING.value]
        unfinished = [t for t in tasks if t.status in LIVE_STATUSES]
        unknown = sum(t.total <= 0 for t in unfinished)
        remaining = sum(max(0, t.total - t.downloaded) for t in unfinished if t.total > 0)
        speed = sum(max(0.0, t.speed) for t in active)
        blocked = any(t.status not in (TaskStatus.WAITING.value, TaskStatus.DOWNLOADING.value) for t in unfinished)
        eta_reason = '已完成' if not unfinished else ('等待开始 / 恢复' if blocked else '未知')
        # “已完成”只算真正完成的；“记录待修复”的文件已落盘但历史还没写入，单独列出，
        # 否则用户看到“已完成 1”却在历史里找不到记录。
        completed = sum(t.status == TaskStatus.COMPLETED.value for t in tasks)
        record_pending = sum(t.status == TaskStatus.RECORD_PENDING.value for t in tasks)
        return {"total": len(tasks), "active": len(active), "completed": completed,
            "record_pending": record_pending,
            "remaining": remaining, "unknown": unknown, "speed": speed,
            "eta": remaining / speed if speed > 0 and not unknown and unfinished and not blocked else None,
            "eta_reason": eta_reason,
            "failures": failure_breakdown(tasks)}
