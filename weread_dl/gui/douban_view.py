# -*- coding: utf-8 -*-
"""GUI：豆瓣书单匹配工作区。"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

from ..client import WeReadClient
from ..config import ROOT
from ..control import _check_gui_cancel, _clear_gui_thread_control, _set_gui_thread_control
from ..errors import AuthError, ParseError, PermissionDeniedError, SearchServiceError
from ..inputs import _parse_index_ranges
from ..protocol import weread_book_detail_url, weread_e
from ..sources.douban import DOUBAN_MATCH_PROFILES, DOUBAN_MATCH_VERSION, READABILITY_VERSION, _collection_item_candidates, _douban_collection_item_to_book, _douban_list_kind, _douban_match_profile_label, _extract_douban_subject_books, _match_one_douban_book, _normalize_douban_booklist_url, _normalize_douban_match_options
from ..sources.search import _weread_search_candidates
from ..sources.textmatch import _normalize_match_text
from ..sources.web import DoubanBlockedError, _external_request, _strip_html_text
from .platform import fit_geometry, fit_minsize, _apply_window_icon

class DoubanMixin:

    def _open_douban_workspace(self, message: str = "") -> None:
        """输入框为空或不匹配时，直接打开豆瓣书单匹配工作区。"""
        tk, ttk = self.tk, self.ttk
        try:
            if self._douban_selector_window is not None and self._douban_selector_window.winfo_exists():
                self._douban_selector_window.destroy()
        except Exception:
            pass
        win = tk.Toplevel(self.root); self._douban_selector_window = win
        win.title("豆瓣书单 → 微信读书匹配")
        self._apply_workspace_geometry("douban", win, "1180x760")
        fit_minsize(win, 900, 600); win.transient(self.root); _apply_window_icon(win)
        win.protocol("WM_DELETE_WINDOW", lambda: self._close_douban_selector(force=True))
        pane = ttk.Panedwindow(win, orient="horizontal"); pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=260, padding=(0, 0, 8, 0)); right = ttk.Frame(pane, padding=(12, 20))
        pane.add(nav, weight=0); pane.add(right, weight=1)
        def load(url, name):
            if self._open_cached_shortcut_result("douban", url, parent=win):
                return
            self._close_douban_selector(force=True)
            self._start_douban_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "douban", on_load=load)
        ttk.Label(right, text="从左侧选择豆瓣书单",
                  font=("Microsoft YaHei UI", 18, "bold")).pack(anchor="w", pady=(40, 10))
        ttk.Label(right, text=(message or "无需先输入链接。点击左侧豆瓣书单即可解析并调用已有缓存/重新匹配；也可添加自己的豆瓣书单。"),
                  wraplength=700).pack(anchor="w")

    def _request_close_douban_selector(self, source_url: str, page_title: str,
                                       open_origin: str = "") -> None:
        """输入链接打开且尚未固定时，关闭前按三选项询问是否固定。"""
        from tkinter import messagebox
        url = _normalize_douban_booklist_url(source_url)
        if (open_origin == "input" and url and not self.booklist_shortcuts.is_fixed("douban", url)):
            ans = messagebox.askyesnocancel(
                "固定当前书单",
                "当前豆瓣书单尚未固定到左侧。\n\n是否将当前书单保存到左侧固定书单？\n\n"
                "是：保存并退出\n否：不保存并退出\n取消：返回当前界面",
                parent=getattr(self, "_douban_selector_window", None) or self.root)
            if ans is None:
                return
            if ans is True:
                if not self._save_shortcut_interactive(
                        "douban", getattr(self, "_douban_selector_window", None) or self.root,
                        current_url=url, current_title=page_title):
                    return
        self._close_douban_selector(force=True)

    # ------------------------------------------------------ 豆瓣书单匹配 v4.4
    def _douban_button_action(self) -> None:
        from tkinter import messagebox
        raw = self.book_var.get().strip()
        if not raw:
            self._open_douban_workspace()
            return
        url = _normalize_douban_booklist_url(raw)
        if not url:
            messagebox.showwarning(
                "不是豆瓣书单链接",
                "当前输入无法识别为支持的豆瓣书单。仍可在左侧内置/自定义书单中选择。",
                parent=self.root)
            self._open_douban_workspace("当前输入不是支持的豆瓣书单链接；请从左侧选择，或添加自己的豆瓣书单。")
            return
        self._start_douban_fetch(url, origin="input")

    def _get_douban_match_options(self) -> Dict[str, Any]:
        return _normalize_douban_match_options({
            "mode": getattr(self, "douban_match_mode", "balanced"),
            "enforce_author": getattr(self, "douban_enforce_author", True),
            "enforce_publisher": getattr(self, "douban_enforce_publisher", False),
        })

    def _apply_douban_match_options(self, options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        opt = _normalize_douban_match_options(options)
        self.douban_match_mode = str(opt.get("mode") or "balanced")
        self.douban_enforce_author = bool(opt.get("enforce_author"))
        self.douban_enforce_publisher = bool(opt.get("enforce_publisher"))
        self._save_settings()
        return opt

    def _run_douban_match_loop(self, books: List[Dict[str, Any]],
                               match_options: Optional[Dict[str, Any]] = None,
                               cookie_path: str = "", renew_cookie: bool = True) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
        """按给定策略匹配一组豆瓣书目；后台线程不直接读取 Tk 变量。"""
        opt = _normalize_douban_match_options(match_options)
        cookie_path = str(cookie_path or "").strip()
        client = WeReadClient(cookie_path if cookie_path and os.path.isfile(cookie_path) else None, None)
        # 可读性探测尽量使用现有登录态；匹配开始前可选续期。
        if cookie_path and os.path.isfile(cookie_path) and bool(renew_cookie):
            try:
                if client.renew():
                    self.queue.put(("log", "[douban] 可读性校验 Cookie 续期成功。\n"))
                else:
                    self.queue.put(("log", "[douban] Cookie 续期未返回成功，继续使用现有登录态。\n"))
            except Exception as exc:
                self.queue.put(("log", "[douban] Cookie 续期失败，继续使用现有登录态：%s\n" % str(exc)[:140]))
        results: List[Dict[str, Any]] = []
        matched = review = not_found = search_error = empty_books = 0
        total_books = len(books)
        consecutive_search_errors = 0
        consecutive_empty_searches = 0
        for idx, book in enumerate(books, 1):
            _check_gui_cancel()
            self.queue.put(("douban_progress", {
                "stage": "match", "current": idx, "total": total_books,
                "title": book.get("title", ""), "matched": matched,
                "review": review, "not_found": not_found, "search_error": search_error,
                "empty_books": empty_books, "mode": opt.get("mode"),
            }))
            try:
                if book.get("manual"):
                    result = dict(book)        # 人工决定过：不再自动匹配
                else:
                    result = _match_one_douban_book(client, book, opt)
                consecutive_search_errors = 0
            except (AuthError, PermissionDeniedError):
                raise
            except SearchServiceError as exc:
                consecutive_search_errors += 1
                self.queue.put(("log",
                    "[douban] ✗ 微信读书搜索系统异常 %d/3：《%s》— %s\n" %
                    (consecutive_search_errors, book.get("title", ""), str(exc)[:220])))
                if consecutive_search_errors >= 3:
                    raise SearchServiceError(
                        "微信读书搜索连续 3 本发生系统错误，已停止本轮匹配。"
                        "这不是‘书籍不存在’，而是搜索接口/网络异常。最后错误：%s" % str(exc))
                result = dict(book)
                result.update({
                    "match_status": "search_error", "match_label": "搜索异常", "match_score": 0.0,
                    "weread_book_id": "", "weread_title": "", "weread_author": "",
                    "match_note": str(exc)[:220], "candidates": [],
                })
            except Exception as exc:
                result = dict(book)
                result.update({
                    "match_status": "search_error", "match_label": "搜索异常", "match_score": 0.0,
                    "weread_book_id": "", "weread_title": "", "weread_author": "",
                    "match_note": "程序异常：%s" % str(exc)[:180], "candidates": [],
                })

            status = result.get("match_status")
            if status == "matched":
                matched += 1
            elif status == "review":
                review += 1
            elif status == "not_found":
                not_found += 1
                if str(result.get("readability") or "") == "empty" or "空书" in str(result.get("match_label") or ""):
                    empty_books += 1
            else:
                search_error += 1

            if status == "not_found" and not result.get("candidates"):
                consecutive_empty_searches += 1
            else:
                consecutive_empty_searches = 0
            if total_books >= 20 and consecutive_empty_searches >= 5:
                health = _weread_search_candidates(client, "三体", limit=3)
                if not health:
                    raise SearchServiceError(
                        "连续 5 本搜索均无任何微信读书候选，且健康检查‘三体’也返回空结果。"
                        "判定为微信读书搜索通道异常，已停止匹配，避免把整份书单误报为‘未找到’。")
                self.queue.put(("log",
                    "[douban] 搜索健康检查正常（‘三体’有候选）；前 5 本可能确实未收录，继续匹配。\n"))
                consecutive_empty_searches = 0
            results.append(result)
            time.sleep(0.12)
        return results, {
            "total": total_books, "matched": matched, "review": review,
            "not_found": not_found, "search_error": search_error,
            "empty_books": empty_books,
            "readability_version": READABILITY_VERSION,
            "match_algorithm_version": DOUBAN_MATCH_VERSION,
        }

    def _downloaded_book_ids(self) -> set:
        """已经下载完成过的 bookId（已下载书库 + 下载队列里“已完成”的 + 下载历史里成功的）。"""
        ids = set(str(r.get("book_id")) for r in self.download_tasks.items if r.get("status") == "completed")
        try:
            for h in self.download_history.items:
                if str(h.get("status") or "") in ("completed", "成功", "success") or h.get("code") in (0, "0"):
                    ids.add(str(h.get("book_id") or ""))
        except Exception:
            pass
        ids |= set(getattr(self, "downloaded_library_ids", set()) or set())   # v4.22：已下载书库
        ids.discard("")
        return ids

    @staticmethod
    def _douban_base_rows(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        keys = ("rank", "douban_id", "douban_url", "title", "author", "publisher", "isbn")
        out = []
        for row in rows:
            if row.get("manual"):
                out.append(dict(row))          # v4.21：人工确认/否决过的结果原样保留，重新匹配不覆盖
            else:
                out.append({k: row.get(k, "") for k in keys})
        return out

    def _start_douban_rematch(self, source_url: str, page_title: str,
                              rows: List[Dict[str, Any]], match_options: Dict[str, Any],
                              meta: Optional[Dict[str, Any]] = None) -> None:
        from tkinter import messagebox
        if self._aux_running("douban"):
            messagebox.showinfo("正在匹配", "已有豆瓣匹配任务在后台运行，请稍候。", parent=self.root)
            return
        opt = self._apply_douban_match_options(match_options)
        books = self._douban_base_rows(rows)
        if not books:
            return
        if not self._download_running():
            self._side_progress(0)
            self._side_status("正在重新匹配豆瓣书单…")
            self._set_side_task("douban", "重新匹配：%s（%s）" % (page_title, _douban_match_profile_label(opt.get("mode", "balanced"))))
            self._set_side_task("douban", stats="匹配统计：—")
        self._append_log("\n[douban] 后台重新匹配 %d 本；策略：%s。正文下载可继续。\n" % (
            len(books), _douban_match_profile_label(opt.get("mode", "balanced"))))
        cookie_path = str(self.cookie_var.get() or "").strip()
        renew_cookie = not bool(self.no_renew_var.get())
        self._start_aux_thread(
            "douban", self._worker_rematch_douban,
            args=(source_url, page_title, books, opt, dict(meta or {}), cookie_path, renew_cookie))

    def _worker_rematch_douban(self, source_url: str, page_title: str,
                               books: List[Dict[str, Any]], match_options: Dict[str, Any],
                               meta: Dict[str, Any], cookie_path: str = "",
                               renew_cookie: bool = True) -> None:
        import traceback
        _set_gui_thread_control(None, None, None)
        try:
            results, stats = self._run_douban_match_loop(
                books, match_options, cookie_path=cookie_path, renew_cookie=renew_cookie)
            out_meta = dict(meta or {})
            out_meta.update(stats)
            out_meta["rematched"] = True
            out_meta["readability_version"] = READABILITY_VERSION
            out_meta["match_algorithm_version"] = DOUBAN_MATCH_VERSION
            out_meta["match_mode"] = str(match_options.get("mode") or "balanced")
            self.queue.put(("douban_match_results", {
                "url": source_url, "title": page_title, "results": results,
                "meta": out_meta, "match_options": match_options,
            }))
        except KeyboardInterrupt:
            self.queue.put(("douban_cancelled", None))
        except Exception as exc:
            self.queue.put(("douban_error", "%s\n\n%s" % (exc, traceback.format_exc(limit=3))))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("douban_done", None))

    def _start_douban_fetch(self, url: str, origin: str = "input") -> None:
        """读取豆瓣书单并逐本匹配微信读书，完成后弹出选择器。"""
        if self._aux_running("douban"):
            return
        url = _normalize_douban_booklist_url(url)
        if not url:
            return
        cookie = self.cookie_var.get().strip()
        if not (cookie and os.path.isfile(cookie)):
            cookie = ""
        if not self._download_running():
            self._side_progress(0)
            self._side_status("正在读取豆瓣书单…")
            self._set_side_task("douban", "正在读取豆瓣书单：%s" % url)
            self._set_side_task("douban", stats="匹配统计：—")
        self._append_log("\n" + "=" * 72 + "\n")
        self._append_log("[douban] 后台读取并匹配：%s；正文下载可继续。\n" % url)
        match_options = self._get_douban_match_options()
        renew_cookie = not bool(self.no_renew_var.get())
        self._start_aux_thread(
            "douban", self._worker_fetch_douban_match,
            args=(url, cookie, match_options, origin, renew_cookie))

    def _worker_fetch_douban_match(self, url: str, cookie_file: str,
                                   match_options: Optional[Dict[str, Any]] = None,
                                   open_origin: str = "input",
                                   renew_cookie: bool = True) -> None:
        import traceback
        _set_gui_thread_control(None, None, None)
        try:
            kind, key = _douban_list_kind(url)
            if not kind:
                raise ParseError("不支持的豆瓣书单链接")
            books: List[Dict[str, str]] = []
            seen_ids = set()
            page_title = "豆瓣书单"
            pages_loaded = 0
            incomplete_note = ""
            expected_total = 0

            if kind in ("series", "doulist"):
                current_url = url
                visited = set()
                for page_no in range(1, 101):
                    _check_gui_cancel()
                    if not current_url or current_url in visited:
                        break
                    visited.add(current_url)
                    try:
                        raw = _external_request(current_url, referer=url)
                    except DoubanBlockedError as exc:
                        if not books:
                            raise
                        incomplete_note = "豆瓣在第 %d 页要求验证，只读取到前 %d 本：%s" % (page_no, len(books), exc)
                        break
                    page_html = raw.decode("utf-8", "replace")
                    if page_no == 1:
                        m_total = re.search(r"共\s*(\d{1,5})\s*(?:本|册|部|条|项)", _strip_html_text(page_html))
                        if m_total:
                            expected_total = int(m_total.group(1))
                    title_here, page_books, next_url = _extract_douban_subject_books(
                        page_html, current_url, start_rank=len(books) + 1)
                    if page_no == 1 and title_here:
                        page_title = title_here
                    added = 0
                    for book in page_books:
                        sid = str(book.get("douban_id") or "")
                        dedupe_key = sid or _normalize_match_text(book.get("title", ""))
                        if not dedupe_key or dedupe_key in seen_ids:
                            continue
                        seen_ids.add(dedupe_key)
                        book = dict(book)
                        book["rank"] = str(len(books) + 1)
                        books.append(book)
                        added += 1
                    pages_loaded += 1
                    self.queue.put(("douban_progress", {
                        "stage": "parse", "page": page_no, "loaded": len(books),
                        "message": "豆瓣第 %d 页：新增 %d，本次累计 %d" % (page_no, added, len(books)),
                    }))
                    self.queue.put(("log", "[douban] 第 %d 页：新增 %d 本，累计 %d 本。\n" % (
                        page_no, added, len(books))))
                    if not next_url or next_url in visited or added == 0:
                        break
                    current_url = next_url
                    time.sleep(0.18)
            else:
                # m.douban.com 的榜单/热门页本身是前端壳，数据来自 subject_collection API。
                page_title = key
                try:
                    shell = _external_request(url, referer="https://m.douban.com/")
                    tm = re.search(r"(?is)<title[^>]*>(.*?)</title>", shell.decode("utf-8", "replace"))
                    if tm and _strip_html_text(tm.group(1)):
                        page_title = _strip_html_text(tm.group(1))
                except Exception:
                    pass
                start = 0
                count = 50
                for page_no in range(1, 101):
                    _check_gui_cancel()
                    api = (
                        "https://m.douban.com/rexxar/api/v2/subject_collection/%s/items?"
                        "start=%d&count=%d&items_only=1&for_mobile=1"
                    ) % (urllib.parse.quote(key, safe=""), start, count)
                    try:
                        raw = _external_request(api, referer=url, accept="application/json,text/plain,*/*")
                    except DoubanBlockedError as exc:
                        if not books:
                            raise
                        incomplete_note = "豆瓣在第 %d 页要求验证，只读取到前 %d 本：%s" % (page_no, len(books), exc)
                        break
                    try:
                        payload = json.loads(raw.decode("utf-8", "replace"))
                    except Exception as exc:
                        raise ParseError("豆瓣榜单 API 返回了无效 JSON") from exc
                    raw_items = _collection_item_candidates(payload)
                    if not raw_items:
                        break
                    added = 0
                    for item in raw_items:
                        book = _douban_collection_item_to_book(item, len(books) + 1)
                        if not book:
                            continue
                        sid = str(book.get("douban_id") or "")
                        dedupe_key = sid or _normalize_match_text(book.get("title", ""))
                        if not dedupe_key or dedupe_key in seen_ids:
                            continue
                        seen_ids.add(dedupe_key)
                        book["rank"] = str(len(books) + 1)
                        books.append(book)
                        added += 1
                    pages_loaded += 1
                    self.queue.put(("douban_progress", {
                        "stage": "parse", "page": page_no, "loaded": len(books),
                        "message": "豆瓣动态榜单第 %d 页：新增 %d，累计 %d" % (page_no, added, len(books)),
                    }))
                    start += len(raw_items)
                    total = 0
                    if isinstance(payload, dict):
                        total = int(payload.get("total") or 0)
                        sc = payload.get("subject_collection")
                        if isinstance(sc, dict):
                            total = max(total, int(sc.get("total") or sc.get("subject_count") or 0))
                    if total:
                        expected_total = total
                    if total and start >= total:
                        break
                    if len(raw_items) < count or added == 0:
                        break
                    time.sleep(0.18)

            if not books:
                raise ParseError("豆瓣页面没有解析到图书。页面结构可能已变化，或豆瓣限制了当前访问。")
            # v4.20：读取不完整时明确说出来（以前遇到验证页或翻页上限会悄悄停在中途）
            if not incomplete_note and expected_total and len(books) < expected_total * 0.95:
                incomplete_note = "豆瓣显示共 %d 本，只读取到 %d 本（可能有下架/重复条目，或翻页受限）" % (
                    expected_total, len(books))
            if incomplete_note:
                self.queue.put(("log", "[douban] ⚠ 书单不完整：%s\n" % incomplete_note))

            match_options = _normalize_douban_match_options(match_options)
            self.queue.put(("log", "[douban] 书单解析完成：%s，共 %d 本；开始逐本匹配微信读书。策略：%s。\n" % (
                page_title, len(books), _douban_match_profile_label(match_options.get("mode", "balanced")))))
            results, stats = self._run_douban_match_loop(
                books, match_options, cookie_path=cookie_file, renew_cookie=renew_cookie)
            out_meta = {
                "kind": kind, "key": key, "pages": pages_loaded, "incomplete": incomplete_note,
                "total": stats.get("total", len(books)), "matched": stats.get("matched", 0),
                "review": stats.get("review", 0), "not_found": stats.get("not_found", 0),
                "search_error": stats.get("search_error", 0),
                "empty_books": stats.get("empty_books", 0),
                "readability_version": READABILITY_VERSION,
                "match_algorithm_version": DOUBAN_MATCH_VERSION,
                "match_mode": str(match_options.get("mode") or "balanced"),
                "open_origin": str(open_origin or ""),
            }
            self.queue.put(("douban_match_results", {
                "url": url, "title": page_title, "results": results,
                "meta": out_meta, "match_options": match_options,
            }))
        except KeyboardInterrupt:
            self.queue.put(("douban_cancelled", None))
        except Exception as exc:
            self.queue.put(("douban_error", "%s\n\n%s" % (exc, traceback.format_exc(limit=3))))
        finally:
            _clear_gui_thread_control()
            self.queue.put(("douban_done", None))

    def _close_douban_selector(self, force: bool = True) -> None:
        win = getattr(self, "_douban_selector_window", None)
        self._douban_selector_window = None
        try:
            if win is not None and win.winfo_exists():
                self._remember_workspace_geometry("douban", win)
                win.destroy()
        except Exception:
            pass

    def _show_douban_match_selector(self, source_url: str, page_title: str,
                                    results: List[Dict[str, Any]], meta: Optional[Dict[str, Any]] = None,
                                    match_options: Optional[Dict[str, Any]] = None) -> None:
        """豆瓣→微信读书匹配工作台：筛选、导出、分批入队、保存与重新匹配。"""
        from tkinter import messagebox, filedialog
        tk, ttk = self.tk, self.ttk
        try:
            if self._douban_selector_window is not None and self._douban_selector_window.winfo_exists():
                self._remember_workspace_geometry("douban", self._douban_selector_window)
                self._douban_selector_window.destroy()
        except Exception:
            pass
        meta = meta or {}
        open_origin = str(meta.get("open_origin") or "saved")
        win = tk.Toplevel(self.root)
        self._douban_selector_window = win
        win.title("豆瓣书单 → 微信读书匹配 - %s" % page_title)
        self._apply_workspace_geometry("douban", win, "1500x860")
        fit_minsize(win, 1120, 680)
        win.transient(self.root)
        win.protocol("WM_DELETE_WINDOW", lambda: self._request_close_douban_selector(source_url, page_title, open_origin))
        _apply_window_icon(win)

        pane = ttk.Panedwindow(win, orient="horizontal")
        pane.pack(fill="both", expand=True, padx=10, pady=10)
        nav = ttk.Frame(pane, width=270, padding=(0, 0, 8, 0))
        frm = ttk.Frame(pane, padding=(10, 0, 0, 0))
        pane.add(nav, weight=0); pane.add(frm, weight=1)
        def nav_load(url, name):
            if self._open_cached_shortcut_result("douban", url, parent=win):
                return
            self._close_douban_selector(force=True)
            self._start_douban_fetch(url, origin="sidebar")
        self._build_shortcut_nav(nav, "douban", current_url=source_url, current_title=page_title, on_load=nav_load)
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(3, weight=1)
        ttk.Label(frm, text="豆瓣书单：%s" % page_title,
                  font=("Microsoft YaHei UI", 14, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(frm, text=source_url).grid(row=1, column=0, sticky="w", pady=(2, 6))

        # ---------- 匹配策略 -------------------------------------------------
        opt = _normalize_douban_match_options(match_options or self._get_douban_match_options())
        active_options = dict(opt)  # 当前表格真正使用的匹配策略；界面修改只有重新匹配后才生效。
        mode_to_label = {k: str(v.get("label") or k) for k, v in DOUBAN_MATCH_PROFILES.items()}
        label_to_mode = {v: k for k, v in mode_to_label.items()}
        strategy_var = tk.StringVar(value=mode_to_label.get(str(opt.get("mode")), mode_to_label["balanced"]))
        enforce_author_var = tk.BooleanVar(value=bool(opt.get("enforce_author")))
        enforce_publisher_var = tk.BooleanVar(value=bool(opt.get("enforce_publisher")))
        strategy_desc_var = tk.StringVar()
        match_box = ttk.LabelFrame(frm, text="匹配选项（可修改后重新匹配）", padding=7)
        match_box.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        ttk.Label(match_box, text="策略").pack(side="left")
        strategy_box = ttk.Combobox(
            match_box, textvariable=strategy_var, state="readonly", width=12,
            values=tuple(mode_to_label.values()))
        strategy_box.pack(side="left", padx=(5, 10))
        author_check = ttk.Checkbutton(match_box, text="作者/译者冲突时不自动匹配",
                                       variable=enforce_author_var)
        author_check.pack(side="left", padx=(0, 10))
        publisher_check = ttk.Checkbutton(match_box, text="出版社冲突时不自动匹配",
                                          variable=enforce_publisher_var)
        publisher_check.pack(side="left", padx=(0, 10))
        ttk.Label(match_box, textvariable=strategy_desc_var).pack(side="left", padx=(4, 8))

        def current_options() -> Dict[str, Any]:
            mode = label_to_mode.get(strategy_var.get(), "balanced")
            return _normalize_douban_match_options({
                "mode": mode,
                "enforce_author": bool(enforce_author_var.get()),
                "enforce_publisher": bool(enforce_publisher_var.get()),
            })

        def update_strategy_defaults(_event=None):
            mode = label_to_mode.get(strategy_var.get(), "balanced")
            profile = DOUBAN_MATCH_PROFILES[mode]
            if _event is not None:
                enforce_author_var.set(bool(profile.get("enforce_author")))
                enforce_publisher_var.set(bool(profile.get("enforce_publisher")))
            strategy_desc_var.set(str(profile.get("description") or ""))
        strategy_box.bind("<<ComboboxSelected>>", update_strategy_defaults)
        update_strategy_defaults()

        # ---------- 结果表 ---------------------------------------------------
        tree_box = ttk.Frame(frm)
        tree_box.grid(row=3, column=0, sticky="nsew")
        tree_box.columnconfigure(0, weight=1); tree_box.rowconfigure(0, weight=1)
        cols = ("checked","rank","status","readability","dtitle","dauthor","wtitle","wauthor","bookid","score")
        tree = ttk.Treeview(tree_box, columns=cols, show="headings", selectmode="browse")
        labels = {
            "checked":"选择", "rank":"序号", "status":"匹配状态", "readability":"正文",
            "dtitle":"豆瓣书名", "dauthor":"豆瓣作者", "wtitle":"微信读书书名", "wauthor":"微信读书作者",
            "bookid":"bookId", "score":"匹配分",
        }
        for c in cols: tree.heading(c, text=labels[c])
        tree.column("checked",width=52,stretch=False,anchor="center"); tree.column("rank",width=55,stretch=False,anchor="center")
        tree.column("status",width=105,stretch=False,anchor="center"); tree.column("readability",width=72,stretch=False,anchor="center"); tree.column("dtitle",width=270); tree.column("dauthor",width=170)
        tree.column("wtitle",width=290); tree.column("wauthor",width=180); tree.column("bookid",width=120,stretch=False)
        tree.column("score",width=72,stretch=False,anchor="center")
        vsb=ttk.Scrollbar(tree_box,orient="vertical",command=tree.yview); hsb=ttk.Scrollbar(tree_box,orient="horizontal",command=tree.xview)
        tree.configure(yscrollcommand=vsb.set,xscrollcommand=hsb.set); tree.grid(row=0,column=0,sticky="nsew"); vsb.grid(row=0,column=1,sticky="ns"); hsb.grid(row=1,column=0,sticky="ew")

        downloaded = self._downloaded_book_ids()
        # v4.21：已下载过的书默认不勾选，并在“匹配状态”里标出
        selected = {i for i,r in enumerate(results,1) if r.get("match_status") == "matched" and r.get("weread_book_id")
                    and str(r.get("weread_book_id")) not in downloaded}
        visible_indices: List[int] = []
        filter_var = tk.StringVar(value="全部")
        status_var = tk.StringVar()
        action_var = tk.StringVar(value="可按分类多次加入下载队列，本窗口不会因加入队列而关闭。")

        def row_values(idx: int):
            r=results[idx-1]
            label=r.get("match_label","")
            if str(r.get("weread_book_id") or "") in downloaded: label=label+"·已下载"
            return ("☑" if idx in selected else "☐", idx, label, r.get("readability_label","") or "—",
                    r.get("title",""), r.get("author",""), r.get("weread_title",""), r.get("weread_author",""), r.get("weread_book_id",""),
                    "%.1f" % float(r.get("match_score") or 0.0))

        def update_status():
            counts={k:sum(1 for r in results if r.get("match_status")==k) for k in ("matched","review","not_found","search_error")}
            empty_n=sum(1 for r in results if str(r.get("readability") or "")=="empty" or "空书" in str(r.get("match_label") or ""))
            done_n=sum(1 for r in results if str(r.get("weread_book_id") or "") in downloaded)
            status_var.set("共 %d｜已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜搜索异常 %d｜已下载过 %d｜已勾选 %d" %
                           (len(results),counts["matched"],counts["review"],counts["not_found"],empty_n,counts["search_error"],done_n,len(selected)))

        def refresh_tree(*_args):
            tree.delete(*tree.get_children("")); visible_indices.clear()
            want=filter_var.get(); mapping={"已匹配":"matched","待复核":"review","未找到":"not_found","搜索异常":"search_error"}; want_status=mapping.get(want)
            for idx,r in enumerate(results,1):
                if want_status and r.get("match_status") != want_status: continue
                visible_indices.append(idx); tree.insert("","end",iid="db_%04d"%idx,values=row_values(idx))
            update_status()

        def refresh_one(idx:int):
            iid="db_%04d"%idx
            if tree.exists(iid): tree.item(iid,values=row_values(idx))
            update_status()

        def toggle_idx(idx:int):
            if not results[idx-1].get("weread_book_id"): return
            if idx in selected: selected.remove(idx)
            else: selected.add(idx)
            refresh_one(idx)

        def on_click(event):
            iid=tree.identify_row(event.y); col=tree.identify_column(event.x)
            if iid and col=="#1":
                try: toggle_idx(int(iid.split("_")[-1]))
                except Exception: pass
                return "break"

        def choose_candidate(idx:int):
            r=results[idx-1]; candidates=list(r.get("candidates") or [])
            if not candidates:
                messagebox.showinfo("没有候选","微信读书没有返回可供人工选择的候选。",parent=win); return
            cw=tk.Toplevel(win); cw.title("选择微信读书候选 - %s"%r.get("title","")); cw.geometry("940x450"); cw.transient(win); _apply_window_icon(cw)
            cf=ttk.Frame(cw,padding=10); cf.pack(fill="both",expand=True); cf.rowconfigure(1,weight=1); cf.columnconfigure(0,weight=1)
            ttk.Label(cf,text="豆瓣：《%s》 / %s"%(r.get("title",""),r.get("author","")),font=("Microsoft YaHei UI",11,"bold")).grid(row=0,column=0,sticky="w",pady=(0,8))
            ct=ttk.Treeview(cf,columns=("score","readability","title","author","bookid","publisher"),show="headings",selectmode="browse")
            for c,l in (("score","匹配分"),("readability","正文"),("title","微信读书书名"),("author","作者"),("bookid","bookId"),("publisher","出版社")): ct.heading(c,text=l)
            ct.column("score",width=70,stretch=False,anchor="center"); ct.column("readability",width=72,stretch=False,anchor="center"); ct.column("title",width=290); ct.column("author",width=175); ct.column("bookid",width=120,stretch=False); ct.column("publisher",width=175)
            for ci,c in enumerate(candidates): ct.insert("","end",iid="c_%03d"%ci,values=("%.1f"%float(c.get("score") or 0),c.get("readability_label","") or "未检查",c.get("title",""),c.get("author",""),c.get("book_id",""),c.get("publisher","")))
            ct.grid(row=1,column=0,sticky="nsew")
            def confirm():
                iid=ct.focus() or (ct.selection()[0] if ct.selection() else "")
                if not iid:return
                c=candidates[int(iid.split("_")[-1])]
                if str(c.get("readability") or "") == "empty":
                    messagebox.showwarning(
                        "这是空书候选",
                        "该微信读书条目只有书目信息，没有可下载正文，不能作为有效匹配。\n\n%s" %
                        str(c.get("readability_note") or "无正文"), parent=cw)
                    return
                if str(c.get("readability") or "") in ("unknown", "unchecked", ""):
                    if not messagebox.askyesno(
                            "正文尚未确认",
                            "这个候选的正文可读性尚未确认。仍要人工指定它吗？",
                            parent=cw):
                        return
                r["match_status"]="matched"; r["match_label"]="人工确认"; r["match_score"]=float(c.get("score") or 0.0)
                r["weread_book_id"]=str(c.get("book_id") or ""); r["weread_title"]=str(c.get("title") or ""); r["weread_author"]=str(c.get("author") or "")
                r["weread_url"]=str(c.get("web_url") or (ROOT+"/web/reader/"+weread_e(str(c.get("book_id") or "")) if str(c.get("book_id") or "").isdigit() else ""))
                r["readability"]=str(c.get("readability") or "unknown"); r["readability_label"]=str(c.get("readability_label") or "未确认"); r["readability_note"]=str(c.get("readability_note") or "")
                r["match_note"]="用户人工选择微信读书候选"
                r["manual"]=True
                if r["weread_book_id"]: selected.add(idx)
                refresh_tree(); cw.destroy()
            def reject():
                # v4.21：人工否决——都不是这本书。记下来，重新匹配时不会再自动配上
                r["match_status"]="not_found"; r["match_label"]="人工否决"; r["match_score"]=0.0
                r["weread_book_id"]=""; r["weread_title"]=""; r["weread_author"]=""; r["weread_url"]=""
                r["match_note"]="用户确认微信读书候选都不是这本书"; r["manual"]=True
                selected.discard(idx)
                refresh_tree(); cw.destroy()
            btn=ttk.Frame(cf); btn.grid(row=2,column=0,sticky="ew",pady=(8,0))
            ttk.Label(btn,text="人工决定会被记住：重新匹配时不会覆盖。",foreground="#777").pack(side="left")
            ttk.Button(btn,text="取消",command=cw.destroy).pack(side="right"); ttk.Button(btn,text="使用此候选",command=confirm).pack(side="right",padx=(0,6))
            ttk.Button(btn,text="都不是这本",command=reject).pack(side="right",padx=(0,6)); ct.bind("<Double-1>",lambda _e:confirm())

        def on_double(_event):
            iid=tree.focus()
            if iid:
                try: choose_candidate(int(iid.split("_")[-1]))
                except Exception: pass
            return "break"
        tree.bind("<Button-1>",on_click); tree.bind("<Double-1>",on_double)

        # ---------- 右键复制 / 导出 -----------------------------------------
        context_idx = {"value": 0}
        menu = tk.Menu(win, tearoff=0)
        def copy_current_title():
            idx=context_idx["value"]
            if not idx:return
            title=str(results[idx-1].get("title") or "")
            self.root.clipboard_clear(); self.root.clipboard_append(title)
            action_var.set("已复制豆瓣书名：《%s》" % title)
        def copy_current_weread_title():
            idx=context_idx["value"]
            if not idx:return
            title=str(results[idx-1].get("weread_title") or "")
            if not title:return
            self.root.clipboard_clear(); self.root.clipboard_append(title)
            action_var.set("已复制微信读书书名：《%s》" % title)
        def export_titles(status: Optional[str], label: str):
            rows=[r for r in results if status is None or r.get("match_status")==status]
            if not rows:
                messagebox.showinfo("没有可导出条目","当前没有%s条目。"%label,parent=win); return
            safe=re.sub(r'[\\/:*?"<>|]+','_',page_title).strip() or "豆瓣书单"
            path=filedialog.asksaveasfilename(parent=win,title="导出%s书名"%label,defaultextension=".txt",
                initialfile="%s_%s.txt"%(safe,label),filetypes=[("文本文件","*.txt"),("所有文件","*.*")])
            if not path:return
            with open(path,"w",encoding="utf-8-sig") as fp:
                for r in rows: fp.write("%s\n" % str(r.get("title") or ""))
            action_var.set("已导出%s：%d 本 → %s"%(label,len(rows),path))
        def enqueue_current_item():
            idx=context_idx["value"]
            if not idx:
                return
            r=results[idx-1]
            bid=str(r.get("weread_book_id") or "").strip()
            if not bid or not bid.isdigit():
                messagebox.showinfo(
                    "尚无可下载书目",
                    "当前条目还没有确定的微信读书 bookId。\n"
                    "若为“待复核”，可先双击该条目人工选择正确候选。",
                    parent=win)
                return
            title=str(r.get("weread_title") or r.get("title") or "").strip()
            source_name="豆瓣书单：%s"%page_title
            added=self._enqueue_download_refs(
                [bid], source=source_name,
                title_map={bid:title})
            if added:
                action_var.set("已从右键菜单加入队列：《%s》（bookId=%s）；当前窗口保持打开。"%(title,bid))
                self._append_log("[douban] 右键单条入队：《%s》 bookId=%s，来源=%s。\n"%(title,bid,source_name))
            else:
                action_var.set("《%s》已在下载队列中，本次未重复添加。"%title)

        def open_current_weread():
            idx=context_idx["value"]
            if not idx:
                return
            r=results[idx-1]
            bid=str(r.get("weread_book_id") or "").strip()
            title=str(r.get("weread_title") or r.get("title") or "").strip()
            if bid and bid.isdigit():
                # v4.10：统一跳转到 encodeId 形式的微信读书书目详情页。
                url=weread_book_detail_url(bid, str(r.get("weread_url") or ""))
            elif title:
                url=ROOT+"/web/search/books?keyword="+urllib.parse.quote(title)
            else:
                messagebox.showinfo("没有链接","当前条目没有可用的微信读书链接。",parent=win)
                return
            try:
                import webbrowser
                webbrowser.open_new_tab(url)
                action_var.set("已在浏览器打开微信读书：%s"%url)
            except Exception as exc:
                messagebox.showerror("打开网页失败",str(exc),parent=win)

        def open_current_douban():
            idx=context_idx["value"]
            if not idx:
                return
            r=results[idx-1]
            url=str(r.get("douban_url") or "").strip()
            if not url:
                sid=str(r.get("douban_id") or "").strip()
                if sid:
                    url="https://book.douban.com/subject/%s/"%urllib.parse.quote(sid,safe="")
            if not url:
                messagebox.showinfo("没有链接","当前条目没有可用的豆瓣书目链接。",parent=win)
                return
            try:
                import webbrowser
                webbrowser.open_new_tab(url)
                action_var.set("已在浏览器打开豆瓣书目：%s"%url)
            except Exception as exc:
                messagebox.showerror("打开网页失败",str(exc),parent=win)

        menu.add_command(label="加入下载队列",command=enqueue_current_item)
        menu.add_command(label="打开微信读书书目页面",command=open_current_weread)
        menu.add_command(label="打开豆瓣原始书目页面",command=open_current_douban)
        menu.add_separator()
        menu.add_command(label="复制此条豆瓣书名",command=copy_current_title)
        menu.add_command(label="复制此条微信读书书名",command=copy_current_weread_title)
        menu.add_separator()
        menu.add_command(label="导出全部书名…",command=lambda:export_titles(None,"全部"))
        menu.add_command(label="导出已匹配书名…",command=lambda:export_titles("matched","已匹配"))
        menu.add_command(label="导出待复核书名…",command=lambda:export_titles("review","待复核"))
        menu.add_command(label="导出未找到书名…",command=lambda:export_titles("not_found","未找到"))
        menu.add_command(label="导出搜索异常书名…",command=lambda:export_titles("search_error","搜索异常"))
        def on_right_click(event):
            iid=tree.identify_row(event.y)
            if not iid:return "break"
            tree.focus(iid); tree.selection_set(iid)
            try: context_idx["value"]=int(iid.split("_")[-1])
            except Exception: context_idx["value"]=0
            try: menu.tk_popup(event.x_root,event.y_root)
            finally:
                try: menu.grab_release()
                except Exception: pass
            return "break"
        tree.bind("<Button-3>",on_right_click); tree.bind("<Shift-F10>",on_right_click)

        # ---------- 筛选 / 选择 ---------------------------------------------
        tools=ttk.Frame(frm); tools.grid(row=4,column=0,sticky="ew",pady=(8,0))
        ttk.Label(tools,textvariable=status_var,font=("Microsoft YaHei UI",10,"bold")).pack(side="left")
        ttk.Label(tools,text="显示：").pack(side="left",padx=(14,3))
        filt=ttk.Combobox(tools,textvariable=filter_var,values=("全部","已匹配","待复核","未找到","搜索异常"),state="readonly",width=9); filt.pack(side="left"); filt.bind("<<ComboboxSelected>>",refresh_tree)
        def select_status(statuses):
            selected.clear()
            for i,r in enumerate(results,1):
                if r.get("match_status") in statuses and r.get("weread_book_id"): selected.add(i)
            refresh_tree()
        ttk.Button(tools,text="全选已匹配",command=lambda:select_status({"matched"})).pack(side="left",padx=(10,3))
        ttk.Button(tools,text="全选待复核",command=lambda:select_status({"review"})).pack(side="left",padx=3)
        ttk.Button(tools,text="全选可用",command=lambda:select_status({"matched","review"})).pack(side="left",padx=3)
        ttk.Button(tools,text="全不选",command=lambda:(selected.clear(),refresh_tree())).pack(side="left",padx=3)
        def invert():
            for i,r in enumerate(results,1):
                if r.get("weread_book_id"):
                    if i in selected:selected.remove(i)
                    else:selected.add(i)
            refresh_tree()
        ttk.Button(tools,text="反选可用",command=invert).pack(side="left",padx=3)

        range_box=ttk.Frame(frm); range_box.grid(row=5,column=0,sticky="ew",pady=(7,0)); ttk.Label(range_box,text="按豆瓣序号范围：").pack(side="left")
        range_var=tk.StringVar(); range_entry=ttk.Entry(range_box,textvariable=range_var,width=28); range_entry.pack(side="left",padx=(4,6)); ttk.Label(range_box,text="例：1-50,70-90,105").pack(side="left")
        def select_range():
            indices,invalid=_parse_index_ranges(range_var.get(),len(results))
            if not indices:messagebox.showwarning("范围无效","没有解析到有效序号。",parent=win);return
            selected.clear()
            for i in indices:
                if results[i-1].get("weread_book_id"):selected.add(i)
            refresh_tree()
            if invalid:messagebox.showinfo("部分范围不可用","以下片段无效或超出范围：\n%s"%"、".join(invalid[:15]),parent=win)
        ttk.Button(range_box,text="按范围勾选",command=select_range).pack(side="left",padx=(8,0)); range_entry.bind("<Return>",lambda _e:select_range())

        # ---------- 保存 / 重新匹配 / 入队 ----------------------------------
        bottom=ttk.Frame(frm); bottom.grid(row=6,column=0,sticky="ew",pady=(10,0)); bottom.columnconfigure(0,weight=1)
        ttk.Label(bottom,textvariable=action_var).grid(row=0,column=0,sticky="w")
        def recompute_meta() -> Dict[str,Any]:
            out=dict(meta or {})
            out.update({
                "total":len(results),
                "matched":sum(1 for r in results if r.get("match_status")=="matched"),
                "review":sum(1 for r in results if r.get("match_status")=="review"),
                "not_found":sum(1 for r in results if r.get("match_status")=="not_found"),
                "search_error":sum(1 for r in results if r.get("match_status")=="search_error"),
                "empty_books":sum(1 for r in results if str(r.get("readability") or "")=="empty" or "空书" in str(r.get("match_label") or "")),
                "readability_version":READABILITY_VERSION,
                "match_algorithm_version":DOUBAN_MATCH_VERSION,
                "match_mode":active_options.get("mode"),
            })
            return out
        def save_current_result(show_message=True):
            options=dict(active_options)
            path=self.saved_results.save("douban_match",source_url,page_title,results,meta=recompute_meta(),options=options)
            changed = current_options() != active_options
            action_var.set("匹配结果已保存到结果库：%s%s"%(os.path.basename(path), "；当前选项尚未重新匹配" if changed else ""))
            self._append_log("[results] 已保存豆瓣匹配结果：%s（%d 本，%s）。\n"%(page_title,len(results),_douban_match_profile_label(options.get("mode","balanced"))))
            if show_message: messagebox.showinfo("已保存","当前匹配结果已保存，可从主界面的“已保存结果…”重复打开。",parent=win)
        def rematch_all():
            options=current_options(); self._apply_douban_match_options(options)
            self._close_douban_selector()
            self._start_douban_rematch(source_url,page_title,results,options,recompute_meta())
        def enqueue(start_now=False):
            indices=sorted(selected); refs=[]; title_map={}
            for i in indices:
                r=results[i-1]; bid=str(r.get("weread_book_id") or "")
                if bid: refs.append(bid); title_map[bid]=str(r.get("weread_title") or r.get("title") or "")
            if not refs: messagebox.showwarning("尚未选择","请先勾选至少一本已匹配/待复核的微信读书书籍。",parent=win); return
            source_name="豆瓣书单：%s"%page_title
            added=self._enqueue_download_refs(refs,source=source_name,title_map=title_map)
            self._append_log("[douban] 从匹配结果选择 %d 本，新增进入队列 %d 本。\n"%(len(refs),len(added)))
            action_var.set("已追加到下载队列：选择 %d 本，本次新增 %d 本；可继续切换分类再次加入。"%(len(refs),len(added)))
            if start_now:
                if self.worker and self.worker.is_alive():
                    action_var.set(action_var.get()+" 当前已有任务运行，新加入书籍将保留在队列中。")
                else:
                    self._start_persistent_queue(source=source_name)
        btns=ttk.Frame(bottom); btns.grid(row=0,column=1,sticky="e")
        ttk.Button(btns,text="保存匹配结果",command=save_current_result).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="按当前策略重新匹配",command=rematch_all).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="加入并开始下载",command=lambda:enqueue(True)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="加入队列",command=lambda:enqueue(False)).pack(side="left",padx=(0,6))
        ttk.Button(btns,text="关闭",command=lambda:self._request_close_douban_selector(source_url,page_title,open_origin)).pack(side="left")
        refresh_tree()

    # ── 事件处理器（由 app._poll_queue 分发）──
    def _evt_douban_progress(self, payload) -> None:
        stage = str((payload or {}).get("stage") or "")
        if not self._download_running():
            if stage == "parse":
                loaded = int((payload or {}).get("loaded") or 0)
                page_no = int((payload or {}).get("page") or 0)
                self._side_status("豆瓣书单解析 · 已加载 %d 本" % loaded)
                self._set_side_task("douban", "正在读取豆瓣书单：第 %d 页 · 累计 %d 本" % (page_no, loaded))
            else:
                cur = int((payload or {}).get("current") or 0)
                total = int((payload or {}).get("total") or 0)
                title = str((payload or {}).get("title") or "")
                matched = int((payload or {}).get("matched") or 0)
                review = int((payload or {}).get("review") or 0)
                missing = int((payload or {}).get("not_found") or 0)
                search_error = int((payload or {}).get("search_error") or 0)
                empty_books = int((payload or {}).get("empty_books") or 0)
                self._side_status("豆瓣→微信读书匹配 %d/%d" % (cur, total))
                self._set_side_task("douban", "正在匹配 [%d/%d]：《%s》" % (cur, total, title))
                self._set_side_task("douban", stats="匹配统计：已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜异常 %d" % (
                    matched, review, missing, empty_books, search_error))
                if total:
                    self._side_progress(cur * 100.0 / total)

    def _evt_douban_match_results(self, payload) -> None:
        results = list((payload or {}).get("results") or [])
        page_title = str((payload or {}).get("title") or "豆瓣书单")
        source_url = str((payload or {}).get("url") or "")
        meta = (payload or {}).get("meta") or {}
        options = _normalize_douban_match_options((payload or {}).get("match_options") or {
            "mode": meta.get("match_mode") or getattr(self, "douban_match_mode", "balanced")
        })
        matched = int(meta.get("matched") or 0)
        review = int(meta.get("review") or 0)
        missing = int(meta.get("not_found") or 0)
        search_error = int(meta.get("search_error") or 0)
        empty_books = int(meta.get("empty_books") or 0)
        self._apply_douban_match_options(options)
        try:
            saved_path = self.saved_results.save(
                "douban_match", source_url, page_title, results, meta=meta, options=options)
            self._append_log("[results] 已自动保存豆瓣匹配结果：%s。\n" % saved_path)
        except Exception as exc:
            self._append_log("[results] 自动保存豆瓣匹配结果失败：%s\n" % exc)
        cb = getattr(self, "_saved_results_refresh", None)
        if callable(cb):
            try:
                cb()
            except Exception:
                pass
        if not self._download_running():
            self._side_progress(100)
            self._side_status("豆瓣匹配完成 · %d 本" % len(results))
            self._set_side_task("douban", "豆瓣书单：%s（等待选择）" % page_title, done=True)
            self._set_side_task("douban", stats="匹配统计：已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜异常 %d" % (
                matched, review, missing, empty_books, search_error))
        self._append_log("[douban] 匹配完成：总计 %d｜已匹配 %d｜待复核 %d｜未找到 %d（空书 %d）｜搜索异常 %d｜策略 %s。\n" % (
            len(results), matched, review, missing, empty_books, search_error,
            _douban_match_profile_label(options.get("mode", "balanced"))))
        if str(meta.get("open_origin") or "") != "saved_update":
            self._show_douban_match_selector(source_url, page_title, results, meta, match_options=options)
        else:
            self._append_log("[results] 已在后台更新保存的豆瓣书单；右侧预览已刷新。\n")

    def _evt_douban_error(self, payload) -> None:
        if not self._download_running():
            self._side_status("豆瓣书单匹配失败")
            self._set_side_task("douban", "豆瓣书单匹配失败", done=True)
        self._append_log("[douban] 匹配失败：%s\n" % payload)
        try:
            from tkinter import messagebox
            messagebox.showerror("豆瓣书单匹配失败", str(payload).split("\n\n", 1)[0], parent=self.root)
        except Exception:
            pass

    def _evt_douban_cancelled(self, payload) -> None:
        if not self._download_running():
            self._side_status("豆瓣书单匹配已停止")
            self._set_side_task("douban", "豆瓣书单匹配已停止", done=True)
        self._append_log("[douban] 用户已停止豆瓣书单匹配。\n")

    def _evt_douban_done(self, payload) -> None:
        self._finish_aux_thread("douban")
