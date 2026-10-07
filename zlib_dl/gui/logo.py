# -*- coding: utf-8 -*-
"""ZLibrary 图标与侧栏标记：赭石圆角方块 + 米白粗体“Z”。

纯 Pillow 绘制（不依赖 Tk），程序图标文件与侧栏标记共用这一份造型。
每个尺寸单独绘制：小尺寸加粗笔画、去掉阴影，任务栏 16–32 像素也清晰。
"""
from __future__ import annotations

from PIL import Image, ImageDraw, ImageFilter

OCHRE_TOP = (196, 112, 54)      # 渐变上沿
OCHRE_BOTTOM = (164, 86, 36)    # 渐变下沿
LETTER = (251, 245, 233)        # 米白
SHADOW = (92, 44, 14)

ICO_SIZES = (16, 20, 24, 28, 30, 32, 36, 40, 48, 56, 64, 72, 96, 128, 256)   # 覆盖 100%–200% 缩放下系统用到的尺寸


def _z_polygon(size: float, *, left: float, right: float, top: float, bottom: float, stroke: float):
    """几何“Z”：上横、斜笔、下横；斜笔与横笔的视觉粗细一致。"""
    L, R, T, B = (left * size, right * size, top * size, bottom * size)
    s = stroke * size
    # 斜笔水平宽度：让垂直于斜笔的粗细约等于横笔粗细
    import math
    height = (B - s) - (T + s)
    width = R - L
    angle = math.atan2(height, width)
    run = s / max(0.2, math.sin(angle))
    return [(L, T), (R, T), (R, T + s), (L + run, B - s), (R, B - s), (R, B), (L, B), (L, B - s),
            (R - run, T + s), (L, T + s)]


def render(size: int, *, padding: float = None) -> Image.Image:
    """返回 size×size 的 RGBA 图标。"""
    small = size <= 32
    factor = 8 if size <= 64 else 4
    big = size * factor
    if padding is None:
        padding = 0.0 if size <= 20 else (0.03 if small else 0.045)
    image = Image.new("RGBA", (big, big), (0, 0, 0, 0))

    inset = round(padding * big)
    box = (inset, inset, big - inset - 1, big - inset - 1)
    radius = round((big - 2 * inset) * (0.20 if small else 0.235))

    # 背景：上浅下深的竖向渐变，裁成圆角方块
    gradient = Image.new("RGBA", (big, big))
    draw = ImageDraw.Draw(gradient)
    for y in range(big):
        t = y / max(1, big - 1)
        color = tuple(round(a + (b - a) * t) for a, b in zip(OCHRE_TOP, OCHRE_BOTTOM)) + (255,)
        draw.line([(0, y), (big, y)], fill=color)
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle(box, radius=radius, fill=255)
    image.paste(gradient, (0, 0), mask)

    if not small:
        # 顶部一道很淡的高光，增加一点立体感
        glow = Image.new("L", (big, big), 0)
        ImageDraw.Draw(glow).rounded_rectangle((box[0], box[1], box[2], box[1] + (box[3] - box[1]) * 0.5),
                                               radius=radius, fill=18)
        glow = glow.filter(ImageFilter.GaussianBlur(big * 0.09))
        highlight = Image.new("RGBA", (big, big), (255, 255, 255, 0))
        highlight.putalpha(Image.composite(glow, Image.new("L", (big, big), 0), mask))
        image = Image.alpha_composite(image, highlight)

    # 字母：小尺寸更大更粗，避免缩小后发糊
    if small:
        geometry = dict(left=0.24, right=0.76, top=0.23, bottom=0.77, stroke=0.135)
    else:
        geometry = dict(left=0.285, right=0.715, top=0.26, bottom=0.74, stroke=0.11)
    inner = big - 2 * inset
    if size <= 24:
        # 小尺寸把横笔与边界对齐到整像素：上下横笔边缘锐利，只有斜笔做抗锯齿
        snapped = {}
        for key in ("left", "right", "top", "bottom"):
            snapped[key] = round(geometry[key] * size) / size
        snapped["stroke"] = max(2, round(geometry["stroke"] * size)) / size
        geometry = snapped
        points = _z_polygon(big, **geometry)
    else:
        points = [(inset + x * inner / big, inset + y * inner / big) for x, y in _z_polygon(big, **geometry)]

    if not small:
        shadow = Image.new("L", (big, big), 0)
        offset = big * 0.018
        ImageDraw.Draw(shadow).polygon([(x, y + offset) for x, y in points], fill=110)
        shadow = shadow.filter(ImageFilter.GaussianBlur(big * 0.02))
        shadow = Image.composite(shadow, Image.new("L", (big, big), 0), mask)
        layer = Image.new("RGBA", (big, big), SHADOW + (0,))
        layer.putalpha(shadow)
        image = Image.alpha_composite(image, layer)

    ImageDraw.Draw(image).polygon(points, fill=LETTER + (255,))
    return image.resize((size, size), Image.Resampling.LANCZOS)


def write_icon_files(ico_path: str, png_path: str, png_size: int = 512) -> None:
    """生成多尺寸 .ico（每个尺寸单独绘制）与高清 .png。"""
    images = [render(size) for size in ICO_SIZES]
    images[-1].save(ico_path, format="ICO", sizes=[(s, s) for s in ICO_SIZES], append_images=images[:-1])
    render(png_size).save(png_path, format="PNG", optimize=True)


if __name__ == "__main__":
    import sys
    write_icon_files(sys.argv[1], sys.argv[2])
