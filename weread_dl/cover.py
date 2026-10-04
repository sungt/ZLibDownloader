# -*- coding: utf-8 -*-
"""封面选择：原始 frontcover 优先，按分辨率/比例/命名综合评分。"""

from __future__ import annotations

import html
import os
import posixpath
import re
import urllib.request
from typing import Dict, List, Optional, Tuple

from .assets import image_extension_and_type
from .config import MAX_IMAGE_BYTES, ROOT
from .logs import log

from typing import TYPE_CHECKING
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from .client import WeReadClient
    from .reader import Chapter
    from .workspace import Workspace

# ══════════════════════════════════════════════════════════════════════
# 10. 主流程
# ══════════════════════════════════════════════════════════════════════
def normalize_cover_url(url: str) -> str:
    """规范 Reader 封面 URL，并尽量升级到 t9 高清版本。"""
    if not url:
        return ""
    url = html.unescape(str(url).strip())
    if url.startswith("//"):
        url = "https:" + url
    elif url.startswith("/"):
        url = ROOT + url
    return re.sub(r"/t\d+_", "/t9_", url)


def _cover_url_variants(raw_url: str) -> List[str]:
    """返回封面候选 URL：优先高清 t9，其次原始 URL，自动去重。"""
    if not raw_url:
        return []
    raw = html.unescape(str(raw_url).strip())
    if raw.startswith("//"):
        raw = "https:" + raw
    elif raw.startswith("/"):
        raw = ROOT + raw
    upgraded = normalize_cover_url(raw)
    out: List[str] = []
    for u in (upgraded, raw):
        if u and u not in out:
            out.append(u)
    return out


def _valid_image_bytes(data: bytes) -> bool:
    """只接受真实可识别的图片，避免把 HTML/错误页误写成 cover。"""
    if not data or len(data) < 64:
        return False
    return bool(image_extension_and_type(data)[0])


def _read_local_image(path: str) -> Optional[bytes]:
    try:
        with open(path, "rb") as fp:
            data = fp.read()
        return data if _valid_image_bytes(data) else None
    except OSError:
        return None


def _image_dimensions(data: bytes) -> Tuple[int, int]:
    """尽量无第三方依赖读取常见图片尺寸；失败返回 (0, 0)。"""
    try:
        if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24:
            return int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
        if data[:3] in (b"GIF",) and len(data) >= 10:
            return int.from_bytes(data[6:8], "little"), int.from_bytes(data[8:10], "little")
        if data.startswith(b"\xff\xd8"):
            i = 2
            sof = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                   0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                while i < len(data) and data[i] == 0xFF:
                    i += 1
                if i >= len(data):
                    break
                marker = data[i]
                i += 1
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    continue
                if i + 2 > len(data):
                    break
                seg_len = int.from_bytes(data[i:i + 2], "big")
                if seg_len < 2 or i + seg_len > len(data):
                    break
                if marker in sof and seg_len >= 7:
                    h = int.from_bytes(data[i + 3:i + 5], "big")
                    w = int.from_bytes(data[i + 5:i + 7], "big")
                    return w, h
                i += seg_len
        if data.startswith(b"RIFF") and data[8:12] == b"WEBP" and len(data) >= 30:
            kind = data[12:16]
            if kind == b"VP8X":
                w = 1 + int.from_bytes(data[24:27], "little")
                h = 1 + int.from_bytes(data[27:30], "little")
                return w, h
    except Exception:
        pass
    return 0, 0


def _cover_filename_rank(name: str) -> int:
    """文件名语义分：仅作为综合评分的一部分，不再单独决定封面。"""
    low = posixpath.basename(name or "").lower()
    if "device_phone_frontcover" in low:
        return 140
    if "phone_frontcover" in low:
        return 130
    if "device_pad_frontcover" in low or "tablet_frontcover" in low:
        return 120
    if "frontcover" in low:
        return 110
    if re.search(r'(?:^|[_\-.])cover(?:[_\-.]|$)', low):
        return 80
    return 0


