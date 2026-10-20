# -*- coding: utf-8 -*-
"""“撤销删除”：Del 移出队列任务、删除下载历史后，底部提示条附一个“撤销”链接。

只恢复本程序自己的记录（队列任务、历史行）；磁盘文件从来不在这些操作里删除，所以无需恢复。
"""
from __future__ import annotations

from typing import Any, Dict, List

from ..logs import log
from ..models import DownloadTask, TaskStatus


def offer_undo(host, message: str, restore) -> None:
    def run():
        try:
            restore()
        except Exception as exc:  # noqa: BLE001
            log.warning("撤销失败：%s", exc)
            host.toast("撤销失败：%s" % exc, "error")
    host.toast(message, "success", action=("撤销", run))


def snapshot_tasks(host, task_ids) -> List[Dict[str, Any]]:
    tasks = (host.ctx.downloads.queue.get(task_id) for task_id in task_ids)
    return [task.to_dict() for task in tasks if task is not None]


def restore_tasks(host, payloads) -> int:
    """把移出的任务写回队列。正在下载的任务被移出时已经取消，恢复为“等待”，由下载线程重新接上（支持断点续传）。"""
    restored = 0
    for payload in payloads:
        task = DownloadTask.from_dict(payload)
        if task.status == TaskStatus.DOWNLOADING.value:
            task.status = TaskStatus.WAITING.value
            task.speed = 0.0
        if host.ctx.downloads.queue.add(task) is task:
            restored += 1
    host._reload_queue_table()
    host._refresh_book_download_markers()
    host.toast("已恢复 %d 个任务" % restored, "success")
    return restored


def offer_task_undo(host, payloads) -> None:
    if payloads:
        offer_undo(host, "已从队列移出 %d 个任务" % len(payloads), lambda: restore_tasks(host, payloads))


def offer_history_undo(host, rows) -> None:
    if not rows:
        return

    def restore():
        count = host.ctx.db.restore_history(rows)
        if getattr(host, "current_page", "") == "history":
            host.refresh_history()
        host._refresh_home_recent()
        host._refresh_home_cards()
        host.toast("已恢复 %d 条下载记录" % count, "success")
    offer_undo(host, "已删除 %d 条下载记录（文件保留）" % len(rows), restore)
