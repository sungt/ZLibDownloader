# -*- coding: utf-8 -*-
"""首页：统计卡片、最近下载、今日新书预览。"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from ..logs import log
from .. import config
from ..models import Book, normalize_year
from ..netutil import human_size
from .widgets import action_button, DataTable, book_iid, book_download_status, card, language_label
from .newbooks_view import _first_seen_text

RECENT_COLUMNS = [
    ("time", "时间", 130), ("title", "书名", 220), ("author", "作者", 120), ("year", "年份", 56),
    ("extension", "格式", 56), ("account", "账号", 100),
]
TODAY_COLUMNS = [
    ("title", "书名", 220), ("author", "作者", 120), ("year", "年份", 56), ("language", "语言", 90),
    ("extension", "格式", 56), ("date", "首次发现", 118),
]


class HomeMixin:
    def _build_home_page(self, parent) -> None:
        header = ttk.Frame(parent)
        header.pack(fill="x", pady=(0, 12))
        ttk.Label(header, text="首页", style="Heading.TLabel").pack(side="left")
        action_button(header, text="刷新", command=self.refresh_home).pack(side="right")
        action_button(header, text="到搜索页", command=lambda: self.show_page("search")).pack(side="right", padx=6)

        cards = ttk.Frame(parent)
        cards.pack(fill="x", pady=(0, 10))
        self.home_cards = {}
        for index, (key, title) in enumerate([
            ("accounts_total", "账户总数"), ("accounts_usable", "可用账户"),
            ("remaining", "账户剩余额度"), ("downloading", "正在下载"), ("today_downloads", "本程序今日完成"),
        ]):
            frame, value = card(cards, title)
            frame.grid(row=0, column=index, sticky="nsew", padx=(0, 10) if index < 4 else 0)
            cards.columnconfigure(index, weight=1)
            self.home_cards[key] = value
        self.home_quota_hint = tk.StringVar(master=self.root)
        ttk.Label(parent, textvariable=self.home_quota_hint, style="Muted.TLabel").pack(fill='x', pady=(0, 10))
        self.home_onboarding = ttk.Frame(parent, padding=(14, 12), style='Onboard.TFrame')
        self.home_onboarding.pack(fill='x', pady=(0, 10))
        ttk.Label(self.home_onboarding, text='首次使用：添加自己的账户 → 设置保存目录 → 搜索并勾选下载', wraplength=650, style='Onboard.TLabel').pack(anchor='w')
        next_steps = ttk.Frame(self.home_onboarding, style='Onboard.TFrame')
        next_steps.pack(fill='x', pady=(8, 0))
        action_button(next_steps, text='添加账户', command=self.add_account_dialog).pack(side='left', padx=(0, 6))
        action_button(next_steps, text='保存目录', icon='folder', command=lambda: self.show_page('settings')).pack(side='left')

        panes = ttk.PanedWindow(parent, orient="vertical")
        panes.pack(fill="both", expand=True)

        recent_frame = ttk.Labelframe(panes, text="最近下载", padding=6)
        self.home_recent_table = DataTable(recent_frame, columns=RECENT_COLUMNS, height=7,
                                           on_double_click=lambda event: self._home_open_recent())
        self.home_recent_table.frame.pack(fill="both", expand=True)
        panes.add(recent_frame, weight=1)

        new_frame = ttk.Labelframe(panes, text="最近收录（按网站新增顺序）", padding=6)
        toolbar = ttk.Frame(new_frame)
        toolbar.pack(fill="x", pady=(0, 2))
        self.home_new_status = tk.StringVar(master=self.root, value="")
        ttk.Label(toolbar, textvariable=self.home_new_status, style="Muted.TLabel").pack(side="left")
        action_button(toolbar, text="浏览最近收录", icon='book', command=lambda: self.show_page("newbooks")).pack(side="right")
        self.home_new_table = DataTable(new_frame, columns=TODAY_COLUMNS, height=7,
                                        on_double_click=lambda event: self._home_open_new())
        self.home_new_table.frame.pack(fill="both", expand=True)
        panes.add(new_frame, weight=1)

        self._home_recent_ids = []
        self._home_new_books = {}

    def _on_show_home(self) -> None:
        self.refresh_home()

    def refresh_home(self) -> None:
        self._refresh_home_cards()
        self._refresh_home_recent()
        self._refresh_home_newbooks()

    def _refresh_home_cards(self, stats=None) -> None:
        try:
            stats = stats or self.ctx.stats()
            accounts = self.ctx.accounts.accounts()
            today_downloads = stats['program_today']
            self.home_quota_hint.set('账户今日已用 %s · 额度资料最近刷新：%s · 失败 %s · 待修复记录 %s' %
                (stats['account_today'], stats['quota_refreshed'], stats['failed'], stats['record_pending']))
            if accounts:
                self.home_onboarding.pack_forget()
            values = {
                "accounts_total": stats["accounts_total"],
                "accounts_usable": stats["accounts_usable"],
                "remaining": stats["remaining"],
                "downloading": stats["downloading"],
                "today_downloads": today_downloads,
            }
            for key, value in values.items():
                self.home_cards[key].configure(text='未知' if key == 'remaining' and value < 0 else str(value))
        except Exception as exc:  # noqa: BLE001
            log.debug("首页统计刷新失败：%s", exc)

    def _refresh_home_recent(self) -> None:
        entries = self.ctx.db.history(limit=12)
        self.home_recent_table.clear()
        self._home_recent_ids = []
        for index, entry in enumerate(entries):
            iid = "hr-%d" % entry.id
            self._home_recent_ids.append(iid)
            tags = ("odd",) if index % 2 else ()
            self.home_recent_table.add((entry.downloaded_at, entry.title, entry.author, entry.year,
                                        (entry.extension or "").upper(), entry.account_name),
                                       iid=iid, tags=tags, text="书")

    def _refresh_home_newbooks(self) -> None:
        language = config.LANGUAGE_ALL
        self.home_new_status.set("加载中…")

        def work():
            return self.ctx.newbooks.fetch_today(force=False, language_filter=language)

        def done(page):
            self.home_new_table.clear()
            self._home_new_books.clear()
            books = list(page.books)[:30]
            cover_pairs = []
            for index, book in enumerate(books):
                iid = book_iid("hn", book)
                self._home_new_books[iid] = book
                tags = (("odd",) if index % 2 else ())
                self.home_new_table.add((book.title, book.author, normalize_year(book.year),
                                         language_label(book),
                                         book.display_extension, _first_seen_text(self.ctx.newbooks.arrival(book.id))),
                                        iid=iid, tags=tags, text="新")
                cover_pairs.append((book.cover, iid))
            self.home_new_status.set("共 %s 本（%s，新出现的在前）" % (page.total_items or '未知', "缓存" if page.from_cache else "本次结果"))
            self.load_covers(cover_pairs)
            self._refresh_book_download_markers()
            self.backfill_years_from(books)

        def failed(exc):
            self.home_new_status.set("暂无数据：%s" % exc)

        self.run_async(work, on_done=done, on_error=failed, name="首页今日新书", silent_error=True)

    def _home_open_recent(self) -> None:
        selection = self.home_recent_table.selected()
        if not selection:
            return
        try:
            entry_id = int(selection[0].split("-")[1])
        except (IndexError, ValueError):
            return
        entry = self.ctx.db.history_entry(entry_id)
        if entry is not None:
            self.open_path(entry.file_path)

    def _home_open_new(self) -> None:
        selection = self.home_new_table.selected()
        if selection and selection[0] in self._home_new_books:
            self.show_book_detail_dialog(self._home_new_books[selection[0]])
