"""分组设置、显式校验、未保存状态与后台应用。"""
import os
import tkinter as tk
from tkinter import ttk
from urllib.parse import urlparse
from .. import config
from ..domains import parse_allowed_domain
from ..errors import ZlibError
from .widgets import action_button, setup_theme, ScrollablePanel
from .theme import THEME_LABELS

# 下拉框显示中文，保存仍用原有英文值（配置文件格式不变）
CHOICE_LABELS = {
    'after_download_action': {'none': '不执行', 'calibre': '加入 Calibre 书库', 'command': '运行自定义命令'},
    'density': {'comfortable': '标准', 'compact': '紧凑'},
    'selection_click_mode': {'row': '点击整行即勾选', 'locate': '点击行仅定位（复选框勾选）'},
    'double_click_action': {'select': '跟随点击选择（整行模式下切换勾选）', 'open': '打开详情或本地预览'},
    'douban_route': {'auto': '自动（先直连，连不上再走代理）', 'direct': '直连（不走代理）', 'proxy': '走“网络”页设置的代理'},
}


def choice_label(field, value):
    return CHOICE_LABELS[field].get(value, value)


def choice_value(field, label):
    return next((key for key, text in CHOICE_LABELS[field].items() if text == label), label)


EXTRA_FIELDS = ('filename_template', 'after_download_action', 'calibre_library', 'after_download_command', 'font_size', 'density', 'compact_nav', 'selection_click_mode', 'double_line_rows',
    'notify_on_newbooks', 'system_notifications', 'show_batch_plan', 'cover_cache_mb', 'cover_cache_days', 'douban_ratings', 'douban_browser_recovery', 'douban_route', 'confirm_delete_files',
    'speed_limit_kbps', 'double_click_action', 'queue_archive_days')


def snapshot(host):
    values = {}
    for attr, var in host._settings_variables.items():
        try:
            values[attr] = var.get()
        except tk.TclError:
            values[attr] = '[输入未完成]'
    values['format_preference'] = list(host.setting_format_list.get(0, 'end'))
    return values


def mark_dirty(host, *args):
    if getattr(host, '_syncing_settings', False):
        return
    current = snapshot(host)
    before = getattr(host, '_settings_saved_snapshot', current)
    changed = [key for key in current if current[key] != before.get(key)]
    host._settings_dirty = bool(changed)
    host.settings_save_hint.set('有 %d 项更改尚未保存' % len(changed) if changed else '设置已保存')


