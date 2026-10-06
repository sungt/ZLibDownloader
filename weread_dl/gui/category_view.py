# -*- coding: utf-8 -*-
"""GUI：微信榜单/分类选书工作区。"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any, Dict, List, Optional

from ..client import WeReadClient
from ..config import ROOT
from ..control import _check_gui_cancel, _clear_gui_thread_control, _set_gui_thread_control
from ..errors import ParseError
from ..inputs import _parse_index_ranges
from ..protocol import weread_book_detail_url
from ..sources.category import CATEGORY_RESULT_VERSION, category_diff, _category_api_page_to_books, _category_api_url, _category_key_from_url, _category_row_is_malformed, _merge_category_html_metadata, _normalize_category_url, _parse_category_books_html
from .platform import fit_geometry, fit_minsize, _apply_window_icon

class CategoryMixin:


    def _open_category_workspace(self, message: str = "") -> None:
        """输入框为空或不匹配时，直接打开微信榜单工作区。"""
        tk, ttk = self.tk, self.ttk
        try:
            if self._category_selector_window is not None and self._category_selector_window.winfo_exists():
                self._category_selector_window.destroy()
        except Exception:
            pass
        win = tk.Toplevel(self.root); self._category_selector_window = win
        win.title("微信读书榜单 / 分类选书")
        self._apply_workspace_geometry("weread", win, "1180x760")
        fit_minsize(win, 900, 600); win.transient(self.root); _apply_window_icon(win)
        win.protocol("WM_DELETE_WINDOW", self._close_category_selector)
        pane = ttk.Panedwindow(win, orient="horizontal"); pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=260, padding=(0, 0, 8, 0)); right = ttk.Frame(pane, padding=(12, 20))
        pane.add(nav, weight=0); pane.add(right, weight=1)
        def load(url, name):
            if self._open_cached_shortcut_result("weread", url, parent=win):
                return
            self._close_category_selector()
            self._start_category_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "weread", on_load=load)
        ttk.Label(right, text="从左侧选择微信读书榜单或分类",
                  font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w", pady=(40, 10))
        ttk.Label(right, text=(message or "无需在主界面输入链接。点击左侧项目即可加载；也可以添加自己的分类/榜单链接。"),
                  wraplength=700).pack(anchor="w")

    # ------------------------------------------------------ 分类页/榜单选书
    def _category_button_action(self) -> None:
        from tkinter import messagebox
        raw = self.book_var.get().strip()
        if not raw:
            self._open_category_workspace()
            return
        url = _normalize_category_url(raw)
        if not url:
            messagebox.showwarning(
                "不是微信榜单/分类链接",
                "当前输入无法识别为微信读书榜单/分类页。仍可在左侧内置/自定义书单中选择。",
                parent=self.root)
            self._open_category_workspace("当前输入不是支持的微信读书榜单/分类链接；请从左侧选择，或添加自己的分类/榜单。")
            return
        self._start_category_fetch(url, origin="input")

    def _start_category_fetch(self, url: str, origin: str = "input") -> None:
        """后台抓取分类页 HTML，完成后在主线程弹出可勾选列表。"""
        if self._aux_running("category"):
            return
        url = _normalize_category_url(url)
        if not url:
            return
        cookie = self.cookie_var.get().strip()
        if not (cookie and os.path.isfile(cookie)):
            cookie = ""
        if not self._download_running():
            self._side_progress(0)
            self._side_status("正在解析分类页…")
            self._set_side_task("category", "正在读取分类/榜单页：%s" % url)
            self._set_side_task("category", stats="")
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("[category] 后台读取页面：%s；正文下载可继续。\n" % url)
        self._start_aux_thread(
            "category", self._worker_fetch_category,
            args=(url, cookie, origin))

    def _worker_fetch_category(self, url: str, cookie_file: str, open_origin: str = "input") -> None:
        """读取分类/榜单页，并跟随网页的无限滚动数据源自动分页抓取。"""
        import traceback
        _set_gui_thread_control(None, None, None)
        try:
            client = WeReadClient(cookie_file or None, None, save_cookies=cookie_file or None)

            # 先取页面本身：用于标题识别，也作为动态接口异常时的 20 本兜底。
            raw = client.request(
                url,
                referer=url,
                accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                max_bytes=16 * 1024 * 1024,
            )
            _check_gui_cancel()
            text = raw.decode("utf-8", "replace")
            page_title, html_books = _parse_category_books_html(text, url)

            category_key = _category_key_from_url(url)
            all_books: List[Dict[str, str]] = []
            seen_ids = set()
            total_count = 0
            pages_loaded = 0
            complete = False
            stop_reason = ""

            if category_key:
                # 网页向下滚动时实际会继续请求 bookListInCategory；这里直接复现分页。
                # v4.10：数字分类不再附加 rank=1，避免历史/文学/计算机等分类字段错位。
                api_mode = "数字分类 maxIndex" if category_key.isdigit() else "榜单 rank=1 + maxIndex"
                self.queue.put(("log", "[category] 分类接口模式：%s（key=%s）。\n" % (api_mode, category_key)))
                offset = 0
                previous_signature = None
                max_pages = 100  # 安全上限；通常官方接口会更早以空页/重复页结束。
                for page_no in range(1, max_pages + 1):
                    _check_gui_cancel()
                    api_url = _category_api_url(category_key, offset)
                    try:
                        api_raw = client.request(
                            api_url,
                            referer=url,
                            accept="application/json,text/plain,*/*",
                            max_bytes=16 * 1024 * 1024,
                        )
                        payload = json.loads(api_raw.decode("utf-8", "replace"))
                    except Exception as page_error:
                        if all_books:
                            stop_reason = "第 %d 页请求失败：%s" % (page_no, str(page_error)[:160])
                            self.queue.put(("log", "[category] ⚠ %s；保留已加载的 %d 本。\n" % (stop_reason, len(all_books))))
                            break
                        raise

                    # 原始页长度必须单独读取，用它推进 maxIndex；过滤掉特殊条目后数量可能变少。
                    payload_obj = payload if isinstance(payload, dict) else {}
                    data_obj = payload_obj.get("data") if isinstance(payload_obj.get("data"), dict) else {}
                    raw_page = payload_obj.get("books")
                    if not isinstance(raw_page, list):
                        raw_page = data_obj.get("books")
                    if not isinstance(raw_page, list):
                        raw_page = []

                    page_books, reported_total, has_more = _category_api_page_to_books(
                        payload, start_rank=offset + 1)
                    if reported_total:
                        total_count = max(total_count, reported_total)

                    signature = tuple(b.get("book_id", "") for b in page_books)
                    if not raw_page:
                        complete = True
                        stop_reason = "接口返回空页"
                        break
                    if signature and signature == previous_signature:
                        complete = True
                        stop_reason = "接口开始重复上一页"
                        break
                    previous_signature = signature

                    added = 0
                    for book in page_books:
                        book_id = book.get("book_id", "")
                        if not book_id or book_id in seen_ids:
                            continue
                        seen_ids.add(book_id)
                        # 统一用最终列表顺序作为序号，避免接口 rank 字段偶发缺失/重复。
                        book = dict(book)
                        book["rank"] = str(len(all_books) + 1)
                        all_books.append(book)
                        added += 1

                    pages_loaded += 1
                    offset += len(raw_page)
                    total_text = (" / 官方报告 %d" % total_count) if total_count else ""
                    self.queue.put((
                        "category_progress",
                        {
                            "loaded": len(all_books),
                            "offset": offset,
                            "page": page_no,
                            "total": total_count,
                        },
                    ))
                    self.queue.put(("log", "[category] 动态加载第 %d 页：新增 %d，本次累计 %d%s。\n" % (
                        page_no, added, len(all_books), total_text)))

                    if total_count and offset >= total_count:
                        complete = True
                        stop_reason = "已达到 totalCount"
                        break
                    if has_more is False:
                        complete = True
                        stop_reason = "hasMore=0"
                        break
                    if added == 0:
                        complete = True
                        stop_reason = "本页没有新书"
                        break
                    # 微信读书常见每页 20 条；不足一页且没有明确 hasMore 时可视为末页。
                    if len(raw_page) < 20 and has_more is not True:
                        complete = True
                        stop_reason = "最后一页不足 20 条"
                        break

                    # 略作间隔，降低连续请求触发限流的概率。
                    time.sleep(0.15)
                else:
                    stop_reason = "达到安全分页上限 %d 页" % max_pages

            # 分类 API 成功时仍用首屏 HTML 按 bookId 补齐缺失作者/异常书名。
            if all_books and html_books:
                all_books = _merge_category_html_metadata(all_books, html_books)

            # 动态接口不可用时，仍保留 HTML 首屏解析作为回退。
            if not all_books:
                all_books = html_books
                seen_ids = {b.get("book_id", "") for b in all_books if b.get("book_id")}
                pages_loaded = 1 if all_books else 0
                stop_reason = "动态分页接口不可用，已回退到页面 HTML"
                complete = False
                if all_books:
                    self.queue.put(("log", "[category] ⚠ %s，仅解析到当前 HTML 中的 %d 本。\n" % (
                        stop_reason, len(all_books))))

            if not all_books:
                raise RuntimeError(
                    "当前分类/榜单页没有解析到可下载书籍。页面结构或动态接口可能已更新。"
                )

            # 最终展示前再次阻断列错位；坏数据不能进入 GUI 或新缓存。
            invalid_rows = [b for b in all_books if _category_row_is_malformed(b)]
            if invalid_rows:
                self.queue.put(("log", "[category] ⚠ 最终校验发现 %d 条字段异常，尝试用 HTML 元数据修复。\n" % len(invalid_rows)))
                all_books = _merge_category_html_metadata(all_books, html_books)
                invalid_rows = [b for b in all_books if _category_row_is_malformed(b)]
            if invalid_rows:
                raise ParseError(
                    "分类结果仍有 %d 条字段错位；为避免继续显示错误书名，已停止展示并拒绝写入缓存。" % len(invalid_rows))

            self.queue.put(("category_books", {
                "url": url,
                "title": page_title,
                "books": all_books,
                "meta": {
                    "category_result_version": CATEGORY_RESULT_VERSION,
                    "source": "动态分页 API" if category_key and pages_loaded else "页面 HTML",
                    "category": category_key,
                    "pages": pages_loaded,
                    "total_count": total_count,
                    "complete": bool(complete),
                    "stop_reason": stop_reason,
                    "open_origin": str(open_origin or ""),
                },
            }))
        except KeyboardInterrupt:
            self.queue.put(("category_cancelled", None))
        except Exception as e:
            self.queue.put(("category_error", "%s\n\n%s" % (e, traceback.format_exc(limit=2))))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("category_done", None))

    def _close_category_selector(self) -> None:
        win = self._category_selector_window
        self._category_selector_window = None
        try:
            if win is not None and win.winfo_exists():
                self._remember_workspace_geometry("weread", win)
                win.destroy()
        except Exception:
            pass

    def _show_category_selector(self, page_url: str, page_title: str,
                                books: List[Dict[str, str]], meta: Optional[Dict[str, Any]] = None) -> None:
        """v4.12 微信读书选书工作台：导航同步、多选、右键单条操作并统一入队。"""
        from tkinter import messagebox
        tk, ttk = self.tk, self.ttk
        try:
            if self._category_selector_window is not None and self._category_selector_window.winfo_exists():
                self._remember_workspace_geometry("weread", self._category_selector_window)
                self._category_selector_window.destroy()
        except Exception:
            pass

        meta = meta or {}
        win = tk.Toplevel(self.root)
        self._category_selector_window = win
        win.title("微信读书榜单 / 分类选书 - %s" % page_title)
        self._apply_workspace_geometry("weread", win, "1380x800")
        fit_minsize(win, 1040, 620); win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", self._close_category_selector); _apply_window_icon(win)

        pane = ttk.Panedwindow(win, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=270, padding=(0, 0, 8, 0))
        frm = ttk.Frame(pane, padding=(10, 0, 0, 0))
        pane.add(nav, weight=0); pane.add(frm, weight=1)
        def nav_load(url, name):
            if self._open_cached_shortcut_result("weread", url, parent=win):
                return
            self._close_category_selector(); self._start_category_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "weread", current_url=page_url,
                                 current_title=page_title, on_load=nav_load)
        frm.columnconfigure(0, weight=1); frm.rowconfigure(2, weight=1)

        total_count = int(meta.get("total_count") or 0); complete = bool(meta.get("complete"))
        source = str(meta.get("source") or "")
        heading = "%s｜已加载 %d 本" % (page_title, len(books))
        if total_count: heading += " / 官方报告 %d 本" % total_count
        if source: heading += "｜%s" % source
        if not complete: heading += "（可能未完全加载）"
        diff = meta.get("diff") if isinstance(meta.get("diff"), dict) else {}
        added_keys = set(diff.get("added") or [])
        removed_rows = list(diff.get("removed") or [])
        up_map = diff.get("up") if isinstance(diff.get("up"), dict) else {}
        diff_note = ""
        if diff:
            when = time.strftime("%m-%d %H:%M", time.localtime(diff.get("prev_saved_at") or 0)) \
                if diff.get("prev_saved_at") else "上次"
            diff_note = ("较 %s：新上榜 %d 本，移出 %d 本" % (when, len(added_keys), len(removed_rows))
                         if (added_keys or removed_rows) else "较 %s：书目没有变化" % when)
        ttk.Label(frm, text=heading, font=("Microsoft YaHei UI", 14, "bold")).grid(row=0,column=0,sticky="w")
        sub = ttk.Frame(frm); sub.grid(row=1,column=0,sticky="ew",pady=(2,8))
        ttk.Label(sub, text=page_url).pack(side="left")
        if diff_note:
            ttk.Label(sub, text="｜" + diff_note, foreground="#1a7f37" if added_keys else "#555").pack(side="left", padx=(8,0))

        box=ttk.Frame(frm); box.grid(row=2,column=0,sticky="nsew"); box.columnconfigure(0,weight=1); box.rowconfigure(0,weight=1)
        cols=("rank","done","title","author","bookid","url")
        tree=ttk.Treeview(box,columns=cols,show="headings",selectmode="extended")
        for c,l in (("rank","序号"),("done","下载"),("title","书名"),("author","作者"),("bookid","bookId"),("url","Reader 地址")): tree.heading(c,text=l)
        tree.column("rank",width=60,stretch=False,anchor="center"); tree.column("done",width=70,stretch=False,anchor="center")
        tree.column("title",width=390); tree.column("author",width=190)
        tree.tag_configure("downloaded", foreground="#888888")
        tree.tag_configure("newentry", foreground="#1a7f37")     # v4.24：较上次新上榜
        downloaded = self._downloaded_book_ids()     # v4.21.1：已下载过的书标“已下载”并置灰
        tree.column("bookid",width=125,stretch=False); tree.column("url",width=300)
        vsb=ttk.Scrollbar(box,orient="vertical",command=tree.yview); hsb=ttk.Scrollbar(box,orient="horizontal",command=tree.xview)
        tree.configure(yscrollcommand=vsb.set,xscrollcommand=hsb.set); tree.grid(row=0,column=0,sticky="nsew"); vsb.grid(row=0,column=1,sticky="ns"); hsb.grid(row=1,column=0,sticky="ew")
        iid_to_index={}
        for idx,book in enumerate(books,1):
            iid="wr_%05d"%idx; iid_to_index[iid]=idx
            rank_value = str(book.get("rank") or idx)
            done = str(book.get("book_id") or "") in downloaded
            bkey = str(book.get("book_id") or "") or "title:" + str(book.get("title") or "")
            is_new = bkey in added_keys
            if is_new:
                rank_value += " 新"
            elif up_map.get(bkey):
                rank_value += " ↑%s" % up_map[bkey]
            tags = ("downloaded",) if done else (("newentry",) if is_new else ())
            tree.insert("","end",iid=iid,values=(rank_value,"✓ 已下载" if done else "",book.get("title",""),book.get("author",""),book.get("book_id",""),book.get("reader_url","")),
                        tags=tags)
        done_total = sum(1 for b in books if str(b.get("book_id") or "") in downloaded)

        status_var=tk.StringVar(); action_var=tk.StringVar(value="可在当前窗口多次选择并追加到统一下载队列。")
        def update_status(_e=None):
            sel=[iid_to_index[i] for i in tree.selection() if i in iid_to_index]
            sel_done=sum(1 for i in sel if str(books[i-1].get("book_id") or "") in downloaded)
            status_var.set("已选择 %d / %d 本%s%s" % (len(sel), len(books),
                           "｜其中已下载过 %d 本" % sel_done if sel_done else "",
                           "｜本榜已下载过 %d 本" % done_total if done_total else ""))
        update_status()
        tree.bind("<<TreeviewSelect>>",update_status)
        def ctrl_a(_e=None):
            tree.selection_set(tree.get_children("")); update_status(); return "break"
        tree.bind("<Control-a>",ctrl_a); tree.bind("<Control-A>",ctrl_a)

        # 右键以“当前多选集合”为操作对象。
        # 右键已选中的任意一行时保持其它选中项；右键未选中行时才切换为单选。
        context_iid = {"value": ""}
        context_menu = tk.Menu(win, tearoff=0)

        def current_context_books():
            iids = [iid for iid in tree.selection() if iid in iid_to_index]
            if not iids:
                iid = str(context_iid.get("value") or "")
                if iid in iid_to_index:
                    iids = [iid]
            indices = sorted({iid_to_index[iid] for iid in iids if iid in iid_to_index})
            return [books[idx - 1] for idx in indices if 1 <= idx <= len(books)]

        def enqueue_context_books():
            rows = current_context_books()
            if not rows:
                return
            refs = []
            title_map = {}
            invalid = 0
            for b in rows:
                bid = str(b.get("book_id") or "").strip()
                title = str(b.get("title") or "").strip()
                if not bid or not bid.isdigit():
                    invalid += 1
                    continue
                refs.append(bid)
                title_map[bid] = title
            if not refs:
                messagebox.showinfo("无法加入队列", "所选条目没有有效的数字 bookId。", parent=win)
                return
            source_name = "微信榜单/分类：%s" % page_title
            added = self._enqueue_download_refs(refs, source=source_name, title_map=title_map)
            added_n = len(added)
            skipped = max(0, len(refs) - added_n)
            msg = "右键批量入队：选择 %d 本，新增 %d 本，重复/已存在 %d 本" % (
                len(rows), added_n, skipped)
            if invalid:
                msg += "，无有效 bookId %d 本" % invalid
            action_var.set(msg)
            self._append_log("[category] %s，来源=%s。\n" % (msg, source_name))

        def open_context_weread_books():
            rows = current_context_books()
            if not rows:
                return
            urls = []
            for b in rows:
                bid = str(b.get("book_id") or "").strip()
                title = str(b.get("title") or "").strip()
                url = weread_book_detail_url(bid, str(b.get("reader_url") or ""))
                if not url and title:
                    url = ROOT + "/web/search/books?keyword=" + urllib.parse.quote(title)
                if url and url not in urls:
                    urls.append(url)
            if not urls:
                messagebox.showinfo("没有链接", "所选条目没有可用的微信读书网页地址。", parent=win)
                return
            if len(urls) > 10:
                if not messagebox.askyesno(
                        "打开多个网页",
                        "当前选择 %d 本，将在浏览器中打开 %d 个标签页。是否继续？" %
                        (len(rows), len(urls)), parent=win):
                    return
            try:
                import webbrowser
                opened = 0
                for url in urls:
                    if webbrowser.open_new_tab(url):
                        opened += 1
                    else:
                        # 某些浏览器返回 False 但实际上仍会打开；仍继续后续项目。
                        opened += 1
                action_var.set("已请求打开 %d 个微信读书书目页面。" % opened)
            except Exception as exc:
                messagebox.showerror("打开网页失败", str(exc), parent=win)

        def copy_context_titles():
            rows = current_context_books()
            if not rows:
                return
            titles = [str(b.get("title") or "").strip() for b in rows]
            titles = [x for x in titles if x]
            if not titles:
                return
            text_value = "\n".join(titles)
            self.root.clipboard_clear()
            self.root.clipboard_append(text_value)
            if len(titles) == 1:
                action_var.set("已复制书名：《%s》" % titles[0])
            else:
                action_var.set("已复制 %d 本书名（每行一本）。" % len(titles))

        context_menu.add_command(label="加入下载队列", command=enqueue_context_books)
        context_menu.add_command(label="打开微信读书书目页面", command=open_context_weread_books)
        context_menu.add_separator()
        context_menu.add_command(label="复制书名", command=copy_context_titles)

        def on_category_right_click(event):
            iid = tree.identify_row(event.y)
            if not iid or iid not in iid_to_index:
                return "break"
            current = set(tree.selection())
            tree.focus(iid)
            # Windows 常规列表习惯：右键当前多选中的项目，不破坏已有多选；
            # 右键一个未选择项目时，才把它变成唯一选择。
            if iid not in current:
                tree.selection_set(iid)
            context_iid["value"] = iid
            update_status()
            count = max(1, len([x for x in tree.selection() if x in iid_to_index]))
            try:
                context_menu.entryconfig(0, label="加入下载队列（%d 本）" % count)
                context_menu.entryconfig(1, label="打开微信读书页面（%d 本）" % count)
                context_menu.entryconfig(3, label="复制书名（%d 本）" % count)
            except Exception:
                pass
            try:
                context_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    context_menu.grab_release()
                except Exception:
                    pass
            return "break"

        tree.bind("<Button-3>", on_category_right_click)

        tools=ttk.Frame(frm); tools.grid(row=3,column=0,sticky="ew",pady=(8,0)); ttk.Label(tools,textvariable=status_var,font=("Microsoft YaHei UI",10,"bold")).pack(side="left")
        ttk.Button(tools,text="全选",command=lambda:ctrl_a()).pack(side="left",padx=(12,4))
        ttk.Button(tools,text="全不选",command=lambda:(tree.selection_remove(tree.get_children("")),update_status())).pack(side="left",padx=4)
        def invert():
            cur=set(tree.selection()); all_iids=list(tree.get_children("")); tree.selection_set([x for x in all_iids if x not in cur]); update_status()
        ttk.Button(tools,text="反选",command=invert).pack(side="left",padx=4)
        if added_keys:
            new_iids = [iid for iid, idx in iid_to_index.items()
                        if (str(books[idx-1].get("book_id") or "") or "title:" + str(books[idx-1].get("title") or "")) in added_keys]
            def select_new():
                tree.selection_set(new_iids)
                if new_iids: tree.see(new_iids[0])
                update_status()
            ttk.Button(tools,text="选中新上榜（%d）" % len(new_iids),command=select_new).pack(side="left",padx=4)
            self._category_select_new = select_new
        if removed_rows:
            def show_removed():
                lines = ["《%s》（原第 %s 名）" % (r.get("title") or r.get("book_id"), r.get("rank")) for r in removed_rows[:60]]
                if len(removed_rows) > 60: lines.append("……另 %d 本" % (len(removed_rows) - 60))
                messagebox.showinfo("移出的书", "较上次移出榜单的 %d 本：\n\n%s" % (len(removed_rows), "\n".join(lines)), parent=win)
            ttk.Button(tools,text="移出的 %d 本…" % len(removed_rows),command=show_removed).pack(side="left",padx=4)
        ttk.Label(tools,text="支持 Ctrl 多选 / Shift 连选 / Ctrl+A").pack(side="left",padx=(12,0))

        range_box=ttk.Frame(frm); range_box.grid(row=4,column=0,sticky="ew",pady=(7,0)); ttk.Label(range_box,text="按序号范围：").pack(side="left")
        range_var=tk.StringVar(); range_entry=ttk.Entry(range_box,textvariable=range_var,width=30); range_entry.pack(side="left",padx=(4,6)); ttk.Label(range_box,text="例：1-50,70-90,105").pack(side="left")
        def select_range():
            indices,invalid=_parse_index_ranges(range_var.get(),len(books))
            if not indices: messagebox.showwarning("范围无效","没有解析到有效序号。",parent=win); return
            tree.selection_set(["wr_%05d"%i for i in indices if "wr_%05d"%i in iid_to_index]); update_status()
            if invalid: messagebox.showinfo("部分范围不可用","以下片段无效或超出范围：\n%s"%"、".join(invalid[:15]),parent=win)
        ttk.Button(range_box,text="按范围选择",command=select_range).pack(side="left",padx=(8,0)); range_entry.bind("<Return>",lambda _e:select_range())

        bottom=ttk.Frame(frm); bottom.grid(row=5,column=0,sticky="ew",pady=(10,0)); bottom.columnconfigure(0,weight=1)
        ttk.Label(bottom,textvariable=action_var).grid(row=0,column=0,sticky="w")
        stop_reason=str(meta.get("stop_reason") or "")
        if stop_reason and not complete: action_var.set("当前结果可能未完全加载：%s"%stop_reason)

        def selected_payload():
            indices=sorted(iid_to_index[i] for i in tree.selection() if i in iid_to_index)
            refs=[]; title_map={}
            for i in indices:
                b=books[i-1]; bid=str(b.get("book_id") or "")
                if bid and bid.isdigit(): refs.append(bid); title_map[bid]=str(b.get("title") or "")
            return indices,refs,title_map
        def enqueue(start_now=False):
            indices,refs,title_map=selected_payload()
            if not refs: messagebox.showwarning("尚未选择","请先选择至少一本可下载书籍。",parent=win); return
            source_name="微信榜单/分类：%s"%page_title
            added=self._enqueue_download_refs(refs,source=source_name,title_map=title_map)
            skipped=max(0,len(set(refs))-len(added))
            action_var.set("本次选择 %d 本：新增 %d，本已存在/重复跳过 %d；窗口保持打开。"%(len(set(refs)),len(added),skipped))
            self._append_log("[category] %s：选择 %d，本次新增 %d，重复/已存在 %d。\n"%(page_title,len(set(refs)),len(added),skipped))
            if start_now:
                if self.worker and self.worker.is_alive(): action_var.set(action_var.get()+" 当前已有任务运行，新任务已保留在队列。")
                else: self._start_persistent_queue(source=source_name)
        def save_result():
            try:
                save_meta=dict(meta or {})
                save_meta["category_result_version"] = CATEGORY_RESULT_VERSION
                path=self.saved_results.save("weread_category",page_url,page_title,books,meta=save_meta)
                action_var.set("结果已保存：%s"%os.path.basename(path)); self._append_log("[results] 已保存微信榜单/分类结果：%s\n"%path)
                messagebox.showinfo("已保存","当前榜单/分类结果已保存，可从主界面“已保存结果…”再次打开。",parent=win)
            except Exception as exc: messagebox.showerror("保存失败",str(exc),parent=win)
        btns=ttk.Frame(bottom); btns.grid(row=0,column=1,sticky="e")
        ttk.Button(btns,text="保存结果",command=save_result).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="加入并开始下载",command=lambda:enqueue(True)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="将选中书籍加入队列",command=lambda:enqueue(False)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="关闭",command=self._close_category_selector).pack(side="left")

    # ── 事件处理器（由 app._poll_queue 分发）──
    def _evt_category_progress(self, payload) -> None:
        loaded = int(payload.get("loaded") or 0)
        page_no = int(payload.get("page") or 0)
        total = int(payload.get("total") or 0)
        if not self._download_running():
            if total:
                self._side_status("分类页动态加载 · %d/%d 本" % (loaded, total))
                self._set_side_task("category", "正在加载分类/榜单：第 %d 页 · %d/%d 本" % (page_no, loaded, total))
            else:
                self._side_status("分类页动态加载 · 已加载 %d 本" % loaded)
                self._set_side_task("category", "正在加载分类/榜单：第 %d 页 · 已加载 %d 本" % (page_no, loaded))

    def _evt_category_books(self, payload) -> None:
        books = payload.get("books") or []
        page_title = str(payload.get("title") or "微信读书分类页")
        page_url = str(payload.get("url") or "")
        meta = dict(payload.get("meta") or {})
        # v4.24：和上次保存的同一榜单比较，标出新上榜 / 移出的书
        try:
            prev_path = self.saved_results._path("weread_category", page_url)
            if page_url and os.path.isfile(prev_path):
                prev = self.saved_results.load(prev_path)
                prev_books = list(prev.get("data") or [])
                if prev_books:
                    diff = category_diff(prev_books, books)
                    diff["prev_saved_at"] = int(prev.get("saved_at") or 0)
                    meta["diff"] = diff
                    self._log_category_diff(page_title, books, diff)
        except Exception as exc:
            self._append_log("[category] 与上次结果比较失败（不影响使用）：%s\n" % exc)
        try:
            saved_path = self.saved_results.save(
                "weread_category", page_url, page_title, books, meta=meta)
            self._append_log("[results] 已自动保存微信榜单/分类结果：%s。\n" % saved_path)
        except Exception as exc:
            self._append_log("[results] 自动保存微信榜单结果失败：%s\n" % exc)
        cb = getattr(self, "_saved_results_refresh", None)
        if callable(cb):
            try:
                cb()
            except Exception:
                pass
        self._append_log("[category] 解析完成：%s，共加载 %d 本可下载书籍。来源：%s。\n" % (
            page_title, len(books), meta.get("source") or "未知"))
        if meta.get("total_count"):
            self._append_log("[category] 官方 totalCount=%s；分页 %s 页；停止原因：%s。\n" % (
                meta.get("total_count"), meta.get("pages"), meta.get("stop_reason") or "—"))
        if not self._download_running():
            self._side_status("分类页解析完成 · %d 本" % len(books))
            self._set_side_task("category", "分类页：%s（%d 本，等待选择）" % (page_title, len(books)), done=True)
        if str(meta.get("open_origin") or "") != "saved_update":
            self._show_category_selector(page_url, page_title, books, meta)
        else:
            self._append_log("[results] 已在后台更新保存的微信书榜/分类；右侧预览已刷新。\n")

    def _log_category_diff(self, page_title: str, books, diff) -> None:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(diff.get("prev_saved_at") or 0)) \
            if diff.get("prev_saved_at") else "上次"
        added, removed = diff.get("added") or [], diff.get("removed") or []
        if not added and not removed:
            self._append_log("[category] %s：与 %s 的结果相比书目没有变化（%d 本）。\n" % (page_title, when, len(books)))
            return
        self._append_log("[category] %s：与 %s 相比，新上榜 %d 本，移出 %d 本。\n" % (
            page_title, when, len(added), len(removed)))
        by_key = {}
        for b in books:
            by_key.setdefault(str(b.get("book_id") or "") or "title:" + str(b.get("title") or ""), b)
        for k in added[:30]:
            b = by_key.get(k) or {}
            self._append_log("    + 《%s》 %s\n" % (b.get("title") or k, b.get("author") or ""))
        if len(added) > 30:
            self._append_log("    + ……另 %d 本\n" % (len(added) - 30))
        for r in removed[:30]:
            self._append_log("    − 《%s》（原第 %s 名）\n" % (r.get("title") or r.get("book_id"), r.get("rank")))
        if len(removed) > 30:
            self._append_log("    − ……另 %d 本\n" % (len(removed) - 30))

    def _evt_category_error(self, payload) -> None:
        if not self._download_running():
            self._side_status("分类页解析失败")
            self._set_side_task("category", "分类页解析失败", done=True)
        self._append_log("[category] 解析失败：%s\n" % payload)
        try:
            from tkinter import messagebox
            messagebox.showerror("分类页解析失败", str(payload).split("\n\n", 1)[0], parent=self.root)
        except Exception:
            pass

    def _evt_category_cancelled(self, payload) -> None:
        if not self._download_running():
            self._side_status("分类页解析已停止")
            self._set_side_task("category", "分类页解析已停止", done=True)
        self._append_log("[category] 用户已停止分类页解析。\n")

    def _evt_category_done(self, payload) -> None:
        self._finish_aux_thread("category")
