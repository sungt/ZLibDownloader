"""由用户主动操作的书目导入、数据导出、备份恢复和诊断预览。"""
import json
import os
import tkinter as tk
import zipfile
from tkinter import ttk, filedialog, messagebox
from .. import config
from ..data_tools import parse_book_links, export_rows, public_book, create_backup, inspect_backup, diagnostic_summary
from .widgets import action_button, DataTable
from .table_tools import CheckSelection


class DataActionsMixin:
    def export_book_list(self, books):
        path = filedialog.asksaveasfilename(parent=self.root, title='导出书单', defaultextension='.json',
            initialfile='ZLibrary书单.json', filetypes=[('JSON 书单', '*.json'), ('CSV 书单', '*.csv')])
        if path:
            self.run_async(lambda: export_rows(path, [public_book(b) for b in books]),
                on_done=lambda _: messagebox.showinfo('导出', '书单已保存', parent=self.root), name='导出书单')

    def export_history(self):
        path = filedialog.asksaveasfilename(parent=self.root, title='导出全部匹配历史', defaultextension='.csv',
            initialfile='ZLibrary下载历史.csv', filetypes=[('CSV', '*.csv'), ('JSON', '*.json')])
        if not path:
            return
        filters = dict(self._history_filters or {})
        def work():
            rows, offset = [], 0
            while True:
                entries = self.ctx.db.history(**filters, limit=1000, offset=offset)
                rows.extend(e.to_dict() for e in entries)
                if len(entries) < 1000:
                    break
                offset += 1000
            export_rows(path, rows)
            return len(rows)
        self.run_async(work, on_done=lambda count: messagebox.showinfo('导出历史', '已导出 %d 条匹配记录' % count, parent=self.root), name='导出历史')

    def import_book_links(self):
        dialog = tk.Toplevel(self.root)
        dialog.title('导入多条书目链接')
        dialog.transient(self.root)
        dialog.geometry('850x600')
        ttk.Label(dialog, text='每行一个完整 /book/ID/Hash 链接，最多 200 条；解析仅做本地检查，勾选预览后入队。', padding=12).pack(anchor='w')
        text = tk.Text(dialog, height=6, wrap='word')
        text.pack(fill='x', padx=12)
        table = DataTable(dialog, [('checked', '选择', 44), ('id', 'Book ID', 90), ('title', '书目', 220), ('link', '链接', 420)], height=10)
        table.frame.pack(fill='both', expand=True, padx=12, pady=8)
        checks = CheckSelection(table)
        mapping = {}
        table.configure_layout(['checked', 'id', 'title', 'link'],
            saved=self.ctx.settings.table_layouts.get('link_import'),
            on_change=lambda layout: self._save_table_layout('link_import', layout))
        self.bind_book_table_actions(table, lambda: mapping, source='manual')
        status = tk.StringVar(master=dialog)
        ttk.Label(dialog, textvariable=status, padding=10, wraplength=800).pack(anchor='w')
        def preview():
            books, invalid = parse_book_links(text.get('1.0', 'end-1c'))
            table.clear()
            mapping.clear()
            for index, book in enumerate(books):
                iid = str(index)
                mapping[iid] = book
                table.add((book.id, book.title, book.href), iid=iid)
            checks.select_all()
            status.set('有效 %d 条，重复版本已合并，无效 %d 条%s' % (len(books), len(invalid),
                '；' + '；'.join('第 %d 行：%s' % (e['line'], e['reason']) for e in invalid[:5]) if invalid else ''))
        def enqueue(planned):
            books = [mapping[i] for i in table.selected()]
            if books:
                added = self.add_books_to_queue(books, source='manual', planned=planned)
                status.set('本次新增 %d 本；队列“批量结果”可查看详细原因' % added)
        controls = ttk.Frame(dialog, padding=12)
        controls.pack(fill='x')
        for label, callback, role in [('解析预览', preview, 'secondary'), ('立即下载勾选', lambda: enqueue(False), 'primary'),
            ('加入待开始队列', lambda: enqueue(True), 'accent'), ('取消选择', checks.clear, 'secondary')]:
            action_button(controls, text=label, command=callback, role=role).pack(side='left', padx=3)
        action_button(controls, text='关闭', command=dialog.destroy).pack(side='right')
        self._import_dialog = {'dialog': dialog, 'text': text, 'table': table, 'preview': preview, 'enqueue': enqueue}

    def backup_data(self):
        path = filedialog.asksaveasfilename(parent=self.root, title='备份设置、书库、历史与队列',
            defaultextension='.zip', initialfile='ZLibrary数据备份.zip', filetypes=[('数据备份', '*.zip')])
        if path:
            self.run_async(lambda: create_backup(self.ctx, path), on_done=lambda _: messagebox.showinfo('备份完成',
                '已备份设置、记录、任务和布局；不含登录会话和电子书文件。\n跨电脑使用需要重新登录，文件路径可在书库修复。', parent=self.root), name='备份数据')

    def restore_data(self):
        path = filedialog.askopenfilename(parent=self.root, title='选择 ZLibrary 数据备份', filetypes=[('数据备份', '*.zip')])
        if not path:
            return
        def done(preview):
            if self.ctx.stats()['downloading']:
                messagebox.showinfo('恢复备份', '请先暂停下载，等待活动任务停下后恢复', parent=self.root)
                return
            c = preview['counts']
            text = '备份来自 v%s，书库 %d、历史 %d、任务 %d。\n将替换当前设置和这些记录；当前数据会先自动备份。\n登录会话和书籍文件保留，恢复任务默认暂停。是否继续？' % (
                preview['manifest']['app_version'], c['downloads'], c['history'], c['tasks'])
            if messagebox.askyesno('恢复预览', text, parent=self.root):
                self.run_async(lambda: self.ctx.restore_data(preview), on_done=self._restore_done, name='恢复数据')
        self.run_async(lambda: inspect_backup(path), on_done=done, name='读取备份预览')

    def _restore_done(self, backup):
        self._hook_download_events()
        self._sync_settings_controls()
        self._reload_queue_table()
        self.refresh_history()
        self.refresh_library()
        self._refresh_book_download_markers()
        messagebox.showinfo('恢复完成', '已恢复；任务保持暂停，可在队列选择继续。\n恢复前备份：%s' % backup, parent=self.root)

    def preview_diagnostics(self):
        summary = diagnostic_summary(self.ctx)
        text_value = json.dumps(summary, ensure_ascii=False, indent=2)
        dialog = tk.Toplevel(self.root)
        dialog.title('脱敏诊断预览')
        dialog.transient(self.root)
        dialog.geometry('760x580')
        ttk.Label(dialog, text='下方是将要导出的全部内容：版本、必要设置、状态和错误类别。默认不附原始日志。', padding=12).pack(anchor='w')
        text = tk.Text(dialog, wrap='word')
        text.pack(fill='both', expand=True, padx=12)
        text.insert('1.0', text_value)
        text.configure(state='disabled')
        controls = ttk.Frame(dialog, padding=12)
        controls.pack(fill='x')
        def copy():
            self.root.clipboard_clear()
            self.root.clipboard_append(text_value)
        def save():
            path = filedialog.asksaveasfilename(parent=dialog, defaultextension='.zip', initialfile='ZLibrary脱敏诊断.zip', filetypes=[('诊断包', '*.zip')])
            if path:
                with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr('diagnostics.json', text_value)
                messagebox.showinfo('导出诊断', '脱敏诊断包已保存，可自行分享', parent=dialog)
        action_button(controls, text='复制诊断摘要', icon='copy', command=copy).pack(side='left')
        action_button(controls, text='导出诊断 ZIP', icon='save', role='primary', command=save).pack(side='left', padx=6)
        action_button(controls, text='关闭', command=dialog.destroy).pack(side='right')
        self._diagnostic_dialog = dialog
