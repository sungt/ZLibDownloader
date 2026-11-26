# -*- coding: utf-8 -*-
"""页面注册表：导航文字、图标、分组和构建方法集中在一处。

新增页面只需在 PAGES 里加一行，并在对应 Mixin 中实现 builder 方法（以及可选的 _on_show_<key>）。
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class PageSpec:
    key: str
    label: str
    icon: str
    builder: str          # 主窗口上的构建方法名，签名 builder(parent_frame)
    section: str = ""     # 非空时，在该页导航按钮前显示分组标题
    folded: bool = False  # 低频页面：收进侧栏“更多”里，展开后才显示


PAGES = (
    PageSpec("home", "首页", "home", "_build_home_page", section="浏览"),
    PageSpec("search", "搜索", "search", "_build_search_page"),
    PageSpec("newbooks", "最近收录", "book", "_build_newbooks_page"),
    PageSpec("queue", "下载队列", "queue", "_build_queue_page", section="下载"),
    PageSpec("history", "下载历史", "history", "_build_history_page"),
    PageSpec("library", "本地书库", "book", "_build_library_page"),
    PageSpec("notices", "通知中心", "bell", "_build_notices_page"),
    PageSpec("accounts", "账户管理", "user", "_build_accounts_page", section="管理"),
    PageSpec("settings", "设置", "settings", "_build_settings_page"),
    # Ctrl+1…9 对应前 9 个页面：新页面加在设置之后，不打乱已有快捷键
    PageSpec("vision", "图片找书", "camera", "_build_vision_page", section="工具"),
    PageSpec("booklist", "书单找书", "book", "_build_booklist_page"),
    PageSpec("stats", "下载统计", "history", "_build_stats_page", folded=True),
    PageSpec("network", "网络诊断", "globe", "_build_network_page", folded=True),
    PageSpec("logs", "日志", "file", "_build_logs_page", folded=True),
    PageSpec("about", "帮助与关于", "book", "_build_about_page", folded=True),
)

# 兼容旧代码：[(key, label), ...]
NAV_ITEMS = [(page.key, page.label) for page in PAGES]
