# -*- coding: utf-8 -*-
"""统计页：每月下载量、格式与语言分布、常下的作者和出版社（数据来自本机下载历史，不联网）。"""

from __future__ import annotations

import tkinter as tk
from datetime import date
from tkinter import ttk

from .. import config
from ..logs import log
from ..netutil import human_size
from .theme import FONT, PALETTE as P, on_theme_change
from .widgets import DataTable, action_button, card

RANGES = {"近 12 个月": 12, "今年": "year", "全部": 0}


def since_for(choice: str, today: date = None) -> str:
    """统计范围 → 起始日期（YYYY-MM-DD，含）；“全部”返回空串。"""
    today = today or date.today()
    value = RANGES.get(choice, 12)
    if value == "year":
        return "%04d-01-01" % today.year
    if not value:
        return ""
    year, month = today.year, today.month - (int(value) - 1)
    while month <= 0:
        month += 12
        year -= 1
    return "%04d-%02d-01" % (year, month)


def fill_months(months, since: str, today: date = None):
    """把没有下载的月份补成 0，柱状图才连续；since 为空时从第一条记录所在月起。"""
    today = today or date.today()
    found = {month: (count, size) for month, count, size in months}
    start = since[:7] if since else (months[0][0] if months else today.strftime("%Y-%m"))
    year, month = int(start[:4]), int(start[5:7])
    result = []
    while (year, month) <= (today.year, today.month):
        key = "%04d-%02d" % (year, month)
        count, size = found.get(key, (0, 0))
        result.append((key, count, size))
        month += 1
        if month > 12:
            month, year = 1, year + 1
    return result[-36:]   # 最多画 36 个月


def language_name(code: str) -> str:
    return config.LANGUAGE_LABELS.get(code, code or "未分类")


