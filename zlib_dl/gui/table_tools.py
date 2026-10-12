"""复选集合与行焦点分离、键盘范围选择、完整单元格悬浮提示。"""
import tkinter as tk
from tkinter import ttk


def deletion_rows(table):
    """Del 的目标行：优先已勾选/选中的行；没有勾选时退回当前点击（焦点）行。

    默认复选框模式下，点击一行只移动焦点、不改变勾选集合；只按 Del 也应能
    删除刚点击的那一行，不必先勾选。
    """
    rows = [iid for iid in table.tree.selection() if table.exists(iid)]
    if rows:
        return rows
    focus = table.tree.focus()
    return [focus] if focus and table.exists(focus) else []


class CheckSelection:
    def __init__(self, table, *, mode=None, changed=None):
        self.table, self.tree = table, table.tree
        table.checks = self
        self.mode = mode or (lambda: "checkbox")
        self.changed = changed
        self.anchor = ""
        self.tree.bind('<Button-1>', self.click, add='+')
        self.tree.bind('<space>', self.space)
        self.tree.bind('<Control-a>', self.select_all)
        self.tree.bind('<Escape>', self.clear)
        for key, delta in (('Up', -1), ('Down', 1)):
            self.tree.bind('<' + key + '>', lambda e, step=delta: self.move(step, e))
        self.tree.bind('<<TreeviewSelect>>', self.sync, add='+')
        self.tree.heading('checked', command=self.toggle_all)
        self.sync()

    def sync(self, event=None):
        checked = set(self.tree.selection())
        for iid in self.tree.get_children():
            self.tree.set(iid, 'checked', '☑' if iid in checked else '☐')
        if self.changed:
            self.changed()

    def toggle(self, iid, event=None):
        rows = list(self.tree.get_children())
        if event is not None and event.state & 1 and self.anchor in rows:
            start, end = sorted((rows.index(self.anchor), rows.index(iid)))
            self.tree.selection_add(*rows[start:end + 1])
        elif iid in self.tree.selection():
            self.tree.selection_remove(iid)
        else:
            self.tree.selection_add(iid)
        if event is None or not event.state & 1 or self.anchor not in rows:
            self.anchor = iid
        self.tree.focus(iid)
        self.sync()

    def click(self, event):
        if self.tree.identify_region(event.x, event.y) not in ('cell', 'tree'):
            return
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.focus_set()
        self.tree.focus(iid)
        column = self.tree.identify_column(event.x)
        checked_column = self.tree.column(column, 'id') if column != '#0' else '#0'
        if checked_column == 'checked' or self.mode() == 'row' or event.state & 5:
            self.toggle(iid, event)
        return 'break'

    def space(self, event=None):
        iid = self.tree.focus()
        if iid:
            self.toggle(iid, event)
        return 'break'

    def move(self, delta, event):
        rows = list(self.tree.get_children())
        if rows:
            current = self.tree.focus()
            index = rows.index(current) if current in rows else (0 if delta < 0 else -1)
            iid = rows[max(0, min(len(rows) - 1, index + delta))]
            self.tree.focus(iid)
            self.tree.see(iid)
            if event.state & 1:
                self.toggle(iid, event)
        return 'break'

    def select_all(self, event=None):
        self.tree.selection_set(self.tree.get_children())
        self.sync()
        return 'break'

    def toggle_all(self):
        rows = self.tree.get_children()
        if rows and len(self.tree.selection()) == len(rows):
            self.clear()
        else:
            self.select_all()

    def clear(self, event=None):
        self.tree.selection_remove(*self.tree.selection())
        self.sync()
        return 'break'


class CellTooltip:
    def __init__(self, tree):
        self.tree, self.window, self.after, self.cell = tree, None, None, None
        tree.bind('<Motion>', self.motion, add='+')
        for event in ('<Leave>', '<ButtonPress>', '<MouseWheel>', '<KeyPress>', '<Unmap>'):
            tree.bind(event, self.hide, add='+')

    def hide(self, event=None):
        if self.after:
            self.tree.after_cancel(self.after)
            self.after = None
        if self.window:
            self.window.destroy()
            self.window = None
        self.cell = None

    def motion(self, event):
        row = self.tree.identify_row(event.y)
        column = self.tree.identify_column(event.x)
        if not row or column == '#0' or self.tree.identify_region(event.x, event.y) != 'cell':
            self.hide()
            return
        key = self.tree.column(column, 'id')
        if key not in ('title', 'error', 'path', 'checked'):
            self.hide()
            return
        cell = (row, key)
        if cell == self.cell:
            return
        self.hide()
        self.cell = cell
        text = self.tree.set(row, key)
        if key == 'checked':
            text = ('已勾选' if row in self.tree.selection() else '未勾选') + '；空格切换，Shift 可选范围，Esc 取消选择'
        self.after = self.tree.after(550, lambda: self.show(text, event.x_root, event.y_root))

    def show(self, text, x, y):
        self.after = None
        if not text or not self.tree.winfo_ismapped():
            return
        self.window = tk.Toplevel(self.tree)
        self.window.overrideredirect(True)
        ttk.Label(self.window, text=text, wraplength=560, justify='left', padding=(12, 9),
                  style='Tooltip.TLabel').pack()
        self.window.update_idletasks()
        left = min(x + 18, self.tree.winfo_screenwidth() - self.window.winfo_reqwidth() - 12)
        top = min(y + 24, self.tree.winfo_screenheight() - self.window.winfo_reqheight() - 12)
        self.window.geometry('+%d+%d' % (max(0, left), max(0, top)))
