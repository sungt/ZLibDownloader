# -*- coding: utf-8 -*-
"""关注作者 / 关键词（C1）与书名清单批量匹配（C2）的界面。

关注：后台每 10 分钟看一次哪些关注到期（默认每天检查一次），逐条按“最新收录”检索第一页，
与上次见过的书比对；有新书时写通知中心、托盘气泡，可选自动加入待开始队列。检查串行进行、
条与条之间稍作间隔，不会在短时间内大量请求网站。
"""
from __future__ import annotations

import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

from .. import config
from ..logs import log
from ..models import SearchPage
from .. import watches as watch_lib
from .widgets import action_button, ask_string, DataTable, friendly_time

WATCH_GAP_SECONDS = 2.0


def first_author(author: str) -> str:
    """多作者“甲, 乙”“甲；乙”时只关注第一位，并去掉国别标注与“著”。"""
    import re
    text = re.split(r"[,，;；/、&]", author or "", maxsplit=1)[0]
    text = re.sub(r"^[\[［【(（〔][^\]］】)）〕]{1,6}[\]］】)）〕]\s*", "", text.strip())
    return re.sub(r"\s*(著|编著|编|主编|译)$", "", text).strip()


class WatchMixin:
    # —— 数据 ——

    def _save_watches(self, watches) -> None:
        self.ctx.settings.watches = watch_lib.normalize_watches(watches)
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存关注失败：%s", exc)
        refresh = getattr(self, "_watch_dialog_refresh", None)
        if refresh is not None:
            refresh()

    def add_watch(self, query: str, *, name: str = "", language: str = "", check_now: bool = True):
        query = (query or "").strip()
        if not query:
            self.toast("关注的关键词不能为空", "warning")
            return None
        watches = list(self.ctx.settings.watches)
        same = watch_lib.find_same(watches, query, language)
        if same is not None:
            self.toast("已在关注「%s」" % same["name"], "info", action=("管理关注", self.show_watches))
            return same
        if len(watches) >= watch_lib.MAX_WATCHES:
            self.toast("最多关注 %d 个条件，请先删除不需要的" % watch_lib.MAX_WATCHES, "warning")
            return None
        watch = watch_lib.new_watch(query, name=name, language=language)
        self._save_watches(watches + [watch])
        self.toast("已关注「%s」：%s检查一次，有新书会提醒" % (watch["name"], watch_lib.interval_label(watch["interval_hours"])),
                   "success", action=("管理关注", self.show_watches))
        if check_now:
            self.check_due_watches(only=[watch["id"]])   # 立即建立基线
        return watch

    def follow_author(self, book) -> None:
        author = first_author(getattr(book, "author", ""))
        if not author:
            self.toast("这本书没有作者信息，无法关注", "warning")
            return
        self.add_watch(author, name="作者：" + author)

    def follow_current_search(self) -> None:
        query = self.search_var.get().strip() if hasattr(self, "search_var") else ""
        if not query:
            query = ask_string(self.root, "关注关键词", "输入要关注的作者或关键词（按“最新收录”检查新书）：") or ""
        if not query.strip():
            return
        language = ""
        try:
            from .search_view import _LANGUAGE_LABEL_TO_CODE
            code = _LANGUAGE_LABEL_TO_CODE.get(self.search_language_var.get(), config.LANGUAGE_ALL)
            language = "" if code == config.LANGUAGE_ALL else code
        except Exception:  # noqa: BLE001
            language = ""
        self.add_watch(query.strip(), language=language)

    # —— 检查 ——

    def check_due_watches(self, *, only=None, force: bool = False) -> int:
        """检查到期（或 only 指定）的关注。返回本次排队检查的条数；已有检查在进行时直接返回 0。"""
        if getattr(self, "_watch_checking", False) or getattr(self, "_closing", False):
            return 0
        watches = [w for w in self.ctx.settings.watches
                   if (w["id"] in only if only else (force or watch_lib.is_due(w)))
                   and (w.get("enabled", True) or only)]
        if not watches:
            return 0
        self._watch_checking = True
        self._watch_cancel = cancel = threading.Event()
        targets = [dict(w) for w in watches]

        def work():
            results = []
            for index, watch in enumerate(targets):
                if cancel.is_set():
                    break
                if index:
                    time.sleep(WATCH_GAP_SECONDS)
                try:
                    page = self.ctx.search.search(watch["query"], page=1, order="date", force=True,
                                                  language_filter=watch.get("language") or config.LANGUAGE_ALL)
                    results.append((watch["id"], list(page.books), ""))
                except Exception as exc:  # noqa: BLE001 - 单条失败只记原因
                    results.append((watch["id"], [], str(exc) or exc.__class__.__name__))
            return results

        def done(results):
            self._watch_checking = False
            self._apply_watch_results(results)

        def failed(exc):
            self._watch_checking = False
            log.warning("关注检查失败：%s", exc)
        self.run_async(work, on_done=done, on_error=failed, name="检查关注", silent_error=True)
        return len(targets)

    def _apply_watch_results(self, results) -> None:
        by_id = {w["id"]: w for w in self.ctx.settings.watches}
        self._watch_new_books = getattr(self, "_watch_new_books", {})
        summary = []
        for watch_id, books, error in results:
            watch = by_id.get(watch_id)
            if watch is None:
                continue   # 检查期间被删除
            if error:
                by_id[watch_id] = watch_lib.mark_error(watch, error)
                log.info("关注「%s」检查失败：%s", watch["name"], error)
                continue
            fresh, updated = watch_lib.diff_books(watch, books)
            by_id[watch_id] = updated
            if not fresh:
                continue
            self._watch_new_books[watch_id] = fresh
            summary.append((updated, fresh))
            titles = "、".join(book.title for book in fresh[:5])
            self._add_notice("watch", "关注「%s」有 %d 本新书" % (updated["name"], len(fresh)), titles)
            if updated.get("auto_queue"):
                try:
                    self.add_books_to_queue(fresh, source="search", planned=True)
                except Exception as exc:  # noqa: BLE001
                    log.warning("关注新书加入待开始队列失败：%s", exc)
        self._save_watches([by_id[w["id"]] for w in self.ctx.settings.watches if w["id"] in by_id])
        if summary:
            total = sum(len(fresh) for _, fresh in summary)
            names = "、".join(watch["name"] for watch, _ in summary[:3])
            first_id = summary[0][0]["id"]
            text = "%s 共 %d 本新书" % (names, total)
            tray = getattr(self, "tray", None)
            if tray is not None and getattr(tray, "available", False) and not self.root.winfo_viewable():
                self._system_notify("关注有新书", text, action=lambda: (self.restore_from_tray(), self.show_watch_results(first_id)))
            self.toast("关注有新书：" + text, "info", action=("查看", lambda: self.show_watch_results(first_id)))

    def show_watch_results(self, watch_id: str) -> None:
        """在搜索页显示某条关注最近发现的新书；没有缓存的新书时按“最新收录”重新搜索。"""
        watch = next((w for w in self.ctx.settings.watches if w["id"] == watch_id), None)
        if watch is None:
            return
        self.show_page("search")
        fresh = getattr(self, "_watch_new_books", {}).get(watch_id)
        self.search_var.set(watch["query"])
        if fresh:
            self._show_search_results(SearchPage(books=list(fresh), total_items=len(fresh)))
            status = getattr(self, "search_status_var", None)
            if status is not None:
                status.set("关注「%s」本次发现的 %d 本新书；点“搜索”可查看全部结果" % (watch["name"], len(fresh)))
            return
        try:
            self.search_server_order_var.set("最新收录")
        except AttributeError:
            pass
        self.do_search(1)

    # —— 管理窗口 ——

    def show_watches(self):
        existing = getattr(self, "_watch_dialog", None)
        if existing is not None and existing.winfo_exists():
            existing.deiconify()
            existing.lift()
            return existing
        dialog = self._watch_dialog = tk.Toplevel(self.root)
        dialog.title("关注作者 / 关键词")
        dialog.transient(self.root)
        dialog.geometry("900x520")
        dialog.minsize(720, 380)
        ttk.Label(dialog, text="按“最新收录”定期检查关注的作者或关键词，出现新书时在通知中心和托盘提醒。"
                               "第一次检查只记录现有书目，不会提醒。", style="Muted.TLabel",
                  padding=(14, 12, 14, 6), wraplength=860, justify="left").pack(anchor="w")
        controls = ttk.Frame(dialog, padding=(14, 8, 14, 12))
        controls.pack(side="bottom", fill="x")
        table = DataTable(dialog, columns=[("name", "名称", 180), ("query", "关键词", 160), ("frequency", "频率", 80),
                                           ("last", "上次检查", 110), ("next", "下次", 90), ("new", "上次新书", 70),
                                           ("auto", "自动待开始", 80), ("state", "状态", 160)],
                          height=10, show_tree=False, on_double_click=lambda event: open_results())
        table.frame.pack(fill="both", expand=True, padx=14)
        table.set_empty_state("还没有关注。\n在搜索页“更多操作”或书目右键“关注作者”添加。",
                              action_text="新建关注", command=lambda: create(), icon="plus")

        def selected():
            ids = table.selected() or ([table.tree.focus()] if table.tree.focus() else [])
            return [w for w in self.ctx.settings.watches if w["id"] in ids]

        def render():
            if not dialog.winfo_exists():
                return
            keep = set(table.selected())
            table.clear()
            for index, watch in enumerate(self.ctx.settings.watches):
                state = ("失败：" + watch["last_error"]) if watch.get("last_error") else ("已暂停" if not watch.get("enabled", True) else "正常")
                language = config.LANGUAGE_LABELS.get(watch.get("language") or "", "")
                table.add((watch["name"], watch["query"] + ("（%s）" % language if language and watch.get("language") else ""),
                           watch_lib.interval_label(watch["interval_hours"]),
                           friendly_time(watch["last_checked"]) if watch.get("last_checked") else "尚未检查",
                           watch_lib.next_check_text(watch), str(watch.get("last_new") or 0) if watch.get("last_checked") else "",
                           "是" if watch.get("auto_queue") else "", state),
                          iid=watch["id"], tags=(("odd",) if index % 2 else ()) + (("failed",) if watch.get("last_error") else ()))
            table.tree.selection_set([iid for iid in keep if table.exists(iid)])
        self._watch_dialog_refresh = render

        def update(changes):
            chosen = {w["id"] for w in selected()}
            if not chosen:
                self.toast("请先选择关注", "warning")
                return
            self._save_watches([dict(w, **changes(w)) if w["id"] in chosen else w for w in self.ctx.settings.watches])

        def create():
            query = ask_string(dialog, "新建关注", "作者名或关键词（如“罗志田”“剑桥中国史”）：")
            if query and query.strip():
                self.add_watch(query.strip())

        def check_now():
            chosen = [w["id"] for w in selected()] or [w["id"] for w in self.ctx.settings.watches]
            if not chosen:
                return
            if self.check_due_watches(only=chosen) == 0 and getattr(self, "_watch_checking", False):
                self.toast("正在检查中，请稍候", "info")
            else:
                self.toast("正在检查 %d 个关注…" % len(chosen), "info")

        def open_results():
            chosen = selected()
            if chosen:
                dialog.withdraw()
                self.show_watch_results(chosen[0]["id"])

        def remove():
            chosen = selected()
            if not chosen:
                return
            if not messagebox.askyesno("删除关注", "确定删除 %d 个关注吗？" % len(chosen), parent=dialog):
                return
            ids = {w["id"] for w in chosen}
            self._save_watches([w for w in self.ctx.settings.watches if w["id"] not in ids])

        frequency = tk.StringVar(master=dialog, value=watch_lib.interval_label(watch_lib.DEFAULT_INTERVAL))
        labels = {watch_lib.interval_label(hours): hours for hours in watch_lib.INTERVAL_CHOICES}
        action_button(controls, text="新建关注", icon="plus", role="primary", command=create).pack(side="left")
        action_button(controls, text="立即检查", icon="refresh", command=check_now).pack(side="left", padx=(6, 0))
        action_button(controls, text="查看新书", icon="book", command=open_results).pack(side="left", padx=(6, 0))
        ttk.Label(controls, text="频率").pack(side="left", padx=(16, 4))
        combo = ttk.Combobox(controls, textvariable=frequency, values=list(labels), width=9, state="readonly")
        combo.pack(side="left")
        combo.bind("<<ComboboxSelected>>", lambda event: update(lambda w: {"interval_hours": labels[frequency.get()]}))
        action_button(controls, text="自动待开始", icon="queue",
                      command=lambda: update(lambda w: {"auto_queue": not w.get("auto_queue")})).pack(side="left", padx=(6, 0))
        action_button(controls, text="暂停/启用", icon="power",
                      command=lambda: update(lambda w: {"enabled": not w.get("enabled", True)})).pack(side="left", padx=(6, 0))
        action_button(controls, text="删除", icon="trash", role="danger", command=remove).pack(side="left", padx=(6, 0))
        action_button(controls, text="关闭", command=dialog.destroy).pack(side="right")

        def closed(event):
            if event.widget is dialog:
                self._watch_dialog_refresh = None
        dialog.bind("<Destroy>", closed, add="+")
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        render()
        self._watch_dialog_state = {"dialog": dialog, "table": table, "render": render, "create": create,
                                    "check": check_now, "remove": remove, "update": update, "open": open_results}
        return dialog

    # —— C2：书名清单批量匹配 ——

    TITLE_STATUS = {"found": "一致", "guess": "请核对", "missing": "未找到", "error": "出错"}

    def import_title_list(self, initial_text=""):
        from ..title_match import MAX_BATCH, parse_title_list
        from ..netutil import human_size
        from ..models import normalize_year
        from .table_tools import CheckSelection
        existing = getattr(self, "_title_state", None)
        if existing and existing["dialog"].winfo_exists():
            existing["dialog"].deiconify()
            existing["dialog"].lift()
            if initial_text and existing.get("text") is not None and not existing.get("running"):
                existing["text"].delete("1.0", "end")
                existing["text"].insert("1.0", initial_text)
            return existing["dialog"]
        dialog = tk.Toplevel(self.root)
        dialog.title("按书名清单批量匹配")
        dialog.transient(self.root)
        dialog.geometry("980x660")
        dialog.minsize(760, 480)
        ttk.Label(dialog, text="每行一本：只写书名，或“书名 / 作者”“《书名》作者”“书名<Tab>作者”，可直接粘贴豆瓣豆列、"
                               "微信读书书单或表格的一列；单次最多 %d 行。逐条检索并稍作间隔，按“书名一致 → 作者吻合 → "
                               "EPUB 等格式偏好”挑选版本；不确定的标为“请核对”，默认不勾选。" % MAX_BATCH,
                  padding=(14, 12, 14, 6), wraplength=940, justify="left").pack(anchor="w")
        text = tk.Text(dialog, height=6, wrap="none")
        text.pack(fill="x", padx=14)
        if initial_text:
            text.insert("1.0", initial_text)
        controls = ttk.Frame(dialog, padding=(14, 8, 14, 12))
        controls.pack(side="bottom", fill="x")
        status = tk.StringVar(master=dialog, value="")
        ttk.Label(dialog, textvariable=status, padding=(14, 0), wraplength=940).pack(side="bottom", anchor="w")
        table = DataTable(dialog, [("checked", "选择", 52), ("wanted", "清单书名", 180), ("result", "结果", 64),
                                   ("title", "匹配书名", 220), ("author", "作者", 110), ("year", "年份", 52),
                                   ("extension", "格式", 70), ("size", "大小", 76), ("note", "说明", 180)],
                          height=10, show_tree=False)
        table.frame.pack(fill="both", expand=True, padx=14, pady=8)
        table.set_empty_state("粘贴书名清单后点击“开始匹配”。", action_text="聚焦输入框",
                              command=lambda: text.focus_set(), icon="file")
        checks = CheckSelection(table, mode=lambda: self.ctx.settings.selection_click_mode)
        mapping = {}
        self.bind_book_table_actions(table, lambda: mapping, source="manual")
        cancel = threading.Event()
        state = self._title_state = {"dialog": dialog, "table": table, "mapping": mapping, "status": status,
                                     "checks": checks, "cancel": cancel, "total": 0, "done": 0, "found": 0,
                                     "running": False, "text": text}

        def progress(item):
            if not dialog.winfo_exists():
                return
            iid = "t-%d" % item["line"]
            state["done"] += 1
            book = item.get("book")
            values = (item["title"] + (" / " + item["author"] if item.get("author") else ""),
                      self.TITLE_STATUS.get(item["status"], item["status"]))
            if book is not None:
                versions = item.get("versions") or [book]
                extension = book.display_extension + (" +%d" % (len(versions) - 1) if len(versions) > 1 else "")
                values += (book.title, book.author, normalize_year(book.year), extension,
                           book.filesize_string or human_size(book.filesize), item.get("note", ""))
                mapping[iid] = book
            else:
                values += ("", "", "", "", "", item.get("note", ""))
            if table.exists(iid):
                table.set(iid, values)
                tags = {"found": ("completed",), "guess": ("paused",), "missing": ("cancelled",), "error": ("failed",)}
                table.tree.item(iid, tags=tags.get(item["status"], ()))
                if item["status"] == "found":
                    state["found"] += 1
                    table.tree.selection_add(iid)
                    checks.sync()
            status.set("正在匹配 %d / %d…" % (state["done"], state["total"]))
        self._title_progress = progress

        def start():
            if state["running"]:
                return
            items = parse_title_list(text.get("1.0", "end-1c"))
            table.clear()
            mapping.clear()
            if not items:
                status.set("没有可匹配的书名")
                return
            cancel.clear()
            state.update(total=len(items), done=0, found=0, running=True)
            for item in items:
                table.add((item["title"] + (" / " + item["author"] if item["author"] else ""), "等待",
                           "", "", "", "", "", ""), iid="t-%d" % item["line"])
            start_button.configure(state="disabled")
            stop_button.configure(state="normal")
            status.set("正在匹配 0 / %d…" % len(items))
            preference = ["EPUB"] + list(self.ctx.settings.format_preference or [])

            def work():
                from ..title_match import match_titles
                return match_titles(items, lambda title: self.ctx.search.search(title, page=1).books,
                                    group=lambda books: self.ctx.search.group_versions(books, preference),
                                    cancel=cancel, progress=lambda index, item: self.post_to_ui("_title_progress", item))

            def finished(results):
                state["running"] = False
                if not dialog.winfo_exists():
                    return
                start_button.configure(state="normal")
                stop_button.configure(state="disabled")
                count = lambda *kinds: sum(1 for r in results if r["status"] in kinds)
                status.set("%s完成 %d / %d：一致 %d 本（已勾选），请核对 %d 本，未找到或出错 %d 条。" % (
                    "已停止，" if cancel.is_set() else "", state["done"], state["total"], count("found"),
                    count("guess"), count("missing", "error")))
                checks.sync()

            def failed(exc):
                state["running"] = False
                if dialog.winfo_exists():
                    start_button.configure(state="normal")
                    stop_button.configure(state="disabled")
                    status.set("匹配中断：%s" % exc)
            self.run_async(work, on_done=finished, on_error=failed, name="书名清单匹配", silent_error=True)

        def stop():
            cancel.set()
            status.set("正在停止…")

        def enqueue(planned):
            books = [mapping[iid] for iid in table.selected() if iid in mapping]
            if not books:
                self.toast("请先勾选要下载的书目", "warning")
                return
            added = self.add_books_to_queue(books, source="manual", parent=dialog, planned=planned)
            status.set("本次新增 %d 本；队列“更多操作 → 本批入队结果”可查看详细原因" % added)

        def close():
            cancel.set()
            dialog.destroy()

        start_button = action_button(controls, text="开始匹配", icon="search", role="primary", command=start)
        start_button.pack(side="left")
        stop_button = action_button(controls, text="停止", icon="pause", command=stop, state="disabled")
        stop_button.pack(side="left", padx=(6, 0))
        action_button(controls, text="下载勾选", icon="download", role="accent",
                      command=lambda: enqueue(False)).pack(side="left", padx=(16, 0))
        action_button(controls, text="加入待开始队列", icon="queue", command=lambda: enqueue(True)).pack(side="left", padx=(6, 0))
        action_button(controls, text="暂存到跨页清单", icon="queue",
                      command=lambda: self.stage_books([mapping[i] for i in table.selected() if i in mapping])).pack(side="left", padx=(6, 0))
        action_button(controls, text="关闭", command=close).pack(side="right")
        dialog.protocol("WM_DELETE_WINDOW", close)
        state.update(start=start, stop=stop, enqueue=enqueue)
        text.focus_set()
        return dialog

    def _title_progress(self, item):   # 被实例属性覆盖；对话框已关时静默
        return None
