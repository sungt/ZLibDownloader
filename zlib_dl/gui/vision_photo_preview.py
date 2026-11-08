# -*- coding: utf-8 -*-
"""照片预览：多张缩略图同时显示；点击放大、勾选是否参与识别、删除单张、聚焦某张。

关键：缩略图解码结果缓存为 PIL 图，``redraw()`` 只做「排版 + 贴图」，
窗口尺寸变化时直接复用缓存重画，不再清空画布却漏贴照片（旧版 resize 后空白的根因）。
所有解码在后台线程；Tk 控件与 PhotoImage 只在主线程创建。
"""
from __future__ import annotations

import io
import math
import tkinter as tk
from tkinter import ttk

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
        self._applied_scale = 1.0
        self._photo_source = None
        self._image_item = None
        self._pan_origin = None
        self._bound = False
        self._tiles = []            # [(index, path, bbox)]
        self._hits = []             # [(bbox, kind, path)]，kind: check / delete / body
        self._thumbs = []           # 持有 PhotoImage 引用，防止 Tk 回收
        self._sources = {}          # (path, rotate) -> PIL.Image
        self._photo_cache = {}      # (path, rotate, size) -> PhotoImage
        self._rotate = 0
        self._redraw_job = None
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

    # —— 缩略图解码（后台）与缓存 ——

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
        cols = max(1, min(3, int(width // 130) or 1))
        gap = 8
        size = max(72, min(220, int((width - gap * (cols + 1)) / cols)))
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
        self.canvas.configure(scrollregion=(0, 0, width, max(60, total_h)))
        self._sync_photo_state()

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

    def _show_window(self):
        if self.source is None:
            return
        root = self.app.root
        if self.window is not None and self.window.winfo_exists():
            self.window.lift()
        else:
            self.window = tk.Toplevel(root)
            self.window.title("照片预览")
            self.window.transient(root)
            self.window.geometry("%dx%d" % (
                min(1100, max(560, int(root.winfo_screenwidth() * 0.72))),
                min(820, max(420, int(root.winfo_screenheight() * 0.72)))))
            self.window.protocol("WM_DELETE_WINDOW", self.hide)
            self.window.bind("<Escape>", self.hide, add="+")
            self.window.bind("<MouseWheel>", self.zoom, add="+")
            self.window.bind("<Button-4>", lambda event: self.zoom(event, 1), add="+")
            self.window.bind("<Button-5>", lambda event: self.zoom(event, -1), add="+")
            bar = ttk.Frame(self.window, padding=6, style="Card.TFrame")
            bar.pack(fill="x")
            ttk.Label(bar, text="滚轮 / +/- 缩放 · 拖动平移 · Esc 关闭",
                      style="Muted.TLabel").pack(side="left")
            ttk.Button(bar, text="关闭", command=self.hide).pack(side="right")
            self.image_canvas = tk.Canvas(self.window, highlightthickness=0,
                                          background=P["bg"])
            self.image_canvas.pack(fill="both", expand=True)
            self.image_canvas.bind("<ButtonPress-1>", self._pan_start, add="+")
            self.image_canvas.bind("<B1-Motion>", self._pan_move, add="+")
            self.window.bind("<Key-plus>", lambda event: self.zoom(direction=1), add="+")
            self.window.bind("<Key-equal>", lambda event: self.zoom(direction=1), add="+")
            self.window.bind("<Key-minus>", lambda event: self.zoom(direction=-1), add="+")
            self.window.bind("<Configure>", lambda event: self._render(), add="+")
        self.window.update_idletasks()
        self._render()

    def _render(self):
        """只创建一个 PhotoImage，缩放交给 Canvas.scale，不重采样大位图。"""
        if self.source is None or self.window is None or not self.window.winfo_exists():
            return
        canvas = getattr(self, "image_canvas", None)
        if canvas is None or not canvas.winfo_exists() or canvas.winfo_width() <= 2:
            return
        if getattr(self, "_photo_source", None) is not self.source:
            try:
                self.photo = ImageTk.PhotoImage(self.source, master=self.app.root)
            except (tk.TclError, RuntimeError):
                return
            self._photo_source = self.source
            canvas.delete("all")
            self._image_item = canvas.create_image(0, 0, image=self.photo, anchor="nw", tags="photo")
            self._base_scale = min(
                max(MIN_ZOOM, (canvas.winfo_width() - 16) / max(1, self.source.width)),
                max(MIN_ZOOM, (canvas.winfo_height() - 16) / max(1, self.source.height)),
                1.0)
            self.scale = 1.0
            self._applied_scale = 1.0
        target = max(MIN_ZOOM, min(MAX_ZOOM, self._base_scale * self.scale))
        ratio = target / max(0.0001, self._applied_scale)
        canvas.scale("photo", 0, 0, ratio, ratio)
        self._applied_scale = target
        self._center()
        self.window.title("照片预览 · %d×%d · %d%%" % (
            self.source.width, self.source.height, round(target * 100)))

    def _center(self):
        canvas = getattr(self, "image_canvas", None)
        item = getattr(self, "_image_item", None)
        if canvas is None or item is None or not canvas.winfo_exists():
            return
        x1, y1, x2, y2 = canvas.bbox(item)
        dx = (canvas.winfo_width() - (x2 - x1)) / 2 - x1
        dy = (canvas.winfo_height() - (y2 - y1)) / 2 - y1
        canvas.move("photo", dx, dy)

    def _pan_start(self, event):
        self._pan_origin = (event.x, event.y)

    def _pan_move(self, event):
        origin = getattr(self, "_pan_origin", None)
        if origin is None:
            return
        self.image_canvas.move("photo", event.x - origin[0], event.y - origin[1])
        self._pan_origin = (event.x, event.y)

    def zoom(self, event=None, direction=None):
        if self.source is None or self.window is None or not self.window.winfo_exists():
            return None
        if direction is None:
            direction = 1 if getattr(event, "delta", 0) > 0 else -1
        self.scale = max(MIN_ZOOM / max(0.0001, self._base_scale),
                         min(MAX_ZOOM / max(0.0001, self._base_scale),
                             self.scale * (ZOOM_STEP if direction > 0 else 1 / ZOOM_STEP)))
        self._render()
        return "break"

    def hide(self, event=None):
        self.decode_id += 1
        if self.window is not None:
            try:
                self.window.destroy()
            except tk.TclError:
                pass
        self.window = None
        self.image_canvas = None
        self.photo = None
        self.source = None
        self._photo_source = None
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

