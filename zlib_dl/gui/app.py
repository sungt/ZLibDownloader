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
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..config import APP_NAME, APP_VERSION
from .. import config
from ..logs import QueueLogHandler, log
from ..models import Book, DownloadTask, TaskStatus
from ..netutil import human_size
from .accounts_view import AccountsMixin
from .book_actions import BookActionsMixin
from .history_view import HistoryMixin
from .home_view import HomeMixin
from .logs_view import LogsMixin
from .newbooks_view import NewBooksMixin
from .queue_view import QueueMixin
from .search_view import SearchMixin
from .search_tools import SearchToolsMixin
from .library_view import LibraryMixin
from .data_actions import DataActionsMixin
from .about_view import AboutMixin
from .settings_view import SettingsMixin
from .widgets import action_button, set_button_role, DataTable, setup_theme, show_busy
from .theme import brand_mark, current_mode, THEME_LABELS

try:
    from PIL import Image, ImageTk
    HAVE_PIL = True
except Exception:  # 没有 Pillow 也不影响主要功能，只是不显示封面
    HAVE_PIL = False

NAV_ITEMS = [
    ("home", "首页"),
    ("search", "搜索"),
    ("newbooks", "最近收录"),
    ("queue", "下载队列"),
    ("history", "下载历史"),
    ("library", "本地书库"),
    ("accounts", "账户管理"),
    ("settings", "设置"),
    ("logs", "日志"),
    ('about', '帮助与关于'),
]