def _is_explicit_cover_chapter(title: str) -> bool:
    """判断章节标题是否明确表示封面。"""
    t = re.sub(r"\s+", "", str(title or "")).strip().lower()
    return t in ("封面", "封皮", "书封", "封面页", "cover", "frontcover", "front-cover")


def _cover_ratio_points(w: int, h: int) -> int:
    """按常见电子书竖版封面比例评分；横图和极端比例明显降分。"""
    if w <= 0 or h <= 0:
        return -180
    ratio = w / float(h)
    if ratio >= 1.0:
        return -220

    # 典型书封常见在 5:8、2:3、3:4 一带，取最近者。
    targets = (5.0 / 8.0, 2.0 / 3.0, 3.0 / 4.0)
    diff = min(abs(ratio - x) for x in targets)

    if 0.60 <= ratio <= 0.78:
        base = 180
    elif 0.52 <= ratio <= 0.85:
        base = 115
    elif 0.45 <= ratio <= 0.95:
        base = 55
    else:
        base = -100

    if diff <= 0.025:
        base += 70
    elif diff <= 0.055:
        base += 45
    elif diff <= 0.10:
        base += 20
    return base


def _cover_resolution_points(w: int, h: int, byte_len: int) -> int:
    """综合像素面积、最短边与文件体积，抑制 70x101 之类缩略封面。"""
    if w <= 0 or h <= 0:
        return -300
    area = w * h
    if area >= 3000000:
        pts = 360
    elif area >= 1600000:
        pts = 325
    elif area >= 1000000:
        pts = 290
    elif area >= 600000:
        pts = 250
    elif area >= 300000:
        pts = 210
    elif area >= 150000:
        pts = 165
    elif area >= 80000:
        pts = 115
    elif area >= 40000:
        pts = 65
    else:
        pts = 20

    if byte_len >= 700000:
        pts += 60
    elif byte_len >= 300000:
        pts += 50
    elif byte_len >= 150000:
        pts += 38
    elif byte_len >= 70000:
        pts += 25
    elif byte_len >= 25000:
        pts += 10

    # 对肉眼明显属于缩略图的尺寸施加硬惩罚。
    if area < 20000 or min(w, h) < 90:
        pts -= 700
    elif area < 60000 or min(w, h) < 160:
        pts -= 320
    elif w < 280 or h < 380:
        pts -= 120
    return pts


def _first_chapter_image_candidates(ws: Workspace, first_title: str) -> List[Tuple[str, str, int]]:
    """按原 XHTML 顺序返回首章本地图。

    明确为“封面”章节时，首图 index=0 会获得最高语义权重；
    若首章并非封面章，则只保留文件名明确含 cover/frontcover 的候选。
    """
    out: List[Tuple[str, str, int]] = []
    path = ws.chapter_path(1)
    if not os.path.isfile(path):
        return out
    try:
        with open(path, encoding="utf-8") as fp:
            body = fp.read()
    except OSError:
        return out

    srcs = [html.unescape(m.group(2)) for m in re.finditer(
        r'<img\b[^>]*?\bsrc\s*=\s*(["\'])(.*?)\1', body, flags=re.I | re.S)]
    explicit = _is_explicit_cover_chapter(first_title)
    seen = set()
    local_index = 0

    for src in srcs:
        name = posixpath.basename(urllib.parse.urlparse(src).path)
        if not name or name.lower() == "note.png":
            continue
        p = os.path.join(ws.images_dir, name)
        if not os.path.isfile(p) or p in seen:
            continue
        data = _read_local_image(p)
        if not data:
            continue

        low = name.lower()
        named = bool("frontcover" in low or re.search(r'(?:^|[_\-.])cover(?:[_\-.]|$)', low))
        if not explicit and not named:
            continue

        if explicit and local_index == 0:
            label = "封面章节首图"
        elif explicit:
            label = "封面章节第%d张图" % (local_index + 1)
        else:
            label = "首章中的 frontcover/cover 图片"
        out.append((p, label, local_index))
        seen.add(p)
        local_index += 1
    return out


