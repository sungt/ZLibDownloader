# -*- coding: utf-8 -*-
"""同一本书的多个版本并排对比：格式、大小、出版社、年份、语言、豆瓣分、是否已下载、底本质量。

两个入口：
- 搜索页“合并版本”行的右键“选择其他版本…”：选定后这一行改为下载所选版本；
- 任意书目右键“对比同书版本…”：按书名搜一次，把书名一致的结果列出来比较，可直接下载或加入待开始。
"""

from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable, List, Optional

from ..models import Book, normalize_year
from ..netutil import human_size
from ..services.douban import text_for
from .widgets import DataTable, action_button, book_download_status, language_label

COLUMNS = [("mark", "推荐", 48), ("extension", "格式", 64), ("size", "大小", 84), ("publisher", "出版社", 180),
           ("year", "年份", 56), ("language", "语言", 90), ("douban", "豆瓣", 56), ("status", "本地", 84),
           ("quality", "底本", 150), ("book_id", "Book ID", 96)]


def _quality_for(host, book: Book) -> str:
    """已下载的版本：取书库里的底本质量摘要。"""
    from ..epub_quality import summary
    try:
        record = host.ctx.db.find_download(str(book.id), str(book.hash), str(book.extension or "").lower())
    except Exception:  # noqa: BLE001 - 读不到就留空
        record = None
    return summary((record or {}).get("quality") or "") if record else ""


def version_rows(host, books: List[Book]):
    """每个版本一行的显示值（第一行是程序按格式偏好推荐的版本）。"""
    rows = []
    for index, book in enumerate(books):
        status = book_download_status(book, host.ctx.db, host.ctx.downloads.queue).lstrip("✓!→ ").strip()
        rows.append(("★" if index == 0 else "", book.display_extension,
                     book.filesize_string or human_size(book.filesize), book.publisher or "",
                     normalize_year(book.year), language_label(book), text_for(book.title, book.author),
                     status, _quality_for(host, book), book.id))
    return rows


def show_version_compare(host, title: str, books: List[Book], *,
                         on_choose: Optional[Callable[[Book], None]] = None, choose_text: str = "使用所选版本"):
    """打开对比窗口；返回 Toplevel。books 已按偏好排好序（第一本为推荐版本）。"""
    dialog = tk.Toplevel(host.root)
    dialog.title("选择版本" if on_choose else "对比同书版本")
    dialog.transient(host.root)
    scale = float(getattr(host, "_ui_scale", 1.0) or 1.0)
    dialog.geometry("%dx%d" % (round(980 * scale), round(420 * scale)))
    dialog.minsize(round(720 * scale), round(300 * scale))
    ttk.Label(dialog, text="「%s」共 %d 个版本。★ 为按格式偏好推荐的版本；豆瓣分是作品级评分，各版本相同时仅供参考。"
              % (title, len(books)), padding=(16, 14, 16, 8), wraplength=round(940 * scale), justify="left").pack(anchor="w")
    table = DataTable(dialog, columns=COLUMNS, height=9, show_tree=False)
    table.frame.pack(fill="both", expand=True, padx=16)
    mapping = {}
    for index, (book, values) in enumerate(zip(books, version_rows(host, books))):
        row_id = "v-%d" % index
        mapping[row_id] = book
        tags = (("odd",) if index % 2 else ()) + (("downloaded",) if values[7].startswith("已下载") or values[7].startswith("本地") else ())
        table.add(values, iid=row_id, tags=tags)
    if mapping:
        table.tree.selection_set("v-0")
        table.tree.focus("v-0")
    status = tk.StringVar(master=dialog, value="")
    ttk.Label(dialog, textvariable=status, style="Muted.TLabel", padding=(16, 4, 16, 0)).pack(anchor="w")

    def chosen() -> Optional[Book]:
        rows = table.selected()
        return mapping.get(rows[0]) if rows else None

    def choose(event=None):
        book = chosen()
        if book is not None and on_choose is not None:
            on_choose(book)
        dialog.destroy()

    def enqueue(planned: bool):
        book = chosen()
        if book is None:
            status.set("请先选择一个版本")
            return
        added = host.add_books_to_queue([book], source="manual", planned=planned)
        status.set(("已加入待开始队列" if planned else "已开始下载") if added else "这个版本已在队列或已下载")

    controls = ttk.Frame(dialog, padding=16)
    controls.pack(fill="x")
    action_button(controls, text="关闭", command=dialog.destroy).pack(side="right")
    if on_choose is not None:
        action_button(controls, text=choose_text, icon="check", role="primary", command=choose).pack(side="right", padx=8)
        table.tree.bind("<Double-1>", choose)
    else:
        action_button(controls, text="加入待开始", icon="queue", command=lambda: enqueue(True)).pack(side="right", padx=8)
        action_button(controls, text="下载所选版本", icon="download", role="primary",
                      command=lambda: enqueue(False)).pack(side="right")
    action_button(controls, text="详情", icon="book",
                  command=lambda: chosen() and host.show_book_detail_dialog(chosen())).pack(side="left")
    dialog.bind("<Escape>", lambda event: dialog.destroy())
    dialog._zlib_table = table
    dialog._zlib_mapping = mapping
    dialog._zlib_enqueue = enqueue
    return dialog


def same_title_versions(book: Book, found: List[Book], preference: List[str]) -> List[Book]:
    """从搜索结果里挑出书名一致的版本（繁简、标点不同也算），去重后按格式偏好排序；原书总在其中。"""
    from ..title_match import title_score
    same, seen = [], set()
    for item in [book] + list(found):
        key = (str(item.id), str(item.hash))
        if key in seen or (item is not book and title_score(book.title, item.title) < 0.95):
            continue
        seen.add(key)
        same.append(item)
    order = [str(ext).lower() for ext in preference]

    def rank(item):
        ext = str(item.extension or "").lower()
        return order.index(ext) if ext in order else len(order)
    return sorted(same, key=rank)   # 稳定排序：同格式保持网站顺序


def compare_versions_of(host, book: Book):
    """右键“对比同书版本…”：按书名搜一次，留下书名一致的结果，按格式偏好排序后对比。"""
    query = (book.title or "").strip()
    if not query:
        host.toast("这本书没有书名，无法查找其他版本", "warning")
        return

    def work():
        found = list(host.ctx.search.search(query, page=1).books)
        return same_title_versions(book, found, ["EPUB"] + list(host.ctx.settings.format_preference or []))

    def done(books):
        if len(books) <= 1:
            host.toast("没有找到「%s」的其他版本" % query, "info")
        host._version_compare = show_version_compare(host, query, books)

    host.toast("正在查找「%s」的其他版本…" % query, "info")
    host.run_async(work, on_done=done, name="对比同书版本")