class ZLibraryApp(BookActionsMixin, HomeMixin, SearchMixin, SearchToolsMixin, NewBooksMixin, QueueMixin, HistoryMixin, LibraryMixin, DataActionsMixin,
                   AccountsMixin, SettingsMixin, LogsMixin, AboutMixin):
    def __init__(self, root: tk.Tk, context) -> None:
        self.root = root
        self.ctx = context
        self.tk = tk
        self.ttk = ttk
        self.queue: "queue.Queue[Tuple[str, Any]]" = queue.Queue()
        self._cover_refs: Dict[str, Any] = {}
        self._cover_paths: Dict[str, str] = {}
        self._cover_expected = {}
        self._cover_futures = {}
        self._cover_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix='zlib-cover')
        self._task_rows: Dict[str, str] = {}
        self._pages: Dict[str, ttk.Frame] = {}
        self._nav_buttons: Dict[str, ttk.Button] = {}
        self._busy_dialogs: List[tk.Toplevel] = []
        self._last_task_refresh = 0.0
        self._closing = False
        self._after_poll: Optional[str] = None
        self._after_status: Optional[str] = None
        self._after_startup: List[str] = []
        self.root.report_callback_exception = self._report_callback_exception

        self._setup_window()
        self._build_layout()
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
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # 启动时刷新账户额度（设置开关）与后台域名探测
        if self.ctx.settings.refresh_quota_on_start:
            self._after_startup.append(self.root.after(800, self._startup_refresh))
        if self.ctx.settings.auto_detect_domain:
            self._after_startup.append(self.root.after(1200, self._startup_detect_domains))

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
        try:
            self.root.iconbitmap(default="")
        except Exception:
            pass

    def _build_layout(self) -> None:
        outer = ttk.Frame(self.root)
        outer.pack(fill="both", expand=True)

        # 左侧导航
        compact = self.ctx.settings.compact_nav
        nav = self.nav_frame = ttk.Frame(outer, width=self.nav_width(), padding=(10, 18, 10, 14), style="Sidebar.TFrame")
        nav.pack(side="left", fill="y")
        nav.pack_propagate(False)
        brand = ttk.Frame(nav, style="Sidebar.TFrame")
        brand.pack(fill="x", padx=8)
        mark = brand_mark(brand, round(30 * self._ui_scale))
        mark.pack(side="left", padx=(0, 10))
        words = ttk.Frame(brand, style="Sidebar.TFrame")
        words.pack(side="left", fill="x")
        ttk.Label(words, text="Z-Library", style="Brand.TLabel").pack(anchor="w")
        if not compact:
            ttk.Label(words, text="图书管理与下载", style="Sidebar.TLabel").pack(anchor="w")
        ttk.Frame(nav, style="SidebarLine.TFrame", height=1).pack(fill="x", padx=8, pady=(16, 10))
        action_button(nav, text='退出程序', icon='power', role='nav', command=self.quit_explicitly).pack(side='bottom', fill='x', pady=(4, 0))
        self.theme_toggle = action_button(nav, text='深色模式', icon='moon', role='nav', command=self.toggle_theme)
        self.theme_toggle.pack(side='bottom', fill='x', pady=(4, 0))
        self.update_theme_toggle()
        ttk.Frame(nav, style="SidebarLine.TFrame", height=1).pack(side='bottom', fill="x", padx=8, pady=(8, 4))
        nav_icons = {"home": "home", "search": "search", "newbooks": "book", "queue": "queue",
                     "history": "history", "library": 'book', "accounts": "user", "settings": "settings", "logs": "file", 'about': 'book'}
        sections = {"home": "浏览", "queue": "下载", "accounts": "管理"}
        for key, label in NAV_ITEMS:
            if key in sections and not compact:
                ttk.Label(nav, text=sections[key], style="SidebarSection.TLabel").pack(
                    anchor="w", padx=14, pady=((0 if key == "home" else 10), 3))
            button = action_button(nav, text=label, role="nav", icon=nav_icons[key], command=lambda k=key: self.show_page(k))
            button.pack(fill="x", pady=1)
            self._nav_buttons[key] = button

        # 主体
        body = ttk.Frame(outer)
        body.pack(side="left", fill="both", expand=True)
        self.page_container = ttk.Frame(body)

        # 状态栏：顶部一条细线，账户/额度加粗，其余为说明色
        status_wrap = ttk.Frame(body, style="Status.TFrame")
        status_wrap.pack(side="bottom", fill="x")
        ttk.Frame(status_wrap, style="StatusLine.TFrame", height=1).pack(fill="x")
        status = ttk.Frame(status_wrap, padding=(22, 7, 22, 8), style="Status.TFrame")
        status.pack(fill="x")
        self.page_container.pack(fill="both", expand=True, padx=22, pady=(18, 12))
        self.status_vars = {
            "accounts": tk.StringVar(master=self.root, value="当前可用账户：-/ -"),
            "remaining": tk.StringVar(master=self.root, value="今日剩余可下载：-"),
            "queue": tk.StringVar(master=self.root, value="下载队列：0"),
            "downloading": tk.StringVar(master=self.root, value="正在下载：0"),
            "completed": tk.StringVar(master=self.root, value="已完成：0"),
            "failed": tk.StringVar(master=self.root, value="失败：0"),
            "domain": tk.StringVar(master=self.root, value="当前 API 域名：-"),
            "network": tk.StringVar(master=self.root, value="网络状态：-"),
        }
        order = ["accounts", "remaining", "queue", "downloading", "completed", "failed"]
        for index, key in enumerate(order):
            ttk.Label(status, textvariable=self.status_vars[key],
                      style="StatusStrong.TLabel" if key in ("accounts", "remaining") else "Status.TLabel").grid(
                row=0, column=index, padx=(0, 18), sticky="w")
        ttk.Label(status, textvariable=self.status_vars["domain"], style="Status.TLabel").grid(
            row=1, column=0, columnspan=4, sticky="w", pady=(3, 0))
        ttk.Label(status, textvariable=self.status_vars["network"], style="Status.TLabel").grid(
            row=1, column=4, columnspan=2, sticky="w", pady=(3, 0))
        status.columnconfigure(len(order), weight=1)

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
        builders = {
            "home": self._build_home_page,
            "search": self._build_search_page,
            "newbooks": self._build_newbooks_page,
            "queue": self._build_queue_page,
            "history": self._build_history_page,
            "library": self._build_library_page,
            "accounts": self._build_accounts_page,
            "settings": self._build_settings_page,
            "logs": self._build_logs_page,
            'about': self._build_about_page,
        }
        for key, builder in builders.items():
            frame = ttk.Frame(self.page_container)
            builder(frame)
            self._pages[key] = frame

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
        handler = getattr(self, "_on_show_%s" % key, None)
        if handler is not None:
            try:
                handler()
            except Exception as exc:  # noqa: BLE001
                log.warning("页面切换处理失败（%s）：%s", key, exc)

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
                  silent_error: bool = False) -> None:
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

        threading.Thread(target=runner, daemon=True, name="zlib-gui-%s" % name).start()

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
            self.status_vars["accounts"].set("当前可用账户：%d/%d" % (stats["accounts_usable"], stats["accounts_total"]))
            remaining = stats["remaining"]
            self.status_vars["remaining"].set("今日剩余可下载：%s" % (remaining if remaining is not None and remaining >= 0 else "未知"))
            self.status_vars["queue"].set("下载队列：%d" % stats["queue_total"])
            self.status_vars["downloading"].set("正在下载：%d" % stats["downloading"])
            self.status_vars["completed"].set("已完成：%d" % stats["completed"])
            self.status_vars["failed"].set("失败：%d" % stats["failed"])
            self.status_vars["domain"].set("当前 API 域名：%s" % (stats["domain"] or "-"))
            self.status_vars["network"].set("网络状态：%s" % stats["network_text"])
            self._refresh_queue_rows_live()
            self.update_queue_summary()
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
        if kind in ("task_added", "task_updated"):
            self._refresh_book_download_markers()

    # —— 列布局：重要列优先，列显示和手动列宽按页面保存 ——

    def _configure_table_layouts(self):
        profiles = {
            "search": (self.search_table, ["checked", "title", "author", "extension", "size", "status"]),
            "newbooks": (self.newbooks_table, ["title", "author", "language", "extension", "size", "status"]),
            "queue": (self.queue_table, ["status", "title", "extension", "size", "progress", "speed", "error"]),
            "history": (self.history_table, ["time", "title", "author", "extension", "size", "account"]),
            "home_recent": (self.home_recent_table, ["time", "title", "extension", "account"]),
            "home_new": (self.home_new_table, ["title", "author", "language", "extension"]),
            'library': (self.library_table, ['checked', 'status', 'title', 'extension', 'read', 'tags']),
        }
        for key, (table, columns) in profiles.items():
            table.configure_layout(columns, saved=self.ctx.settings.table_layouts.get(key),
                                   on_change=lambda layout, name=key: self._save_table_layout(name, layout))

    def _save_table_layout(self, key, layout):
        self.ctx.settings.table_layouts[key] = layout
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存列布局失败：%s", exc)

    def _notify_download_complete(self, task: DownloadTask) -> None:
        if self.ctx.settings.system_notifications:
            try:
                import ctypes
                from ctypes import wintypes
                from ..notifications import notify
                ancestor = ctypes.windll.user32.GetAncestor
                ancestor.argtypes = [wintypes.HWND, wintypes.UINT]
                ancestor.restype = wintypes.HWND
                hwnd = ancestor(self.root.winfo_id(), 2)
                remove = notify(hwnd, 'ZLibrary 下载完成', task.title or task.book_id)
                if remove:
                    self._after_startup.append(self.root.after(10000, remove))
            except Exception as exc:
                log.debug('系统通知未显示：%s', exc)
        if not self.ctx.settings.notify_on_complete:
            return
        try:
            self.root.bell()
            message = "下载完成：%s" % (task.title or task.book_id)
            self.root.title("%s v%s  ·  %s" % (APP_NAME, APP_VERSION, message))
            self.root.after(4000, lambda: self.root.title("%s v%s" % (APP_NAME, APP_VERSION)))
        except Exception:
            pass

    # —— 下载入队（含重复检测）——

    def add_books_to_queue(self, books: List[Book], *, source: str = "search",
                           parent: Optional[tk.Misc] = None, planned=False, download_mode="") -> int:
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
            messagebox.showwarning("文件不存在", "文件已被移动或删除：\n%s" % path, parent=self.root)
            return
        try:
            os.startfile(path)  # type: ignore[attr-defined]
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

    def open_directory(self, path: str) -> None:
        try:
            path = (self._normalize_path(path) or self._normalize_path(self.ctx.settings.download_dir)
                    or self._normalize_path(config.default_download_dir()))
            if not path:
                raise ValueError("没有可用的下载目录，请在设置中选择目录")
            os.makedirs(path, exist_ok=True)
            os.startfile(path)  # type: ignore[attr-defined]
        except Exception as exc:
            log.warning("打开目录失败：%s", exc)
            messagebox.showerror("打开目录失败", str(exc), parent=self.root)

    def reveal_file(self, path: str) -> None:
        from ..shell import reveal_file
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

    def open_book_page(self, book: Book) -> None:
        url = book.href
        if not url and book.id:
            url = "%s/book/%s" % (self.ctx.current_domain().rstrip("/"), book.id)
            if book.hash:
                url += "/" + book.hash
        self.open_url(url)

    # —— 封面 ——

    def load_covers(self, pairs: List[Tuple[str, str]], *, search_request_id=None) -> None:
        pairs = [(url, iid) for url, iid in pairs if url and iid]
        if not HAVE_PIL:
            return

        tables = [self.search_table, self.newbooks_table, self.home_new_table, self.library_table]
        live = {iid for table in tables for iid in table.tree.get_children()}
        for iid in set(self._cover_refs) | set(self._cover_paths) | set(self._cover_expected):
            if iid not in live:
                self._cover_refs.pop(iid, None)
                self._cover_paths.pop(iid, None)
                self._cover_expected.pop(iid, None)
        for iid, future in list(self._cover_futures.items()):
            if iid not in live:
                future.cancel()
                self._cover_futures.pop(iid, None)
        if not pairs:
            return
        visible = {iid for table in tables for iid in table.tree.get_children() if table.tree.bbox(iid)}
        pairs.sort(key=lambda pair: pair[1] not in visible)
        for url, iid in pairs:
            if iid not in live:
                continue
            self._cover_expected[iid] = url
            def done(path, row=iid, expected=url, generation=search_request_id):
                self._cover_futures.pop(row, None)
                if self._closing or self._cover_expected.get(row) != expected:
                    return
                if generation is not None and generation != self._search_request_id:
                    return
                if path:
                    self._apply_covers([(row, path)])
            future = self._cover_executor.submit(self.ctx.covers.get, url)
            self._cover_futures[iid] = future
            def complete(f, callback=done):
                if self._closing or f.cancelled():
                    return
                try:
                    path = f.result()
                except Exception:
                    return
                self.queue.put(('job_done', {'callback': callback, 'result': path}))
            future.add_done_callback(complete)

    def _apply_covers(self, loaded) -> None:
        tables = [t for t in (getattr(self, "search_table", None), getattr(self, "newbooks_table", None),
                              getattr(self, "home_new_table", None), getattr(self, "queue_table", None), getattr(self, 'library_table', None)) if t]
        for iid, path in loaded or []:
            if not any(table.exists(iid) for table in tables):
                continue
            try:
                with Image.open(path) as source:
                    image = source.copy()
                rowheight = int(self.style.lookup("Treeview", "rowheight") or 32)
                image.thumbnail((44, max(16, rowheight - 4)))
                photo = ImageTk.PhotoImage(image, master=self.root)
                self._cover_refs[iid] = photo
                self._cover_paths[iid] = path
                for table in tables:
                    if table.exists(iid):
                        table.tree.item(iid, image=photo)
            except Exception:
                continue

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

    # —— 关闭 ——

    def _on_close(self) -> None:
        if self._closing:
            return
        if (self.ctx.settings.close_to_background and not getattr(self, '_force_exit', False)
                and self.ctx.stats()['downloading'] and self.root.winfo_viewable()):
            self.root.iconify()
            return
        self._closing = True
        self._cover_executor.shutdown(wait=False, cancel_futures=True)
        for table in (self.search_table, self.newbooks_table, self.queue_table, self.history_table, self.library_table):
            table.tooltip.hide()
        for preview in getattr(self, "_cover_previews", ()):
            preview.hide()
        for after_id in [self._after_poll, self._after_status, *self._after_startup]:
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
