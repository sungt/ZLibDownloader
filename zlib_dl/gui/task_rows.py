# -*- coding: utf-8 -*-
"""下载队列行：状态短标签、进度条图片、额度恢复提示（从 widgets.py 拆出）。"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime
from tkinter import ttk
from typing import TYPE_CHECKING, Tuple

from ..models import DownloadTask, TaskStatus, normalize_year
from ..netutil import human_size, human_speed
from ..services.douban import text_for
from .theme import PALETTE as P

if TYPE_CHECKING:  # 只用于类型标注，避免循环导入
    from .data_table import DataTable


def format_completed_at(task: DownloadTask) -> str:
    """队列“完成时间”：本年显示 MM-DD HH:MM，跟年显示 YYYY-MM-DD；未完成的任务为空。

    旧任务记录没有 completed_at 时退回到最后更新时间，至少能看出大致的完成时间。
    """
    stamp = task.completed_at
    if not stamp and task.status in (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value):
        stamp = task.updated_at
    if not stamp:
        return ""
    try:
        moment = datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return stamp
    if moment.year == datetime.now().year:
        return moment.strftime("%m-%d %H:%M")
    return moment.strftime("%Y-%m-%d")


def failure_label(task: DownloadTask) -> str:
    """失败任务在状态列显示的短原因（4 个字以内）；完整说明仍在“错误信息”列。"""
    kind = str(getattr(task, "error_kind", "") or "")
    error = str(task.error or "")
    if "下载链接" in error:
        return "无下载链"
    labels = {"quota": "额度用完", "auth": "账户失效", "domain": "域名失效", "incomplete": "下载不全",
              "cancelled": "已取消"}
    if kind in labels:
        return labels[kind]
    if kind == "local":
        return "磁盘已满" if "空间" in error else "本地出错"
    if kind == "network":
        return "网站故障" if any(word in error for word in ("网站端", "HTTP", "Cloudflare", "服务器")) else "网络失败"
    if any(word in error for word in ("格式不符", "内容", "不是有效")):
        return "文件有误"
    return "失败"


def quota_recovery_text(now=None) -> str:
    """额度按本地日期重置：说明次日 0:00 恢复以及还要多久。"""
    from datetime import datetime, timedelta
    now = now or datetime.now()
    left = int((datetime(now.year, now.month, now.day) + timedelta(days=1) - now).total_seconds())
    hours, minutes = divmod(max(60, left) // 60, 60)
    span = ("%d 小时 %d 分" % (hours, minutes)) if hours else ("%d 分钟" % minutes)
    return "今日额度已用完：次日 0:00 恢复（约 %s 后），届时自动继续" % span


def task_status_text(task: DownloadTask) -> str:
    if not task.status:
        return ""
    try:
        status = TaskStatus(task.status)
    except ValueError:
        return task.status
    if status == TaskStatus.FAILED:
        return failure_label(task)
    if status == TaskStatus.COMPLETED and "结构有损" in str(task.error or ""):
        return "有损已存"   # 与网站 MD5 一致但文件本身有损：已保存，提醒换版本
    return status.label


def format_task_row(task: DownloadTask) -> Tuple:
    size = task.filesize or task.total
    size_text = human_size(size) or (task.extension or "").upper()
    progress_text = "%.0f%%" % (task.progress * 100) if task.total else ("%.1f MB" % (task.downloaded / 1048576) if task.downloaded else "-")
    speed_text = human_speed(task.speed)
    downloaded = human_size(task.downloaded) if task.downloaded else ""
    return (
        task_status_text(task),
        task.title or task.book_id,
        task.author,
        text_for(task.title or "", task.author or ""),
        normalize_year(getattr(task, "year", "")),
        (task.extension or "").upper(),
        size_text,
        task.account_name,
        progress_text,
        speed_text,
        downloaded,
        format_completed_at(task),
        quota_recovery_text() if task.status == TaskStatus.WAITING_QUOTA.value else task.error,
    )


# —— 队列进度条：行首图片列显示，按 2% 分档缓存，随主题换色 ——

def _progress_color(task: DownloadTask) -> str:
    status = task.status
    if status == TaskStatus.COMPLETED.value or status == TaskStatus.RECORD_PENDING.value:
        return P["success"]
    if status == TaskStatus.FAILED.value:
        return P["danger"]
    if status == TaskStatus.PAUSED.value:
        return P["warning"]
    if status == TaskStatus.DOWNLOADING.value:
        return P["accent"]
    return P["faint"]


def task_progress_ratio(task: DownloadTask) -> float:
    if task.status in (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value):
        return 1.0
    return task.progress


def progress_image(master, ratio: float, color: str):
    """圆角进度条图片；没有 Pillow 时返回 None（只显示文字进度）。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    width, height = max(40, round(50 * unit)), max(6, round(7 * unit))
    step = max(0, min(50, int(round(ratio * 50))))
    key = ("progress", step, color, P["subtle"], width, height)
    cache = getattr(root, "_zlib_icon_cache", None)
    if cache is None:
        cache = root._zlib_icon_cache = {}
    if key in cache:
        return cache[key]
    factor = 4
    pad = round(6 * unit)  # 左右留白，避免贴着列边
    canvas = Image.new("RGBA", ((width + pad * 2) * factor, height * factor), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    radius = height * factor // 2

    def rgba(value):
        value = value.lstrip("#")
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4)) + (255,)

    left, right = pad * factor, (pad + width) * factor
    draw.rounded_rectangle((left, 0, right - 1, height * factor - 1), radius=radius, fill=rgba(P["subtle"]))
    filled = round((right - left) * step / 50)
    if filled > 0:
        draw.rounded_rectangle((left, 0, left + max(filled, radius * 2) - 1, height * factor - 1),
                               radius=radius, fill=rgba(color))
    import base64
    import io
    resampling = getattr(Image, "Resampling", Image)
    image = canvas.resize((width + pad * 2, height), resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    photo = tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")
    cache[key] = photo
    return photo


def progress_column_width(master) -> int:
    """图片列宽 = Treeview 缩进（图片从缩进之后开始画）+ 进度条图片宽度。"""
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    try:
        indent = int(float(ttk.Style(root).lookup("Treeview", "indent") or 20))
    except (TypeError, ValueError):
        indent = 20
    try:
        from tkinter.font import Font
        text = Font(master=root, font=ttk.Style(root).lookup("Treeview", "font") or "TkDefaultFont").measure("100%")
    except tk.TclError:
        text = round(34 * unit)
    # 进度条后面紧跟百分比文字：原来单独的“进度”列可以默认收起，给书名腾出宽度
    return indent + max(40, round(50 * unit)) + round(6 * unit) * 2 + text + 6


def task_progress_text(task: DownloadTask) -> str:
    """行首进度条旁的百分比：已完成的整条已经说明问题，不再重复“100%”。"""
    if task.status == TaskStatus.COMPLETED.value or not task.total:
        return ""
    return "%.0f%%" % (task.progress * 100)


def apply_task_row(table: "DataTable", iid: str, task: DownloadTask, *, add: bool = False) -> None:
    """统一写入队列行：文字、状态色与行首进度条一起更新。"""
    values = format_task_row(task)
    if add or not table.exists(iid):
        table.add(values, iid=iid, tags=task_tags(task))
    else:
        table.set(iid, values)
        table.tree.item(iid, tags=task_tags(task))
    if 'tree' in [str(part) for part in table.tree.cget('show')]:
        photo = progress_image(table.tree, task_progress_ratio(task), _progress_color(task))
        if photo is not None:
            table.tree.item(iid, image=photo, text=task_progress_text(task))


def task_tags(task: DownloadTask) -> Tuple[str]:
    try:
        status = TaskStatus(task.status)
    except ValueError:
        return ()
    if status == TaskStatus.COMPLETED and "结构有损" in str(task.error or ""):
        return ("record_pending",)   # 黄褐色：已保存但需要留意
    return {
        TaskStatus.FAILED: ("failed",),
        TaskStatus.COMPLETED: ("completed",),
        TaskStatus.PAUSED: ("paused",),
        TaskStatus.CANCELLED: ("cancelled",),
        TaskStatus.SKIPPED: ("cancelled",),
        TaskStatus.RECORD_PENDING: ("record_pending",),
        TaskStatus.DOWNLOADING: ("downloading",),
    }.get(status, ())


def format_quota(record) -> Tuple[str, str]:
    today = str(record.downloads_today or 0)
    if record.downloads_remaining < 0:
        remaining = "未知"
    else:
        remaining = str(record.downloads_remaining)
    return today, remaining
