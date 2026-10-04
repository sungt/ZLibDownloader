# -*- coding: utf-8 -*-
"""全局常量：站点地址、UA、网络重试参数、内置书单入口、程序根目录。"""

from __future__ import annotations

import os


ROOT = "https://weread.qq.com"
# 拆包后 HERE 仍指“程序根目录”（入口脚本所在目录；PyInstaller 下为 _MEIPASS），
# 与单文件时代一致：note_icon.png 等资源、默认 Cookie/输出目录都相对它定位。
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_COOKIE = os.path.join(os.path.dirname(HERE), "weread.qq.com_cookies.txt")
DEFAULT_OUT_ROOT = os.path.join(os.path.dirname(HERE), "downloads")

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/135.0.0.0 Safari/537.36 Edg/135.0.0.0"
)

MAX_IMAGE_BYTES = 64 * 1024 * 1024        # 单张远程图片上限 64 MiB
MAX_TAR_ENTRY_BYTES = 512 * 1024 * 1024   # 资源包单项上限 512 MiB
APP_VERSION = "4.17.1"

# v3.6：统一网络重试策略。请求级重试只处理瞬时网络/限流/服务端故障；
# 章节“正文不完整”仍由章节层自己的完整性重试负责，避免把两类问题混在一起。
NETWORK_MAX_ATTEMPTS = 4
NETWORK_BACKOFF_BASE = 1.25
RETRYABLE_HTTP_CODES = {408, 425, 429, 499, 500, 502, 503, 504, 520, 521, 522, 523, 524}

# v4.7：内置书单快捷入口。均使用程序当前可解析且已验证存在的真实页面。
WEREAD_BUILTIN_SHORTCUTS = [
    {"name": "飙升榜", "url": "https://weread.qq.com/web/category/rising"},
    {"name": "热搜榜", "url": "https://weread.qq.com/web/category/hot_search"},
    {"name": "新书榜", "url": "https://weread.qq.com/web/category/newbook"},
    {"name": "小说榜", "url": "https://weread.qq.com/web/category/general_novel_rising"},
    {"name": "总榜", "url": "https://weread.qq.com/web/category/all"},
    {"name": "神作榜", "url": "https://weread.qq.com/web/category/newrating_publish"},
    {"name": "历史", "url": "https://weread.qq.com/web/category/200000"},
    {"name": "文学", "url": "https://weread.qq.com/web/category/300000"},
    {"name": "计算机", "url": "https://weread.qq.com/web/category/700000"},
    {"name": "心理", "url": "https://weread.qq.com/web/category/800000"},
    {"name": "社会文化", "url": "https://weread.qq.com/web/category/900000"},
]

DOUBAN_BUILTIN_SHORTCUTS = [
    {"name": "豆瓣图书 Top250", "url": "https://m.douban.com/subject_collection/book_top250"},
    {"name": "豆瓣每月热门图书", "url": "https://m.douban.com/subject_collection/book_hot_monthly"},
    {"name": "文学纪念碑丛书", "url": "https://book.douban.com/series/6284"},
    {"name": "豆瓣五星图书·短篇小说", "url": "https://www.douban.com/doulist/251683/"},
]
