# -*- coding: utf-8 -*-
"""Z-Library 下载器主窗口：左侧导航 + 页面容器 + 状态栏 + 事件泵。

线程规则（与 weread_dl 相同）：
- 所有网络/磁盘工作都在后台线程，通过 self.queue 投递事件；
- 主线程 _poll_queue 分发到 _evt_* / 回调；
- 后台线程绝不触碰 Tk。
"""

from __future__ import annotations

import os
import queue
import subprocess
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import APP_NAME, APP_VERSION
from .. import config
from ..logs import QueueLogHandler, log
from ..models import Book, DownloadTask, TaskStatus
from .accounts_view import AccountsMixin
from .book_actions import BookActionsMixin
from .history_view import HistoryMixin
from .home_view import HomeMixin
from .logs_view import LogsMixin
from .network_view import NetworkMixin
from .newbooks_view import NewBooksMixin
from .notices_view import NoticesMixin
from .queue_view import QueueMixin
from .search_view import SearchMixin
from .search_tools import SearchToolsMixin
from .library_view import LibraryMixin
from .data_actions import DataActionsMixin
from .command_palette import CommandPaletteMixin
from .cover_grid import CoverGridMixin
from .epub_preview import EpubPreviewMixin
from .about_view import AboutMixin
from .settings_view import SettingsMixin
from .watch_view import WatchMixin
from .widgets import action_button, set_button_role, setup_theme, show_busy, install_input_context_menu
from .theme import brand_mark, current_mode, THEME_LABELS

from .covers import CoverLoader
from .douban_ratings import DoubanRatingLoader
from .nav_panel import NavPanel
from .pages import PAGES
from .statusbar import StatusBar
from .taskbar import TaskbarProgress
from .tray import TrayIcon, newbook_notice, play_notice_sound


