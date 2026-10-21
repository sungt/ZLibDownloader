"""长期书库的入口、智能分类恢复、本地详情和维护记录。"""
import json
import tkinter as tk
from tkinter import ttk

from .catalog_dialog import CatalogDialog, refresh_after_catalog
from .widgets import DataTable, action_button

ORIGINS = {'全部来源':'', '网站下载':'download', '本地导入':'local'}


class CatalogMixin:
    def library_import_local(self):
        from .library_import import show_import
        return show_import(self)

    def library_batch_paths(self):
        from .library_paths import show_paths
        return show_paths(self)

    def library_categories(self):
        from .library_categories import show_categories
        return show_categories(self)

    def library_relations(self):
        from .library_relations import show_relations
        return show_relations(self)

    def apply_library_collection(self, criteria):
        criteria=self.ctx.db.validate_collection(criteria)
        self.reset_library_filters(refresh=False)
        variables={'query':self.library_query,'read_state':self.library_read,'isbn':self.library_isbn,
            'year_from':self.library_year_from,'year_to':self.library_year_to,'min_size':self.library_size_from,
            'max_size':self.library_size_to,'tag':self.library_tag,'group_field':self.library_group_field,
            'group_value':self.library_group_value}
        for key,var in variables.items():
            if key in criteria and criteria[key] != '':
                var.set(str(criteria[key]))
        self.library_favorite.set(bool(criteria.get('favorite',False)))
        self.library_format.set(str(criteria['extension']).upper() if criteria.get('extension') else '全部格式')
        self.library_origin.set(next((label for label,value in ORIGINS.items() if value==criteria.get('origin','')),'全部来源'))
        if hasattr(self,'library_quality'):
            self.library_quality.set(criteria.get('quality') or '底本不限')
        self.library_year_filter.set({'none':'只看无年份','has':'只看有年份'}.get(criteria.get('year_state'),'全部'))
        self.show_page('library')
        self.refresh_library(1)

    def library_maintenance(self):
        from ..services.library_files import undo_operation
        dialog=CatalogDialog(self,'书库维护记录',width=920,height=600)
        ttk.Label(dialog.top,text='路径、标签和关系调整会保留记录。撤销时会保留后续人工修改；电子书文件不会删除。',
                  wraplength=760,style='Info.TLabel').pack(anchor='w')
        table=DataTable(dialog.body,[('time','操作时间',180),('kind','操作',140),('status','状态',100)],height=14,show_tree=False)
        table.frame.pack(fill='both',expand=True)
        lookup={}
        def reload():
            def ready(rows):
                lookup.clear();table.clear()
                for item in rows:
                    iid='operation-'+item['id'];lookup[iid]=item
                    table.add((item['created_at'],{'paths':'批量路径登记','tags':'标签整理','relations':'作品版次关系'}.get(item['kind'],item['kind']),
                               '已撤销' if item['undone_at'] else '可撤销'),iid=iid)
                dialog.status.set('最近 %d 次维护操作。' % len(rows))
            dialog.start(lambda cancel:self.ctx.db.catalog_operations(),ready,name='读取维护记录')
        def undo():
            iid=table.tree.focus() or next(iter(table.selected()),'')
            row=lookup.get(iid)
            if not row or row['undone_at']:
                dialog.status.set('请选择一次尚未撤销的操作。');return
            def ready(result):
                refresh_after_catalog(self)
                dialog.status.set('已撤销 %d 项，保留后续改动或已移除记录 %d 项。' % (result['restored'],result['skipped']))
                row['undone_at']='已撤销';table.tree.set(iid,'status','已撤销')
            dialog.start(lambda cancel:undo_operation(self.ctx,row['id']),ready,name='撤销书库维护')
        button=dialog.buttons.add(action_button(dialog.buttons,text='撤销所选操作',icon='refresh',command=undo))
        refresh=dialog.buttons.add(action_button(dialog.buttons,text='刷新记录',icon='refresh',command=reload))
        dialog._controls.extend((button,refresh))
        self._library_maintenance_state={'dialog':dialog,'table':table,'rows':lookup,'undo':undo}
        reload()
        return dialog

    def show_local_book_detail(self,book):
        dialog=CatalogDialog(self,'本地书目详情 - '+(book.title or '未命名'),width=840,height=580)
        from .theme import PALETTE
        text=tk.Text(dialog.body,wrap='word',relief='flat',borderwidth=0,background=PALETTE['surface'],
                     foreground=PALETTE['text'],insertbackground=PALETTE['text'])
        scrollbar=ttk.Scrollbar(dialog.body,orient='vertical',command=text.yview)
        text.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side='right',fill='y');text.pack(fill='both',expand=True)
        state={'record':None}
        def ready(records):
            row=records[0] if records else None
            state['record']=row
            if row is None:
                dialog.status.set('本地书库记录已不存在。');return
            sources=json.loads(row.get('metadata_sources') or '{}')
            lines=['书名：'+row['title'],'作者：'+(row['author'] or '未填写'),'出版社：'+(row['publisher'] or '未填写'),
                   '年份：'+(row['year'] or '未填写'),'ISBN：'+(row['isbn'] or '未填写'),'格式：'+row['extension'].upper(),
                   '来源：本地导入','登记时间：'+(row.get('added_at') or ''),'文件位置：'+row['file_path'],'',
                   '元数据来源：']+['%s：%s' % ({'title':'书名','author':'作者','publisher':'出版社','year':'年份','isbn':'ISBN','language':'语言'}.get(key,key),value) for key,value in sources.items()]
            text.insert('1.0','\n'.join(lines));text.configure(state='disabled')
            dialog.status.set('本地书目可打开或预览。若要查找网站版本，可按书名重新搜索。')
        def work(cancel):
            row=self.ctx.db.find_download(book.id,book.hash,book.extension,exact=True)
            return [row] if row else []
        def open_file():
            if state['record']:self.open_path(state['record']['file_path'])
        def preview():
            if state['record']:self.preview_epub(state['record']['file_path'],state['record']['title'])
        dialog.buttons.add(action_button(dialog.buttons,text='打开文件',icon='book',command=open_file))
        if book.extension.lower()=='epub':
            dialog.buttons.add(action_button(dialog.buttons,text='内置预览',icon='book',command=preview))
        dialog.buttons.add(action_button(dialog.buttons,text='按书名搜索网站版本',icon='search',command=lambda:self.search_by_book_title(book)))
        dialog.start(work,ready,name='读取本地书目')
        self._local_detail_state={'dialog':dialog,'text':text,'state':state}
        return dialog
