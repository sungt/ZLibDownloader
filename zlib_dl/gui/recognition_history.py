# -*- coding: utf-8 -*-
"""识别历史：图片找书 / 书单找书的识别结果存进本地数据库，之后可随时载回来。

两处入口共用同一个对话框：列表（时间 / 来源 / 本数）+ 选中预览 + 加载 / 追加 / 删除。
「加载」调各页面自己的恢复逻辑：书单找书恢复原文 + 清单 + 匹配表，图片找书恢复
照片副本 + 清单 + 匹配表。照片副本放在数据目录的 recognition/ 下（见 recognition_store.py），
数据库只存书名、原文与副本引用；不存凭据。每个功能保留最近 100 条。
窗口尺寸与位置按类型分开记忆（设置里的 recognition_history_*_geometry）。
"""
from __future__ import annotations

import os
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk

from .. import vision as vision_core
from ..logs import log
from ..recognition_store import prune_images, store_path
from .flow_toolbar import FlowToolbar
from .widgets import DataTable, action_button

KIND_LABELS = {"image": "图片找书", "booklist": "书单找书"}
HISTORY_COLUMNS = [("time", "时间", 170), ("title", "来源", 300), ("count", "本数", 70)]
GEOMETRY_FIELDS = {"image": "recognition_history_image_geometry",
                   "booklist": "recognition_history_booklist_geometry"}
THUMBNAIL_BOX = (160, 120)
MAX_PREVIEW_PHOTOS = 5

HINT_TEXT = ("每次识别完成都会自动保存，匹配结束后再补写匹配结果；"
             "「加载到清单」会恢复原文 / 照片 / 匹配表（含勾选），不必重新识别。")


def time_text(value) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(value)))
    except (TypeError, ValueError, OSError):
        return ""


def history_books(record) -> list:
    """历史记录 → DetectedBook 列表（保留书名 / 作者 / 置信度 / 来源）。"""
    books = []
    for item in record.get("books") or ():
        title = str(item.get("title") or "").strip()
        if not title:
            continue
        books.append(vision_core.DetectedBook(
            title=title, author=str(item.get("author") or "").strip(),
            confidence=str(item.get("confidence") or "medium"),
            source=str(item.get("source") or item.get("path") or "")))
    return books


def save_recognition(host, kind: str, books, *, title: str = "", source: str = "",
                     payload=None) -> int:
    """保存一次识别结果（含原文 / 照片引用 / 匹配行）；写库失败只记日志。"""
    try:
        record_id = host.ctx.db.save_recognition(kind, books, title=title, source=source,
                                                 payload=payload)
    except Exception as exc:  # noqa: BLE001 - 历史只是附加能力，不能拖垮识别
        log.warning("保存识别历史失败：%s", exc)
        return 0
    _prune_photos(host)
    return record_id


def _prune_photos(host) -> None:
    """只给最近的图片记录保留照片副本；书单记录不涉及照片，不能按它的 id 清理。"""
    try:
        prune_images(host.ctx.paths, host.ctx.db.recognition_payloads("image", limit=200))
    except Exception as exc:  # noqa: BLE001 - 清理失败不影响已保存的记录
        log.warning("清理识别历史照片失败：%s", exc)


def _thumbnail(path):
    """读照片副本生成缩略图；没有 Pillow 或文件损坏时返回 None。"""
    try:
        from PIL import Image, ImageTk
    except Exception:  # noqa: BLE001 - 没有 Pillow 时就只显示文件名
        return None
    try:
        with Image.open(path) as image:
            image = image.convert("RGB")
            image.thumbnail(THUMBNAIL_BOX)
            return ImageTk.PhotoImage(image)
    except Exception as exc:  # noqa: BLE001 - 单张失败不影响预览其它照片
        log.warning("读取识别历史照片失败：%s", exc)
        return None


def _record_photos(host, record):
    """记录里的照片副本 → ([(文件名, 绝对路径)], 缺失张数)。"""
    payload = record.get("payload") or {}
    photos, missing = [], 0
    for entry in payload.get("images") or ():
        path = store_path(host.ctx.paths, entry.get("file"))
        if path and os.path.isfile(path):
            photos.append((str(entry.get("name") or os.path.basename(path)), path))
        else:
            missing += 1
    return photos, missing


