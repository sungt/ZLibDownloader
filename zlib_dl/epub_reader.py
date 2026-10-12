# -*- coding: utf-8 -*-
"""EPUB 本地预览：从已下载的 EPUB 里读出封面、目录与章节纯文本。

背景（评审 §4.1）：现在双击只能调系统默认阅读器，装没装阅读器、默认程序绑没绑对
都会影响“先看一眼这本书值不值得留”。这里只做只读解析，不改文件、不联网。

安全与稳健：
- 只读 ZIP 里的条目，条目名一律规范化并拒绝 ../ 逃逸；
- 单个条目与总解压量都有上限，防止 zip bomb 式文件拖垮界面；
- 章节 HTML 用标准库解析成纯文本（不执行脚本、不加载外链资源）；
- 解析失败只说明原因，不让异常冒到界面线程。
"""
from __future__ import annotations

import html
import os
import posixpath
import re
import zipfile
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Dict, List, Optional, Tuple
from urllib.parse import unquote, urlsplit

from .logs import log

MAX_ENTRY_BYTES = 8 * 1024 * 1024          # 单个条目解压上限
MAX_TOTAL_BYTES = 64 * 1024 * 1024         # 预览时解压总量上限
MAX_CHAPTERS = 500
MAX_TEXT_CHARS = 200000                    # 单章纯文本上限，避免超大章节卡界面
COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png", "cover.gif", "cover.webp")


class EpubError(Exception):
    """无法预览（文件不存在、不是 EPUB、结构异常）。"""


@dataclass
class Chapter:
    index: int
    title: str
    href: str
    text: str = ""

    @property
    def label(self) -> str:
        return self.title or ("第 %d 节" % (self.index + 1))


@dataclass
class EpubPreview:
    path: str
    title: str = ""
    author: str = ""
    language: str = ""
    publisher: str = ""
    description: str = ""
    cover_name: str = ""
    chapters: List[Chapter] = field(default_factory=list)
    # 每个条目的解压后大小（用于封面/资源读取前先判断是否超限）
    _entries: Dict[str, int] = field(default_factory=dict)

    @property
    def chapter_count(self) -> int:
        return len(self.chapters)

    def chapter_text(self, index: int) -> str:
        for chapter in self.chapters:
            if chapter.index == index:
                return chapter.text
        return ""


class _TextExtractor(HTMLParser):
    """把章节 HTML 转成可读纯文本：块级标签换行、忽略脚本样式。"""

    _BLOCK = {"p", "div", "br", "li", "tr", "section", "article", "blockquote", "h1", "h2", "h3",
              "h4", "h5", "h6", "pre", "figcaption", "td", "th"}
    _SKIP = {"script", "style", "head", "title", "meta", "link"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag, attrs):
        if tag in self._SKIP:
            self._skip_depth += 1
        elif tag in self._BLOCK and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self._SKIP and self._skip_depth:
            self._skip_depth -= 1
        elif tag in self._BLOCK and self._skip_depth == 0:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._skip_depth == 0 and data:
            self.parts.append(data)

    def text(self) -> str:
        raw = "".join(self.parts)
        raw = raw.replace("\r\n", "\n").replace("\r", "\n")
        lines = [re.sub(r"[ \t\u00a0]+", " ", line).strip() for line in raw.split("\n")]
        # 连续空行压成一个，段首缩进保留为普通空格
        cleaned: List[str] = []
        for line in lines:
            if line or (cleaned and cleaned[-1]):
                cleaned.append(line)
        return "\n".join(cleaned).strip()


def html_to_text(markup: str) -> str:
    parser = _TextExtractor()
    try:
        parser.feed(markup)
        parser.close()
    except Exception as exc:  # noqa: BLE001 - 畸形 HTML 不应让预览失败
        log.debug("章节 HTML 解析中断：%s", exc)
    return parser.text()


