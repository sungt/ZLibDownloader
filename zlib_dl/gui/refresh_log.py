# -*- coding: utf-8 -*-
"""“刷新记录”弹窗：每次“最近收录”刷新的时间、来源、书目，以及当日与累计统计。

只读取本机数据库；记录由 NewBookService 在每次联网刷新后写入（离线和当天缓存不重复记录）。
"""

from __future__ import annotations

import tkinter as tk
from datetime import datetime, timedelta
from tkinter import filedialog, messagebox, ttk
from typing import Any, Dict, List, Optional

from .. import config
from ..data_tools import export_rows
from ..db import REFRESH_BOOKS_KEEP_DAYS, REFRESH_SUMMARY_KEEP_DAYS
from ..logs import log
from ..models import Book, normalize_year
from ..netutil import human_size
from ..services.douban import text_for
from .widgets import action_button, DataTable

REFRESH_COLUMNS = [
    ("time", "刷新时间", 132),
    ("source", "来源", 56),
    ("filter", "筛选条件", 240),
    ("page", "页码", 62),
    ("book_count", "本次本数", 72),
    ("new_count", "新出现", 62),
    ("today_index", "当日第", 60),
    ("scope", "范围条数", 72),
]

REFRESH_BOOK_COLUMNS = [
    ("is_new", "新", 34),
    ("title", "书名", 250),
    ("author", "作者", 120),
    ("douban_rating", "豆瓣评分", 72),
    ("publisher", "出版社", 120),
    ("year", "年份", 50),
    ("language", "语言", 100),
    ("extension", "格式", 50),
    ("size", "大小", 72),
    ("book_id", "Book ID", 84),
]

_API_TO_CODE = {api: code for code, api in config.LANGUAGE_API_NAMES.items()}


def source_label(source: str) -> str:
    return config.REFRESH_SOURCE_LABELS.get(str(source or ""), str(source or "") or "手动")


def _stamp_text(stamp: float, *, now: Optional[datetime] = None) -> str:
    """今天/昨天用相对日期，同年只显示月日时分，跨年显示完整日期。"""
    if not stamp:
        return ""
    moment = datetime.fromtimestamp(float(stamp))
    now = now or datetime.now()
    if moment.date() == now.date():
        return "今天 " + moment.strftime("%H:%M:%S")
    if moment.date() == now.date() - timedelta(days=1):
        return "昨天 " + moment.strftime("%H:%M")
    if moment.year == now.year:
        return moment.strftime("%m-%d %H:%M")
    return moment.strftime("%Y-%m-%d %H:%M")


def language_text(raw: str) -> str:
    """把网站语言（chinese / traditional chinese …）显示成中文；无法识别时保留原文。"""
    text = (raw or "").strip()
    if not text:
        return "未提供"
    for code, api in config.LANGUAGE_API_NAMES.items():
        if text.lower() == api:
            return config.LANGUAGE_LABELS[code]
    return text


def filter_text(event: Dict[str, Any]) -> str:
    """把刷新时使用的年份、语言条件组合成一行说明。"""
    start, end = int(event.get("year_from") or 0), int(event.get("year_to") or 0)
    years = "%d–%d 年" % (start, end) if start or end else "全部年份"
    wanted = str(event.get("wanted") or "")
    if wanted and wanted != config.LANGUAGE_ALL:
        language = config.LANGUAGE_LABELS.get(wanted, wanted)
    else:
        codes = [config.LANGUAGE_LABELS.get(_API_TO_CODE.get(name, name), name)
                 for name in str(event.get("languages") or "").split("|") if name]
        language = " + ".join(dict.fromkeys(codes)) if codes else "全部语言"
    return "%s · %s" % (years, language)


def _book_row(record: Dict[str, Any]) -> List[Any]:
    return ["新" if record.get("is_new") else "", record.get("title") or "", record.get("author") or "",
            text_for(record.get("title"), record.get("author")),
            record.get("publisher") or "", normalize_year(record.get("year")), language_text(record.get("language")),
            str(record.get("extension") or "").upper(), human_size(int(record.get("filesize") or 0)),
            record.get("book_id") or ""]


