"""批量入队使用一次重复策略，汇总每本结果并撤销未开始的任务。"""
import tkinter as tk
import uuid
from tkinter import ttk

from .. import config
from ..logs import log
from .widgets import action_button


def ask_duplicates(host, records):
    dialog = tk.Toplevel(host.root)
    dialog.title("本批次已有下载")
    dialog.transient(host.root)
    answer = {"value": "cancel"}
    ttk.Label(dialog, text="本批次 %d 本的本地文件已存在，请统一选择处理方式。" % len(records),
              padding=14).pack(anchor="w")
    text = tk.Text(dialog, width=64, height=min(10, max(3, len(records))), wrap="word")
    text.pack(fill="both", expand=True, padx=14)
    text.insert("1.0", "\n".join(book.title or book.id for book in records))
    text.configure(state="disabled")
    def choose(value):
        answer["value"] = value
        dialog.destroy()
    controls = ttk.Frame(dialog, padding=14)
    controls.pack(fill="x")
    for label, value, role in (("跳过已下载", "skip", "primary"),
                               ("统一重新下载", "redownload", "accent"), ("取消本批", "cancel", "secondary")):
        action_button(controls, text=label, icon="check", role=role,
                      command=lambda v=value: choose(v)).pack(side="left", padx=4)
    dialog.grab_set()
    dialog.wait_window()
    return answer["value"]


def enqueue_batch(host, books, *, source="search", parent=None, planned=False, download_mode=""):
    if not books or getattr(host, "_batch_submitting", False):
        return 0
    host._batch_submitting = True
    result = {"batch_id": uuid.uuid4().hex[:12], "added": 0, "queued": 0,
              "downloaded": 0, "failed": 0, "undone": 0, "details": []}
    manager = host.ctx.downloads
    variable = getattr(host, source + "_download_mode_var", None)
    mode = next((key for key, label in config.DOWNLOAD_MODES.items()
                 if variable and label == variable.get()),
                "selected" if source == "history" else host.ctx.settings.download_mode)
    if download_mode in config.DOWNLOAD_MODES:
        mode = download_mode
    try:
        duplicates = []
        if len(books) > 1:
            for book in books:
                if manager.queue.find_active_book(book) is not None:
                    continue
                if mode != "selected" and book.extension.lower().lstrip(".") != "epub":
                    continue
                entry = host.ctx.db.find_download(book.id, book.hash, book.extension, exact=True) or manager.find_saved_task(book)
                if entry:
                    import os
                    if os.path.isfile(entry.get("file_path") or ""):
                        duplicates.append(book)
        if len(books) >= 20 and host.ctx.settings.show_batch_plan:
            policy = show_plan(host, books, mode, duplicates, planned)
        else:
            policy = host._ask_batch_duplicates(duplicates) if duplicates else "skip"
        if policy == "cancel":
            return 0
        for book in books:
            detail = {"title": book.title or book.id, "book_id": book.id, "mode": mode}
            try:
                task, duplicate = manager.add_book(book, source=source, download_mode=mode,
                                                   batch_id=result["batch_id"], force=policy == "redownload", planned=planned)
                if duplicate and duplicate.get("duplicate_kind") == "queued":
                    result["queued"] += 1
                    detail["status"] = "已在队列，跳过"
                elif duplicate:
                    choice = host._ask_duplicate(duplicate, book) if len(books) == 1 else "cancel"
                    if choice == "open_file":
                        host.open_path(duplicate.get("file_path", ""))
                    elif choice == "open_dir":
                        import os
                        host.open_directory(os.path.dirname(duplicate.get("file_path", "")))
                    if choice == "redownload":
                        task.force_download = True
                        if manager.queue.add(task) is task:
                            result["added"] += 1
                            detail.update(status="已加入", task_id=task.id)
                        else:
                            result["queued"] += 1
                            detail["status"] = "已在队列，跳过"
                    else:
                        result["downloaded"] += 1
                        detail["status"] = "本地已下载，跳过"
                else:
                    result["added"] += 1
                    detail.update(status="已加入", task_id=task.id)
            except Exception as exc:
                from ..secrets import redact
                result["failed"] += 1
                detail.update(status="入队失败", error=redact(exc))
            result["details"].append(detail)
        host._last_batch_result = result
        button = getattr(host, "batch_result_button", None)
        if button:
            button.configure(state="normal")
        summary = "本批：新增 %d；已在队列 %d；已下载跳过 %d；失败 %d" % (
            result["added"], result["queued"], result["downloaded"], result["failed"])
        log.info(summary)
        status = getattr(host, source + "_status_var", None)
        if status:
            status.set(summary + "（队列顶部可查看批量结果）")
        host._refresh_book_download_markers()
        if result["added"]:
            _announce_enqueued(host, result, planned)
        return result["added"]
    finally:
        host._batch_submitting = False