def build_settings(host, parent):
    settings = host.ctx.settings
    ttk.Label(parent, text='设置', style='Heading.TLabel').pack(anchor='w', pady=(0, 10))
    from .flow_toolbar import FlowToolbar
    actions = FlowToolbar(parent)
    actions.pack(side='bottom', fill='x', pady=8)
    host.settings_save_button = action_button(actions, text='保存设置', command=host.save_settings)
    actions.add(host.settings_save_button)
    actions.add(action_button(actions, text='恢复默认', command=host.reset_settings))
    host.settings_save_hint = tk.StringVar(master=host.root, value='设置已保存')
    actions.add(ttk.Label(actions, textvariable=host.settings_save_hint, style='Info.TLabel', wraplength=550))
    search = ttk.Frame(parent)
    search.pack(fill='x', pady=(0, 8))
    ttk.Label(search, text='搜索设置：').pack(side='left')
    host.settings_search_var = tk.StringVar(master=host.root)
    host.settings_search_entry = ttk.Entry(search, textvariable=host.settings_search_var, width=20)
    host.settings_search_entry.pack(side='left')
    host.settings_search_entry.bind('<Return>', lambda event: search_settings(host))
    action_button(search, text='查找', icon='search', command=lambda: search_settings(host)).pack(side='left', padx=4)
    host.settings_search_hint = tk.StringVar(master=host.root,
        value='回车定位；例：代理、字号、命名')
    ttk.Label(search, textvariable=host.settings_search_hint, style='Info.TLabel').pack(side='left', padx=10)
    notebook = host.settings_notebook = ttk.Notebook(parent)
    notebook.pack(fill='both', expand=True)
    frames = {}
    panels = {}
    for name in ('下载与格式', '网络', '启动与通知', '界面', '数据'):
        panel = ScrollablePanel(notebook)
        notebook.add(panel, text=name)
        frame = panel.content
        frame.columnconfigure(1, weight=1)
        frames[name] = frame
        panels[frame] = panel
    host._settings_panels = panels          # 内容 frame → 所在页，搜索定位用
    host._settings_search_items = []        # [(frame, 标签, 控件), …]
    host._settings_variables = {}
    host._syncing_settings = True
    def variable(attr, value, kind=tk.StringVar):
        var = kind(master=host.root, value=value)
        setattr(host, 'setting_' + attr, var)
        host._settings_variables[attr] = var
        return var
    def field(frame, row, label, attr, value, width=12, choices=None):
        ttk.Label(frame, text=label).grid(row=row, column=0, sticky='w', padx=(0, 12), pady=6)
        var = variable(attr, value)
        control = ttk.Combobox(frame, textvariable=var, values=choices, state='readonly', width=width) if choices else ttk.Entry(frame, textvariable=var, width=width)
        control.grid(row=row, column=1, sticky='ew', pady=6)
        host._settings_search_items.append((frame, label, control))
        return control
    def switch(frame, row, label, attr, value):
        var = variable(attr, value, tk.BooleanVar)
        toggle = ttk.Checkbutton(frame, text=label, variable=var)
        toggle.grid(row=row, column=0, columnspan=2, sticky='w', pady=7)
        host._settings_search_items.append((frame, label, toggle))
    frame=frames['下载与格式']
    ttk.Label(frame, text='保存目录').grid(row=0, column=0, sticky='w')
    directory = ttk.Frame(frame)
    directory.grid(row=0, column=1, sticky='ew', pady=6)
    dir_entry = ttk.Entry(directory, textvariable=variable('download_dir', settings.download_dir or config.default_download_dir()))
    dir_entry.pack(side='left', fill='x', expand=True)
    host._settings_search_items.append((frame, '保存目录', dir_entry))
    action_button(directory, text='浏览…', command=host._browse_download_dir).pack(side='left', padx=4)
    action_button(directory, text='打开', command=lambda: host.open_directory(host.setting_download_dir.get())).pack(side='left')
    field(frame, 1, '默认下载模式', 'download_mode', config.DOWNLOAD_MODES[settings.download_mode], choices=list(config.DOWNLOAD_MODES.values()))
    ttk.Label(frame, text='EPUB 优先后的回退顺序').grid(row=2, column=0, sticky='nw', pady=8)
    formats = ttk.Frame(frame)
    formats.grid(row=2, column=1, sticky='w', pady=6)
    host.setting_format_list = tk.Listbox(formats, height=5, exportselection=False, width=15)
    host.setting_format_list.pack(side='left')
    host._settings_search_items.append((frame, 'EPUB 优先后的回退顺序', host.setting_format_list))
    for ext in settings.format_preference:
        host.setting_format_list.insert('end', ext)
    controls = ttk.Frame(formats)
    controls.pack(side='left', padx=8)
    for label, callback in [('↑ 上移', lambda: host._move_format(-1)), ('↓ 下移', lambda: host._move_format(1))]:
        action_button(controls, text=label, command=callback).pack(fill='x', pady=1)
    host.setting_format_add = tk.StringVar(master=host.root, value='AZW3')
    ttk.Combobox(controls, textvariable=host.setting_format_add, values=config.SUPPORTED_EXTENSIONS, width=8, state='readonly').pack()
    bottom = ttk.Frame(controls)
    bottom.pack(fill='x')
    action_button(bottom, text='添加', command=host._add_format).pack(side='left')
    action_button(bottom, text='移除', command=host._remove_format).pack(side='left')
    field(frame, 3, '语言筛选默认值', 'language', config.LANGUAGE_LABELS.get(settings.language_filter, '全部'), choices=list(config.LANGUAGE_LABELS.values()))
    field(frame, 4, '同时下载数量（1–3；每账户最多 1 个）', 'max_concurrent', settings.max_concurrent)
    field(frame, 5, '全局限速（KB/s，0 = 不限速）', 'speed_limit_kbps', settings.speed_limit_kbps)
    switch(frame, 6, '启用文件身份校验的断点续传', 'resume', settings.resume_enabled)
    switch(frame, 7, '大批次开始前显示计划', 'show_batch_plan', settings.show_batch_plan)
    from ..naming import PLACEHOLDERS, PRESETS, preview as naming_preview
    ttk.Label(frame, text='文件命名').grid(row=8, column=0, sticky='w', pady=(10, 6))
    template_var = variable('filename_template', settings.filename_template)
    template_box = ttk.Combobox(frame, textvariable=template_var, values=PRESETS)
    template_box.grid(row=8, column=1, sticky='ew', pady=(10, 6))
    host._settings_search_items.append((frame, '文件命名', template_box))
    host.setting_template_preview = tk.StringVar(master=host.root)
    ttk.Label(frame, textvariable=host.setting_template_preview, style='Muted.TLabel', wraplength=650,
              justify='left').grid(row=9, column=1, sticky='w')
    ttk.Label(frame, text='留空使用网站原文件名；“/”表示子文件夹；可用 ' + ' '.join('{%s}' % k for k in PLACEHOLDERS)
              + '。缺少的信息会自动省略，扩展名按实际格式添加。', style='Muted.TLabel', wraplength=650,
              justify='left').grid(row=10, column=1, sticky='w', pady=(2, 8))

    def update_preview(*args):
        try:
            text = template_var.get().strip()
            host.setting_template_preview.set('示例：' + (naming_preview(text) if text else '使用网站提供的文件名'))
        except ValueError as exc:
            host.setting_template_preview.set('⚠ ' + str(exc))
    template_var.trace_add('write', update_preview)
    update_preview()

    # 下载完成后的动作
    field(frame, 11, '下载完成后', 'after_download_action',
          choice_label('after_download_action', settings.after_download_action),
          choices=list(CHOICE_LABELS['after_download_action'].values()))
    ttk.Label(frame, text='Calibre 书库').grid(row=12, column=0, sticky='w', pady=6)
    library_row = ttk.Frame(frame)
    library_row.grid(row=12, column=1, sticky='ew', pady=6)
    lib_entry = ttk.Entry(library_row, textvariable=variable('calibre_library', settings.calibre_library))
    lib_entry.pack(side='left', fill='x', expand=True)
    host._settings_search_items.append((frame, 'Calibre 书库', lib_entry))
    action_button(library_row, text='选择书库…', icon='folder', command=lambda: _choose_calibre_library(host)).pack(side='left', padx=4)
    field(frame, 13, '自定义命令', 'after_download_command', settings.after_download_command, width=45)
    ttk.Label(frame, text='Calibre：留空书库则加入 Calibre 当前默认书库；Calibre 主程序打开时，calibredb 可能无法写入，失败会在日志与提示中说明。\n'
              '自定义命令：可用 {文件} {文件夹} {书名} {作者} {格式} {ID}，每个值自动加引号、不经命令解释器执行；'
              '例如 "C:\\Program Files\\Sigil\\Sigil.exe" {文件}', style='Muted.TLabel', wraplength=650,
              justify='left').grid(row=14, column=1, sticky='w', pady=(2, 8))
    field(frame, 15, '队列中已完成任务保留天数（0–365，0 = 一直保留）', 'queue_archive_days', settings.queue_archive_days)
    ttk.Label(frame, text='超过天数的已完成、已取消任务自动移出下载队列；下载历史、本地书库和文件都不受影响。',
              style='Muted.TLabel', wraplength=650, justify='left').grid(row=16, column=1, sticky='w', pady=(2, 8))
    frame=frames['网络']
    proxy = field(frame, 0, '代理（http / https / socks5 / socks5h）', 'proxy', settings.proxy, width=45)
    proxy.configure(show='*')
    reveal = tk.BooleanVar(master=host.root, value=False)
    ttk.Checkbutton(frame, text='显示代理地址（可能含认证）', variable=reveal,
        command=lambda: proxy.configure(show='' if reveal.get() else '*')).grid(row=1, column=1, sticky='w')
    field(frame, 2, 'Z-Library Domain（留空自动）', 'domain', settings.domain, width=40)
    domain_actions=ttk.Frame(frame)
    domain_actions.grid(row=3, column=1, sticky='w', pady=6)
    action_button(domain_actions, text='检测域名', command=host.check_domains_dialog).pack(side='left')
    action_button(domain_actions, text='测试代理 / 连接', icon='globe', command=host.test_network_settings).pack(side='left', padx=6)
    action_button(domain_actions, text='网络诊断中心', icon='globe',
                  command=lambda: host.show_page('network')).pack(side='left')
    preferred = field(frame, 4, '自定义候选域名（逗号或空格分隔）', 'preferred_domains',
                      ' '.join(getattr(settings, 'preferred_domains', ()) or ()), width=40)
    host._settings_search_items.append((frame, '候选域名白名单', preferred))
    switch(frame, 5, '域名故障时自动切换（先匿名验证，只切换到达的域名）', 'auto_failover',
           bool(getattr(settings, 'auto_failover', True)))
    field(frame, 6, '网络超时（5–300 秒）', 'timeout', int(settings.network_timeout))
    field(frame, 7, '任务自动重试预算（0–10 次）', 'retries', settings.max_retries)
    ttk.Label(frame, text='网站验证、登录和额度错误不会通过无限重试处理；错误原因会在队列和日志中显示。\n'
              '自定义候选域名必须是白名单内的 Z-Library 域名；留空则只用内置候选。',
              wraplength=650, justify='left').grid(row=8, column=0, columnspan=2, sticky='w', pady=10)
    frame=frames['启动与通知']
    for i, (label, attr, value) in enumerate([
        ('启动时自动检测域名', 'auto_domain', settings.auto_detect_domain),
        ('启动时刷新账户额度', 'refresh_quota', settings.refresh_quota_on_start),
        ('下载完成时响铃与标题提示', 'notify', settings.notify_on_complete),
        ('下载完成时 Windows 通知（由系统通知设置决定显示）', 'system_notifications', settings.system_notifications),
        ('最近收录发现新书时响铃并在托盘处提示（窗口在后台也提示）', 'notify_on_newbooks', settings.notify_on_newbooks),
        ('启动时继续因退出而中断的任务（手动暂停仍保持暂停）', 'auto_resume', settings.auto_resume)]):
        switch(frame, i, label, attr, value)
    frame=frames['界面']
    field(frame, 0, '配色主题（立即应用）', 'theme', THEME_LABELS[settings.theme], choices=list(THEME_LABELS.values()))
    ttk.Label(frame, text='“跟随系统”读取 Windows 设置 → 个性化 → 颜色 → 应用模式；左侧导航底部也可一键切换深浅色。',
              style='Muted.TLabel', wraplength=650).grid(row=1, column=0, columnspan=2, sticky='w', pady=(0, 6))
    field(frame, 2, '字号（9–16，立即应用）', 'font_size', settings.font_size, choices=list(range(9,17)))
    field(frame, 3, '列表密度', 'density', choice_label('density', settings.density),
          choices=list(CHOICE_LABELS['density'].values()))
    field(frame, 4, '普通点击选择方式', 'selection_click_mode', choice_label('selection_click_mode', settings.selection_click_mode),
          choices=list(CHOICE_LABELS['selection_click_mode'].values()), width=26)
    ttk.Label(frame, text='点击整行即勾选（默认）：单击行内任意位置就勾选或取消，对搜索、收录、队列、历史、书库等所有列表生效；\n'
                           '点击行仅定位：点击行不改变勾选，仍需点复选框或按空格。',
              style='Muted.TLabel', wraplength=650).grid(row=5, column=0, columnspan=2, sticky='w', pady=6)
    switch(frame, 6, '收窄左侧导航', 'compact_nav', settings.compact_nav)
    switch(frame, 7, '双行高度（留出长书名与版本信息空间）', 'double_line_rows', settings.double_line_rows)
    switch(frame, 8, '按 Del 删除书库文件前先确认（关闭后与旧版一致，直接移入回收站）',
           'confirm_delete_files', settings.confirm_delete_files)
    ttk.Label(frame, text='键盘：F1 / ? 快捷键帮助 · Ctrl+K 命令面板 · Ctrl+F 搜索 · Ctrl+1…9 / Alt+1…9 切换页面 · Ctrl+, 设置 · 空格勾选 · Shift 范围 · Ctrl+A 全选本页 · Ctrl+C 复制 · Esc 取消选择 · Shift+F10 菜单 · Ctrl+Enter 下载', wraplength=650).grid(row=9, column=0, columnspan=2, sticky='w', pady=8)
    field(frame, 10, '双击图书行', 'double_click_action', choice_label('double_click_action', settings.double_click_action),
          choices=list(CHOICE_LABELS['double_click_action'].values()), width=36)
    ttk.Label(frame, text='Enter 始终打开当前行的详情或本地预览；Ctrl+Enter 下载已勾选书目。',
              style='Muted.TLabel', wraplength=650).grid(row=12, column=0, columnspan=2, sticky='w', pady=6)
    frame=frames['数据']
    switch(frame, 0, '启用搜索缓存', 'cache', settings.cache_enabled)
    field(frame, 1, '搜索缓存秒数（0–86400）', 'cache_ttl', settings.search_cache_ttl)
    field(frame, 2, '封面缓存容量 MiB（20–500）', 'cover_cache_mb', settings.cover_cache_mb)
    field(frame, 3, '封面缓存保留天数（1–365）', 'cover_cache_days', settings.cover_cache_days)
    switch(frame, 4, '在书单中显示豆瓣评分（联网获取，结果缓存在本地）', 'douban_ratings', settings.douban_ratings)
    switch(frame, 5, '豆瓣要求继续浏览时，使用 Chrome 自动恢复（需已安装）',
           'douban_browser_recovery', settings.douban_browser_recovery)
    field(frame, 6, '豆瓣连接方式', 'douban_route', choice_label('douban_route', settings.douban_route),
          choices=list(CHOICE_LABELS['douban_route'].values()), width=30)
    ttk.Label(frame, text='豆瓣是国内网站：经海外代理访问更容易被限流（“搜索访问太频繁”），所以默认先直连。'
                          '自动恢复只处理豆瓣的工作量证明验证；查询间隔 4 秒，被限流或连不上时整体暂停后再试。'
                          '通行 Cookie 仅在内存短期保存。',
              wraplength=680, style='Muted.TLabel').grid(row=7, column=0, columnspan=2, sticky='w', pady=6)
    host.douban_status_var = tk.StringVar(master=host.root, value='豆瓣查询状态：尚未查询')
    ttk.Label(frame, textvariable=host.douban_status_var, wraplength=680, style='Muted.TLabel').grid(
        row=8, column=0, columnspan=2, sticky='w', pady=4)
    for row, actions in enumerate([
        [('备份数据', host.backup_data), ('恢复备份', host.restore_data), ('打开数据目录', lambda: host.open_directory(host.ctx.paths.root))],
        [('清除搜索缓存', host.clear_search_cache), ('清除封面缓存', host.clear_cover_cache), ('清除豆瓣评分缓存', host.clear_douban_cache),
         ('立即重试评分查询', host.retry_douban_now), ('脱敏诊断包', host.preview_diagnostics)]], 9):
        controls=ttk.Frame(frame)
        controls.grid(row=row, column=0, columnspan=2, sticky='w', pady=10)
        for label, callback in actions:
            action_button(controls, text=label, command=callback).pack(side='left', padx=3)
    ttk.Label(frame, text='备份包含设置、书库、历史、队列和布局；排除登录会话和代理认证，不包含电子书。\n数据目录：' + host.ctx.paths.root,
        wraplength=680).grid(row=11, column=0, columnspan=2, sticky='w', pady=8)
    for var in host._settings_variables.values():
        var.trace_add('write', lambda *args: mark_dirty(host))
    finish_sync(host)


