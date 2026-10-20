"""批量路径修复的核对预览；强匹配与待确认项分开呈现。"""
import os
import tkinter as tk
from tkinter import ttk, filedialog

from ..services.library_files import plan_paths, apply_paths, index_fingerprints
from .catalog_dialog import CatalogDialog, refresh_after_catalog
from .flow_toolbar import FlowToolbar
from .table_tools import CheckSelection
from .widgets import DataTable, action_button


class PathsDialog(CatalogDialog):
    def __init__(self,host):
        super().__init__(host,'批量修复文件路径')
        self.plan = None
        self.rows = {}
        self.selected_ids = [row['id'] for row in host.selected_library()]
        self.only_selected = tk.BooleanVar(master=self.window,value=bool(self.selected_ids))
        self.missing_only = tk.BooleanVar(master=self.window,value=True)
        self.allow_review = tk.BooleanVar(master=self.window,value=False)
        self.old = tk.StringVar(master=self.window,value=host.ctx.settings.download_dir)
        self.new = tk.StringVar(master=self.window)
        ttk.Label(self.top,text='把旧根目录映射到新根目录。只更新记录位置，原文件不会移动。',
                  style='Info.TLabel',wraplength=760).pack(anchor='w')
        for label,var in (('旧根目录',self.old),('新根目录',self.new)):
            bar = FlowToolbar(self.top)
            bar.pack(fill='x',pady=4)
            bar.add(ttk.Label(bar,text=label))
            bar.add(ttk.Entry(bar,textvariable=var,width=46))
            bar.add(action_button(bar,text='选择目录',icon='folder',command=lambda v=var:self.browse(v)))
        controls = FlowToolbar(self.top)
        controls.pack(fill='x',pady=4)
        controls.add(ttk.Checkbutton(controls,text='仅当前勾选 %d 项' % len(self.selected_ids),variable=self.only_selected))
        controls.add(ttk.Checkbutton(controls,text='仅修复原文件缺失项',variable=self.missing_only))
        preview = controls.add(action_button(controls,text='预览映射',icon='search',command=self.preview))
        indexes = controls.add(action_button(controls,text='为现有文件建立指纹',icon='check',command=self.index_existing))
        options = FlowToolbar(self.top)
        options.pack(fill='x')
        options.add(ttk.Checkbutton(options,text='确认允许仅按路径、格式和大小匹配的候选',variable=self.allow_review))
        options.add(action_button(options,text='勾选可登记项',icon='check',command=self.select_eligible))
        self.table = DataTable(self.body,[('checked','选择',44),('status','结果',100),('title','书名',190),
            ('basis','核对依据',280),('old','原位置',350),('new','新位置',350)],height=14)
        self.table.frame.pack(fill='both',expand=True)
        self.table.configure_layout(['checked','status','title','basis'])
        self.apply_button = self.buttons.add(action_button(self.buttons,text='登记选中路径',icon='check',
                                                          role='primary',command=self.apply,state='disabled'))
        self.checks = CheckSelection(self.table,changed=self.sync)
        self._controls.extend((preview,indexes,self.apply_button))
        self.table.set_empty_state('填写旧根目录和新根目录，再预览映射。')
        self.status.set('旧目录可以已经不存在；内容不符、缺失及活动任务会阻止登记。')

    def browse(self,var):
        path = filedialog.askdirectory(parent=self.window,title='选择目录',mustexist=False)
        if path:
            var.set(path)

    def record_ids(self):
        if self.only_selected.get():
            if not self.selected_ids:
                raise ValueError('打开此窗口时未勾选书目，请取消“仅当前勾选”或返回书库选择')
            return self.selected_ids
        return None

    def preview(self):
        try:
            ids = self.record_ids()
            old,new,missing = self.old.get().strip(),self.new.get().strip(),self.missing_only.get()
            if not old or not new:
                raise ValueError('请填写新旧根目录')
        except ValueError as error:
            self.status.set(str(error));return
        self.input_state = (old,new,missing,self.only_selected.get())
        tasks = list(self.host.ctx.downloads.queue.all())
        def work(cancel):
            records = self.host.ctx.db.catalog_records(ids)
            return plan_paths(records,old,new,missing_only=missing,tasks=tasks,cancel=cancel,progress=self.progress)
        def ready(plan):
            self.plan = plan
            self.table.clear();self.rows.clear()
            labels = {'verified':'指纹一致','review':'待确认','blocked':'不可登记','unchanged':'无需更改'}
            for index,item in enumerate(plan.candidates):
                iid='path-'+str(index);self.rows[iid]=item
                self.table.add((labels[item.status],item.title,item.reason,item.before,item.after),iid=iid)
            self.select_eligible()
            self.status.set('共 %d 项：指纹一致 %d，待确认 %d，不可登记 %d，无需更改 %d。' % (
                len(plan.candidates),sum(i.status=='verified' for i in plan.candidates),sum(i.status=='review' for i in plan.candidates),
                sum(i.status=='blocked' for i in plan.candidates),sum(i.status=='unchanged' for i in plan.candidates)))
        self.start(work,ready,name='核对批量路径')

    def select_eligible(self):
        self.table.tree.selection_set([iid for iid,item in self.rows.items() if item.status=='verified' or
                                       (self.allow_review.get() and item.status=='review')])
        self.checks.sync()
        self.sync()

    def sync(self):
        count=len(self.table.selected())
        self.apply_button.configure(text='登记选中路径 %d 项' % count,state='normal' if count and not self.busy else 'disabled')

    def apply(self):
        current=(self.old.get().strip(),self.new.get().strip(),self.missing_only.get(),self.only_selected.get())
        if current != getattr(self,'input_state',None):
            self.status.set('目录或范围已更改，请重新预览后登记。');return
        selected=[self.rows[iid] for iid in self.table.selected() if iid in self.rows]
        weak=self.allow_review.get()
        def done(result):
            self.status.set('已登记 %d 项。需要撤销时打开“维护记录”。' % len(result['changes']))
            self.table.tree.selection_remove(*self.table.selected())
            self.checks.sync()
            refresh_after_catalog(self.host)
        self.start(lambda cancel:apply_paths(self.host.ctx,selected,allow_review=weak,cancel=cancel),done,name='登记批量路径')

    def index_existing(self):
        try:
            ids=self.record_ids()
        except ValueError as error:
            self.status.set(str(error));return
        def work(cancel):
            return index_fingerprints(self.host.ctx,self.host.ctx.db.catalog_records(ids),cancel=cancel)
        def done(result):
            self.status.set('已建立 %d 个文件指纹；未处理 %d 个。' % (result['indexed'],len(result['failures'])))
            if result['failures']:
                self.status.set(self.status.get()+' '+result['failures'][0]['reason'])
        self.start(work,done,name='建立原文件指纹')


def show_paths(host):
    dialog=PathsDialog(host)
    host._library_paths_dialog=dialog
    return dialog
