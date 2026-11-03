# -*- coding: utf-8 -*-
"""Tkinter 通用控件：数据表格、对话框、主题。

规则：本模块（以及 gui/ 下所有文件）不做任何网络请求，只与 AppContext 交互；
后台线程只往事件队列投递消息，由主线程处理。
"""

from __future__ import annotations

import os
import time
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, ttk
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from ..models import Book, DownloadTask, TaskStatus, normalize_year
from ..netutil import human_size, human_speed
from ..services.douban import text_for
from .icons import button_icon
from .theme import (FONT, PALETTE as P, apply_palette, install_elements, install_toplevel_hook,
                    refresh_widgets, resolve_mode, on_theme_change)

# —— 拆分后的子模块（v1.28 D3）：旧代码与测试仍可 `from .widgets import …` ——
from .styles import (  # noqa: F401
    BUTTON_STYLES,
    button_color,
    BUTTON_SPECS,
    set_button_role,
    action_button,
    setup_theme,
    _configure_styles,
    refresh_buttons,
    CURRENT_TAG,
    CURRENT_FONT,
    current_row_font,
)
from .cover_images import (  # noqa: F401
    TITLE_COVER_COLORS,
    _COVER_SKIP,
    _COVER_FONT,
    SHORT_SORT_TITLES,
    sort_heading,
    cover_initial,
    cover_color,
    _cover_font,
    title_cover,
    cover_placeholder,
    _remember_title_cover,
    TITLE_COVER_LIMIT,
)
from .ui_parts import (  # noqa: F401
    Toast,
    card,
    recolor_card_icons,
    friendly_time,
    placeholder,
    ask_string,
    show_text_dialog,
    show_busy,
    ScrollablePanel,
)
from .data_table import (  # noqa: F401
    _Tree,
    DataTable,
    STATUS_PREFIXES,
)
from .task_rows import (  # noqa: F401
    format_completed_at,
    failure_label,
    quota_recovery_text,
    task_status_text,
    format_task_row,
    _progress_color,
    task_progress_ratio,
    progress_image,
    progress_column_width,
    task_progress_text,
    apply_task_row,
    task_tags,
    format_quota,
)


# 年份筛选：列表统一三选一，兼容“只看无年份”和“排除无年份”两种需求
YEAR_FILTER_LABELS = ("全部", "只看无年份", "只看有年份")
_YEAR_FILTER_STATES = {"只看无年份": "none", "只看有年份": "has"}


def year_filter_state(label: str) -> str:
    """把年份筛选文字转成数据层参数：""（全部）/ "none"（无年份）/ "has"（有年份）。"""
    return _YEAR_FILTER_STATES.get(label, "")


# —— 输入框右键菜单已拆到 input_menu.py（评审 §5.1）——
# 旧调用方（本模块与其它界面代码）继续从这里导入，行为不变。
from .input_menu import (INPUT_WIDGET_CLASSES, build_input_menu, input_copy, input_cut,
                         input_paste, input_select_all, install_input_context_menu)


def language_label(book: Book) -> str:
    from ..config import LANGUAGE_LABELS

    if not book.language:
        return "未提供"
    code = book.language_classified or ""
    if code in LANGUAGE_LABELS:
        return LANGUAGE_LABELS[code]
    return book.language or ""


def find_book_download_record(book: Book, db):
    if db is None:
        return None
    return (db.find_download(book.id, book.hash, book.extension.strip().lstrip("."), exact=True)
            or db.find_download(book.id, book.hash, exact=True)
            or db.find_download(book.id, book.hash)
            or db.find_related_download(book.title, book.author))


def book_download_status(book: Book, db=None, queue=None) -> str:
    status = ""
    if queue is not None and queue.find_active_book(book) is not None:
        return "已在队列"
    if queue is not None:
        key = queue._book_key(book.id, book.hash, book.extension)
        for task in queue.all():
            if task.status == TaskStatus.RECORD_PENDING.value and key == queue._book_key(task.book_id, task.book_hash, task.extension):
                return "已保存，记录待修复" if os.path.isfile(task.file_path) else "已保存，文件缺失"
    if db is not None:
        try:
            record = find_book_download_record(book, db)
            if record is not None:
                exact_version = (str(record.get("book_id")) == str(book.id)
                                 and str(record.get("book_hash") or "") == str(book.hash or ""))
                exists = os.path.isfile(record.get("file_path") or "")
                if not exists:
                    status = "曾下载，文件缺失" if exact_version else "其他版本文件缺失"
                elif not exact_version:
                    status = "✓ 已下载其他版本"
                else:
                    status = "✓ 已下载"
                    if (record.get("extension") or "").lower() != book.extension.strip().lstrip(".").lower():
                        status += "（%s）" % (record.get("extension") or "其他格式").upper()
        except Exception:
            status = ""
    return status


def book_status_title(book: Book, status: str) -> str:
    prefix = "✓ " if status.startswith("✓") else "! " if "文件缺失" in status else "→ " if status == "已在队列" else ""
    return prefix + book.title


def book_status_tags(status: str) -> tuple:
    if status.startswith("✓"):
        return ("downloaded",)
    if "记录待修复" in status:
        return ("record_pending",)
    if "文件缺失" in status:
        return ("download_missing",)
    return ("queued",) if status == "已在队列" else ()


def book_row(book: Book, db=None, queue=None) -> Tuple:
    status = book_download_status(book, db, queue)
    return (
        book_status_title(book, status),
        book.author,
        text_for(book.title, book.author) or getattr(book, "douban_rating", ""),
        book.publisher,
        normalize_year(book.year),
        language_label(book),
        book.display_extension,
        book.filesize_string or human_size(book.filesize),
        book.id,
        book.hash,
        status,
        site_rating(book),
    )


def site_rating(book: Book) -> str:
    """网站自己的兴趣/质量评分（interestScore / qualityScore）。

    与豆瓣评分是两回事：这里只显示网站接口给的值，没有就留空，
    不要拿豆瓣评分回填，否则用户会以为是同一份数据。
    """
    interest = str(getattr(book, "rating", "") or "").strip()
    quality = str(getattr(book, "quality", "") or "").strip()
    if interest and quality:
        return "%s / %s" % (interest, quality)
    return interest or quality


BOOK_COLUMNS = [
    ("title", "书名", 240),
    ("author", "作者", 130),
    ("douban_rating", "豆瓣评分", 72),
    ("publisher", "出版社", 130),
    ("year", "年份", 56),
    ("language", "语言", 100),
    ("extension", "格式", 56),
    ("size", "大小", 76),
    ("book_id", "Book ID", 84),
    ("hash", "Hash", 64),
    ("status", "下载状态", 70),
    # 网站自己的评分（兴趣分 / 质量分）：默认不在可见列里，需要时用右键“显示列”打开
    ("site_rating", "站内评分", 92),
]


def book_iid(prefix: str, book: Book) -> str:
    return "%s-%s-%s" % (prefix, book.id, book.hash or "0")