def _best_local_cover(ws: Workspace, first_title: str) -> Optional[Tuple[str, bytes, str]]:
    """v2.2：封面章节首图优先 + 分辨率/比例/命名综合评分。

    规则：
    1) 明确“封面”章节的首张有效本地图获得最高语义加分；
    2) 但若首图只是超小缩略图，会被尺寸硬惩罚压下去；
    3) 其余候选综合比较像素面积、文件体积、竖版书封比例和命名特征；
    4) 不再用“最大正文插图”猜封面。
    """
    # path -> (总分, 语义分, 分辨率分, 比例分, 命名分, 面积, 字节数, label, w, h)
    candidates: Dict[str, Tuple[int, int, int, int, int, int, int, str, int, int]] = {}

    def add(path: str, label: str, semantic: int = 0) -> None:
        name = os.path.basename(path)
        if name.lower() == "note.png":
            return
        data = _read_local_image(path)
        if not data:
            return
        w, h = _image_dimensions(data)
        name_pts = _cover_filename_rank(name)
        res_pts = _cover_resolution_points(w, h, len(data))
        ratio_pts = _cover_ratio_points(w, h)

        # 首图强优先，但只有达到基本清晰度时才给满额语义分。
        if semantic >= 600 and (w < 280 or h < 380 or w * h < 100000):
            semantic = 260

        total = semantic + name_pts + res_pts + ratio_pts
        score = (total, semantic, res_pts, ratio_pts, name_pts,
                 w * h, len(data), label, w, h)
        prev = candidates.get(path)
        if prev is None or score[:7] > prev[:7]:
            candidates[path] = score

    explicit = _is_explicit_cover_chapter(first_title)

    # A. 封面章节：严格按 XHTML 顺序读取，首图最高语义权重。
    for path, label, idx in _first_chapter_image_candidates(ws, first_title):
        if explicit:
            semantic = 620 if idx == 0 else max(360 - idx * 20, 260)
        else:
            semantic = 180
        add(path, label, semantic=semantic)

    # B. 全工作区明确命名的封面资源，作为高可信候选参与综合评分。
    try:
        for name in os.listdir(ws.images_dir):
            name_pts = _cover_filename_rank(name)
            if not name_pts:
                continue
            path = os.path.join(ws.images_dir, name)
            low = name.lower()
            if "device_phone_frontcover" in low:
                label = "微信读书 device_phone_frontcover"
                semantic = 260
            elif "phone_frontcover" in low:
                label = "微信读书 phone_frontcover"
                semantic = 230
            elif "frontcover" in low:
                label = "微信读书 frontcover"
                semantic = 200
            else:
                label = "明确命名的 cover 图片"
                semantic = 120
            add(path, label, semantic=semantic)
    except OSError:
        pass

    if not candidates:
        return None

    path, meta = max(candidates.items(), key=lambda kv: kv[1][:7])
    data = _read_local_image(path)
    if not data:
        return None
    total, semantic, res_pts, ratio_pts, name_pts, area, byte_len, label, w, h = meta
    ratio = (w / float(h)) if h else 0.0
    detail = ("%s；综合分=%d（语义%d/分辨率%d/比例%d/命名%d），"
              "%dx%d，宽高比=%.3f，%.1f KiB" %
              (label, total, semantic, res_pts, ratio_pts, name_pts,
               w, h, ratio, byte_len / 1024.0))
    return path, data, detail


def select_cover_data(client: WeReadClient, ws: Workspace, chapters: List[Chapter],
                      cover_url_raw: str, referer: str) -> Tuple[Optional[bytes], str, str]:
    """选择最终 EPUB 封面。

    v2.2 规则：封面章节首图优先，并综合分辨率、宽高比和封面命名特征；
    只有没有真实 frontcover 时，才退回 Reader/chapterInfos 的详情页封面 URL。
    这样可避免缩略图被误当作 EPUB 主封面。
    """
    first_title = chapters[0].title if chapters else ""
    local = _best_local_cover(ws, first_title)
    if local:
        path, data, label = local
        return data, os.path.basename(path), label

    for candidate_url in _cover_url_variants(cover_url_raw):
        try:
            data = client.request(candidate_url, referer=referer, max_bytes=MAX_IMAGE_BYTES)
            if not _valid_image_bytes(data):
                log.info("  [cover] 官方封面响应不是有效图片，跳过: %s" % candidate_url[:100])
                continue
            return data, candidate_url, "Reader/chapterInfos 官方封面（无原始 frontcover 时回退）"
        except Exception as e:
            log.info("  [cover] 官方封面下载失败，尝试下一候选: %s" % str(e)[:100])
    return None, "", ""