class ZLibraryApp(BookActionsMixin, HomeMixin, SearchMixin, SearchToolsMixin, NewBooksMixin, NoticesMixin, QueueMixin, HistoryMixin, LibraryMixin, DataActionsMixin,
                   EpubPreviewMixin, CoverGridMixin, CommandPaletteMixin, AccountsMixin, SettingsMixin, NetworkMixin, LogsMixin, AboutMixin,
                   WatchMixin):
    def __init__(self, root: tk.Tk, context) -> None:
        self.root = root
        self.ctx = context
        self.tk = tk
        self.ttk = ttk
        self.queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self.covers = CoverLoader(self)
        self.douban_loader = DoubanRatingLoader(self)
        # 兼容旧属性：与组件共用同一批对象
        self._cover_refs = self.covers.refs
        self._cover_paths = self.covers.paths
        self._cover_expected = self.covers.expected
        self._cover_futures = self.covers.futures
        self._cover_executor = self.covers.executor
        self._task_rows: Dict[str, str] = {}
        self._page_scroll: Dict[str, float] = {}   # 各列表离开时的滚动位置，返回时还原
        self._pages: Dict[str, ttk.Frame] = {}
        self._nav_buttons: Dict[str, ttk.Button] = {}
        self._busy_dialogs: List[tk.Toplevel] = []
        self._last_task_refresh = 0.0
        self._closing = False
        self._after_poll: Optional[str] = None
        self._after_status: Optional[str] = None
        self._after_tray: Optional[str] = None
        self._after_startup: List[str] = []
        self.root.report_callback_exception = self._report_callback_exception

        self._setup_window()
        # 托盘常驻：最小化/关闭收进托盘，气泡提示浮出在托盘处
        self.tray = TrayIcon(tooltip="%s v%s" % (APP_NAME, APP_VERSION))
        self.tray.start()
        self._tray_tip_shown = False
        self._tray_zoomed = False
        self._balloon_action = None   # 点击当前托盘气泡时执行的回调（如打开刚下载的文件）
        self._tray_menu: Optional[tk.Menu] = None
        self.root.bind("<Unmap>", self._on_window_unmap, add="+")
        self.taskbar = TaskbarProgress(self.root)
        self._build_layout()
        install_input_context_menu(self.root)
        self._install_log_handler()
        self._hook_download_events()
        self._build_all_pages()
        self._configure_table_layouts()
        self._install_book_actions()
        self._install_shortcuts()
        self.show_page("home")

        self.ctx.start_downloads()
        self._after_poll = self.root.after(100, self._poll_queue)
        self._after_status = self.root.after(500, self._refresh_status_loop)
        self._after_tray = self.root.after(150, self._poll_tray)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # 启动时刷新账户额度（设置开关）与后台域名探测
        if self.ctx.settings.refresh_quota_on_start:
            self._after_startup.append(self.root.after(800, self._startup_refresh))
        if self.ctx.settings.auto_detect_domain:
            self._after_startup.append(self.root.after(1200, self._startup_detect_domains))
        # 用本机已有数据为旧记录回补出版年份（不联网）
        self._after_startup.append(self.root.after(1500, lambda: self.run_async(
            self.ctx.backfill_years, on_done=self._after_year_backfill, name="回补出版年份", silent_error=True)))
        # 定时维护：自动归档已完成任务、检查关注条件（启动 5 秒后第一次，之后每 10 分钟看一次是否到期）
        self._after_maintenance = self.root.after(5000, self._maintenance_tick)
        # 为旧记录补简繁/语言归类（只读本地文本，不联网）
        self._after_startup.append(self.root.after(1800, lambda: self.run_async(
            self.ctx.db.backfill_language_classified, on_done=self._after_language_backfill,
            name="回补简繁归类", silent_error=True)))
        # 数据库损坏被自动重建时，起步后明确告知原文件位置，并引导从备份恢复
        if getattr(self.ctx.db, "recovered_corruption", ""):
            self._after_startup.append(self.root.after(600, self._notify_db_recovery))
        # 全新数据目录：首次启动向导；升级后第一次启动：本次更新亮点（各只自动出现一次）
        if getattr(self.ctx, "first_run", False):
            self._after_startup.append(self.root.after(900, self.show_first_run_wizard))
        if (getattr(self.ctx, "settings_loaded_from_disk", False)
                and not getattr(self.ctx, "first_run", False)
                and self.ctx.settings.seen_version != APP_VERSION):
            self._after_startup.append(self.root.after(1100, self.show_release_highlights))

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
            for event in self.tray.poll():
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
        """从托盘恢复主窗口，并还原收起前的最大化状态。"""
        try:
            self.root.deiconify()
            if getattr(self, "_tray_zoomed", False):
                self.root.state("zoomed")
            self.root.lift()
            self.root.focus_force()
        except tk.TclError:
            return
        log.debug("已从系统托盘恢复窗口")

    def _build_layout(self) -> None:
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)

        # 左侧导航：内容高于窗口时自动滚动，1024×640 下也不会丢掉“日志/帮助与关于”
        compact = self.ctx.settings.compact_nav
        nav = self.nav_panel = NavPanel(outer, width=self.nav_width())
        nav.pack(side="left", fill="y")
        self.nav_frame = nav
        # 底部固定区：主题切换与退出始终可见，不随导航项滚动
        action_button(nav.footer, text='退出程序', icon='power', role='nav', command=self.quit_explicitly).pack(side='bottom', fill='x', padx=10, pady=(4, 14))
        self.theme_toggle = action_button(nav.footer, text='深色模式', icon='moon', role='nav', command=self.toggle_theme)
        self.theme_toggle.pack(side='bottom', fill='x', padx=10, pady=(4, 0))
        self.update_theme_toggle()
        ttk.Frame(nav.footer, style="SidebarLine.TFrame", height=1).pack(side='bottom', fill="x", padx=18, pady=(8, 4))
        scroller = nav.content
        brand = ttk.Frame(scroller, style="Sidebar.TFrame")
        brand.pack(fill="x", padx=8)
        mark = brand_mark(brand, round(30 * self._ui_scale))
        mark.pack(side="left", padx=(0, 10))
        words = ttk.Frame(brand, style="Sidebar.TFrame")
        words.pack(side="left", fill="x")
        ttk.Label(words, text="Z-Library", style="Brand.TLabel").pack(anchor="w")
        if not compact:
            ttk.Label(words, text="图书管理与下载", style="Sidebar.TLabel").pack(anchor="w")
        ttk.Frame(scroller, style="SidebarLine.TFrame", height=1).pack(fill="x", padx=8, pady=(16, 10))
        for index, page in enumerate(PAGES):
            if page.section and not compact:
                ttk.Label(scroller, text=page.section, style="SidebarSection.TLabel").pack(
                    anchor="w", padx=14, pady=((0 if index == 0 else 10), 3))
            button = action_button(scroller, text=page.label, role="nav", icon=page.icon,
                                   command=lambda k=page.key: self.show_page(k))
            button.pack(fill="x", pady=1)
            self._nav_buttons[page.key] = button
        from .widgets import Toast
        self._toast = Toast(self.root)

        # 主体
        body = ttk.Frame(outer)
        body.pack(side="left", fill="both", expand=True)
        self.page_container = ttk.Frame(body)

        # 状态栏与侧栏角标（独立组件，见 statusbar.py）
        self.statusbar = StatusBar(self, body, scale=self._ui_scale)
        self.statusbar.frame.pack(side="bottom", fill="x")
        self.statusbar.attach_badge(scroller, self._nav_buttons["queue"])
        # 通知未读角标：与队列角标同样挂在导航按钮右上角，由 _update_notice_badge 维护
        from tkinter import ttk as _ttk
        self.notice_button = self._nav_buttons.get("notices")
        self.notice_badge = _ttk.Label(scroller, style="NavBadge.TLabel")
        self._update_notice_badge()
        self.status_vars = self.statusbar.vars
        self.page_container.pack(fill="both", expand=True, padx=22, pady=(18, 12))

    MAINTENANCE_INTERVAL_MS = 10 * 60 * 1000

    def _maintenance_tick(self) -> None:
        """低频后台维护：归档队列里过期的已完成任务；到期的关注条件检查新书。各自出错互不影响。"""
        self._after_maintenance = None
        if self._closing:
            return
        try:
            self.archive_finished_tasks()
        except Exception as exc:  # noqa: BLE001
            log.debug("自动归档失败：%s", exc)
        try:
            check = getattr(self, "check_due_watches", None)
            if check is not None:
                check()
        except Exception as exc:  # noqa: BLE001
            log.debug("关注检查失败：%s", exc)
        try:
            self._after_maintenance = self.root.after(self.MAINTENANCE_INTERVAL_MS, self._maintenance_tick)
        except tk.TclError:
            self._after_maintenance = None

    def toast(self, message: str, kind: str = "info", action=None) -> None:
        """不打断操作的浮动提示；需要阅读细节或做决定时仍使用对话框。action=(文字, 回调) 加一个链接。"""
        self._toast.show(message, kind, action=action)

    def _schedule_douban_ratings(self) -> None:
        """列表刷新后统一补豆瓣评分（合并触发、读缓存优先；设置里可关闭联网获取）。"""
        loader = getattr(self, "douban_loader", None)
        if loader is not None:
            loader.schedule()

    def _ratings_changed(self) -> None:
        """查到新的豆瓣评分：用了评分排序/筛选的列表稍后重新应用一次（合并 2 秒内的多次更新）。"""
        if getattr(self, "_after_ratings_changed", None) or getattr(self, "_closing", False):
            return

        def apply():
            self._after_ratings_changed = None
            if getattr(self, "_closing", False):
                return
            from .newbooks_tools import apply_local, rating_active
            try:
                if rating_active(self):
                    apply_local(self)
                if self.search_rating_active():
                    self._apply_search_sort()
                if getattr(self, "current_page", "") == "library" and self.library_rating_active():
                    self.refresh_library()
            except (tk.TclError, AttributeError) as exc:
                log.debug("按评分重新筛选失败：%s", exc)
        try:
            self._after_ratings_changed = self.root.after(2000, apply)
        except tk.TclError:
            self._after_ratings_changed = None

    def _post_action_done(self, data) -> None:
        if not data or not data.get("message"):
            return
        title = data.get("title") or "这本书"
        self.toast("「%s」%s" % (title, data["message"]), "success" if data.get("ok") else "warning")

    def backfill_years_from(self, books) -> None:
        """搜索、最近收录结果里带年份的书，顺手为已下载记录补上缺失的年份。"""
        from ..models import normalize_year
        books = list(books)
        items = [(book.id, book.hash, book.year) for book in books if normalize_year(book.year)]
        publishers = [(book.id, book.hash, book.publisher) for book in books if book.publisher]
        if (items or publishers) and not self._closing:
            self.run_async(lambda: self.ctx.db.backfill_years(items) + self.ctx.db.backfill_publishers(publishers),
                           on_done=self._after_year_backfill, name="补全本地元数据", silent_error=True)

    def _after_year_backfill(self, changed) -> None:
        if not changed or self._closing:
            return
        log.info("已为 %d 条书库/历史记录补上年份或出版社", changed)
        page = getattr(self, "current_page", "")
        if page == "history":
            self.refresh_history()
        elif page == "library":
            self.refresh_library()
        elif page == "home":
            self._refresh_home_recent()

    def _after_language_backfill(self, changed) -> None:
        if not changed or self._closing:
            return
        log.info("已为 %d 条书库/历史记录补上语言/简繁归类", changed)
        if getattr(self, "current_page", "") == "home":
            self._refresh_home_cards()

    def nav_width(self) -> int:
        return round((136 if self.ctx.settings.compact_nav else 184) * self._ui_scale)

    # —— 深浅色 ——

    def update_theme_toggle(self) -> None:
        button = getattr(self, 'theme_toggle', None)
        if button is None:
            return
        dark = current_mode() == 'dark'
        button.configure(text='浅色模式' if dark else '深色模式')
        button._icon_name = 'sun' if dark else 'moon'
        set_button_role(button, button._semantic_role)

    def toggle_theme(self) -> None:
        """侧栏一键切换：当前显示为深色就切到浅色，反之亦然；立即应用并保存。"""
        target = 'light' if current_mode() == 'dark' else 'dark'
        settings = self.ctx.update_settings(theme=target)
        setup_theme(self.root, settings)
        self.update_theme_toggle()
        variable = getattr(self, 'setting_theme', None)
        if variable is not None:
            # 只同步这一项，不覆盖设置页里其它尚未保存的修改
            previous = getattr(self, '_syncing_settings', False)
            self._syncing_settings = True
            variable.set(THEME_LABELS[target])
            self._syncing_settings = previous
            saved = getattr(self, '_settings_saved_snapshot', None)
            if isinstance(saved, dict):
                saved['theme'] = THEME_LABELS[target]
        log.info('配色主题：%s', THEME_LABELS[target])

    def _build_all_pages(self) -> None:
        for page in PAGES:
            frame = ttk.Frame(self.page_container)
            getattr(self, page.builder)(frame)
            self._pages[page.key] = frame

    def show_page(self, key: str) -> None:
        if (getattr(self, 'current_page', '') == 'settings' and key != 'settings'
                and getattr(self, '_settings_dirty', False) and self.root.winfo_viewable()):
            answer = messagebox.askyesnocancel('设置未保存', '保存更改后再离开设置？\n选择“否”会撤销表单中的未保存更改。', parent=self.root)
            if answer is None:
                return
            if answer:
                self.save_settings(on_saved=lambda: self.show_page(key))
                return
            self._sync_settings_controls()
        previous = getattr(self, "current_page", "")
        if previous and previous != key:
            self._remember_page_scroll(previous)
        for preview in getattr(self, "_cover_previews", ()):
            preview.hide()
        for name, frame in self._pages.items():
            if name == key:
                frame.pack(fill="both", expand=True)
            else:
                frame.pack_forget()
        self.current_page = key
        for name, button in self._nav_buttons.items():
            set_button_role(button, "nav_active" if name == key else "nav")
        panel = getattr(self, "nav_panel", None)
        if panel is not None and key in self._nav_buttons:
            panel.ensure_visible(self._nav_buttons[key])   # 小窗口下把当前页滚进可视区
        # 还原滚动位置要在 _on_show_* 之前：页面自己的刷新会先记下当前 yview 再回填
        self._restore_page_scroll(key)
        handler = getattr(self, "_on_show_%s" % key, None)
        if handler is not None:
            try:
                handler()
            except Exception as exc:  # noqa: BLE001
                log.warning("页面切换处理失败（%s）：%s", key, exc)
        self._schedule_douban_ratings()

    # —— 列表滚动位置与每页条数（评审 §4.9 / 表格与布局一致性）——

    # 页面 -> 持有 DataTable 的属性名（列表返回时记住原处）
    SCROLL_TABLES = {"home": "home_recent_table", "search": "search_table", "newbooks": "newbooks_table",
                     "queue": "queue_table", "history": "history_table", "library": "library_table",
                     "notices": "notices_table", "accounts": "accounts_table"}

    def _page_scroll_table(self, page: str):
        name = self.SCROLL_TABLES.get(page)
        table = getattr(self, name, None) if name else None
        return table if table is not None and hasattr(table, "tree") else None

    def _remember_page_scroll(self, page: str) -> None:
        table = self._page_scroll_table(page)
        if table is None:
            return
        try:
            self._page_scroll[page] = table.tree.yview()[0]
        except tk.TclError:
            pass

    def _restore_page_scroll(self, page: str) -> None:
        fraction = self._page_scroll.get(page)
        table = self._page_scroll_table(page)
        if fraction is None or table is None:
            return
        try:
            table.tree.yview_moveto(fraction)
        except tk.TclError:
            pass

    def page_size(self, page: str) -> int:
        """该列表当前的“每页条数”；只在设置里保存过且值合法时生效。"""
        choices = config.PAGE_SIZE_CHOICES.get(page, ())
        try:
            value = int((getattr(self.ctx.settings, "page_sizes", None) or {}).get(page))
        except (TypeError, ValueError):
            value = 0
        return value if value in choices else config.PAGE_SIZE_DEFAULTS.get(page, 50)

    def set_page_size(self, page: str, size) -> int:
        """保存“每页条数”选择（写入设置并持久化），返回实际生效值。"""
        choices = config.PAGE_SIZE_CHOICES.get(page, ())
        try:
            value = int(size)
        except (TypeError, ValueError):
            value = config.PAGE_SIZE_DEFAULTS.get(page, 50)
        if value not in choices:
            value = config.PAGE_SIZE_DEFAULTS.get(page, 50)
        sizes = dict(getattr(self.ctx.settings, "page_sizes", None) or {})
        sizes[page] = value
        self.ctx.settings.page_sizes = sizes
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存每页条数失败：%s", exc)
        return value

    # —— 日志 ——

    def quit_explicitly(self):
        self._force_exit = True
        self._on_close()

    def _install_shortcuts(self):
        def search(event=None):
            self.show_page('search')
            if self.current_page == 'search':
                self.search_entry.focus_set()
            return 'break'
        def download(event=None):
            if self.current_page == 'search':
                self.download_selected_books()
            elif self.current_page == 'newbooks':
                self._newbooks_add(True)
            return 'break'
        self.root.bind('<Control-f>', search)
        self.root.bind('<Control-Return>', download)
        self.root.bind('<Control-q>', lambda e: self.quit_explicitly())
        self.root.bind('<F5>', lambda e: self.refresh_current_page())
        # Ctrl+K 命令面板：键盘直达页面、动作与已下载的书（评审 §4.9）
        self.root.bind('<Control-k>', self.show_command_palette)
        # F1 / ? 快捷键帮助浮层（输入框里按 ? 不打断打字）
        self.root.bind('<F1>', self.show_shortcuts)
        self.root.bind('<question>', self.show_shortcuts)
        # Ctrl+1…9 / Alt+1…9 切换页面；Ctrl+, / Alt+, 打开设置
        for index, page in enumerate(PAGES[:9], 1):
            for template in ('<Control-Key-%d>', '<Alt-Key-%d>'):
                self.root.bind(template % index, lambda event, key=page.key: self._switch_page(key))
        for sequence in ('<Control-comma>', '<Alt-comma>'):
            self.root.bind(sequence, lambda event: self._switch_page('settings'))
        # Alt 助记符：常用页面不必记数字（设置用 Alt+, ，避免和 EPUB 的 Alt+E 冲突）
        for letter, page_key in (('s', 'search'), ('q', 'queue'), ('h', 'history'),
                                 ('l', 'library'), ('n', 'notices'), ('a', 'accounts')):
            self.root.bind('<Alt-Key-%s>' % letter, lambda event, key=page_key: self._switch_page(key))
        # 搜索页“全选 PDF / 全选 EPUB”两个按钮补 Alt 助记符（按钮上也画下划线）
        self.root.bind('<Alt-Key-p>', lambda event: self._search_format_shortcut('pdf'))
        self.root.bind('<Alt-Key-e>', lambda event: self._search_format_shortcut('epub'))

    def _switch_page(self, key):
        """Ctrl/Alt+数字与 Alt 助记符：切换页面；到搜索页顺手聚焦输入框。"""
        self.show_page(key)
        if key == 'search' and self.current_page == 'search':
            try:
                self.search_entry.focus_set()
            except (AttributeError, tk.TclError):
                pass
        return 'break'

    def _search_format_shortcut(self, extension):
        if self.current_page == 'search':
            self.select_search_format(extension)
        return 'break'

    TYPING_WIDGET_CLASSES = ('Entry', 'TEntry', 'Text', 'TCombobox', 'Spinbox', 'TSpinbox')

    def _typing_focus(self) -> bool:
        try:
            widget = self.root.focus_get()
        except (KeyError, tk.TclError):
            return False
        return widget is not None and widget.winfo_class() in self.TYPING_WIDGET_CLASSES

    def show_shortcuts(self, event=None):
        """F1 / ?：快捷键帮助浮层；在输入框里按 ? 时正常输入、不弹窗。"""
        if getattr(event, 'keysym', '') == 'question' and self._typing_focus():
            return None
        from .shortcuts import show_shortcuts_dialog
        show_shortcuts_dialog(self)
        return 'break'

    def refresh_current_page(self) -> None:
        """F5：按当前页面语义刷新内容。"""
        page = getattr(self, "current_page", "")
        if page == 'search':
            if getattr(self, '_last_search_page', None) is not None:
                self.do_search(self._search_page)
            else:
                self.search_entry.focus_set()
        elif page == 'newbooks':
            self.refresh_newbooks(force=True)
        elif page == 'queue':
            self._reload_queue_table()
        elif page == 'history':
            self.refresh_history()
        elif page == 'library':
            self.refresh_library()
        elif page == 'home':
            self.refresh_home()
        elif page == 'accounts':
            self._refresh_accounts_table()
        elif page == 'logs':
            self._render_logs()

    def _install_log_handler(self) -> None:
        self.log_handler = QueueLogHandler(self.queue)
        log.addHandler(self.log_handler)

    def _hook_download_events(self) -> None:
        self.ctx.downloads.event_sink = self._on_download_event
        self.ctx.downloads.queue.event_sink = self._on_download_event

    def _on_download_event(self, kind: str, payload: Dict[str, Any]) -> None:
        # 工作线程 → 事件队列
        if not self._closing:
            self.queue.put((kind, payload))

    # —— 事件泵 ——

    def _poll_queue(self) -> None:
        if self._closing:
            return
        for _ in range(300):
            try:
                kind, payload = self.queue.get_nowait()
            except queue.Empty:
                break
            try:
                if kind == "log":
                    self._evt_log(payload)
                elif kind in ("task_added", "task_updated", "task_progress", "task_removed"):
                    self._evt_task(kind, payload)
                elif kind == "job_done":
                    callback = payload.get("callback")
                    if callback is not None:
                        callback(payload.get("result"))
                elif kind == "job_error":
                    self._evt_job_error(payload)
                elif kind == "async":
                    handler = getattr(self, payload.get("handler", ""), None)
                    if handler is not None:
                        handler(payload.get("data"))
            except Exception as exc:  # noqa: BLE001 - 单个事件处理失败不能停泵
                self._report_callback_exception(type(exc), exc, exc.__traceback__)
        if not self._closing:
            self._after_poll = self.root.after(80, self._poll_queue)

    def _evt_job_error(self, payload: Dict[str, Any]) -> None:
        error = payload.get("error")
        name = payload.get("name", "")
        callback = payload.get("callback")
        if callback is not None:
            try:
                callback(error)
            except Exception as exc:  # noqa: BLE001
                log.error("错误回调执行失败：%s", exc)
        if payload.get("silent"):
            return
        log.error("%s失败：%s", name, error)
        messagebox.showerror("操作失败", str(error), parent=self.root)

    def _report_callback_exception(self, exc_type, error, traceback) -> None:
        """pythonw 无控制台：按钮/后台回调错误也必须在窗口中可见。"""
        log.error("界面操作失败：%s", error, exc_info=(exc_type, error, traceback))
        for dialog in list(self._busy_dialogs):
            self.hide_busy(dialog)
        if not self._closing:
            messagebox.showerror("操作失败", "操作未完成：%s\n详细信息已记录到日志。" % error, parent=self.root)

    # —— 后台任务 ——

    def run_async(self, fn: Callable[[], Any], *, on_done: Optional[Callable[[Any], None]] = None,
                  on_error: Optional[Callable[[BaseException], None]] = None, name: str = "操作",
                  silent_error: bool = False) -> threading.Thread:
        def runner() -> None:
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001
                # 只投递事件；on_error 由主线程调用（后台线程不能碰 Tk）
                if not self._closing:
                    self.queue.put(("job_error", {"name": name, "error": exc, "callback": on_error,
                                                  "silent": silent_error}))
                return
            if not self._closing and on_done is not None:
                self.queue.put(("job_done", {"name": name, "result": result, "callback": on_done}))

        thread = threading.Thread(target=runner, daemon=True, name="zlib-gui-%s" % name)
        thread.start()
        return thread

    def post_to_ui(self, handler: str, data: Any = None) -> None:
        """供后台线程回主线程执行 self.<handler>(data)。"""
        self.queue.put(("async", {"handler": handler, "data": data}))

    def show_busy(self, title: str, message: str) -> tk.Toplevel:
        dialog = show_busy(self.root, title, message)
        self._busy_dialogs.append(dialog)
        return dialog

    def hide_busy(self, dialog: tk.Toplevel) -> None:
        try:
            dialog.destroy()
        except Exception:
            pass
        if dialog in self._busy_dialogs:
            self._busy_dialogs.remove(dialog)

    # —— 状态栏 ——

    def _refresh_status_loop(self) -> None:
        if self._closing:
            return
        try:
            stats = self.ctx.stats()
            if hasattr(self, 'instance_lock'):
                self.instance_lock.poll_activation(self.root)
            self.statusbar.update(stats)
            self._update_taskbar(stats)
            self._update_tray_tooltip(stats)
            self._refresh_queue_rows_live()
            self.update_queue_summary()
            if getattr(self.ctx, "notices", None) is not None and self.ctx.notices.unread():
                self._update_notice_badge()   # 窗口从托盘恢复时重新摆角标
            if self.current_page == 'home':
                self._refresh_home_cards(stats)
        except Exception as exc:  # noqa: BLE001
            log.debug("状态栏刷新失败：%s", exc)
        if not self._closing:
            self._after_status = self.root.after(1000, self._refresh_status_loop)

    def _refresh_queue_rows_live(self) -> None:
        """只更新正在下载的行（速度/进度），避免整表重建。"""
        now = time.monotonic()
        if now - self._last_task_refresh < 0.8:
            return
        self._last_task_refresh = now
        try:
            current = {t.id: t for t in self.ctx.downloads.queue.all()}
            table = getattr(self, "queue_table", None)
            if table is None:
                return
            for task_id, iid in list(self._task_rows.items()):
                task = current.get(task_id)
                if task is None:
                    continue
                if task.status in (TaskStatus.DOWNLOADING.value, TaskStatus.WAITING.value):
                    from .widgets import apply_task_row
                    apply_task_row(table, iid, task)
        except Exception:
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

    # —— 任务栏进度 ——

    _TASKBAR_UNFINISHED = (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.DOWNLOADING.value,
                           TaskStatus.PAUSED.value, TaskStatus.WAITING_ACCOUNT.value,
                           TaskStatus.WAITING_QUOTA.value, TaskStatus.WAITING_NETWORK.value)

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

    # —— 下载事件 ——

    def _evt_task(self, kind: str, payload: Dict[str, Any]) -> None:
        task = payload.get("task") or {}
        task_id = task.get("id") or ""
        if not task_id:
            return
        from ..models import DownloadTask
        from .widgets import apply_task_row
        model = DownloadTask.from_dict(task)
        table = getattr(self, "queue_table", None)
        if table is None:
            return
        # 移出之后可能收到较晚投递的进度/更新事件，不能据此重新创建列表行。
        if kind != 'task_removed' and self.ctx.downloads.queue.get(task_id) is None:
            return
        if kind != 'task_removed' and not self.queue_accepts_task(model):
            iid = self._task_rows.pop(task_id, None)
            if iid:
                table.delete(iid)
        elif kind == "task_removed":
            iid = self._task_rows.pop(task_id, None)
            if iid:
                table.delete(iid)
            self._refresh_book_download_markers()
            return
        else:
            iid = self._task_rows.get(task_id)
            if iid is None or not table.exists(iid):
                iid = "task-" + task_id
                self._task_rows[task_id] = iid
                apply_task_row(table, iid, model, add=True)
            else:
                apply_task_row(table, iid, model)
        self.queue_checks.sync()
        self.update_queue_summary()
        if kind == "task_updated" and model.status == TaskStatus.COMPLETED.value:
            self.ctx.invalidate_today_count()
            self._notify_download_complete(model)
            if self.current_page == "history":
                self.refresh_history()
            self._refresh_home_cards()
            self._refresh_home_recent()
            if self.current_page == 'library':
                self.refresh_library()
        if kind == "task_updated" and model.status == TaskStatus.FAILED.value:
            self._record_failure_notice(model)
        if kind in ("task_added", "task_updated"):
            self._refresh_book_download_markers()

    # —— 列布局：重要列优先，列显示和手动列宽按页面保存 ——

    def _configure_table_layouts(self):
        profiles = {
            "search": (self.search_table, ["checked", "title", "author", "douban_rating", "year", "extension", "size", "status"]),
            "newbooks": (self.newbooks_table, ["title", "author", "douban_rating", "year", "language", "extension", "size", "first_seen", "status"]),
            # 队列默认列精简：进度条与百分比在最左列，速度在底部“当前下载”条里；豆瓣评分对排队中的书意义不大
            "queue": (self.queue_table, ["status", "title", "year", "extension", "size", "completed_at", "error"]),
            "history": (self.history_table, ["time", "title", "author", "douban_rating", "year", "extension", "size", "account"]),
            "home_recent": (self.home_recent_table, ["time", "title", "douban_rating", "year", "extension", "account"]),
            "home_new": (self.home_new_table, ["title", "author", "douban_rating", "year", "language", "extension", "status"]),
            'library': (self.library_table, ['checked', 'status', 'title', 'douban_rating', 'year', 'extension', 'read', 'tags']),
        }
        # 队列列较多：格式列不需要搜索页“EPUB +2”的宽度，其它列也略收，最小窗口下给书名留足空间
        column_widths = {"queue": {"checked": 44, "status": 72, "year": 52, "extension": 56, "size": 76,
                                   "progress": 56, "speed": 84, "completed_at": 92, "error": 96,
                                   "douban_rating": 72},
                         # 收录页多了“首次发现”列：语言、状态列略收，最小窗口下书名仍有空间
                         "newbooks": {"checked": 44, "first_seen": 76, "language": 62, "status": 76,
                                      "extension": 50, "author": 92, "size": 62, "year": 44,
                                      "douban_rating": 66},
                         "history": {"checked": 46, "time": 116, "author": 100, "year": 44,
                                     "extension": 50, "size": 64, "account": 84, "douban_rating": 72},
                         "library": {"checked": 44, "status": 80, "year": 46, "extension": 66,
                                     "read": 56, "tags": 96, "douban_rating": 72},
                         "home_recent": {"author": 108},
                         "home_new": {"author": 108, "status": 76},
                         # 账户表列多、内容短：默认可见列合计要能装进最小窗口的 786px
                         "accounts": {"no": 48, "name": 160, "status": 116, "today": 84,
                                      "remaining": 84, "domain": 132, "last_used": 118,
                                      "email": 190, "last_error": 240}}
        # 布局修订号：默认列或列宽有较大调整时加一，旧版保存的布局（列被截断、出现横向滚动条）作废一次
        layout_revisions = {"queue": 2}
        for key, (table, columns) in profiles.items():
            saved = self.ctx.settings.table_layouts.get(key)
            table.layout_rev = layout_revisions.get(key, 1)
            if isinstance(saved, dict) and int(saved.get("rev", 1) or 1) < table.layout_rev:
                saved = None
            table.configure_layout(columns, saved=saved,
                                   column_widths=column_widths.get(key),
                                   on_change=lambda layout, name=key: self._save_table_layout(name, layout))

    def table_sort_state(self, key):
        """读取某页上次保存的排序：返回 (列名, 是否降序)；没保存过或数据异常时给 ('', False)。"""
        sorts = self.ctx.settings.table_sorts
        saved = sorts.get(key) if isinstance(sorts, dict) else None
        if not isinstance(saved, dict):
            return "", False
        return str(saved.get("key") or ""), bool(saved.get("desc"))

    def _save_table_sort(self, key, column, descending):
        self.ctx.settings.table_sorts[key] = {"key": str(column), "desc": bool(descending)}
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存排序状态失败：%s", exc)

    def _save_table_layout(self, key, layout):
        self.ctx.settings.table_layouts[key] = layout
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存列布局失败：%s", exc)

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

    def _add_notice(self, kind: str, title: str, detail: str = "", *, task_id: str = "") -> None:
        """写通知中心并刷新侧栏角标；本身不弹窗，不阻断下载。"""
        center = getattr(self.ctx, "notices", None)
        if center is None:
            return
        try:
            center.add(kind, title, detail, task_id=task_id)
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

    def show_first_run_wizard(self):
        """打开首次启动向导（仅全新数据目录的第一次启动会自动调用）。"""
        from .first_run import show_first_run_wizard
        return show_first_run_wizard(self)

    def show_release_highlights(self):
        """打开“本次更新亮点”；当前版本没有配置亮点时静默返回 None。"""
        from .highlights import show_release_highlights
        return show_release_highlights(self)

    # —— 下载入队（含重复检测）——

    def add_books_to_queue(self, books: List[Book], *, source: str = "search",
                           parent: Optional[tk.Misc] = None, planned=False, download_mode="") -> int:
        if any(str(book.id).startswith('local:') for book in books):
            self.toast('所选包含本地导入书目，请使用打开文件；网站版本可另按书名搜索', 'warning')
            return 0
        from .batch_actions import enqueue_batch
        return enqueue_batch(self, books, source=source, parent=parent, planned=planned, download_mode=download_mode)

    def _ask_batch_duplicates(self, books):
        from .batch_actions import ask_duplicates
        return ask_duplicates(self, books)

    def show_batch_result(self):
        from .batch_actions import show_batch_result
        show_batch_result(self)

    def _ask_duplicate(self, entry: Dict[str, Any], book: Book) -> str:
        dialog = tk.Toplevel(self.root)
        dialog.title("该版本已经下载")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        result = {"value": "cancel"}
        title = entry.get("title") or book.title
        path = entry.get("file_path") or ""
        ttk.Label(dialog, text="该版本已经下载：\n%s（%s）\n%s" % (title, book.display_extension, path),
                  padding=(16, 12), justify="left").pack(anchor="w")

        def choose(value: str) -> None:
            result["value"] = value
            dialog.destroy()

        buttons = ttk.Frame(dialog, padding=(16, 4, 16, 14))
        buttons.pack(fill="x")
        for text, value in (("打开文件", "open_file"), ("打开目录", "open_dir"),
                            ("仍然重新下载", "redownload"), ("取消", "cancel")):
            action_button(buttons, text=text, command=lambda v=value: choose(v)).pack(side="left", padx=4)
        dialog.grab_set()
        dialog.wait_window()
        return result["value"]

    # —— 打开文件/目录/链接 ——

    def open_path(self, path: str) -> None:
        path = self._normalize_path(path)
        if not path:
            messagebox.showwarning("打开失败", "没有文件路径", parent=self.root)
            return
        if not os.path.exists(path):
            self.missing_file(path)
            return
        try:
            from ..osutil import open_with_default
            open_with_default(path)
        except OSError as open_error:
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
                messagebox.showinfo("打开文件", "无法用默认程序打开文件：%s\n已在文件夹中定位，请选择阅读器打开。" % open_error,
                                    parent=self.root)
            except Exception as exc:
                messagebox.showerror("打开失败", str(exc), parent=self.root)

    @staticmethod
    def _normalize_path(path: str) -> str:
        path = str(path or "").strip().strip('"')
        return os.path.abspath(os.path.expanduser(os.path.expandvars(path))) if path else ""

    def open_with_dialog(self, path: str) -> None:
        """弹出“打开方式”对话框选择程序打开文件；本机没有该功能时退回默认程序。"""
        path = self._normalize_path(path)
        if not path:
            messagebox.showwarning("打开方式", "没有文件路径", parent=self.root)
            return
        if not os.path.isfile(path):
            self.missing_file(path)
            return
        try:
            from ..osutil import open_with_choice
            open_with_choice(path)
        except OSError as exc:
            messagebox.showerror("打开方式", str(exc), parent=self.root)

    def open_directory(self, path: str) -> None:
        try:
            path = (self._normalize_path(path) or self._normalize_path(self.ctx.settings.download_dir)
                    or self._normalize_path(config.default_download_dir()))
            if not path:
                raise ValueError("没有可用的下载目录，请在设置中选择目录")
            os.makedirs(path, exist_ok=True)
            from ..osutil import open_with_default
            open_with_default(path)
        except Exception as exc:
            log.warning("打开目录失败：%s", exc)
            messagebox.showerror("打开目录失败", str(exc), parent=self.root)

    def missing_file(self, path: str) -> None:
        """文件被移走或删除：不弹错误框，提示一行并提供“在下载目录里查找”。"""
        name = os.path.basename(path) or path
        log.warning("文件已被移动或删除：%s", path)
        self.toast("文件已被移动或删除：%s" % name, "warning", action=("在下载目录里查找", lambda: self.find_moved_file(path)))

    def find_moved_file(self, path: str) -> None:
        """在下载目录（最多 4 层子目录）里找同名文件；找到就在资源管理器里选中它。"""
        name = os.path.basename(path)
        root_dir = self._normalize_path(self.ctx.settings.download_dir) or self._normalize_path(config.default_download_dir())

        def work():
            from ..osutil import find_file_named
            return find_file_named(root_dir, name, max_depth=4)

        def done(found):
            if not found:
                self.toast("下载目录里没有找到“%s”；可在书库用“修复路径”重新定位" % name, "warning")
                return
            self.reveal_file(found)
            self.toast("找到同名文件：%s（书库“修复路径”可更新记录）" % found, "success")
        self.run_async(work, on_done=done, name="查找移动的文件", silent_error=True)

    def reveal_file(self, path: str) -> None:
        from ..shell import reveal_file
        if path and not os.path.exists(self._normalize_path(path)):
            self.missing_file(self._normalize_path(path))
            return
        # PIDL 解析和资源管理器调用在后台执行，避免慢目录使界面停止响应。
        self.run_async(lambda: reveal_file(path), name='打开所在目录并选中文件')

    def open_url(self, url: str) -> None:
        url = (url or "").strip()
        if not url:
            messagebox.showwarning("打开链接", "没有可用的网页链接", parent=self.root)
            return
        try:
            import webbrowser

            if not webbrowser.open(url):
                raise OSError("系统未能启动默认浏览器，请检查浏览器设置")
        except Exception as exc:
            messagebox.showerror("打开链接失败", str(exc), parent=self.root)

    def book_url(self, book: Book) -> str:
        """书目详情页链接（右键“复制书目链接”与“打开书目链接”共用）。"""
        if str(book.id).startswith('local:'):
            return ''
        url = book.href
        if not url and book.id:
            url = "%s/book/%s" % (self.ctx.current_domain().rstrip("/"), book.id)
            if book.hash:
                url += "/" + book.hash
        return url or ""

    def open_book_page(self, book: Book) -> None:
        url = self.book_url(book)
        if not url:
            messagebox.showinfo("打开书目链接", "这本书没有书目链接，无法打开。", parent=self.root)
            return
        self.open_url(url)

    # —— 封面 ——

    def load_covers(self, pairs: List[Tuple[str, str]], *, search_request_id=None) -> None:
        self.covers.load(pairs, search_request_id=search_request_id)

    def _apply_covers(self, loaded) -> None:
        self.covers.apply(loaded)

    def queue_table_exists(self, iid: str) -> bool:
        for table in (getattr(self, "search_table", None), getattr(self, "newbooks_table", None),
                      getattr(self, "home_new_table", None), getattr(self, "queue_table", None)):
            if table is not None and table.exists(iid):
                return True
        return False

    # —— 启动检查 ——

    def _startup_refresh(self) -> None:
        def work():
            return self.ctx.accounts.refresh_all(force=True)

        def done(results):
            log.info("启动额度刷新完成：%s", results)
            if hasattr(self, "_refresh_accounts_table"):
                self._refresh_accounts_table()

        self.run_async(work, on_done=done, name="刷新账户额度", silent_error=True)

    def _startup_detect_domains(self) -> None:
        def done(checks):
            usable = [c for c in checks if c.usable]
            if usable:
                log.info("域名检测：可用 %d 个，首选 %s", len(usable), usable[0].domain)
            else:
                log.warning("域名检测：没有发现可用域名")

        self.ctx.detect_domains_async(done)

    def _notify_db_recovery(self) -> None:
        """数据库损坏被自动重建（数据已换成空库）：告诉用户原文件保留在哪、怎么找回数据。"""
        preserved = getattr(self.ctx.db, "recovered_corruption", "")
        if not preserved or self._closing:
            return
        detail = chr(10).join([
            "检测到本地数据库损坏，程序已新建空数据库继续运行。",
            "",
            "损坏文件已保留：",
            preserved,
            "",
            "如需找回下载记录，可在“设置 → 数据”中从最近备份恢复。",
        ])
        messagebox.showinfo("数据库已重建", detail, parent=self.root)

    # —— 关闭 ——

    def _on_close(self) -> None:
        if self._closing:
            return
        # 关闭按钮：收进系统托盘继续后台运行；托盘不可用或明确退出时才真正退出
        if not getattr(self, '_force_exit', False) and self._hide_to_tray('关闭窗口'):
            return
        catalog_dialogs = list(getattr(self, '_catalog_dialogs', ()))
        for dialog in catalog_dialogs:
            dialog.close()
        deadline = time.monotonic() + 2
        for dialog in catalog_dialogs:
            thread = getattr(dialog, 'thread', None)
            if isinstance(thread, threading.Thread) and thread.is_alive():
                thread.join(max(0, deadline-time.monotonic()))
        if any(isinstance(getattr(d, 'thread', None), threading.Thread) and d.thread.is_alive() for d in catalog_dialogs):
            self._force_exit = True
            self._after_catalog_close = self.root.after(100, self._on_close)
            return
        getattr(self, '_catalog_dialogs', set()).clear()
        self._save_window_state()
        self._closing = True
        for cancellation in getattr(self, '_catalog_cancel_events', ()):
            cancellation.set()
        try:
            self.tray.stop()
        except Exception:  # noqa: BLE001
            pass
        self.covers.shutdown()
        self.douban_loader.close()
        self.taskbar.close()
        for table in (self.search_table, self.newbooks_table, self.queue_table, self.history_table, self.library_table):
            table.tooltip.hide()
        for preview in getattr(self, "_cover_previews", ()):
            preview.hide()
        if getattr(self, "_toast", None) is not None:
            self._toast.hide()   # 取消自动隐藏计时，避免窗口销毁后回调报错
        for after_id in [self._after_poll, self._after_status, self._after_tray,
                         getattr(self, '_after_newbooks_refresh', None),
                         getattr(self, '_after_ratings_changed', None),
                         getattr(self, '_after_newbooks_retry', None),
                         getattr(self, '_marker_after', None), getattr(self, '_after_maintenance', None),
                         *self._after_startup]:
            if after_id:
                try:
                    self.root.after_cancel(after_id)
                except Exception:
                    pass
        try:
            log.removeHandler(self.log_handler)
        except Exception:
            pass
        if hasattr(self, 'instance_lock'):
            self.instance_lock.close()
        self.ctx.downloads.event_sink = None
        self.ctx.downloads.queue.event_sink = None
        try:
            self.ctx.close()
        except Exception:
            pass
        # 回调闭包和 root → app 绑定不能在窗口销毁后留给后台 GC 释放 Tk 变量。
        while True:
            try:
                self.queue.get_nowait()
            except queue.Empty:
                break
        if "report_callback_exception" in self.root.__dict__:
            del self.root.report_callback_exception
        try:
            self.root.destroy()
        except Exception:
            pass
