# -*- coding: utf-8 -*-
"""下载队列页面：任务表与队列控制。"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import messagebox, ttk

from ..logs import log
from ..models import TaskStatus
from ..netutil import human_size
from .widgets import action_button, apply_task_row, DataTable, progress_column_width


class QueueMixin:
    def _build_queue_page(self, parent) -> None:
        header = ttk.Frame(parent)
        header.pack(fill="x", pady=(0, 10))
        ttk.Label(header, text="下载队列", style="Heading.TLabel").pack(side="left")
        action_button(header, text="修复记录", icon="refresh", command=self.repair_download_records).pack(side="left", padx=12)
        self.batch_result_button = action_button(header, text="批量结果", icon="queue", command=self.show_batch_result, state="disabled")
        self.batch_result_button.pack(side="left", padx=2)
        action_button(header, text="显示列", command=lambda: self.queue_table.show_columns_menu()).pack(side="right")
        action_button(header, text="打开下载目录", command=lambda: self.open_directory(self.ctx.settings.download_dir)).pack(side="right", padx=4)
        toolbar = ttk.Frame(parent)
        toolbar.pack(fill="x", pady=(0, 6))
        action_button(toolbar, text="暂停全部", command=self.pause_all_downloads).pack(side="left", padx=2)
        action_button(toolbar, text="继续全部", command=self.resume_all_downloads).pack(side="left", padx=2)
        self.queue_pause_selected = action_button(toolbar, text='暂停选中', icon='pause', command=self.pause_selected_tasks)
        self.queue_pause_selected.pack(side='left', padx=2)
        self.queue_start_selected = action_button(toolbar, text='开始 / 继续选中', icon='play', role='accent', command=self.resume_selected_tasks)
        self.queue_start_selected.pack(side='left', padx=2)
        self.queue_cancel_selected = action_button(toolbar, text="取消任务", command=self.cancel_selected_tasks)
        self.queue_cancel_selected.pack(side='left', padx=2)
        action_button(toolbar, text='更多操作', icon='settings', command=self.queue_more_menu).pack(side='left', padx=2)
        filters = ttk.Frame(parent)
        filters.pack(fill='x', pady=(4, 6))
        ttk.Label(filters, text='状态筛选：').pack(side='left')
        self.queue_status_filter = tk.StringVar(master=self.root, value='全部')
        combo = ttk.Combobox(filters, textvariable=self.queue_status_filter, values=['全部', *[s.label for s in TaskStatus]], width=10, state='readonly')
        combo.pack(side='left')
        combo.bind('<<ComboboxSelected>>', lambda e: self._reload_queue_table())
        for text, callback in [('全选显示', lambda: self.queue_checks.select_all()), ('取消选择', lambda: self.queue_checks.clear()),
            ('置顶', lambda: self.reorder_selected_tasks('top')), ('上移', lambda: self.reorder_selected_tasks('up')),
            ('下移', lambda: self.reorder_selected_tasks('down'))]:
            action_button(filters, text=text, command=callback).pack(side='left', padx=2)
        self.queue_summary = tk.StringVar(master=self.root)
        ttk.Label(parent, textvariable=self.queue_summary, wraplength=900).pack(fill='x', pady=(0, 6))

        self.queue_table = DataTable(parent, columns=[('checked', '选择', 44),
            ("status", "状态", 80), ("title", "书名", 240), ("author", "作者", 130), ("year", "年份", 56),
            ("extension", "格式", 60), ("size", "大小", 80), ("account", "当前账号", 110),
            ("progress", "进度", 70), ("speed", "速度", 90), ("downloaded", "已下载", 80),
            ("error", "错误信息", 260),
        ], height=20, on_double_click=self._queue_double_click, show_tree=True,
            tree_width=progress_column_width(self.root))
        self.queue_table.frame.pack(fill="both", expand=True)
        self.queue_table.set_empty_state("这里还没有任务。\n在搜索或最近收录页勾选书目，点击“立即下载”。",
                                         action_text="去搜索", command=lambda: self.show_page("search"), icon="search")
        from .theme import on_theme_change
        on_theme_change(self._recolor_queue_progress)
        self.queue_table.tree.bind("<<TreeviewSelect>>", self._show_task_mode_hint)
        self.queue_hint = tk.StringVar(master=self.root, value="")
        from .table_tools import CheckSelection
        self.queue_checks = CheckSelection(self.queue_table, changed=self._show_task_mode_hint)
        ttk.Label(parent, textvariable=self.queue_hint, style="Muted.TLabel").pack(
            side="bottom", before=self.queue_table.frame, fill="x", pady=(6, 0))
        self._reload_queue_table()

    def _on_show_queue(self) -> None:
        self._reload_queue_table()

    def _reload_queue_table(self) -> None:
        table = getattr(self, "queue_table", None)
        if table is None:
            return
        selected = table.selected()
        scroll = table.tree.yview()
        table.clear()
        self._task_rows.clear()
        tasks = sorted(self.ctx.downloads.queue.all(), key=lambda item: item.priority)
        for task in tasks:
            if not self.queue_accepts_task(task):
                continue
            iid = "task-" + task.id
            self._task_rows[task.id] = iid
            apply_task_row(table, iid, task, add=True)
        table.tree.selection_set([iid for iid in selected if table.exists(iid)])
        if scroll:
            table.tree.yview_moveto(scroll[0])
        self.queue_checks.sync()
        counts = {s.label: sum(t.status == s.value for t in tasks) for s in TaskStatus}
        self.queue_hint.set(' · '.join('%s %d' % (k, v) for k, v in counts.items() if v) or '暂无任务；搜索后勾选书目即可下载')
        self.update_queue_summary()
        if hasattr(self, "_refresh_status_now"):
            self._refresh_status_now()

    def _recolor_queue_progress(self) -> None:
        """主题切换后按新色板重画进度条。"""
        table = getattr(self, "queue_table", None)
        if table is None:
            return
        current = {t.id: t for t in self.ctx.downloads.queue.all()}
        for task_id, iid in list(self._task_rows.items()):
            if task_id in current and table.exists(iid):
                apply_task_row(table, iid, current[task_id])

    # —— 控制 ——

    def _show_task_mode_hint(self, event=None):
        from ..config import DOWNLOAD_MODES
        selected = self._selected_task_ids()
        tasks = [self.ctx.downloads.queue.get(i) for i in selected]
        if hasattr(self, 'queue_pause_selected'):
            self.queue_pause_selected.configure(state='normal' if any(t and t.status in ('waiting', 'downloading', 'waiting_account', 'waiting_quota', 'waiting_network') for t in tasks) else 'disabled')
            self.queue_start_selected.configure(state='normal' if any(t and t.status in ('planned', 'paused', 'waiting_account', 'waiting_quota', 'waiting_network') for t in tasks) else 'disabled')
            self.queue_cancel_selected.configure(text='取消任务 %d' % len(selected), state='normal' if any(t and t.status in ('planned', 'paused', 'waiting', 'downloading', 'waiting_account', 'waiting_quota', 'waiting_network') for t in tasks) else 'disabled')
        if len(selected) == 1:
            task = self.ctx.downloads.queue.get(selected[0])
            if task:
                self.queue_hint.set("原选：%s · 当前：%s · 模式：%s%s" %
                    ((task.requested_extension or task.extension).upper(), task.extension.upper(),
                     DOWNLOAD_MODES.get(task.download_mode, "优先 EPUB"), " · " + task.error if task.error else ""))

    def repair_download_records(self):
        selected = self._selected_task_ids()
        def done(result):
            self._reload_queue_table()
            self._refresh_book_download_markers()
            if self.current_page == "history":
                self.refresh_history()
            messagebox.showinfo("修复记录", "已修复 %d 条；失败 %d 条%s" %
                (result["repaired"], len(result["failures"]),
                 "\n" + "\n".join(item["error"] for item in result["failures"]) if result["failures"] else ""), parent=self.root)
        self.run_async(lambda: self.ctx.downloads.repair_records(selected or None),
                       on_done=done, name="修复下载记录")

    def pause_all_downloads(self) -> None:
        self.ctx.downloads.pause_all()
        self._reload_queue_table()
        log.info("已暂停全部下载（当前任务在下一个数据块处停下，断点保留）")

    def resume_all_downloads(self) -> None:
        self.ctx.downloads.resume_all()
        self._reload_queue_table()
        log.info("已继续全部下载")

    def _selected_task_ids(self) -> list:
        table = getattr(self, "queue_table", None)
        if table is None:
            return []
        result = []
        for iid in table.selected():
            if iid.startswith("task-"):
                result.append(iid[len("task-"):])
        return result

    def cancel_selected_tasks(self) -> None:
        ids = self._selected_task_ids()
        if not ids:
            self.toast("请先选择任务", 'warning')
            return
        for task_id in ids:
            self.ctx.downloads.cancel(task_id)
        self._reload_queue_table()

    def remove_selected_tasks(self, task_ids=None) -> None:
        ids = list(dict.fromkeys(self._selected_task_ids() if task_ids is None else task_ids))
        ids = [task_id for task_id in ids if self.ctx.downloads.queue.get(task_id) is not None]
        if not ids:
            self.toast("请先勾选或右键选择任务", 'warning')
            return
        if not messagebox.askyesno("从队列移出", "确定从队列移出这 %d 个任务吗？\n正在下载的任务将取消；已下载文件、书库及历史记录保留。" % len(ids),
                                   parent=self.root):
            return
        failures = []
        for task_id in ids:
            try:
                self.ctx.downloads.remove(task_id)
            except Exception as exc:
                log.warning('移出队列失败：%s', exc)
                failures.append(task_id)
        self._reload_queue_table()
        self._refresh_book_download_markers()
        if failures:
            messagebox.showerror('从队列移出', '%d 个任务未能移出，请检查数据目录权限或磁盘空间后重试。' % len(failures), parent=self.root)

    def retry_failed_tasks(self) -> None:
        selected = self._selected_task_ids()
        count = self.ctx.downloads.retry_failed(selected or None)
        self._reload_queue_table()
        if count == 0:
            self.toast("没有失败的任务", 'info')

    def clear_finished_tasks(self) -> None:
        count = self.ctx.downloads.clear_finished()
        self._reload_queue_table()
        if count == 0:
            self.toast("没有已完成或已取消的任务", 'info')

    def _queue_double_click(self, event) -> None:
        table = getattr(self, "queue_table", None)
        if table is None:
            return
        if table.tree.identify_column(event.x) == '#1':
            return 'break'
        iid = table.tree.identify_row(event.y)
        if not iid or not iid.startswith("task-"):
            return
        task = self.ctx.downloads.queue.get(iid[len("task-"):])
        if task is None:
            return
        if task.status in (TaskStatus.COMPLETED.value, TaskStatus.RECORD_PENDING.value) and task.file_path:
            self.open_path(task.file_path)
        elif task.error:
            messagebox.showerror("任务错误", "%s\n\n%s" % (task.title or task.book_id, task.error), parent=self.root)

    def queue_accepts_task(self, task):
        label = self.queue_status_filter.get()
        return label == '全部' or task.status == next((s.value for s in TaskStatus if s.label == label), '')

    def pause_selected_tasks(self):
        for task_id in self._selected_task_ids():
            self.ctx.downloads.pause(task_id)
        self._reload_queue_table()

    def resume_selected_tasks(self):
        for task_id in self._selected_task_ids():
            self.ctx.downloads.resume(task_id)
        self._reload_queue_table()

    def reorder_selected_tasks(self, direction):
        self.ctx.downloads.reorder(self._selected_task_ids(), direction)
        self._reload_queue_table()

    def update_queue_summary(self):
        summary = self.ctx.downloads.progress_summary()
        eta = summary['eta_reason'] if summary['eta'] is None else '%d 分 %d 秒（按当前速度）' % divmod(int(summary['eta']), 60)
        self.queue_summary.set('活动 %d · 已完成 %d / %d · 总速度 %s/s · 已知剩余 %s · 未知大小 %d 本 · 预计剩余 %s' % (
            summary['active'], summary['completed'], summary['total'], human_size(summary['speed']),
            human_size(summary['remaining']), summary['unknown'], eta))

    def jump_queue_tasks(self, task_ids=None):
        """插队优先下载：右键所指 / 勾选的等待中任务排到最前；不打断正在下载的任务。"""
        ids = list(task_ids) if task_ids is not None else self._selected_task_ids()
        ids = [i for i in ids if self.ctx.downloads.can_jump(i)]
        if not ids:
            self.toast('请先选择尚未开始或已暂停的任务；正在下载的任务无需插队', 'warning')
            return
        moved = self.ctx.downloads.jump_queue(ids)
        self._reload_queue_table()
        if self.ctx.downloads.free_slots() > 0:
            self.toast('已插队 %d 本，马上开始下载' % moved, 'success')
        else:
            self.toast('已插队 %d 本，当前下载完成后最先开始' % moved, 'success')

    def queue_more_menu(self):
        menu = tk.Menu(self.root, tearoff=False)
        for text, callback in [('插队优先下载', self.jump_queue_tasks), ('从队列移出', self.remove_selected_tasks),
            ('重试选中失败项（未选时全部）', self.retry_failed_tasks),
            ('清空已完成', self.clear_finished_tasks), ('修复记录', self.repair_download_records)]:
            menu.add_command(label=text, command=callback)
        x, y = self.root.winfo_pointerxy()
        menu.post(x, y)
        self.queue_more = menu