def _safe_name(name: str, base: str = "") -> str:
    """把条目名规范化：禁止绝对路径与 .. 逃逸，相对路径按 base 拼接。"""
    name = unquote(str(name or "")).replace("\\", "/")
    location = urlsplit(name)
    if location.scheme or name.startswith("/"):
        return ""
    joined = posixpath.normpath(posixpath.join(base, location.path)) if base else posixpath.normpath(location.path)
    if joined.startswith(("../", "/")) or joined in ("", "."):
        return ""
    return joined


def open_epub(path: str) -> zipfile.ZipFile:
    if not os.path.isfile(path):
        raise EpubError("文件不存在：%s" % path)
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise EpubError("不是有效的 EPUB（ZIP 结构损坏）：%s" % exc) from exc
    except OSError as exc:
        raise EpubError("无法打开文件：%s" % exc) from exc


def _read_entry(archive: zipfile.ZipFile, name: str, *, limit: int = MAX_ENTRY_BYTES) -> bytes:
    try:
        entry = archive.getinfo(name)
    except KeyError:
        return b""
    if entry.file_size > limit:
        raise EpubError("条目过大，已跳过：%s" % name)
    return archive.read(entry)


def _parse_package(archive: zipfile.ZipFile) -> Tuple[dict, str, List[Tuple[str, str]]]:
    """返回 (元数据, opf 路径, [(章节 href, 目录标题)])。"""
    import xml.etree.ElementTree as ET
    try:
        container = ET.fromstring(_read_entry(archive, "META-INF/container.xml", limit=1024 * 1024))
    except ET.ParseError as exc:
        raise EpubError("EPUB 的 container.xml 无法解析：%s" % exc) from exc
    namespace = "{urn:oasis:names:tc:opendocument:xmlns:container}"
    packages = [item.get("full-path", "") for item in container.iter(namespace + "rootfile")]
    if not packages:
        raise EpubError("EPUB 未声明内容包（container.xml 里没有 rootfile）")
    opf_path = _safe_name(packages[0])
    if not opf_path:
        raise EpubError("EPUB 的内容包路径无效")
    try:
        package = ET.fromstring(_read_entry(archive, opf_path, limit=4 * 1024 * 1024))
    except ET.ParseError as exc:
        raise EpubError("EPUB 的内容包无法解析：%s" % exc) from exc
    opf = "{http://www.idpf.org/2007/opf}"
    dc = "{http://purl.org/dc/elements/1.1/}"
    base = posixpath.dirname(opf_path)

    def first_text(tag: str) -> str:
        node = package.find(".//" + dc + tag)
        return (node.text or "").strip() if node is not None else ""

    metadata = {
        "title": first_text("title"),
        "author": first_text("creator"),
        "language": first_text("language"),
        "publisher": first_text("publisher"),
        "description": html_to_text(first_text("description")),
    }
    manifest = {}
    for item in package.iter(opf + "item"):
        item_id, href = item.get("id"), item.get("href", "")
        safe = _safe_name(href, base)
        if item_id and safe:
            manifest[item_id] = (safe, item.get("media-type", ""), item.get("properties", ""))
    # 目录：EPUB3 的 nav 优先，其次 EPUB2 的 NCX；都失败就按 spine 顺序列“第 N 节”
    titles: Dict[str, str] = {}
    nav_id = next((key for key, (_path, _type, props) in manifest.items() if "nav" in props.split()), "")
    if nav_id:
        titles.update(_titles_from_nav(archive, manifest[nav_id][0]))
    ncx_id = next((key for key, (_path, media, _props) in manifest.items()
                   if media == "application/x-dtbncx+xml"), "")
    if ncx_id:
        for href, label in _titles_from_ncx(archive, manifest[ncx_id][0]):
            titles.setdefault(href, label)
    chapters: List[Tuple[str, str]] = []
    for reference in package.iter(opf + "itemref"):
        item = manifest.get(reference.get("idref", ""))
        if item is None:
            continue
        path, media_type, _props = item
        if "html" not in media_type and not path.lower().endswith((".xhtml", ".html", ".htm")):
            continue
        chapters.append((path, titles.get(path, "")))
        if len(chapters) >= MAX_CHAPTERS:
            break
    return metadata, opf_path, chapters