def show_refresh_log(host) -> tk.Toplevel:
    """打开“刷新记录”窗口；同一实例只保留一个窗口引用供测试与后续刷新使用。"""
    db = host.ctx.db
    dialog = tk.Toplevel(host.root)
    dialog.title("刷新记录")
    dialog.transient(host.root)
    dialog.minsize(760, 460)
    restore = getattr(host, "_restore_dialog_geometry", None)
    if not restore or not restore(dialog, getattr(host.ctx.settings, "refresh_log_geometry", "")):
        dialog.geometry("1020x640")

    summary_var = tk.StringVar(master=dialog, value="正在读取刷新记录…")
    detail_var = tk.StringVar(master=dialog, value="")
    header = ttk.Frame(dialog, padding=(14, 12, 14, 4))
    header.pack(fill="x")
    ttk.Label(header, textvariable=summary_var, style="Heading.TLabel").pack(anchor="w")
    ttk.Label(header, textvariable=detail_var, style="Muted.TLabel", wraplength=960,
              justify="left").pack(anchor="w", pady=(4, 0))

    # 按钮先占底部，两张表再分剩余空间：高 DPI 或矮窗口下按钮不会被挤出窗口
    controls = ttk.Frame(dialog, padding=12)
    controls.pack(side="bottom", fill="x")
    panes = ttk.PanedWindow(dialog, orient="vertical")
    panes.pack(fill="both", expand=True, padx=14, pady=(2, 6))

    events_frame = ttk.Frame(panes)
    events_label = tk.StringVar(master=dialog, value="每次刷新")
    ttk.Label(events_frame, textvariable=events_label).pack(anchor="w", pady=(4, 2))
    events_table = DataTable(events_frame, columns=REFRESH_COLUMNS, height=6, selectmode="browse", show_tree=False)
    events_table.frame.pack(fill="both", expand=True)
    panes.add(events_frame, weight=1)

    books_frame = ttk.Frame(panes)
    books_label = tk.StringVar(master=dialog, value="本次书目")
    ttk.Label(books_frame, textvariable=books_label).pack(anchor="w", pady=(4, 2))
    books_table = DataTable(books_frame, columns=REFRESH_BOOK_COLUMNS, height=8, selectmode="browse", show_tree=False)
    books_table.frame.pack(fill="both", expand=True)
    panes.add(books_frame, weight=2)

    state: Dict[str, Any] = {"events": [], "records": {}, "books": {}, "selected": ""}
    douban_loader = getattr(host, "douban_loader", None)
    if douban_loader is not None:
        douban_loader.register(books_table, lambda: state["books"])

    def reload(*, keep_selection: bool = True) -> None:
        summary = db.newbook_refresh_summary()
        if summary["today_count"]:
            summary_var.set("今日刷新 %d 次 · 刷到 %d 本（新出现 %d 本）" % (
                summary["today_count"], summary["today_books"], summary["today_new"]))
        else:
            summary_var.set("今天还没有刷新记录")
        if summary["total_refreshes"]:
            detail_var.set("累计刷新 %d 次 · 累计刷到 %d 本（去重，明细保留 %d 天，摘要保留 %d 天）· 最近一次 %s" % (
                summary["total_refreshes"], summary["total_books"], REFRESH_BOOKS_KEEP_DAYS,
                REFRESH_SUMMARY_KEEP_DAYS, _stamp_text(summary["last_refreshed_at"])))
        else:
            detail_var.set("在“最近收录”页点“刷新收录”或等待自动刷新后，这里会记录每次刷新的时间、书目和累计数量。")

        events = db.newbook_refresh_events(limit=1000)
        state["events"] = events
        previous = state.get("selected") if keep_selection else ""
        events_table.clear()
        state["records"].clear()
        for index, event in enumerate(events):
            iid = "rf-%d" % event["id"]
            state["records"][iid] = event
            events_table.add((_stamp_text(event["refreshed_at"]), source_label(event["source"]), filter_text(event),
                              "%d / %s" % (event["page"], event["total_pages"] or "?"), event["book_count"],
                              event["new_count"], "第 %d 次" % event["daily_index"], event["total_items"] or ""),
                             iid=iid, tags=(("odd",) if index % 2 else ()))
        if not events:
            events_table.set_empty_state("还没有刷新记录。\n在“最近收录”页点“刷新收录”后开始记录。")
        events_label.set("每次刷新（显示最近 %d 条，共 %d 条）" % (len(events), summary["total_refreshes"]))
        if previous and previous in state["records"]:
            events_table.tree.selection_set(previous)
            events_table.tree.focus(previous)
        show_books()

    def show_books(event=None) -> None:
        selection = events_table.selected() or [events_table.tree.focus() or ""]
        iid = selection[0] if selection else ""
        record = state["records"].get(iid)
        state["books"].clear()
        books_table.clear()
        if record is None:
            state["selected"] = ""
            books_label.set("本次书目")
            books_table.set_empty_state("选择上方一条刷新记录，查看这次取到的书目。")
            return
        state["selected"] = iid
        rows = db.newbook_refresh_books(record["id"])
        for index, row in enumerate(rows):
            row_iid = "rb-%d-%s" % (record["id"], row["book_id"])
            state["books"][row_iid] = row
            books_table.add(_book_row(row), iid=row_iid, tags=(("odd",) if index % 2 else ()))
        reused = "（与上一次相同内容的刷新共用该书目）" if record.get("books_ref") else ""
        books_label.set("本次书目：%s · 共 %d 本%s" % (_stamp_text(record["refreshed_at"]), len(rows), reused))
        if douban_loader is not None:
            douban_loader.schedule()
        if not rows:
            if record.get("books_ref"):
                books_table.set_empty_state("这次刷新的书目明细已过保留期（保留 %d 天），摘要仍然保留。"
                                            % REFRESH_BOOKS_KEEP_DAYS)
            else:
                books_table.set_empty_state("这次刷新没有取到书目，可能该筛选范围内没有结果。")

    def book_from_row(row: Dict[str, Any]) -> Book:
        return Book(id=row.get("book_id") or "", hash=row.get("book_hash") or "",
                    title=row.get("title") or "", author=row.get("author") or "",
                    publisher=row.get("publisher") or "", year=normalize_year(row.get("year")),
                    language=row.get("language") or "", extension=row.get("extension") or "",
                    filesize=int(row.get("filesize") or 0))

    def selected_row() -> Optional[Dict[str, Any]]:
        return state["books"].get((books_table.selected() or [""])[0])

    def open_detail() -> None:
        row = selected_row()
        if row is None:
            host.toast("请先选择一本书", "info")
            return
        host.show_book_detail_dialog(book_from_row(row))

    def copy_title(row: Optional[Dict[str, Any]] = None) -> None:
        """复制书名：工具栏按钮取当前选中行，右键菜单取被点中的行。"""
        row = selected_row() if row is None else row
        if row is None:
            host.toast("请先选择一本书", "info")
            return
        title = row.get("title") or ""
        if not title:
            host.toast("这本书没有书名", "info")
            return
        host._copy_book_titles([book_from_row(row)])
        host.toast("已复制书名", "success")

    def export() -> None:
        if not state["events"]:
            host.toast("还没有可导出的刷新记录", "info")
            return
        path = filedialog.asksaveasfilename(parent=dialog, title="导出刷新记录", defaultextension=".json",
                                            initialfile="ZLibrary刷新记录.json", filetypes=[("JSON 记录", "*.json")])
        if not path:
            return
        rows = []
        for event in state["events"]:
            item = dict(event)
            item.pop("content_key", None)
            item["time_text"] = _stamp_text(event["refreshed_at"])
            item["source_text"] = source_label(event["source"])
            item["filter_text"] = filter_text(event)
            item["books"] = db.newbook_refresh_books(event["id"])
            rows.append(item)
        export_rows(path, rows)
        log.info("已导出 %d 条刷新记录", len(rows))
        host.toast("已导出 %d 条刷新记录" % len(rows), "success")

    def clear() -> None:
        if not messagebox.askyesno("清空刷新记录", "将删除保留的刷新摘要、本次书目明细和累计数量。\n"
                                   "“首次发现”时间属于另一项记录，不受影响。是否继续？", parent=dialog):
            return
        removed = db.clear_newbook_refreshes()
        state["selected"] = ""
        log.info("已清空刷新记录（%d 条摘要）", removed)
        reload(keep_selection=False)
        host.toast("已清空刷新记录", "success")

    books_menu = tk.Menu(books_table.tree, tearoff=False)

    def show_books_menu(event) -> Optional[str]:
        iid = books_table.tree.identify_row(event.y)
        row = state["books"].get(iid)
        if row is None:
            return None
        if iid not in books_table.tree.selection():
            books_table.tree.selection_set(iid)
        books_table.tree.focus(iid)
        book = book_from_row(row)
        related = db.downloads_for_book(book.id, book.title, book.author)
        books_menu.delete(0, "end")
        books_menu.add_command(label="按书名搜索", command=lambda: host.search_by_book_title(book),
                               state="normal" if book.title.strip() else "disabled")
        books_menu.add_command(label="查看已下载的文件（%d 个）…" % len(related),
                               command=lambda: host.show_downloaded_files(book, records=related),
                               state="normal" if related else "disabled")
        books_menu.add_separator()
        books_menu.add_command(label="复制书名", command=lambda: copy_title(row))
        try:
            books_menu.tk_popup(event.x_root, event.y_root)
        finally:
            books_menu.grab_release()
        return "break"

    events_table.tree.bind("<<TreeviewSelect>>", show_books, add="+")
    books_table.tree.bind("<Double-1>", lambda event: open_detail())
    books_table.tree.bind("<Button-3>", show_books_menu)
    action_button(controls, text="刷新列表", icon="refresh", command=reload).pack(side="left", padx=3)
    action_button(controls, text="打开详情", icon="book", command=open_detail).pack(side="left", padx=3)
    action_button(controls, text="导出记录", icon="save", command=export).pack(side="left", padx=3)
    action_button(controls, text="清空记录", icon="trash", command=clear).pack(side="left", padx=(12, 3))
    action_button(controls, text="复制书名", icon="copy", command=copy_title).pack(side="left", padx=3)
    action_button(controls, text="关闭", command=dialog.destroy).pack(side="right")

    # 记忆窗口尺寸与位置：拖动/缩放时记录，关闭（含随主程序退出）时写回设置
    geometry_state = {"value": ""}

    def remember_geometry(event):
        if event.widget is dialog:
            geometry_state["value"] = dialog.geometry()

    def save_geometry(*_args):
        value = geometry_state["value"]
        if value and value != getattr(host.ctx.settings, "refresh_log_geometry", ""):
            host.ctx.settings.refresh_log_geometry = value
            try:
                host.ctx.config_manager.save(host.ctx.settings)
            except OSError as exc:
                log.warning("保存刷新记录窗口尺寸失败：%s", exc)

    dialog.bind("<Configure>", remember_geometry, add="+")
    dialog.protocol("WM_DELETE_WINDOW", lambda: (save_geometry(), dialog.destroy()))
    dialog.bind("<Destroy>", lambda event: save_geometry() if event.widget is dialog else None, add="+")

    host._refresh_log_dialog = {"dialog": dialog, "events": events_table, "books": books_table,
                                "summary": summary_var, "detail": detail_var, "state": state,
                                "reload": reload, "show_books": show_books, "export": export, "clear": clear,
                                "copy_title": copy_title, "books_menu": books_menu}
    reload()
    return dialog
