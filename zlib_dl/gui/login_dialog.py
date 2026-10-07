"""添加和重新登录共用表单，失败保留输入，成功后关闭。"""
import re
import tkinter as tk
from tkinter import ttk

from ..domains import parse_allowed_domain
from ..secrets import redact
from .widgets import action_button


def show_login_dialog(host, *, account_id=""):
    from .accounts_view import parse_cookie_input
    account = host.ctx.accounts.get(account_id) if account_id else None
    dialog = tk.Toplevel(host.root)
    dialog.title("重新登录" if account_id else "添加账户")
    dialog.transient(host.root)
    dialog.resizable(False, False)
    frame = ttk.Frame(dialog, padding=16)
    frame.pack(fill="both", expand=True)
    fields = {key: tk.StringVar(master=dialog) for key in ("name", "email", "password", "cookies", "domain")}
    if account:
        fields["name"].set(account.display_name)
        fields["email"].set(account.record.email)
        fields["domain"].set(account.record.domain)
    mode = tk.StringVar(master=dialog, value="email")
    modes = ttk.Frame(frame)
    modes.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 10))
    email_frame, cookie_frame = ttk.Frame(frame), ttk.Frame(frame)
    ttk.Label(frame, text="备注名称").grid(row=1, column=0, sticky="w", padx=(0, 12))
    ttk.Entry(frame, textvariable=fields["name"], width=48).grid(row=1, column=1, pady=4)
    ttk.Label(email_frame, text="邮箱").grid(row=0, column=0, sticky="w", padx=(0, 12))
    email_entry = ttk.Entry(email_frame, textvariable=fields["email"], width=48)
    email_entry.grid(row=0, column=1, pady=4)
    ttk.Label(email_frame, text="密码").grid(row=1, column=0, sticky="w", padx=(0, 12))
    password_entry = ttk.Entry(email_frame, textvariable=fields["password"], width=48, show="*")
    password_entry.grid(row=1, column=1, pady=4)
    ttk.Label(cookie_frame, text="Cookie").grid(row=0, column=0, sticky="w", padx=(0, 12))
    cookie_entry = ttk.Entry(cookie_frame, textvariable=fields["cookies"], width=48, show="*")
    cookie_entry.grid(row=0, column=1, pady=4)
    ttk.Label(cookie_frame, text="填写 remix_userid 和 remix_userkey，以分号分隔", style="Muted.TLabel").grid(
        row=1, column=0, columnspan=2, sticky="w", pady=4)

    def change_mode():
        email_frame.grid_forget()
        cookie_frame.grid_forget()
        selected = email_frame if mode.get() == "email" else cookie_frame
        selected.grid(row=2, column=0, columnspan=2, sticky="ew", pady=4)

    ttk.Radiobutton(modes, text="邮箱登录", value="email", variable=mode, command=change_mode).pack(side="left", padx=(0, 18))
    ttk.Radiobutton(modes, text="Cookie 登录", value="cookie", variable=mode, command=change_mode).pack(side="left")
    reveal = tk.BooleanVar(master=dialog, value=False)
    def show_secret():
        for entry in (password_entry, cookie_entry):
            entry.configure(show="" if reveal.get() else "*")
    ttk.Checkbutton(frame, text="显示密码 / Cookie", variable=reveal, command=show_secret).grid(
        row=3, column=0, columnspan=2, sticky="w", pady=4)
    advanced = tk.BooleanVar(master=dialog, value=False)
    advanced_frame = ttk.Frame(frame)
    ttk.Label(advanced_frame, text="域名").pack(side="left", padx=(0, 12))
    ttk.Entry(advanced_frame, textvariable=fields["domain"], width=48).pack(side="left")
    def show_advanced():
        if advanced.get():
            advanced_frame.grid(row=5, column=0, columnspan=2, sticky="w", pady=4)
        else:
            advanced_frame.grid_forget()
    ttk.Checkbutton(frame, text="高级选项：指定域名（默认自动选择）", variable=advanced,
                    command=show_advanced).grid(row=4, column=0, columnspan=2, sticky="w", pady=4)
    ttk.Label(frame, text="密码仅用于本次登录。登录会话使用当前 Windows 用户的加密保护。",
              style="Muted.TLabel", wraplength=500).grid(row=6, column=0, columnspan=2, sticky="w", pady=(10, 4))
    error = tk.StringVar(master=dialog)
    ttk.Label(frame, textvariable=error, style="Error.TLabel", wraplength=500).grid(
        row=7, column=0, columnspan=2, sticky="w", pady=4)
    state = {"busy": False, "fields": fields, "mode": mode, "error": error, "dialog": dialog,
             "password_entry": password_entry, "cookie_entry": cookie_entry,
             "reveal": reveal, "show_secret": show_secret, "change_mode": change_mode}
    host._login_dialog_state = state

    def close():
        if state["busy"]:
            error.set("正在验证登录，请等待请求结束。")
        else:
            fields["password"].set("")
            fields["cookies"].set("")
            dialog.destroy()

    def submit():
        if state["busy"]:
            return
        name, email = fields["name"].get().strip(), fields["email"].get().strip()
        password = fields["password"].get()
        cookies = parse_cookie_input(fields["cookies"].get()) if mode.get() == "cookie" else None
        if mode.get() == "email" and (not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email) or not password):
            error.set("请输入有效邮箱和密码。")
            return
        if mode.get() == "cookie" and not (cookies.get("remix_userid") and cookies.get("remix_userkey")):
            error.set("Cookie 需要同时包含 remix_userid 和 remix_userkey。")
            return
        try:
            domain = parse_allowed_domain(fields["domain"].get().strip()) if fields["domain"].get().strip() else ""
        except Exception as exc:
            error.set(redact(exc))
            return
        state["busy"] = True
        submit_button.configure(state="disabled")
        cancel_button.configure(state="disabled")
        error.set("正在登录 / 验证会话…")

        def work():
            if account_id:
                if cookies:
                    return host.ctx.accounts.login_cookie_account(account_id, cookies, domain=domain)
                return host.ctx.accounts.login_account(account_id, email, password, domain=domain)
            return host.ctx.accounts.add_account(name=name, email=email if not cookies else "",
                password=password if not cookies else "", cookies=cookies, domain=domain)

        def done(result):
            state["busy"] = False
            host._refresh_accounts_table()
            if dialog.winfo_exists():
                close()

        def failed(exc):
            state["busy"] = False
            if dialog.winfo_exists():
                submit_button.configure(state="normal")
                cancel_button.configure(state="normal")
                error.set("登录失败：%s。请检查输入后重试。" % redact(exc))
            host._refresh_accounts_table()

        host.run_async(work, on_done=done, on_error=failed, name="账户登录", silent_error=True)

    buttons = ttk.Frame(frame)
    buttons.grid(row=8, column=0, columnspan=2, sticky="e", pady=(12, 0))
    submit_button = action_button(buttons, text="登录" if account_id else "添加", icon="user", command=submit, role="primary")
    submit_button.pack(side="right", padx=4)
    cancel_button = action_button(buttons, text="取消", command=close)
    cancel_button.pack(side="right")
    state["submit_button"] = submit_button
    dialog.protocol("WM_DELETE_WINDOW", close)
    change_mode()
    email_entry.focus_set()
    dialog.bind("<Return>", lambda event: submit())
    dialog.grab_set()
    return dialog