def _announce_enqueued(host, result, planned):
    """开始下载后不再自动跳到队列：用一条浮动提示告诉用户已经开始，并附“查看队列”入口。"""
    toast = getattr(host, "toast", None)
    if toast is None:
        return
    extra = []
    if result["queued"]:
        extra.append("%d 本已在队列" % result["queued"])
    if result["downloaded"]:
        extra.append("%d 本本地已有" % result["downloaded"])
    if result["failed"]:
        extra.append("%d 本入队失败" % result["failed"])
    head = ("已加入待开始队列 %d 本" if planned else "已开始下载 %d 本") % result["added"]
    message = head + ("（%s）" % "，".join(extra) if extra else "")
    try:
        toast(message, "success", action=("查看队列", lambda: host.show_page("queue")))
    except TypeError:   # 测试替身或旧接口不支持 action
        toast(message, "success")


def show_plan(host, books, mode, duplicates, planned):
    from ..netutil import human_size
    dialog = tk.Toplevel(host.root)
    dialog.title('批量下载计划')
    dialog.transient(host.root)
    answer = {'value': 'cancel'}
    remaining = host.ctx.accounts.quota_summary()[2]
    unknown = sum(b.filesize <= 0 for b in books)
    text = ('本批 %d 本 · 本地已有 %d 本\n操作：%s\n格式模式：%s\n所选版本已知体积：%s，另有 %d 本大小未知\n'
            '账户剩余额度：%s\n优先或仅 EPUB 时，实际版本与体积在开始解析后确定。额度以网站返回为准。') % (
        len(books), len(duplicates), '保存到待开始队列' if planned else '立即开始', config.DOWNLOAD_MODES[mode],
        human_size(sum(b.filesize for b in books)), unknown, '未知，请刷新账户' if remaining < 0 else str(remaining))
    ttk.Label(dialog, text=text, padding=16, wraplength=540, justify='left').pack(anchor='w')
    policy = tk.StringVar(master=dialog, value='skip')
    for label, value in [('跳过本地已存在版本', 'skip'), ('重新下载本地已存在版本', 'redownload')]:
        ttk.Radiobutton(dialog, text=label, variable=policy, value=value).pack(anchor='w', padx=16, pady=3)
    remember = tk.BooleanVar(master=dialog, value=False)
    ttk.Checkbutton(dialog, text='以后大批次省略此计划（重复版本仍会询问）', variable=remember).pack(anchor='w', padx=16, pady=10)
    def accept():
        answer['value'] = policy.get()
        if remember.get():
            host.ctx.settings.show_batch_plan = False
            host.ctx.config_manager.save(host.ctx.settings)
        dialog.destroy()
    controls = ttk.Frame(dialog, padding=16)
    controls.pack(fill='x')
    action_button(controls, text='确认本批', icon='check', role='primary', command=accept).pack(side='left')
    action_button(controls, text='取消', command=dialog.destroy).pack(side='right')
    dialog.grab_set()
    dialog.wait_window()
    return answer['value']


def show_batch_result(host):
    result = getattr(host, "_last_batch_result", None)
    if not result:
        return
    dialog = tk.Toplevel(host.root)
    dialog.title("最近批量结果")
    dialog.transient(host.root)
    dialog.geometry("740x460")
    summary = tk.StringVar(master=dialog)
    ttk.Label(dialog, textvariable=summary, padding=14).pack(anchor="w")
    text = tk.Text(dialog, wrap="word", height=14)
    text.pack(fill="both", expand=True, padx=14)
    def render():
        summary.set("新增 %d · 已在队列 %d · 已下载跳过 %d · 失败 %d · 已撤销 %d" %
            (result["added"], result["queued"], result["downloaded"], result["failed"], result["undone"]))
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("1.0", "\n".join("%s — %s%s" %
            (item["title"], item["status"], ("：" + item["error"]) if item.get("error") else "") for item in result["details"]))
        text.configure(state="disabled")
    def undo():
        cancelled = host.ctx.downloads.undo_batch(result["batch_id"])
        result["undone"] += len(cancelled)
        for item in result["details"]:
            if item.get("task_id") in cancelled:
                item["status"] = "已撤销（尚未开始）"
        render()
        host._reload_queue_table()
        host._refresh_book_download_markers()
    controls = ttk.Frame(dialog, padding=14)
    controls.pack(fill="x")
    action_button(controls, text="撤销本批未开始任务", icon="close", command=undo).pack(side="left")
    action_button(controls, text="关闭", command=dialog.destroy).pack(side="right")
    render()
