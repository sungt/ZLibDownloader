"""书库维护弹窗的共有布局与后台任务生命周期。"""
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox

from ..services.library_files import LibraryCancelled
from .flow_toolbar import FlowToolbar
from .widgets import action_button


class CatalogDialog:
    def __init__(self, host, title, *, width=1080, height=720):
        self.host = host
        if not hasattr(host,'_catalog_dialogs'):
            host._catalog_dialogs = set()
        host._catalog_dialogs.add(self)
        self.thread = None
        self.window = tk.Toplevel(host.root)
        self.window.title(title)
        self.window.transient(host.root)
        scale = host._ui_scale
        w = min(round(width*scale), self.window.winfo_screenwidth()-64)
        h = min(round(height*scale), self.window.winfo_screenheight()-72)
        self.window.geometry('%dx%d' % (w,h))
        self.window.minsize(min(round(800*scale),w),min(round(480*scale),h))
        self.closed = self.busy = False
        self.cancel = threading.Event()
        self.status = tk.StringVar(master=self.window)
        self.top = ttk.Frame(self.window,padding=(14,12,14,4))
        self.top.pack(fill='x')
        self.footer = ttk.Frame(self.window,padding=(14,4,14,12))
        self.footer.pack(side='bottom',fill='x')
        self.buttons = FlowToolbar(self.footer)
        self.buttons.pack(fill='x')
        self.cancel_button = self.buttons.add(action_button(self.buttons,text='取消当前操作',icon='close',
                                                         command=self.cancel_job,state='disabled'))
        self.buttons.add(action_button(self.buttons,text='关闭',icon='close',command=self.close))
        self.status_label = ttk.Label(self.footer,textvariable=self.status,style='Muted.TLabel',wraplength=max(400,w-40))
        self.status_label.pack(fill='x',pady=(6,0))
        self.body = ttk.Frame(self.window,padding=(14,2,14,2))
        self.body.pack(fill='both',expand=True)
        self.window.protocol('WM_DELETE_WINDOW',self.close)
        self.window.bind('<Escape>',lambda event:self.close())
        self.window.bind('<Destroy>',self._destroy,add='+')
        self._controls = []
        self._last_progress = 0

    def close(self):
        self.cancel.set()
        if not self.closed:
            self.closed = True
            self.window.destroy()

    def _destroy(self,event):
        if event.widget is self.window:
            self.closed = True
            self.cancel.set()
            getattr(self.host,'_catalog_cancel_events',set()).discard(self.cancel)
            if not self.busy:
                self.host._catalog_dialogs.discard(self)

    def cancel_job(self):
        self.cancel.set()
        self.status.set('正在取消；已完成提交的操作可在“维护记录”中查看。')

    def progress(self,index,path):
        now = time.monotonic()
        if now-self._last_progress < .2:
            return
        self._last_progress = now
        def display(text):
            if not self.closed:
                self.status.set(text)
        self.host.queue.put(('job_done',{'name':'书库扫描进度', 'result':'已检查 %d 项 · %s' % (index,path),
                                         'callback':display}))

    def start(self, work, done, *, name='书库维护'):
        if self.busy or self.closed:
            return False
        self.busy = True
        self.cancel = threading.Event()
        events = getattr(self.host,'_catalog_cancel_events',None)
        if events is None:
            events = self.host._catalog_cancel_events = set()
        events.add(self.cancel)
        event = self.cancel
        self.cancel_button.configure(state='normal')
        for control in self._controls:
            control.configure(state='disabled')
        self.status.set(name+'…')
        def finish():
            events.discard(event)
            self.busy = False
            if self.closed:
                self.host._catalog_dialogs.discard(self)
                return False
            self.cancel_button.configure(state='disabled')
            for control in self._controls:
                control.configure(state='normal')
            if hasattr(self,'sync'):
                self.sync()
            return True
        def success(result):
            if finish():
                done(result)
        def failure(error):
            if finish():
                self.status.set(str(error))
                if not isinstance(error,LibraryCancelled):
                    messagebox.showerror(name,str(error),parent=self.window)
        self.thread = self.host.run_async(lambda:work(event),on_done=success,on_error=failure,name=name,silent_error=True)
        return True


def refresh_after_catalog(host):
    host.ctx.invalidate_library_stats()
    host.refresh_library()
    host.refresh_history()
    host._refresh_book_download_markers()
