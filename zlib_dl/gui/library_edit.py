"""标签与阅读状态编辑：显式修改字段、批量事务、最近一次撤销。"""
import tkinter as tk
from tkinter import ttk
from .widgets import action_button

TAG_MODES = {'追加标签': 'append', '移除标签': 'remove', '替换全部标签': 'replace'}


def show_editor(host, records):
    if not records:
        host.toast('请先勾选要编辑的书', 'warning')
        return
    dialog = tk.Toplevel(host.root)
    dialog.title('批量标签与阅读状态')
    dialog.transient(host.root)
    body = ttk.Frame(dialog, padding=16)
    body.pack(fill='both', expand=True)
    body.columnconfigure(0, weight=1)
    ttk.Label(body, text='编辑已勾选的 %d 本书' % len(records), style='Heading.TLabel').grid(row=0, column=0, sticky='w')
    ttk.Label(body, text='只提交明确修改的字段；保存后可在书库撤销最近一次修改。',
              style='Muted.TLabel', wraplength=450).grid(row=1, column=0, sticky='w', pady=(6, 14))
    apply_tags = tk.BooleanVar(master=dialog, value=False)
    ttk.Checkbutton(body, text='修改标签', variable=apply_tags).grid(row=2, column=0, sticky='w')
    mode = tk.StringVar(master=dialog, value='替换全部标签' if len(records) == 1 else '追加标签')
    ttk.Combobox(body, textvariable=mode, values=list(TAG_MODES), state='readonly').grid(row=3, column=0, sticky='ew', pady=6)
    tags = tk.StringVar(master=dialog, value=records[0]['tags'] if len(records) == 1 else '')
    entry = ttk.Entry(body, textvariable=tags, width=42)
    entry.grid(row=4, column=0, sticky='ew')
    ttk.Label(body, text='用逗号分隔。替换全部标签且留空时，会清除原有标签。',
              style='Muted.TLabel', wraplength=450).grid(row=5, column=0, sticky='w', pady=(4, 12))
    for var in (tags, mode):
        var.trace_add('write', lambda *args: apply_tags.set(True))
    ttk.Label(body, text='阅读状态').grid(row=6, column=0, sticky='w')
    state = tk.StringVar(master=dialog, value='不修改')
    ttk.Combobox(body, textvariable=state, values=['不修改', '未读', '在读', '已读'],
                 state='readonly').grid(row=7, column=0, sticky='ew', pady=6)
    hint = tk.StringVar(master=dialog)
    ttk.Label(body, textvariable=hint, style='Info.TLabel', wraplength=450).grid(row=8, column=0, sticky='w', pady=6)

    def save():
        if not apply_tags.get() and state.get() == '不修改':
            hint.set('尚未选择要修改的字段。')
            return
        edits = host.ctx.db.edit_library_annotations(
            [r['id'] for r in records], tags=tags.get() if apply_tags.get() else None,
            tag_mode=TAG_MODES[mode.get()], read_state=None if state.get() == '不修改' else state.get())
        if edits:
            host._library_annotation_undo = edits
            host.library_undo_button.configure(state='normal')
        dialog.destroy()
        host.refresh_library()
        host.toast('已修改 %d 本；可在书库点击“撤销标签修改”' % len(edits), 'success')

    buttons = ttk.Frame(body)
    buttons.grid(row=9, column=0, sticky='e', pady=(8, 0))
    action_button(buttons, text='取消', command=dialog.destroy).pack(side='left', padx=4)
    action_button(buttons, text='保存', icon='save', role='primary', command=save).pack(side='left')
    dialog.bind('<Escape>', lambda event: dialog.destroy())
    host._library_edit_state = {'dialog': dialog, 'tags': tags, 'mode': mode,
                                'apply_tags': apply_tags, 'read_state': state, 'save': save}
    entry.focus_set()
    return dialog
