"""按可用宽度换行的工具栏。子控件保持正常尺寸，隐藏操作显式管理。"""
import tkinter as tk
from tkinter import ttk


class FlowToolbar(ttk.Frame):
    def __init__(self, parent, *, gap=5, row_gap=4, **kwargs):
        super().__init__(parent, **kwargs)
        self.gap, self.row_gap = gap, row_gap
        self.items = []
        self._flow_after = None
        self._flow_layout = None
        self._flow_traces = []
        self.pack_propagate(False)
        self.bind('<Configure>', lambda event: self.refresh(), add='+')
        self.bind('<Destroy>', self._destroy, add='+')

    def add(self, widget, *, visible=True):
        self.items.append([widget, visible])
        widget.bind('<Configure>', lambda event: self.refresh(), add='+')
        configure = widget.configure
        def update(*args, **kwargs):
            value = configure(*args, **kwargs)
            if args or kwargs:
                self.refresh()
            return value
        widget.configure = update
        widget.config = update
        try:
            variable = str(widget.cget('textvariable'))
            if variable:
                command = self.register(lambda *args: self.refresh())
                self.tk.call('trace', 'add', 'variable', variable, 'write', command)
                self._flow_traces.append((variable, command))
        except tk.TclError:
            pass
        self.refresh()
        return widget

    def group(self, **kwargs):
        return self.add(ttk.Frame(self, **kwargs))

    def show(self, widget, visible=True):
        for item in self.items:
            if item[0] is widget:
                item[1] = visible
                if not visible:
                    widget.place_forget()
                self.refresh()
                return

    def refresh(self):
        if self._flow_after is None:
            try:
                self._flow_after = self.after_idle(self.reflow)
            except tk.TclError:
                pass

    def reflow(self):
        self._flow_after = None
        if not self.winfo_exists():
            return
        available = self.winfo_width()
        if available <= 1:
            available = 800
        x = y = row_height = 0
        layout = []
        for widget, visible in self.items:
            if not visible or not widget.winfo_exists():
                continue
            width = min(available, widget.winfo_reqwidth())
            height = widget.winfo_reqheight()
            if x and x + width > available:
                x, y, row_height = 0, y + row_height + self.row_gap, 0
            layout.append((widget, x, y, width, height))
            x += width + self.gap
            row_height = max(row_height, height)
        signature = [(str(w), x, y, width, height) for w, x, y, width, height in layout]
        if signature == self._flow_layout:
            return
        self._flow_layout = signature
        for widget, x, y, width, height in layout:
            widget.place(x=x, y=y, width=width, height=height)
        self.configure(height=max(1, y + row_height))

    def _destroy(self, event):
        if event.widget is not self:
            return
        for variable, command in self._flow_traces:
            try:
                self.tk.call('trace', 'remove', 'variable', variable, 'write', command)
            except tk.TclError:
                pass
        self._flow_traces.clear()
        if self._flow_after is not None:
            try:
                self.after_cancel(self._flow_after)
            except tk.TclError:
                pass
            self._flow_after = None


class FilterSummary(ttk.Frame):
    """可见的条件摘要与清除入口；文字宽度跟随容器。"""
    def __init__(self, parent, *, command, **kwargs):
        super().__init__(parent, **kwargs)
        from .widgets import action_button
        self.clear = action_button(self, text='清除筛选', icon='close', command=command)
        self.clear.pack(side='right', padx=(8, 0))
        self.value = tk.StringVar(master=self)
        self._summary_pack = None
        self._summary_next = None
        self.label = ttk.Label(self, textvariable=self.value, style='Muted.TLabel', justify='left')
        self.label.pack(side='left', fill='x', expand=True)
        self.bind('<Configure>', self._fit, add='+')

    def _fit(self, event=None):
        self.label.configure(wraplength=max(120, self.winfo_width() - self.clear.winfo_reqwidth() - 12))

    def set(self, parts):
        parts = [str(p) for p in parts if p]
        self.value.set('生效条件：' + ' · '.join(parts) if parts else '未启用额外筛选')
        self.clear.configure(state='normal' if parts else 'disabled')
        if not parts and self.winfo_manager() == 'pack':
            siblings = self.master.pack_slaves()
            position = siblings.index(self)
            self._summary_next = siblings[position+1] if position+1 < len(siblings) else None
            self._summary_pack = self.pack_info()
            self.pack_forget()
        elif parts and not self.winfo_manager() and self._summary_pack:
            options = dict(self._summary_pack)
            next_widget = self._summary_next
            if next_widget is not None and next_widget.winfo_exists() and next_widget.winfo_manager() == 'pack':
                options['before'] = next_widget
            self.pack(**options)
        self._fit()
