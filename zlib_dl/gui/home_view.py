# -*- coding: utf-8 -*-
"""首页：统计卡片、最近下载、今日新书预览。"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import ttk

from ..logs import log
from .. import config
from ..models import normalize_year
from ..netutil import human_size
from ..services.douban import text_for
from .file_menu import bind_file_clipboard_keys, popup_file_menu
from .widgets import action_button, DataTable, book_iid, card, friendly_time, language_label
from .theme import PALETTE as P, on_theme_change
from .newbooks_view import _first_seen_text
from .table_tools import deletion_rows

RECENT_COLUMNS = [
    ("time", "时间", 110), ("title", "书名", 220), ("author", "作者", 120), ("douban_rating", "豆瓣评分", 72),
    ("year", "年份", 56),
    ("extension", "格式", 56), ("size", "大小", 80), ("account", "账号", 100),
]
TODAY_COLUMNS = [
    ("title", "书名", 220), ("author", "作者", 120), ("douban_rating", "豆瓣评分", 72), ("year", "年份", 56),
    ("language", "语言", 90),
    ("extension", "格式", 56), ("size", "大小", 80), ("date", "首次发现", 118),
    ("status", "下载状态", 70),
]

QUOTA_BAR_FALLBACK_SCALE = 100.0   # 额度还没刷新（上限未知）时，按百分制的刻度画


def quota_bar_color(remaining: int) -> str:
    """剩余额度配色：大于 50 绿、10–50 黄、小于 10 红（色板里的柔和色）。"""
    if remaining > 50:
        return "quota_ok"
    if remaining >= 10:
        return "quota_low"
    return "quota_danger"


def quota_bar_ratio(remaining: int, capacity: int) -> float:
    """进度条填充比例：按账户今日额度上限算，上限未知时按 100 的刻度，最多画满。"""
    if remaining <= 0:
        return 0.0
    return min(1.0, remaining / float(capacity if capacity > 0 else QUOTA_BAR_FALLBACK_SCALE))


class HomeMixin:
    # 卡片：(键, 标题, 图标)。第一排是核心指标，“更多统计”展开第二排。
    HOME_CORE_CARDS = [('accounts_usable', '可用账户', 'user'), ('remaining', '今日剩余额度', 'download'),
                       ('today_downloads', '今日完成', 'check'), ('total_downloads', '累计下载', 'book')]
    HOME_EXTRA_CARDS = [('accounts_total', '账户总数', 'user'), ('today_new_books', '当日新增书目', 'bell'),
                        ('hans_downloads', '简体中文', 'language'), ('hant_downloads', '繁体中文', 'language')]

    def _build_home_page(self, parent) -> None:
        """首页：问候 + 快捷搜索、核心指标卡片、首次使用步骤、最近活动。

        以前顶部是“首页”大字 + 三个零散按钮，下面一行灰字统计、一条横幅、再一个表格，
        信息层级平铺、视觉重心不明确。现在按“先找书 → 看状态 → 看最近”的顺序排版。
        """
        from .widgets import placeholder, recolor_card_icons
        # —— 第一行：问候与日期（左），快捷搜索（右）——
        header = ttk.Frame(parent)
        header.pack(fill="x", pady=(0, 12))
        greet = ttk.Frame(header)
        greet.pack(side="left", fill="y")
        self.home_greeting = tk.StringVar(master=self.root, value=self._home_greeting_text())
        ttk.Label(greet, textvariable=self.home_greeting, style="Greeting.TLabel").pack(anchor="w")
        self.home_quota_hint = tk.StringVar(master=self.root)
        self.home_quota_label = ttk.Label(greet, textvariable=self.home_quota_hint, style="Subtle.TLabel")
        self.home_quota_label.pack(anchor="w", pady=(2, 0))

        tools = ttk.Frame(header)
        tools.pack(side="right", anchor="center")
        action_button(tools, text="刷新", command=self.refresh_home).pack(side="right", padx=(6, 0))
        action_button(tools, text="搜索", icon="search", role="primary",
                      command=self._home_quick_search).pack(side="right", padx=(6, 0))
        self.home_search_var = tk.StringVar(master=self.root)
        self.home_search_entry = ttk.Entry(tools, textvariable=self.home_search_var, width=34)
        self.home_search_entry.pack(side="right", ipady=1)
        self.home_search_entry.bind("<Return>", lambda event: self._home_quick_search())
        placeholder(self.home_search_entry, self.home_search_var, "搜索书名、作者或 ISBN，回车直达")

        # —— 指标卡片 ——
        overview = ttk.Frame(parent)
        overview.pack(fill="x", pady=(0, 6))
        ttk.Label(overview, text="今日概览", style="SectionTitle.TLabel").pack(side="left", anchor="s")
        self.home_stats_toggle = action_button(overview, text='更多统计', role='link', command=self._toggle_home_stats)
        self.home_stats_toggle.configure(text='更多统计 ▾')
        self.home_stats_toggle.pack(side='right')
        action_button(overview, text='下载统计 →', role='link', command=lambda: self.show_page('stats')).pack(side='right', padx=(0, 12))
        self.home_cards = {}
        self.home_card_frames = {}
        cards = self.home_core_cards = ttk.Frame(parent)
        cards.pack(fill='x', pady=(0, 10))
        self.home_extra_stats = ttk.Frame(parent)
        for container, metrics in ((cards, self.HOME_CORE_CARDS), (self.home_extra_stats, self.HOME_EXTRA_CARDS)):
            for index, (key, title, icon) in enumerate(metrics):
                frame, value = card(container, title, bar=(key == 'remaining'), icon=icon)
                # 卡片放在偶数列、间距放在奇数列：四张卡片严格等宽，上下两排左右对齐
                frame.grid(row=0, column=index * 2, sticky='nsew')
                container.columnconfigure(index * 2, weight=1, uniform='card')
                if index:
                    container.columnconfigure(index * 2 - 1, minsize=10)
                self.home_cards[key], self.home_card_frames[key] = value, frame
        for key in ('accounts_total', 'accounts_usable', 'remaining'):
            self._bind_card(self.home_card_frames[key], lambda event: self.show_page('accounts'))
        self._bind_card(self.home_card_frames['today_downloads'], self._home_show_today_done)
        self._bind_card(self.home_card_frames['today_new_books'], lambda event: self.show_refresh_log())
        for key in ('total_downloads', 'hans_downloads', 'hant_downloads'):
            self._bind_card(self.home_card_frames[key], lambda event: self.show_page('history'))
        for frame in self.home_card_frames.values():
            self._bind_card_hover(frame)
        bar_canvas = getattr(self.home_card_frames['remaining'], 'bar_canvas', None)
        if bar_canvas is not None:
            bar_canvas.bind('<Configure>', lambda event: self._render_home_quota_bar())
            on_theme_change(self._render_home_quota_bar)
        on_theme_change(lambda: recolor_card_icons(parent))

        # —— 首次使用：三步走（有账户后自动收起）——
        self.home_onboarding = ttk.Frame(parent, padding=(14, 9), style='Onboard.TFrame')
        self.home_onboarding.pack(fill='x', pady=(0, 10))
        ttk.Label(self.home_onboarding, text='开始使用', style='OnboardTitle.TLabel').pack(side='left', padx=(0, 14))
        for number, text in enumerate(('添加自己的账户', '设置保存目录', '搜索并下载'), 1):
            ttk.Label(self.home_onboarding, text=str(number), style='StepNum.TLabel').pack(side='left')
            ttk.Label(self.home_onboarding, text=text, style='Step.TLabel').pack(side='left', padx=(6, 14))
        next_steps = ttk.Frame(self.home_onboarding, style='Onboard.TFrame')
        next_steps.pack(side='right')
        action_button(next_steps, text='保存目录', icon='folder',
                      command=lambda: self.show_page('settings')).pack(side='right', padx=(6, 0))
        action_button(next_steps, text='添加账户', command=self.add_account_dialog).pack(side='right')

        # —— 最近活动 ——
        activity = ttk.Frame(parent)
        activity.pack(fill="both", expand=True)
        panes = self.home_activity_tabs = ttk.Notebook(activity)
        panes.pack(fill="both", expand=True)
        self.home_view_all = ttk.Label(activity, text="查看全部 →", style="Link.TLabel", cursor="hand2")
        self.home_view_all.place(relx=1.0, x=-4, y=8, anchor="ne")
        self.home_view_all.bind("<Button-1>", lambda event: self._home_view_all())

        recent_frame = ttk.Frame(panes, padding=(0, 8, 0, 0))
        self.home_recent_table = DataTable(recent_frame, columns=RECENT_COLUMNS, height=7, show_tree=False,
                                           on_double_click=lambda event: self._home_open_recent())
        self.home_recent_table.frame.pack(fill="both", expand=True)
        self.home_recent_table.tree.bind("<Delete>", self._home_recent_delete)
        self.home_recent_table.set_empty_state("还没有下载记录。\n在搜索页勾选图书，点击“开始下载”。",
                                               action_text="去搜索", command=lambda: self.show_page("search"),
                                               icon="search")
        panes.add(recent_frame, text="最近下载")

        new_frame = ttk.Frame(panes, padding=(0, 8, 0, 0))
        toolbar = ttk.Frame(new_frame)
        toolbar.pack(fill="x", pady=(0, 4))
        self.home_new_status = tk.StringVar(master=self.root, value="")
        ttk.Label(toolbar, textvariable=self.home_new_status, style="Muted.TLabel").pack(side="left")
        action_button(toolbar, text="浏览最近收录", icon='book', command=lambda: self.show_page("newbooks")).pack(side="right")
        self.home_new_table = DataTable(new_frame, columns=TODAY_COLUMNS, height=7,
                                        on_double_click=lambda event: self._home_open_new())
        self.home_new_table.frame.pack(fill="both", expand=True)
        panes.add(new_frame, text="最近收录")

        self._home_recent_ids = []
        self._home_recent_entries = {}
        self._home_new_books = {}

    @staticmethod
    def _home_greeting_text(now=None) -> str:
        from datetime import datetime
        now = now or datetime.now()
        hour = now.hour
        if 5 <= hour < 11:
            part = '早上好'
        elif 11 <= hour < 13:
            part = '中午好'
        elif 13 <= hour < 18:
            part = '下午好'
        else:
            part = '晚上好'
        return '%s · %d月%d日 星期%s' % (part, now.month, now.day, '一二三四五六日'[now.weekday()])

    def _home_quick_search(self) -> None:
        """首页搜索框：带着关键词直接跳到搜索页并开始搜索；空关键词只切到搜索页并聚焦。"""
        text = self.home_search_var.get().strip()
        self.show_page("search")
        if not text:
            try:
                self.search_entry.focus_set()
            except (AttributeError, tk.TclError):
                pass
            return
        self.search_var.set(text)
        self.home_search_var.set("")
        self.do_search(1)

    def _home_view_all(self) -> None:
        try:
            index = self.home_activity_tabs.index(self.home_activity_tabs.select())
        except tk.TclError:
            index = 0
        self.show_page("history" if index == 0 else "newbooks")

    def _bind_card_hover(self, frame) -> None:
        """鼠标移到可点的卡片上时边框换成黛青色，提示可以点击。"""
        def enter(event):
            frame.configure(style="CardHover.TFrame")

        def leave(event):
            try:
                x, y = frame.winfo_pointerxy()
                inside = frame.winfo_containing(x, y)
            except (tk.TclError, KeyError):
                inside = None
            while inside is not None and inside is not frame:
                inside = getattr(inside, "master", None)
            if inside is None:
                frame.configure(style="CardBorder.TFrame")
        pending = [frame]
        while pending:
            current = pending.pop()
            current.bind("<Enter>", enter, add="+")
            current.bind("<Leave>", leave, add="+")
            pending.extend(current.winfo_children())

    def _toggle_home_stats(self):
        if self.home_extra_stats.winfo_manager():
            self.home_extra_stats.pack_forget()
            self.home_stats_toggle.configure(text='更多统计 ▾')
        else:
            self.home_extra_stats.pack(fill='x', after=self.home_core_cards, pady=(0, 10))
            self.home_stats_toggle.configure(text='收起统计 ▴')

    def _on_show_home(self) -> None:
        self.refresh_home()

    def refresh_home(self) -> None:
        self._refresh_home_cards()
        self._refresh_home_recent()
        self._refresh_home_newbooks()

    def quota_plan(self):
        from ..quota_plan import plan
        return plan(self.ctx.accounts.accounts(), self.ctx.downloads.queue.all())

    def _home_quota_caption(self, stats) -> str:
        """剩余额度卡片下方：今日已用，队列有待下载时加上预计几天下完（C5 额度规划）。"""
        text = '账户今日已用 %s' % stats['account_today']
        if int(stats.get('remaining') or 0) < 0:
            # 额度未知：说清楚在做什么，别让“未知”看着像卡住了
            return '正在后台刷新账户额度…' if getattr(self, '_quota_probe_running', False) else text
        try:
            short = self.quota_plan().short()
        except Exception:  # noqa: BLE001 - 规划只是提示，失败不影响卡片
            short = ''
        return short or text   # “今日已用”在页首提示行里也有；有待下载时这里换成规划

    def show_quota_plan(self) -> None:
        self.toast(self.quota_plan().text(), 'info')

    def _refresh_home_cards(self, stats=None) -> None:
        try:
            stats = stats or self.ctx.stats()
            accounts = self.ctx.accounts.accounts()
            today_downloads = stats['program_today']
            self.home_greeting.set(self._home_greeting_text())
            self.home_quota_hint.set('额度资料最近刷新：%s · 账户今日已用 %s · 失败 %s · 待修复记录 %s' %
                (stats['quota_refreshed'], stats['account_today'], stats['failed'], stats['record_pending']))
            if accounts:
                self.home_onboarding.pack_forget()
            # 走带版本号缓存的读取：状态栏每秒调到这里，没有写入时不会重复查 SQLite
            cached = self.ctx.library_stats()
            values = {
                "accounts_total": stats["accounts_total"],
                "accounts_usable": stats["accounts_usable"],
                "remaining": stats["remaining"],
                "today_downloads": today_downloads,
                "today_new_books": cached["today_new"],
                "total_downloads": cached["total"],
                "hans_downloads": cached["hans"],
                "hant_downloads": cached["hant"],
            }
            for key, value in values.items():
                text = '未知' if key == 'remaining' and value < 0 else str(value)
                if key == 'accounts_usable':
                    text = '%s / %s' % (value, stats['accounts_total'])
                self.home_cards[key].configure(text=text)
            captions = {
                'accounts_usable': '共 %s 个账户' % stats['accounts_total'] if stats['accounts_total'] else '还没有账户，点此添加',
                'remaining': self._home_quota_caption(stats),
                'today_downloads': '失败 %s · 待修复 %s' % (stats['failed'], stats['record_pending']),
                'total_downloads': '简体 %s · 繁体 %s' % (cached['hans'], cached['hant']),
                'accounts_total': '启用中 %s' % stats['accounts_usable'],
                'today_new_books': '点击查看刷新记录',
                'hans_downloads': '累计下载中的简体书',
                'hant_downloads': '累计下载中的繁体书',
            }
            for key, text in captions.items():
                caption = getattr(self.home_card_frames.get(key), 'caption', None)
                if caption is not None and str(caption.cget('text')) != text:
                    caption.configure(text=text)
            remaining = int(stats.get('remaining') or 0)
            capacity = sum(account.record.downloads_limit for account in self.ctx.accounts.enabled_accounts()
                           if account.record.downloads_limit > 0)
            self._quota_bar_values = (remaining, capacity)
            self._render_home_quota_bar()
            # 卡片可点但没有提示：鼠标悬停显示将要去哪里
            for key, hint in self.HOME_CARD_HINTS.items():
                frame = self.home_card_frames.get(key)
                if frame is not None:
                    self._set_card_tooltip(frame, hint)
        except Exception as exc:  # noqa: BLE001
            log.debug("首页统计刷新失败：%s", exc)

    def _render_home_quota_bar(self) -> None:
        """重画“账户剩余额度”卡片底部的进度条：剩余越少颜色越警示，未知只留灰色轨道。"""
        frame = self.home_card_frames.get("remaining")
        canvas = getattr(frame, "bar_canvas", None)
        if canvas is None:
            return
        remaining, capacity = getattr(self, "_quota_bar_values", (-1, 0))
        canvas.configure(bg=P["surface"])
        canvas.delete("all")
        width = max(int(canvas.winfo_width()), 1)
        height = max(int(canvas.cget("height")), 1)
        canvas.create_rectangle(0, 0, width, height, fill=P["subtle"], outline="")
        if remaining > 0:
            filled = min(width, max(2, int(round(width * quota_bar_ratio(remaining, capacity)))))
            canvas.create_rectangle(0, 0, filled, height, fill=P[quota_bar_color(remaining)], outline="")

    HOME_CARD_HINTS = {
        "accounts_total": "单击：打开账户管理",
        "accounts_usable": "单击：打开账户管理",
        "remaining": "单击：打开账户管理",
        "today_downloads": "单击：查看今天完成的下载",
        "today_new_books": "单击：打开刷新记录",
        "total_downloads": "单击：打开下载历史",
        "hans_downloads": "单击：打开下载历史",
        "hant_downloads": "单击：打开下载历史",
    }

    def _set_card_tooltip(self, widget, text: str) -> None:
        """给卡片挂上悬停提示；重复调用只更新文字，不重复绑定。"""
        existing = getattr(widget, "_zlib_card_tip", None)
        if existing is None:
            class _CardTip:
                def __init__(self, target):
                    self.target = target
                    self.window = None
                    self.after = None
                    target.bind("<Enter>", self.enter, add="+")
                    target.bind("<Leave>", self.hide, add="+")
                    target.bind("<ButtonPress>", self.hide, add="+")
                    target.bind("<Destroy>", self.hide, add="+")

                def enter(self, event=None):
                    self.after = self.target.after(600, lambda: self.show(event))

                def show(self, event):
                    self.after = None
                    text = getattr(self.target, "_zlib_card_tip", "")
                    if not text or not self.target.winfo_ismapped():
                        return
                    self.window = tk.Toplevel(self.target)
                    self.window.overrideredirect(True)
                    ttk.Label(self.window, text=text, padding=(10, 7), style="Tooltip.TLabel").pack()
                    self.window.update_idletasks()
                    x = self.target.winfo_rootx() + 12
                    y = self.target.winfo_rooty() + self.target.winfo_height() + 4
                    self.window.geometry("+%d+%d" % (max(0, x), max(0, y)))

                def hide(self, event=None):
                    if self.after:
                        try:
                            self.target.after_cancel(self.after)
                        except tk.TclError:
                            pass
                        self.after = None
                    if self.window:
                        self.window.destroy()
                        self.window = None

            existing = widget._zlib_card_tip_impl = _CardTip(widget)
        widget._zlib_card_tip = text

    def _refresh_home_recent(self) -> None:
        entries = self.ctx.db.history(limit=12)
        self.home_recent_table.clear()
        self._home_recent_ids = []
        self._home_recent_entries = {}
        for index, entry in enumerate(entries):
            iid = "hr-%d" % entry.id
            self._home_recent_ids.append(iid)
            self._home_recent_entries[iid] = entry
            tags = ("odd",) if index % 2 else ()
            self.home_recent_table.add((friendly_time(entry.downloaded_at), entry.title, entry.author,
                                        text_for(entry.title, entry.author), entry.year,
                                        (entry.extension or "").upper(), human_size(entry.filesize),
                                        entry.account_name),
                                       iid=iid, tags=tags)
        self._schedule_douban_ratings()

    HOME_NEWBOOKS_ROWS = 30

    def _refresh_home_newbooks(self) -> None:
        # 与“最近收录”页用同一组已应用条件（年份、语言、每页条数）：读的是同一份当天缓存，
        # 以前首页固定用“去年–今年 · 简繁中文 · 默认条数”，和收录页的条件不同，书目自然对不上。
        query = self.newbooks_applied_query() if hasattr(self, 'newbooks_applied_query') else {}
        query.pop('_label', None)
        self.home_new_status.set("加载中…")

        def work():
            return self.ctx.newbooks.fetch_today(force=False, source='home', **query)

        def failed(exc):
            self.home_new_status.set("暂无数据：%s" % exc)

        self.run_async(work, on_done=self._render_home_newbooks, on_error=failed, name="首页今日新书", silent_error=True)

    def _render_home_newbooks(self, page) -> None:
        """首页“最近收录”：显示收录页第 1 页的前 30 本，顺序与收录页（默认排序）一致。"""
        self.home_new_table.clear()
        self._home_new_books.clear()
        books = list(page.books)[:self.HOME_NEWBOOKS_ROWS]
        cover_pairs = []
        for index, book in enumerate(books):
            iid = book_iid("hn", book)
            self._home_new_books[iid] = book
            tags = (("odd",) if index % 2 else ())
            # “下载状态”先留空：_refresh_book_download_markers 会异步补上
            # （避免刷新首页时在主线程逐本查 SQLite）。
            self.home_new_table.add((book.title, book.author, text_for(book.title, book.author),
                                     normalize_year(book.year),
                                     language_label(book),
                                     book.display_extension,
                                     book.filesize_string or human_size(book.filesize),
                                     _first_seen_text(self.ctx.newbooks.arrival(book.id)),
                                     ""),
                                    iid=iid, tags=tags, text="新")   # 封面到之前显示按书名生成的小封面
            cover_pairs.append((book.cover, iid))
        label = self.newbooks_applied_query().get('_label', '') if hasattr(self, 'newbooks_applied_query') else ''
        shown = ("显示前 %d 本" % len(books)) if len(page.books) > len(books) else ("显示 %d 本" % len(books))
        self.home_new_status.set("%s · 共 %s 本（%s，与“最近收录”第 1 页一致，%s）" % (
            label or "默认条件", page.total_items or '未知', shown, "当天缓存" if page.from_cache else "刚刷新"))
        self.load_covers(cover_pairs)
        self._refresh_book_download_markers()
        self.backfill_years_from(books)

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

    def _home_recent_delete(self, event=None):
        """最近下载列表按 Del：删除勾选行；未勾选时删除点击（焦点）行。不动磁盘文件。"""
        entry_ids = []
        for iid in deletion_rows(self.home_recent_table):
            if iid.startswith("hr-"):
                try:
                    entry_ids.append(int(iid[3:]))
                except ValueError:
                    continue
        if not entry_ids:
            return "break"
        from .undo import offer_history_undo
        rows = self.ctx.db.history_rows(entry_ids)
        for entry_id in entry_ids:
            self.ctx.db.delete_history(entry_id)
        log.info("已删除 %d 条下载历史", len(entry_ids))
        self._refresh_home_recent()
        if self.current_page == "history":
            self.refresh_history()
        offer_history_undo(self, rows)
        return "break"

    # —— 统计卡片交互 ——

    def _restore_dialog_geometry(self, dialog, saved: str) -> bool:
        """恢复弹窗尺寸与位置；屏幕变小或位置已不可见时只恢复尺寸。返回是否应用了记忆值。"""
        import re
        match = re.fullmatch(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", saved or "")
        if not match:
            return False
        width, height = int(match.group(1)), int(match.group(2))
        x, y = int(match.group(3).replace("+-", "-")), int(match.group(4).replace("+-", "-"))
        screen_w, screen_h = dialog.winfo_screenwidth(), dialog.winfo_screenheight()
        width, height = min(max(width, 680), screen_w), min(max(height, 360), screen_h)
        if -width + 120 <= x <= screen_w - 120 and 0 <= y <= screen_h - 60:
            dialog.geometry("%dx%d%+d%+d" % (width, height, x, y))
        else:
            dialog.geometry("%dx%d" % (width, height))
        return True

    def _bind_card(self, widget, handler, *, double=False):
        """卡片内的标签/边框都要可点，递归绑定。

        所有卡片统一单击触发：以前“今日完成”“当日新增书目”需要双击、其它卡片只需单击，
        外观一致但手势不一致，用户得试两次才知道。
        """
        sequence = "<Double-Button-1>" if double else "<Button-1>"
        pending = [widget]
        while pending:
            current = pending.pop()
            try:
                current.configure(cursor="hand2")
            except tk.TclError:
                pass
            current.bind(sequence, handler)
            pending.extend(current.winfo_children())

    def _home_show_today_done(self, event=None):
        """双击“本程序今日完成”卡片：弹出今日完成列表（尺寸、位置与列宽会记住）。"""
        from datetime import date
        today = date.today().isoformat()
        entries = self.ctx.db.history(date_from=today, date_to=today, limit=1000)
        dialog = tk.Toplevel(self.root)
        dialog.title("本程序今日完成 - %s" % today)
        dialog.transient(self.root)
        dialog.minsize(680, 360)
        if not self._restore_dialog_geometry(dialog, getattr(self.ctx.settings, 'today_done_geometry', '')):
            dialog.geometry("980x560")
        ttk.Label(dialog, text="今日完成 %d 本（双击行打开文件）" % len(entries),
                  style="Heading.TLabel", padding=(14, 12, 14, 6)).pack(anchor="w")
        table = DataTable(dialog, columns=[("time", "完成时间", 140), ("title", "书名", 260),
            ("author", "作者", 120), ("douban_rating", "豆瓣评分", 72), ("extension", "格式", 60), ("size", "大小", 80),
            ("account", "账号", 110), ("path", "文件路径", 330)], height=14)
        table.frame.pack(fill="both", expand=True, padx=14)
        table.configure_layout([key for key, _, _ in table.columns],
                               saved=self.ctx.settings.table_layouts.get('today_done'),
                               on_change=lambda layout: self._save_table_layout('today_done', layout))
        records = {}
        for index, entry in enumerate(entries):
            iid = "td-%d" % entry.id
            records[iid] = entry
            table.add((entry.downloaded_at, entry.title, entry.author, text_for(entry.title, entry.author),
                       (entry.extension or "").upper(),
                       human_size(entry.filesize), entry.account_name or entry.account_id, entry.file_path),
                      iid=iid, tags=(("odd",) if index % 2 else ()))
        if not entries:
            table.set_empty_state("今天还没有完成任何下载。\n完成的书会记录在这里。",
                                  action_text="查看下载历史", command=lambda: self.show_page("history"), icon="download")

        def selected_entry():
            row = (table.selected() or [""])[0]
            return records.get(row)

        def open_file(event=None):
            entry = selected_entry()
            if entry is not None:
                self.open_path(entry.file_path)

        def open_folder():
            entry = selected_entry()
            if entry is not None:
                self.open_directory(os.path.dirname(entry.file_path))

        table.tree.bind("<Double-1>", open_file)
        self.douban_loader.register(table, lambda: records)

        # 右键 / Shift+F10：打开文件、打开目录、发送到 Kindle（本机装了才显示）
        menu = tk.Menu(table.tree, tearoff=False)

        def selected_paths():
            return [records[row].file_path or "" for row in table.selected() if row in records]

        def show_menu(event=None):
            if event is not None:
                iid = table.tree.identify_row(event.y)
                if iid:
                    table.tree.focus(iid)
                    if iid not in table.tree.selection():
                        table.tree.selection_set(iid)
            return popup_file_menu(self, table.tree, menu, selected_paths(), open_file=open_file,
                                   open_folder=open_folder, open_folder_label="打开目录", event=event)

        table.tree.bind("<Button-3>", show_menu)
        table.tree.bind("<Shift-F10>", lambda event: show_menu())
        bind_file_clipboard_keys(self, table.tree, selected_paths)

        # 记忆尺寸与位置：拖动/缩放时记录，关闭（含随主程序退出）时写回设置
        geometry_state = {'value': ''}

        def remember_geometry(event):
            if event.widget is dialog:
                geometry_state['value'] = dialog.geometry()

        def save_geometry():
            value = geometry_state['value']
            if value and value != getattr(self.ctx.settings, 'today_done_geometry', ''):
                self.ctx.settings.today_done_geometry = value
                try:
                    self.ctx.config_manager.save(self.ctx.settings)
                except OSError as exc:
                    log.warning('保存“今日完成”窗口尺寸失败：%s', exc)

        def close_dialog():
            save_geometry()
            dialog.destroy()

        dialog.bind('<Configure>', remember_geometry, add='+')
        dialog.protocol('WM_DELETE_WINDOW', close_dialog)
        dialog.bind('<Destroy>', lambda event: save_geometry() if event.widget is dialog else None, add='+')

        controls = ttk.Frame(dialog, padding=12)
        controls.pack(fill="x")
        action_button(controls, text="打开文件", icon="book", command=open_file).pack(side="left", padx=3)
        action_button(controls, text="打开目录", icon="folder", command=open_folder).pack(side="left", padx=3)
        action_button(controls, text="关闭", command=close_dialog).pack(side="right")
        self._today_done_dialog = {"dialog": dialog, "table": table, "records": records, "open": open_file,
                                   "menu": menu, "show_menu": show_menu}
        return "break"
