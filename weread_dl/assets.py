# -*- coding: utf-8 -*-
"""图片：资源包（tar/zip）解包、远程图下载、按魔数识别格式、URL 重写、脚注角标图标。"""

from __future__ import annotations

import base64
import html
import io
import os
import posixpath
import re
import tarfile
import urllib.request
import zipfile
from typing import Dict, Optional, Tuple

from .config import HERE, MAX_IMAGE_BYTES, MAX_TAR_ENTRY_BYTES
from .logs import log
from .protocol import md5_hex

from typing import TYPE_CHECKING
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from .client import WeReadClient
    from .reader import Chapter

# ══════════════════════════════════════════════════════════════════════
# 5. 图片处理（magic bytes 识别 + tar/zip 提取 + 远程图下载 + URL 重写）
# ══════════════════════════════════════════════════════════════════════
def image_extension_and_type(data: bytes) -> Tuple[str, str]:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png", "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg", "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif", "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp", "image/webp"
    if data.startswith(b"<svg") or data.startswith(b"<?xml"):
        return ".svg", "image/svg+xml"
    return "", ""


_NOTE_ASSET_RE = re.compile(r"(?:cb_[0-9a-z]+_)?note\.png", re.I)


def _is_note_asset_name(name: str) -> bool:
    """微信读书角标图形如 CB_25790440_note.png / note.png，统一识别为 note.png。

    v4.20：只认这两种完整文件名。以前“文件名含 note.png”就算，footnote.png、keynote.png
    这类正文插图会被存成 note.png，插图丢失、全书脚注图标也被换掉。
    """
    return bool(_NOTE_ASSET_RE.fullmatch(posixpath.basename(name or "")))


def _write_atomic(path: str, data: bytes) -> None:
    """先写临时文件再替换：中途崩溃不会留下截断的图片（续传时会被当成好图打包）。"""
    tmp = path + ".part"
    with open(tmp, "wb") as fp:
        fp.write(data)
    os.replace(tmp, path)


def save_image(images_dir: str, stem: str, data: bytes,
               src_map: Dict[str, str], written: Dict[str, str]) -> Optional[str]:
    """按 magic bytes 补扩展名落盘；所有 *note.png 角标资源统一保存为 note.png。"""
    ext, _mime = image_extension_and_type(data)
    if not ext:
        return None

    original = posixpath.basename(stem) or ("img_%s" % md5_hex(data)[:12])
    original_filename = original if original.lower().endswith(ext) else original + ext
    is_note = _is_note_asset_name(original_filename)

    # 微信读书角标文件常见：CB_25790440_note.png、CB_xxx_note.png。
    # EPUB 正文/转换后的 noteref 固定引用 ../images/note.png，故统一归一化。
    filename = "note.png" if is_note else original_filename
    digest = md5_hex(data)
    # v4.20：Windows 文件名不区分大小写，a.PNG 与 a.png 会互相覆盖；按不区分大小写比对已有文件
    if filename not in written:
        for existing in written:
            if existing.lower() == filename.lower():
                filename = existing
                break

    if filename in written:
        if is_note:
            # 角标始终保持唯一 canonical 文件名 note.png。即使不同章节携带的
            # 图标内容略有差异，也直接更新 note.png，绝不生成 note_xxxxx.png。
            if written[filename] != digest:
                _write_atomic(os.path.join(images_dir, filename), data)
                written[filename] = digest
        elif written[filename] != digest:
            filename = "%s_%s%s" % (os.path.splitext(filename)[0], digest[:8], ext)
        else:
            href = "images/" + filename
            src_map[original] = "../" + href
            src_map[original_filename] = "../" + href
            src_map[filename] = "../" + href
            return href

    if filename not in written:
        _write_atomic(os.path.join(images_dir, filename), data)
        written[filename] = digest

    href = "images/" + filename
    # 同时记录“原始文件名 → note.png”的映射，确保正文里仍写
    # ../Images/CB_25790440_note.png 时也会被正确重写。
    src_map[original] = "../" + href
    src_map[original_filename] = "../" + href
    src_map[filename] = "../" + href
    return href


def download_chapter_assets(client: WeReadClient, chapter: Chapter, referer: str,
                            images_dir: str, src_map: Dict[str, str],
                            written: Dict[str, str]) -> int:
    """下载 chapter.tar（字段名叫 tar，实际可能是 ZIP——按 PK 魔数分辨）"""
    if not chapter.tar:
        return 0
    raw = client.request(chapter.tar, referer=referer)
    count = 0

    def _handle(name: str, data: bytes) -> None:
        nonlocal count
        if len(data) > MAX_TAR_ENTRY_BYTES:
            log.info("      [assets] 跳过超大 entry %s (%d bytes)" % (name, len(data)))
            return
        if save_image(images_dir, posixpath.basename(name), data, src_map, written):
            count += 1

    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                _handle(info.filename, zf.read(info))
    else:
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                f = tf.extractfile(member)
                if f is not None:
                    _handle(member.name, f.read())
    return count


_REMOTE_IMG_RE = re.compile(r'src=(["\'])((?:https?:)?//[^"\']+)\1')


