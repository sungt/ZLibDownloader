# -*- coding: utf-8 -*-
"""Z-Library 下载器主窗口：左侧导航 + 页面容器 + 状态栏 + 事件泵。

线程规则（与 weread_dl 相同）：
- 所有网络/磁盘工作都在后台线程，通过 self.queue 投递事件；
- 主线程 _poll_queue 分发到 _evt_* / 回调；
- 后台线程绝不触碰 Tk。
"""

from __future__ import annotations

import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import APP_NAME, APP_VERSION
from .. import config
from ..logs import QueueLogHandler, log
from ..models import Book, TaskStatus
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
from .newbook_rules_view import NewbookRulesMixin
from .vision_view import VisionMixin
from .booklist_view import BooklistMixin
from .vision_profiles import VisionProfilesMixin
from .window_tray import WindowTrayMixin
from .app_shortcuts import ShortcutsMixin
from .app_notify import NotifyMixin
from .file_open import FileOpenMixin
from .table_layouts import TableLayoutMixin
from .widgets import action_button, set_button_role, setup_theme, show_busy, install_input_context_menu
from .theme import brand_mark, current_mode, THEME_LABELS

from .covers import CoverLoader
from .douban_ratings import DoubanRatingLoader
from .nav_panel import NavPanel
from .stats_view import StatsMixin
from .pages import PAGES
from .statusbar import StatusBar
from .taskbar import TaskbarProgress
from .tray import TrayIcon


