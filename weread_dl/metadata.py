# -*- coding: utf-8 -*-
"""书籍元数据（v4.19）：从 Reader 页 bookInfo 提取出版社、ISBN、简介、出版时间、译者等，写进 OPF。

bookInfo 字段（2026-10 实测，《帝王总统》）：
  title / author / translator / publisher / isbn / intro / publishTime("2025-06-01 00:00:00")
  category("政治军事-政治") / categories[{title}] / isTraditionalChinese / beginningChapterUid
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class BookMetadata:
    title: str
    author: str = ""
    translator: str = ""
    publisher: str = ""
    isbn: str = ""
    intro: str = ""
    publish_date: str = ""            # YYYY-MM-DD / YYYY-MM / YYYY
    subjects: List[str] = field(default_factory=list)
    language: str = "zh-CN"
    start_chapter_uid: str = ""       # 微信读书“从这里开始阅读”的章节（正文起点）

    @classmethod
    def from_book_info(cls, info: Optional[Dict[str, Any]], title: str = "", author: str = "") -> "BookMetadata":
        info = info or {}
        subjects: List[str] = []
        for cat in info.get("categories") or []:
            name = _clean(cat.get("title") if isinstance(cat, dict) else "")
            if name and name not in subjects:
                subjects.append(name)
        if not subjects and _clean(info.get("category")):
            subjects.append(_clean(info.get("category")))
        start = info.get("beginningChapterUid")
        return cls(
            title=_clean(title) or _clean(info.get("title")),
            author=_clean(author) or _clean(info.get("author")),
            translator=_clean(info.get("translator")),
            publisher=_clean(info.get("publisher")),
            isbn=normalize_isbn(info.get("isbn")),
            intro=_clean_intro(info.get("intro")),
            publish_date=normalize_date(info.get("publishTime")),
            subjects=subjects,
            language="zh-TW" if info.get("isTraditionalChinese") else "zh-CN",
            start_chapter_uid=str(start) if start not in (None, "", 0, "0") else "",
        )

    def summary(self) -> str:
        """日志用一行摘要（只列出有值的字段）。"""
        parts = []
        if self.translator:
            parts.append("译者 %s" % self.translator)
        if self.publisher:
            parts.append(self.publisher)
        if self.publish_date:
            parts.append(self.publish_date)
        if self.isbn:
            parts.append("ISBN %s" % self.isbn)
        if self.intro:
            parts.append("简介 %d 字" % len(self.intro))
        return " / ".join(parts)

    def to_dict(self) -> Dict[str, Any]:
        return {"title": self.title, "author": self.author, "translator": self.translator,
                "publisher": self.publisher, "isbn": self.isbn, "intro": self.intro,
                "publishDate": self.publish_date, "subjects": list(self.subjects),
                "language": self.language}


# XML 1.0 不允许的控制字符（Word 软回车 \x0b、退格 \x08 等）；混进 OPF 会让整个 OPF 无法解析。
_XML_INVALID_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


def strip_xml_invalid(text: str, repl: str = "") -> str:
    return _XML_INVALID_RE.sub(repl, text or "")


def _clean(value: Any) -> str:
    return re.sub(r"\s+", " ", strip_xml_invalid(str(value or ""))).strip()


def _clean_intro(value: Any) -> str:
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x0b", "\n")
    text = strip_xml_invalid(text)
    lines = [re.sub(r"[ \t　]+", " ", ln).strip() for ln in text.split("\n")]
    return "\n".join(ln for ln in lines if ln)


def normalize_isbn(value: Any) -> str:
    """只接受 10 位或 13 位 ISBN（去掉连字符/空格），其它返回空串。"""
    raw = re.sub(r"[\s-]", "", str(value or "")).upper()
    if re.fullmatch(r"97[89]\d{10}", raw) or re.fullmatch(r"\d{9}[\dX]", raw):
        return raw
    return ""


def normalize_date(value: Any) -> str:
    """'2025-06-01 00:00:00' → '2025-06-01'；也接受 2025-06 / 2025 / 2025/6/1。"""
    text = str(value or "").strip()
    m = re.match(r"^(\d{4})(?:[-/.](\d{1,2})(?:[-/.](\d{1,2}))?)?", text)
    if not m:
        return ""
    year, month, day = m.group(1), m.group(2), m.group(3)
    if not (1000 <= int(year) <= 2999):
        return ""
    if month and 1 <= int(month) <= 12:
        if day and 1 <= int(day) <= 31:
            return "%s-%02d-%02d" % (year, int(month), int(day))
        return "%s-%02d" % (year, int(month))
    return year


def opf_metadata_xml(meta: BookMetadata, book_uuid: str, book_url: str, modified: str,
                     cover: bool) -> str:
    """生成 <metadata> 内部各行（EPUB3 写法，角色用 refines + MARC relators）。"""
    x = lambda v: html.escape(strip_xml_invalid(v), quote=True)  # noqa: E731
    lines = [
        '<dc:identifier id="bookid">%s</dc:identifier>' % x(book_uuid),
        "<dc:title>%s</dc:title>" % x(meta.title),
    ]
    if meta.author:
        lines.append('<dc:creator id="creator">%s</dc:creator>' % x(meta.author))
        lines.append('<meta refines="#creator" property="role" scheme="marc:relators">aut</meta>')
    if meta.translator:
        lines.append('<dc:contributor id="translator">%s</dc:contributor>' % x(meta.translator))
        lines.append('<meta refines="#translator" property="role" scheme="marc:relators">trl</meta>')
    lines.append("<dc:language>%s</dc:language>" % x(meta.language or "zh-CN"))
    if meta.publisher:
        lines.append("<dc:publisher>%s</dc:publisher>" % x(meta.publisher))
    if meta.publish_date:
        lines.append("<dc:date>%s</dc:date>" % x(meta.publish_date))
    if meta.isbn:
        lines.append('<dc:identifier id="isbn">urn:isbn:%s</dc:identifier>' % x(meta.isbn))
        lines.append('<meta refines="#isbn" property="identifier-type" scheme="onix:codelist5">%s</meta>'
                     % ("15" if len(meta.isbn) == 13 else "02"))
    for subject in meta.subjects:
        lines.append("<dc:subject>%s</dc:subject>" % x(subject))
    if meta.intro:
        lines.append("<dc:description>%s</dc:description>" % x(meta.intro))
    lines.append("<dc:source>%s</dc:source>" % x(book_url))
    if cover:
        lines.append('<meta name="cover" content="cover-image"/>')
    lines.append('<meta property="dcterms:modified">%s</meta>' % x(modified))
    return "\n".join("    " + ln for ln in lines) + "\n"
