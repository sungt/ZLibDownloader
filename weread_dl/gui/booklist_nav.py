# -*- coding: utf-8 -*-
"""GUI：选书工作区左栏（内置/自定义书单快捷入口）与窗口几何记忆。"""

from __future__ import annotations

import re
from typing import Any, Dict, Optional, Tuple

from ..sources.category import CATEGORY_RESULT_VERSION, _category_cache_needs_refresh, _normalize_category_url
from ..sources.douban import _douban_match_cache_stale, _normalize_douban_booklist_url
from .platform import fit_geometry, fit_minsize, _apply_window_icon

class BooklistNavMixin:

    # ------------------------------------------------------ 工作区窗口定位 / 宽版书单编辑器 v4.6
    def _remember_workspace_geometry(self, kind: str, win) -> None:
        kind = "douban" if kind == "douban" else "weread"
        try:
            if win is not None and win.winfo_exists():
                win.update_idletasks()
                geo = str(win.winfo_geometry() or "")
                if re.match(r"^\d+x\d+[+-]\d+[+-]\d+$", geo):
                    self._workspace_geometry[kind] = geo
        except Exception:
            pass

    def _apply_workspace_geometry(self, kind: str, win, default_size: str) -> None:
        kind = "douban" if kind == "douban" else "weread"
        geo = str(getattr(self, "_workspace_geometry", {}).get(kind) or "")
        if re.match(r"^\d+x\d+[+-]\d+[+-]\d+$", geo):
            try:
                geo = fit_geometry(win, geo)
                try:
                    win.after_idle(lambda g=geo, w=win: w.geometry(g) if w.winfo_exists() else None)
                except Exception:
                    pass
                return
            except Exception:
                pass
        try:
            m = re.match(r"^(\d+)x(\d+)$", default_size)
            w, h = (int(m.group(1)), int(m.group(2))) if m else (1180, 760)
            self.root.update_idletasks()
            rx, ry = self.root.winfo_rootx(), self.root.winfo_rooty()
            rw, rh = max(1, self.root.winfo_width()), max(1, self.root.winfo_height())
            x = max(0, rx + (rw - w) // 2)
            y = max(0, ry + (rh - h) // 2)
            fit_geometry(win, "%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            fit_geometry(win, default_size)

    def _shortcut_editor_dialog(self, kind: str, parent, *,
                                default_name: str = "",
                                default_url: str = "",
                                title: str = "添加自定义书单") -> Optional[Tuple[str, str]]:
        """宽版名称+链接编辑器；保存仅固定到左栏，不自动加载/匹配。"""
        tk, ttk = self.tk, self.ttk
        top = tk.Toplevel(parent)
        top.title(title)
        top.transient(parent)
        top.resizable(True, False)
        top.minsize(720, 220)
        _apply_window_icon(top)

        result: Dict[str, Optional[Tuple[str, str]]] = {"value": None}
        frm = ttk.Frame(top, padding=18)
        frm.pack(fill="both", expand=True)
        frm.columnconfigure(1, weight=1)

        ttk.Label(frm, text="书单名称：").grid(row=0, column=0, sticky="e", padx=(0, 8), pady=(2, 8))
        name_var = tk.StringVar(value=str(default_name or ""))
        name_entry = ttk.Entry(frm, textvariable=name_var, width=72)
        name_entry.grid(row=0, column=1, sticky="ew", pady=(2, 8))

        ttk.Label(frm, text="书单链接：").grid(row=1, column=0, sticky="e", padx=(0, 8), pady=(2, 8))
        url_var = tk.StringVar(value=str(default_url or ""))
        url_entry = ttk.Entry(frm, textvariable=url_var, width=92)
        url_entry.grid(row=1, column=1, sticky="ew", pady=(2, 8))

        ttk.Label(
            frm,
            text="保存后只加入左侧导航，不会马上加载、搜索或匹配；可继续添加其它自定义书单。",
            wraplength=760).grid(row=2, column=0, columnspan=2, sticky="w", pady=(4, 12))

        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, columnspan=2, sticky="e")

        def cancel():
            result["value"] = None
            top.destroy()

        def save():
            name = name_var.get().strip()
            raw_url = url_var.get().strip()
            if not name:
                from tkinter import messagebox
                messagebox.showwarning("名称为空", "书单名称不能为空。", parent=top)
                name_entry.focus_set()
                return
            if not raw_url:
                from tkinter import messagebox
                messagebox.showwarning("链接为空", "请填写书单链接。", parent=top)
                url_entry.focus_set()
                return
            result["value"] = (name, raw_url)
            top.destroy()

        ttk.Button(btns, text="取消", command=cancel).pack(side="right")
        ttk.Button(btns, text="保存到左栏", command=save).pack(side="right", padx=(0, 8))
        top.protocol("WM_DELETE_WINDOW", cancel)
        top.bind("<Escape>", lambda _e: cancel())
        top.bind("<Control-Return>", lambda _e: save())

        try:
            parent.update_idletasks()
            w, h = 820, 240
            px, py = parent.winfo_rootx(), parent.winfo_rooty()
            pw, ph = max(1, parent.winfo_width()), max(1, parent.winfo_height())
            x = max(0, px + (pw - w) // 2)
            y = max(0, py + (ph - h) // 2)
            top.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except Exception:
            top.geometry("820x240")

        (url_entry if default_name else name_entry).focus_set()
        top.grab_set()
        top.wait_window()
        return result["value"]

    # ------------------------------------------------------ 书单导航 / 固定快捷入口 v4.6
    def _normalize_shortcut_url(self, kind: str, raw: str) -> str:
        return (_normalize_douban_booklist_url(raw) if kind == "douban"
                else _normalize_category_url(raw))

    def _shortcut_kind_label(self, kind: str) -> str:
        return "豆瓣书单" if kind == "douban" else "微信榜单/分类"

    def _open_cached_shortcut_result(self, kind: str, url: str, parent=None) -> bool:
        """左栏选择书单时，如已有缓存，默认直接加载最新结果，不再弹窗确认。"""
        wanted_kind = "douban_match" if kind == "douban" else "weread_category"
        candidates = [
            r for r in self.saved_results.list()
            if r.get("kind") == wanted_kind and str(r.get("source_url") or "") == str(url)
        ]
        if kind == "douban":
            mode = str(self._get_douban_match_options().get("mode") or "balanced")
            same_mode = [
                r for r in candidates
                if str((r.get("options") or {}).get("mode") or "balanced") == mode
            ]
            if same_mode:
                candidates = same_mode
        if not candidates:
            return False

        row = candidates[0]  # SavedResultStore.list 已按 saved_at 倒序。
        try:
            obj = self.saved_results.load(str(row.get("path") or ""))
            data = list(obj.get("data") or [])
            title = str(obj.get("title") or row.get("title") or "保存结果")
            meta = dict(obj.get("meta") if isinstance(obj.get("meta"), dict) else {})
            meta["open_origin"] = "sidebar_cache"
            if kind == "douban":
                options = obj.get("options") if isinstance(obj.get("options"), dict) else {}
                if _douban_match_cache_stale(meta):
                    self._append_log(
                        "[results] 豆瓣缓存来自旧匹配算法；自动按 v4.16 精确书名优先规则重新匹配：%s。\n" % title)
                    self._start_douban_rematch(url, title, data, options, meta)
                    return True
                self._append_log(
                    "[results] 左栏直接载入豆瓣缓存：%s（%d 本，已做正文可读性校验）。\n" % (title, len(data)))
                self._show_douban_match_selector(url, title, data, meta, match_options=options)
            else:
                if _category_cache_needs_refresh(data, meta):
                    self._append_log(
                        "[results] 微信分类缓存来自旧解析器或检测到字段错位；自动作废并重新联网解析：%s。\n" % title)
                    try:
                        self.saved_results.delete(str(row.get("path") or ""))
                    except Exception:
                        pass
                    self._start_category_fetch(url, origin="cache_upgrade")
                    return True
                self._append_log(
                    "[results] 左栏直接载入微信榜单缓存：%s（%d 本，解析器 v%d）。\n" % (
                        title, len(data), CATEGORY_RESULT_VERSION))
                self._show_category_selector(url, title, data, meta)
            return True
        except Exception as exc:
            # 缓存损坏才提示，之后让调用方自动重新联网。
            try:
                from tkinter import messagebox
                messagebox.showwarning(
                    "缓存打开失败",
                    "已有结果缓存无法打开，将重新联网加载。\n\n%s" % exc,
                    parent=parent or self.root)
            except Exception:
                pass
            return False

    def _save_shortcut_interactive(self, kind: str, parent, *, current_url: str = "",
                                   current_title: str = "", existing: Optional[Dict[str, Any]] = None,
                                   target_group: str = "custom") -> bool:
        """添加/修改书单快捷入口；保存后仅进入左栏，不自动加载或匹配。"""
        from tkinter import messagebox
        label = self._shortcut_kind_label(kind)
        default_name = str((existing or {}).get("name") or current_title or "").strip()
        default_url = str((existing or {}).get("url") or current_url or "").strip()

        edited = self._shortcut_editor_dialog(
            kind, parent,
            default_name=default_name,
            default_url=default_url,
            title=("修改自定义书单" if existing is not None else "添加自定义书单"))
        if edited is None:
            return False

        name, raw_url = edited
        name = str(name or "").strip()
        raw_url = str(raw_url or "").strip()
        url = self._normalize_shortcut_url(kind, raw_url)
        if not url:
            messagebox.showwarning(
                "链接无效",
                "这不是当前程序支持的%s链接：\n%s" % (label, raw_url),
                parent=parent)
            return False

        try:
            if existing is not None:
                if existing.get("builtin"):
                    messagebox.showinfo(
                        "内置项目",
                        "真正的内置项目不能修改；可以另存一个自定义书单。",
                        parent=parent)
                    return False
                self.booklist_shortcuts.update(
                    kind, str(existing.get("id") or ""), name, url,
                    group=str(existing.get("group") or "custom"))
                messagebox.showinfo(
                    "已保存",
                    "自定义书单已经更新。\n\n本次只更新左侧导航，不会自动加载或匹配。",
                    parent=parent)
                return True

            found = self.booklist_shortcuts.find_by_url(kind, url)
            if found is not None:
                if found.get("builtin"):
                    messagebox.showinfo(
                        "已经存在",
                        "该链接已经是内置项目：%s" % found.get("name"),
                        parent=parent)
                    return True
                if str(found.get("name") or "") == name:
                    messagebox.showinfo(
                        "已经存在",
                        "该链接已经固定在左栏；没有创建重复项目。",
                        parent=parent)
                    return True
                if messagebox.askyesno(
                        "链接已存在",
                        "该链接已经以“%s”保存。\n\n是否把名称修改为“%s”？" %
                        (found.get("name"), name),
                        parent=parent):
                    self.booklist_shortcuts.rename_existing(kind, url, name)
                    moved = self.booklist_shortcuts.find_by_url(kind, url)
                    if moved is not None and not moved.get("builtin"):
                        self.booklist_shortcuts.update(
                            kind, str(moved.get("id") or ""), name, url,
                            group=("builtin" if str(target_group) == "builtin" else "custom"))
                    messagebox.showinfo(
                        "已修改",
                        "已修改现有快捷入口的名称/分组。\n\n不会自动加载或匹配。",
                        parent=parent)
                return True

            self.booklist_shortcuts.add(
                kind, name, url,
                group=("builtin" if str(target_group) == "builtin" else "custom"))
            messagebox.showinfo(
                "已固定",
                "已将“%s”保存到左侧书单。\n\n你可以继续添加其它书单；需要加载时再单击左栏项目。" % name,
                parent=parent)
            return True
        except Exception as exc:
            messagebox.showerror("保存失败", str(exc), parent=parent)
            return False

    def _build_shortcut_nav(self, parent, kind: str, *, current_url: str = "",
                            current_title: str = "", on_load=None) -> None:
        """构建左侧书单导航。

        v4.6：
        - 父节点“内置书单 / 我的固定书单”本身也可选中；
        - 选中父节点后，“添加自定义”会明确添加到该分组；
        - 右键父节点可直接“在此分组下添加自定义项目”；
        - 用户自定义项目即使放在“内置书单”分组下仍保持可修改/删除。
        """
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(1, weight=1)
        top = parent.winfo_toplevel()
        ttk.Label(parent, text=("豆瓣书单" if kind == "douban" else "微信读书榜单 / 分类"),
                  font=("Microsoft YaHei UI", 12, "bold")).grid(
                      row=0, column=0, sticky="w", pady=(0, 6))
        tree = ttk.Treeview(parent, show="tree", selectmode="browse", height=20)
        tree.grid(row=1, column=0, sticky="nsew")
        sb = ttk.Scrollbar(parent, orient="vertical", command=tree.yview)
        sb.grid(row=1, column=1, sticky="ns")
        tree.configure(yscrollcommand=sb.set)

        row_map: Dict[str, Dict[str, Any]] = {}
        selected_group = {"value": "custom"}
        add_label_var = tk.StringVar(value="在“我的固定书单”下添加…")
        group_hint_var = tk.StringVar(value="当前添加位置：我的固定书单")

        def group_name(group: str) -> str:
            return "内置书单" if group == "builtin" else "我的固定书单"

        def group_from_iid(iid: str) -> str:
            if iid == "nav_builtin":
                return "builtin"
            if iid == "nav_custom":
                return "custom"
            row = row_map.get(iid) or {}
            return "builtin" if str(row.get("group") or "") == "builtin" else "custom"

        def set_group(group: str) -> None:
            group = "builtin" if group == "builtin" else "custom"
            selected_group["value"] = group
            add_label_var.set("在“%s”下添加…" % group_name(group))
            group_hint_var.set("当前添加位置：%s" % group_name(group))

        def refresh():
            tree.delete(*tree.get_children(""))
            row_map.clear()
            b_root = tree.insert("", "end", iid="nav_builtin", text="内置书单", open=True)
            c_root = tree.insert("", "end", iid="nav_custom", text="我的固定书单", open=True)

            normalized_current = self._normalize_shortcut_url(kind, current_url) or str(current_url or "").strip()
            current_iid = ""
            current_group = ""

            for idx, row in enumerate(self.booklist_shortcuts.rows(kind)):
                iid = "nav_%s_%04d" % ("b" if row.get("builtin") else "c", idx)
                row_map[iid] = row
                group = "builtin" if row.get("builtin") else (
                    "builtin" if str(row.get("group") or "") == "builtin" else "custom")
                parent_iid = b_root if group == "builtin" else c_root
                display = str(row.get("name") or row.get("url") or "")
                if not row.get("builtin") and group == "builtin":
                    display = "★ " + display
                tree.insert(parent_iid, "end", iid=iid, text=display)

                row_url = self._normalize_shortcut_url(kind, str(row.get("url") or "")) or str(row.get("url") or "").strip()
                if normalized_current and row_url == normalized_current:
                    current_iid = iid
                    current_group = group

            if not tree.get_children(c_root):
                tree.insert(c_root, "end", iid="nav_custom_empty", text="（暂无自定义书单）")

            # 右侧已经显示某个书单时，蓝色高亮必须严格跟随该书单。
            # 只有当前 URL 不在左栏时，才退回到当前“添加分组”的父节点。
            if current_iid:
                set_group(current_group)
                focus_iid = current_iid
            else:
                focus_iid = "nav_builtin" if selected_group["value"] == "builtin" else "nav_custom"
            try:
                tree.selection_set(focus_iid)
                tree.focus(focus_iid)
                tree.see(focus_iid)
            except Exception:
                pass

        def load_row(iid: str):
            row = row_map.get(iid)
            if not row or not callable(on_load):
                return
            on_load(str(row.get("url") or ""), str(row.get("name") or ""))

        def add_custom_to(group: Optional[str] = None):
            target = group or selected_group["value"]
            if self._save_shortcut_interactive(
                    kind, top, target_group=target):
                set_group(target)
                refresh()

        def on_left(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return
            tree.selection_set(iid)
            tree.focus(iid)
            if iid in ("nav_builtin", "nav_custom"):
                # 单击父节点只切换“添加到哪个分组”，不加载任何链接。
                set_group(group_from_iid(iid))
                return
            if iid == "nav_custom_empty":
                set_group("custom")
                return
            if iid in row_map:
                set_group(group_from_iid(iid))
                parent.after(30, lambda x=iid: load_row(x))

        item_menu = tk.Menu(parent, tearoff=0)
        context_iid = {"iid": ""}

        def edit_context():
            row = row_map.get(context_iid["iid"])
            if not row:
                return
            if row.get("builtin"):
                messagebox.showinfo(
                    "内置项目",
                    "真正的内置书单不可修改；可以在“内置书单”分组下另加自定义项目。",
                    parent=top)
                return
            if self._save_shortcut_interactive(
                    kind, top, existing=row,
                    target_group=group_from_iid(context_iid["iid"])):
                refresh()

        def delete_context():
            row = row_map.get(context_iid["iid"])
            if not row or row.get("builtin"):
                return
            if not messagebox.askyesno(
                    "删除快捷入口",
                    "仅从左栏删除“%s”？\n不会删除下载队列、EPUB 或匹配缓存。" % row.get("name"),
                    parent=top):
                return
            self.booklist_shortcuts.delete(kind, str(row.get("id") or ""))
            refresh()

        def rematch_context():
            """右键豆瓣书单可强制重新匹配，绕过“直接打开缓存”。"""
            if kind != "douban":
                return
            row = row_map.get(context_iid["iid"])
            if not row:
                return
            if self._aux_running("douban"):
                messagebox.showinfo("正在匹配", "已有豆瓣匹配任务在后台运行，请稍候。", parent=top)
                return
            url = _normalize_douban_booklist_url(str(row.get("url") or ""))
            if not url:
                messagebox.showwarning("链接无效", "当前书单链接无法识别。", parent=top)
                return

            # 优先复用保存的豆瓣原始行，省去再次抓豆瓣网页；没有缓存则重新抓取并匹配。
            cached = [
                x for x in self.saved_results.list()
                if x.get("kind") == "douban_match" and str(x.get("source_url") or "") == url
            ]
            if cached:
                try:
                    obj = self.saved_results.load(str(cached[0].get("path") or ""))
                    rows = list(obj.get("data") or [])
                    title = str(obj.get("title") or row.get("name") or "豆瓣书单")
                    options = obj.get("options") if isinstance(obj.get("options"), dict) else self._get_douban_match_options()
                    meta = dict(obj.get("meta") if isinstance(obj.get("meta"), dict) else {})
                    meta["open_origin"] = "sidebar_rematch"
                    self._append_log(
                        "[douban] 右键重新匹配：%s（复用 %d 条豆瓣书目，强制重新执行微信搜索/Reader正文校验）。\\n" %
                        (title, len(rows)))
                    self._close_douban_selector(force=True)
                    self._start_douban_rematch(url, title, rows, options, meta)
                    return
                except Exception as exc:
                    self._append_log("[douban] 复用缓存重新匹配失败，改为重新读取豆瓣书单：%s\\n" % str(exc)[:160])

            self._close_douban_selector(force=True)
            self._start_douban_fetch(url, origin="sidebar_rematch")

        def refetch_category_context():
            """v4.24：右键微信榜单/分类重新联网获取（榜单书目会变化），并标出与上次相比新上榜/移出的书。"""
            row = row_map.get(context_iid["iid"])
            if not row:
                return
            if self._aux_running("category"):
                messagebox.showinfo("正在获取", "已有微信榜单/分类在后台读取，请稍候。", parent=top)
                return
            url = _normalize_category_url(str(row.get("url") or ""))
            if not url:
                messagebox.showwarning("链接无效", "当前榜单链接无法识别。", parent=top)
                return
            self._append_log("[category] 右键重新匹配：%s（重新联网获取，完成后与上次结果比较）。\n" % row.get("name"))
            self._close_category_selector()
            self._start_category_fetch(url, origin="sidebar_rematch")

        if kind == "douban":
            item_menu.add_command(label="重新匹配此书单", command=rematch_context)
            item_menu.add_separator()
        else:
            item_menu.add_command(label="重新匹配此榜单（重新联网获取）", command=refetch_category_context)
            item_menu.add_separator()
        item_menu.add_command(label="修改名称 / 链接…", command=edit_context)
        item_menu.add_command(label="删除此快捷入口", command=delete_context)

        group_menu = tk.Menu(parent, tearoff=0)
        group_context = {"group": "custom"}

        def add_to_context_group():
            add_custom_to(group_context["group"])

        group_menu.add_command(
            label="在此分组下添加自定义项目…",
            command=add_to_context_group)

        def on_right(event):
            iid = tree.identify_row(event.y)
            if not iid:
                return
            tree.selection_set(iid)
            tree.focus(iid)
            if iid in ("nav_builtin", "nav_custom"):
                group = group_from_iid(iid)
                set_group(group)
                group_context["group"] = group
                try:
                    group_menu.tk_popup(event.x_root, event.y_root)
                finally:
                    try:
                        group_menu.grab_release()
                    except Exception:
                        pass
                return
            if iid not in row_map:
                return
            set_group(group_from_iid(iid))
            context_iid["iid"] = iid
            try:
                item_menu.tk_popup(event.x_root, event.y_root)
            finally:
                try:
                    item_menu.grab_release()
                except Exception:
                    pass

        tree.bind("<ButtonRelease-1>", on_left)
        tree.bind("<Button-3>", on_right)
        tree.bind("<Return>", lambda _e: load_row(tree.focus()))

        tools = ttk.Frame(parent)
        tools.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        ttk.Button(
            tools, textvariable=add_label_var,
            command=lambda: add_custom_to()).pack(side="left")

        if current_url:
            def pin_current():
                if self._save_shortcut_interactive(
                        kind, top, current_url=current_url,
                        current_title=current_title,
                        target_group=selected_group["value"]):
                    refresh()
            fixed = self.booklist_shortcuts.is_fixed(kind, current_url)
            ttk.Button(
                tools, text=("当前已固定" if fixed else "固定当前…"),
                command=pin_current,
                state=("disabled" if fixed else "normal")).pack(side="left", padx=(6, 0))

        ttk.Label(
            parent, textvariable=group_hint_var,
            wraplength=245).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(
            parent,
            text="提示：单击父节点可选择添加分组；右键父节点可直接添加。★ 表示用户项目。",
            wraplength=245).grid(row=4, column=0, columnspan=2, sticky="w", pady=(3, 0))
        refresh()
