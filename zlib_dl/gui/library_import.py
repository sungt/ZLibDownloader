"""本地导入：选择/扫描、查重预览、书目修订和明确提交。"""
from dataclasses import asdict
import tkinter as tk
from tkinter import ttk, filedialog

from .. import config
from ..netutil import human_size
from ..services.library_import import scan_import, apply_import
from .catalog_dialog import CatalogDialog, refresh_after_catalog
from .flow_toolbar import FlowToolbar
from .table_tools import CheckSelection
from .widgets import DataTable, action_button


class ImportDialog(CatalogDialog):
    def __init__(self,host):
        super().__init__(host,'导入本地电子书')
        self.plan = None
        self.rows = {}
        self.recursive = tk.BooleanVar(master=self.window,value=True)
        self.inspect_existing = tk.BooleanVar(master=self.window,value=True)
        self.allow_copies = tk.BooleanVar(master=self.window,value=False)
        ttk.Label(self.top,text='只登记原文件的位置和书目，不移动文件，也不计为网站下载。',
                  style='Info.TLabel',wraplength=760).pack(anchor='w')
        bar = FlowToolbar(self.top)
        bar.pack(fill='x',pady=6)
        files = bar.add(action_button(bar,text='选择多个文件',icon='folder',command=self.choose_files))
        folder = bar.add(action_button(bar,text='扫描文件夹',icon='folder',command=self.choose_folder))
        bar.add(ttk.Checkbutton(bar,text='包含子目录',variable=self.recursive))
        bar.add(ttk.Checkbutton(bar,text='核对已有文件指纹（首次较慢）',variable=self.inspect_existing))
        options = FlowToolbar(self.top)
        options.pack(fill='x')
        options.add(ttk.Checkbutton(options,text='允许登记相同内容的其他文件副本',variable=self.allow_copies))
        options.add(action_button(options,text='勾选可导入项',icon='check',command=self.select_eligible))
        edit = options.add(action_button(options,text='修订当前行书目',icon='edit',command=self.edit_current))
        self.table = DataTable(self.body,[('checked','选择',44),('status','核对',105),('title','书名',210),
            ('author','作者',140),('year','年份',60),('extension','格式',65),('size','大小',85),
            ('basis','来源与依据',290),('path','原文件',400)],height=14)
        self.table.frame.pack(fill='both',expand=True)
        self.table.configure_layout(['checked','status','title','extension','basis'])
        self.apply_button = self.buttons.add(action_button(self.buttons,text='导入选中',icon='check',
                                                          role='primary',command=self.apply,state='disabled'))
        self.checks = CheckSelection(self.table,changed=self.sync)
        self._controls.extend((files,folder,edit,self.apply_button))
        self.table.set_empty_state('选择电子书文件或扫描已有目录。\nEPUB 会读取书目；其他格式可根据文件名修订。')
        self.status.set('尚未扫描。重复、损坏和已登记的路径会分别列出。')

    def choose_files(self):
        paths = filedialog.askopenfilenames(parent=self.window,title='选择本地电子书',
            filetypes=[('电子书',' '.join('*.'+ext.lower() for ext in config.SUPPORTED_EXTENSIONS)),('所有文件','*.*')])
        if paths:
            self.scan(paths)

    def choose_folder(self):
        path = filedialog.askdirectory(parent=self.window,title='选择已有电子书目录')
        if path:
            self.scan([path])

    def scan(self,paths):
        recursive, inspect = self.recursive.get(), self.inspect_existing.get()
        def ready(plan):
            self.plan = plan
            self.table.clear()
            self.rows.clear()
            labels = {'new':'可导入','existing_path':'路径已登记','duplicate_content':'相同内容','invalid':'无法导入'}
            for index,item in enumerate(plan.candidates):
                iid = 'import-'+str(index)
                self.rows[iid] = item
                self.table.add((labels[item.status],item.title,item.author,item.year,item.extension.upper(),
                    human_size(item.filesize),item.reason,item.path),iid=iid)
            self.select_eligible()
            self.status.set('扫描 %d 个文件：可导入 %d，重复内容 %d，已登记 %d，损坏 %d；目录问题 %d。' % (
                len(plan.candidates),sum(i.status=='new' for i in plan.candidates),
                sum(i.status=='duplicate_content' for i in plan.candidates),
                sum(i.status=='existing_path' for i in plan.candidates),sum(i.status=='invalid' for i in plan.candidates),len(plan.issues)))
            if plan.issues:
                self.status.set(self.status.get()+' '+plan.issues[0]['reason'])
        self.start(lambda cancel:scan_import(self.host.ctx,list(paths),recursive=recursive,inspect_existing=inspect,
                                            cancel=cancel,progress=self.progress),ready,name='扫描本地图书')

    def select_eligible(self):
        copies = self.allow_copies.get()
        self.table.tree.selection_set([iid for iid,item in self.rows.items() if item.status=='new' or
                                       (copies and item.status=='duplicate_content')])
        self.checks.sync()
        self.sync()

    def sync(self):
        count = len(self.table.selected())
        self.apply_button.configure(text='导入选中 %d 项' % count,state='normal' if count and not self.busy else 'disabled')

    def apply(self):
        candidates = [self.rows[iid] for iid in self.table.selected() if iid in self.rows]
        copies = self.allow_copies.get()
        def done(result):
            imported = set(result['imported'])
            self.status.set('已导入 %d 个文件；提交时发现已登记 %d 个。原文件保持原位。' % (len(imported),len(result['skipped'])))
            self.table.tree.selection_remove(*self.table.selected())
            self.checks.sync()
            self.sync()
            refresh_after_catalog(self.host)
        self.start(lambda cancel:apply_import(self.host.ctx,candidates,allow_copies=copies,cancel=cancel),done,name='登记本地书库')

    def edit_current(self):
        iid = self.table.tree.focus() or next(iter(self.table.selected()),'')
        item = self.rows.get(iid)
        if item is None or item.status not in ('new','duplicate_content'):
            self.status.set('请定位一行可导入的文件。')
            return
        dialog = tk.Toplevel(self.window)
        dialog.title('修订导入书目')
        dialog.transient(self.window)
        dialog.resizable(False,False)
        body = ttk.Frame(dialog,padding=16)
        body.pack(fill='both',expand=True)
        fields = {}
        for index,(key,label) in enumerate((('title','书名'),('author','作者'),('publisher','出版社'),
                                           ('year','年份'),('isbn','ISBN'),('language','语言'))):
            ttk.Label(body,text=label).grid(row=index,column=0,sticky='w',pady=4)
            var = fields[key] = tk.StringVar(master=dialog,value=getattr(item,key))
            ttk.Entry(body,textvariable=var,width=36).grid(row=index,column=1,pady=4)
        def save():
            from ..models import normalize_year
            if not fields['title'].get().strip():
                self.status.set('书名不能为空。')
                return
            if fields['year'].get().strip() and not normalize_year(fields['year'].get()):
                self.status.set('年份应为 1 到 9999 之间的年份。')
                return
            for key,var in fields.items():
                value = var.get().strip()
                if value != getattr(item,key):
                    setattr(item,key,value)
                    item.metadata_sources[key] = '人工修订'
            self.table.tree.set(iid,'title',item.title)
            self.table.tree.set(iid,'author',item.author)
            self.table.tree.set(iid,'year',item.year)
            dialog.destroy()
        action_button(body,text='保存修订',icon='save',role='primary',command=save).grid(row=7,column=1,sticky='e',pady=8)
        dialog.bind('<Escape>',lambda event:dialog.destroy())
        self.edit_state = {'dialog':dialog,'fields':fields,'save':save}


def show_import(host):
    dialog = ImportDialog(host)
    host._library_import_dialog = dialog
    return dialog
