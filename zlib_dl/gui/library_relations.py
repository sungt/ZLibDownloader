"""作品、版次、文件三层浏览与手动关联。"""
import json
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from ..services.library_relations import suggest_relations
from .catalog_dialog import CatalogDialog, refresh_after_catalog
from .flow_toolbar import FlowToolbar
from .widgets import DataTable, action_button


class RelationsDialog(CatalogDialog):
    def __init__(self,host):
        super().__init__(host,'作品、版次与文件',width=1140,height=760)
        self.rows = {}
        self.target = None
        self.query = tk.StringVar(master=self.window)
        self.target_text = tk.StringVar(master=self.window,value='尚未设置目标：选择作品、版次或文件，再点“设为目标”。')
        ttk.Label(self.top,text='同一作品可含不同版次；同一版次可含不同格式或副本。关联与拆分不会删除文件。',
                  style='Info.TLabel',wraplength=880).pack(anchor='w')
        bar=FlowToolbar(self.top);bar.pack(fill='x',pady=5)
        entry=bar.add(ttk.Entry(bar,textvariable=self.query,width=24))
        entry.bind('<Return>',lambda event:self.reload())
        refresh=bar.add(action_button(bar,text='查找 / 刷新',icon='search',command=self.reload))
        seed=bar.add(action_button(bar,text='登记全部未分组文件',icon='book',command=self.seed_all))
        self._controls.extend((refresh,seed))
        operations=FlowToolbar(self.top);operations.pack(fill='x',pady=3)
        for text,command in (('设为目标',self.set_target),('归入目标版次',lambda:self.link('edition')),
                             ('归入目标作品',lambda:self.link('work')),('拆分为独立作品',lambda:self.link('split')),
                             ('匹配建议',self.suggestions),('修订版次信息',self.edit_edition),('修订作品信息',self.edit_work)):
            button=operations.add(action_button(operations,text=text,command=command))
            self._controls.append(button)
        ttk.Label(self.top,textvariable=self.target_text,style='Muted.TLabel',wraplength=850).pack(fill='x',pady=4)
        self.tree=ttk.Treeview(self.body,columns=('kind','author','year','isbn','basis'),show='tree headings',selectmode='extended')
        self.tree.heading('#0',text='作品 → 版次 → 文件')
        self.tree.column('#0',width=360,minwidth=180,stretch=True)
        for key,label,width in (('kind','层级',70),('author','作者',120),('year','年份',70),('isbn','ISBN',150),('basis','依据',300)):
            self.tree.heading(key,text=label);self.tree.column(key,width=round(width*host._ui_scale),minwidth=50,stretch=False)
        vertical=ttk.Scrollbar(self.body,orient='vertical',command=self.tree.yview)
        horizontal=ttk.Scrollbar(self.body,orient='horizontal',command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set,xscrollcommand=horizontal.set)
        vertical.pack(side='right',fill='y');horizontal.pack(side='bottom',fill='x');self.tree.pack(fill='both',expand=True)
        export=self.buttons.add(action_button(self.buttons,text='导出当前结构',icon='save',command=self.export))
        self._controls.append(export)
        selected=[row['id'] for row in host.selected_library()]
        if not selected:
            selected=[row['id'] for row in host._library_records.values()]
        self.reload(ensure=selected)

    def reload(self,ensure=()):
        query=self.query.get().strip()
        def work(cancel):
            if ensure:
                self.host.ctx.db.catalog_ensure_members(ensure)
            return self.host.ctx.db.catalog_structure(query=query,limit=1000)
        def ready(records):
            self.rows={row['id']:row for row in records}
            self.tree.delete(*self.tree.get_children())
            for row in records:
                work='work-'+row['work_id'];edition='edition-'+row['edition_id'];file='file-'+str(row['id'])
                if not self.tree.exists(work):
                    self.tree.insert('', 'end',iid=work,text=row['work_title'],values=('作品',row['work_author'],'','',''),open=True)
                if not self.tree.exists(edition):
                    label=row['edition_label'] or row['edition_title'] or '未命名版次'
                    self.tree.insert(work,'end',iid=edition,text=label,values=('版次','',row['edition_year'],row['edition_isbn'],
                                     ' · '.join(v for v in (row['edition_publisher'],row['edition_year']) if v)),open=True)
                self.tree.insert(edition,'end',iid=file,text=row['title']+' · '+row['extension'].upper(),
                                 values=('文件',row['author'],row['year'],row['isbn'],row['evidence']))
            self.status.set('显示 %d 个文件；最多显示 1000 个，可输入书名、作者、ISBN 缩小范围。旧书库先登记层级后再关联。' % len(records))
        self.start(work,ready,name='读取作品与版次')

    def seed_all(self):
        def work(cancel):
            records=self.host.ctx.db.catalog_records()
            from ..services.library_files import check_cancel
            for start in range(0,len(records),200):
                check_cancel(cancel)
                self.host.ctx.db.catalog_ensure_members([row['id'] for row in records[start:start+200]])
            return len(records)
        self.start(work,lambda count:self.reload(),name='登记书库作品层级')

    def selected_ids(self):
        output=[]
        def collect(iid):
            if iid.startswith('file-'):
                output.append(int(iid[5:]))
            else:
                for child in self.tree.get_children(iid):collect(child)
        for iid in self.tree.selection():collect(iid)
        return list(dict.fromkeys(output))

    def selected_record(self):
        ids=self.selected_ids()
        return self.rows.get(ids[0]) if ids else None

    def set_target(self):
        row=self.selected_record()
        if row:
            self.target=dict(row)
            self.target_text.set('目标作品：%s；目标版次：%s；ISBN：%s' % (
                row['work_title'],row['edition_label'] or row['edition_title'],row['edition_isbn'] or '未填写'))
        else:self.status.set('请先选一个作品、版次或文件。')

    def link(self,mode):
        ids=self.selected_ids()
        if not ids:
            self.status.set('请先选择要整理的文件；选择作品或版次会包含其显示的文件。');return
        if mode!='split' and not self.target:
            self.status.set('请先设置目标作品或版次。');return
        target_id='' if mode=='split' else self.target['edition_id' if mode=='edition' else 'work_id']
        label={'edition':'归入同一版次','work':'归入同一作品并保留各版次','split':'拆分为独立作品与版次'}[mode]
        if not messagebox.askyesno('确认关系调整','把选中的 %d 个文件%s？\n只修改书库关系，文件保留；可在维护记录中撤销。' % (len(ids),label),parent=self.window):
            return
        def ready(result):
            refresh_after_catalog(self.host)
            self.reload()
        self.start(lambda cancel:self.host.ctx.db.catalog_link(ids,mode=mode,target_id=target_id),ready,name='调整书库关系')

    def suggestions(self):
        ids=self.selected_ids()
        if not ids:
            self.status.set('请选择要查找关联的文件。');return
        def work(cancel):
            records=self.host.ctx.db.catalog_structure(limit=1000000)
            selected=[row for row in records if row['id'] in ids]
            return suggest_relations(selected,records)
        def ready(matches):
            dialog=CatalogDialog(self.host,'版次匹配建议',width=1000,height=600)
            ttk.Label(dialog.top,text='建议只显示匹配依据。选中目标后返回确认，程序不会自动合并或删除文件。',wraplength=760).pack(anchor='w')
            table=DataTable(dialog.body,[('title','目标书目',260),('kind','建议关系',110),('basis','匹配依据',560)],height=12,show_tree=False)
            table.frame.pack(fill='both',expand=True)
            lookup={}
            for index,item in enumerate(matches):
                iid='match-'+str(index);lookup[iid]=item
                table.add((item['title'],'同版候选' if item['kind']=='edition' else '作品候选',item['basis']),iid=iid)
            def choose():
                iid=table.tree.focus() or next(iter(table.selected()),'')
                match=lookup.get(iid)
                if match:
                    self.target=dict(match['target']);self.target_text.set('匹配目标：'+match['title']+'；'+match['basis']);dialog.close()
            dialog.buttons.add(action_button(dialog.buttons,text='使用所选目标',icon='check',command=choose))
            dialog.status.set('共 %d 个候选，须自行核对版本信息。' % len(matches))
            self.suggestion_state={'dialog':dialog,'table':table,'matches':lookup,'choose':choose}
        self.start(work,ready,name='匹配作品与版次')

    def edit_edition(self):
        row=self.selected_record()
        if not row:
            self.status.set('请先选择一个版次或文件。');return
        dialog=tk.Toplevel(self.window);dialog.title('修订版次信息');dialog.transient(self.window);dialog.resizable(False,False)
        body=ttk.Frame(dialog,padding=16);body.pack(fill='both',expand=True)
        fields={}
        for index,(key,label,value) in enumerate((('title','版次书名',row['edition_title']),('author','作者',row['author']),
            ('publisher','出版社',row['edition_publisher']),('year','出版年份',row['edition_year']),
            ('isbn','ISBN',row['edition_isbn']),('label','版次说明',row['edition_label']))):
            ttk.Label(body,text=label).grid(row=index,column=0,sticky='w',pady=4)
            var=fields[key]=tk.StringVar(master=dialog,value=value)
            ttk.Entry(body,textvariable=var,width=34).grid(row=index,column=1,pady=4)
        def save():
            values={key:var.get().strip() for key,var in fields.items()}
            from ..models import normalize_year
            if not values['title'] or (values['year'] and not normalize_year(values['year'])):
                messagebox.showinfo('版次信息','请填写书名和有效年份（可留空）。',parent=dialog);return
            def saved(_):
                dialog.destroy();refresh_after_catalog(self.host);self.reload()
            self.start(lambda cancel:self.host.ctx.db.catalog_edit_edition(row['edition_id'],**values),saved,name='保存版次信息')
        ttk.Label(body,text='信息保存在书库中，不改原电子书文件。',style='Muted.TLabel').grid(row=6,column=0,columnspan=2,pady=6)
        action_button(body,text='保存版次信息',icon='save',role='primary',command=save).grid(row=7,column=1,sticky='e')
        self.edit_state={'dialog':dialog,'fields':fields,'save':save}

    def edit_work(self):
        row=self.selected_record()
        if not row:
            self.status.set('请先选择一个作品。');return
        dialog=tk.Toplevel(self.window);dialog.title('修订作品信息');dialog.transient(self.window);dialog.resizable(False,False)
        body=ttk.Frame(dialog,padding=16);body.pack()
        title=tk.StringVar(master=dialog,value=row['work_title']);author=tk.StringVar(master=dialog,value=row['work_author'])
        for index,(label,var) in enumerate((('作品名',title),('作者',author))):
            ttk.Label(body,text=label).grid(row=index,column=0,pady=5)
            ttk.Entry(body,textvariable=var,width=34).grid(row=index,column=1,pady=5)
        def save():
            name,creator=title.get().strip(),author.get().strip()
            if not name:return
            def saved(_):
                dialog.destroy();refresh_after_catalog(self.host);self.reload()
            self.start(lambda cancel:self.host.ctx.db.catalog_edit_work(row['work_id'],title=name,author=creator),saved,name='保存作品信息')
        action_button(body,text='保存作品信息',icon='save',role='primary',command=save).grid(row=2,column=1,sticky='e',pady=8)
        self.work_edit_state={'dialog':dialog,'title':title,'author':author,'save':save}

    def export(self):
        path=filedialog.asksaveasfilename(parent=self.window,title='导出当前作品结构（含本地路径）',defaultextension='.json',filetypes=[('JSON','*.json')])
        if not path:return
        records=list(self.rows.values())
        def work(cancel):
            with open(path,'w',encoding='utf-8') as stream:
                json.dump({'version':1,'files':records},stream,ensure_ascii=False,indent=2)
        self.start(work,lambda _:self.status.set('已导出当前显示的作品、版次和文件关系。'),name='导出书库结构')


def show_relations(host):
    dialog=RelationsDialog(host)
    host._library_relations_dialog=dialog
    return dialog
