# -*- coding: utf-8 -*-
"""统一的线性图标：运行时绘制，避免依赖 emoji 字体和外部图片路径。"""
from __future__ import annotations

import base64
import io
import tkinter as tk

try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = ImageDraw = None


def button_icon(master, name: str, color: str):
    root = master.winfo_toplevel()
    cache = getattr(root, "_zlib_icon_cache", None)
    if cache is None:
        cache = root._zlib_icon_cache = {}
    size = max(16, round(16 * float(root.tk.call("tk", "scaling")) / (96 / 72)))
    key = (name, color, size)
    if key in cache:
        return cache[key]
    if Image is None:
        return None
    factor = 4
    canvas = Image.new("RGBA", (size * factor, size * factor), (0, 0, 0, 0))
    draw = ImageDraw.Draw(canvas)
    scale = size * factor / 24
    width = round(1.8 * scale)

    def line(points):
        draw.line([(round(x * scale), round(y * scale)) for x, y in points], fill=color,
                  width=width, joint="curve")

    def box(coords, radius=0):
        bounds = tuple(round(v * scale) for v in coords)
        draw.rounded_rectangle(bounds, radius=round(radius * scale), outline=color, width=width)

    def ellipse(coords):
        draw.ellipse(tuple(round(v * scale) for v in coords), outline=color, width=width)

    if name == "search":
        ellipse((3, 3, 16, 16)); line([(15, 15), (21, 21)])
    elif name == "download":
        line([(12, 3), (12, 15)]); line([(7, 10), (12, 15), (17, 10)])
        line([(3, 15), (3, 21), (21, 21), (21, 15)])
    elif name == "folder":
        line([(3, 7), (3, 4), (9, 4), (12, 7), (20, 7), (20, 10)])
        line([(3, 7), (3, 20), (19, 20), (22, 10), (7, 10), (3, 20)])
    elif name == "save":
        line([(3, 3), (17, 3), (21, 7), (21, 21), (3, 21), (3, 3)])
        box((7, 3, 15, 9)); box((7, 14, 17, 21))
    elif name == "copy":
        box((8, 8, 21, 21), 2); line([(15, 5), (15, 3), (3, 3), (3, 15), (5, 15)])
    elif name == "cut":
        ellipse((3, 15, 9, 21)); ellipse((15, 15, 21, 21))
        line([(8, 16), (17, 3)]); line([(16, 16), (7, 3)])
    elif name == "trash":
        line([(3, 6), (21, 6)]); line([(8, 6), (8, 3), (16, 3), (16, 6)])
        line([(5, 6), (6, 21), (18, 21), (19, 6)]); line([(10, 10), (10, 17)]); line([(14, 10), (14, 17)])
    elif name == "refresh":
        line([(20, 9), (18, 5), (14, 3), (9, 3), (5, 6), (3, 10)])
        line([(20, 3), (20, 9), (14, 9)])
        line([(4, 15), (6, 19), (10, 21), (15, 21), (19, 18), (21, 14)])
        line([(4, 21), (4, 15), (10, 15)])
    elif name in ("plus", "minus", "close", "check"):
        if name == "plus":
            line([(12, 4), (12, 20)]); line([(4, 12), (20, 12)])
        elif name == "minus":
            line([(4, 12), (20, 12)])
        elif name == "close":
            line([(5, 5), (19, 19)]); line([(19, 5), (5, 19)])
        else:
            line([(4, 12), (9, 17), (20, 6)])
    elif name == "pause":
        box((5, 4, 9, 20), 1); box((15, 4, 19, 20), 1)
    elif name == "play":
        line([(6, 3), (21, 12), (6, 21), (6, 3)])
    elif name in ("left", "right", "up", "down"):
        if name == "left": line([(15, 4), (7, 12), (15, 20)])
        elif name == "right": line([(9, 4), (17, 12), (9, 20)])
        elif name == "up": line([(4, 15), (12, 7), (20, 15)])
        else: line([(4, 9), (12, 17), (20, 9)])
    elif name == "sort":
        line([(7, 3), (7, 21)]); line([(3, 7), (7, 3), (11, 7)])
        line([(17, 3), (17, 21)]); line([(13, 17), (17, 21), (21, 17)])
    elif name == "external":
        line([(11, 4), (4, 4), (4, 20), (20, 20), (20, 13)])
        line([(12, 3), (21, 3), (21, 12)]); line([(10, 14), (21, 3)])
    elif name == "book":
        line([(12, 5), (7, 3), (2, 3), (2, 18), (7, 18), (12, 21), (17, 18), (22, 18), (22, 3), (17, 3), (12, 5), (12, 21)])
    elif name == "home":
        line([(2, 11), (12, 3), (22, 11)]); line([(5, 9), (5, 21), (19, 21), (19, 9)])
        box((10, 14, 14, 21))
    elif name == "user":
        ellipse((8, 3, 16, 11)); line([(3, 21), (4, 16), (8, 14), (16, 14), (20, 16), (21, 21)])
    elif name == "edit":
        line([(4, 16), (16, 4), (20, 8), (8, 20), (3, 21), (4, 16)])
        line([(13, 7), (17, 11)])
    elif name == "history":
        ellipse((3, 3, 21, 21)); line([(12, 6), (12, 12), (17, 15)])
    elif name == "settings":
        for y, x in ((5, 8), (12, 16), (19, 10)):
            line([(2, y), (x-2, y)]); line([(x+2, y), (22, y)]); ellipse((x-2, y-2, x+2, y+2))
    elif name == "power":
        line([(12, 2), (12, 11)]); line([(7, 5), (3, 9), (3, 15), (7, 20), (17, 20), (21, 15), (21, 9), (17, 5)])
    elif name == "queue":
        for y in (5, 12, 19):
            box((2, y-1, 4, y+1)); line([(8, y), (22, y)])
    elif name == "globe":
        ellipse((2, 2, 22, 22)); ellipse((8, 2, 16, 22)); line([(3, 8), (21, 8)]); line([(3, 16), (21, 16)])
    elif name == "file":
        line([(5, 2), (14, 2), (20, 8), (20, 22), (5, 22), (5, 2)])
        line([(14, 2), (14, 8), (20, 8)]); line([(8, 13), (16, 13)]); line([(8, 17), (16, 17)])
    elif name == "moon":
        line([(20, 14), (17, 16), (13, 16), (9, 14), (7, 10), (7, 6), (9, 3), (5, 5), (3, 9), (3, 14),
              (5, 18), (9, 21), (14, 21), (18, 19), (20, 14)])
    elif name == "sun":
        ellipse((7, 7, 17, 17))
        for (x1, y1), (x2, y2) in (((12, 1), (12, 4)), ((12, 20), (12, 23)), ((1, 12), (4, 12)), ((20, 12), (23, 12)),
                                   ((4, 4), (6, 6)), ((18, 18), (20, 20)), ((4, 20), (6, 18)), ((18, 6), (20, 4))):
            line([(x1, y1), (x2, y2)])
    elif name == "language":
        line([(2, 5), (13, 5)]); line([(7, 2), (7, 5)]); line([(11, 5), (9, 12), (3, 16)])
        line([(4, 8), (11, 15)]); line([(13, 21), (17, 10), (22, 21)]); line([(15, 17), (20, 17)])
    elif name == "bell":
        # 通知中心：钟形 + 底部小舌
        line([(6, 10), (6, 16), (4, 19), (20, 19), (18, 16), (18, 10), (16, 6), (12, 4), (8, 6), (6, 10)])
        line([(12, 3), (12, 4)]); line([(10, 19), (10, 21), (14, 21), (14, 19)])
    elif name == "camera":
        # 书架照片识别：相机 + 镜头 + 取景框
        box((2, 6, 22, 20), 2); line([(7, 6), (9, 3), (15, 3), (17, 6)])
        ellipse((8, 9, 16, 17)); ellipse((11, 12, 13, 14))
    elif name == "sparkle":
        # AI 识别：四角星 + 两颗小星
        line([(12, 3), (14, 10), (21, 12), (14, 14), (12, 21), (10, 14), (3, 12), (10, 10), (12, 3)])
        line([(19, 3), (20, 5), (22, 6), (20, 7), (19, 9), (18, 7), (16, 6), (18, 5), (19, 3)])
    else:
        ellipse((3, 3, 21, 21)); line([(12, 7), (12, 13)]); line([(12, 17), (12, 18)])
    resampling = getattr(Image, "Resampling", Image)  # 兼容 requirements 中的 Pillow 9.0。
    canvas = canvas.resize((size, size), resampling.LANCZOS)
    buffer = io.BytesIO()
    canvas.save(buffer, format="PNG")
    photo = tk.PhotoImage(master=root, data=base64.b64encode(buffer.getvalue()).decode("ascii"), format="png")
    cache[key] = photo
    return photo
