"""逐任务控制、条件等待唤醒、优先级和可解释的汇总进度。"""
import threading
import time
from ..models import TaskStatus

CONDITION_STATUSES = (TaskStatus.WAITING_ACCOUNT.value, TaskStatus.WAITING_QUOTA.value, TaskStatus.WAITING_NETWORK.value)
LIVE_STATUSES = (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.DOWNLOADING.value,
                 TaskStatus.PAUSED.value, *CONDITION_STATUSES)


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
                self._switches.pop(task_id, None)
                if task_id in self._pause_events:
                    self._pause_events[task_id].clear()
                self.queue.update(task_id, status=TaskStatus.WAITING.value, pause_reason="", error="", retry_at=0.0)

    def reorder(self, task_ids, direction):
        with self.queue._cond:
            movable = sorted((t for t in self.queue.all() if not t.has_started and t.id not in self.queue._running
                and t.status in (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.PAUSED.value)), key=lambda t: t.priority)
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
        return {"total": len(tasks), "active": len(active), "completed": sum(t.status in
            (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value) for t in tasks),
            "remaining": remaining, "unknown": unknown, "speed": speed,
            "eta": remaining / speed if speed > 0 and not unknown and unfinished and not blocked else None,
            "eta_reason": eta_reason}
