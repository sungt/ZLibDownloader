# -*- coding: utf-8 -*-
"""照片预览：多张缩略图同时显示；点击放大、勾选是否参与识别、删除单张、聚焦某张。

关键：缩略图解码结果缓存为 PIL 图，``redraw()`` 只做「排版 + 贴图」，
窗口尺寸变化时直接复用缓存重画，不再清空画布却漏贴照片（旧版 resize 后空白的根因）。
所有解码在后台线程；Tk 控件与 PhotoImage 只在主线程创建。
"""
from __future__ import annotations

import io
import math
import os
import re
import time
import tkinter as tk
from tkinter import messagebox, ttk

try:
    from PIL import Image, ImageOps, ImageTk
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

from .theme import PALETTE as P, FONT, on_theme_change

MIN_ZOOM = 0.2
MAX_ZOOM = 8.0
ZOOM_STEP = 1.25
MAX_TILES = 8                 # 与 vision.MAX_IMAGES 对齐
THUMB_SOURCE_SIDE = 480       # 缓存的缩略图边长，足够容纳预览栏最大尺寸
MIN_THUMB = 72                # 滚轮调整缩略图大小的范围
MAX_THUMB = 320
THUMB_STEP = 1.15


class VisionPhotoPreview:
    """管理预览画布的缩略图排列、交互与点击放大窗口。"""

    def __init__(self, app, canvas, path_provider):
        self.app, self.canvas = app, canvas
        self.path_provider = path_provider
        self.window = self.photo = None
        self.scale = 1.0
        self.path = ""
        self.source = None
        self.decode_id = 0
        self._thumb_decode_id = 0
        self._base_scale = 1.0
        self._rendered_key = None        # 已渲染的显示倍率，相同倍率不重复生成位图
        self._image_item = None
        self._pan_origin = None
        self._outside_func_id = None     # 主窗口「点击别处关闭」绑定，关闭时解绑
        self._bound = False
        self._tiles = []            # [(index, path, bbox)]
        self._hits = []             # [(bbox, kind, path)]，kind: check / delete / body
        self._thumbs = []           # 持有 PhotoImage 引用，防止 Tk 回收
        self._sources = {}          # (path, rotate) -> PIL.Image
        self._photo_cache = {}      # (path, rotate, size) -> PhotoImage
        self._rotate = 0
        self._redraw_job = None
        self._thumb_size = None       # None = 按预览栏宽度自动；滚轮后为用户指定像素
        self._thumb_zoom_job = None
        self._maximized = False
        self._geometry_state = ""
        self._crop_start = None
        self._crop_box = None
        self.bind()
        on_theme_change(self._on_theme)

    def image_paths(self):
        value = self.path_provider() if self.path_provider else ()
        if isinstance(value, str):
            return [value] if value else []
        return list(value or ())

    def bind(self):
        if self._bound:
            return
        self._bound = True
        self.canvas.bind("<Button-1>", self.click_at, add="+")
        self.canvas.bind("<Configure>", self._schedule_redraw, add="+")
        self.canvas.bind("<Destroy>", self.close, add="+")
        self.canvas.bind("<Unmap>", self.hide, add="+")
        # 滚轮（含 Ctrl+滚轮）调整缩略图大小，不滚动预览画布；画布放不下时仍可拖滚动条。
        self.canvas.bind("<MouseWheel>", self.thumb_zoom, add="+")
        self.canvas.bind("<Button-4>", lambda event: self.thumb_zoom(event, 1), add="+")
        self.canvas.bind("<Button-5>", lambda event: self.thumb_zoom(event, -1), add="+")

    # —— 缩略图解码（后台）与缓存 ——

    def _save_geometry(self):
        """关闭 / 移动 / 缩放后记住大图窗口位置（尽量不写盘失败影响退出）。"""
        win = getattr(self, "window", None)
        if win is None or not win.winfo_exists() or self._maximized:
            return
        try:
            current = str(win.geometry())
            match = re.fullmatch(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", current)
            if match and int(match.group(1)) >= 400 and int(match.group(2)) >= 300:
                self._geometry_state = current
        except (tk.TclError, ValueError):
            pass
        value = str(getattr(self, "_geometry_state", "") or "")
        if not re.fullmatch(r"\d{2,5}x\d{2,5}[+-]-?\d{1,5}[+-]-?\d{1,5}", value):
            return
        if value == getattr(self.app.ctx.settings, "vision_photo_geometry", ""):
            return
        self.app.ctx.settings.vision_photo_geometry = value
        try:
            self.app.ctx.config_manager.save(self.app.ctx.settings)
        except (OSError, ValueError):
            pass

    def _restore_geometry(self, window):
        """恢复上次尺寸与位置；屏幕变小或位置已不可见时只恢复尺寸。"""
        saved = str(getattr(self.app.ctx.settings, "vision_photo_geometry", "") or "")
        match = re.fullmatch(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", saved)
        if not match:
            return False
        width, height = int(match.group(1)), int(match.group(2))
        x, y = int(match.group(3)), int(match.group(4))
        screen_w, screen_h = window.winfo_screenwidth(), window.winfo_screenheight()
        width, height = min(max(width, 400), screen_w), min(max(height, 300), screen_h)
        if -width + 120 <= x <= screen_w - 120 and 0 <= y <= screen_h - 60:
            window.geometry("%dx%d%+d%+d" % (width, height, x, y))
        else:
            window.geometry("%dx%d" % (width, height))
        return True

    def fit_window(self):
        """「适应窗口」：按当前画布尺寸重新计算基础倍率并居中显示全图。"""
        if self.source is None or self.window is None or not self.window.winfo_exists():
            return "break"
        canvas = getattr(self, "image_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return "break"
        self.scale = 1.0
        self._base_scale = 0.0
        self._rendered_key = None
        self._render(force=True)
        box = canvas.bbox("photo")
        if box:
            self._place_center((canvas.winfo_width() / 2, canvas.winfo_height() / 2))
        self.app.toast("已按窗口大小适配图片", "info")
        return "break"

    def deskew(self):
        """小幅纠偏：在 ±8° 内最大化「逐行墨迹投影」方差，选正后覆盖保存。"""
        if self.source is None or not self.path:
            return "break"
        if not HAVE_PIL:
            self.app.toast("Pillow 不可用，无法纠偏", "warning")
            return "break"
        def score(image):
            # 缩到 320px 宽再统计：原图尺寸不影响角度排序，速度却快很多。
            gray = image.convert("L")
            width = min(320, gray.width)
            height = max(1, round(gray.height * width / max(1, gray.width)))
            resampling = getattr(Image, "Resampling", Image)
            small = gray.resize((width, height), getattr(resampling, "BILINEAR", 1))
            pixels = list(small.getdata())
            rows = [sum(1 for x in range(width) if pixels[y * width + x] < 150)
                    for y in range(height)]
            mean = sum(rows) / max(1, len(rows))
            return sum((value - mean) ** 2 for value in rows) / max(1, len(rows))
        best = (0, score(self.source))
        for angle in (-8, -6, -4, -2, -1, 1, 2, 4, 6, 8):
            rotated = self.source.rotate(angle, expand=False, fillcolor=(255, 255, 255))
            value = score(rotated)
            if value > best[1] * 1.02:
                best = (angle, value)
        angle = best[0]
        if not angle:
            self.app.toast("图片已经是正的，无需纠偏", "info")
            return "break"
        self.source = self.source.rotate(angle, expand=False, fillcolor=(255, 255, 255))
        self._save_current_image("已纠偏 %.0f°" % angle)
        return "break"

    def _save_current_image(self, message):
        """把当前大图内存覆盖回原图片文件，并刷新缩略图缓存。"""
        if self.source is None or not self.path:
            return False
        try:
            fmt = "JPEG" if self.path.lower().endswith((".jpg", ".jpeg")) else "PNG"
            self.source.save(self.path, format=fmt, quality=92)
            for key in list(self._sources):
                if key[0] == self.path:
                    self._sources.pop(key, None)
            for key in list(self._photo_cache):
                if key[0] == self.path:
                    self._photo_cache.pop(key, None)
            self.set_images(self.image_paths(), rotate=self._rotate, force=True)
            self._rendered_key = None
            self._base_scale = 0.0
            self._render(force=True)
            self.app.toast(message + "，已保存", "success")
            return True
        except (OSError, ValueError, tk.TclError) as exc:
            self.app.toast("保存图片失败：%s" % exc, "warning")
            return False

    def _crop_start_at(self, event):
        if self.source is None or not getattr(self, "_cropping", False):
            return
        self._crop_start = (event.x, event.y)
        canvas = getattr(self, "image_canvas", None)
        if canvas is not None:
            canvas.delete("crop")

    def _crop_move_at(self, event):
        if self.source is None or not getattr(self, "_cropping", False) or not self._crop_start:
            return
        canvas = getattr(self, "image_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            return
        x1, y1 = self._crop_start
        canvas.delete("crop")
        canvas.create_rectangle(x1, y1, event.x, event.y,
                                outline=P["danger"], width=2, tags="crop")

    def _crop_finish_at(self, event):
        if self.source is None or not getattr(self, "_cropping", False) or not self._crop_start:
            return
        self._cropping = False
        canvas = getattr(self, "image_canvas", None)
        if canvas is None or not canvas.winfo_exists():
            self._crop_start = None
            return
        x1, y1 = self._crop_start
        self._crop_start = None
        self._crop_box = (min(x1, event.x), min(y1, event.y),
                          max(x1, event.x), max(y1, event.y))
        canvas.delete("crop")
        if self._crop_box[2] - self._crop_box[0] < 8 or self._crop_box[3] - self._crop_box[1] < 8:
            self.app.toast("裁剪区域太小，已取消", "info")
            return
        box = canvas.bbox("photo")
        if not box:
            return
        # 把画布坐标换算成原图像素：photo 的显示尺寸 = source.size * target。
        target = (box[2] - box[0]) / max(1, self.source.width)
        left = max(0, int((self._crop_box[0] - box[0]) / target))
        top = max(0, int((self._crop_box[1] - box[1]) / target))
        right = min(self.source.width, int((self._crop_box[2] - box[0]) / target))
        bottom = min(self.source.height, int((self._crop_box[3] - box[1]) / target))
        if right - left < 8 or bottom - top < 8:
            self.app.toast("裁剪区域在图片外，已取消", "warning")
            return
        if not messagebox.askyesno("裁剪图片", "用所选区域替换原图并保存？", parent=self.window):
            return
        self.source = self.source.crop((left, top, right, bottom))
        self._save_current_image("已裁剪")
        return "break"

    def start_crop(self):
        if self.source is None or self.window is None or not self.window.winfo_exists():
            return "break"
        self._cropping = True
        self.app.toast("在大图上按住左键拖出裁剪区域，松开后确认保存", "info")
        return "break"

    def set_images(self, paths, rotate=0, *, force=False):
        """图片列表 / 旋转角变化时解码缺失的图，随后重画；已有缓存直接复用。"""
        paths = list(paths or [])[:MAX_TILES]
        rotate = int(rotate or 0) % 360
        stale = (self._rotate != rotate)
        self._rotate = rotate
        if stale:
            self._photo_cache.clear()
        wanted = {(path, rotate) for path in paths}
        for key in list(self._sources):
            if key[1] != rotate or key[0] not in paths:
                self._sources.pop(key, None)
        missing = [key for key in wanted if key not in self._sources]
        if not missing:
            self.redraw(force=force or stale)
            return
        self._thumb_decode_id += 1
        request = self._thumb_decode_id

        def work():
            from PIL import Image, ImageOps
            result = {}
            for path, angle in missing:
                try:
                    with Image.open(path) as raw:
                        image = ImageOps.exif_transpose(raw).convert("RGB")
                    if angle:
                        image = image.rotate(-angle, expand=True)
                    image.thumbnail((THUMB_SOURCE_SIDE, THUMB_SOURCE_SIDE),
                                    getattr(Image, "Resampling", Image).LANCZOS)
                    result[(path, angle)] = image.copy()
                except Exception:  # noqa: BLE001 - 单张坏图不影响其它缩略图
                    continue
            return result

        def done(result):
            if request != self._thumb_decode_id or not self.canvas.winfo_exists():
                return
            self._sources.update(result)
            self.redraw(force=True)

        def failed(exc):
            if request == self._thumb_decode_id:
                self.redraw(force=True)

        self.app.run_async(work, on_done=done, on_error=failed,
                           name="照片预览", silent_error=True)
        # 先把已有的缓存立刻画出来，避免等待后台时空白。
        self.redraw(force=force)

    def _schedule_redraw(self, event=None):
        """拖动窗口时 Configure 会连续触发，合并成一次重画。"""
        if self._redraw_job is not None:
            try:
                self.canvas.after_cancel(self._redraw_job)
            except (tk.TclError, ValueError):
                pass
        self._redraw_job = self.canvas.after(25, self._redraw_now)

    def _redraw_now(self):
        self._redraw_job = None
        self.redraw()

    def refresh(self, event=None, *, force: bool = False):
        """兼容旧调用：等价于重画（resize 后仍会重新贴出所有缩略图）。"""
        self.redraw(force=force)

    def _on_theme(self):
        try:
            self.redraw(force=True)
            if self.window is not None and self.window.winfo_exists():
                self.image_canvas.configure(background=P["bg"])
        except (tk.TclError, AttributeError):
            pass

    # —— 状态查询（交给 VisionMixin，预览层不持有业务状态）——

    def _info(self, path):
        getter = getattr(self.app, "_vision_preview_info", None)
        if getter is None:
            return {"selected": True, "recognized": False, "focused": False,
                    "color": P["accent"], "tint": P["surface_alt"], "count": 0}
        return getter(path)

    def redraw(self, *, force: bool = False):
        """按当前画布宽度排版所有缩略图，并从缓存贴图；纯主线程、可反复调用。"""
        if not self.canvas.winfo_exists():
            return
        paths = self.image_paths()
        width = max(120, self.canvas.winfo_width())
        gap = 8
        if self._thumb_size is None:
            cols = max(1, min(3, int(width // 130) or 1))
            size = max(MIN_THUMB, min(MAX_THUMB, int((width - gap * (cols + 1)) / cols)))
        else:
            size = max(MIN_THUMB, min(MAX_THUMB, self._thumb_size))
            cols = max(1, int((width - gap) // (size + gap)) or 1)
        self.canvas.delete("all")
        self._tiles = []
        self._hits = []
        self._thumbs = []
        if not paths or not HAVE_PIL:
            self.canvas.create_text(width // 2, 28, text="尚未选择图片", fill=P["faint"])
            self.canvas.configure(scrollregion=(0, 0, width, 60))
            self._sync_photo_state()
            return

        label_h = 20
        cell = size + label_h + gap
        for index, path in enumerate(paths[:MAX_TILES]):
            info = self._info(path)
            x = gap + (index % cols) * (size + gap)
            y = gap + (index // cols) * cell
            x2, y2 = x + size, y + size
            focused = bool(info.get("focused"))
            outline = info.get("color") or P["accent"]
            border_w = 3 if focused else 1
            self.canvas.create_rectangle(x, y, x2, y2, fill=P["surface"],
                                         outline=outline, width=border_w, tags="thumb")
            image = self._sources.get((path, self._rotate))
            if image is not None:
                self._paste_thumb(image, path, x, y, size)
            else:
                self.canvas.create_text((x + x2) // 2, (y + y2) // 2,
                                        text="图片 %d" % (index + 1),
                                        fill=P["faint"], tags="thumb")

            # 左上角：是否参与识别的复选框；右上角：删除本张图片。
            cb = (x + 3, y + 3, x + 19, y + 19)
            self._draw_check(cb, bool(info.get("selected", True)))
            self._hits.append((cb, "check", path))
            rm = (x2 - 19, y + 3, x2 - 3, y + 19)
            self._draw_delete(rm)
            self._hits.append((rm, "delete", path))
            self._hits.append(((x, y, x2, y2), "body", path))

            caption = "%d/%d" % (index + 1, len(paths))
            if info.get("recognized"):
                caption += " ✓%d本" % int(info.get("count") or 0)
            else:
                caption += " 待识别"
            if focused:
                caption += " · 已选"
            self.canvas.create_text((x + x2) // 2, y2 + label_h // 2, text=caption,
                                    fill=outline if focused else P["muted"], tags="thumb")
            self._tiles.append((index, path, (x, y, x2, y2 + label_h)))
        total_h = gap + math.ceil(len(paths[:MAX_TILES]) / cols) * cell
        content_w = max(width, gap + cols * (size + gap))
        self.canvas.configure(scrollregion=(0, 0, content_w, max(60, total_h)))
        self._sync_photo_state()

    def thumb_zoom(self, event=None, direction=None):
        """鼠标滚轮调整缩略图大小（放大后自动减少每行列数，可横向 / 纵向滚动查看）。

        与弹出大图窗口的 zoom() 互不干扰：这里只作用于预览画布的缩略图。
        """
        if direction is None:
            direction = 1 if getattr(event, "delta", 0) > 0 else -1
        width = max(120, self.canvas.winfo_width())
        if self._thumb_size is None:
            cols = max(1, min(3, int(width // 130) or 1))
            current = max(MIN_THUMB, min(MAX_THUMB, int((width - 24) / cols)))
        else:
            current = self._thumb_size
        factor = THUMB_STEP if direction > 0 else 1 / THUMB_STEP
        self._thumb_size = max(MIN_THUMB, min(MAX_THUMB, int(current * factor)))
        if self._thumb_size in (MIN_THUMB, MAX_THUMB):
            self.app.toast("缩略图已到%s" % ("最小" if direction < 0 else "最大"), "info")
        if self._thumb_zoom_job is not None:
            try:
                self.canvas.after_cancel(self._thumb_zoom_job)
            except (tk.TclError, ValueError):
                pass
        self._thumb_zoom_job = self.canvas.after(15, self._thumb_zoom_now)
        return "break"

    def _thumb_zoom_now(self):
        self._thumb_zoom_job = None
        self.redraw(force=True)

    def reset_thumb_size(self):
        """恢复按预览栏宽度自动排版。"""
        self._thumb_size = None
        self.redraw(force=True)

    def _sync_photo_state(self):
        state = getattr(self.app, "_vision_state", None)
        if isinstance(state, dict):
            state["photo"] = list(self._thumbs)

    def _paste_thumb(self, image, path, x, y, size):
        key = (path, self._rotate, size)
        photo = self._photo_cache.get(key)
        if photo is None:
            try:
                fitted = image.copy()
                fitted.thumbnail((size - 6, size - 6),
                                 getattr(Image, "Resampling", Image).LANCZOS)
                buffer = io.BytesIO()
                fitted.save(buffer, format="PNG")
                photo = tk.PhotoImage(master=self.canvas, data=buffer.getvalue(),
                                      format="png")
            except (tk.TclError, OSError, ValueError):
                return
            self._photo_cache[key] = photo
        self._thumbs.append(photo)
        self.canvas.create_image(x + size // 2, y + size // 2, image=photo, tags="thumb")

    def _draw_check(self, box, checked):
        x1, y1, x2, y2 = box
        self.canvas.create_rectangle(x1, y1, x2, y2, fill=P["surface"],
                                     outline=P["accent"] if checked else P["border_strong"],
                                     width=1, tags="thumb")
        if checked:
            self.canvas.create_text((x1 + x2) // 2, (y1 + y2) // 2, text="✓",
                                    fill=P["accent"], font=(FONT, 8, "bold"), tags="thumb")

    def _draw_delete(self, box):
        x1, y1, x2, y2 = box
        self.canvas.create_rectangle(x1, y1, x2, y2, fill=P["danger_soft"],
                                     outline=P["danger_border"], width=1, tags="thumb")
        self.canvas.create_text((x1 + x2) // 2, (y1 + y2) // 2, text="×",
                                fill=P["danger"], font=(FONT, 9, "bold"), tags="thumb")

    # —— 交互 ——

    def _hit(self, x, y):
        """先命中右上角两个小按钮，再命中整张缩略图。

        旧版用一个 reversed 列表：body 是最后加入却也参与倒序，若它的 bbox
        覆盖了角落按钮（同一次绘制里 body 在按钮之后 add），就会先被 body 命中，
        导致 × / 勾选框点不动。
        """
        for bbox, kind, path in self._hits:
            if kind not in ("check", "delete"):
                continue
            x1, y1, x2, y2 = bbox
            if x1 <= x <= x2 and y1 <= y <= y2:
                return kind, path
        for bbox, kind, path in self._hits:
            if kind != "body":
                continue
            x1, y1, x2, y2 = bbox
            if x1 <= x <= x2 and y1 <= y <= y2:
                return kind, path
        return None, ""

    def click_at(self, event=None):
        """点击缩略图：复选框切换识别、× 删除、图片主体聚焦并放大；空白处清除聚焦。"""
        if event is None:
            return None
        try:
            x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        except (tk.TclError, AttributeError):
            x, y = event.x, event.y
        kind, path = self._hit(x, y)
        if not kind:
            self.app._vision_focus_image("")
            return None
        if kind == "check":
            self.app._vision_toggle_recognition(path)
        elif kind == "delete":
            self.app._vision_delete_image(path)
        else:
            self.app._vision_focus_image(path)
            return self.open(path)
        return "break"

    def open(self, path=""):
        """打开（或切换）大图；path 为空时用第一张图片。"""
        paths = self.image_paths()
        path = path or (paths[0] if paths else "")
        if not path or path not in paths or not HAVE_PIL:
            return None
        self.hide()
        self.path = path
        self.scale = 1.0
        self.decode_id += 1
        request = self.decode_id

        def work():
            with Image.open(path) as image:
                return ImageOps.exif_transpose(image).convert("RGB")

        def done(image):
            if request != self.decode_id or getattr(self.app, "_closing", False):
                return
            if not self.canvas.winfo_exists():
                return
            self.source = image
            self._show_window()

        def failed(exc):
            if request == self.decode_id:
                self.hide()

        self.app.run_async(work, on_done=done, on_error=failed,
                           name="预览大图", silent_error=True)
        return "break"

    def _bind_wheel(self, widget):
        """滚轮事件发给光标下的控件；Toplevel 上的绑定收不到子控件的滚轮事件。"""
        try:
            widget.bind("<MouseWheel>", self.zoom, add="+")
            widget.bind("<Button-4>", lambda event: self.zoom(event, 1), add="+")
            widget.bind("<Button-5>", lambda event: self.zoom(event, -1), add="+")
        except (tk.TclError, AttributeError):
            pass

    def toggle_maximize(self):
        """弹出窗口在「最大化」与还原尺寸之间切换（Windows 用 zoomed 状态）。"""
        win = self.window
        if win is None or not win.winfo_exists():
            return
        try:
            if not self._maximized:
                self._normal_geometry = win.geometry()
                win.state("zoomed")
                self._maximized = True
                self._max_button.configure(text="还原")
            else:
                win.state("normal")
                win.geometry(self._normal_geometry or "1100x768")
                self._maximized = False
                self._max_button.configure(text="最大化")
        except (tk.TclError, AttributeError):
            # 非 Windows / 不支持 zoomed：退回按屏幕尺寸设置 geometry。
            try:
                if not self._maximized:
                    self._normal_geometry = win.geometry()
                    win.geometry("%dx%d+0+0" % (win.winfo_screenwidth(),
                                                win.winfo_screenheight() - 48))
                    self._maximized = True
                    self._max_button.configure(text="还原")
                else:
                    win.geometry(self._normal_geometry or "1100x768")
                    self._maximized = False
                    self._max_button.configure(text="最大化")
            except tk.TclError:
                return
        win.after_idle(lambda: win.winfo_exists() and self._render())

    def minimize_window(self):
        """最小化弹出窗口；从任务栏恢复后仍保留图片与缩放倍率。"""
        win = self.window
        if win is None or not win.winfo_exists():
            return
        try:
            win.iconify()
        except tk.TclError:
            try:
                win.withdraw()
            except tk.TclError:
                pass

    def _install_outside_click(self):
        """点击弹出窗口以外（主窗口任意位置）即关闭；缩略图自身交给 click_at 处理。"""
        root = getattr(self.app, "root", None)
        if root is None or self._outside_func_id is not None:
            return
        try:
            self._outside_func_id = root.bind("<Button-1>", self._outside_click, add="+")
        except tk.TclError:
            self._outside_func_id = None

    def _remove_outside_click(self):
        root = getattr(self.app, "root", None)
        if root is None or self._outside_func_id is None:
            return
        try:
            root.unbind("<Button-1>", self._outside_func_id)
        except tk.TclError:
            pass
        self._outside_func_id = None

    def _outside_click(self, event=None):
        if self.window is None or not self.window.winfo_exists():
            return
        widget = getattr(event, "widget", None)
        try:
            if widget is not None and widget.winfo_toplevel() is self.window:
                return          # 点在弹出窗口内部
            if widget is self.canvas:
                return          # 点缩略图：由 click_at 换成新照片，不在这里抢先关闭
        except (tk.TclError, AttributeError):
            pass
        self.hide()

    def _show_window(self):
        if self.source is None:
            return
        root = self.app.root
        if self.window is not None and self.window.winfo_exists():
            self.window.lift()
            self._rendered_key = None      # 换了图片，强制重建位图
            self._render(force=True)
            self._install_outside_click()
            return
        self.window = tk.Toplevel(root)
        self.window.title("照片预览")
        self.window.transient(root)
        self._normal_geometry = "%dx%d" % (
            min(1100, max(560, int(root.winfo_screenwidth() * 0.72))),
            min(820, max(420, int(root.winfo_screenheight() * 0.72))))
        self.window.geometry(self._normal_geometry)
        self.window.minsize(400, 300)
        self.window.resizable(True, True)
        self._maximized = False
        if not self._restore_geometry(self.window):
            self.window.geometry(self._normal_geometry)
        self._geometry_state = self.window.geometry()
        self.window.protocol("WM_DELETE_WINDOW", self.hide)
        self.window.bind("<Escape>", self.hide, add="+")
        self.window.bind("<Key-plus>", lambda event: self.zoom(direction=1), add="+")
        self.window.bind("<Key-equal>", lambda event: self.zoom(direction=1), add="+")
        self.window.bind("<Key-minus>", lambda event: self.zoom(direction=-1), add="+")
        bar = ttk.Frame(self.window, padding=6, style="Card.TFrame")
        bar.pack(fill="x")
        hint = ttk.Label(bar, text="滚轮 / +/- 缩放 · 拖动平移 · 点窗口外或 Esc 关闭",
                         style="Muted.TLabel")
        hint.pack(side="left")
        # 标题栏之外再给一组明确按钮；从左到右：适应窗口 / 裁剪 / 纠偏 / 最小化 / 最大化 / 关闭。
        ttk.Button(bar, text="适应窗口", width=9,
                   command=self.fit_window).pack(side="left", padx=(8, 3))
        ttk.Button(bar, text="裁剪", width=7,
                   command=self.start_crop).pack(side="left", padx=3)
        ttk.Button(bar, text="纠偏并保存", width=10,
                   command=self.deskew).pack(side="left", padx=3)
        # 右侧顺序（从右往左 pack）：关闭、最大化、最小化。关闭在最大化右边。
        close = ttk.Button(bar, text="关闭", width=7, command=self.hide)
        close.pack(side="right", padx=(0, 4))
        self._max_button = ttk.Button(bar, text="最大化", width=8,
                                      command=self.toggle_maximize)
        self._max_button.pack(side="right", padx=(0, 4))
        ttk.Button(bar, text="最小化", width=8,
                   command=self.minimize_window).pack(side="right", padx=(0, 4))
        self.image_canvas = tk.Canvas(self.window, highlightthickness=0,
                                      background=P["bg"])
        self.image_canvas.pack(fill="both", expand=True)
        self.image_canvas.bind("<ButtonPress-1>", self._crop_start_at, add="+")
        self.image_canvas.bind("<B1-Motion>", self._crop_move_at, add="+")
        self.image_canvas.bind("<ButtonRelease-1>", self._crop_finish_at, add="+")
        self.image_canvas.bind("<ButtonPress-1>", self._pan_start, add="+")
        self.image_canvas.bind("<B1-Motion>", self._pan_move, add="+")
        # 给弹出窗口及所有子控件都绑滚轮，保证光标停在任何位置都能缩放。
        for widget in (self.window, bar, hint, self._max_button, close, self.image_canvas):
            self._bind_wheel(widget)
        self.window.bind("<Configure>", self._remember_geometry, add="+")
        self.window.bind("<Configure>", lambda event: self._render(), add="+")
        self._rendered_key = None
        self._base_scale = 0.0        # 让 _render 按窗口首次实际尺寸计算适配倍率
        # Toplevel 首次映射前 winfo_width 只有 1；延迟到窗口真正有几何后再画，
        # 不能在 withdrawn 根窗口下直接 _render()，否则 photo 一直是 None。
        self.window.after(60, lambda: self.window.winfo_exists() and self._render(force=True))
        # 等本次点击/异步回调结束后再装「点别处关闭」，避免刚打开就自关。
        self.window.after_idle(self._install_outside_click)

    def _remember_geometry(self, event=None):
        win = getattr(self, "window", None)
        if win is None or not win.winfo_exists() or self._maximized:
            return
        try:
            value = win.geometry()
            match = re.fullmatch(r"(\d+)x(\d+)([+-]-?\d+)([+-]-?\d+)", value)
            if not match or int(match.group(1)) < 400 or int(match.group(2)) < 300:
                return
            if event is not None and getattr(event, "widget", None) not in (win, win.winfo_toplevel()):
                return
            self._geometry_state = value
        except (tk.TclError, ValueError, AttributeError):
            pass

    def _render(self, *, force: bool = False):
        """按当前倍率生成一张真正放大/缩小的位图。

        Canvas.scale() 只改变图片项的坐标，位图本身不会变大（旧版滚轮「总是一样大」
        的根因）。这里每次倍率变化时用 PIL 重采样为对应尺寸，再换掉 canvas 图片；
        相同倍率只重新居中，不重复生成。
        """
        if self.source is None or self.window is None or not self.window.winfo_exists():
            return
        canvas = getattr(self, "image_canvas", None)
        if canvas is None or not canvas.winfo_exists() or canvas.winfo_width() <= 2:
            return
        if not self._base_scale:
            self._base_scale = min(
                max(MIN_ZOOM, (canvas.winfo_width() - 16) / max(1, self.source.width)),
                max(MIN_ZOOM, (canvas.winfo_height() - 16) / max(1, self.source.height)),
                1.0)
            self.scale = 1.0
        pixels = max(1, self.source.width * self.source.height)
        ceiling = min(MAX_ZOOM, (32_000_000 / pixels) ** 0.5)
        target = max(MIN_ZOOM, min(MAX_ZOOM, self._base_scale * self.scale, ceiling))
        key = round(target, 4)
        if force or key != self._rendered_key:
            center = self._image_center()
            size = (max(1, int(self.source.width * target)),
                    max(1, int(self.source.height * target)))
            resampling = getattr(Image, "Resampling", Image)
            fitted = self.source.resize(size, getattr(resampling, "BILINEAR", 1))
            try:
                self.photo = ImageTk.PhotoImage(fitted, master=self.app.root)
            except (tk.TclError, RuntimeError):
                return
            self._rendered_key = key
            canvas.delete("all")
            self._image_item = canvas.create_image(0, 0, image=self.photo,
                                                   anchor="nw", tags="photo")
            if center is None:
                center = (canvas.winfo_width() / 2, canvas.winfo_height() / 2)
            self._place_center(center)
        self.window.title("照片预览 · %d×%d · %d%%" % (
            self.source.width, self.source.height, round(target * 100)))

    def _image_center(self):
        canvas = getattr(self, "image_canvas", None)
        item = getattr(self, "_image_item", None)
        if canvas is None or item is None or not canvas.winfo_exists():
            return None
        try:
            box = canvas.bbox(item)
        except tk.TclError:
            return None
        return ((box[0] + box[2]) / 2, (box[1] + box[3]) / 2) if box else None

    def _place_center(self, center):
        """把图片中心移到 center（缩放时保持视线位置，不被重置回画布中心）。"""
        canvas = getattr(self, "image_canvas", None)
        item = getattr(self, "_image_item", None)
        if canvas is None or item is None or not canvas.winfo_exists():
            return
        box = canvas.bbox(item)
        if not box:
            return
        canvas.move("photo", center[0] - (box[0] + box[2]) / 2,
                    center[1] - (box[1] + box[3]) / 2)

    def _pan_start(self, event):
        if getattr(self, "_cropping", False):
            self._pan_origin = None
            return
        self._pan_origin = (event.x, event.y)

    def _pan_move(self, event):
        origin = getattr(self, "_pan_origin", None)
        if origin is None or getattr(self, "_cropping", False):
            return
        self.image_canvas.move("photo", event.x - origin[0], event.y - origin[1])
        self._pan_origin = (event.x, event.y)

    def zoom(self, event=None, direction=None):
        if self.source is None or self.window is None or not self.window.winfo_exists():
            return None
        if direction is None:
            delta = getattr(event, "delta", 0)
            # Windows 的 delta 是 ±120 的整数倍；Linux Button-4/5 没有 delta。
            direction = 1 if delta > 0 else -1
        factor = ZOOM_STEP if direction > 0 else 1 / ZOOM_STEP
        self.scale = max(MIN_ZOOM / max(0.0001, self._base_scale),
                         min(MAX_ZOOM / max(0.0001, self._base_scale),
                             self.scale * factor))
        self._render()
        return "break"

    def hide(self, event=None):
        self.decode_id += 1
        self._save_geometry()
        self._remove_outside_click()
        self._cropping = False
        self._crop_start = None
        if self.window is not None:
            try:
                self.window.destroy()
            except tk.TclError:
                pass
        self.window = None
        self.image_canvas = None
        self.photo = None
        self.source = None
        self._rendered_key = None
        self._base_scale = 0.0
        self._image_item = None
        self.path = ""

    def close(self, event=None):
        if self._redraw_job is not None:
            try:
                self.canvas.after_cancel(self._redraw_job)
            except (tk.TclError, ValueError):
                pass
            self._redraw_job = None
        self.hide()
        self._sources.clear()
        self._photo_cache.clear()
        self._bound = False