def download_remote_images(client: WeReadClient, xhtml: str, referer: str,
                           images_dir: str, src_map: Dict[str, str],
                           written: Dict[str, str]) -> Tuple[str, int]:
    """扫描 XHTML 里剩余的远程图片，逐个下载（失败保留原 URL，不让整章失败）"""
    count = 0

    def _replace(m: "re.Match[str]") -> str:
        nonlocal count
        quote, url = m.group(1), html.unescape(m.group(2))
        request_url = "https:" + url if url.startswith("//") else url
        stem = posixpath.basename(urllib.parse.urlparse(request_url).path)
        if stem in src_map:                     # tar 里已有
            return "src=%s%s%s" % (quote, src_map[stem], quote)
        try:
            data = client.request(request_url, referer=referer, max_bytes=MAX_IMAGE_BYTES)
            href = save_image(images_dir, stem or None, data, src_map, written)
            if href:
                count += 1
                return "src=%s../%s%s" % (quote, href, quote)
        except Exception as e:
            log.info("      [img] 下载失败（保留远程 URL）: %s — %s" % (url[:80], str(e)[:80]))
        return m.group(0)

    return _REMOTE_IMG_RE.sub(_replace, xhtml), count


def rewrite_image_sources(xhtml: str, src_map: Dict[str, str]) -> str:
    """把 tar 已落地的图片 URL 重写为 ../images/ 本地路径"""
    if not src_map:
        return xhtml

    def _rep(m: "re.Match[str]") -> str:
        quote = m.group(1)
        src = html.unescape(m.group(2))
        if src.startswith(("http://", "https://")):
            key = posixpath.basename(urllib.parse.urlparse(src).path)
        else:
            key = posixpath.basename(src)
        href = src_map.get(key)
        if not href:
            return m.group(0)
        return "src=%s%s%s" % (quote, href, quote)

    return re.sub(r"src=(['\"])(.*?)\1", _rep, xhtml)
_NOTE_ICON_PATH = os.path.join(HERE, "note_icon.png")

# 内置 48×48 PNG 兜底图标。即使发布包/EXE 旁边没有 note_icon.png，
# 只要正文引用 ../images/note.png，打包前也能保证 OEBPS/images/note.png 存在。
_FALLBACK_NOTE_ICON_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAYAAABXAvmHAAAEG0lEQVR4nO2aXWwUVRTHfzu0u11pu91+2S2NiNSwbZWmimlNa8SqNBGLhL4bQ4gPjY2mNhFjGiWCxkaC+gAkfkRriA0q1IdihBZEg8FUEj8KtimbiqmoFZGWpfs94wPZypaZnZm7s7sx+k/mZebcc/7/e+49986dgf+RXdisdjjYeZuiZ7Nx95hlcS1xZIS0FlIVI9w4FdJaEBEjiQRKB3lRv6YUp4u4Goxmw3AGMkneTDxDAjJN3kxcXQFaTmw2Y8nLc5WR6ywwZGsm/gIP0cZNnXuQoyEmDu1ldnpc1UbKsXPP0/043RX88OEr/HLqU0Ok1aA1JzS7MRn5wspbKVnZgKf+ftZu3c9dW3aS5yq/zs5Z7CEnLx9HQQlrNvdx9xN7uaGkUkiAFh+hMjp3fpLhFx5i6vgHyHKMyoZ1tPZ+gqe+NcHuysw5Pn+pA9/RfhRFprymmbXPfkzF6vtEwqpCNS1mJm2Bp5o7H3sZV5WXySPvcGZwl6pd8S0NrNnch9NdAYrC6YM7OTvynmnCi4fSdQJEKo6U68C7vpOJod3EIiFNO0dhKY2Pv457xWoCF39l5MUNxMJBs+ESRAgNocWQIyHODO5KSh4gNHeBE29s4Y/xk4y+3SNEfjFyUvawCOt2DOMsulHXrszbpHr/1LtbmR4dMhwvIQNGho9NklhaWqX5PBYOEg3Nq15GbBQ5pkv6Wp6mM7Cy9VHqNnYz8+MJpo4P8NvpL0D5R/fItoc127a/9g1SroPhbesJXpoxG1oVpgUssTuJBP2U17ZQXtvC7PQ4Ywde5cLE15YQMouFIWS0+kwc2sPh5x5g7KM+Qpcv4qry0tz1JoWV1eljqYI4X6FJHA3N4zv2Pj+fPEjNI0/hyHczd/6stQwNIqUqFAn4+X5gO9ISy4uZYVizDsSiVrgRgmVdZ5MkFFkG9NeCth0jqve/3fc85746YCquJRko8FTT0t2PPd8NgCLHVK84FFlWt1HMvzdZkoGa9i6KV9SzvLmDyc/e4khvm6pdfB043PugZetAyhlw33w7nvpWokE/P3253wpOppCygNoNTwLgO7aPyPxcyoTMYkGAyKFSmbeJ0lWNRIN+fEf7rWWmgzhf4QzYbBJ1m3qA7PU+pCBgeXMHrmWrCF+5hE/gzcoqJAgwOozsS4uoae8Cru6NIoHLaaCmjWt5CpXRuk092PPd+H+fSqg89z4zQNFNdbrttRYyuLrPGupuNMxFSMCfk6Msu6ON7wa2J2wjIgE/Yf9fIi4XEA0HTNkLn0rkucoJzlqzGJmB7qlEHNk6D00GtTlqyV4om9AUYOV3LCtg+mw0WaNMIxkP3SGUbRF68Q3NgWyJMBLX8CTOtAij8YRIpbPEmu0ooTKarmyI+P3vfqnXQqb/lfjX42/49b19sXTcEgAAAABJRU5ErkJggg=="
)


def _load_note_icon() -> bytes:
    """优先读取外部 note_icon.png；不存在时使用程序内置的 PNG 兜底。"""
    try:
        with open(_NOTE_ICON_PATH, "rb") as fp:
            data = fp.read()
        if image_extension_and_type(data)[0] == ".png":
            return data
    except OSError:
        pass
    try:
        return base64.b64decode(_FALLBACK_NOTE_ICON_B64)
    except Exception:
        return b""
