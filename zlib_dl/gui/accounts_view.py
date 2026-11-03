# -*- coding: utf-8 -*-
"""账户管理页面：多账户池的增删改查、重登、刷新、启用/禁用、测试。"""

from __future__ import annotations

import re
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Dict, List

from ..logs import log
from .widgets import action_button, DataTable, ask_string, format_quota


def parse_cookie_input(text: str) -> Dict[str, str]:
    """解析 "remix_userid=..; remix_userkey=.." 或换行分隔的键值对。"""
    result: Dict[str, str] = {}
    text = (text or "").strip()
    if not text:
        return result
    # 先整体尝试；否则按行/分号拆
    for chunk in re.split(r"[;\n\r]+", text):
        chunk = chunk.strip()
        if not chunk or "=" not in chunk:
            continue
        key, _, value = chunk.partition("=")
        key, value = key.strip(), value.strip().strip('"')
        if key:
            result[key] = value
    return result


class AccountsMixin:
    def _build_accounts_page(self, parent) -> None:
        ttk.Label(parent, text="账户管理", style="Heading.TLabel").pack(anchor="w", pady=(0, 10))
        toolbar = ttk.Frame(parent)
        toolbar.pack(fill="x", pady=(0, 6))
        action_button(toolbar, text="添加账户", command=self.add_account_dialog).pack(side="left", padx=2)
        secondary = ttk.Frame(parent)
        secondary.pack(fill='x', pady=(0, 6))
        self.account_action_buttons = {}
        for row, label, callback in [(toolbar, '重新登录', self.relogin_selected_account),
                (toolbar, '刷新状态', lambda: self.refresh_accounts(selected_only=True)),
                (secondary, '启用/禁用', self.toggle_selected_account),
                (secondary, '测试账户', self.test_selected_account),
                (secondary, '修改备注', self.rename_selected_account),
                (secondary, '删除账户', self.delete_selected_account)]:
            button = action_button(row, text=label, command=callback)
            button.pack(side='left', padx=2)
            self.account_action_buttons[label] = button
        action_button(toolbar, text="刷新全部", command=lambda: self.refresh_accounts(selected_only=False)).pack(side="left", padx=2)

        # 第一列为序号（原来的图片列只显示一个“户”字，没有信息量）
        # 列较多（1286px）而最小窗口只有 786px：邮箱与最近错误默认隐藏（右键“显示列”可开），
        # 错误信息通过悬停提示与“测试账户”查看，不再占着一屏宽度。
        self.accounts_table = DataTable(parent, columns=[
            ("no", "序号", 52), ("name", "账号", 180), ("status", "状态", 130), ("today", "今日已用", 92),
            ("remaining", "今日剩余", 92), ("domain", "当前域名", 160), ("last_used", "最近使用", 150),
            ("email", "邮箱", 190), ("last_error", "最近错误", 240),
        ], height=18, on_double_click=lambda event: self.test_selected_account(), show_tree=False)
        self.accounts_table.configure_layout(
            ["no", "name", "status", "today", "remaining", "domain", "last_used"],
            saved=self.ctx.settings.table_layouts.get("accounts"),
            # 默认可见列合计要能装进最小窗口的 786px（原本 852px 会出横向滚动）
            column_widths={"no": 48, "name": 160, "status": 116, "today": 84, "remaining": 84,
                           "domain": 132, "last_used": 118, "email": 190, "last_error": 240},
            on_change=lambda layout: self._save_table_layout("accounts", layout))
        self.accounts_table.tree.column("no", anchor="center")
        for key in ("today", "remaining"):
            self.accounts_table.tree.column(key, anchor="center")
        self.accounts_table.frame.pack(fill="both", expand=True)
        self.accounts_table.set_empty_state("还没有账户。\n添加自己的 Z-Library 账户后即可下载，密码不会保存。",
                                            action_text="添加第一个账户", command=self.add_account_dialog, icon="plus")
        self.accounts_status_var = tk.StringVar(master=self.root, value="")
        ttk.Label(parent, textvariable=self.accounts_status_var, style="Muted.TLabel").pack(
            side="bottom", before=self.accounts_table.frame, fill="x", pady=(6, 0))
        self._account_ids: Dict[str, str] = {}
        self.accounts_table.tree.bind('<<TreeviewSelect>>', self.sync_account_actions)
        self.sync_account_actions()

    def sync_account_actions(self, event=None):
        count = len(self._selected_account_ids())
        for label, button in self.account_action_buttons.items():
            enabled = count == 1 if label in ('重新登录', '修改备注', '测试账户') else count > 0
            button.configure(state='normal' if enabled else 'disabled')

    def _on_show_accounts(self) -> None:
        self._refresh_accounts_table()

    # —— 表格 ——

    def _refresh_accounts_table(self) -> None:
        table = getattr(self, "accounts_table", None)
        if table is None:
            return
        selected = table.selected()
        table.clear()
        self._account_ids.clear()
        accounts = self.ctx.accounts.accounts()
        for index, account in enumerate(accounts):
            iid = "acc-" + account.record.id
            self._account_ids[iid] = account.record.id
            today, remaining = format_quota(account.record)
            tags = ("odd",) if index % 2 else ()
            if not account.record.enabled:
                tags = tags + ("disabled",)
            table.add((
                index + 1,
                account.display_name,
                account.status.label,
                today,
                remaining,
                account.record.domain or account.session.domain or "（自动）",
                account.record.last_used_at or account.record.last_success_at or "",
                account.record.email,
                account.record.last_error,
            ), iid=iid, tags=tags)
        self.accounts_status_var.set("共 %d 个账户（%d 个启用）" % (
            len(accounts), len([a for a in accounts if a.record.enabled])))
        table.tree.selection_set([i for i in selected if table.exists(i)])
        self.sync_account_actions()

    def _selected_account_ids(self) -> List[str]:
        table = getattr(self, "accounts_table", None)
        if table is None:
            return []
        return [self._account_ids[iid] for iid in table.selected() if iid in self._account_ids]

    # —— 增删改 ——

    def add_account_dialog(self) -> None:
        from .login_dialog import show_login_dialog
        show_login_dialog(self)

    def delete_selected_account(self) -> None:
        ids = self._selected_account_ids()
        if not ids:
            self.toast("请先选择账户", 'warning')
            return
        account = self.ctx.accounts.get(ids[0])
        if account is None:
            return
        if not messagebox.askyesno("删除账户", "确定删除账户「%s」吗？\n会话文件会一并删除。" % account.display_name,
                                   parent=self.root):
            return
        self.ctx.accounts.delete_account(ids[0])
        self._refresh_accounts_table()

    def rename_selected_account(self) -> None:
        ids = self._selected_account_ids()
        if not ids:
            self.toast("请先选择账户", 'warning')
            return
        account = self.ctx.accounts.get(ids[0])
        name = ask_string(self.root, "修改备注", "账户备注名称：", initial=account.display_name if account else "")
        if name:
            self.ctx.accounts.rename_account(ids[0], name)
            self._refresh_accounts_table()

    def toggle_selected_account(self) -> None:
        ids = self._selected_account_ids()
        if not ids:
            self.toast("请先选择账户", 'warning')
            return
        for account_id in ids:
            account = self.ctx.accounts.get(account_id)
            if account is not None:
                self.ctx.accounts.set_enabled(account_id, not account.record.enabled)
        self._refresh_accounts_table()

    # —— 登录 / 刷新 / 测试 ——

    def relogin_selected_account(self) -> None:
        ids = self._selected_account_ids()
        if not ids:
            self.toast("请先选择账户", 'warning')
            return
        self.relogin_account(ids[0])

    def relogin_account(self, account_id: str) -> None:
        """对指定账户打开重新登录对话框（账户管理页与队列失败任务右键共用）。"""
        if not account_id or self.ctx.accounts.get(account_id) is None:
            self.toast("该账户不存在或已被删除", 'warning')
            return
        from .login_dialog import show_login_dialog
        show_login_dialog(self, account_id=account_id)

    def refresh_accounts(self, *, selected_only: bool) -> None:
        ids = self._selected_account_ids() if selected_only else \
            [a.record.id for a in self.ctx.accounts.accounts() if a.record.enabled]
        if not ids:
            self.toast("没有可刷新的账户", 'warning')
            return
        busy = self.show_busy("刷新状态", "正在刷新 %d 个账户的额度…" % len(ids))

        def work():
            # 有界并发：10 个账户逐个请求会很慢，并发后整体时长明显缩短。
            from concurrent.futures import ThreadPoolExecutor

            def one(account_id):
                try:
                    limit = self.ctx.accounts.refresh_status(account_id, force=True)
                    return account_id, "剩余 %s" % limit.daily_remaining
                except BaseException as exc:  # noqa: BLE001
                    return account_id, str(exc)

            with ThreadPoolExecutor(max_workers=min(4, len(ids)), thread_name_prefix="zlib-refresh") as pool:
                return dict(pool.map(one, ids))

        def done(results):
            self.hide_busy(busy)
            self._refresh_accounts_table()
            log.info("账户刷新完成：%s", results)
            self._record_quota_notice(results)
            diagnosis = self.report_site_block(results)
            messagebox.showinfo("刷新状态", (diagnosis + "\n\n" if diagnosis else "") + "刷新完成：\n" + "\n".join(
                "%s：%s" % ((self.ctx.accounts.get(account_id).display_name if self.ctx.accounts.get(account_id) else account_id), result)
                for account_id, result in results.items()), parent=self.root)

        self.run_async(work, on_done=done, on_error=lambda exc: self.hide_busy(busy), name="刷新账户状态")

    def _record_quota_notice(self, results) -> None:
        """刷新额度后只提醒一次“某个账户额度已用完”，不重复刷屏。

        同一账户在额度恢复前不再重复记录；额度恢复（>0）时清掉标记，
        下次再耗尽会重新提醒。
        """
        add_notice = getattr(self, "_add_notice", None)
        if add_notice is None:
            return
        exhausted = getattr(self, "_quota_exhausted_accounts", None)
        if exhausted is None:
            exhausted = self._quota_exhausted_accounts = set()
        for account_id, result in (results or {}).items():
            account = self.ctx.accounts.get(account_id)
            name = account.display_name if account is not None else account_id
            if isinstance(result, str) and ("额度已用完" in result or "额度不足" in result):
                if account_id not in exhausted:
                    exhausted.add(account_id)
                    add_notice("quota", "%s 今日额度已用完" % name, "明天恢复，或添加其它账户继续下载。")
            elif account is not None and account.record.downloads_remaining > 0:
                exhausted.discard(account_id)

    def test_selected_account(self) -> None:
        ids = self._selected_account_ids()
        if not ids:
            self.toast("请先选择账户", 'warning')
            return
        account_id = ids[0]
        busy = self.show_busy("测试账户", "正在连接并读取额度…")

        def work():
            limit = self.ctx.accounts.refresh_status(account_id, force=True)
            account = self.ctx.accounts.get(account_id)
            return account, limit

        def done(result):
            self.hide_busy(busy)
            account, limit = result
            self._refresh_accounts_table()
            messagebox.showinfo("测试账户", "账户：%s\n状态：%s\n今日已用：%d\n今日额度：%d\n剩余：%d\n域名：%s" % (
                account.display_name, account.status.label, limit.daily_amount,
                limit.daily_allowed, limit.daily_remaining, account.record.domain), parent=self.root)

        def failed(exc):
            self.hide_busy(busy)
            self._refresh_accounts_table()
            messagebox.showerror("测试账户失败", "%s" % exc, parent=self.root)

        self.run_async(work, on_done=done, on_error=failed, name="测试账户", silent_error=True)
