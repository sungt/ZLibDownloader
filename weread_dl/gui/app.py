# -*- coding: utf-8 -*-
"""GUI 主窗口：界面搭建、设置、事件泵（_poll_queue 分发 _evt_* 处理器）、托盘与退出。"""

from __future__ import annotations

import os
import re
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from ..config import APP_VERSION
from ..cookies import default_cookie_path, migrate_cookie_file
from ..logs import QueueLogHandler, log
from ..presets import DEFAULT_PRESET, join_presets, normalize_preset, parse_presets, preset_choices, preset_label
from ..sources.douban import DOUBAN_MATCH_PROFILES
from ..storage import BooklistShortcutStore, DownloadHistory, PersistentDownloadQueue, SavedResultStore, _booklist_shortcuts_path, _download_history_path, _download_queue_path, _load_gui_settings, _program_dir, _save_gui_settings, _saved_results_dir, pop_storage_notes
from .booklist_nav import BooklistNavMixin
from .category_view import CategoryMixin
from .douban_view import DoubanMixin
from .input_view import InputMixin
from .jobs import JobsMixin
from .library_view import LibraryMixin
from .platform import fit_geometry, fit_minsize, APP_ICON_ICO, _WindowsTrayIcon, _apply_window_icon, _resource_path, _set_windows_app_identity
from .queue_view import QueueViewMixin
from .saved_results_view import SavedResultsMixin
from .shelf_view import ShelfMixin

_STOP_POLLING = object()   # 处理器返回它表示停止事件泵（程序退出）


