# -*- coding: utf-8 -*-
"""列表里的小图：按书名生成的彩色小封面、灰色封面占位、窄列排序标题（从 widgets.py 拆出）。"""

from __future__ import annotations

import os
import tkinter as tk

from .theme import PALETTE as P


# 生成封面的底色：与界面的东方配色同一系（黛青、赭石、绛红、松绿…），深浅主题下都清楚
TITLE_COVER_COLORS = ("#3E6B6A", "#9A6A3A", "#8E4B45", "#4F6A8F", "#6E5A87", "#5E7A4A", "#7A6248", "#45707F")
_COVER_SKIP = set(" \t\u3000《》〈〉「」『』【】[]()（）<>\"'“”‘’·•-—_:：,，.。!！?？#*~")
_COVER_FONT = {}


# 窄列排序时用短标题，保证 ↑/↓ 不被截掉（“豆瓣评分”列只有 72 像素）
SHORT_SORT_TITLES = {"douban_rating": "评分"}


def sort_heading(key: str, title: str, descending: bool) -> str:
    return "%s %s" % (SHORT_SORT_TITLES.get(key, title), "↓" if descending else "↑")


def cover_initial(title: str) -> str:
    """生成封面上显示的字：书名第一个有意义的字符（跳过书名号、括号、标点），拉丁字母大写。"""
    for char in str(title or ""):
        if char in _COVER_SKIP or char.isspace():
            continue
        return char.upper()
    return ""


def cover_color(initial: str) -> str:
    import zlib
    return TITLE_COVER_COLORS[zlib.crc32(initial.encode("utf-8")) % len(TITLE_COVER_COLORS)] if initial else TITLE_COVER_COLORS[0]


def _cover_font(size: int):
    """找一个能显示中文的字体（Windows 雅黑/黑体，Linux Noto CJK）；找不到返回 None。"""
    if size in _COVER_FONT:
        return _COVER_FONT[size]
    font = None
    try:
        from PIL import ImageFont
        windir = os.environ.get("WINDIR", r"C:\Windows")
        candidates = [os.path.join(windir, "Fonts", name) for name in ("msyhbd.ttc", "msyh.ttc", "simhei.ttf", "simsun.ttc")]
        candidates += ["/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
                       "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", "/System/Library/Fonts/PingFang.ttc"]
        for path in candidates:
            if os.path.exists(path):
                try:
                    font = ImageFont.truetype(path, size)
                    break
                except OSError:
                    continue
    except ImportError:
        font = None
    _COVER_FONT[size] = font
    return font


TITLE_COVER_LIMIT = 400   # 书名小封面最多缓存这么多张；超出时释放已不在任何列表里显示的旧图


def _remember_title_cover(root, cache, key) -> None:
    """记录最近使用顺序；超过上限时从最久未用的开始释放，正在列表里显示的图片不动。

    中文书名首字有几千种：程序常驻托盘几天、浏览几千本书后，旧版缓存会涨到上千张 Tk 图片且永不释放
    （实测浏览 3000 本书后 Tk 图片从 115 张涨到 1579 张）。
    """
    import collections
    order = root.__dict__.setdefault("_zlib_title_cover_order", collections.OrderedDict())
    order[key] = True
    order.move_to_end(key)
    if len(order) <= TITLE_COVER_LIMIT:
        return
    for old in list(order):
        if len(order) <= TITLE_COVER_LIMIT:
            break
        if old == key:
            continue
        image = cache.get(old)
        try:
            busy = image is not None and root.tk.getboolean(root.tk.call("image", "inuse", image))
        except tk.TclError:
            busy = False
        if busy:
            continue
        order.pop(old, None)
        cache.pop(old, None)


def title_cover(master, title: str):
    """按书名生成的小封面：彩色底 + 深色书脊 + 首字。同一首字同一颜色，图片按首字缓存复用。"""
    initial = cover_initial(title)
    if not initial:
        return None
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    width, height = max(16, round(18 * unit)), max(20, round(24 * unit))
    key = ("title_cover", initial, width, height)
    cache = getattr(root, "_zlib_icon_cache", None)
    if cache is None:
        cache = root._zlib_icon_cache = {}
    if key in cache:
        _remember_title_cover(root, cache, key)
        return cache[key]
    color = cover_color(initial)
    rgb = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
    factor = 4
    W, H = width * factor, height * factor
    canvas = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, W - 1, H - 1), radius=2 * factor, fill=rgb + (255,))
    spine = round(W * 0.16)
    draw.rectangle((0, 2 * factor, spine, H - 2 * factor), fill=tuple(int(c * 0.72) for c in rgb) + (255,))
    font = _cover_font(round(H * 0.5))
    ink = (250, 246, 238, 255)
    if font is not None:
        try:
            box = draw.textbbox((0, 0), initial, font=font)
            x = spine + (W - spine - (box[2] - box[0])) / 2 - box[0]
            y = (H - (box[3] - box[1])) / 2 - box[1]
            draw.text((x, y), initial, font=font, fill=ink)
        except Exception:  # noqa: BLE001 - 字体缺字时只画色块
            font = None
    if font is None:
        for ratio in (0.38, 0.52):
            y = round(H * ratio)
            draw.line([(spine + 3 * factor, y), (W - 3 * factor, y)], fill=ink, width=factor)
    import base64
    import io
    resampling = getattr(Image, "Resampling", Image)
    image = canvas.resize((width, height), resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    photo = tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")
    cache[key] = photo
    _remember_title_cover(root, cache, key)
    return photo


def cover_placeholder(master):
    """没有封面时的占位缩略图：浅色书本外框 + 书脊，随主题换色；没有 Pillow 时返回 None。"""
    try:
        from PIL import Image, ImageDraw
    except ImportError:
        return None
    root = master.winfo_toplevel()
    unit = float(root.tk.call("tk", "scaling")) / (96 / 72)
    width, height = max(16, round(18 * unit)), max(20, round(24 * unit))
    key = ("cover_placeholder", P["cover_bg"], P["border_strong"], width, height)
    cache = getattr(root, "_zlib_icon_cache", None)
    if cache is None:
        cache = root._zlib_icon_cache = {}
    if key in cache:
        return cache[key]

    def rgba(value):
        value = value.lstrip("#")
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4)) + (255,)
    factor = 4
    canvas = Image.new("RGBA", (width * factor, height * factor), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    line = max(1, round(1.2 * unit)) * factor
    draw.rounded_rectangle((0, 0, width * factor - 1, height * factor - 1), radius=2 * factor,
                           fill=rgba(P["cover_bg"]), outline=rgba(P["border_strong"]), width=line)
    spine = round(width * factor * 0.28)
    draw.line([(spine, line), (spine, height * factor - line)], fill=rgba(P["border_strong"]), width=line)
    for ratio in (0.38, 0.52):
        y = round(height * factor * ratio)
        draw.line([(spine + 2 * factor, y), (width * factor - 3 * factor, y)], fill=rgba(P["border_strong"]), width=line)
    import base64
    import io
    resampling = getattr(Image, "Resampling", Image)
    image = canvas.resize((width, height), resampling.LANCZOS)
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    photo = tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")
    cache[key] = photo
    return photo
