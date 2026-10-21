# -*- coding: utf-8 -*-
"""EPUB 底本质量检查：挑精排底本时最关心的几件事（只读、不联网、不改文件）。

- 目录：nav / NCX 里的条目数；
- 封面：manifest 声明了封面图，或有常见的封面文件名；
- 注释：正文里“链接到别处的注码”有多少（epub:type=noteref，或 [1]、①、注1 这类短链接），
  以及没有做成链接的注码有多少；
- 简繁：按正文里简繁独有字形的多少判断；
- 扫描版：正文几乎没有文字、却每章都是图片。

结果是一个小字典，存进书库（downloads.quality，JSON），列表里显示一行摘要，并可按标签筛选。
"""

from __future__ import annotations

import json
import posixpath
import re
import time
import zipfile
from typing import Dict, List, Optional

from .epub_reader import EpubError, _parse_package, _read_entry, _safe_name, _find_cover, open_epub

MAX_SCAN_BYTES = 48 * 1024 * 1024     # 最多读这么多正文
MAX_SCAN_CHAPTERS = 400

# 标签（也用于书库筛选）；顺序即显示顺序
LABEL_TOC, LABEL_NO_TOC = "有目录", "无目录"
LABEL_COVER, LABEL_NO_COVER = "有封面", "无封面"
LABEL_NOTES_LINKED, LABEL_NOTES_PLAIN, LABEL_NO_NOTES = "注释已链接", "注释未链接", "无注释"
LABEL_SIMPLIFIED, LABEL_TRADITIONAL = "简体", "繁体"
LABEL_SCAN = "扫描版"
GOOD_BASE = "适合精排"   # 有目录 + 有封面 + 不是扫描版 + 注释已链接或无注释

FILTER_CHOICES = ("底本不限", GOOD_BASE, LABEL_NOTES_LINKED, LABEL_NOTES_PLAIN, LABEL_NO_TOC,
                  LABEL_SIMPLIFIED, LABEL_TRADITIONAL, LABEL_SCAN, "未检查")

_TAG = re.compile(r"<[^>]+>", re.S)
_ANCHOR = re.compile(r"<a\b([^>]*)>(.*?)</a\s*>", re.S | re.I)
_IMG = re.compile(r"<(?:img|image)\b", re.I)
_NOTE_TEXT = re.compile(r"^\s*(?:\[\s*\d{1,3}\s*\]|［\s*\d{1,3}\s*］|〔\s*\d{1,3}\s*〕|\(\s*\d{1,3}\s*\)|（\s*\d{1,3}\s*）"
                        r"|[①-⑳㉑-㉟㊱-㊿]|注\s*\d{1,3}|\d{1,3}|\*{1,3})\s*$")
_PLAIN_MARKER = re.compile(r"\[\d{1,3}\]|［\d{1,3}］|〔\d{1,3}〕|[①-⑳]")
_CJK = re.compile(r"[一-鿿]")


def _toc_count(archive: zipfile.ZipFile, opf_path: str) -> int:
    """nav 与 NCX 里的目录条目数（取较多的一个）。"""
    import xml.etree.ElementTree as ET
    try:
        package = ET.fromstring(_read_entry(archive, opf_path, limit=4 * 1024 * 1024))
    except (ET.ParseError, EpubError):
        return 0
    opf = "{http://www.idpf.org/2007/opf}"
    base = posixpath.dirname(opf_path)
    nav, ncx = "", ""
    for item in package.iter(opf + "item"):
        path = _safe_name(item.get("href", ""), base)
        if "nav" in (item.get("properties") or "").split():
            nav = path
        if item.get("media-type") == "application/x-dtbncx+xml":
            ncx = path
    counts = [0]
    if nav:
        try:
            raw = _read_entry(archive, nav, limit=4 * 1024 * 1024).decode("utf-8", errors="replace")
            # 只数 <nav epub:type="toc"> 里的链接；没有 toc 标记时数整个 nav 文件
            section = re.search(r"<nav\b[^>]*toc[^>]*>(.*?)</nav>", raw, re.S | re.I)
            counts.append(len(re.findall(r"<a\b[^>]*href", section.group(1) if section else raw, re.I)))
        except EpubError:
            pass
    if ncx:
        try:
            raw = _read_entry(archive, ncx, limit=4 * 1024 * 1024).decode("utf-8", errors="replace")
            counts.append(len(re.findall(r"<navPoint\b", raw)))
        except EpubError:
            pass
    return max(counts)


def _has_declared_cover(archive: zipfile.ZipFile, opf_path: str) -> bool:
    try:
        raw = _read_entry(archive, opf_path, limit=4 * 1024 * 1024).decode("utf-8", errors="replace")
    except EpubError:
        return False
    return bool(re.search(r'properties\s*=\s*"[^"]*cover-image', raw) or
                re.search(r'<meta\b[^>]*name\s*=\s*"cover"', raw))