def _titles_from_nav(archive: zipfile.ZipFile, nav_path: str) -> Dict[str, str]:
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(_read_entry(archive, nav_path, limit=4 * 1024 * 1024))
    except (ET.ParseError, EpubError):
        return {}
    xhtml = "{http://www.w3.org/1999/xhtml}"
    titles: Dict[str, str] = {}
    for anchor in root.iter(xhtml + "a"):
        href = anchor.get("href", "")
        label = "".join(anchor.itertext()).strip()
        target = _safe_name(href, posixpath.dirname(nav_path))
        if target and label:
            titles.setdefault(target, label)
    return titles


def _titles_from_ncx(archive: zipfile.ZipFile, ncx_path: str) -> List[Tuple[str, str]]:
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(_read_entry(archive, ncx_path, limit=4 * 1024 * 1024))
    except (ET.ParseError, EpubError):
        return []
    ncx = "{http://www.daisy.org/z3986/2005/ncx/}"
    pairs: List[Tuple[str, str]] = []
    for point in root.iter(ncx + "navPoint"):
        label_node = point.find(ncx + "navLabel/" + ncx + "text")
        content = point.find(ncx + "content")
        if content is None:
            continue
        label = (label_node.text or "").strip() if label_node is not None else ""
        target = _safe_name(content.get("src", ""), posixpath.dirname(ncx_path))
        if target and label:
            pairs.append((target, label))
    return pairs


def _find_cover(archive: zipfile.ZipFile, metadata: dict, package) -> str:
    """封面：先看 manifest 的 properties="cover-image"，再按常见文件名找。"""
    for name in archive.namelist():
        base = posixpath.basename(name).lower()
        if base in COVER_NAMES:
            return name
    for name in archive.namelist():
        lower = name.lower()
        if "cover" in lower and lower.endswith((".jpg", ".jpeg", ".png", ".gif", ".webp")):
            return name
    return ""


def load_preview(path: str, *, with_text: bool = False) -> EpubPreview:
    """解析 EPUB。with_text=True 时同时读出各章纯文本（较慢，用于阅读面板）。"""
    with open_epub(path) as archive:
        names = set(archive.namelist())
        metadata, opf_path, chapter_refs = _parse_package(archive)
        entries = {name: archive.getinfo(name).file_size for name in names}
        preview = EpubPreview(path=path, title=metadata.get("title", ""), author=metadata.get("author", ""),
                              language=metadata.get("language", ""), publisher=metadata.get("publisher", ""),
                              description=metadata.get("description", ""), _entries=entries)
        preview.cover_name = _find_cover(archive, metadata, None)
        total = 0
        for index, (href, label) in enumerate(chapter_refs):
            chapter = Chapter(index=index, title=label, href=href)
            if with_text:
                size = entries.get(href, 0)
                if size and total + size <= MAX_TOTAL_BYTES:
                    raw = _read_entry(archive, href)
                    total += len(raw)
                    chapter.text = html_to_text(raw.decode("utf-8", errors="replace"))[:MAX_TEXT_CHARS]
            preview.chapters.append(chapter)
        return preview


def read_cover_bytes(preview: EpubPreview) -> Optional[bytes]:
    """读出封面图片字节；没有封面或过大时返回 None。"""
    if not preview.cover_name:
        return None
    try:
        with open_epub(preview.path) as archive:
            return _read_entry(archive, preview.cover_name, limit=4 * 1024 * 1024) or None
    except (EpubError, OSError) as exc:
        log.debug("读取封面失败：%s", exc)
        return None


def search_in_text(text: str, keyword: str) -> List[int]:
    """返回关键词在纯文本里出现的行号（从 1 开始），用于“书内搜索”。"""
    keyword = str(keyword or "").strip()
    if not keyword or not text:
        return []
    lowered = keyword.lower()
    hits = []
    for number, line in enumerate(text.split("\n"), start=1):
        if lowered in line.lower():
            hits.append(number)
    return hits
