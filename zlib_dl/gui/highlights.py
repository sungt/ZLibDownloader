# -*- coding: utf-8 -*-
"""“本次更新亮点”：升级后的第一次启动弹出一次，之后可从“关于”或命令面板再看。

亮点文案与更新记录分开维护：这里只放用户最该知道的 3–5 条，
完整内容仍在 docs/更新记录.txt。版本没有配置亮点时静默跳过。
"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from .. import config
from .widgets import action_button

RELEASE_HIGHLIGHTS = {
    "1.27.0": [
        "与网站 MD5 一致、但网站上的文件本身结构有损时照样保存（队列显示“有损已存”），不再反复重下浪费额度。",
        "登录失败显示中文原因（如“邮箱或密码错误”），不再只有“登录失败：1”。",
        "最近收录自动刷新偶尔失败时 45 秒后补刷一次，不必等满整个间隔。",
        "文件被移走时不再弹错误框，提示条里可“在下载目录里查找”同名文件。",
        "修复点列表右侧空白处报“Invalid column index”；评分列排序箭头不再被截掉；crash.log 记下启动时间与版本。",
    ],
    "1.26.0": [
        "下载更能自愈：遇到 Cloudflare 52x 或“未返回下载链接”时自动换账户 / 下载节点重新取链接，不再死等同一节点。",
        "网络抖动不再把账户标成“网络异常”，首页可用账户数不会无故减少；封面占位图、文件被占用等问题减少大量无效请求。",
        "最近收录自动刷新连续没有新书时逐步放慢（如 3→6→12→30 分钟），一有新书立即恢复。",
        "豆瓣限流时评分列显示“受限N分”，到点自动继续；搜索、收录、书库可按豆瓣评分排序并筛选“豆瓣≥7.5”等。",
        "队列状态列直接写出失败原因（额度用完、网站故障、无下载链…），等待额度时显示几点恢复。",
        "列表封面未到时显示按书名生成的彩色小封面；书目右键新增“外部工具”（Sigil、复制到工作目录、自定义脚本）。",
    ],
    "1.25.3": [
        "“代理测试结果”弹窗按内容和缩放自动调整大小，四层结果与说明完整显示。",
        "网络诊断遇到 JS 挑战页时显示“需挑战验证（客户端可自动处理）”，不再算作失败（1.25.2）。",
        "封面下载的代理连不上时自动改为直连（1.25.1）。",
    ],
    "1.25.2": [
        "网络诊断遇到 JS 挑战页时显示“需挑战验证（客户端可自动处理）”，不再算作失败。",
        "封面下载的代理连不上时自动改为直连（1.25.1）。",
    ],
    "1.25.1": [
        "修复列表封面缩略图不显示：封面下载的代理连不上时自动改为直连。",
    ],
    "1.25.0": [
        "关注作者 / 关键词：书目右键“关注作者”，每天按最新收录检查一次，出现新书就提醒，可自动加入待开始队列。",
        "按书名清单批量匹配：粘贴豆列、书单或表格里的书名，逐行挑出最佳版本（EPUB 优先），一致的自动勾选。",
        "最近收录工具栏压成两行、搜索操作条压成一行；图书详情改为大封面加两栏信息的新版式。",
        "删除队列任务或下载历史后可在提示条“撤销”；完成超过 7 天的任务自动移出队列，历史保留。",
    ],
    "1.24.0": [
        "首页重新排版：问候与快捷搜索、带图标的指标卡片、三步入门引导，最近下载 / 收录可一键查看全部。",
        "下载按钮合并为一个“开始下载 N 本”：单击即开始下载并留在本页，提示里可点“查看队列”；右键可加入待开始。",
        "下载队列工具栏压成两行，进度百分比并入进度条，书名列更宽；正在下载的任务高亮显示。",
        "所有列表按整行对齐高度，最后一行不再被滚动条遮住；横向滚动条只在需要时出现。",
    ],
    "1.23.0": [
        "豆瓣要求继续浏览时，可用本机 Chrome 自动完成支持的验证；通行后重试当前请求一次，无需 Node.js。",
        "通行 Cookie 仅在内存短期保存，浏览器使用独立资料目录并在结束后清理；搜索和豆瓣图床共用恢复通道。",
        "保留每本 4 秒的串行查询、评分缓存和失败退避；验证码、滑块、登录校验与普通限流继续停止重试。",
        "设置 → 数据可开关自动恢复，并查看最近查询状态及失败原因。",
    ],
    "1.22.0": [
        "本地书库可导入已有电子书：扫描、查重、修订预览后登记，文件留在原位，不增加下载次数或历史。",
        "整批搬迁文件夹后，可预览新旧根目录映射；核对内容指纹，弱匹配需明确确认，路径登记可撤销。",
        "标签按完整名称筛选，支持重命名、合并与移除；智能分类根据当前筛选动态更新。",
        "新增作品、版次、文件三层浏览与匹配依据，可手动关联、拆分和修订作品/版次信息，文件保持原样。",
    ],
    "1.21.0": [
        "统一“开始下载”主按钮；下载选项保留待开始、留在本页和打开队列，并记住跳转偏好。",
        "跨页清单自动保存与恢复，可存为命名书单；Enter 打开详情或本地预览，双击行为可独立设置。",
        "批量标签按追加、移除或替换操作，阅读状态默认不修改；事务保存并支持撤销最近一次编辑。",
        "修复出版社分组、封面墙单列、通知未读计数和常用搜索条件遗漏；工具栏按宽度换行。",
        "队列新增进行中、待处理、已结束和全部视图；首页保留四个核心指标，最近书目使用标签切换。",
    ],
    "1.20.0": [
        "新增“网络诊断”页：域名按 L1–L4 分层探测，首页 503 但搜索接口可用不再误判为坏域名。",
        "域名连续失败会自动熔断隔离，切换前先用匿名搜索验证新域名，验证通过才写入账户；失败保留原配置。",
        "证书过期等 TLS 问题按类型给出中文建议，绝不关闭证书校验；代理故障只记诊断，不再误伤域名健康。",
        "代理兼容手动 / 环境变量 / Windows 系统代理，不假定 v2rayN 固定端口；可检测候选并做四层代理测试。",
        "设置新增首选域名与“自动故障切换”开关；写入增加 schema 版本、备份与损坏回退。",
    ],
    "1.19.0": [
        "已下载文件右键“发送到 Kindle”（需本机安装 Amazon Send to Kindle）。",
        "搜索、最近收录、首页、队列、历史、书库、跨页清单与“已下载的文件”“今日完成”弹窗、图书详情都支持。",
        "按官方命令行调用，一次最多 25 个自动分批；不支持的格式会提示跳过，未安装应用时不显示菜单项。",
    ],
    "1.18.1": [
        "修复：深色切回浅色后，侧栏空白区被刷成白色。",
    ],
    "1.18.0": [
        "首次启动向导：三步选好下载目录、添加账户、试搜一本书。",
        "下载完成通知可点击：直接打开文件所在目录并选中它。",
        "升级后的第一次启动弹出“本次更新亮点”，可在“关于”页或 Ctrl+K 命令面板随时再看。",
        "下载历史、通知中心、首页“今日完成”等空状态都带一个主操作按钮，一步开始下一步。",
    ],
    "1.17.0": [
        "“显示列”菜单新增全选列 / 全不选列与调整列顺序（逐列上移 / 下移）。",
        "返回搜索、最近收录、队列、历史、书库时回到离开时的滚动位置。",
        "各列表右键统一提供打开详情、复制书名 / 作者 / 书目链接。",
        "搜索、收录、历史、书库共用分页条，并可自选每页条数。",
    ],
}


def highlights_for(version=None, *, table=None):
    """返回该版本的亮点列表；没有配置时返回空列表。"""
    table = RELEASE_HIGHLIGHTS if table is None else table
    return list((table or {}).get(str(version or "").strip(), ()))


def show_release_highlights(app, version: str = ""):
    """弹出亮点窗口并把版本记为“已看过”；没有亮点时不做任何事。"""
    version = str(version or config.APP_VERSION)
    items = highlights_for(version)
    if not items:
        return None
    try:
        app.ctx.update_settings(seen_version=version)
    except Exception:  # noqa: BLE001 - 记忆失败最多下次再弹一次
        pass
    window = tk.Toplevel(app.root)
    window.title("本次更新亮点")
    window.transient(app.root)
    window.resizable(False, False)
    body = ttk.Frame(window, padding=18)
    body.pack(fill="both", expand=True)
    ttk.Label(body, text="%s v%s 更新亮点" % (config.APP_NAME, version), style="Heading.TLabel").pack(anchor="w")
    ttk.Label(body, text="本次启动只提示一次；完整改动见“更新记录”。", style="Muted.TLabel").pack(anchor="w", pady=(4, 10))
    for item in items:
        # 圆点与文字分两列：放在同一个标签里时，Tk 会在“•”后的空格处断行，圆点单独留在上一行
        row = ttk.Frame(body)
        row.pack(anchor="w", fill="x", pady=3)
        ttk.Label(row, text="•").pack(side="left", anchor="n", padx=(0, 8))
        ttk.Label(row, text=item, wraplength=520, justify="left").pack(side="left", anchor="w")
    buttons = ttk.Frame(body)
    buttons.pack(fill="x", pady=(14, 0))
    action_button(buttons, text="查看完整更新记录", icon="book",
                  command=lambda: app.open_help("更新记录.txt")).pack(side="left")
    action_button(buttons, text="知道了", icon="check", role="accent",
                  command=window.destroy).pack(side="right")
    window.bind("<Escape>", lambda event: window.destroy())
    try:
        window.update_idletasks()
        x = app.root.winfo_rootx() + max(0, (app.root.winfo_width() - window.winfo_reqwidth()) // 2)
        y = app.root.winfo_rooty() + max(0, (app.root.winfo_height() - window.winfo_reqheight()) // 3)
        window.geometry("+%d+%d" % (x, y))
    except tk.TclError:
        pass
    app._highlights_window = window
    return window
