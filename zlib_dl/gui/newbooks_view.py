# -*- coding: utf-8 -*-
"""今日新书页面：年份/语言筛选，按服务端新增时间排序及分页。"""

from __future__ import annotations

import time
import tkinter as tk
from datetime import date, datetime, timedelta
from tkinter import messagebox, ttk
from typing import Dict, List

from .. import config
from ..logs import log
from ..models import Book, SearchPage
from .pager import PagerBar
from .widgets import action_button, BOOK_COLUMNS, DataTable, book_iid, book_row

_LANGUAGE_LABEL_TO_CODE = {"简繁中文": config.LANGUAGE_ALL,
                           **{config.LANGUAGE_LABELS[code]: code for code in config.LANGUAGE_API_NAMES}}

NEW_BOOK_COLUMNS = [
    ("title", "书名", 240),
    ("author", "作者", 130),
    ("douban_rating", "豆瓣评分", 72),
    ("publisher", "出版社", 130),
    ("language", "语言", 100),
    ("year", "年份", 56),
    ("extension", "格式", 56),
    ("size", "大小", 76),
    ("first_seen", "首次发现", 118),
    ("book_id", "Book ID", 84),
    ("hash", "Hash", 64),
    ("status", "下载状态", 70),
]


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _first_seen_text(arrival) -> str:
    """本机首次发现该书的时间；无从判断出现时间的较早书目显示“较早”。

    今天/昨天用相对日期，同年只显示月日，跟年显示完整日期，避免跟年混淆。
    """
    if not arrival:
        return ""
    when, not_before = arrival
    if not_before <= 0:
        return "较早"
    stamp = datetime.fromtimestamp(when)
    today = date.today()
    if stamp.date() == today:
        return "今天 " + stamp.strftime("%H:%M")
    if stamp.date() == today - timedelta(days=1):
        return "昨天 " + stamp.strftime("%H:%M")
    if stamp.year == today.year:
        return stamp.strftime("%m-%d %H:%M")
    return stamp.strftime("%Y-%m-%d")


