# -*- coding: utf-8 -*-
"""首次启动向导：下载目录 → 添加账户 → 试搜一本书（只对全新数据目录出现）。

每一步都立即写回设置；完成、跳过、Esc 或关闭窗口都会记下 first_run_done，
下次启动不再打扰。已有设置（老用户升级）不会看到这个向导。
"""
from __future__ import annotations

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .. import config
from .widgets import action_button


class FirstRunWizard:
    STEPS = ("下载目录", "添加账户", "试搜一本书")

    def __init__(self, app) -> None:
        self.app = app
        self.root = app.root
        self.step = 0
        self.closed = False
        self.window = tk.Toplevel(self.root)
        self.window.title("欢迎使用 %s" % config.APP_NAME)
        self.window.transient(self.root)
        self.window.resizable(False, False)
        self.dir_var = tk.StringVar(master=self.window,
                                    value=app.ctx.settings.download_dir or config.default_download_dir())
        self.account_var = tk.StringVar(master=self.window, value="")
        self.query_var = tk.StringVar(master=self.window, value="")
        self.frames = []
        # 布局：左侧步骤条（深色，与主窗口侧栏同色）+ 右侧内容；按钮统一放在底部一行
        outer = ttk.Frame(self.window)
        outer.pack(fill="both", expand=True)
        rail = ttk.Frame(outer, style="Sidebar.TFrame", width=170)
        rail.pack(side="left", fill="y")
        ttk.Label(rail, text="开始使用", style="WizardTitle.TLabel").pack(fill="x")
        self.step_items = []
        for index, name in enumerate(self.STEPS):
            item = ttk.Label(rail, text="%d　%s" % (index + 1, name), style="WizardStep.TLabel", cursor="hand2")
            item.pack(fill="x")
            item.bind("<Button-1>", lambda event, target=index: self.go_to(target))
            self.step_items.append(item)
        content = ttk.Frame(outer)
        content.pack(side="left", fill="both", expand=True)
        body = ttk.Frame(content, padding=(22, 18, 22, 12))
        body.pack(fill="both", expand=True)
        ttk.Label(body, text="三步开始使用 %s" % config.APP_NAME, style="Heading.TLabel").pack(anchor="w")
        self.step_label = ttk.Label(body, text="", style="Muted.TLabel")
        self.step_label.pack(anchor="w", pady=(4, 14))
        self._build_dir_step(body)
        self._build_account_step(body)
        self._build_search_step(body)
        ttk.Separator(content, orient="horizontal").pack(fill="x", side="bottom")
        nav = ttk.Frame(self.window, style="WizardFooter.TFrame", padding=(14, 10))
        nav.pack(fill="x", side="bottom", before=outer)
        self.skip_button = action_button(nav, text="以后再说", command=self.skip)
        self.skip_button.pack(side="left")
        self.next_button = action_button(nav, text="下一步", icon="right", role="accent", command=self.next_step)
        self.next_button.pack(side="right")
        self.back_button = action_button(nav, text="上一步", icon="left", command=self.previous_step)
        self.back_button.pack(side="right", padx=6)
        content.configure(width=440)
        self.window.protocol("WM_DELETE_WINDOW", self.skip)
        self.window.bind("<Escape>", lambda event: self.skip())
        self._refresh()
        self._center()

    # —— 三步内容 ——

    def _step_frame(self, body):
        frame = ttk.Frame(body)
        self.frames.append(frame)
        return frame

    def _build_dir_step(self, body) -> None:
        frame = self._step_frame(body)
        ttk.Label(frame, text="把电子书保存到哪里？").pack(anchor="w")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(8, 4))
        self.dir_entry = ttk.Entry(row, textvariable=self.dir_var)
        self.dir_entry.pack(side="left", fill="x", expand=True)
        action_button(row, text="浏览…", icon="folder", command=self.browse_directory).pack(side="left", padx=6)
        ttk.Label(frame, text="下载完成的文件保存在这里；以后可在“设置”里修改。",
                  style="Muted.TLabel").pack(anchor="w")

    def _build_account_step(self, body) -> None:
        frame = self._step_frame(body)
        ttk.Label(frame, text="添加自己的 Z-Library 账户").pack(anchor="w")
        self.account_label = ttk.Label(frame, text="", style="Muted.TLabel")
        self.account_label.pack(anchor="w", pady=(8, 4))
        action_button(frame, text="添加账户…", icon="plus", command=self.add_account).pack(anchor="w")
        ttk.Label(frame, text="账户密码不会保存；也可以稍后在“账户”页添加。",
                  style="Muted.TLabel").pack(anchor="w", pady=(8, 0))

    def _build_search_step(self, body) -> None:
        frame = self._step_frame(body)
        ttk.Label(frame, text="试搜一本书").pack(anchor="w")
        row = ttk.Frame(frame)
        row.pack(fill="x", pady=(8, 4))
        self.query_entry = ttk.Entry(row, textvariable=self.query_var)
        self.query_entry.pack(side="left", fill="x", expand=True)
        self.query_entry.bind("<Return>", lambda event: self.search_now())
        action_button(row, text="搜索这本书", icon="search", role="accent",
                      command=self.search_now).pack(side="left", padx=6)
        ttk.Label(frame, text="输入书名 / 作者 / ISBN，回车查找；下载次数以网站返回的额度为准。",
                  style="Muted.TLabel").pack(anchor="w")

    # —— 步骤控制 ——

    def go_to(self, target: int) -> None:
        """点左侧步骤直接跳转；往后跳时第一步的目录要先能保存。"""
        if target == self.step or not 0 <= target < len(self.STEPS):
            return
        if self.step == 0 and target > 0 and not self._save_directory():
            return
        self.step = target
        self._refresh()

    def _refresh(self) -> None:
        for index, item in enumerate(getattr(self, "step_items", ())):
            style = ("WizardStepActive.TLabel" if index == self.step else
                     "WizardStepDone.TLabel" if index < self.step else "WizardStep.TLabel")
            mark = "✓" if index < self.step else str(index + 1)
            item.configure(style=style, text="%s　%s" % (mark, self.STEPS[index]))
        for index, frame in enumerate(self.frames):
            if index == self.step:
                frame.pack(fill="x")
            else:
                frame.pack_forget()
        self.step_label.configure(text="第 %d / %d 步 · %s" % (
            self.step + 1, len(self.STEPS), self.STEPS[self.step]))
        self.back_button.configure(state="normal" if self.step else "disabled")
        self.next_button.configure(text="完成" if self.step == len(self.STEPS) - 1 else "下一步")
        if self.step == 1:
            count = self.app.ctx.accounts.count()
            self.account_label.configure(text="当前已添加 %d 个账户。" % count if count
                                         else "还没有账户：下载前需要至少一个可用账户。")
        if self.step == 2:
            try:
                self.query_entry.focus_set()
            except tk.TclError:
                pass

    def next_step(self) -> None:
        if self.step == 0 and not self._save_directory():
            return
        if self.step >= len(self.STEPS) - 1:
            self.finish()
            return
        self.step += 1
        self._refresh()

    def previous_step(self) -> None:
        if self.step <= 0:
            return
        self.step -= 1
        self._refresh()

    # —— 各步动作 ——

    def browse_directory(self) -> None:
        chosen = filedialog.askdirectory(parent=self.window, initialdir=self.dir_var.get() or os.path.expanduser("~"))
        if chosen:
            self.dir_var.set(chosen)

    def add_account(self) -> None:
        self.app.add_account_dialog()
        try:
            job = self.window.after(500, self._refresh)
            self.window.bind("<Destroy>", lambda event: event.widget is self.window and self._cancel_after(job), add="+")
        except tk.TclError:
            pass

    def _cancel_after(self, job) -> None:
        try:
            self.window.after_cancel(job)
        except (tk.TclError, ValueError):
            pass

    def _save_directory(self) -> bool:
        path = str(self.dir_var.get() or "").strip().strip('"')
        if not path:
            messagebox.showwarning("下载目录", "请选择保存电子书的目录", parent=self.window)
            return False
        try:
            path = os.path.abspath(os.path.expanduser(os.path.expandvars(path)))
            os.makedirs(path, exist_ok=True)
        except OSError as exc:
            messagebox.showerror("下载目录", "无法使用这个目录：%s" % exc, parent=self.window)
            return False
        self.dir_var.set(path)
        try:
            self.app.ctx.update_settings(download_dir=path)
        except Exception as exc:  # noqa: BLE001 - 目录已能写入，仅记忆失败
            messagebox.showerror("下载目录", "目录可用，但保存设置失败：%s" % exc, parent=self.window)
            return False
        return True

    def search_now(self) -> None:
        if self.step == 0 and not self._save_directory():
            return
        query = str(self.query_var.get() or "").strip()
        self._close(mark_done=True)
        if not self.app.ctx.accounts.count():
            messagebox.showinfo("试搜一本书", "还没有添加账户：先在“账户”页添加并登录后再搜索。", parent=self.root)
            self.app.show_page("accounts")
            return
        self.app.show_page("search")
        if query:
            self.app.search_var.set(query)
            self.app.do_search(1)
        else:
            self.app.search_entry.focus_set()

    def finish(self) -> None:
        if self.step == 0 and not self._save_directory():
            return
        self._close(mark_done=True)

    def skip(self) -> None:
        self._close(mark_done=True)

    def _close(self, *, mark_done: bool) -> None:
        if self.closed:
            return
        self.closed = True
        if mark_done:
            try:
                self.app.ctx.update_settings(first_run_done=True)
            except Exception:  # noqa: BLE001 - 记忆失败下次最多再出现一次
                pass
        try:
            self.window.destroy()
        except tk.TclError:
            pass

    def _center(self) -> None:
        try:
            self.window.update_idletasks()
            width, height = self.window.winfo_reqwidth(), self.window.winfo_reqheight()
            x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - width) // 2)
            y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - height) // 3)
            self.window.geometry("+%d+%d" % (x, y))
        except tk.TclError:
            pass


def show_first_run_wizard(app) -> FirstRunWizard:
    """打开首次启动向导；已打开时把原窗口置顶返回。"""
    existing = getattr(app, "_first_run_wizard", None)
    if existing is not None:
        try:
            if existing.window.winfo_exists():
                existing.window.lift()
                return existing
        except tk.TclError:
            pass
    wizard = FirstRunWizard(app)
    app._first_run_wizard = wizard
    return wizard
