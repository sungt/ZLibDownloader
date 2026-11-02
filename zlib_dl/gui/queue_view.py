# -*- coding: utf-8 -*-
"""下载队列页面：任务表与队列控制。"""

from __future__ import annotations

import tkinter as tk
from tkinter import messagebox, ttk

from ..logs import log
from ..models import TaskStatus, normalize_year
from ..netutil import human_size
from ..services.queue_controls import FAILURE_LABELS, FILTER_FAILURE_KINDS, LIVE_STATUSES
from .widgets import action_button, apply_task_row, DataTable, progress_column_width, YEAR_FILTER_LABELS, year_filter_state
from .table_tools import deletion_rows


class QueueMixin:
    VIEW_STATUSES = {
        '进行中': ('waiting', 'downloading'),
        '待处理': ('planned', 'paused', 'waiting_account', 'waiting_quota', 'waiting_network', 'failed', 'record_pending'),
        '已结束': ('completed', 'cancelled', 'skipped'),
    }

    def _build_queue_page(self, parent) -> None:
        from .flow_toolbar import FlowToolbar, FilterSummary
        # 工具栏由四行压成两行：第一行标题 + 视图切换，第二行常用操作 + 筛选；低频操作收进“更多操作”。
        # 省下来的高度全部留给任务表，最小窗口下也能多看几行完整任务。
        header = FlowToolbar(parent, gap=8)
        header.pack(fill='x', pady=(0, 8))
        header.add(ttk.Label(header, text='下载队列', style='Heading.TLabel'))
        views = header.group(style='Segment.TFrame', padding=2)
        self.queue_view_var = tk.StringVar(master=self.root, value=self.ctx.settings.queue_view)
        self.queue_view_labels = {}
        for name in ('进行中', '待处理', '已结束', '全部'):
            var = tk.StringVar(master=self.root, value=name)
            self.queue_view_labels[name] = var
            ttk.Radiobutton(views, textvariable=var, variable=self.queue_view_var, value=name,
                            style='Segment.Toolbutton', command=self._queue_view_changed).pack(side='left')
        header.add(action_button(header, text='打开下载目录', command=lambda: self.open_directory(self.ctx.settings.download_dir)))
        toolbar = FlowToolbar(parent)
        toolbar.pack(fill='x', pady=(0, 6))
        self.queue_pause_all_button = toolbar.add(action_button(toolbar, text='全部：暂停', icon='pause', command=self.pause_all_downloads))
        self.queue_resume_all_button = toolbar.add(action_button(toolbar, text='全部：继续', icon='play', command=self.resume_all_downloads))
        self.queue_toggle_selected = toolbar.add(action_button(toolbar, text='暂停选中', icon='pause', command=self.toggle_selected_tasks))
        self.queue_cancel_selected = toolbar.add(action_button(toolbar, text='取消任务', command=self.cancel_selected_tasks))
        self.queue_more_button = toolbar.add(action_button(toolbar, text='更多操作', icon='settings', command=self.queue_more_menu))
        status_group = toolbar.group()
        ttk.Label(status_group, text='状态').pack(side='left', padx=(10, 4))
        status_values = ['全部', *[s.label for s in TaskStatus], *FILTER_FAILURE_KINDS]
        saved_status = self.ctx.settings.queue_status_filter
        self.queue_status_filter = tk.StringVar(master=self.root, value=saved_status if saved_status in status_values else '全部')
        combo = self.queue_status_combo = ttk.Combobox(status_group, textvariable=self.queue_status_filter, values=status_values, width=10, state='readonly')
        combo.pack(side='left')
        combo.bind('<<ComboboxSelected>>', lambda event: self._queue_status_changed())
        year_group = toolbar.group()
        ttk.Label(year_group, text='年份').pack(side='left', padx=(6, 4))
        saved_year = self.ctx.settings.queue_year_filter
        self.queue_year_filter = tk.StringVar(master=self.root, value=saved_year if saved_year in YEAR_FILTER_LABELS else '全部')
        year = ttk.Combobox(year_group, textvariable=self.queue_year_filter, values=list(YEAR_FILTER_LABELS), width=10, state='readonly')
        year.pack(side='left')
        year.bind('<<ComboboxSelected>>', lambda event: self._queue_filter_changed())
        self.queue_filter_summary = FilterSummary(parent, command=self.reset_queue_filters)
        self.queue_filter_summary.pack(fill='x', pady=(0, 4))
        self.queue_summary = tk.StringVar(master=self.root)
        self.queue_summary_label = ttk.Label(parent, textvariable=self.queue_summary, wraplength=750, justify='left', style='Muted.TLabel')
        self.queue_summary_label.pack(fill='x', pady=(0, 5))
        parent.bind('<Configure>', lambda event: self.queue_summary_label.configure(wraplength=max(200, event.width)), add='+')

        self.queue_table = DataTable(parent, columns=[('checked', '选择', 44),
            ("status", "状态", 80), ("title", "书名", 240), ("author", "作者", 130),
            ("douban_rating", "豆瓣评分", 72), ("year", "年份", 56),
            ("extension", "格式", 60), ("size", "大小", 80), ("account", "当前账号", 110),
            ("progress", "进度", 70), ("speed", "速度", 90), ("downloaded", "已下载", 80),
            ("completed_at", "完成时间", 96),
            ("error", "错误信息", 260),
        ], height=20, on_double_click=self._queue_double_click, show_tree=True,
            tree_width=progress_column_width(self.root))
        self.queue_table.tree.heading("#0", text="进度", anchor="w")
        self.queue_table.tree.column("#0", anchor="w")
        self.queue_table.frame.pack(fill="both", expand=True)
        self.queue_table.tree.bind("<Delete>", self._queue_delete_selected)
        # 拖拽调整等待任务的顺序（规则与“上移/下移”一致，只动未开始任务）
        self._queue_drag = None
        self.queue_table.tree.bind('<ButtonPress-1>', self._queue_drag_begin, add='+')
        self.queue_table.tree.bind('<B1-Motion>', self._queue_drag_move, add='+')
        self.queue_table.tree.bind('<ButtonRelease-1>', self._queue_drag_end, add='+')
        self.queue_table.set_empty_state("这里还没有任务。\n在搜索或最近收录页勾选书目，点击“开始下载”。",
                                         action_text="去搜索", command=lambda: self.show_page("search"), icon="search")
        from .theme import on_theme_change
        on_theme_change(self._recolor_queue_progress)
        self.queue_table.tree.bind("<<TreeviewSelect>>", self._show_task_mode_hint)
        self.queue_hint = tk.StringVar(master=self.root, value="")
        from .table_tools import CheckSelection
        self.queue_checks = CheckSelection(self.queue_table, mode=lambda: self.ctx.settings.selection_click_mode,
                                           changed=self._show_task_mode_hint)
        ttk.Label(parent, textvariable=self.queue_hint, style="Muted.TLabel").pack(
            side="bottom", before=self.queue_table.frame, fill="x", pady=(6, 0))
        self._reload_queue_table()

    def _on_show_queue(self) -> None:
        self._reload_queue_table()
        # 新增任务总在队尾：首次进入直接看最新下载位置；之后按页面记忆滚动位置
        if "queue" not in getattr(self, "_page_scroll", {}):
            self.queue_table.tree.yview_moveto(1.0)

    def _queue_view_changed(self):
        self.queue_status_filter.set('全部')
        self._queue_filter_changed()
        self.queue_table.tree.yview_moveto(0)

    def _queue_status_changed(self):
        if self.queue_status_filter.get() != '全部':
            self.queue_view_var.set('全部')
        self._queue_filter_changed()

    def reset_queue_filters(self):
        self.queue_view_var.set('全部')
        self.queue_status_filter.set('全部')
        self.queue_year_filter.set('全部')
        self._queue_filter_changed()

    def _queue_filter_changed(self):
        status, year, view = self.queue_status_filter.get(), self.queue_year_filter.get(), self.queue_view_var.get()
        settings = self.ctx.settings
        if (status, year, view) != (settings.queue_status_filter, settings.queue_year_filter, settings.queue_view):
            settings.queue_status_filter, settings.queue_year_filter, settings.queue_view = status, year, view
            try:
                self.ctx.config_manager.save(settings)
            except OSError as exc:
                log.warning('保存队列筛选失败：%s', exc)
        self._reload_queue_table()
        self.queue_table.scroll_to_top()   # 换了视图 / 状态 / 年份筛选：从第一行看起

    def queue_scroll_top(self):
        self.queue_table.tree.yview_moveto(0.0)
        return "break"

    def queue_scroll_bottom(self):
        self.queue_table.tree.yview_moveto(1.0)
        return "break"

    def focus_first_downloading_task(self):
        """聚焦并滚动到列表中第一个“正在下载”的任务；只改焦点与高亮，不动勾选集合。"""
        table = getattr(self, "queue_table", None)
        if table is None:
            return False
        for iid in table.tree.get_children():
            task_id = iid[len("task-"):] if iid.startswith("task-") else ""
            task = self.ctx.downloads.queue.get(task_id) if task_id else None
            if task is not None and task.status == TaskStatus.DOWNLOADING.value:
                table.tree.see(iid)
                table.tree.focus(iid)
                table._mark_current()
                return True
        return False

    def _queue_delete_selected(self, event=None):
        """队列按 Del：移出勾选任务；未勾选时移出点击（焦点）任务。不弹确认，不动已下载文件。"""
        ids = [iid[len("task-"):] for iid in deletion_rows(self.queue_table) if iid.startswith("task-")]
        if not ids:
            return "break"
        from .undo import offer_task_undo, snapshot_tasks
        snapshot = snapshot_tasks(self, ids)
        failures = []
        for task_id in ids:
            try:
                self.ctx.downloads.remove(task_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("移出队列失败：%s", exc)
                failures.append(task_id)
        self._reload_queue_table()
        self._refresh_book_download_markers()
        if failures:
            messagebox.showerror("从队列移出", "%d 个任务未能移出，请检查数据目录权限或磁盘空间后重试。" % len(failures),
                                 parent=self.root)
        else:
            offer_task_undo(self, snapshot)
        return "break"

    def _reload_queue_table(self) -> None:
        table = getattr(self, "queue_table", None)
        if table is None:
            return
        selected = table.selected()
        scroll = table.tree.yview()
        table.clear()
        self._task_rows.clear()
        # 显示顺序：已完成 / 失败等收尾任务留在上面（历史），未完成的任务放在窗口底部；
        # 进入页面自动滚到底部就能看到等待和正在下载的任务。旧版插队可能留下很小的优先级数值，
        # 这里先按“是否未完成”再按优先级排，正在下载的不会被顶到整个列表的最上面。
        tasks = sorted(self.ctx.downloads.queue.all(),
                       key=lambda item: (item.status in LIVE_STATUSES, item.priority))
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

    # 状态分组：决定“暂停选中”还是“继续选中”可用
    PAUSABLE_STATUSES = ('waiting', 'downloading', 'waiting_account', 'waiting_quota', 'waiting_network')
    RESUMABLE_STATUSES = ('planned', 'paused', 'waiting_account', 'waiting_quota', 'waiting_network')

    def _show_task_mode_hint(self, event=None):
        from ..config import DOWNLOAD_MODES
        selected = self._selected_task_ids()
        tasks = [self.ctx.downloads.queue.get(i) for i in selected]
        pausable = [t for t in tasks if t and t.status in self.PAUSABLE_STATUSES]
        resumable = [t for t in tasks if t and t.status in self.RESUMABLE_STATUSES]
        if hasattr(self, 'queue_toggle_selected'):
            # 一个按钮随选择变义：能暂停就显示“暂停”，否则显示“开始 / 继续”
            if pausable:
                self.queue_toggle_selected.configure(text='暂停选中 %d' % len(pausable), state='normal')
                self.queue_toggle_selected._icon_name = 'pause'
                self.queue_toggle_selected._action = 'pause'
            else:
                self.queue_toggle_selected.configure(
                    text=('开始 / 继续选中 %d' % len(resumable)) if resumable else '开始 / 继续选中',
                    state='normal' if resumable else 'disabled')
                self.queue_toggle_selected._icon_name = 'play'
                self.queue_toggle_selected._action = 'resume'
            from .widgets import set_button_role
            set_button_role(self.queue_toggle_selected, self.queue_toggle_selected._semantic_role)
            self.queue_cancel_selected.configure(text='取消任务 %d' % len(selected),
                state='normal' if (pausable or resumable) else 'disabled')
        if len(selected) == 1:
            task = self.ctx.downloads.queue.get(selected[0])
            if task:
                self.queue_hint.set("原选：%s · 当前：%s · 模式：%s%s" %
                    ((task.requested_extension or task.extension).upper(), task.extension.upper(),
                     DOWNLOAD_MODES.get(task.download_mode, "优先 EPUB"), " · " + task.error if task.error else ""))

    def toggle_selected_tasks(self):
        """暂停选中 / 开始继续选中：按当前选择里可暂停的任务数决定动作。"""
        if getattr(self.queue_toggle_selected, '_action', 'pause') == 'pause':
            self.pause_selected_tasks()
        else:
            self.resume_selected_tasks()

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

    def same_failure_ids(self, task) -> list:
        """与给定任务失败原因（error_kind，缺省归入 other）相同的任务 id 列表。"""
        if task is None:
            return []
        kind = str(getattr(task, 'error_kind', '') or 'other')
        return [t.id for t in self.ctx.downloads.queue.all()
                if t.status == TaskStatus.FAILED.value and str(t.error_kind or 'other') == kind]

    def select_same_failures(self, task) -> None:
        """一键全选同类失败：选中当前可见、与右键任务同 error_kind 的失败行，便于批量重试/移出。"""
        ids = self.same_failure_ids(task)
        tree = self.queue_table.tree
        rows = [iid for iid in tree.get_children()
                if iid.startswith('task-') and iid[len('task-'):] in ids]
        if not rows:
            self.toast('没有可见的同类失败任务', 'warning')
            return
        tree.selection_set(rows)
        tree.focus(rows[0])
        self.queue_checks.sync()
        self.toast('已选中同类失败 %d 项，可右键批量重试或按 Del 移出' % len(rows), 'success')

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
        from .undo import offer_task_undo, snapshot_tasks
        snapshot = snapshot_tasks(self, ids)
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
        else:
            offer_task_undo(self, snapshot)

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

    def archive_finished_tasks(self) -> int:
        """按设置的保留天数把过期的已完成任务移出队列（下载历史保留）。返回移出数量。"""
        days = int(getattr(self.ctx.settings, 'queue_archive_days', 7) or 0)
        count = self.ctx.downloads.archive_finished(days)
        if count:
            self._reload_queue_table()
        return count

    def clear_failed_tasks(self) -> None:
        """清空失败记录：只动队列/任务表，已下载文件与下载历史不受影响。"""
        failed = [t for t in self.ctx.downloads.queue.all() if t.status == TaskStatus.FAILED.value]
        if not failed:
            self.toast("没有失败的任务", 'info')
            return
        if not messagebox.askyesno("清空失败记录",
                                   "确定移除 %d 条失败记录吗？\n已下载文件与下载历史保留；失败原因统计会随之清零。" % len(failed),
                                   parent=self.root):
            return
        count = self.ctx.downloads.clear_failed()
        self._reload_queue_table()
        self.toast("已清空 %d 条失败记录" % count, 'success')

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
            self.show_task_error_details([task.id])

    def failed_tasks_for(self, task_ids=None):
        """失败任务列表；task_ids 为 None 时返回全部失败任务。"""
        wanted = None if task_ids is None else set(task_ids)
        return [task for task in self.ctx.downloads.queue.all()
                if task.status == TaskStatus.FAILED.value and (wanted is None or task.id in wanted)]

    def failed_task_ids(self, task_ids=None):
        return [task.id for task in self.failed_tasks_for(task_ids)]

    @staticmethod
    def failed_task_text(task) -> str:
        """失败任务的完整信息；错误原文不截断，供“查看 / 复制错误”使用。"""
        lines = ["【%s】" % (task.title or task.book_id or "未知书名"),
                 "任务 ID：%s" % task.id]
        if task.author:
            lines.append("作者：%s" % task.author)
        account = task.account_name or task.account_id
        if account:
            lines.append("账户：%s" % account)
        if task.error_kind:
            lines.append("失败类型：%s" % FAILURE_LABELS.get(task.error_kind, task.error_kind))
        if task.retries:
            lines.append("已重试：%d 次" % task.retries)
        if task.updated_at:
            lines.append("最近更新：%s" % task.updated_at)
        lines.append("错误信息：")
        lines.append(task.error or "（无错误信息）")
        return "\n".join(lines)

    def copy_failed_task_errors(self, task_ids=None):
        """复制失败任务的完整错误文本（多选用空行分隔；未选时复制全部失败项）。"""
        tasks = self.failed_tasks_for(task_ids)
        if not tasks:
            self.toast("没有可复制的失败信息（请先选择失败任务）", 'info')
            return
        self.root.clipboard_clear()
        self.root.clipboard_append("\n\n".join(self.failed_task_text(task) for task in tasks))
        self.toast("已复制 %d 条失败信息" % len(tasks), 'success')

    def show_task_error_details(self, task_ids=None):
        """失败任务错误详情窗口：完整错误原文 + 一键复制。"""
        tasks = self.failed_tasks_for(task_ids)
        if not tasks:
            self.toast("请选择失败的任务，或在“更多操作”里查看全部失败详情", 'info')
            return
        text = "\n\n".join(self.failed_task_text(task) for task in tasks)
        window = tk.Toplevel(self.root)
        window.title("任务错误详情（%d 项）" % len(tasks))
        window.transient(self.root)
        frame = ttk.Frame(window, padding=10)
        frame.pack(fill="both", expand=True)
        view = tk.Text(frame, width=86, height=max(8, min(24, text.count("\n") + 2)), wrap="word")
        view.insert("1.0", text)
        view.configure(state="disabled")
        view.pack(fill="both", expand=True)
        window.error_text = view
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(8, 0))
        def copy():
            window.clipboard_clear()
            window.clipboard_append(text)
            self.toast("已复制 %d 条失败信息" % len(tasks), 'success')
        action_button(buttons, text="复制错误信息", icon="copy", command=copy).pack(side="left")
        action_button(buttons, text="关闭", command=window.destroy).pack(side="right")
        window.bind("<Escape>", lambda event: window.destroy())
        return window

    def queue_accepts_task(self, task):
        view = self.queue_view_var.get()
        if view in self.VIEW_STATUSES and task.status not in self.VIEW_STATUSES[view]:
            return False
        label = self.queue_status_filter.get()
        wanted_kind = FILTER_FAILURE_KINDS.get(label)
        if wanted_kind is not None:
            # 失败原因筛选：只看失败任务且 error_kind 匹配（旧记录无原因归入“其它”，不匹配任何短项）
            if task.status != TaskStatus.FAILED.value or str(task.error_kind or 'other') != wanted_kind:
                return False
        elif not (label == '全部' or task.status == next((s.value for s in TaskStatus if s.label == label), '')):
            return False
        state = year_filter_state(self.queue_year_filter.get())
        if state == 'none':
            return not normalize_year(getattr(task, 'year', ''))
        if state == 'has':
            return bool(normalize_year(getattr(task, 'year', '')))
        return True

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

    # —— 拖拽排序 ——

    QUEUE_DRAG_THRESHOLD = 6   # 像素：小于它视为普通点击

    def _queue_drag_begin(self, event):
        """按下可移动任务行时记录拖动状态；“选择”列与封面列不参与拖动。"""
        table = self.queue_table
        self._queue_drag = None
        if table.tree.identify_region(event.x, event.y) != 'cell':
            return None
        if table.tree.identify_column(event.x) in ('#0', '#1'):
            return None
        iid = table.tree.identify_row(event.y)
        task_id = iid[len('task-'):] if iid.startswith('task-') else ''
        movable = set(self.ctx.downloads.movable_ids())
        if task_id not in movable:
            return None
        selected = [i for i in self._selected_task_ids() if i in movable]
        if task_id not in selected:
            selected = [task_id]
        self._queue_drag = {'ids': selected, 'y': event.y, 'anchor': None, 'moved': False}
        return None

    def _queue_drag_move(self, event):
        drag = getattr(self, '_queue_drag', None)
        if not drag:
            return None
        if not drag['moved']:
            if abs(event.y - drag['y']) < self.QUEUE_DRAG_THRESHOLD:
                return None
            drag['moved'] = True
            self.queue_table.tree.configure(cursor='hand2')
        drag['anchor'] = self._queue_drop_anchor(event.y, set(drag['ids']))
        return None

    def _queue_drop_anchor(self, y, dragged):
        """落点之后第一个可移动任务 id（把它插到该任务之前）；没有则返回 None（移到末尾）。"""
        table = self.queue_table
        iid = table.tree.identify_row(y)
        rows = list(table.tree.get_children())
        start = rows.index(iid) if iid in rows else len(rows)
        movable = set(self.ctx.downloads.movable_ids())
        for row in rows[start:]:
            task_id = row[len('task-'):] if row.startswith('task-') else ''
            if task_id in dragged or task_id not in movable:
                continue
            return task_id
        return None

    def _queue_drag_end(self, event):
        drag = getattr(self, '_queue_drag', None)
        self._queue_drag = None
        if not drag:
            return None
        self.queue_table.tree.configure(cursor='')
        if not drag['moved']:
            return None
        count = self.ctx.downloads.move_tasks(drag['ids'], drag.get('anchor'))
        self._reload_queue_table()
        if count:
            self.toast('已调整 %d 个任务的顺序' % count, 'success')
        return 'break'

    def update_queue_summary(self):
        summary = self.ctx.downloads.progress_summary()
        # 只列有信息量的部分：0 值和“没有速度时的预计时间”不再占一整行宽度
        tasks = self.ctx.downloads.queue.all()
        visible = sum(self.queue_accepts_task(task) for task in tasks)
        parts = ['显示 %d / %d 项' % (visible, len(tasks)), '已完成 %d / %d' % (summary['completed'], summary['total'])]
        if summary['active']:
            parts.append('活动 %d' % summary['active'])
        if summary['speed']:
            parts.append('总速度 %s/s' % human_size(summary['speed']))
        if summary['remaining']:
            parts.append('剩余 %s' % human_size(summary['remaining']))
        if summary['unknown']:
            parts.append('未知大小 %d 本' % summary['unknown'])
        if summary['eta'] is not None:
            parts.append('预计 %d 分 %d 秒' % divmod(int(summary['eta']), 60))
        elif summary['active']:
            parts.append('预计剩余 %s' % summary['eta_reason'])
        if summary.get('record_pending'):
            # 文件已保存但历史写入失败：不算“已完成”，提示用户可修复
            parts.append('记录待修复 %d' % summary['record_pending'])
        try:
            plan_text = self.quota_plan().short()
        except Exception:  # noqa: BLE001
            plan_text = ''
        if plan_text:
            parts.append('额度：' + plan_text.split(' · ', 1)[-1])
        failures = summary.get('failures') or []
        if failures:
            # 失败原因分类统计：用户一眼看出“这次 12 个失败里 9 个是网络”
            parts.append('失败：' + '、'.join('%s %d' % (item['label'], item['count']) for item in failures[:4]))
        text = ' · '.join(parts)
        self.queue_summary.set(text)
        for name, var in self.queue_view_labels.items():
            count = len(tasks) if name == '全部' else sum(t.status in self.VIEW_STATUSES[name] for t in tasks)
            var.set('%s %d' % (name, count))
        self.queue_pause_all_button.configure(text='全部：暂停 %d' % sum(t.status in ('waiting', 'downloading') for t in tasks))
        self.queue_resume_all_button.configure(text='全部：继续 %d' % sum(t.status == 'paused' for t in tasks))
        parts = ['视图 ' + self.queue_view_var.get()] if self.queue_view_var.get() != '全部' else []
        if self.queue_status_filter.get() != '全部':
            parts.append('状态 ' + self.queue_status_filter.get())
        if self.queue_year_filter.get() != '全部':
            parts.append(self.queue_year_filter.get())
        self.queue_filter_summary.set(parts)
        self.queue_filter_summary.value.set(self.queue_filter_summary.value.get() + '；全局暂停/继续包含筛选外任务，待开始需手动开始。')
        if tasks and not visible:
            self.queue_table.set_empty_state('当前视图没有匹配的任务。', action_text='查看全部任务', command=self.reset_queue_filters)
        elif not tasks:
            self.queue_table.set_empty_state('这里还没有下载任务。', action_text='去搜索', command=lambda: self.show_page('search'))

    def jump_queue_tasks(self, task_ids=None):
        """插队优先下载：右键所指 / 勾选的等待中任务排到正在下载的任务后面、其他等待任务之前；不打断正在下载的任务。"""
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
        groups = [
            [('插队优先下载', self.jump_queue_tasks), ('置顶', lambda: self.reorder_selected_tasks('top')),
             ('上移', lambda: self.reorder_selected_tasks('up')), ('下移', lambda: self.reorder_selected_tasks('down'))],
            [('全选显示的任务', lambda: self.queue_checks.select_all()), ('取消选择', lambda: self.queue_checks.clear()),
             ('从队列移出', self.remove_selected_tasks)],
            [('重试选中失败项（未选时全部）', self.retry_failed_tasks), ('查看失败详情', self.show_task_error_details),
             ('复制失败信息', self.copy_failed_task_errors), ('清空已完成', self.clear_finished_tasks),
             ('清空失败记录', self.clear_failed_tasks), ('修复记录', self.repair_download_records)],
            [('本批入队结果…', self.show_batch_result), ('显示列…', lambda: self.queue_table.show_columns_menu()),
             ('滚到顶部', self.queue_scroll_top), ('滚到底部', self.queue_scroll_bottom)],
        ]
        for index, group in enumerate(groups):
            if index:
                menu.add_separator()
            for text, callback in group:
                menu.add_command(label=text, command=callback)
        if not getattr(self, '_last_batch_result', None):
            menu.entryconfigure('本批入队结果…', state='disabled')
        button = getattr(self, 'queue_more_button', None)
        if button is not None and button.winfo_ismapped():
            x, y = button.winfo_rootx(), button.winfo_rooty() + button.winfo_height()
        else:
            x, y = self.root.winfo_pointerxy()
        menu.post(x, y)
        self.queue_more = menu