def show_recognition_history(host, kind: str, *, on_load, on_append=None):
    """打开识别历史对话框；on_load(record) / on_append(record) 由各页面实现载入。"""
    key = "_recognition_history_%s" % kind
    previous = getattr(host, key, None)
    if previous is not None and previous.winfo_exists():
        previous.deiconify()
        previous.lift()
        previous.focus_set()
        return previous

    dialog = tk.Toplevel(host.root)
    setattr(host, key, dialog)
    dialog.title("识别历史 · %s" % KIND_LABELS.get(kind, kind))
    dialog.transient(host.root)
    dialog.minsize(680, 460)
    geometry_field = GEOMETRY_FIELDS.get(kind, "")
    restored = bool(geometry_field) and host._restore_dialog_geometry(
        dialog, getattr(host.ctx.settings, geometry_field, ""))
    if not restored:
        dialog.geometry("900x620" if kind == "image" else "760x540")

    header = ttk.Frame(dialog, padding=(14, 12, 14, 2))
    header.pack(fill="x")
    hint = ttk.Label(header, text=HINT_TEXT, style="Muted.TLabel",
                     wraplength=820, justify="left")
    hint.pack(anchor="w")

    # 先 pack 底部按钮与状态行，再放会 expand 的表格，否则按钮会被挤出窗口。
    footer = FlowToolbar(dialog)
    footer.pack(side="bottom", fill="x", padx=14, pady=(6, 10))
    status = tk.StringVar(master=dialog, value="")
    status_label = ttk.Label(dialog, textvariable=status, padding=(14, 0),
                             style="Muted.TLabel", wraplength=820)
    status_label.pack(side="bottom", anchor="w")

    preview_title = tk.StringVar(master=dialog, value="预览")
    preview_images = []          # 保持 PhotoImage 引用，否则 Tk 里会被回收
    preview = ttk.Frame(dialog, padding=(14, 6, 14, 2))
    preview.pack(side="bottom", fill="x")
    ttk.Label(preview, textvariable=preview_title, style="Info.TLabel").pack(anchor="w")
    preview_body = ttk.Frame(preview)
    preview_body.pack(fill="x", pady=(4, 0))

    table = DataTable(dialog, HISTORY_COLUMNS, height=10, show_tree=False)
    table.set_empty_state("还没有识别历史；识别完成一次后会自动出现在这里。",
                          action_text="关闭", command=dialog.destroy, icon="close")
    records = {}

    # 时间 / 本数列按当前字体量一下：高 DPI 或大字号下固定 150 会把时间截断。
    try:
        row_font = tkfont.Font(master=dialog, font=ttk.Style(dialog).lookup("Treeview", "font"))
        time_width = max(170, row_font.measure("2026-11-11 17:12") + 30)
        count_width = max(70, row_font.measure("9999") + 34)
        table.tree.column("time", width=time_width, minwidth=time_width, stretch=False)
        table.tree.column("count", width=count_width, minwidth=count_width, stretch=False)
    except tk.TclError:
        pass

    def selected_record():
        iid = table.tree.focus() if table.tree.focus() in records else (
            table.selected()[0] if table.selected() else "")
        if not iid or iid not in records:
            return None
        try:
            return host.ctx.db.load_recognition(records[iid]["id"])
        except (KeyError, ValueError) as exc:
            messagebox.showwarning("读取失败", str(exc), parent=dialog)
            return None

    def clear_preview():
        del preview_images[:]
        for child in preview_body.winfo_children():
            child.destroy()

    def render_preview():
        clear_preview()
        record = selected_record()
        if record is None:
            preview_title.set("预览")
            ttk.Label(preview_body, text="选中一条记录即可预览照片与原文",
                      style="Muted.TLabel").pack(anchor="w")
            render_status()
            return
        photos, missing = _record_photos(host, record)
        if photos:
            preview_title.set("照片预览（%d 张%s）" % (
                len(photos), "，%d 张副本已过期" % missing if missing else ""))
            fit = max(1, (max(680, dialog.winfo_width()) - 60) // (THUMBNAIL_BOX[0] + 12))
            shown = photos[:min(MAX_PREVIEW_PHOTOS, fit)]
            for name, path in shown:
                column = ttk.Frame(preview_body)
                column.pack(side="left", padx=(0, 10), anchor="n")
                image = _thumbnail(path)
                if image is not None:
                    preview_images.append(image)
                    ttk.Label(column, image=image).pack()
                ttk.Label(column, text=name, style="Muted.TLabel",
                          wraplength=THUMBNAIL_BOX[0]).pack(anchor="w")
            if len(photos) > len(shown):
                ttk.Label(preview_body, text="+%d 张" % (len(photos) - len(shown)),
                          style="Muted.TLabel").pack(side="left", anchor="n", pady=(40, 0))
        elif kind == "booklist":
            text = str((record.get("payload") or {}).get("text") or "").strip()
            preview_title.set("原文预览")
            shown = text if len(text) <= 220 else text[:220] + " …"
            ttk.Label(preview_body, text=(shown or "（这条记录没有保存原文）"),
                      style="Muted.TLabel", wraplength=max(320, dialog.winfo_width() - 40),
                      justify="left").pack(anchor="w")
        else:
            preview_title.set("照片预览")
            ttk.Label(preview_body, text="这条记录没有可用的照片副本，只保存了书名与原文",
                      style="Muted.TLabel").pack(anchor="w")
        render_status()

    def render_status():
        status.set("共 %d 条记录；双击或点「加载到清单」替换当前内容，「追加到清单」只合并书名。" % len(records))

    def render():
        table.clear()
        records.clear()
        for record in host.ctx.db.recognition_history(kind, limit=100):
            iid = "rh-%s" % record["id"]
            records[iid] = record
            table.add((time_text(record.get("created_at")), record.get("title") or "未命名",
                       str(record.get("count") or 0)), iid=iid)
        rows = table.tree.get_children()
        if rows:
            table.tree.selection_set(rows[0])
            table.tree.focus(rows[0])
        render_preview()

    def load(append: bool = False):
        record = selected_record()
        if record is None:
            host.toast("请先选择一条识别历史", "warning")
            return
        if append and on_append is not None:
            on_append(record)
        else:
            on_load(record)
        dialog.destroy()

    def remove():
        record = selected_record()
        if record is None:
            host.toast("请先选择一条识别历史", "warning")
            return
        if not messagebox.askyesno("删除识别历史",
                                   "删除 %s 的这条记录（%s，%d 本）？" % (
                                       time_text(record.get("created_at")),
                                       record.get("title") or "未命名", record.get("count") or 0),
                                   parent=dialog):
            return
        host.ctx.db.delete_recognition(record["id"])
        _prune_photos(host)
        render()
        host.toast("已删除 1 条识别历史", "success")

    footer.add(action_button(footer, text="加载到清单", icon="book", role="primary",
                             command=lambda: load(False)))
    if on_append is not None:
        footer.add(action_button(footer, text="追加到清单", icon="plus", command=lambda: load(True)))
    footer.add(action_button(footer, text="删除", icon="trash", command=remove))
    footer.add(action_button(footer, text="关闭", command=dialog.destroy))
    table.tree.bind("<Double-1>", lambda event: load(False), add="+")
    table.tree.bind("<<TreeviewSelect>>", lambda event: render_preview(), add="+")
    table.frame.pack(fill="both", expand=True, padx=14, pady=(4, 0))

    # 窗口尺寸 / 位置记忆：拖动时记录，关闭（含随主程序退出）时写回设置。
    geometry_state = {"value": ""}

    def remember_geometry(event):
        if event.widget is not dialog:
            return
        geometry_state["value"] = dialog.geometry()
        width = max(320, dialog.winfo_width() - 40)
        hint.configure(wraplength=width)
        status_label.configure(wraplength=width)

    def save_geometry():
        value = geometry_state["value"]
        if not geometry_field or not value:
            return
        if value == getattr(host.ctx.settings, geometry_field, ""):
            return
        setattr(host.ctx.settings, geometry_field, value)
        try:
            host.ctx.config_manager.save(host.ctx.settings)
        except OSError as exc:
            log.warning("保存识别历史窗口尺寸失败：%s", exc)

    def close():
        save_geometry()
        dialog.destroy()

    dialog.bind("<Configure>", remember_geometry, add="+")
    dialog.bind("<Destroy>", lambda event: save_geometry() if event.widget is dialog else None, add="+")
    dialog.bind("<Escape>", lambda event: close(), add="+")
    dialog.protocol("WM_DELETE_WINDOW", close)
    render()
    return dialog
