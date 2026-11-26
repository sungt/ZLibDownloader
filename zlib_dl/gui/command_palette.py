# -*- coding: utf-8 -*-
"""命令面板（Ctrl+K）：键盘直达页面、动作与已下载的书。

背景（评审 §4.9）：设置里列了很多快捷键，但表格列显隐、弹窗按钮、跨页跳转都只能鼠标。
这里提供一个统一的模糊搜索入口：输入几个字就能跳页、执行动作或打开某本书。

设计：
- 命令是纯数据（标签、关键词、回调），便于测试；
- 面板本身只做过滤与列表，执行动作时先关面板再调用回调，避免弹窗被挡在面板后面；
- 书籍来自本地书库与下载历史（各取最近 N 条），不联网。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable, Dict, List, Optional, Sequence, Tuple

MAX_RESULTS = 40
MAX_BOOKS = 400


class Command:
    """一条命令：label 显示、keywords 参与匹配、run 执行。"""

    __slots__ = ("label", "keywords", "run", "hint", "group", "shortcut")

    def __init__(self, label: str, run: Callable[[], None], *, keywords: str = "", hint: str = "",
                 group: str = "操作", shortcut: str = "") -> None:
        self.label = label
        self.keywords = keywords
        self.run = run
        self.hint = hint
        self.group = group          # 分组标题：页面 / 操作 / 书库
        self.shortcut = shortcut    # 右侧显示的快捷键（没有就留空）

    def match_text(self) -> str:
        return ("%s %s %s" % (self.label, self.keywords, self.hint)).lower()


def score(command: Command, query: str) -> Optional[Tuple[int, int]]:
    """返回 (匹配优先级, 位置)；不匹配返回 None。

    优先级：0 = 标签前缀，1 = 标签包含，2 = 关键词/提示包含。
    """
    query = (query or "").strip().lower()
    if not query:
        return (3, 0)
    label = command.label.lower()
    if label.startswith(query):
        return (0, 0)
    position = label.find(query)
    if position >= 0:
        return (1, position)
    if query in command.match_text():
        return (2, 0)
    return None


GROUP_ORDER = ("页面", "操作", "书库")


def match_spans(text: str, query: str) -> List[Tuple[int, int]]:
    """text 里与 query 匹配的区间（不区分大小写），用于高亮；没有连续匹配时退回逐字匹配。"""
    query = (query or "").strip().lower()
    if not query:
        return []
    lowered = text.lower()
    start = lowered.find(query)
    if start >= 0:
        return [(start, start + len(query))]
    spans, position = [], 0
    for char in query:
        if char.isspace():
            continue
        found = lowered.find(char, position)
        if found < 0:
            return []
        spans.append((found, found + 1))
        position = found + 1
    return spans


def grouped(results: Sequence[Command]) -> List[Tuple[str, List[Command]]]:
    """按 GROUP_ORDER 分组，组内保持匹配排序。"""
    buckets: Dict[str, List[Command]] = {}
    for command in results:
        buckets.setdefault(command.group, []).append(command)
    order = [g for g in GROUP_ORDER if g in buckets] + [g for g in buckets if g not in GROUP_ORDER]
    return [(group, buckets[group]) for group in order]


def filter_commands(commands: Sequence[Command], query: str, *, limit: int = MAX_RESULTS) -> List[Command]:
    scored = []
    for index, command in enumerate(commands):
        result = score(command, query)
        if result is not None:
            scored.append((result[0], result[1], index, command))
    scored.sort(key=lambda item: item[:3])
    return [item[3] for item in scored[:limit]]


def build_commands(host) -> List[Command]:
    """把页面跳转与常用动作汇总成命令列表。host 是 ZLibraryApp。"""
    from .pages import PAGES
    commands: List[Command] = []
    page_keys = {"search": "Alt+S", "queue": "Alt+Q", "history": "Alt+H", "library": "Alt+L",
                 "notices": "Alt+N", "accounts": "Alt+A", "settings": "Ctrl+,"}
    for index, page in enumerate(PAGES):
        shortcut = "Ctrl+%d" % (index + 1) if index < 9 else page_keys.get(page.key, "")
        commands.append(Command("前往：%s" % page.label, lambda key=page.key: host.show_page(key),
                                keywords="页面 导航 page %s" % page.key, group="页面", shortcut=shortcut))
    shortcuts = {"刷新当前页面": "F5", "打开设置": "Ctrl+,", "查看下载队列": "Alt+Q", "查看下载历史": "Alt+H",
                 "查看本地书库": "Alt+L", "查看通知中心": "Alt+N", "退出程序": "Ctrl+Q", "查看快捷键": "F1",
                 "识别剪贴板内容": "Ctrl+V"}
    actions: List[Tuple[str, Callable[[], None], str]] = [
        ("刷新当前页面", host.refresh_current_page, "F5 reload"),
        ("打开设置", lambda: host.show_page("settings"), "设置 preferences"),
        ("添加账户", host.add_account_dialog, "账户 登录 cookie"),
        ("额度规划：还能下几本、几天下完", host.show_quota_plan, "额度 规划 剩余 账户 预计 天"),
        ("刷新账户状态", lambda: host.show_page("accounts") or host.refresh_accounts(selected_only=False),
         "额度 账户 刷新"),
        ("查看下载队列", lambda: host.show_page("queue"), "任务 队列"),
        ("查看下载历史", lambda: host.show_page("history"), "历史 记录"),
        ("查看本地书库", lambda: host.show_page("library"), "书库 文件"),
        ("查看通知中心", lambda: host.show_page("notices"), "通知 提醒"),
        ("最近收录：立即刷新", lambda: host.show_page("newbooks") or host.refresh_newbooks(force=True),
         "新书 收录 刷新"),
        ("导入书目链接", host.import_book_links, "链接 导入 url"),
        ("识别剪贴板内容", host.smart_paste, "粘贴 剪贴板 ctrl+v 链接 isbn 书名"),
        ("按 ISBN 批量查找", host.import_isbn_list, "isbn 查找 批量"),
        ("按书名清单批量匹配", host.import_title_list, "书名 清单 书单 批量 匹配 豆列"),
        ("图片找书：AI 识别书架照片", lambda: host.show_page("vision"), "图片 照片 书架 书脊 AI 识别 视觉 deepseek 找书"),
        ("书单找书：AI 提取书单 / 阅读记录", lambda: host.show_page("booklist"), "书单 阅读记录 荐书 PDF Word Excel TXT 粘贴 AI 提取 书名"),
        ("打开 AI 识别设置", host.vision_open_settings, "AI 识别 设置 api key deepseek 中转站 模型"),
        ("管理关注作者 / 关键词", host.show_watches, "关注 追更 订阅 作者 新书 提醒"),
        ("收录规则：自动挑选新书", host.show_newbook_rules, "收录 规则 自动 新书 筛选 待开始 订阅"),
        ("立即检查关注", lambda: host.check_due_watches(force=True), "关注 检查 新书"),
        ("查看跨页清单", host.show_book_basket, "清单 暂存 basket"),
        ("保存本次搜索", host.save_search_preset, "搜索 预设 保存"),
        ("常用搜索 / 作者", host.show_search_presets, "搜索 预设 作者"),
        ("打开数据目录", lambda: host.open_directory(host.ctx.paths.root), "数据 目录 文件夹"),
        ("查看本次更新亮点", host.show_release_highlights, "更新 亮点 版本 whatsnew"),
        ("导出书库清单", lambda: host.show_page("library"), "导出 书库"),
        ("切换深浅色", host.toggle_theme, "主题 深色 浅色"),
        ("查看快捷键", host.show_shortcuts, "帮助 快捷键 键盘"),
        ("退出程序", host.quit_explicitly, "退出 关闭 quit"),
    ]
    for label, callback, keywords in actions:
        commands.append(Command(label, callback, keywords=keywords, shortcut=shortcuts.get(label, "")))
    return commands


class CommandPaletteMixin:
    def show_command_palette(self, event=None):
        """Ctrl+K：命令面板。分组显示（页面 / 操作 / 书库），高亮匹配的字，右侧标出快捷键。"""
        from .theme import FONT, PALETTE
        existing = getattr(self, "_command_palette", None)
        if existing is not None and existing.winfo_exists():
            existing.destroy()
        dialog = tk.Toplevel(self.root)
        dialog.title("命令面板")
        dialog.transient(self.root)
        dialog.resizable(False, False)
        dialog.geometry("+%d+%d" % (self.root.winfo_rootx() + 80, self.root.winfo_rooty() + 80))
        self._command_palette = dialog
        scale = float(getattr(self, "_ui_scale", 1.0) or 1.0)
        size = int(getattr(self.ctx.settings, "font_size", 10) or 10)

        body = ttk.Frame(dialog, padding=12)
        body.pack(fill="both", expand=True)
        query = tk.StringVar(master=dialog, value="")
        entry = ttk.Entry(body, textvariable=query, width=56)
        entry.pack(fill="x")
        hint = tk.StringVar(master=dialog, value="")
        ttk.Label(body, textvariable=hint, style="Muted.TLabel").pack(anchor="w", pady=(4, 6))
        frame = ttk.Frame(body)
        frame.pack(fill="both", expand=True)
        width_px = round(560 * scale)
        view = tk.Text(frame, height=14, width=1, wrap="none", cursor="arrow", borderwidth=0, relief="flat",
                       highlightthickness=1, highlightbackground=PALETTE["border"], highlightcolor=PALETTE["border"], padx=6, pady=4, background=PALETTE["surface"], foreground=PALETTE["text"],
                       font=(FONT, size), spacing1=2, spacing3=2, takefocus=0)
        view.configure(width=max(40, width_px // max(1, round(size * 0.9 * scale))))
        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=view.yview)
        view.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        view.pack(side="left", fill="both", expand=True)
        view.tag_configure("group", foreground=PALETTE["muted"], font=(FONT, max(8, size - 1), "bold"),
                           spacing1=round(8 * scale))
        view.tag_configure("hit", foreground=PALETTE["accent"], font=(FONT, size, "bold"))
        view.tag_configure("hint", foreground=PALETTE["faint"])
        view.tag_configure("key", foreground=PALETTE["muted"])
        view.tag_configure("current", background=PALETTE["accent_soft"])
        view.configure(tabs=(width_px - round(24 * scale), "right"))

        state = {"results": [], "lines": [], "index": 0}
        commands = build_commands(self) + self._command_palette_book_commands()

        def highlight():
            view.tag_remove("current", "1.0", "end")
            if state["results"]:
                line = state["lines"][state["index"]]
                view.tag_add("current", "%d.0" % line, "%d.0" % (line + 1))
                view.see("%d.0" % line)

        def refresh(event=None):
            text = query.get()
            results = filter_commands(commands, text)
            ordered, lines = [], []
            view.configure(state="normal")
            view.delete("1.0", "end")
            row = 1
            for group, items in grouped(results):
                view.insert("end", group + "\n", ("group",))
                row += 1
                for command in items:
                    start = view.index("end-1c")
                    view.insert("end", "  " + command.label)
                    for begin, end in match_spans(command.label, text):
                        view.tag_add("hit", "%s+%dc" % (start, 2 + begin), "%s+%dc" % (start, 2 + end))
                    if command.hint:
                        view.insert("end", "　" + command.hint, ("hint",))
                    if command.shortcut:
                        view.insert("end", "\t" + command.shortcut, ("key",))
                    view.insert("end", "\n")
                    ordered.append(command)
                    lines.append(row)
                    row += 1
            if not ordered:
                view.insert("end", "没有匹配的命令", ("hint",))
            view.configure(state="disabled")
            state.update(results=ordered, lines=lines, index=0)
            highlight()
            hint.set("共 %d 项；↑↓ 选择，回车执行，Esc 关闭" % len(ordered))

        def run_selected(event=None):
            if not state["results"]:
                return "break"
            command = state["results"][state["index"]]
            dialog.destroy()
            try:
                command.run()
            except Exception as exc:  # noqa: BLE001 - 命令失败要给提示，不能静默
                from ..logs import log
                log.warning("命令面板执行失败：%s", exc)
                self.toast("执行失败：%s" % exc, "warning")
            return "break"

        def move(delta):
            if not state["results"]:
                return "break"
            state["index"] = max(0, min(len(state["results"]) - 1, state["index"] + delta))
            highlight()
            return "break"

        def click(event):
            line = int(view.index("@%d,%d" % (event.x, event.y)).split(".")[0])
            if line in state["lines"]:
                state["index"] = state["lines"].index(line)
                highlight()
            return "break"

        query.trace_add("write", lambda *_: refresh())
        entry.bind("<Down>", lambda event: move(1))
        entry.bind("<Up>", lambda event: move(-1))
        entry.bind("<Next>", lambda event: move(8))
        entry.bind("<Prior>", lambda event: move(-8))
        entry.bind("<Return>", run_selected)
        view.bind("<Button-1>", click)
        view.bind("<Double-Button-1>", lambda event: (click(event), run_selected()))
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        dialog.protocol("WM_DELETE_WINDOW", dialog.destroy)
        refresh()
        entry.focus_set()
        # 供测试与键盘操作调用：Tk 的 event_generate 在隐藏窗口里不一定派发
        dialog._zlib_run_selected = run_selected
        dialog._zlib_move = move
        dialog._zlib_results = lambda: list(state["results"])
        dialog._zlib_view = view
        return "break"

    def _command_palette_book_commands(self) -> List[Command]:
        """把最近的书库/历史条目也变成可搜索命令（打开文件或预览）。"""
        commands: List[Command] = []
        try:
            records, _ = self.ctx.db.library(limit=MAX_BOOKS, offset=0)
        except Exception:  # noqa: BLE001 - 书库读取失败不影响面板
            records = []
        for record in records:
            path = record.get("file_path") or ""
            title = record.get("title") or record.get("book_id") or ""
            author = record.get("author") or ""
            label = "书库：%s" % title
            keywords = "书库 打开 %s %s" % (author, record.get("extension") or "")

            def open_book(path=path, title=title):
                if not path:
                    self.toast("这条记录没有文件路径", "warning")
                    return
                import os
                if os.path.splitext(path)[1].lower() == ".epub" and os.path.isfile(path):
                    self.preview_epub(path, title)
                else:
                    self.open_path(path)

            commands.append(Command(label, open_book, keywords=keywords, group="书库",
                                    hint="%s · %s" % (author, (record.get("extension") or "").upper())))
        return commands