def _choose_calibre_library(host):
    from tkinter import filedialog
    path = filedialog.askdirectory(parent=host.root, title='选择 Calibre 书库文件夹（含 metadata.db）')
    if path:
        host.setting_calibre_library.set(path)


def search_settings(host):
    """设置搜索：按标签名或控件当前值匹配，切到所在页、滚动并聚焦该控件。"""
    query = (host.settings_search_var.get() or '').strip().casefold()
    if not query:
        host.settings_search_hint.set('请输入关键字，例如“代理”“字号”“命名”')
        return
    notebook = host.settings_notebook
    for tab_id in notebook.tabs():                     # 先匹配页签名
        title = notebook.tab(tab_id, 'text')
        if query in title.casefold():
            notebook.select(tab_id)
            host.settings_search_hint.set('已切换到“%s”' % title)
            return
    match = None
    for frame, label, widget in host._settings_search_items:
        if query in label.casefold():
            match = (frame, label, widget)
            break
        try:                                            # 再匹配当前值（如主题“深色”、模式名称）
            value = str(widget.get())
        except (AttributeError, tk.TclError, TypeError, ValueError):
            value = ''
        if value and query in value.casefold():
            match = (frame, label, widget)
            break
    if match is None:
        host.settings_search_hint.set('没有找到“%s”' % host.settings_search_var.get().strip())
        return
    frame, label, widget = match
    panel = getattr(host, '_settings_panels', {}).get(frame)
    if panel is not None:
        notebook.select(panel)
        try:                                            # 把控件滚到面板可见位置
            widget.update_idletasks()
            canvas = panel.canvas
            y = widget.winfo_y()
            height = max(1, panel.content.winfo_height())
            canvas.yview_moveto(max(0.0, min(1.0, (y - 30) / height)))
        except tk.TclError:
            pass
    try:
        widget.focus_set()
        widget.select_range(0, 'end')                   # Entry / Combobox 全选便于直接改
    except (AttributeError, tk.TclError):
        try:
            widget.focus_set()
        except tk.TclError:
            pass
    host.settings_search_hint.set('已定位：%s' % label)