class ZLibraryApp(WindowTrayMixin, ShortcutsMixin, NotifyMixin, FileOpenMixin, TableLayoutMixin, BookActionsMixin, HomeMixin, SearchMixin, SearchToolsMixin, NewBooksMixin, NoticesMixin, QueueMixin, HistoryMixin, LibraryMixin, DataActionsMixin,
                   EpubPreviewMixin, CoverGridMixin, CommandPaletteMixin, AccountsMixin, SettingsMixin, NetworkMixin, LogsMixin, AboutMixin,
                   WatchMixin, StatsMixin, NewbookRulesMixin, VisionMixin, BooklistMixin, VisionProfilesMixin):
    def __init__(self, root: tk.Tk, context) -> None:
        # Tk 变量 / 图片 / 字体若在后台线程被回收，交回主线程释放（见 tk_threadsafe，防 Windows 崩溃）
        from . import tk_threadsafe
        tk_threadsafe.install()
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
        self._after_quota_probe: Optional[str] = None
        self._quota_probe_running = False
        self._quota_probe_failures = 0
        self._quota_probe_delay = self.QUOTA_UNKNOWN_RETRY_MS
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
        # 额度未知（跨天重置、启动刷新失败、设置里关掉了启动刷新）时后台自动补刷，让首页尽快显示准确数字
        self._after_startup.append(self.root.after(self.QUOTA_UNKNOWN_FIRST_DELAY_MS,
                                                   self._schedule_quota_probe))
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
        # 低频页面（网络诊断 / 日志 / 帮助）收进“更多”：默认收起，小窗口下侧栏不必滚动
        self.nav_more_frame = ttk.Frame(scroller, style="Sidebar.TFrame")
        self.nav_more_button = None
        for index, page in enumerate(PAGES):
            if page.folded and self.nav_more_button is None:
                self.nav_more_button = action_button(scroller, text="更多", role="nav", icon="settings",
                                                     command=self.toggle_nav_more)
                self.nav_more_button.pack(fill="x", pady=1)
            if page.section and not compact:
                ttk.Label(scroller, text=page.section, style="SidebarSection.TLabel").pack(
                    anchor="w", padx=14, pady=((0 if index == 0 else 10), 3))
            parent = self.nav_more_frame if page.folded else scroller
            button = action_button(parent, text=page.label, role="nav", icon=page.icon,
                                   command=lambda k=page.key: self.show_page(k))
            button.pack(fill="x", pady=1)
            self._nav_buttons[page.key] = button
        self.toggle_nav_more(bool(getattr(self.ctx.settings, "nav_more_open", False)), save=False)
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

    # 输入控件里按 Ctrl+V 是普通粘贴，不拦截
    _TEXT_INPUT_CLASSES = ("Entry", "TEntry", "Text", "TCombobox", "Spinbox", "TSpinbox", "Listbox")

    def toggle_nav_more(self, show=None, *, save: bool = True) -> None:
        """展开 / 收起侧栏“更多”分组；状态记在设置里。"""
        frame = getattr(self, "nav_more_frame", None)
        if frame is None or self.nav_more_button is None:
            return
        visible = bool(frame.winfo_manager())
        show = (not visible) if show is None else bool(show)
        if show and not visible:
            frame.pack(fill="x", after=self.nav_more_button)
        elif not show and visible:
            frame.pack_forget()
        self.nav_more_button.configure(text="更多 ▴" if show else "更多 ▾")
        if save and bool(getattr(self.ctx.settings, "nav_more_open", False)) != show:
            self.ctx.settings.nav_more_open = show
            try:
                self.ctx.config_manager.save(self.ctx.settings)
            except OSError as exc:
                log.warning("保存侧栏展开状态失败：%s", exc)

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
        if any(page.key == key and page.folded for page in PAGES):
            self.toggle_nav_more(True, save=False)   # 进入收起分组里的页面：把分组展开，当前项可见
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

    TYPING_WIDGET_CLASSES = ('Entry', 'TEntry', 'Text', 'TCombobox', 'Spinbox', 'TSpinbox')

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
        elif page == 'vision':
            self.vision_status_var.set('已就绪；选择图片后点「AI 识别书名」，或直接编辑清单后点「开始匹配」。')
        elif page == 'booklist':
            self.booklist_status_var.set('已就绪；选择书单 / 粘贴文本后点「AI 提取书名」，核对清单再点「开始匹配」。')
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
        kind = payload = None   # 本轮最后一个事件的回调与结果在主线程放手
        from .tk_threadsafe import drain
        drain()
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

    # —— 任务栏进度 ——

    _TASKBAR_UNFINISHED = (TaskStatus.PLANNED.value, TaskStatus.WAITING.value, TaskStatus.DOWNLOADING.value,
                           TaskStatus.PAUSED.value, TaskStatus.WAITING_ACCOUNT.value,
                           TaskStatus.WAITING_QUOTA.value, TaskStatus.WAITING_NETWORK.value)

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
            self.report_site_block(results)

        self.run_async(work, on_done=done, name="刷新账户额度", silent_error=True)

    # 额度未知时后台补刷：首次延迟、之后每次的间隔、连续失败的退避上限
    QUOTA_UNKNOWN_FIRST_DELAY_MS = 3000
    QUOTA_UNKNOWN_RETRY_MS = 60 * 1000
    QUOTA_UNKNOWN_BACKOFF_MAX_MS = 15 * 60 * 1000

    def _schedule_quota_probe(self, delay_ms: int = 0) -> None:
        """排一次“额度未知就补刷”的检查。已排过就不重复排。"""
        if self._closing or self._after_quota_probe:
            return
        try:
            self._after_quota_probe = self.root.after(max(0, int(delay_ms)), self._quota_probe_tick)
        except tk.TclError:
            self._after_quota_probe = None

    def _quota_probe_tick(self) -> None:
        """首页显示“未知”时到点问一次网站，让剩余额度变成准确的数字。

        `apply_daily_reset` 跨天后把 `downloads_remaining` 置回 -1（网站没说过今天还剩多少，
        不能拿昨天的数字冒充），此后除重启或手动刷新就没人再去问。程序常年开着时，
        首页会一直停在“未知”。这里先做一次跨天检查，再在后台只补刷“额度未知”的账户，
        不动其它账户；失败按指数退避（最长 15 分钟）重试，成功后恢复正常节奏。
        """
        self._after_quota_probe = None
        if self._closing:
            return
        try:
            # 跨天时把额度标记为未知（与 select_available_account 同一条路径）；
            # 否则零点后 downloads_remaining 还留着昨天的数字，探测永远不触发。
            if self.ctx.accounts.apply_daily_reset() and self.current_page == 'home':
                self._refresh_home_cards()
        except Exception as exc:  # noqa: BLE001 - 跨天检查失败不影响界面
            log.debug("额度跨天检查失败：%s", exc)
        try:
            ids = self.ctx.accounts.quota_unknown_ids()
        except Exception as exc:  # noqa: BLE001 - 探测失败不影响界面
            log.debug("查询未知额度账户失败：%s", exc)
            ids = []
        if not ids:
            self._quota_probe_failures = 0
            self._quota_probe_delay = self.QUOTA_UNKNOWN_RETRY_MS
            self._schedule_quota_probe(self.QUOTA_UNKNOWN_RETRY_MS)
            return
        if getattr(self, "_quota_probe_running", False):
            self._schedule_quota_probe(self.QUOTA_UNKNOWN_RETRY_MS)
            return
        self._quota_probe_running = True
        log.info("剩余额度未知，后台补刷 %d 个账户：%s", len(ids), ", ".join(ids))

        def work():
            return self.ctx.accounts.refresh_all(force=True, ids=ids, max_workers=4)

        def done(results):
            self._quota_probe_running = False
            ok = any(self.ctx.accounts.get(aid) is not None
                     and self.ctx.accounts.get(aid).quota_known for aid in ids)
            if ok:
                self._quota_probe_failures = 0
                self._quota_probe_delay = self.QUOTA_UNKNOWN_RETRY_MS
                log.info("额度补刷完成：%s", results)
            else:
                self._quota_probe_failures = int(getattr(self, "_quota_probe_failures", 0)) + 1
                delay = min(self.QUOTA_UNKNOWN_BACKOFF_MAX_MS,
                            self.QUOTA_UNKNOWN_RETRY_MS * (2 ** self._quota_probe_failures))
                self._quota_probe_delay = delay
                log.info("额度补刷没有取到新数字（第 %d 次），%d 秒后再试：%s",
                         self._quota_probe_failures, delay // 1000, results)
            if self.current_page == 'home':
                self._refresh_home_cards()
            elif hasattr(self, "_refresh_accounts_table"):
                self._refresh_accounts_table()
            self._schedule_quota_probe(self._quota_probe_delay)

        def failed(exc):
            self._quota_probe_running = False
            self._quota_probe_failures = int(getattr(self, "_quota_probe_failures", 0)) + 1
            delay = min(self.QUOTA_UNKNOWN_BACKOFF_MAX_MS,
                        self.QUOTA_UNKNOWN_RETRY_MS * (2 ** self._quota_probe_failures))
            self._quota_probe_delay = delay
            log.debug("额度补刷异常（第 %d 次）：%s", self._quota_probe_failures, exc)
            self._schedule_quota_probe(delay)

        self.run_async(work, on_done=done, on_error=failed, name="补刷剩余额度", silent_error=True)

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
        from .tk_threadsafe import deferred_total, drain
        drain()
        if deferred_total():
            # 诊断：本次运行有多少 Tk 对象原本会在后台线程里析构（旧版里这是潜在的崩溃来源）
            log.info("本次运行有 %d 个 Tk 对象由后台线程交回主线程释放", deferred_total())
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
        self.vision_close()
        self.booklist_close()
        self.taskbar.close()
        for table in (self.search_table, self.newbooks_table, self.queue_table, self.history_table, self.library_table):
            table.tooltip.hide()
        for preview in getattr(self, "_cover_previews", ()):
            preview.hide()
        if getattr(self, "_toast", None) is not None:
            self._toast.hide()   # 取消自动隐藏计时，避免窗口销毁后回调报错
        for after_id in [self._after_poll, self._after_status, self._after_tray,
                         getattr(self, '_after_quota_probe', None),
                         getattr(self, '_after_tray_focus', None),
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