def analyze_epub(path: str) -> Dict[str, object]:
    """检查一个 EPUB；无法读取时抛 EpubError。"""
    from .language import detect_chinese_variant
    with open_epub(path) as archive:
        _metadata, opf_path, chapters = _parse_package(archive)
        toc = _toc_count(archive, opf_path)
        cover = bool(_find_cover(archive, {}, None)) or _has_declared_cover(archive, opf_path)
        linked = plain = images = cjk = 0
        sample: List[str] = []
        total = 0
        for href, _label in chapters[:MAX_SCAN_CHAPTERS]:
            try:
                size = archive.getinfo(href).file_size
            except KeyError:
                continue
            if total + size > MAX_SCAN_BYTES:
                break
            try:
                raw = _read_entry(archive, href).decode("utf-8", errors="replace")
            except EpubError:
                continue
            total += len(raw)
            images += len(_IMG.findall(raw))
            for attrs, inner in _ANCHOR.findall(raw):
                if "href" not in attrs.lower():
                    continue
                text = _TAG.sub("", inner)
                if "noteref" in attrs.lower() or ("#" in attrs and _NOTE_TEXT.match(text or "")):
                    linked += 1
            text = _TAG.sub("", _ANCHOR.sub(" ", raw))
            plain += len(_PLAIN_MARKER.findall(text))
            cjk += len(_CJK.findall(text))
            if sum(len(part) for part in sample) < 200000:
                sample.append(text[:20000])
    chapters_count = max(1, len(chapters))
    variant = detect_chinese_variant("".join(sample))
    scan = images >= chapters_count * 0.6 and cjk < max(2000, images * 60)
    labels = [LABEL_TOC if toc >= 3 else LABEL_NO_TOC, LABEL_COVER if cover else LABEL_NO_COVER]
    if linked >= 3:
        labels.append(LABEL_NOTES_LINKED)
    elif plain >= 5:
        labels.append(LABEL_NOTES_PLAIN)
    else:
        labels.append(LABEL_NO_NOTES)
    if variant == "zh-Hans":
        labels.append(LABEL_SIMPLIFIED)
    elif variant == "zh-Hant":
        labels.append(LABEL_TRADITIONAL)
    if scan:
        labels.append(LABEL_SCAN)
    if toc >= 3 and cover and not scan and LABEL_NOTES_PLAIN not in labels:
        labels.insert(0, GOOD_BASE)
    return {"labels": labels, "toc": toc, "cover": cover, "notes_linked": linked, "notes_plain": plain,
            "images": images, "chars": cjk, "chapters": len(chapters), "checked_at": int(time.time())}


def dumps(result: Dict[str, object]) -> str:
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def loads(text: str) -> Optional[Dict[str, object]]:
    try:
        value = json.loads(text or "")
    except (TypeError, ValueError):
        return None
    return value if isinstance(value, dict) else None


def summary(text_or_result) -> str:
    """列表里的一行摘要，例：“适合精排 · 简体 · 目录 32 · 注 145”。"""
    result = loads(text_or_result) if isinstance(text_or_result, str) else text_or_result
    if not result:
        return ""
    if result.get("error"):
        return "无法检查"
    labels = list(result.get("labels") or [])
    parts = []
    if GOOD_BASE in labels:
        parts.append(GOOD_BASE)
    for label in (LABEL_SCAN, LABEL_SIMPLIFIED, LABEL_TRADITIONAL):
        if label in labels:
            parts.append(label)
    parts.append("目录 %d" % int(result.get("toc") or 0) if LABEL_TOC in labels else LABEL_NO_TOC)
    if LABEL_NO_COVER in labels:
        parts.append(LABEL_NO_COVER)
    if LABEL_NOTES_LINKED in labels:
        parts.append("注 %d" % int(result.get("notes_linked") or 0))
    elif LABEL_NOTES_PLAIN in labels:
        parts.append(LABEL_NOTES_PLAIN)
    return " · ".join(parts)


def detail_lines(text_or_result) -> List[str]:
    """详情里的逐项说明。"""
    result = loads(text_or_result) if isinstance(text_or_result, str) else text_or_result
    if not result:
        return ["尚未检查"]
    if result.get("error"):
        return ["无法检查：%s" % result.get("error")]
    labels = result.get("labels") or []
    lines = ["目录：%s" % ("%d 条" % result.get("toc") if LABEL_TOC in labels else "没有或少于 3 条"),
             "封面：%s" % ("有" if result.get("cover") else "没有"),
             "注释：%s" % (("已链接 %d 处" % result.get("notes_linked")) if LABEL_NOTES_LINKED in labels else
                         ("有 %d 处注码但未做成链接" % result.get("notes_plain")) if LABEL_NOTES_PLAIN in labels else "未发现"),
             "文字：%s" % ("简体" if LABEL_SIMPLIFIED in labels else "繁体" if LABEL_TRADITIONAL in labels else "未能判断简繁")]
    if LABEL_SCAN in labels:
        lines.append("版式：疑似扫描版 / 图片版（%d 张图、正文约 %d 字）" % (result.get("images"), result.get("chars")))
    if GOOD_BASE in labels:
        lines.append("结论：适合作精排底本")
    return lines


def matches(text: str, wanted: str) -> bool:
    """书库筛选：wanted 是 FILTER_CHOICES 里的一项。"""
    if not wanted or wanted == FILTER_CHOICES[0]:
        return True
    result = loads(text)
    if wanted == "未检查":
        return result is None
    return bool(result) and wanted in (result.get("labels") or [])
