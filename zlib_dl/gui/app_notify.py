# -*- coding: utf-8 -*-
"""系统通知、下载完成提示、通知中心角标、新书提醒（从 app.py 拆出）。"""

from __future__ import annotations

import os
import time
import tkinter as tk
from ..config import APP_NAME, APP_VERSION
from .. import config
from ..logs import log
from ..models import DownloadTask
from .tray import newbook_notice, play_notice_sound


class NotifyMixin:
    def _system_notify(self, title: str, text: str, action=None) -> None:
        """系统通知：优先走常驻托盘图标的气泡；没有托盘时退回临时通知区气泡。

        action：点击托盘气泡时执行的回调（如打开刚下载文件所在目录）；
        没有托盘时点击无人接收，会清空挂起动作，避免下次气泡误用旧动作。
        """
        tray = getattr(self, "tray", None)
        if tray is not None and getattr(tray, "available", False):
            self._balloon_action = action
            tray.notify(title, text)
            return
        self._balloon_action = None
        try:
            import ctypes
            from ctypes import wintypes
            from ..notifications import notify
            ancestor = ctypes.windll.user32.GetAncestor
            ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
            ancestor.restype = wintypes.HWND
            hwnd = ancestor(self.root.winfo_id(), 2)
            remove = notify(hwnd, title, text)
            if remove:
                self._after_startup.append(self.root.after(10000, remove))
        except Exception as exc:  # noqa: BLE001 - 通知只是锦上添花
            log.debug('系统通知未显示：%s', exc)

    def _notify_download_complete(self, task: DownloadTask) -> None:
        self._add_notice("complete", task.title or task.book_id,
                         "%s · %s" % (task.extension.upper() or "文件", task.account_name or task.account_id or ""),
                         task_id=task.id)
        if self.ctx.settings.system_notifications:
            self._system_notify('ZLibrary 下载完成', task.title or task.book_id,
                                action=lambda current=task: self._open_completed_download(current))
        if not self.ctx.settings.notify_on_complete:
            return
        try:
            self.root.bell()
            message = "下载完成：%s" % (task.title or task.book_id)
            self.root.title("%s v%s  ·  %s" % (APP_NAME, APP_VERSION, message))
            self._after_startup.append(self.root.after(4000, lambda: self.root.title("%s v%s" % (APP_NAME, APP_VERSION))))
        except Exception:
            pass

    def _open_completed_download(self, task: DownloadTask) -> None:
        """点击“下载完成”气泡：优先在资源管理器中选中文件，其次打开下载目录。"""
        path = str(getattr(task, "file_path", "") or "")
        if path and os.path.exists(path):
            self.reveal_file(path)
            return
        directory = (self._normalize_path(self.ctx.settings.download_dir)
                     or self._normalize_path(config.default_download_dir()))
        if directory:
            self.open_directory(directory)
            return
        self.restore_from_tray()
        self.toast("下载完成：%s（找不到文件与下载目录）" % (task.title or task.book_id), "warning")

    def _record_failure_notice(self, task: DownloadTask) -> None:
        """失败只进通知中心，不弹窗打断；重试成功的书会自动被新的完成通知覆盖视线。"""
        detail = task.error or "下载失败"
        if task.retries:
            detail = "%s（已重试 %d 次）" % (detail, task.retries)
        self._add_notice("failed", task.title or task.book_id, detail, task_id=task.id)

    def report_site_block(self, results) -> str:
        """账户刷新完成后调用：全部账户同时被网站拒绝时，明确告诉用户是网络出口被拦、该换节点。

        返回诊断文字（没有问题时为空串）。同一轮问题 30 分钟内只提醒一次，启动刷新与手动刷新不重复刷屏。
        """
        from ..site_block import diagnose, short_text
        text = diagnose(results or {})
        if not text:
            self._site_block_noticed_at = 0.0
            return ""
        now = time.time()
        if now - float(getattr(self, "_site_block_noticed_at", 0.0) or 0.0) < 30 * 60:
            return text
        self._site_block_noticed_at = now
        log.warning("网站整体拦截：%s", text)
        self._add_notice("network", "网站拒绝了当前网络出口", text, page="network")
        self.toast(short_text(results) + "（详情见通知中心）", "warning")
        return text

    def _add_notice(self, kind: str, title: str, detail: str = "", *, task_id: str = "", page: str = "") -> None:
        """写通知中心并刷新侧栏角标；本身不弹窗，不阻断下载。"""
        center = getattr(self.ctx, "notices", None)
        if center is None:
            return
        try:
            center.add(kind, title, detail, task_id=task_id, page=page)
        except Exception as exc:  # noqa: BLE001 - 通知失败不能影响下载
            log.debug("写入通知中心失败：%s", exc)
            return
        try:
            self._update_notice_badge()
        except Exception as exc:  # noqa: BLE001
            log.debug("刷新通知角标失败：%s", exc)

    def _update_notice_badge(self) -> None:
        badge = getattr(self, "notice_badge", None)
        if badge is None:
            return
        unread = self.ctx.notices.unread() if getattr(self.ctx, "notices", None) is not None else 0
        if unread:
            badge.configure(text="%d" % min(unread, 99), style="NavBadge.TLabel")
            self._place_notice_badge()
        else:
            badge.place_forget()

    def _place_notice_badge(self) -> None:
        badge = getattr(self, "notice_badge", None)
        button = getattr(self, "notice_button", None)
        if badge is None or button is None or not button.winfo_ismapped():
            return
        try:
            badge.place(in_=button, relx=1.0, rely=0.5, x=-6, anchor="e")
            badge.lift()
        except Exception:  # noqa: BLE001 - 按钮不可见时不显示角标
            pass

    def _notify_newbooks_found(self, page) -> None:
        """联网刷新确认出现新书：响铃 + 托盘气泡（设置可关）。"""
        try:
            count = int(getattr(page, "new_count", 0) or 0)
        except (TypeError, ValueError):
            count = 0
        if count <= 0:
            return
        titles = list(getattr(page, "new_titles", ()) or ())
        log.info("最近收录发现 %d 本新书：%s", count, "、".join(titles[:5]) or "（无书名）")
        self._add_notice("newbooks", "发现 %d 本新书" % count, "、".join(titles[:5]) or "")
        if not getattr(self.ctx.settings, "notify_on_newbooks", True):
            return
        if not play_notice_sound():
            try:
                self.root.bell()
            except tk.TclError:
                pass
        title, text = newbook_notice(count, titles)
        tray = getattr(self, "tray", None)
        if tray is not None and getattr(tray, "available", False):
            self._system_notify(title, text, action=self._open_newbooks_notification)
        else:
            self.toast("%s：%s" % (title, text), "info")

    def _open_newbooks_notification(self) -> None:
        self.restore_from_tray()
        self.show_page("newbooks")