class WeReadDownloaderApp(QueueViewMixin, LibraryMixin, InputMixin, SavedResultsMixin, ShelfMixin, BooklistNavMixin, DoubanMixin, CategoryMixin, JobsMixin):
    def __init__(self, root) -> None:
        import tkinter as tk
        from tkinter import ttk
        self.tk = tk
        self.ttk = ttk
        self.root = root
        self.saved_settings = _load_gui_settings()
        # v4.6：微信/豆瓣两个工作区分别记住位置与尺寸。
        self._workspace_geometry: Dict[str, str] = {
            "weread": str(self.saved_settings.get("weread_workspace_geometry") or ""),
            "douban": str(self.saved_settings.get("douban_workspace_geometry") or ""),
        }
        self.root.title("微信读书 EPUB 下载器 v%s" % APP_VERSION)
        geometry = str(self.saved_settings.get("window_geometry") or "1180x900")
        if not re.match(r"^\d+x\d+(?:[+-]-?\d+[+-]-?\d+)?$", geometry):
            geometry = "1180x900"
        # v4.19.1：按屏幕可用区域收窄（1366×768 笔记本上底部的暂停/停止按钮曾跑到屏幕外）
        fit_geometry(self.root, geometry, "1180x900")
        fit_minsize(self.root, 900, 560)
        # v3.1：标题设置/主题初始化后再次应用统一图标，防止 Windows/Tk 回退为默认图标。
        _apply_window_icon(self.root)


        self.queue = __import__("queue").Queue()
        # 内核日志（logging "weread"）统一进入日志面板；进度不再从日志解析，而是走结构化事件。
        self._log_handler = QueueLogHandler(self.queue)
        log.addHandler(self._log_handler)
        # self.worker 只代表“正文下载”线程；豆瓣匹配、分类抓取、书架读取、书名解析
        # 分别进入 aux_workers，从而允许下载期间继续操作其它功能。
        self.worker = None
        # v4.18.6：批量下载的待下载清单（运行中可插队调整），由 _batch_lock 保护
        self._batch_lock = threading.RLock()
        self._batch_pending: List[Any] = []
        self._batch_template = None
        self._batch_current_config = None
        self._jump_interrupt_book = ""
        self.aux_workers: Dict[str, Any] = {}
        self.aux_lock = threading.RLock()
        threading_mod = __import__("threading")
        self.cancel_event = threading_mod.Event()
        self.pause_event = threading_mod.Event()
        self.skip_event = threading_mod.Event()
        self.paused = False
        self.remove_after_skip_ids = set()
        self.removed_during_batch_ids = set()
        self.batch_excluded_ids = set()
        self.active_download_book_id = ""
        self.title_resolve_pending = set()
        self.title_resolve_lock = threading.RLock()
        self.last_epub = ""

        base = _program_dir()
        self.book_var = tk.StringVar()
        saved_cookie = str(self.saved_settings.get("cookie_file") or "").strip()
        cookie_path = saved_cookie if (saved_cookie and os.path.isfile(saved_cookie)) else default_cookie_path()
        # v4.18：Cookie 若放在程序文件夹里，启动时自动移到用户目录，分享程序文件夹不再泄露登录凭据。
        self._cookie_migration_note = ""
        try:
            cookie_path, self._cookie_migration_note = migrate_cookie_file(cookie_path)
        except Exception as exc:
            self._cookie_migration_note = "Cookie 迁移失败（继续使用原位置）：%s" % exc
        self.cookie_var = tk.StringVar(value=cookie_path)
        self.cookie_status_var = tk.StringVar(value="")
        self._cookie_check_after = None
        self.out_var = tk.StringVar(value=str(self.saved_settings.get("output_dir") or os.path.join(base, "downloads")))
        self.limit_var = tk.StringVar(value=str(self.saved_settings.get("limit") or "0"))
        self.skip_var = tk.StringVar(value=str(self.saved_settings.get("skip") or "0"))
        self.sleep_var = tk.StringVar(value=str(self.saved_settings.get("sleep") or "0.3"))
        self.chapter_sleep_var = tk.StringVar(value=str(self.saved_settings.get("chapter_sleep") or "0.8"))
        # v4.19.1：“全部重下”不再记住——以前勾过一次，之后每次启动都会悄悄从头重下所有书
        self.fresh_var = tk.BooleanVar(value=False)
        self.no_renew_var = tk.BooleanVar(value=bool(self.saved_settings.get("no_renew", False)))
        self.keep_workspace_var = tk.BooleanVar(value=bool(self.saved_settings.get("keep_workspace", False)))
        self.dump_meta_var = tk.BooleanVar(value=bool(self.saved_settings.get("dump_meta", False)))
        self.workers_var = tk.StringVar(value=str(self.saved_settings.get("workers") or "1"))
        # v4.19：成品质量——输出预设、Sigil 友好目录、epubcheck
        # v4.21.2：可同时勾选多种格式；变量里存逗号分隔的预设键（如 "duokan,kindle"）
        self.output_preset_var = tk.StringVar(
            value=join_presets(parse_presets(str(self.saved_settings.get("output_preset") or DEFAULT_PRESET))))
        self.sigil_var = tk.BooleanVar(value=bool(self.saved_settings.get("sigil_friendly", False)))
        self.epubcheck_var = tk.BooleanVar(value=bool(self.saved_settings.get("run_epubcheck", False)))
        self.epubcheck_path_var = tk.StringVar(value=str(self.saved_settings.get("epubcheck_path") or ""))
        self.status_var = tk.StringVar(value="就绪")
        self.progress_var = tk.DoubleVar(value=0)
        # v3.3：显眼显示当前下载书名，并持续保留本次批量统计。
        self.current_book_var = tk.StringVar(value="当前下载：尚未开始")
        self.batch_stats_var = tk.StringVar(value="批量统计：—")
        # v4.16：可折叠的章节下载详情面板，默认隐藏。
        self.download_detail_visible = False
        # v4.18.5：下载详情面板宽度可拖动，并记住上次的宽度
        try:
            self.download_detail_width = int(self.saved_settings.get("download_detail_width") or 330)
        except (TypeError, ValueError):
            self.download_detail_width = 330
        self.download_detail_summary_var = tk.StringVar(value="尚未开始下载")
        self.download_detail_filter_var = tk.StringVar(value="全部")
        self.download_detail_follow_var = tk.BooleanVar(value=True)
        self.download_detail_rows: Dict[int, Dict[str, Any]] = {}
        self.download_detail_total = 0
        self.download_detail_book_id = ""
        self.current_book_id = ""
        self.batch_book_titles: Dict[str, str] = {}
        self.shelf_books: List[Dict[str, Any]] = []
        self.shelf_item_map: Dict[str, Dict[str, Any]] = {}
        self.shelf_filter_var = tk.StringVar()
        self.shelf_status_var = tk.StringVar(value="尚未读取书架")
        self.shelf_visible = False
        self.batch_mode = False
        self.batch_current = 0
        self.batch_total = 0
        self.batch_success = 0
        self.batch_failed = 0
        self.batch_excluded = 0
        # v2.7：批量失败/未完成队列。完成后保留，程序重启后也可从输出目录恢复。
        self.batch_retry_refs: List[str] = []
        self.batch_retry_file = ""

        # v3.0：剪贴板自动探测与统一“待下载”队列。默认关闭，只有用户主动开启后才读取剪贴板。
        clip_saved = bool(self.saved_settings.get("clipboard_watch", False))
        self.clipboard_watch_var = tk.BooleanVar(value=clip_saved)
        self.clipboard_watch_status_var = tk.StringVar(value="剪贴板：监听中" if clip_saved else "剪贴板：关闭")
        self._clipboard_last_text: Optional[str] = None
        self._clipboard_last_seq: Optional[int] = None   # Windows 剪贴板变更序号
        self.batch_pending_refs: List[str] = []  # v3.7：兼容镜像，事实来源为 download_tasks
        self.batch_active_refs = set()
        # 自动探测仅 1 本并由“开始下载”走单本流程时，用于失败后进入统一“重试失败”队列。
        self.smart_single_ref = ""
        self._batch_dialog_window = None
        self._batch_dialog_text = None
        # v3.4：榜单/分类页解析与选书窗口。
        self._category_selector_window = None
        # v4.7：豆瓣书单匹配结果窗口 + 保存结果库 + 左栏分组快捷入口。
        self._douban_selector_window = None
        self._saved_results_window = None
        self.douban_match_mode = str(self.saved_settings.get("douban_match_mode") or "balanced")
        if self.douban_match_mode not in DOUBAN_MATCH_PROFILES:
            self.douban_match_mode = "balanced"
        default_profile = DOUBAN_MATCH_PROFILES[self.douban_match_mode]
        self.douban_enforce_author = bool(self.saved_settings.get(
            "douban_enforce_author", default_profile.get("enforce_author", False)))
        self.douban_enforce_publisher = bool(self.saved_settings.get(
            "douban_enforce_publisher", default_profile.get("enforce_publisher", False)))

        # v3.7：统一、可持久化的下载任务队列。所有下载入口最终汇入这里。
        self.download_tasks = PersistentDownloadQueue(_download_queue_path())
        self.download_history = DownloadHistory(_download_history_path())
        # v4.22：已下载书库（SQLite，永久保存每本下载成功的书；再次下载时提示）
        self.downloaded_library = None
        self.downloaded_library_ids: set = set()
        library_note = ""
        try:
            from ..library import DownloadedLibrary
            self.downloaded_library = DownloadedLibrary()
            imported = self.downloaded_library.import_legacy(self.download_history.items, self.download_tasks.items)
            self.downloaded_library_ids = self.downloaded_library.ids()
            if imported:
                library_note = "[书库] 已从旧版下载历史/队列导入 %d 本已下载的书。\n" % imported
        except Exception as exc:
            library_note = "[书库] 已下载书库无法打开（不影响下载，但不会提示重复下载）：%s\n" % exc
        self.saved_results = SavedResultStore(_saved_results_dir())
        self.booklist_shortcuts = BooklistShortcutStore(_booklist_shortcuts_path())
        self.download_queue_item_map: Dict[str, str] = {}
        self.download_queue_status_var = tk.StringVar(value="下载队列：正在载入…")
        self.advanced_visible = bool(self.saved_settings.get("advanced_visible", False))
        self.log_visible = bool(self.saved_settings.get("log_visible", False))
        # 兼容旧字段：它只作为“queued 状态”的内存镜像，不再是事实来源。
        self.batch_pending_refs = self.download_tasks.refs(("queued",))

        self._build_ui()

        # v3.7：启动时自动迁移 v2.7-v3.6 遗留的 .weread_batch_retry.json，
        # 避免升级后“重试失败”项目看似消失。迁移成功后删除旧队列文件。
        try:
            legacy_retry = self._load_batch_retry_refs()
            if legacy_retry:
                self._enqueue_download_refs(legacy_retry, source="旧版失败队列迁移", check_downloaded=False)
                self._save_batch_retry_refs([])
                self._append_log("[queue] 已自动迁移旧版失败/未完成队列：%d 本。\n" % len(legacy_retry))
        except Exception as e:
            self._append_log("[queue] 旧版失败队列迁移跳过：%s\n" % e)
        if library_note:
            self._append_log(library_note)
        self._refresh_download_queue_ui()

        # v4.18：Cookie 迁移说明 + 状态行（离线立即显示，联网检查稍后在后台进行）。
        if self._cookie_migration_note:
            self._append_log("[cookie] %s\n" % self._cookie_migration_note)
            self._save_settings()
        self._refresh_cookie_status()
        self.cookie_var.trace_add("write", lambda *_a: self._on_cookie_path_changed())
        self.root.after(900, self._start_login_check)

        # v2.9：统一应用图标 + Windows 系统托盘。
        self.tray_icon = None
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        if os.name == "nt":
            try:
                self.tray_icon = _WindowsTrayIcon(
                    self.queue, _resource_path(APP_ICON_ICO))
                if not self.tray_icon.start():
                    self.tray_icon = None
            except Exception:
                self.tray_icon = None

        self.root.after(100, self._poll_queue)
        self._install_tooltips()
        # v4.19.1：本地文件损坏/从备份恢复时，启动后明确告诉用户（不再静默清空）
        self.root.after(800, self._show_storage_notes)
        # v4.18.2：启动时若监听已开启，先记下剪贴板现状作为基准——启动前复制的内容不入队。
        if self.clipboard_watch_var.get():
            self._reset_clipboard_baseline()
        self.root.after(650, self._poll_clipboard_watch)

    def _save_settings(self) -> None:
        """保存常用 GUI 选项；失败不影响下载器退出/运行。"""
        try:
            try:
                self.root.update_idletasks()
                geometry = self.root.winfo_geometry()
            except Exception:
                geometry = str(self.saved_settings.get("window_geometry") or "1180x900")
            data = {
                "version": APP_VERSION,
                "cookie_file": self.cookie_var.get().strip(),
                "output_dir": self.out_var.get().strip(),
                "limit": self.limit_var.get().strip(),
                "skip": self.skip_var.get().strip(),
                "sleep": self.sleep_var.get().strip(),
                "chapter_sleep": self.chapter_sleep_var.get().strip(),
                "no_renew": bool(self.no_renew_var.get()),
                "keep_workspace": bool(self.keep_workspace_var.get()),
                "dump_meta": bool(self.dump_meta_var.get()),
                "workers": self.workers_var.get().strip() or "1",
                "output_preset": join_presets(parse_presets(self.output_preset_var.get())),
                "sigil_friendly": bool(self.sigil_var.get()),
                "run_epubcheck": bool(self.epubcheck_var.get()),
                "epubcheck_path": self.epubcheck_path_var.get().strip(),
                "clipboard_watch": bool(self.clipboard_watch_var.get()),
                "advanced_visible": bool(getattr(self, "advanced_visible", False)),
                "download_detail_width": int(getattr(self, "download_detail_width", 330) or 330),
                "log_visible": bool(getattr(self, "log_visible", False)),
                "douban_match_mode": str(getattr(self, "douban_match_mode", "balanced")),
                "douban_enforce_author": bool(getattr(self, "douban_enforce_author", True)),
                "douban_enforce_publisher": bool(getattr(self, "douban_enforce_publisher", False)),
                "window_geometry": geometry,
                "weread_workspace_geometry": str(
                    getattr(self, "_workspace_geometry", {}).get("weread") or ""),
                "douban_workspace_geometry": str(
                    getattr(self, "_workspace_geometry", {}).get("douban") or ""),
            }
            _save_gui_settings(data)
            self.saved_settings = data
        except Exception:
            pass

    # ------------------------------------------------------ v4.16 并行辅助任务 / 下载详情
    def _download_running(self) -> bool:
        return bool(self.worker is not None and self.worker.is_alive())

    def _aux_running(self, key: str) -> bool:
        with self.aux_lock:
            worker = self.aux_workers.get(str(key))
            return bool(worker is not None and worker.is_alive())

    def _start_aux_thread(self, key: str, target, args=(), *, daemon: bool = True) -> bool:
        """启动与正文下载相互独立的辅助线程。同类任务同一时刻只运行一个。"""
        key = str(key)
        with self.aux_lock:
            current = self.aux_workers.get(key)
            if current is not None and current.is_alive():
                return False
            t = threading.Thread(target=target, args=tuple(args), daemon=daemon, name="WeReadAux-%s" % key)
            self.aux_workers[key] = t
            t.start()
            return True

    def _finish_aux_thread(self, key: str) -> None:
        with self.aux_lock:
            self.aux_workers.pop(str(key), None)

    def _build_ui(self) -> None:
        """v4.0：以持久化下载队列为界面主体，日志与高级设置默认折叠。"""
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.root, padding=12)
        outer.pack(fill="both", expand=True)
        outer.columnconfigure(0, weight=1)
        outer.rowconfigure(5, weight=4)   # 下载队列是主体
        outer.rowconfigure(8, weight=2)   # 日志展开后占次要空间

        # ---------- 标题 -------------------------------------------------
        titlebar = ttk.Frame(outer)
        titlebar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        titlebar.columnconfigure(0, weight=1)
        ttk.Label(titlebar, text="微信读书 EPUB 下载器",
                  font=("Microsoft YaHei UI", 19, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(titlebar, text="v%s" % APP_VERSION,
                  font=("Microsoft YaHei UI", 10)).grid(row=0, column=1, sticky="e")

        # ---------- 来源 -------------------------------------------------
        source = ttk.LabelFrame(outer, text="添加下载任务", padding=8)
        source.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        source.columnconfigure(1, weight=1)
        ttk.Label(source, text="书籍 ID / Reader / 微信榜单 / 豆瓣书单").grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.book_entry = ttk.Entry(source, textvariable=self.book_var)
        self.book_entry.grid(row=0, column=1, sticky="ew")
        self.book_entry.focus_set()
        ttk.Button(source, text="加入队列", command=self._add_input_to_queue).grid(row=0, column=2, padx=(8, 0))
        self.start_btn = ttk.Button(source, text="开始下载", command=lambda: self._start_job(False))
        self.start_btn.grid(row=0, column=3, padx=(6, 0))

        source_actions = ttk.Frame(source)
        source_actions.grid(row=1, column=0, columnspan=4, sticky="ew", pady=(7, 0))
        self.batch_btn = ttk.Button(source_actions, text="批量添加…", command=self._open_batch_dialog)
        self.batch_btn.pack(side="left")
        self.category_btn = ttk.Button(source_actions, text="微信榜单选书…", command=self._category_button_action)
        self.category_btn.pack(side="left", padx=(6, 0))
        self.douban_btn = ttk.Button(source_actions, text="豆瓣书单匹配…", command=self._douban_button_action)
        self.douban_btn.pack(side="left", padx=(6, 0))
        self.shelf_toggle_btn = ttk.Button(source_actions, text="显示书架", command=self._toggle_shelf)
        self.shelf_toggle_btn.pack(side="left", padx=(6, 0))
        self.list_btn = ttk.Button(source_actions, text="读取目录", command=lambda: self._start_job(True))
        self.list_btn.pack(side="left", padx=(6, 0))
        self.history_btn = ttk.Button(source_actions, text="历史记录", command=self._open_history_window)
        self.history_btn.pack(side="left", padx=(6, 0))
        self.library_btn = ttk.Button(source_actions, text="已下载书库…", command=self._open_library_window)
        self.library_btn.pack(side="left", padx=(6, 0))
        self.saved_results_btn = ttk.Button(source_actions, text="已保存结果…", command=self._open_saved_results_window)
        self.saved_results_btn.pack(side="left", padx=(6, 0))
        self.advanced_toggle_btn = ttk.Button(source_actions, text="高级设置 ▸", command=self._toggle_advanced)
        self.advanced_toggle_btn.pack(side="right")
        self.log_toggle_btn = ttk.Button(source_actions, text="详细日志 ▸", command=self._toggle_log)
        self.log_toggle_btn.pack(side="right", padx=(0, 6))

        # 链接输入框右键菜单：粘贴始终覆盖旧内容。
        self.book_entry_menu = tk.Menu(self.root, tearoff=0)
        self.book_entry_menu.add_command(label="粘贴（覆盖原内容）", command=self._paste_book_link_overwrite)
        self.book_entry_menu.add_separator()
        self.book_entry_menu.add_command(label="复制", command=lambda: self.book_entry.event_generate("<<Copy>>"))
        self.book_entry_menu.add_command(label="剪切", command=lambda: self.book_entry.event_generate("<<Cut>>"))
        self.book_entry_menu.add_command(label="全选", command=self._select_all_book_link)
        self.book_entry.bind("<Button-3>", self._show_book_entry_menu)
        self.book_entry.bind("<Shift-F10>", self._show_book_entry_menu)
        self.book_entry.bind("<Control-v>", self._paste_book_link_overwrite_event)
        self.book_entry.bind("<Control-V>", self._paste_book_link_overwrite_event)
        self.book_entry.bind("<Shift-Insert>", self._paste_book_link_overwrite_event)
        self.book_entry.bind("<Return>", lambda _e: self._add_input_to_queue())

        # ---------- 环境 -------------------------------------------------
        env = ttk.LabelFrame(outer, text="下载环境", padding=8)
        env.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        env.columnconfigure(1, weight=1)
        env.columnconfigure(5, weight=1)
        ttk.Label(env, text="Cookie").grid(row=0, column=0, sticky="w")
        ttk.Entry(env, textvariable=self.cookie_var).grid(row=0, column=1, sticky="ew", padx=(6, 6))
        ttk.Button(env, text="浏览…", command=self._browse_cookie).grid(row=0, column=2)
        ttk.Button(env, text="粘贴…", command=self._paste_cookie_dialog).grid(row=0, column=3, padx=(6, 12))
        ttk.Label(env, text="输出目录").grid(row=0, column=4, sticky="w")
        ttk.Entry(env, textvariable=self.out_var).grid(row=0, column=5, sticky="ew", padx=(6, 6))
        ttk.Button(env, text="浏览…", command=self._browse_out).grid(row=0, column=6)
        ttk.Button(env, text="打开", command=self._open_out).grid(row=0, column=7, padx=(6, 0))
        self.clipboard_watch_btn = ttk.Checkbutton(
            env, text="剪贴板自动探测", variable=self.clipboard_watch_var,
            command=self._on_clipboard_watch_toggle)
        self.clipboard_watch_btn.grid(row=1, column=0, columnspan=2, sticky="w", pady=(7, 0))
        ttk.Label(env, textvariable=self.clipboard_watch_status_var).grid(
            row=1, column=2, columnspan=6, sticky="w", pady=(7, 0))
        # v4.18：Cookie 状态（账号尾号、登录令牌/续期令牌是否过期、联网检查结果）
        self.cookie_status_label = ttk.Label(env, textvariable=self.cookie_status_var, wraplength=900)
        self.cookie_status_label.grid(row=2, column=0, columnspan=7, sticky="w", pady=(7, 0))
        self.login_check_btn = ttk.Button(env, text="检查登录", command=self._start_login_check)
        self.login_check_btn.grid(row=2, column=7, sticky="e", pady=(7, 0))
        # v4.19：输出格式（预设 / Sigil 友好 / epubcheck）
        fmt = ttk.Frame(env)
        fmt.grid(row=3, column=0, columnspan=8, sticky="w", pady=(7, 0))
        ttk.Label(fmt, text="输出格式").pack(side="left")
        # v4.21.2：复选——勾几种就生成几个 EPUB（只下载一次）
        self.preset_check_vars = {}
        for key, label in preset_choices():
            var = tk.BooleanVar(value=False)
            self.preset_check_vars[key] = var
            ttk.Checkbutton(fmt, text=label, variable=var,
                            command=lambda k=key: self._on_preset_check(k)).pack(side="left", padx=(8, 0))
        self.preset_hint_var = tk.StringVar(value="")
        ttk.Label(fmt, textvariable=self.preset_hint_var, foreground="#777").pack(side="left", padx=(14, 0))
        fmt2 = ttk.Frame(env)
        fmt2.grid(row=4, column=0, columnspan=8, sticky="w", pady=(5, 0))
        ttk.Checkbutton(fmt2, text="Sigil 友好（Text/Images/Styles、封面页、剔除未用图片）",
                        variable=self.sigil_var, command=self._save_settings).pack(side="left", padx=(0, 12))
        ttk.Checkbutton(fmt2, text="完成后用 epubcheck 校验", variable=self.epubcheck_var,
                        command=self._save_settings).pack(side="left")
        self.output_preset_var.trace_add("write", lambda *_a: self._sync_preset_checks())
        self._sync_preset_checks()

        # ---------- 高级设置（默认折叠） ---------------------------------
        self.advanced_frame = ttk.LabelFrame(outer, text="高级下载设置", padding=8)
        self.advanced_frame.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        opts = self.advanced_frame
        for i in range(8):
            opts.columnconfigure(i, weight=0)
        opts.columnconfigure(7, weight=1)
        ttk.Label(opts, text="跳过前").grid(row=0, column=0, sticky="w")
        ttk.Spinbox(opts, from_=0, to=99999, width=7, textvariable=self.skip_var).grid(row=0, column=1, padx=(4, 12))
        ttk.Label(opts, text="只取前").grid(row=0, column=2, sticky="w")
        ttk.Spinbox(opts, from_=0, to=99999, width=7, textvariable=self.limit_var).grid(row=0, column=3, padx=(4, 12))
        ttk.Label(opts, text="分片间隔(s)").grid(row=0, column=4, sticky="w")
        ttk.Entry(opts, width=7, textvariable=self.sleep_var).grid(row=0, column=5, padx=(4, 12))
        ttk.Label(opts, text="章节间隔(s)").grid(row=0, column=6, sticky="w")
        ttk.Entry(opts, width=7, textvariable=self.chapter_sleep_var).grid(row=0, column=7, sticky="w", padx=(4, 0))
        try:
            ttk.Style(self.root).configure("Danger.TCheckbutton", foreground="#b00020")
        except Exception:
            pass
        ttk.Checkbutton(opts, text="全部重下（忽略断点，仅本次有效）", variable=self.fresh_var,
                        style="Danger.TCheckbutton").grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(opts, text="跳过 Cookie 续期", variable=self.no_renew_var).grid(row=1, column=2, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(opts, text="保留 .resume 工作区", variable=self.keep_workspace_var).grid(row=1, column=4, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(opts, text="导出 meta.json", variable=self.dump_meta_var).grid(row=1, column=6, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Label(opts, text="并发章节").grid(row=2, column=0, sticky="w", pady=(8, 0))
        ttk.Spinbox(opts, from_=1, to=3, width=7, state="readonly",
                    textvariable=self.workers_var).grid(row=2, column=1, padx=(4, 12), pady=(8, 0))
        ttk.Label(opts, text="（实验功能：1 = 与旧版相同的顺序下载；2–3 同时抓多章，可能触发限流）",
                  foreground="#777").grid(row=2, column=2, columnspan=6, sticky="w", pady=(8, 0))
        ttk.Label(opts, text="epubcheck").grid(row=3, column=0, sticky="w", pady=(8, 0))
        ttk.Entry(opts, textvariable=self.epubcheck_path_var).grid(
            row=3, column=1, columnspan=5, sticky="ew", padx=(4, 6), pady=(8, 0))
        ttk.Button(opts, text="浏览…", command=self._browse_epubcheck).grid(row=3, column=6, sticky="w", pady=(8, 0))
        ttk.Label(opts, text="（epubcheck.jar 的位置；留空则自动查找程序目录 epubcheck 文件夹、"
                             "Sigil 的 EpubCheck 插件。需要 Java）",
                  foreground="#777").grid(row=4, column=0, columnspan=8, sticky="w", pady=(2, 0))
        if not self.advanced_visible:
            self.advanced_frame.grid_remove()
        else:
            self.advanced_toggle_btn.configure(text="高级设置 ▾")

        # ---------- 当前任务 ---------------------------------------------
        current = ttk.LabelFrame(outer, text="当前任务", padding=(10, 7))
        current.grid(row=4, column=0, sticky="ew", pady=(0, 8))
        current.columnconfigure(0, weight=1)
        ttk.Label(current, textvariable=self.current_book_var,
                  font=("Microsoft YaHei UI", 14, "bold"), anchor="w").grid(row=0, column=0, sticky="ew")
        ttk.Label(current, textvariable=self.batch_stats_var,
                  font=("Microsoft YaHei UI", 10, "bold"), anchor="e").grid(row=0, column=1, sticky="e", padx=(12, 0))

        # ---------- 下载队列：界面主体 -----------------------------------
        qframe = ttk.LabelFrame(outer, text="下载队列（自动保存，重启后继续保留）", padding=6)
        qframe.grid(row=5, column=0, sticky="nsew", pady=(0, 8))
        qframe.columnconfigure(0, weight=1)
        qframe.rowconfigure(0, weight=1)

        # v4.18.5：下载详情与下载队列放进可拖动分隔条的 PanedWindow，详情面板宽度可自由调整。
        self.queue_paned = ttk.PanedWindow(qframe, orient="horizontal")
        self.queue_paned.grid(row=0, column=0, sticky="nsew")
        self.queue_paned.bind("<ButtonRelease-1>", lambda _e: self._remember_download_detail_width(), add="+")

        # v4.16：左侧可折叠“当前下载章节详情”，默认隐藏。
        self.download_detail_frame = ttk.LabelFrame(self.queue_paned, text="当前下载详情", padding=6)
        self.download_detail_frame.columnconfigure(0, weight=1)
        self.download_detail_frame.rowconfigure(2, weight=1)
        self.download_detail_summary_label = ttk.Label(
            self.download_detail_frame, textvariable=self.download_detail_summary_var,
            wraplength=305, font=("Microsoft YaHei UI", 9, "bold"))
        self.download_detail_summary_label.grid(row=0, column=0, sticky="ew", pady=(0, 5))
        # 拖动改变宽度时，摘要文字跟着换行
        self.download_detail_frame.bind(
            "<Configure>",
            lambda e: self.download_detail_summary_label.configure(wraplength=max(120, e.width - 25)),
            add="+")
        detail_tools = ttk.Frame(self.download_detail_frame)
        detail_tools.grid(row=1, column=0, sticky="ew", pady=(0, 5))
        ttk.Label(detail_tools, text="显示").pack(side="left")
        detail_filter = ttk.Combobox(
            detail_tools, textvariable=self.download_detail_filter_var,
            values=("全部", "当前", "已完成", "失败/跳过"), state="readonly", width=10)
        detail_filter.pack(side="left", padx=(4, 8))
        detail_filter.bind("<<ComboboxSelected>>", lambda _e: self._refresh_download_detail_tree())
        ttk.Checkbutton(detail_tools, text="自动跟随", variable=self.download_detail_follow_var).pack(side="left")
        self.download_detail_tree = ttk.Treeview(
            self.download_detail_frame, columns=("index", "status", "chapter"),
            show="headings", height=12, selectmode="browse")
        self.download_detail_tree.heading("index", text="#")
        self.download_detail_tree.heading("status", text="状态")
        self.download_detail_tree.heading("chapter", text="章节")
        self.download_detail_tree.column("index", width=45, stretch=False, anchor="center")
        self.download_detail_tree.column("status", width=78, stretch=False, anchor="center")
        self.download_detail_tree.column("chapter", width=195, stretch=True)
        detail_sb = ttk.Scrollbar(self.download_detail_frame, orient="vertical", command=self.download_detail_tree.yview)
        self.download_detail_tree.configure(yscrollcommand=detail_sb.set)
        self.download_detail_tree.grid(row=2, column=0, sticky="nsew")
        detail_sb.grid(row=2, column=1, sticky="ns")

        qtree_box = ttk.Frame(self.queue_paned)
        self.queue_paned.add(qtree_box, weight=1)          # 详情面板默认隐藏，显示时插到左侧
        qtree_box.columnconfigure(0, weight=1)
        qtree_box.rowconfigure(1, weight=1)
        # v4.21：按状态筛选 + 搜索书名/bookId
        qfilter = ttk.Frame(qtree_box)
        qfilter.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 4))
        ttk.Label(qfilter, text="显示").pack(side="left")
        self.queue_filter_var = tk.StringVar(value="全部")
        self.queue_filter_combo = ttk.Combobox(
            qfilter, textvariable=self.queue_filter_var, state="readonly", width=10,
            values=("全部", "待下载", "下载中", "失败/停止", "已完成"))
        self.queue_filter_combo.pack(side="left", padx=(4, 10))
        self.queue_filter_combo.bind("<<ComboboxSelected>>", lambda _e: self._refresh_download_queue_ui())
        ttk.Label(qfilter, text="搜索").pack(side="left")
        self.queue_search_var = tk.StringVar(value="")
        qsearch = ttk.Entry(qfilter, textvariable=self.queue_search_var, width=26)
        qsearch.pack(side="left", padx=(4, 6))
        self.queue_search_var.trace_add("write", lambda *_a: self._refresh_download_queue_ui())
        ttk.Button(qfilter, text="清除", command=self._clear_queue_filter).pack(side="left")
        self.queue_filter_hint_var = tk.StringVar(value="")
        ttk.Label(qfilter, textvariable=self.queue_filter_hint_var, foreground="#777").pack(side="left", padx=(10, 0))
        self.download_queue_tree = ttk.Treeview(
            qtree_box, columns=("status", "title", "bookid", "preset", "source", "detail"),
            show="headings", height=11, selectmode="extended")
        self.download_queue_tree.heading("status", text="状态")
        self.download_queue_tree.heading("title", text="书名")
        self.download_queue_tree.heading("bookid", text="bookId")
        self.download_queue_tree.heading("preset", text="预设")
        self.download_queue_tree.heading("source", text="来源")
        self.download_queue_tree.heading("detail", text="状态详情")
        self.download_queue_tree.column("status", width=105, minwidth=90, stretch=False, anchor="center")
        self.download_queue_tree.column("title", width=500, minwidth=250, stretch=True)
        self.download_queue_tree.column("bookid", width=130, minwidth=100, stretch=False)
        self.download_queue_tree.column("preset", width=110, minwidth=70, stretch=False, anchor="center")
        self.download_queue_tree.column("source", width=160, minwidth=100, stretch=True)
        self.download_queue_tree.column("detail", width=210, minwidth=120, stretch=True)
        qsb = ttk.Scrollbar(qtree_box, orient="vertical", command=self.download_queue_tree.yview)
        self.download_queue_tree.configure(yscrollcommand=qsb.set)
        self.download_queue_tree.grid(row=1, column=0, sticky="nsew")
        qsb.grid(row=1, column=1, sticky="ns")
        self.download_queue_tree.bind("<Double-1>", self._queue_double_click)

        qtools = ttk.Frame(qframe)
        qtools.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        ttk.Label(qtools, textvariable=self.download_queue_status_var,
                  font=("Microsoft YaHei UI", 10, "bold")).pack(side="left")
        self.queue_start_btn = ttk.Button(qtools, text="开始队列", command=self._start_persistent_queue)
        self.queue_start_btn.pack(side="right")
        self.retry_batch_btn = ttk.Button(qtools, text="重试失败", command=self._retry_failed_batch)
        self.retry_batch_btn.pack(side="right", padx=6)
        self.queue_remove_btn = ttk.Button(qtools, text="剔除所选", command=self._remove_selected_queue_tasks)
        self.queue_remove_btn.pack(side="right")
        self.queue_clear_btn = ttk.Button(qtools, text="清理已完成", command=self._clear_completed_queue_tasks)
        self.queue_clear_btn.pack(side="right", padx=6)
        self.queue_clear_all_btn = ttk.Button(qtools, text="清空队列", command=self._clear_all_queue_tasks)
        self.queue_clear_all_btn.pack(side="right", padx=(0, 6))
        self.download_queue_tree.bind("<Control-a>", self._select_all_queue_tasks)
        self.download_queue_tree.bind("<Control-A>", self._select_all_queue_tasks)
        self.download_queue_tree.bind("<Button-3>", self._queue_context_right_click)
        # v4.18.8：左键拖动调整队列顺序（下载按表格顺序进行）
        self.download_queue_tree.bind("<ButtonPress-1>", self._queue_drag_start, add="+")
        self.download_queue_tree.bind("<B1-Motion>", self._queue_drag_motion, add="+")
        self.download_queue_tree.bind("<ButtonRelease-1>", self._queue_drag_end, add="+")
        self._queue_drag = None
        self._queue_refresh_deferred = False
        self.download_queue_tree.bind("<Shift-F10>", self._queue_context_right_click)
        # v4.19.1：Delete 剔除所选（多项先确认），Ctrl+Z 撤销最近一次剔除
        self.download_queue_tree.bind("<Delete>", self._delete_key_remove)
        self.download_queue_tree.bind("<Control-z>", self._undo_queue_remove)
        self.download_queue_tree.bind("<Control-Z>", self._undo_queue_remove)
        self._queue_undo = None
        # 菜单项在右键时按选中项动态生成（见 queue_view._build_queue_context_menu）
        self.queue_context_menu = tk.Menu(self.root, tearoff=0)

        # ---------- 进度与运行控制 ---------------------------------------
        control = ttk.Frame(outer)
        control.grid(row=6, column=0, sticky="ew", pady=(0, 8))
        control.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(control, variable=self.progress_var, maximum=100)
        self.progress.grid(row=0, column=0, sticky="ew")
        ttk.Label(control, textvariable=self.status_var, width=26, anchor="e").grid(row=0, column=1, padx=(10, 8))
        self.download_detail_toggle_btn = ttk.Button(control, text="下载详情 ▸", command=self._toggle_download_detail)
        self.download_detail_toggle_btn.grid(row=0, column=2, padx=(0, 6))
        self.pause_btn = ttk.Button(control, text="暂停", command=self._pause_resume_job, state="disabled")
        self.pause_btn.grid(row=0, column=3, padx=(0, 6))
        self.skip_btn = ttk.Button(control, text="跳过当前", command=self._skip_current_job, state="disabled")
        self.skip_btn.grid(row=0, column=4, padx=(0, 6))
        self.stop_btn = ttk.Button(control, text="停止（保留断点）", command=self._stop_job, state="disabled")
        self.stop_btn.grid(row=0, column=5)

        # ---------- 详细日志（默认折叠） ---------------------------------
        self.logframe = ttk.LabelFrame(outer, text="详细运行日志", padding=4)
        self.logframe.grid(row=8, column=0, sticky="nsew", pady=(0, 8))
        self.logframe.rowconfigure(0, weight=1)
        self.logframe.columnconfigure(0, weight=1)
        self.log = tk.Text(self.logframe, wrap="word", font=("Consolas", 11), undo=False, height=10)
        self.log.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(self.logframe, orient="vertical", command=self.log.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.log.configure(yscrollcommand=sb.set)
        logtools = ttk.Frame(self.logframe)
        logtools.grid(row=1, column=0, columnspan=2, sticky="e", pady=(4, 0))
        ttk.Button(logtools, text="清空日志", command=self._clear_log).pack(side="right")
        ttk.Button(logtools, text="打开 EPUB", command=self._open_last_epub).pack(side="right", padx=(0, 6))
        if not self.log_visible:
            self.logframe.grid_remove()
        else:
            self.log_toggle_btn.configure(text="详细日志 ▾")

        # ---------- 用户书架（默认隐藏） ---------------------------------
        self.shelf_frame = ttk.LabelFrame(outer, text="我的书架（Ctrl / Shift 多选）", padding=8)
        self.shelf_frame.grid(row=9, column=0, sticky="nsew", pady=(0, 8))
        self.shelf_frame.columnconfigure(2, weight=1)
        self.shelf_frame.rowconfigure(1, weight=1)
        shelf_actions = ttk.Frame(self.shelf_frame)
        shelf_actions.grid(row=0, column=0, sticky="w", padx=(0, 8), pady=(0, 6))
        self.shelf_btn = ttk.Button(shelf_actions, text="读取书架", command=self._load_shelf)
        self.shelf_btn.pack(side="left")
        self.shelf_batch_btn = ttk.Button(shelf_actions, text="加入/下载所选", command=self._batch_download_shelf_selection)
        self.shelf_batch_btn.pack(side="left", padx=(6, 0))
        ttk.Label(self.shelf_frame, text="筛选").grid(row=0, column=1, sticky="e", padx=(0, 6), pady=(0, 6))
        shelf_filter = ttk.Entry(self.shelf_frame, textvariable=self.shelf_filter_var, width=30)
        shelf_filter.grid(row=0, column=2, sticky="ew", pady=(0, 6))
        ttk.Label(self.shelf_frame, textvariable=self.shelf_status_var, anchor="e").grid(
            row=0, column=3, sticky="e", padx=(12, 0), pady=(0, 6))
        tree_frame = ttk.Frame(self.shelf_frame)
        tree_frame.grid(row=1, column=0, columnspan=4, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        self.shelf_tree = ttk.Treeview(
            tree_frame, columns=("author", "section", "category", "bookid"),
            show="tree headings", height=7, selectmode="extended")
        self.shelf_tree.heading("#0", text="书名")
        self.shelf_tree.heading("author", text="作者")
        self.shelf_tree.heading("section", text="位置")
        self.shelf_tree.heading("category", text="分类")
        self.shelf_tree.heading("bookid", text="bookId")
        self.shelf_tree.column("#0", width=430, minwidth=220, stretch=True)
        self.shelf_tree.column("author", width=210, minwidth=120, stretch=True)
        self.shelf_tree.column("section", width=90, minwidth=70, stretch=False, anchor="center")
        self.shelf_tree.column("category", width=150, minwidth=90, stretch=True)
        self.shelf_tree.column("bookid", width=130, minwidth=90, stretch=False)
        shelf_sb = ttk.Scrollbar(tree_frame, orient="vertical", command=self.shelf_tree.yview)
        self.shelf_tree.configure(yscrollcommand=shelf_sb.set)
        self.shelf_tree.grid(row=0, column=0, sticky="nsew")
        shelf_sb.grid(row=0, column=1, sticky="ns")
        self.shelf_filter_var.trace_add("write", lambda *_: self._refresh_shelf_tree())
        self.shelf_tree.bind("<Button-3>", self._on_shelf_right_click)
        self.shelf_tree.bind("<Double-Button-1>", self._on_shelf_double_click)
        self.shelf_menu = tk.Menu(self.root, tearoff=0)
        self.shelf_menu.add_command(label="下载这本书", command=lambda: self._shelf_action("download"))
        self.shelf_menu.add_command(label="批量下载所选书籍", command=self._batch_download_shelf_selection)
        self.shelf_menu.add_command(label="读取这本书的目录", command=lambda: self._shelf_action("list"))
        self.shelf_menu.add_separator()
        self.shelf_menu.add_command(label="填入上方书籍 ID", command=lambda: self._shelf_action("fill"))
        self.shelf_context_item = ""
        self.shelf_frame.grid_remove()

        hint = "支持微信读书单本/榜单与豆瓣系列、豆列、Top250/热门榜单匹配；匹配后的书统一进入持久化下载队列。"
        ttk.Label(outer, text=hint).grid(row=10, column=0, sticky="w", pady=(2, 0))

    def _toggle_advanced(self) -> None:
        self.advanced_visible = not bool(getattr(self, "advanced_visible", False))
        if self.advanced_visible:
            self.advanced_frame.grid()
            self.advanced_toggle_btn.configure(text="高级设置 ▾")
        else:
            self.advanced_frame.grid_remove()
            self.advanced_toggle_btn.configure(text="高级设置 ▸")
        self._save_settings()

    def _toggle_log(self) -> None:
        self.log_visible = not bool(getattr(self, "log_visible", False))
        if self.log_visible:
            self.logframe.grid()
            self.log_toggle_btn.configure(text="详细日志 ▾")
        else:
            self.logframe.grid_remove()
            self.log_toggle_btn.configure(text="详细日志 ▸")
        self._save_settings()

    def _poll_queue(self) -> None:
        """主线程事件泵：把后台线程投递的 (kind, payload) 分发给 _evt_<kind> 处理器。

        单个处理器出错只记录日志，不会让整个事件泵停止（旧版一旦异常，界面就不再刷新）。
        """
        import queue as _queue
        import traceback
        for _ in range(500):          # 每轮最多处理 500 条，避免日志洪峰时界面卡死
            try:
                kind, payload = self.queue.get_nowait()
            except _queue.Empty:
                break
            handler = getattr(self, "_evt_" + str(kind), None)
            if handler is None:
                self._append_log("[GUI] 未识别的事件：%s\n" % kind)
                continue
            try:
                if handler(payload) is _STOP_POLLING:
                    return
            except Exception:
                self._append_log("[GUI] 处理事件 %s 时出错：\n%s\n" % (kind, traceback.format_exc()))
        self.root.after(100, self._poll_queue)

    def _evt_tray_show(self, payload) -> None:
        self._show_from_tray()

    def _evt_tray_exit(self, payload) -> Any:
        self._on_close()
        return _STOP_POLLING

    def _evt_log(self, payload) -> None:
        self._append_log(payload)

    def _show_from_tray(self) -> None:
        """从系统托盘恢复并激活主窗口。"""
        try:
            self.root.deiconify()
            try:
                self.root.state("normal")
            except Exception:
                pass
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    # v4.21：悬停说明。按控件上的文字/绑定变量找到控件，不必改动各处的布局代码。
    _TOOLTIPS_BY_TEXT = {
        "开始下载": "把输入框里的书加入队列并立即开始下载",
        "已下载书库…": "每本下载成功的书都永久记录在这里（不受清空历史影响）；再次加入下载时会提示",
        "加入队列": "只加入下载队列，不立即开始",
        "开始队列": "按表格顺序下载所有“待下载”的书",
        "重试失败": "把失败/停止的书重新排进队列，从断点继续",
        "剔除所选": "从队列移除所选（Delete 键同效；多项会先确认，Ctrl+Z 可撤销）",
        "清理已完成": "把已完成的书从队列表格里移走（不删除 EPUB 文件）",
        "停止（保留断点）": "停止全部下载；已下载的章节保留在 .resume 工作区，下次自动续传",
        "跳过当前": "放弃当前这本（断点保留），继续下载下一本",
        "Sigil 友好（Text/Images/Styles、封面页、剔除未用图片）":
            "EPUB 内部用 Sigil 习惯的 Text/ Images/ Styles/ 目录，生成 SVG 封面页，并删除没被引用的图片",
        "完成后用 epubcheck 校验": "每本打包后调用 EPUBCheck 检查（需要 Java 和 EPUBCheck，位置在高级设置里指定）",
        "全部重下（忽略断点，仅本次有效）": "不使用已下载的章节，整本重新下载。只对本次运行有效，重启后自动取消",
        "跳过 Cookie 续期": "下载前不刷新登录状态。一般不需要勾选",
        "保留 .resume 工作区": "打包成功后保留断点工作区。之后可以换个输出预设“重新打包”而不用重下",
        "导出 meta.json": "在输出目录额外写一份书籍信息与目录（meta.json）",
        "检查登录": "联网确认当前 Cookie 是否已登录",
        "多看": "多看弹注（与以前版本相同）。可与其它格式同时勾选，下载一次生成多个 EPUB",
        "Kindle": "文字角标 [1] + aside 弹出注释，文件名加 [Kindle]",
        "通用 EPUB3": "aside 脚注 + 无障碍角色，适合 Apple Books、Readest 等，文件名加 [EPUB3]",
        "原样存档": "脚注等保持微信读书原样，便于自己在 Sigil 里加工，文件名加 [原样存档]",
    }

    def _install_tooltips(self) -> None:
        from .platform import tooltip
        by_var = {
            str(self.sleep_var): "同一章的几个正文分片之间的间隔（秒）。调小会更快，但更容易被限流",
            str(self.chapter_sleep_var): "两章之间的间隔（秒）。调小会更快，但更容易被限流",
            str(self.workers_var): "同时下载的章节数。1 最稳；2–3 更快但可能触发限流",
            str(self.skip_var): "跳过目录里前 N 章（0 = 不跳过）",
            str(self.limit_var): "只下载前 N 章（0 = 全部）",
            str(self.output_preset_var): "多看：多看弹注；Kindle：文字角标 + 弹出注释；通用 EPUB3：Apple Books、Readest 等；"
                                         "原样存档：保持微信读书原始标记。队列里右键可给单本书另选预设",
            str(self.epubcheck_path_var): "epubcheck.jar 的位置；留空会自动在程序目录 epubcheck 文件夹和 Sigil 插件里找",
        }

        def walk(widget):
            for child in widget.winfo_children():
                text = ""
                var = ""
                try:
                    text = str(child.cget("text"))
                except Exception:
                    pass
                try:
                    var = str(child.cget("textvariable"))
                except Exception:
                    pass
                tip = self._TOOLTIPS_BY_TEXT.get(text) or by_var.get(var)
                if tip:
                    tooltip(child, tip)
                walk(child)
        try:
            walk(self.root)
        except Exception:
            pass

    def _show_storage_notes(self) -> None:
        notes = pop_storage_notes()
        if not notes:
            return
        for n in notes:
            self._append_log("[本地数据] %s\n" % n)
        try:
            from tkinter import messagebox
            messagebox.showwarning("本地数据已自动恢复", "\n\n".join(notes) +
                                   "\n\n文件位置：%s" % os.path.dirname(_download_queue_path()),
                                   parent=self.root)
        except Exception:
            pass

    CLOSE_WAIT_S = 12.0

    def _on_close(self, force: bool = False) -> None:
        """关闭程序。v4.19.1：下载中先确认，再请求停止并等后台线程收尾（最多约 12 秒），
        避免把正在写的 EPUB / 断点 / Cookie 文件写到一半就杀掉。"""
        if getattr(self, "_closing", False):
            return
        worker = getattr(self, "worker", None)
        busy = bool(worker and worker.is_alive())
        if busy and not force:
            from tkinter import messagebox
            if not messagebox.askyesno(
                    "正在下载",
                    "还有书正在下载。\n\n退出会停止下载；已下载的章节保留在断点里，下次打开后可以继续。\n\n确定退出吗？",
                    parent=self.root):
                return
        self._closing = True
        try:
            self.cancel_event.set()
            self.pause_event.clear()          # 暂停中也要让后台线程走到检查点、看到停止信号
        except Exception:
            pass
        if busy:
            try:
                self.status_var.set("正在停止下载并保存……")
                self._append_log("[control] 正在退出：等待当前请求结束、保存断点……\n")
            except Exception:
                pass
            self._close_deadline = time.time() + self.CLOSE_WAIT_S
            self._wait_worker_then_close()
            return
        self._finish_close()

    def _wait_worker_then_close(self) -> None:
        worker = getattr(self, "worker", None)
        if worker and worker.is_alive() and time.time() < self._close_deadline:
            try:
                self.root.update_idletasks()
            except Exception:
                pass
            self.root.after(150, self._wait_worker_then_close)
            return
        self._finish_close()

    def _finish_close(self) -> None:
        self._save_settings()
        try:
            if getattr(self, "_log_fp", None) is not None:
                self._log_fp.close()
                self._log_fp = None
        except Exception:
            pass
        try:
            log.removeHandler(self._log_handler)
        except Exception:
            pass
        try:
            self.download_tasks.save()
        except Exception:
            pass
        try:
            self.cancel_event.set()
        except Exception:
            pass
        tray = getattr(self, "tray_icon", None)
        self.tray_icon = None
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        try:
            self.root.destroy()
        except Exception:
            pass

    LOG_MAX_LINES = 6000          # v4.21：日志框只保留最近这么多行，长时间挂机不再越来越占内存
    LOG_KEEP_DAYS = 14

    def _append_log(self, s: str) -> None:
        self.log.insert("end", s)
        self.log.see("end")
        self._log_appends = getattr(self, "_log_appends", 0) + 1
        if self._log_appends % 200 == 0:
            try:
                lines = int(self.log.index("end-1c").split(".")[0])
                if lines > self.LOG_MAX_LINES:
                    self.log.delete("1.0", "%d.0" % (lines - self.LOG_MAX_LINES + 1))
            except Exception:
                pass
        self._write_log_file(s)

    def _write_log_file(self, s: str) -> None:
        """同时写一份日志文件到用户目录 logs\（按天分文件，保留 14 天），程序崩溃后也能查。"""
        if getattr(self, "_log_file_failed", False):
            return
        try:
            day = time.strftime("%Y%m%d")
            fp = getattr(self, "_log_fp", None)
            if fp is None or getattr(self, "_log_day", "") != day:
                if fp is not None:
                    fp.close()
                folder = os.path.join(os.path.dirname(_download_queue_path()), "logs")
                os.makedirs(folder, exist_ok=True)
                if not getattr(self, "_log_pruned", False):
                    self._log_pruned = True
                    cutoff = time.time() - self.LOG_KEEP_DAYS * 86400
                    for name in os.listdir(folder):
                        full = os.path.join(folder, name)
                        if name.startswith("weread-") and os.path.getmtime(full) < cutoff:
                            try:
                                os.remove(full)
                            except OSError:
                                pass
                self._log_fp = open(os.path.join(folder, "weread-%s.log" % day), "a", encoding="utf-8")
                self._log_day = day
            self._log_fp.write(s)
            self._log_fp.flush()
        except Exception:
            self._log_file_failed = True

    def _clear_log(self) -> None:
        self.log.delete("1.0", "end")

    def _open_path(self, path: str) -> None:
        from tkinter import messagebox
        if not path or not os.path.exists(path):
            messagebox.showwarning("文件不存在", "目标不存在：\n%s" % path)
            return
        try:
            if os.name == "nt":
                os.startfile(path)  # type: ignore[attr-defined]
            elif sys.platform == "darwin":
                __import__("subprocess").Popen(["open", path])
            else:
                __import__("subprocess").Popen(["xdg-open", path])
        except Exception as e:
            messagebox.showerror("打开失败", str(e))

    def _open_out(self) -> None:
        path = self.out_var.get().strip()
        if path:
            os.makedirs(path, exist_ok=True)
        self._open_path(path)

    def _open_last_epub(self) -> None:
        from tkinter import messagebox
        if self.last_epub and os.path.isfile(self.last_epub):
            self._open_path(self.last_epub)
            return
        out = self.out_var.get().strip()
        try:
            epubs = [os.path.join(out, n) for n in os.listdir(out) if n.lower().endswith(".epub")]
            if epubs:
                self._open_path(max(epubs, key=os.path.getmtime))
                return
        except OSError:
            pass
        messagebox.showinfo("暂无 EPUB", "还没有找到已生成的 EPUB 文件。")


def launch_gui() -> None:
    try:
        import tkinter as tk
    except Exception as e:
        raise RuntimeError("当前 Python 缺少 Tkinter，无法启动图形界面：%s" % e)
    _set_windows_app_identity()
    # v4.21：高 DPI 感知必须在创建任何窗口之前设置（以前在窗口建好后才设，150% 缩放下界面发虚）
    if os.name == "nt":
        try:
            import ctypes
            try:
                ctypes.windll.shcore.SetProcessDpiAwareness(1)     # 系统 DPI 感知
            except Exception:
                ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    root = tk.Tk()
    # v4.21.1：DPI 感知后 Tk 会按真实 DPI 放大字号（150% 缩放下文字比旧版大一圈）。
    # 固定为旧版的换算比例（96 DPI：1 磅 = 1.333 像素），文字保持原来大小、同时不再模糊。
    if os.name == "nt":
        try:
            root.tk.call("tk", "scaling", 96.0 / 72.0)
        except Exception:
            pass
    ui_scale = 1.0
    _apply_window_icon(root)
    try:
        # 使用 Windows 原生主题（可用时）。
        from tkinter import ttk
        style = ttk.Style(root)
        for theme in ("vista", "xpnative", "clam"):
            if theme in style.theme_names():
                style.theme_use(theme)
                break
    except Exception:
        pass

    # 更适合高分辨率 Windows 屏幕的默认字号。
    # ttk 控件使用微软雅黑 UI 12pt；日志使用 Consolas 12pt。
    try:
        import tkinter.font as tkfont
        ui_family = "Microsoft YaHei UI"
        ui_size = 12
        for font_name in (
            "TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont",
            "TkCaptionFont", "TkSmallCaptionFont", "TkIconFont", "TkTooltipFont"
        ):
            try:
                f = tkfont.nametofont(font_name)
                f.configure(family=ui_family, size=ui_size)
            except Exception:
                pass
        try:
            tkfont.nametofont("TkFixedFont").configure(family="Consolas", size=12)
        except Exception:
            pass

        # 某些 Windows 原生 ttk 主题不会完全继承 TkDefaultFont，显式设置常用控件。
        style.configure("TLabel", font=(ui_family, ui_size))
        style.configure("TButton", font=(ui_family, ui_size), padding=(10, 5))
        style.configure("TEntry", font=(ui_family, ui_size), padding=3)
        style.configure("TCheckbutton", font=(ui_family, ui_size))
        style.configure("TRadiobutton", font=(ui_family, ui_size))
        style.configure("TSpinbox", font=(ui_family, ui_size), padding=2)
        style.configure("TLabelframe.Label", font=(ui_family, ui_size, "bold"))
        style.configure("Treeview", font=(ui_family, ui_size), rowheight=int(round(30 * ui_scale)))
        style.configure("Treeview.Heading", font=(ui_family, ui_size, "bold"))
        root.option_add("*Font", (ui_family, ui_size))
    except Exception:
        pass

    WeReadDownloaderApp(root)
    root.mainloop()
