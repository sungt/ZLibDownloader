"""分享版帮助与离线版本核对，只读取随包文档和用户选择的清单。"""
import json
import os
import re
import sys
import zipfile
from tkinter import ttk, filedialog, messagebox
from .. import config
from .widgets import action_button


def document_path(name):
    base = os.path.dirname(sys.executable) if getattr(sys, 'frozen', False) else os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    candidates = [os.path.join(base, name), os.path.join(base, 'docs', name)]
    if hasattr(sys, '_MEIPASS'):
        candidates.append(os.path.join(sys._MEIPASS, name))
    return next((path for path in candidates if os.path.isfile(path)), '')


class AboutMixin:
    def _build_about_page(self, parent):
        ttk.Label(parent, text='帮助与关于', style='Heading.TLabel').pack(anchor='w', pady=(0, 16))
        ttk.Label(parent, text='ZLibraryDownloader v%s' % config.APP_VERSION, style='Display.TLabel').pack(anchor='w')
        ttk.Label(parent, text='Windows x64 · 构建日期 %s' % config.BUILD_DATE, style='Muted.TLabel').pack(anchor='w', pady=(4, 10))
        ttk.Label(parent, text='本版完善下载可靠性、批量选书、多语言最近收录、本地书库与数据维护。\n'
            '电子书的下载格式由具体版本决定。选择“仅 EPUB”可避免回退到其它格式。\n'
            '账户属于使用者本人；首次使用需登录自己的账户，分享包不附任何账户资料。',
            wraplength=740, justify='left').pack(anchor='w', pady=14)
        controls = ttk.Frame(parent)
        controls.pack(fill='x', pady=10)
        for label, filename in [('使用说明', '使用说明.txt'), ('更新记录', '更新记录.txt')]:
            action_button(controls, text=label, icon='book', command=lambda name=filename: self.open_help(name)).pack(side='left', padx=4)
        action_button(controls, text='检查本地新版包', icon='refresh', command=self.check_local_release).pack(side='left', padx=4)
        action_button(controls, text='本次更新亮点', icon='check', command=self.show_release_highlights).pack(side='left', padx=4)
        action_button(controls, text='备份数据', icon='save', command=self.backup_data).pack(side='left', padx=4)
        ttk.Label(parent, text='数据目录：' + self.ctx.paths.root, wraplength=740).pack(anchor='w', pady=12)
        action_button(parent, text='打开数据目录', command=lambda: self.open_directory(self.ctx.paths.root)).pack(anchor='w')
        ttk.Label(parent, text='更新步骤：先备份数据 → 退出所有下载实例 → 解压新版到新目录 → 启动新版本。\n'
            '同一数据目录只能运行一个实例，再次启动会唤回窗口。数据升级前会保存数据库备份。\n'
            '回退需使用旧程序和相应的旧数据库备份；跨电脑迁移记录后应重新登录并修复书库路径。',
            wraplength=740, justify='left').pack(anchor='w', pady=18)
        ttk.Label(parent, text='快捷键：F1 / ? 快捷键帮助；Ctrl+K 命令面板；Ctrl+F 搜索；Ctrl+1…9 / Alt+1…9 切换页面；Ctrl+, / Alt+, 设置；Ctrl+Enter 下载勾选；Space 勾选；Shift 范围；Ctrl+A 全选本页；Ctrl+C 复制；Shift+F10 菜单；Ctrl+Q 退出',
            wraplength=740).pack(anchor='w', pady=8)

    def open_help(self, name='使用说明.txt'):
        path = document_path(name)
        if path:
            self.open_path(path)
        else:
            messagebox.showinfo('帮助', '随包文档缺失。请重新解压完整分享包，保留 EXE、说明书和版本清单。', parent=self.root)

    def check_local_release(self):
        path = filedialog.askopenfilename(parent=self.root, title='选择新版分享 ZIP 或版本清单',
            filetypes=[('分享 ZIP 或版本清单', '*.zip *.json')])
        if not path:
            return
        def work():
            if path.lower().endswith('.zip'):
                with zipfile.ZipFile(path) as archive:
                    candidates = [n for n in archive.namelist() if n.endswith('/version.json') or n == 'version.json']
                    if len(candidates) != 1 or archive.getinfo(candidates[0]).file_size > 8192:
                        raise ValueError('分享包缺少唯一版本清单')
                    manifest = json.loads(archive.read(candidates[0]))
            else:
                if os.path.getsize(path) > 8192:
                    raise ValueError('版本清单过大')
                with open(path, encoding='utf-8') as f:
                    manifest = json.load(f)
            if manifest.get('application') != config.APP_NAME or not re.fullmatch(r'\d+\.\d+\.\d+', str(manifest.get('version', ''))):
                raise ValueError('版本清单格式无效')
            return manifest
        def done(manifest):
            current = tuple(map(int, config.APP_VERSION.split('.')))
            selected = tuple(map(int, manifest['version'].split('.')))
            relation = '比当前版本新' if selected > current else ('与当前版本相同' if selected == current else '比当前版本旧')
            messagebox.showinfo('本地版本核对', '所选包 v%s，%s。\n这是版本清单核对，不代表发布者身份验证。请使用可信分享来源。\n需要更新时先备份数据，退出程序，再解压启动新版。' % (manifest['version'], relation), parent=self.root)
        self.run_async(work, on_done=done, name='核对版本')
