# -*- coding: utf-8 -*-
"""识别历史的附件存储：照片另存一份缩略副本，记录删除 / 过期时一起清理。

为什么另存：历史记录要能恢复左侧照片预览，而原图可能在临时缓存目录里、也可能被用户
移走或删掉。这里把照片缩到 1600px 以内另存（几百 KB），历史才真正“跟得上”。
书单原文与匹配结果都是文本，直接存数据库，不在这里。
"""
from __future__ import annotations

import io
import os
import shutil
import uuid

from .logs import log

STORE_DIR = "recognition"
IMAGE_MAX_SIDE = 1600          # 预览够用即可，避免历史把磁盘吃满
IMAGE_QUALITY = 82
IMAGE_KEEP_RECORDS = 20        # 只为最近 20 条记录保留照片副本
MAX_IMAGES = 8                 # 与图片找书单次上限一致


def new_token() -> str:
    return uuid.uuid4().hex[:16]


def store_dir(paths) -> str:
    return os.path.join(paths.root, STORE_DIR)


def store_path(paths, relative: str) -> str:
    """把记录里的相对路径（token/0.jpg）换成绝对路径。"""
    relative = str(relative or "").replace("\\", "/").strip("/")
    if not relative:
        return ""
    return os.path.join(store_dir(paths), *relative.split("/"))


def save_images(paths, token: str, image_paths) -> list:
    """把照片另存一份可预览的副本；返回 [{"name": 原文件名, "file": "token/0.jpg"}]。"""
    entries = []
    for index, source in enumerate(list(image_paths or ())[:MAX_IMAGES]):
        data = _preview_jpeg(source)
        if data is None:
            continue
        folder = os.path.join(store_dir(paths), token)
        try:
            os.makedirs(folder, exist_ok=True)
            name = "%d.jpg" % index
            with open(os.path.join(folder, name), "wb") as handle:
                handle.write(data)
        except OSError as exc:
            log.warning("保存识别历史照片失败：%s", exc)
            continue
        entries.append({"index": index, "name": os.path.basename(str(source)) or name,
                        "file": "%s/%s" % (token, name)})
    return entries


def _preview_jpeg(source: str):
    """读取照片并按缩放尺寸重新编码；失败返回 None（历史仍保存书名与原文）。"""
    try:
        from PIL import Image, ImageOps
    except Exception as exc:  # noqa: BLE001 - 没有 Pillow 时只是不存照片
        log.warning("无法生成识别历史缩略图：%s", exc)
        return None
    try:
        with Image.open(source) as image:
            image = ImageOps.exif_transpose(image)
            if image.mode not in ("RGB", "L"):
                image = image.convert("RGB")
            image.thumbnail((IMAGE_MAX_SIDE, IMAGE_MAX_SIDE))
            buffer = io.BytesIO()
            image.save(buffer, "JPEG", quality=IMAGE_QUALITY)
            return buffer.getvalue()
    except Exception as exc:  # noqa: BLE001 - 单张失败不影响其它照片
        log.warning("生成识别历史缩略图失败：%s", exc)
        return None


def purge_token(paths, token: str) -> None:
    if not token:
        return
    shutil.rmtree(os.path.join(store_dir(paths), str(token)), ignore_errors=True)


def prune_images(paths, records, *, keep: int = IMAGE_KEEP_RECORDS) -> int:
    """删除不再需要的照片副本：记录已删除，或已不在最近 keep 条之内。

    records 需按时间倒序（`DatabaseManager.recognition_history()` 的默认顺序），
    每项含 `payload`；返回删掉的目录数。
    """
    root = store_dir(paths)
    if not os.path.isdir(root):
        return 0
    keep_tokens = set()
    for record in list(records or ())[:max(1, int(keep))]:
        token = str((record.get("payload") or {}).get("token") or "")
        if token:
            keep_tokens.add(token)
    removed = 0
    try:
        names = os.listdir(root)
    except OSError as exc:
        log.warning("清理识别历史照片失败：%s", exc)
        return 0
    for name in names:
        if name in keep_tokens:
            continue
        path = os.path.join(root, name)
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            removed += 1
    return removed
