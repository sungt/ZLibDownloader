# -*- coding: utf-8 -*-
"""收录规则的界面部分：刷新后自动执行、列表标记、“只看符合规则”，以及规则编辑窗口。

规则本身的匹配逻辑在 zlib_dl/newbook_rules.py（不依赖 Tk）。
自动加入走 downloads.add_book：静默跳过已在队列 / 本地已下载的书，不弹任何对话框，
因为它常在窗口收进托盘时由后台自动刷新触发。
"""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Dict, List, Optional

from .. import newbook_rules as rules_lib
from ..logs import log
from .widgets import DataTable, action_button, find_book_download_record

RULE_TAG = "rule_match"
RULE_MARK = "◆ "


class NewbookRulesMixin:
    # —— 数据 ——

    def _newbook_rules(self) -> List[Dict[str, Any]]:
        return list(getattr(self.ctx.settings, "newbook_rules", []) or [])

    def _save_newbook_rules(self, rules) -> None:
        self.ctx.settings.newbook_rules = rules_lib.normalize_rules(rules)
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存收录规则失败：%s", exc)
        refresh = getattr(self, "_rules_dialog_refresh", None)
        if refresh is not None:
            refresh()
        self._refresh_rule_marks()

    def newbook_rule_for(self, book) -> Optional[Dict[str, Any]]:
        """这本书符合的第一条启用规则（用于列表标记与筛选）；没有则 None。"""
        return rules_lib.first_match(self._newbook_rules(), book)

    def _rule_owned(self, book) -> bool:
        """本地已有这本书（同一版本或按书名 + 作者认定的其他版本），且文件还在。"""
        try:
            record = find_book_download_record(book, self.ctx.db)
        except Exception:  # noqa: BLE001 - 查不到就当没有
            return False
        return bool(record) and os.path.isfile(record.get("file_path") or "")

    def _refresh_rule_marks(self) -> None:
        """规则改了：重算列表标记；开着“只看符合规则”时重新筛选本页。"""
        if hasattr(self, "_refresh_book_download_markers"):
            self._refresh_book_download_markers()
        if getattr(self, "_newbooks_raw_page", None) is not None and getattr(self.ctx.settings, "newbooks_rule_only", False):
            from .newbooks_tools import apply_local
            apply_local(self)

    def rule_status(self, book) -> str:
        """列表“下载状态”列在书还没下载、也不在队列时显示的规则标记。"""
        rule = self.newbook_rule_for(book)
        return RULE_MARK + rule["name"] if rule else ""

    # —— 自动执行 ——

    def apply_newbook_rules(self, page) -> Dict[str, int]:
        """收录刷新完成后调用：只处理本次刷新确认新出现的书（page.new_ids）。

        返回 {规则 id: 加入队列的本数}。不弹对话框；结果写日志、通知中心，窗口可见时给提示条。
        """
        rules = [rule for rule in self._newbook_rules() if rule.get("enabled", True)]
        ids = {str(item) for item in (getattr(page, "new_ids", None) or [])}
        if not rules or not ids:
            return {}
        fresh = [book for book in page.books if str(book.id) in ids]
        to_queue, marked, skipped = rules_lib.plan(rules, fresh, owned=self._rule_owned)
        if not marked:
            return {}
        added: Dict[str, int] = {}
        by_id = {rule["id"]: rule for rule in self._newbook_rules()}
        for rule in rules:
            books = to_queue.get(rule["id"]) or []
            if not books:
                continue
            count = self._rule_enqueue(books, planned=rule.get("action") == "planned")
            added[rule["id"]] = count
            if count:
                by_id[rule["id"]] = rules_lib.record_added(by_id[rule["id"]], count)
        if any(added.values()):
            self._save_newbook_rules([by_id[rule["id"]] for rule in self._newbook_rules() if rule["id"] in by_id])
        lines = []
        for rule in rules:
            matched = marked.get(rule["id"]) or []
            if not matched:
                continue
            action = rule.get("action")
            count = added.get(rule["id"], 0)
            if action == "mark":
                text = "符合 %d 本（只标出）" % len(matched)
            else:
                text = "符合 %d 本，%s %d 本" % (len(matched), rules_lib.ACTIONS[action], count)
                rest = len(matched) - count
                if rest:
                    text += "（%d 本本地已有、已在队列或超出每日上限，跳过）" % rest
            titles = "、".join(book.title for book in matched[:5] if book.title)
            lines.append(("「%s」%s" % (rule["name"], text), titles))
            log.info("收录规则「%s」：%s：%s", rule["name"], text, titles)
        total_added = sum(added.values())
        total_matched = sum(len(items) for items in marked.values())
        detail = "\n".join("%s：%s" % pair for pair in lines)
        title = ("收录规则加入 %d 本" % total_added) if total_added else ("收录规则标出 %d 本" % total_matched)
        self._add_notice("newbooks", title, detail, page="newbooks" if not total_added else "queue")
        try:
            visible = bool(self.root.winfo_viewable())
        except tk.TclError:
            visible = False
        if visible:
            self.toast("%s：%s" % (title, lines[0][0]) + ("等" if len(lines) > 1 else ""), "success" if total_added else "info")
        if total_added:
            self._refresh_book_download_markers()
        return added

    def _rule_enqueue(self, books, *, planned: bool) -> int:
        """静默入队：已在队列 / 本地已下载由 add_book 跳过，不询问。返回实际加入的本数。"""
        import uuid
        manager = self.ctx.downloads
        batch_id = uuid.uuid4().hex[:12]
        mode = getattr(self.ctx.settings, "download_mode", "") or ""
        count = 0
        for book in books:
            try:
                _task, duplicate = manager.add_book(book, source="newbooks", download_mode=mode,
                                                    batch_id=batch_id, planned=planned)
            except Exception as exc:  # noqa: BLE001 - 单本失败不影响其它书
                log.warning("收录规则加入队列失败：%s：%s", book.title or book.id, exc)
                continue
            if duplicate is None:
                count += 1
        return count

    # —— 编辑窗口 ——

    def show_newbook_rules(self):
        existing = getattr(self, "_rules_dialog", None)
        if existing is not None:
            try:
                if existing.winfo_exists():
                    existing.deiconify()
                    existing.lift()
                    return existing
            except tk.TclError:
                pass
        dialog = tk.Toplevel(self.root)
        dialog.title("收录规则")
        dialog.transient(self.root)
        scale = float(getattr(self, "_ui_scale", 1.0) or 1.0)
        dialog.geometry("%dx%d" % (round(960 * scale), round(470 * scale)))
        dialog.minsize(round(720 * scale), round(340 * scale))
        ttk.Label(dialog, wraplength=round(920 * scale), justify="left", padding=(16, 14, 16, 8),
                  text="最近收录每次刷新（含后台自动刷新）发现新书时，按下面的规则从上到下匹配，命中第一条就按它处理："
                       "只标出、加入待开始，或直接下载。只处理本次刷新新出现的书，翻看旧页不会触发；"
                       "本地已有的书和已在队列的书自动跳过。符合规则的书在收录列表“下载状态”列显示 ◆ 和规则名。").pack(anchor="w")
        table = DataTable(dialog, columns=[("enabled", "启用", 52), ("name", "名称", 150), ("cond", "条件", 330),
                                           ("action", "动作", 90), ("limit", "每日上限", 72), ("count", "今日 / 累计", 86)],
                          height=8, show_tree=False, selectmode="browse")
        table.frame.pack(fill="both", expand=True, padx=16)
        table.set_empty_state("还没有收录规则。\n点“新建规则…”，例如：繁体、书名含“史”或“政治”、排除“穿书 快穿”、只要 EPUB、加入待开始。")
        status = tk.StringVar(master=dialog, value="")
        ttk.Label(dialog, textvariable=status, style="Muted.TLabel", padding=(16, 4, 16, 0)).pack(anchor="w")

        def render():
            keep = table.selected()
            table.clear()
            from datetime import date
            today = date.today().isoformat()
            for index, rule in enumerate(self._newbook_rules()):
                today_count = rule.get("today_count", 0) if rule.get("today") == today else 0
                table.add(("是" if rule.get("enabled", True) else "停用", rule["name"], rules_lib.describe(rule),
                           rules_lib.ACTIONS[rule["action"]],
                           ("%d 本" % rule["daily_limit"]) if rule.get("daily_limit") and rule["action"] != "mark" else "",
                           "%d / %d" % (today_count, rule.get("total", 0)) if rule["action"] != "mark" else ""),
                          iid=rule["id"], tags=(("odd",) if index % 2 else ()) + (() if rule.get("enabled", True) else ("muted",)))
            table.tree.selection_set([iid for iid in keep if table.exists(iid)])
        self._rules_dialog_refresh = render

        def chosen() -> Optional[Dict[str, Any]]:
            rows = table.selected() or ([table.tree.focus()] if table.tree.focus() else [])
            return next((rule for rule in self._newbook_rules() if rows and rule["id"] == rows[0]), None)

        def edit(event=None):
            rule = chosen()
            if rule is None:
                status.set("请先选择一条规则")
                return "break"
            self.edit_newbook_rule(rule, parent=dialog)
            return "break"

        def move(delta):
            rule = chosen()
            if rule is None:
                status.set("请先选择一条规则")
                return
            rules = self._newbook_rules()
            index = next(i for i, item in enumerate(rules) if item["id"] == rule["id"])
            target = max(0, min(len(rules) - 1, index + delta))
            rules.insert(target, rules.pop(index))
            self._save_newbook_rules(rules)
            table.tree.selection_set(rule["id"])

        def toggle():
            rule = chosen()
            if rule is None:
                status.set("请先选择一条规则")
                return
            self._save_newbook_rules([dict(item, enabled=not item.get("enabled", True)) if item["id"] == rule["id"] else item
                                      for item in self._newbook_rules()])

        def remove():
            rule = chosen()
            if rule is None:
                status.set("请先选择一条规则")
                return
            if not messagebox.askyesno("删除规则", "删除规则「%s」？" % rule["name"], parent=dialog):
                return
            self._save_newbook_rules([item for item in self._newbook_rules() if item["id"] != rule["id"]])

        def try_page():
            status.set(self.try_newbook_rules_on_page())

        controls = ttk.Frame(dialog, padding=16)
        controls.pack(fill="x")
        action_button(controls, text="新建规则…", icon="plus", role="primary",
                      command=lambda: self.edit_newbook_rule(None, parent=dialog)).pack(side="left")
        action_button(controls, text="编辑…", icon="edit", command=edit).pack(side="left", padx=(6, 0))
        action_button(controls, text="上移", icon="up", command=lambda: move(-1)).pack(side="left", padx=(6, 0))
        action_button(controls, text="下移", icon="down", command=lambda: move(1)).pack(side="left", padx=(6, 0))
        action_button(controls, text="启用 / 停用", icon="power", command=toggle).pack(side="left", padx=(6, 0))
        action_button(controls, text="删除", icon="trash", role="danger", command=remove).pack(side="left", padx=(6, 0))
        action_button(controls, text="关闭", command=dialog.destroy).pack(side="right")
        action_button(controls, text="用当前页试一试", icon="search", command=try_page).pack(side="right", padx=(0, 6))
        table.tree.bind("<Double-1>", edit)
        table.tree.bind("<Return>", edit)

        def closed(event):
            if event.widget is dialog:
                self._rules_dialog_refresh = None
                self._rules_dialog = None
        dialog.bind("<Destroy>", closed, add="+")
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        render()
        self._rules_dialog = dialog
        dialog._zlib_table = table
        dialog._zlib_status = status
        return dialog

    def try_newbook_rules_on_page(self) -> str:
        """在当前收录页上演示规则：打开“只看符合规则”，返回一句结果说明（不入队）。"""
        page = getattr(self, "_newbooks_raw_page", None)
        if page is None or not page.books:
            return "收录页还没有书目：先在“最近收录”刷新一次"
        rules = [rule for rule in self._newbook_rules() if rule.get("enabled", True)]
        if not rules:
            return "没有启用的规则"
        count = sum(1 for book in page.books if rules_lib.first_match(rules, book) is not None)
        self.set_newbooks_rule_only(True)
        self.show_page("newbooks")
        return "当前页 %d 本中有 %d 本符合规则，收录页已切到“只看符合规则”（试用不会加入队列）" % (len(page.books), count)

    def set_newbooks_rule_only(self, value: bool) -> None:
        var = getattr(self, "newbooks_rule_only", None)
        if var is not None and bool(var.get()) != bool(value):
            var.set(bool(value))
        if bool(getattr(self.ctx.settings, "newbooks_rule_only", False)) != bool(value):
            self.ctx.settings.newbooks_rule_only = bool(value)
            try:
                self.ctx.config_manager.save(self.ctx.settings)
            except OSError as exc:
                log.warning("保存收录筛选失败：%s", exc)
        if getattr(self, "_newbooks_raw_page", None) is not None:
            from .newbooks_tools import apply_local
            apply_local(self)

    def edit_newbook_rule(self, rule: Optional[Dict[str, Any]] = None, *, parent=None):
        """新建 / 编辑一条规则。返回 Toplevel（测试用 _zlib_* 属性取控件）。"""
        rule = dict(rule or rules_lib.new_rule(name="", action="planned"))
        creating = not any(item["id"] == rule["id"] for item in self._newbook_rules())
        dialog = tk.Toplevel(parent or self.root)
        dialog.title("新建收录规则" if creating else "编辑收录规则")
        dialog.transient(parent or self.root)
        dialog.resizable(False, False)
        body = ttk.Frame(dialog, padding=(18, 16, 18, 8))
        body.pack(fill="both", expand=True)
        variables = {key: tk.StringVar(master=dialog, value=str(rule.get(key) or ""))
                     for key in ("name", "include", "authors", "publishers", "exclude")}
        if creating or rule.get("name") == rules_lib.describe(rule)[:40]:
            variables["name"].set("")   # 自动命名的规则：留空，保存时按新条件重新命名
        variables["year_from"] = tk.StringVar(master=dialog, value=str(rule.get("year_from") or ""))
        variables["daily_limit"] = tk.StringVar(master=dialog, value=str(rule.get("daily_limit") or 0))
        action_var = tk.StringVar(master=dialog, value=rules_lib.ACTIONS[rule.get("action", "planned")])
        skip_var = tk.BooleanVar(master=dialog, value=bool(rule.get("skip_owned", True)))
        variant_vars = {code: tk.BooleanVar(master=dialog, value=code in rule.get("variants", []))
                        for code in rules_lib.VARIANTS}
        format_vars = {fmt: tk.BooleanVar(master=dialog, value=fmt in rule.get("formats", []))
                       for fmt in ("EPUB", "PDF", "MOBI", "AZW3")}
        rows = [("名称", "name", "留空则按条件自动命名"),
                ("书名 / 作者 / 出版社含", "include", "任一词即可，空格或逗号分隔；例：史 政治 社会"),
                ("作者含", "authors", "例：罗志田 王汎森"),
                ("出版社含", "publishers", "例：中华书局 联经 三联"),
                ("排除（含任一词就不要）", "exclude", "例：穿书 快穿 总裁 重生 小说"),
                ("出版年不早于", "year_from", "留空不限，例：2020")]
        for index, (label, key, hint) in enumerate(rows):
            ttk.Label(body, text=label).grid(row=index * 2, column=0, sticky="w", padx=(0, 12), pady=(6, 0))
            entry = ttk.Entry(body, textvariable=variables[key], width=46)
            entry.grid(row=index * 2, column=1, sticky="ew", pady=(6, 0))
            ttk.Label(body, text=hint, style="Muted.TLabel").grid(row=index * 2 + 1, column=1, sticky="w")
            if index == 1:
                entry.focus_set()
        row = len(rows) * 2
        ttk.Label(body, text="简繁").grid(row=row, column=0, sticky="w", pady=(8, 0))
        line = ttk.Frame(body)
        line.grid(row=row, column=1, sticky="w", pady=(8, 0))
        for code, var in variant_vars.items():
            ttk.Checkbutton(line, text=rules_lib.VARIANTS[code], variable=var).pack(side="left", padx=(0, 12))
        ttk.Label(line, text="都不勾 = 不限", style="Muted.TLabel").pack(side="left")
        ttk.Label(body, text="格式").grid(row=row + 1, column=0, sticky="w", pady=(8, 0))
        line = ttk.Frame(body)
        line.grid(row=row + 1, column=1, sticky="w", pady=(8, 0))
        for fmt, var in format_vars.items():
            ttk.Checkbutton(line, text=fmt, variable=var).pack(side="left", padx=(0, 12))
        ttk.Label(line, text="都不勾 = 不限", style="Muted.TLabel").pack(side="left")
        ttk.Label(body, text="符合时").grid(row=row + 2, column=0, sticky="w", pady=(10, 0))
        line = ttk.Frame(body)
        line.grid(row=row + 2, column=1, sticky="w", pady=(10, 0))
        ttk.Combobox(line, textvariable=action_var, values=list(rules_lib.ACTIONS.values()), state="readonly",
                     width=12).pack(side="left")
        ttk.Label(line, text="每日最多").pack(side="left", padx=(14, 4))
        ttk.Entry(line, textvariable=variables["daily_limit"], width=5).pack(side="left")
        ttk.Label(line, text="本（0 = 不限）", style="Muted.TLabel").pack(side="left", padx=(4, 0))
        ttk.Checkbutton(body, text="本地已有这本书（任何版本）时跳过", variable=skip_var).grid(
            row=row + 3, column=1, sticky="w", pady=(8, 0))
        preview = tk.StringVar(master=dialog, value="")
        ttk.Label(body, textvariable=preview, style="Muted.TLabel", wraplength=640, justify="left").grid(
            row=row + 4, column=0, columnspan=2, sticky="w", pady=(10, 0))
        message = tk.StringVar(master=dialog, value="")
        ttk.Label(body, textvariable=message, style="Error.TLabel").grid(row=row + 5, column=0, columnspan=2, sticky="w")

        def collect() -> Dict[str, Any]:
            year = variables["year_from"].get().strip()
            limit = variables["daily_limit"].get().strip() or "0"
            if year and (not year.isdigit() or not 1000 <= int(year) <= 9999):
                raise ValueError("出版年请填四位数字，或留空")
            if not limit.isdigit():
                raise ValueError("每日上限请填数字（0 = 不限）")
            action = next(key for key, label in rules_lib.ACTIONS.items() if label == action_var.get())
            draft = rules_lib.normalize_rule(dict(
                rule, name=variables["name"].get().strip(), include=variables["include"].get(),
                authors=variables["authors"].get(), publishers=variables["publishers"].get(),
                exclude=variables["exclude"].get(), year_from=int(year or 0), daily_limit=int(limit),
                variants=[code for code, var in variant_vars.items() if var.get()],
                formats=[fmt for fmt, var in format_vars.items() if var.get()],
                action=action, skip_owned=bool(skip_var.get())))
            if action == "download" and rules_lib.is_empty(draft):
                raise ValueError("没有任何条件的规则会匹配所有新书，不能设为“直接下载”：请至少填一个条件")
            return draft

        def update_preview(*args):
            try:
                draft = collect()
            except ValueError as exc:
                message.set(str(exc))
                return
            message.set("")
            page = getattr(self, "_newbooks_raw_page", None)
            books = list(getattr(page, "books", []) or [])
            if not books:
                preview.set("条件：%s（收录页刷新后可在这里预览命中的书）" % rules_lib.describe(draft))
                return
            hits = [book for book in books if rules_lib.matches(draft, book)]
            preview.set("条件：%s\n当前收录页 %d 本中命中 %d 本%s" % (
                rules_lib.describe(draft), len(books), len(hits),
                "：" + "、".join(book.title for book in hits[:6]) + ("…" if len(hits) > 6 else "") if hits else ""))
        for var in list(variables.values()) + [action_var, skip_var] + list(variant_vars.values()) + list(format_vars.values()):
            var.trace_add("write", update_preview)

        def save():
            try:
                draft = collect()
            except ValueError as exc:
                message.set(str(exc))
                return
            rules = self._newbook_rules()
            if creating:
                if len(rules) >= rules_lib.MAX_RULES:
                    message.set("最多 %d 条规则" % rules_lib.MAX_RULES)
                    return
                rules.append(draft)
            else:
                rules = [draft if item["id"] == draft["id"] else item for item in rules]
            self._save_newbook_rules(rules)
            log.info("%s收录规则「%s」：%s，%s", "新建" if creating else "修改", draft["name"],
                     rules_lib.describe(draft), rules_lib.ACTIONS[draft["action"]])
            dialog.destroy()

        controls = ttk.Frame(dialog, padding=(18, 8, 18, 16))
        controls.pack(fill="x")
        action_button(controls, text="取消", command=dialog.destroy).pack(side="right")
        action_button(controls, text="保存", icon="check", role="primary", command=save).pack(side="right", padx=(0, 8))
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        dialog.bind("<Return>", lambda event: save())
        update_preview()
        dialog._zlib_vars = variables
        dialog._zlib_action = action_var
        dialog._zlib_variants = variant_vars
        dialog._zlib_formats = format_vars
        dialog._zlib_save = save
        dialog._zlib_preview = preview
        dialog._zlib_message = message
        return dialog
