"""标签与智能分类：精确标签、动态筛选，不复制或删除图书。"""
import tkinter as tk
from tkinter import ttk, simpledialog, messagebox

from .catalog_dialog import CatalogDialog, refresh_after_catalog
from .flow_toolbar import FlowToolbar
from .widgets import DataTable, action_button


class CategoriesDialog(CatalogDialog):
    def __init__(self,host):
        super().__init__(host,'标签与智能分类',width=900,height=640)
        self.collections = {}
        ttk.Label(self.top,text='标签按完整名称筛选；智能分类会随书库内容自动更新。',
                  style='Info.TLabel',wraplength=720).pack(anchor='w')
        tabs = self.tabs = ttk.Notebook(self.body)
        tabs.pack(fill='both',expand=True)
        tags = ttk.Frame(tabs);collections = ttk.Frame(tabs)
        tabs.add(tags,text='标签管理');tabs.add(collections,text='智能分类')
        tagbar=FlowToolbar(tags);tagbar.pack(fill='x',pady=6)
        for text,command in (('按标签查看',self.apply_tag),('重命名 / 合并',self.rename_tag),('从全部书目移除此标签',self.remove_tag)):
            button=tagbar.add(action_button(tagbar,text=text,command=command))
            self._controls.append(button)
        self.tag_table=DataTable(tags,[('tag','标签',340),('count','文件数',100)],height=12,show_tree=False)
        self.tag_table.frame.pack(fill='both',expand=True)
        self.tag_table.tree.bind('<Double-1>',lambda event:self.apply_tag())
        classbar=FlowToolbar(collections);classbar.pack(fill='x',pady=6)
        for text,command in (('应用分类',self.apply_collection),('保存当前书库筛选',self.save_current),('删除分类',self.delete_collection)):
            button=classbar.add(action_button(classbar,text=text,command=command))
            self._controls.append(button)
        self.collection_table=DataTable(collections,[('name','分类名称',220),('criteria','筛选条件',450)],height=12,show_tree=False)
        self.collection_table.frame.pack(fill='both',expand=True)
        self.collection_table.tree.bind('<Double-1>',lambda event:self.apply_collection())
        refresh=self.buttons.add(action_button(self.buttons,text='刷新',icon='refresh',command=self.reload))
        self._controls.append(refresh)
        self.reload()

    def reload(self):
        def work(cancel):
            return self.host.ctx.db.catalog_tags(),self.host.ctx.db.catalog_collections()
        def ready(result):
            tags,collections=result
            self.tag_table.clear();self.collection_table.clear();self.collections.clear()
            for index,(tag,count) in enumerate(tags):
                self.tag_table.add((tag,str(count)),iid='tag-'+str(index))
            names={'query':'查找','extension':'格式','favorite':'收藏','read_state':'阅读','year_state':'年份状态',
                   'isbn':'ISBN','year_from':'年份起','year_to':'年份止','min_size':'最小字节','max_size':'最大字节',
                   'tag':'标签','origin':'来源','group_field':'精确字段','group_value':'精确值','quality':'底本'}
            for index,item in enumerate(collections):
                iid='collection-'+str(index);self.collections[iid]=item
                summary=' · '.join('%s=%s' % (names.get(key,key),value) for key,value in item['criteria'].items() if value)
                self.collection_table.add((item['name'],summary or '全部书库'),iid=iid)
            self.status.set('共 %d 个标签、%d 个智能分类。重命名、合并和移除可在维护记录中撤销。' % (len(tags),len(collections)))
        self.start(work,ready,name='读取标签与分类')

    def selected_tag(self):
        iid=self.tag_table.tree.focus() or next(iter(self.tag_table.selected()),'')
        return str(self.tag_table.tree.set(iid,'tag')) if iid else ''

    def apply_tag(self):
        tag=self.selected_tag()
        if not tag:
            self.status.set('请先选择一个标签。');return
        self.host.reset_library_filters(refresh=False)
        self.host.library_tag.set(tag)
        self.host.refresh_library(1)
        self.close()

    def rename_tag(self):
        old=self.selected_tag()
        if not old:
            self.status.set('请先选择一个标签。');return
        new=simpledialog.askstring('重命名 / 合并标签','新名称（与现有标签同名时会合并）：',initialvalue=old,parent=self.window)
        if new is None or not new.strip() or new.strip()==old:
            return
        self.change_tag(old,new.strip())

    def remove_tag(self):
        old=self.selected_tag()
        if old and messagebox.askyesno('移除标签','从全部书目移除“%s”？书目和文件保留，可从维护记录撤销。' % old,parent=self.window):
            self.change_tag(old,'')

    def change_tag(self,old,new):
        def ready(result):
            self.status.set('已更新 %d 个文件的标签。' % result['count'])
            refresh_after_catalog(self.host)
            self.reload()
        self.start(lambda cancel:self.host.ctx.db.catalog_rename_tag(old,new),ready,name='批量更新标签')

    def save_current(self):
        criteria=self.host.library_filter_values()
        name=simpledialog.askstring('保存智能分类','分类名称：',parent=self.window)
        if not name:
            return
        existing={item['name'] for item in self.collections.values()}
        if name.strip() in existing and not messagebox.askyesno('替换智能分类','同名分类已存在，替换其筛选条件？',parent=self.window):
            return
        def done(_):
            self.reload()
        self.start(lambda cancel:self.host.ctx.db.catalog_save_collection(name,criteria),done,name='保存智能分类')

    def selected_collection(self):
        iid=self.collection_table.tree.focus() or next(iter(self.collection_table.selected()),'')
        return self.collections.get(iid)

    def apply_collection(self):
        item=self.selected_collection()
        if item:
            self.host.apply_library_collection(item['criteria'])
            self.close()
        else:
            self.status.set('请先选择一个智能分类。')

    def delete_collection(self):
        item=self.selected_collection()
        if item and messagebox.askyesno('删除分类','删除“%s”？书目与标签保留。' % item['name'],parent=self.window):
            self.start(lambda cancel:self.host.ctx.db.catalog_delete_collection(item['name']),lambda _:self.reload(),name='删除智能分类')


def show_categories(host):
    dialog=CategoriesDialog(host)
    host._library_categories_dialog=dialog
    return dialog