def finish_sync(host):
    for field in EXTRA_FIELDS:
        value = getattr(host.ctx.settings, field)
        getattr(host, 'setting_' + field).set(choice_label(field, value) if field in CHOICE_LABELS else value)
    host.setting_theme.set(THEME_LABELS[host.ctx.settings.theme])
    host._settings_saved_snapshot = snapshot(host)
    host._settings_dirty = False
    host._syncing_settings = False
    host.settings_save_hint.set('设置已保存')


def save_settings(host, *, on_saved=None):
    if getattr(host, '_settings_saving', False):
        return False
    try:
        values = snapshot(host)
        numbers = {'max_concurrent': (1,3), 'timeout': (5,300), 'retries': (0,10), 'cache_ttl': (0,86400),
            'font_size': (9,16), 'cover_cache_mb': (20,500), 'cover_cache_days': (1,365),
            'speed_limit_kbps': (0, 100 * 1024), 'queue_archive_days': (0, 365)}
        for key, (low, high) in numbers.items():
            values[key] = int(values[key])
            if not low <= values[key] <= high:
                raise ValueError('%s 需在 %d–%d 之间' % (key, low, high))
        domain = parse_allowed_domain(values['domain'].strip()) if values['domain'].strip() else ''
        from ..naming import validate_template
        values['filename_template'] = validate_template(values['filename_template'])
        after = choice_value('after_download_action', values['after_download_action'])
        if after == 'command':
            from ..post_actions import validate_command
            values['after_download_command'] = validate_command(values['after_download_command'])
        elif after == 'calibre':
            from ..post_actions import find_calibredb
            if not find_calibredb():
                raise ValueError('未找到 calibredb：请先安装 Calibre，或改用“运行自定义命令”')
        proxy = values['proxy'].strip()
        if proxy:
            parsed = urlparse(proxy)
            if parsed.scheme not in ('http', 'https', 'socks5', 'socks5h') or not parsed.hostname or parsed.path not in ('','/') or parsed.query or parsed.fragment:
                raise ValueError('代理需为 http(s) 或 socks5(h) 地址，例如 http://127.0.0.1:7890')
            parsed.port
        changes = {key: (choice_value(key, values[key]) if key in CHOICE_LABELS else values[key])
                   for key in EXTRA_FIELDS}
        preferred = []
        for item in str(values.get('preferred_domains', '') or '').replace('，', ' ').replace(',', ' ').replace(';', ' ').split():
            try:
                normalized = parse_allowed_domain(item)
            except ZlibError as exc:
                raise ValueError('候选域名无效：%s（%s）' % (item, exc))
            if normalized not in preferred:
                preferred.append(normalized)
        changes['preferred_domains'] = preferred[:20]
        mapping = {'max_concurrent':'max_concurrent', 'timeout':'network_timeout', 'retries':'max_retries', 'cache_ttl':'search_cache_ttl',
            'auto_domain':'auto_detect_domain', 'refresh_quota':'refresh_quota_on_start', 'notify':'notify_on_complete',
            'auto_failover':'auto_failover',
            'cache':'cache_enabled', 'resume':'resume_enabled', 'auto_resume':'auto_resume'}
        changes.update({target: values[key] for key, target in mapping.items()})
        changes.update(download_dir=host._normalize_path(values['download_dir']) or config.default_download_dir(),
            proxy=proxy, domain=domain, format_preference=values['format_preference'] or list(config.DEFAULT_FORMAT_PREFERENCE),
            download_mode=next((k for k,v in config.DOWNLOAD_MODES.items() if v==values['download_mode']), 'prefer'),
            theme=next((k for k,v in THEME_LABELS.items() if v==values['theme']), 'light'),
            language_filter=next((k for k,v in config.LANGUAGE_LABELS.items() if v==values['language']), config.LANGUAGE_ALL))
    except (ValueError, TypeError, tk.TclError, ZlibError) as exc:
        host.settings_save_hint.set('尚未保存：' + str(exc))
        return False
    host._settings_saving = True
    host.settings_save_button.configure(state='disabled')
    host.settings_save_hint.set('正在应用设置…')
    def work():
        os.makedirs(changes['download_dir'], exist_ok=True)
        return host.ctx.update_settings(**changes)
    old_route = host.ctx.settings.douban_route
    def done(settings):
        host._settings_saving = False
        if settings.douban_route != old_route and getattr(host, 'douban_loader', None) is not None:
            host.douban_loader.retry_now()   # 换了连接方式：清掉暂停，马上按新方式查
        host.settings_save_button.configure(state='normal')
        host._sync_settings_controls()
        setup_theme(host.root, settings)
        host.refresh_window_minimum()
        host.nav_panel.apply_width(host.nav_width())
        host.update_theme_toggle()
        host.search_download_mode_var.set(config.DOWNLOAD_MODES[settings.download_mode])
        host.newbooks_download_mode_var.set(config.DOWNLOAD_MODES[settings.download_mode])
        host.ctx.covers.configure_limits(settings.cover_cache_mb, settings.cover_cache_days)
        if hasattr(host, '_schedule_douban_ratings'):
            host._schedule_douban_ratings()
        host.settings_save_hint.set('已保存并应用 %d 项设置；书库可修复移动后的文件路径' % len(changes))
        if on_saved:
            on_saved()
    def failed(exc):
        host._settings_saving = False
        host.settings_save_button.configure(state='normal')
        host.settings_save_hint.set('保存失败，输入已保留：%s' % exc)
    host.run_async(work, on_done=done, on_error=failed, name='保存设置', silent_error=True)
    return True
