# -*- coding: utf-8 -*-
"""主窗口的位置大小记忆、最小尺寸，以及托盘与任务栏进度（从 app.py 拆出）。"""

from __future__ import annotations

import tkinter as tk
from typing import Any, Dict
from ..config import APP_NAME, APP_VERSION
from ..logs import log
from .widgets import setup_theme


class WindowTrayMixin:
    # —— 窗口 ——

    def _setup_window(self) -> None:
        self.style = setup_theme(self.root, self.ctx.settings)
        self.root.title("%s v%s" % (APP_NAME, APP_VERSION))
        self._ui_scale = max(.8, float(self.root.tk.call('tk', 'scaling')) / (96 / 72))
        factor = self._ui_scale * self.ctx.settings.font_size / 10
        available_width = self.root.winfo_screenwidth() - 64
        available_height = self.root.winfo_screenheight() - 72
        minimum_width = min(round(1024 * factor), available_width)
        minimum_height = min(round(640 * factor), available_height)
        width = min(round(1280 * factor), available_width)
        height = min(round(820 * factor), available_height)
        self.root.geometry("%dx%d" % (width, height))
        self.root.minsize(minimum_width, minimum_height)
        self._restore_window_state(minimum_width, minimum_height)

    # —— 窗口位置记忆 ——

    def refresh_window_minimum(self):
        """字号变大时同步最小尺寸，避免仍停留在旧字号的小窗口中。"""
        factor = self._ui_scale * self.ctx.settings.font_size / 10
        available_w, available_h = self.root.winfo_screenwidth()-64, self.root.winfo_screenheight()-72
        width, height = min(round(1024*factor), available_w), min(round(640*factor), available_h)
        current_w, current_h = self.root.winfo_width(), self.root.winfo_height()
        self.root.minsize(width, height)
        if current_w < width or current_h < height:
            width, height = min(max(width, current_w), available_w), min(max(height, current_h), available_h)
            x = min(max(0, self.root.winfo_x()), max(0, self.root.winfo_screenwidth()-width-32))
            y = min(max(0, self.root.winfo_y()), max(0, self.root.winfo_screenheight()-height-72))
            self.root.geometry("%dx%d%+d%+d" % (width, height, x, y))

    def _restore_window_state(self, minimum_width: int, minimum_height: int) -> None:
        """恢复上次的窗口尺寸与位置；屏幕变小或换了显示器时退回默认居中尺寸。"""
        import re
        settings = self.ctx.settings
        match = re.fullmatch(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", settings.window_geometry or "")
        if match:
            width, height, x, y = (int(match.group(1)), int(match.group(2)),
                                   int(match.group(3).replace("+-", "-")), int(match.group(4).replace("+-", "-")))
            screen_w, screen_h = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
            width, height = min(max(width, minimum_width), screen_w), min(max(height, minimum_height), screen_h)
            # 标题栏至少要有一部分留在屏幕内，否则窗口会“消失”在已拔掉的显示器上
            if -width + 120 <= x <= screen_w - 120 and 0 <= y <= screen_h - 60:
                self.root.geometry("%dx%d%+d%+d" % (width, height, x, y))
            else:
                self.root.geometry("%dx%d" % (width, height))
        if settings.window_zoomed:
            try:
                self.root.state("zoomed")
            except tk.TclError:  # 部分平台不支持 zoomed
                pass

    def _save_window_state(self) -> None:
        """保存窗口尺寸与位置；最小化时 Tk 仍返回上次几何，因此也能安全保存。"""
        try:
            if not self.root.winfo_exists():
                return
            state = self.root.state()
            changes: Dict[str, Any] = {}
            if state == "zoomed":
                changes["window_zoomed"] = True
            else:
                # 最小化/收进托盘时无从判断最大化状态，保留上次记录
                if state not in ("iconic", "withdrawn"):
                    changes["window_zoomed"] = False
                geometry = self.root.geometry()
                if geometry:
                    changes["window_geometry"] = geometry
            if changes:
                self.ctx.settings = self.ctx.config_manager.update(**changes)
        except Exception as exc:  # noqa: BLE001 - 位置记忆失败不影响退出
            log.debug("保存窗口位置失败：%s", exc)

    # —— 系统托盘 ——

    def _poll_tray(self) -> None:
        if self._closing:
            return
        try:
            # 一次单击会同时带来 WM_LBUTTONUP、NIN_SELECT 等多条“显示”消息：同一批里只恢复一次，
            # 连续多次 deiconify/focus_force 在别的程序抢焦点时可能让 Tk 崩溃（v1.32.1 定位）
            restored = False
            for event in self.tray.poll():
                if event == "show":
                    if restored:
                        continue
                    restored = True
                self._handle_tray_event(event)
        except Exception as exc:  # noqa: BLE001 - 托盘事件处理失败不能停定时器
            log.debug("处理托盘事件失败：%s", exc)
        if not self._closing:
            self._after_tray = self.root.after(150, self._poll_tray)

    def _handle_tray_event(self, event: str) -> None:
        if event == "balloon_click":
            action = self._balloon_action
            self._balloon_action = None
            if action is not None:
                try:
                    action()
                except Exception as exc:  # noqa: BLE001 - 点击处理失败不能影响运行
                    log.warning("通知点击处理失败：%s", exc)
                    self.restore_from_tray()
                return
            self.restore_from_tray()
        elif event == "show":
            self.restore_from_tray()
        elif event == "menu":
            self._show_tray_menu()

    def _show_tray_menu(self) -> None:
        """右键托盘图标：Tk 菜单在鼠标处弹出（菜单必须由主线程创建）。"""
        menu = self._tray_menu = tk.Menu(self.root, tearoff=False)
        menu.add_command(label="显示主窗口", command=self.restore_from_tray)
        menu.add_command(label="刷新最近收录",
                         command=lambda: self.refresh_newbooks(force=True, background=True, source="manual"))
        menu.add_separator()
        menu.add_command(label="暂停全部下载", command=self._tray_pause_all)
        menu.add_command(label="继续全部下载", command=self._tray_resume_all)
        menu.add_separator()
        menu.add_command(label="退出程序", command=self.quit_explicitly)
        try:
            menu.tk_popup(*self.root.winfo_pointerxy())
        finally:
            try:
                menu.grab_release()
            except tk.TclError:
                pass

    def _tray_pause_all(self) -> None:
        self.pause_all_downloads()
        tray = getattr(self, "tray", None)
        if tray is not None and getattr(tray, "available", False):
            self._system_notify("已暂停全部下载", "当前任务在下一个数据块处停下，断点保留")

    def _tray_resume_all(self) -> None:
        self.resume_all_downloads()
        tray = getattr(self, "tray", None)
        if tray is not None and getattr(tray, "available", False):
            self._system_notify("已继续全部下载", "等待中的任务会继续排队下载")

    def _on_window_unmap(self, event=None) -> None:
        """用户点任务栏最小化：收进托盘，而不是留在任务栏。"""
        if self._closing or event is None or event.widget is not self.root:
            return
        try:
            minimized = self.root.state() == "iconic"
        except tk.TclError:
            return
        if minimized:
            self._hide_to_tray("最小化")

    def _hide_to_tray(self, reason: str = "") -> bool:
        """隐藏窗口但保持后台运行；托盘不可用时返回 False，调用方按原行为处理。"""
        tray = getattr(self, "tray", None)
        if tray is None or not getattr(tray, "available", False):
            return False
        try:
            self._tray_zoomed = self.root.state() == "zoomed"
        except tk.TclError:
            self._tray_zoomed = False
        self._save_window_state()   # 在隐藏前记住尺寸/位置/最大化状态
        self._cancel_tray_focus()
        try:
            self.root.withdraw()
        except tk.TclError:
            return False
        if not self._tray_tip_shown:
            self._tray_tip_shown = True
            self._system_notify("%s 仍在后台运行" % APP_NAME,
                                "窗口已收进系统托盘：单击或双击托盘图标恢复；右键可退出程序。")
        log.info("窗口已收进系统托盘（%s）", reason or "后台")
        return True

    def restore_from_tray(self) -> None:
        """从托盘恢复主窗口，并还原收起前的最大化状态。

        先显示窗口；置顶和抢焦点放到 Tk 空闲时、且窗口确实已映射才做。
        恢复还没收尾时再次调用（托盘一次点击常连发几条消息）直接忽略。
        """
        if getattr(self, "_closing", False) or getattr(self, "_after_tray_focus", None):
            return
        try:
            self.root.deiconify()
            if getattr(self, "_tray_zoomed", False):
                self.root.state("zoomed")
            self._after_tray_focus = self.root.after_idle(self._finish_tray_restore)
        except tk.TclError:
            return
        log.debug("已从系统托盘恢复窗口")

    def _finish_tray_restore(self) -> None:
        self._after_tray_focus = None
        if getattr(self, "_closing", False):
            return
        try:
            if self.root.winfo_viewable():
                self.root.lift()
                self.root.focus_force()
        except tk.TclError:
            pass

    def _cancel_tray_focus(self) -> None:
        job = getattr(self, "_after_tray_focus", None)
        self._after_tray_focus = None
        if job:
            try:
                self.root.after_cancel(job)
            except tk.TclError:
                pass

    def _update_tray_tooltip(self, stats) -> None:
        """托盘悬停提示：空闲显示程序名，下载中显示任务数，收起时说明仍在后台。"""
        tray = getattr(self, "tray", None)
        if tray is None or not getattr(tray, "available", False):
            return
        text = "%s v%s" % (APP_NAME, APP_VERSION)
        downloading = int(stats.get("downloading") or 0)
        if downloading:
            text += " · 正在下载 %d 项" % downloading
        elif not self.root.winfo_viewable():
            text += " · 已收进托盘"
        tray.set_tooltip(text)

    def _update_taskbar(self, stats) -> None:
        """把未完成任务的总体进度映射到 Windows 任务栏图标；失败静默。"""
        bar = getattr(self, "taskbar", None)
        if bar is None:
            return
        try:
            unfinished = [t for t in self.ctx.downloads.queue.all()
                          if t.status in self._TASKBAR_UNFINISHED and t.total > 0]
            if not unfinished:
                if stats.get("downloading"):
                    bar.set(0, 0, "indeterminate")
                else:
                    bar.clear()
                return
            completed = sum(min(t.downloaded, t.total) for t in unfinished)
            total = sum(t.total for t in unfinished)
            bar.set(completed, total, "normal" if stats.get("downloading") else "paused")
        except Exception as exc:  # noqa: BLE001 - 任务栏进度不影响主功能
            log.debug("任务栏进度更新失败：%s", exc)