def _named_cover_candidates(ws: Workspace) -> List[Tuple[str, str]]:
    """最后回退只接受文件名明确像封面的图片，绝不再选最大正文插图。"""
    out: List[Tuple[str, str]] = []
    try:
        names = os.listdir(ws.images_dir)
    except OSError:
        return out
    for name in names:
        low = name.lower()
        if name.lower() == "note.png":
            continue
        if "frontcover" not in low and not re.search(r'(?:^|[_\-.])cover(?:[_\-.]|$)', low):
            continue
        p = os.path.join(ws.images_dir, name)
        if _read_local_image(p):
            out.append((p, "工作区中明确命名的封面图片"))
    return out


def _rewrite_cover_page_image(body_text: str, cover_href: str, chapter_title: str) -> Tuple[str, int]:
    """把封面页图片改成最终 cover.*，并强制使用可用页面宽度，避免原始小尺寸样式残留。"""
    if not cover_href:
        return body_text, 0
    target = "../images/" + cover_href
    count = 0

    def _promote_tag(tag: str) -> str:
        # 添加专用 class。
        cm = re.search(r'\bclass\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
        if cm:
            classes = cm.group(2).split()
            if "wr-epub-cover" not in classes:
                repl = 'class=%s%s wr-epub-cover%s' % (cm.group(1), cm.group(2), cm.group(1))
                tag = tag[:cm.start()] + repl + tag[cm.end():]
        else:
            tag = re.sub(r'<img\b', '<img class="wr-epub-cover"', tag, count=1, flags=re.I)

        force = ('display:block !important; width:100% !important; max-width:100% !important; '
                 'height:auto !important; margin:0 auto !important;')
        sm = re.search(r'\bstyle\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
        if sm:
            style = sm.group(2).rstrip().rstrip(';') + '; ' + force
            repl = 'style=%s%s%s' % (sm.group(1), style, sm.group(1))
            tag = tag[:sm.start()] + repl + tag[sm.end():]
        else:
            tag = re.sub(r'<img\b', '<img style="%s"' % force, tag, count=1, flags=re.I)
        return tag

    img_re = re.compile(r'<img\b[^>]*>', flags=re.I | re.S)

    def _rewrite_frontcover_tag(m: "re.Match[str]") -> str:
        nonlocal count
        tag = m.group(0)
        sm = re.search(r'\bsrc\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
        if not sm or "frontcover" not in html.unescape(sm.group(2)).lower():
            return tag
        q = sm.group(1)
        tag = tag[:sm.start()] + 'src=%s%s%s' % (q, target, q) + tag[sm.end():]
        count += 1
        return _promote_tag(tag)

    body_text = img_re.sub(_rewrite_frontcover_tag, body_text)

    # 若章节明确就是“封面”，但原文件名不含 frontcover，则把首个 img 指向最终封面。
    if count == 0 and str(chapter_title).strip() in ("封面", "封皮", "书封"):
        def _rewrite_first(m: "re.Match[str]") -> str:
            nonlocal count
            tag = m.group(0)
            sm = re.search(r'\bsrc\s*=\s*(["\'])(.*?)\1', tag, flags=re.I | re.S)
            if sm:
                q = sm.group(1)
                tag = tag[:sm.start()] + 'src=%s%s%s' % (q, target, q) + tag[sm.end():]
            else:
                tag = re.sub(r'<img\b', '<img src="%s"' % target, tag, count=1, flags=re.I)
            count += 1
            return _promote_tag(tag)
        body_text = img_re.sub(_rewrite_first, body_text, count=1)

    return body_text, count