class NewBooksMixin:
    def _build_newbooks_page(self, parent) -> None:
        from .flow_toolbar import FlowToolbar, FilterSummary
        from .download_controls import DownloadControls
        from .newbooks_tools import choose_languages, build_tools, more_menu
        # 工具栏两行：第一行“刷新 + 服务器筛选（年份、语言）+ 筛选与设置 + 更多操作”，
        # 第二行“下载 + 选择”。本页查找、格式、排序、组合语言、离线、自动刷新等收进“筛选与设置”面板，
        # 以前五行工具栏在最小窗口下只给表格留 7 行。
        toolbar = FlowToolbar(parent)
        toolbar.pack(fill='x', pady=(0, 6))
        toolbar.add(ttk.Label(toolbar, text='最近收录', style='Heading.TLabel'))
        self.newbooks_refresh_button = toolbar.add(action_button(toolbar, text='刷新收录', icon='refresh', role='primary',
            command=lambda: self.refresh_newbooks(force=True)))
        years = toolbar.group()
        ttk.Label(years, text='年份').pack(side='left', padx=(6, 4))
        saved_filter = self.ctx.settings.newbooks_filter
        self.newbooks_year_from = tk.StringVar(master=self.root, value=str(saved_filter.get('start', date.today().year - 1)))
        self.newbooks_year_to = tk.StringVar(master=self.root, value=str(saved_filter.get('end', date.today().year)))
        for index, var in enumerate((self.newbooks_year_from, self.newbooks_year_to)):
            if index:
                ttk.Label(years, text='至').pack(side='left', padx=4)
            box = ttk.Spinbox(years, from_=1, to=9999, width=5, textvariable=var)
            box.pack(side='left')
            box.bind('<Return>', lambda event: self.refresh_newbooks(force=False, source='filter'))
        language = toolbar.group()
        ttk.Label(language, text='语言').pack(side='left', padx=(6, 4))
        saved_language = saved_filter.get('language', '简繁中文')
        self.newbooks_language_var = tk.StringVar(master=self.root,
            value=saved_language if saved_language in _LANGUAGE_LABEL_TO_CODE or saved_language == '组合语言' else '简繁中文')
        combo = ttk.Combobox(language, textvariable=self.newbooks_language_var, width=9, state='readonly', values=list(_LANGUAGE_LABEL_TO_CODE))
        combo.pack(side='left')
        combo.bind('<<ComboboxSelected>>', lambda event: self.refresh_newbooks(force=False, source='filter'))
        self.newbooks_tools_var = tk.StringVar(master=self.root, value='筛选 ▾')
        self.newbooks_tools_button = toolbar.add(action_button(toolbar, textvariable=self.newbooks_tools_var, icon='sort',
                                                               command=self._toggle_newbooks_tools))
        more = toolbar.add(action_button(toolbar, text='更多操作', command=lambda: more_menu(self, more)))

        # 折叠面板：服务器条件的补充操作 + 本页筛选 + 自动刷新（build_tools 往 panel 里加本页筛选控件）
        panel = self.newbooks_tools_panel = FlowToolbar(parent, style='Panel.TFrame', padding=(10, 6))
        panel.add(action_button(panel, text='组合语言', icon='language', command=lambda: choose_languages(self)))
        panel.add(action_button(panel, text='应用筛选', icon='check', command=lambda: self.refresh_newbooks(force=False, source='filter')))
        panel.add(action_button(panel, text='离线', icon='book', command=lambda: self.refresh_newbooks(force=False, offline=True, source='offline')))
        auto = panel.group(style='Panel.TFrame')
        self.newbooks_auto_var = tk.BooleanVar(master=self.root, value=bool(self.ctx.settings.newbooks_auto_refresh))
        self.newbooks_auto_minutes = tk.StringVar(master=self.root, value=str(int(self.ctx.settings.newbooks_auto_refresh or 10)))
        ttk.Checkbutton(auto, text='自动刷新', variable=self.newbooks_auto_var, style='Panel.TCheckbutton',
                        command=self._apply_newbooks_auto_refresh).pack(side='left')
        self.newbooks_auto_spin = ttk.Spinbox(auto, from_=1, to=1440, width=5, textvariable=self.newbooks_auto_minutes)
        self.newbooks_auto_spin.pack(side='left', padx=3)
        self.newbooks_auto_spin.bind('<Return>', self._apply_newbooks_auto_refresh)
        self.newbooks_auto_spin.bind('<FocusOut>', self._apply_newbooks_auto_refresh)
        ttk.Label(auto, text='分钟', style='Panel.TLabel').pack(side='left')
        # 连续无新书时自动放慢（见 services.newbooks.adaptive_interval），这里显示当前实际间隔
        self.newbooks_auto_hint = tk.StringVar(master=self.root, value='')
        ttk.Label(auto, textvariable=self.newbooks_auto_hint, style='BarHint.TLabel').pack(side='left', padx=(4, 0))
        panel.add(action_button(panel, text='刷新记录', icon='file', command=self.show_refresh_log))
        panel.add(action_button(panel, text='显示列', command=lambda: self.newbooks_table.show_columns_menu()))

        actions = FlowToolbar(parent)
        actions.pack(fill='x', pady=(0, 5))
        self.newbooks_download_actions = actions.add(DownloadControls(actions, self,
            lambda planned, jump: self._newbooks_add(not planned, jump=jump), enabled=False))
        self.newbooks_download_button = self.newbooks_download_actions.start
        mode = actions.group()
        ttk.Label(mode, text='版本').pack(side='left', padx=(4, 4))
        self.newbooks_download_mode_var = tk.StringVar(master=self.root, value=config.DOWNLOAD_MODES[self.ctx.settings.download_mode])
        ttk.Combobox(mode, textvariable=self.newbooks_download_mode_var, state='readonly', width=14,
                     values=list(config.DOWNLOAD_MODES.values())).pack(side='left')
        self.newbooks_table = DataTable(parent, columns=[('checked', '选择', 44), *NEW_BOOK_COLUMNS], height=18,
                                        on_double_click=self._newbooks_double_click)
        for column, label in self.NEWBOOK_HEADER_SORT.items():
            self.newbooks_table.tree.heading(column, command=lambda lbl=label: self._sort_newbooks_column(lbl))
        self.newbooks_table.frame.pack(fill='both', expand=True)
        self.newbooks_status_var = tk.StringVar(master=self.root, value='按网站新增顺序浏览；出版年份是筛选条件。')
        self.newbooks_pager = PagerBar(parent, on_page=self._newbooks_goto, on_jump=self._newbooks_jump_to,
                                       on_size=self._newbooks_size_changed, sizes=config.PAGE_SIZE_CHOICES['newbooks'],
                                       size=self.page_size('newbooks'), status_var=self.newbooks_status_var)
        self.newbooks_pager.frame.pack(side='bottom', before=self.newbooks_table.frame, fill='x', pady=(6, 0))
        self.newbooks_prev, self.newbooks_next = self.newbooks_pager.prev, self.newbooks_pager.next
        self.newbooks_jump_var = self.newbooks_pager.page_var
        self._newbooks_books: Dict[str, Book] = {}
        self._newbooks_loaded = False
        self._newbooks_page = 1
        self._newbooks_request_id = 0
        self._newbooks_applied_filter = None
        build_tools(self, parent, actions, panel=panel)
        self.newbooks_filter_summary = FilterSummary(parent, command=self.reset_newbooks_filters)
        self.newbooks_filter_summary.clear.configure(text='恢复默认筛选')
        self.newbooks_filter_summary.pack(fill='x', before=actions, pady=(0, 4))
        self._after_newbooks_refresh = None
        self.newbooks_auto_spin.configure(state='normal' if self.newbooks_auto_var.get() else 'disabled')
        self._schedule_newbooks_auto_refresh()

    def _toggle_newbooks_tools(self, show=None):
        """展开 / 收起“筛选与设置”面板（位于第一行工具栏下方）。"""
        panel = self.newbooks_tools_panel
        visible = bool(panel.winfo_manager())
        show = (not visible) if show is None else bool(show)
        if show and not visible:
            panel.pack(fill='x', pady=(0, 6), after=panel.master.pack_slaves()[0])
        elif not show and visible:
            panel.pack_forget()
        self.newbooks_tools_var.set('筛选 ▴' if show else '筛选 ▾')

    def reset_newbooks_filters(self):
        from .newbooks_tools import clear_local_filters
        self.newbooks_year_from.set(str(date.today().year - 1))
        self.newbooks_year_to.set(str(date.today().year))
        self.newbooks_language_var.set('简繁中文')
        clear_local_filters(self, apply=False)
        self.refresh_newbooks(force=False, source='filter')

    def show_refresh_log(self):
        """打开“刷新记录”弹窗：每次刷新的时间、书目和当日/累计统计。"""
        from .refresh_log import show_refresh_log
        return show_refresh_log(self)

    # —— 自定义时间自动刷新 ——

    NEWBOOK_HEADER_SORT = {"title": "书名", "author": "作者", "year": "年份",
                           "extension": "格式", "size": "大小", "first_seen": "首次发现"}

    def _sort_newbooks_column(self, label: str) -> None:
        """表头点击：在升/降序间切换（大小、年份首次点击降序，文本列首次点击升序）。"""
        from .newbooks_tools import SORT_CHOICES, set_sort
        if label == "首次发现":
            target = "首次发现"
        else:
            current = self.newbooks_sort.get()
            if current == "%s ↑" % label:
                target = "%s ↓" % label
            elif current == "%s ↓" % label:
                target = "%s ↑" % label
            else:
                target = "%s ↓" % label if label in ("大小", "年份") else "%s ↑" % label
        set_sort(self, target if target in SORT_CHOICES else "默认")

    def _newbooks_auto_minutes_value(self) -> int:
        try:
            return max(1, min(1440, int(float(self.newbooks_auto_minutes.get()))))
        except (TypeError, ValueError):
            return 10

    def _apply_newbooks_auto_refresh(self, event=None):
        """勾选/修改分钟数后立即保存，并按新间隔重排定时器。"""
        enabled = bool(self.newbooks_auto_var.get())
        previous = int(getattr(self.ctx.settings, 'newbooks_auto_refresh', 0) or 0)
        minutes = self._newbooks_auto_minutes_value() if enabled else 0
        if enabled:
            self.newbooks_auto_minutes.set(str(minutes))
        self.newbooks_auto_spin.configure(state='normal' if enabled else 'disabled')
        if minutes != previous:
            self._newbooks_idle_streak = 0
            self.ctx.settings.newbooks_auto_refresh = minutes
            try:
                self.ctx.config_manager.save(self.ctx.settings)
            except OSError as exc:
                log.warning('保存自动刷新设置失败：%s', exc)
            self.toast('已开启最近收录自动刷新：每 %d 分钟' % minutes if enabled else '已关闭最近收录自动刷新', 'success' if enabled else 'info')
        self._schedule_newbooks_auto_refresh()
        return 'break' if event is not None else None

    def _schedule_newbooks_auto_refresh(self):
        after_id = getattr(self, '_after_newbooks_refresh', None)
        if after_id:
            try:
                self.root.after_cancel(after_id)
            except tk.TclError:
                pass
            self._after_newbooks_refresh = None
        minutes = self._newbooks_effective_interval()
        base = int(getattr(self.ctx.settings, 'newbooks_auto_refresh', 0) or 0)
        hint = getattr(self, 'newbooks_auto_hint', None)
        if hint is not None:
            hint.set('（暂无新书，已放慢到每 %d 分钟）' % minutes if base > 0 and minutes > base else '')
        if minutes > 0 and not self._closing:
            self._after_newbooks_refresh = self.root.after(minutes * 60 * 1000, self._auto_refresh_newbooks)

    QUICK_RETRY_SECONDS = 45

    def _schedule_newbooks_quick_retry(self, exc) -> None:
        """自动刷新偶发失败（TLS 断开、连接被重置、5xx）：45 秒后补刷一次，不必等满整个间隔。

        每轮只补一次；补刷仍失败就按正常间隔等下一轮，避免网络真断时连续请求。
        """
        if self._closing or getattr(self, '_newbooks_quick_retried', False):
            return
        if not int(getattr(self.ctx.settings, 'newbooks_auto_refresh', 0) or 0):
            return
        from .. import errors as error_kinds
        if error_kinds.classify(exc) not in ('network', 'domain', 'other'):
            return
        self._newbooks_quick_retried = True
        log.info('最近收录自动刷新失败，%d 秒后补刷一次', self.QUICK_RETRY_SECONDS)

        def retry():
            self._after_newbooks_retry = None
            if self._closing or getattr(self, '_newbooks_inflight', False):
                return
            self.refresh_newbooks(force=True, background=True, source='auto')
        self._after_newbooks_retry = self.root.after(self.QUICK_RETRY_SECONDS * 1000, retry)

    def _newbooks_effective_interval(self) -> int:
        """实际自动刷新间隔：连续几次没有新书就逐步放慢，有新书立即恢复用户设置。"""
        from ..services.newbooks import adaptive_interval
        base = int(getattr(self.ctx.settings, 'newbooks_auto_refresh', 0) or 0)
        return adaptive_interval(base, getattr(self, '_newbooks_idle_streak', 0))

    def _note_newbooks_refresh_result(self, page, source: str) -> None:
        """自动刷新没有新书：放慢一档；任何刷新发现新书：恢复用户设置的间隔。"""
        try:
            fresh = int(getattr(page, 'new_count', 0) or 0)
        except (TypeError, ValueError):
            fresh = 0
        before = self._newbooks_effective_interval()
        if fresh > 0:
            self._newbooks_idle_streak = 0
        elif source == 'auto':
            self._newbooks_idle_streak = getattr(self, '_newbooks_idle_streak', 0) + 1
        else:
            return
        after = self._newbooks_effective_interval()
        if after != before:
            log.info('最近收录自动刷新间隔：%d → %d 分钟（%s）', before, after,
                     '发现新书，恢复设置的间隔' if fresh > 0 else '连续无新书，放慢以减少请求')
            self._schedule_newbooks_auto_refresh()

    def _auto_refresh_newbooks(self):
        self._after_newbooks_refresh = None
        self._newbooks_quick_retried = False   # 新的一轮：失败时可以再补刷一次
        if self._closing:
            return
        self._schedule_newbooks_auto_refresh()
        if not getattr(self, '_newbooks_inflight', False):
            log.info('最近收录自动刷新触发：%s（每 %d 分钟，后台进行）', _now_text(),
                     self._newbooks_effective_interval())
            self.refresh_newbooks(force=True, background=True, source='auto')

    def _sync_newbooks_auto_refresh_controls(self):
        """设置恢复默认或从备份恢复后，把页面控件与设置同步。"""
        minutes = int(getattr(self.ctx.settings, 'newbooks_auto_refresh', 0) or 0)
        self.newbooks_auto_var.set(minutes > 0)
        self.newbooks_auto_minutes.set(str(minutes or 10))
        self.newbooks_auto_spin.configure(state='normal' if minutes > 0 else 'disabled')
        self._schedule_newbooks_auto_refresh()

    # —— 行为 ——

    def _on_show_newbooks(self) -> None:
        self._refresh_book_download_markers()
        minutes = int(getattr(self.ctx.settings, 'newbooks_auto_refresh', 0) or 0)
        stale = minutes > 0 and (time.monotonic() - getattr(self, '_newbooks_last_refresh', 0.0)) >= minutes * 60
        if not self._newbooks_loaded:
            self.refresh_newbooks(force=False, source='page')
        elif stale and not getattr(self, '_newbooks_inflight', False):
            self.refresh_newbooks(force=True, source='auto')

    def newbooks_applied_query(self) -> dict:
        """最近收录页“已应用”的查询条件（与页面最近一次取书相同），首页“最近收录”用它保持一致。

        取自保存的 newbooks_filter（每次刷新都会写入），不读输入框里尚未应用的修改。
        """
        saved = dict(getattr(self.ctx.settings, 'newbooks_filter', None) or {})
        today = date.today().year
        try:
            start, end = int(saved.get('start', today - 1)), int(saved.get('end', today))
            if not 1 <= start <= end <= 9999:
                raise ValueError()
        except (TypeError, ValueError):
            start, end = today - 1, today
        label = str(saved.get('language') or '简繁中文')
        query = dict(language_filter=_LANGUAGE_LABEL_TO_CODE.get(label, config.LANGUAGE_ALL),
                     year_from=start, year_to=end, limit=self.page_size('newbooks'))
        if label == '组合语言' and saved.get('languages'):
            query['languages'] = list(saved['languages'])
        query['_label'] = '出版年 %d–%d · %s' % (start, end, label if label != '组合语言' else '组合语言')
        return query

    def _quick_language(self, code: str) -> None:
        self.newbooks_language_var.set(config.LANGUAGE_LABELS[code])
        self.refresh_newbooks(force=False, source='filter')

    def refresh_newbooks(self, *, force: bool, page: int = 1, offline=False, background: bool = False,
                         source: str = 'manual') -> None:
        language = _LANGUAGE_LABEL_TO_CODE.get(self.newbooks_language_var.get(), config.LANGUAGE_ALL)
        source_label = config.REFRESH_SOURCE_LABELS.get(source, source or '手动')
        try:
            start, end = int(self.newbooks_year_from.get()), int(self.newbooks_year_to.get())
            if not 1 <= start <= end <= 9999:
                raise ValueError()
        except ValueError:
            log.warning('最近收录刷新（%s）%s：已跳过，出版年份筛选无效', source_label, _now_text())
            if background:
                return
            messagebox.showinfo("新书年份", "请输入有效的出版年份范围，起始年份不能大于结束年份", parent=self.root)
            return
        languages = self._newbooks_languages if self.newbooks_language_var.get() == '组合语言' else None
        current_filter = (start, end, language, tuple(languages or []))
        if current_filter != self._newbooks_applied_filter:
            page = 1
        self._newbooks_applied_filter = current_filter
        self.ctx.settings.newbooks_filter = {"start": start, "end": end, "language": self.newbooks_language_var.get(), 'languages': list(languages or [])}
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存新书筛选失败：%s", exc)
        self._newbooks_request_id += 1
        request_id = self._newbooks_request_id
        self.newbooks_status_var.set("正在读取当天缓存的今日新书…" if offline else "正在获取今日新书…")
        self.newbooks_prev.configure(state="disabled")
        self.newbooks_next.configure(state="disabled")
        self._newbooks_inflight = True
        if source == 'manual' and not offline:
            log.info('最近收录手动刷新开始：%s（第 %d 页，%d–%d 年 · %s）', _now_text(), page, start, end,
                     self.newbooks_language_var.get())

        def work():
            kwargs = dict(force=force, language_filter=language, page=page, year_from=start, year_to=end,
                          source=source, limit=self.page_size('newbooks'))
            if languages is not None:
                kwargs['languages'] = languages
            if offline:
                kwargs['offline'] = True
            return self.ctx.newbooks.fetch_today(**kwargs)

        def done(page: SearchPage):
            if request_id != self._newbooks_request_id:
                return
            self._newbooks_quick_retried = False
            self._newbooks_inflight = False
            self._newbooks_last_refresh = time.monotonic()
            self._newbooks_loaded = True
            self._show_newbooks(page)
            if page.page == 1 and not offline and hasattr(self, '_render_home_newbooks'):
                # 首页“最近收录”直接用这次结果：两处书目、顺序完全一致
                self._render_home_newbooks(page)
            if not offline and source in ('manual', 'auto'):
                self._notify_newbooks_found(page)
                self._note_newbooks_refresh_result(page, source)
            if not offline:
                # 收录规则：只处理本次刷新确认新出现的书（page.new_ids）；出错不影响收录显示
                try:
                    self.apply_newbook_rules(page)
                except Exception as exc:  # noqa: BLE001
                    log.warning("执行收录规则失败：%s", exc)
            if offline:
                log.info('最近收录刷新（离线）%s：读取当天缓存，取到 %d 本', _now_text(), len(page.books))

        def failed(exc):
            if request_id != self._newbooks_request_id:
                return
            self._newbooks_inflight = False
            self._newbooks_loaded = False
            self.newbooks_status_var.set("获取今日新书失败：%s" % exc)
            self.newbooks_prev.configure(state='normal' if self._newbooks_page > 1 else 'disabled')
            total = self._newbooks_raw_page.total_pages if self._newbooks_raw_page else 0
            self.newbooks_next.configure(state='normal' if total > self._newbooks_page else 'disabled')
            log.warning("最近收录刷新（%s）%s：失败，%s", source_label, _now_text(), exc)
            if source == 'auto':
                self._schedule_newbooks_quick_retry(exc)

        self.run_async(work, on_done=done, on_error=failed, name="今日新书", silent_error=background or not force)

    def _show_newbooks(self, page: SearchPage) -> None:
        from .newbooks_tools import apply_local
        self._newbooks_raw_page = page
        apply_local(self)

    def _render_newbooks(self, page: SearchPage) -> None:
        self._newbooks_page = page.page
        self.newbooks_table.clear()
        self._newbooks_books.clear()
        cover_pairs = []
        for index, book in enumerate(page.books):
            iid = book_iid("n", book)
            self._newbooks_books[iid] = book
            values = dict(zip((c[0] for c in BOOK_COLUMNS), book_row(book)))
            values["first_seen"] = _first_seen_text(self.ctx.newbooks.arrival(book.id))
            row = [values[key] for key, title, width in NEW_BOOK_COLUMNS]
            tags = (("odd",) if index % 2 else ())
            self.newbooks_table.add(row, iid=iid, tags=tags, text="新")
            cover_pairs.append((book.cover, iid))
        hint = "（当天缓存）" if page.from_cache else ""
        if not page.books:
            self.newbooks_status_var.set("此年份/语言范围暂无新书%s" % hint)
        else:
            self.newbooks_status_var.set("找到 %d 本，共 %s 条 / %s 页，当前第 %d 页%s" %
                                         (len(page.books), page.total_items or "?", page.total_pages or "?", page.page, hint))
        self.newbooks_pager.set_page(page.page, page.total_pages)
        # 翻页、跳页、换年份 / 语言、改每页条数：回到顶部；同一页刷新或评分到达后重新筛选：保持位置
        self.newbooks_table.show_view(("newbooks", page.page, self._newbooks_applied_filter,
                                       self.page_size("newbooks")))
        self.load_covers(cover_pairs)
        self.backfill_years_from(list(getattr(self._newbooks_raw_page, "books", []) or []))
        self._refresh_book_download_markers()

    def _selected_newbooks(self) -> List[Book]:
        return [self._newbooks_books[iid] for iid in self.newbooks_table.selected() if iid in self._newbooks_books]

    def newbooks_cover_grid(self):
        """把当前页收录做成封面墙（复用本地封面缓存，不额外联网）。"""
        books = [(iid, self._newbooks_books.get(iid)) for iid in self.newbooks_table.tree.get_children()]
        self.show_cover_grid('newbooks_table', books, '最近收录')

    def _newbooks_add(self, start: bool, *, jump=None) -> None:
        """把勾选收录入队；jump=False 时开始下载但不切到下载队列窗口。

        入队成功后立即取消勾选：这一批已经进了队列，勾选留着只会让下一次点击再入队一遍。
        整批被取消或全部跳过时保留勾选，便于调整后重试。
        """
        books = self._selected_newbooks()
        if not books:
            self.toast("请先选择图书", 'warning')
            return
        added = self.add_books_to_queue(books, source="newbooks", planned=not start)
        if not added:
            return
        self.newbooks_checks.clear()
        from .download_controls import should_open_queue
        if start and should_open_queue(self, jump):
            self.show_page("queue")

    def _newbooks_detail(self) -> None:
        books = self._selected_newbooks()
        book = self._newbooks_books.get(self.newbooks_table.tree.focus()) or (books[0] if len(books) == 1 else None)
        if book is None:
            self.toast("请先选择图书", 'warning')
            return
        self.show_book_detail_dialog(book)

    def _newbooks_double_click(self, event) -> None:
        tree = self.newbooks_table.tree
        column = tree.identify_column(event.x)
        if column == '#1':
            return 'break'
        iid = tree.identify_row(event.y)
        book = self._newbooks_books.get(iid)
        if book is not None:
            # “下载状态”列双击 = 查看这本书到底下载了哪些文件；没有记录时仍打开图书详情。
            if column and tree.column(column, 'id') == 'status':
                records = self.ctx.db.downloads_for_book(book.id, book.title, book.author)
                if records:
                    self.show_downloaded_files(book, records=records)
                    return 'break'
            self.show_book_detail_dialog(book)
        return 'break'

    def _newbooks_goto(self, page: int) -> None:
        self.refresh_newbooks(force=False, page=max(1, int(page)), source='page')

    def _newbooks_jump_to(self, page: int) -> None:
        total = self._newbooks_raw_page.total_pages if self._newbooks_raw_page else 0
        if page < 1 or (total and page > total):
            messagebox.showinfo('跳页', '请输入结果范围内的页码', parent=self.root)
            return
        self._newbooks_goto(page)

    def _newbooks_size_changed(self, size) -> None:
        if int(size) == self.page_size('newbooks'):
            return
        self.set_page_size('newbooks', size)
        if self._newbooks_loaded:
            self.refresh_newbooks(force=False, page=1, source='filter')

    def jump_newbook_page(self):
        self.newbooks_pager.jump()

    def apply_newbook_preset(self, preset, *, offline=False):
        self.newbooks_year_from.set(str(preset.get('start', date.today().year - 1)))
        self.newbooks_year_to.set(str(preset.get('end', date.today().year)))
        self.newbooks_language_var.set(preset.get('language', '简繁中文'))
        self._newbooks_languages = list(preset.get('languages', []))
        self.show_page('newbooks')
        self.refresh_newbooks(force=False, offline=offline, source='filter')