class StatsMixin:
    def _build_stats_page(self, parent):
        header = ttk.Frame(parent)
        header.pack(fill="x", pady=(0, 8))
        ttk.Label(header, text="下载统计", style="Heading.TLabel").pack(side="left")
        self.stats_range = tk.StringVar(master=self.root, value="近 12 个月")
        combo = ttk.Combobox(header, textvariable=self.stats_range, values=list(RANGES), width=10, state="readonly")
        combo.pack(side="left", padx=(14, 6))
        combo.bind("<<ComboboxSelected>>", lambda event: self.refresh_stats())
        action_button(header, text="刷新", icon="refresh", command=self.refresh_stats).pack(side="left")
        ttk.Label(header, text="数据来自本机下载历史", style="Muted.TLabel").pack(side="right")

        cards = ttk.Frame(parent)
        cards.pack(fill="x", pady=(0, 10))
        self.stats_cards = {}
        for index, (key, title, icon) in enumerate((("total", "期间下载", "download"), ("bytes", "合计大小", "file"),
                                                    ("average", "平均每月", "history"), ("peak", "最多的一月", "up"))):
            frame, value = card(cards, title, icon=icon)
            frame.grid(row=0, column=index * 2, sticky="nsew")
            cards.columnconfigure(index * 2, weight=1, uniform="stats")
            if index:
                cards.columnconfigure(index * 2 - 1, minsize=10)
            self.stats_cards[key] = (value, frame.caption)

        ttk.Label(parent, text="每月下载量", style="SectionTitle.TLabel").pack(anchor="w")
        self.stats_month_canvas = tk.Canvas(parent, height=150, highlightthickness=0, bd=0)
        self.stats_month_canvas._zlib_keep_colors = True
        self.stats_month_canvas.pack(fill="x", pady=(4, 10))

        lower = ttk.Frame(parent)
        lower.pack(fill="both", expand=True)
        for column in range(2):
            lower.columnconfigure(column, weight=1, uniform="stats_lower")
        lower.rowconfigure(1, weight=1)
        ttk.Label(lower, text="格式与语言", style="SectionTitle.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(lower, text="常下的作者 / 出版社（双击搜索）", style="SectionTitle.TLabel").grid(row=0, column=1, sticky="w", padx=(10, 0))
        self.stats_share_canvas = tk.Canvas(lower, height=160, highlightthickness=0, bd=0)
        self.stats_share_canvas._zlib_keep_colors = True
        self.stats_share_canvas.grid(row=1, column=0, sticky="nsew", pady=(4, 0))
        tables = ttk.Notebook(lower)
        tables.grid(row=1, column=1, sticky="nsew", padx=(10, 0), pady=(4, 0))
        self.stats_tables = {}
        for key, label in (("authors", "作者"), ("publishers", "出版社")):
            frame = ttk.Frame(tables)
            tables.add(frame, text=label)
            table = DataTable(frame, columns=[("name", label, 220), ("count", "本数", 60)], height=6, show_tree=False)
            table.frame.pack(fill="both", expand=True)
            table.set_empty_state("期间内还没有下载记录。")
            table.tree.bind("<Double-1>", lambda event, t=table: self._stats_search(t))
            self.stats_tables[key] = table
        self.stats_month_canvas.bind("<Configure>", lambda event: self._draw_stats(), add="+")
        self.stats_share_canvas.bind("<Configure>", lambda event: self._draw_stats(), add="+")
        self._stats_report = None
        self._stats_request = 0
        on_theme_change(self._draw_stats)

    def _on_show_stats(self):
        self.refresh_stats()

    def refresh_stats(self):
        since = since_for(self.stats_range.get())
        self._stats_request += 1
        request = self._stats_request

        def work():
            return self.ctx.db.download_report(since=since)

        def done(report):
            if request != self._stats_request:
                return
            report["months"] = fill_months(report["months"], since)
            self._stats_report = report
            self._fill_stats(report)

        def failed(exc):
            log.warning("读取下载统计失败：%s", exc)
        self.run_async(work, on_done=done, on_error=failed, name="下载统计", silent_error=True)

    def _fill_stats(self, report):
        months = report["months"]
        counts = [count for _, count, _ in months]
        active = [count for count in counts if count]
        peak = max(months, key=lambda item: item[1]) if months and active else None
        values = {
            "total": ("%d 本" % report["total"], "%d 个月有下载" % len(active)),
            "bytes": (human_size(report["bytes"]) or "0 B", "平均每本 %s" % (human_size(report["bytes"] // report["total"]) if report["total"] else "-")),
            "average": ("%.1f 本" % (report["total"] / float(len(months) or 1)), "按 %d 个月计" % len(months)),
            "peak": ("%d 本" % peak[1] if peak else "-", peak[0] if peak else "期间没有下载"),
        }
        for key, (value, caption) in values.items():
            label, caption_label = self.stats_cards[key]
            label.configure(text=value)
            caption_label.configure(text=caption)
        for key, table in self.stats_tables.items():
            table.clear()
            for index, (name, count) in enumerate(report[key]):
                table.add((name, count), iid="%s-%d" % (key, index), tags=("odd",) if index % 2 else ())
        self._draw_stats()

    def _draw_stats(self):
        report = getattr(self, "_stats_report", None)
        canvas = getattr(self, "stats_month_canvas", None)
        if report is None or canvas is None:
            return
        try:
            self._draw_months(canvas, report["months"])
            self._draw_shares(self.stats_share_canvas, report)
        except tk.TclError:
            pass

    def _draw_months(self, canvas, months):
        canvas.delete("all")
        canvas.configure(background=P["surface"])
        width, height = max(200, canvas.winfo_width()), max(100, canvas.winfo_height())
        small = (FONT, max(7, int(getattr(self.ctx.settings, "font_size", 10)) - 2))
        if not months:
            canvas.create_text(width / 2, height / 2, text="期间内没有下载记录", fill=P["muted"], font=small)
            return
        top, bottom, left, right = 18, 22, 10, 10
        peak = max(1, max(count for _, count, _ in months))
        slot = (width - left - right) / float(len(months))
        bar = max(4, min(36, slot * 0.6))
        label_every = max(1, int(round(len(months) / 12.0)))
        for index, (month, count, _size) in enumerate(months):
            x = left + slot * index + slot / 2
            h = (height - top - bottom) * count / peak
            if count:
                canvas.create_rectangle(x - bar / 2, height - bottom - h, x + bar / 2, height - bottom,
                                        fill=P["accent"], outline="")
                canvas.create_text(x, height - bottom - h - 8, text=str(count), fill=P["text"], font=small)
            if index % label_every == 0 or index == len(months) - 1:
                canvas.create_text(x, height - bottom + 11, text=month[2:].replace("-", "/"), fill=P["muted"], font=small)
        canvas.create_line(left, height - bottom, width - right, height - bottom, fill=P["border"])

    def _draw_shares(self, canvas, report):
        """两组横向比例条：格式、语言（各取前 5，其余并为“其他”）。"""
        canvas.delete("all")
        canvas.configure(background=P["surface"])
        width = max(200, canvas.winfo_width())
        small = (FONT, max(7, int(getattr(self.ctx.settings, "font_size", 10)) - 2))
        colors = [P["accent"], P["ochre"], P.get("success", P["accent"]), P.get("warning", P["ochre"]), P["muted"], P["faint"]]
        y = 12
        for title, items in (("格式", report["formats"]), ("语言", [(language_name(c), n) for c, n in report["languages"]])):
            total = sum(count for _, count in items)
            canvas.create_text(10, y, text=title, anchor="w", fill=P["muted"], font=small)
            y += 16
            if not total:
                canvas.create_text(10, y + 6, text="暂无", anchor="w", fill=P["faint"], font=small)
                y += 40
                continue
            shown = items[:5]
            rest = total - sum(count for _, count in shown)
            if rest > 0:
                shown = shown + [("其他", rest)]
            x = 10
            span = width - 20
            for index, (name, count) in enumerate(shown):
                w = span * count / float(total)
                canvas.create_rectangle(x, y, x + w, y + 14, fill=colors[index % len(colors)], outline=P["surface"])
                x += w
            y += 22
            legend_x = 10
            for index, (name, count) in enumerate(shown):
                text = "%s %d%%" % (name, round(count * 100.0 / total))
                canvas.create_rectangle(legend_x, y - 4, legend_x + 8, y + 4, fill=colors[index % len(colors)], outline="")
                item = canvas.create_text(legend_x + 12, y, text=text, anchor="w", fill=P["text"], font=small)
                box = canvas.bbox(item)
                legend_x = (box[2] if box else legend_x + 60) + 12
                if legend_x > width - 60:
                    legend_x, y = 10, y + 16
            y += 22

    def _stats_search(self, table):
        rows = table.selected() or ([table.tree.focus()] if table.tree.focus() else [])
        if not rows:
            return
        name = table.tree.set(rows[0], "name")
        if name:
            self.show_page("search")
            self.search_var.set(name)
            self.do_search(1)
