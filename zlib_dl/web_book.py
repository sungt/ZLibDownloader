# -*- coding: utf-8 -*-
"""网页版书目详情页（/book/{短码}/{slug}）解析。

新后端（2026-11-25 起，响应头 X-Zbackend: v2-02）不再提供图书详情 JSON 接口：
旧路径 `/eapi/book/{id}/{hash}` 对 32 位 termshash 回 `400 Invalid hash`。
但书目页本身信息齐全，而且分两处、都很好取：

1. `<script type="application/ld+json">` 里的 schema.org Book —— 简介、作者、出版社、
   ISBN、页数、出版年、语言、评分（review.reviewRating）、300px 封面都在这里；
2. `bookProperty property_<键>` 区块 —— 出版年 / 版本 / 出版社 / 语言 / 文件（"EPUB, 13.48 MB"）；
3. 下载按钮 `.dlButton` 的 href 是 `/dl/{token}`，比搜索卡片上的 token 更新。

实测：简介只有部分书目有（Sapiens 1354 字，多数用户上传的书是空串），
所以解析结果要允许空值，合并时不能把已有字段覆盖成空。
"""

from __future__ import annotations

import json
import re
from html import unescape
from typing import Any, Dict, List
from urllib.parse import urljoin

from . import config
from .models import normalize_year

_LD_JSON_RE = re.compile(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>',
                         re.IGNORECASE | re.DOTALL)
_PROPERTY_RE = re.compile(
    r"property_(\w+)['\"]>\s*<div[^>]*class=['\"]property_label['\"]>[^<]*</div>\s*"
    r"<(?:div|span)[^>]*class=['\"]property_value[^'\"]*['\"]>([^<]*)<",
    re.IGNORECASE)
_FILE_RE = re.compile(r"property_file['\"]>.*?property_value['\"]>([^<]*)<", re.IGNORECASE | re.DOTALL)
_SIZE_RE = re.compile(r"([\d.]+)\s*([KMGT]?B)\b", re.IGNORECASE)
_SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}


def _text(value: Any) -> str:
    return unescape(str(value or "")).strip()


def _clean_author(name: str) -> str:
    """新后端的作者字段可能被模板包了一层花括号（{范文澜}），去掉。"""
    text = _text(name)
    while len(text) >= 2 and text.startswith("{") and text.endswith("}"):
        text = text[1:-1].strip()
    return text


def parse_size(text: str) -> int:
    """"13.48 MB" → 字节数；认不出返回 0。"""
    match = _SIZE_RE.search(str(text or ""))
    if not match:
        return 0
    try:
        return int(float(match.group(1)) * _SIZE_UNITS.get(match.group(2).upper(), 1))
    except ValueError:
        return 0


def _json_ld_book(html: str) -> Dict[str, Any]:
    """取第一个 @type=Book 的 JSON-LD 块；没有就返回空字典。"""
    for block in _LD_JSON_RE.findall(html or ""):
        try:
            payload = json.loads(block)
        except (ValueError, TypeError):
            continue
        if isinstance(payload, dict) and str(payload.get("@type", "")).lower() == "book":
            return payload
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict) and str(item.get("@type", "")).lower() == "book":
                    return item
    return {}


def _properties(html: str) -> Dict[str, str]:
    return {key.lower(): _text(value) for key, value in _PROPERTY_RE.findall(html or "")}


def _download_token(html: str, *, domain: str) -> str:
    """优先取下载按钮的 href，其次取页内第一个 /dl/ 模板地址。"""
    button = re.search(r'class="[^"]*dlButton[^"]*"[^>]*href="(/dl/[A-Za-z0-9]+)"', html or "")
    if not button:
        button = re.search(r'href="(/dl/[A-Za-z0-9]+)"[^>]*class="[^"]*dlButton', html or "")
    token = button.group(1) if button else ""
    if not token:
        first = re.search(r'href="(/dl/[A-Za-z0-9]+)"', html or "")
        token = first.group(1) if first else ""
    if not token:
        return ""
    return urljoin(domain + "/", token) if domain else token


def parse_book_page(html: str, *, domain: str = "") -> Dict[str, Any]:
    """解析书目页，返回可直接合并进 Book 的字段（空值一律不返回）。"""
    html = html or ""
    data = _json_ld_book(html)
    props = _properties(html)

    publisher = ""
    raw_publisher = data.get("publisher")
    if isinstance(raw_publisher, dict):
        publisher = _text(raw_publisher.get("name"))
    elif raw_publisher:
        publisher = _text(raw_publisher)

    authors: List[str] = []
    raw_author = data.get("author")
    for item in (raw_author if isinstance(raw_author, list) else [raw_author]):
        if isinstance(item, dict):
            name = _clean_author(item.get("name"))
        else:
            name = _clean_author(item)
        if name and name not in authors:
            authors.append(name)

    language = ""
    raw_language = data.get("inLanguage")
    if isinstance(raw_language, dict):
        language = _text(raw_language.get("name"))
    elif raw_language:
        language = _text(raw_language)

    rating = ""
    review = data.get("review") if isinstance(data.get("review"), dict) else {}
    rating_info = review.get("reviewRating") if isinstance(review.get("reviewRating"), dict) else {}
    if rating_info.get("ratingValue"):
        rating = _text(rating_info.get("ratingValue"))

    file_value = props.get("file", "")
    if not file_value:
        match = _FILE_RE.search(html)
        file_value = _text(match.group(1)) if match else ""
    extension = ""
    filesize_string = ""
    parts = [part.strip() for part in re.split(r"[,，]", file_value) if part.strip()]
    if parts and parts[0].upper() in config.SUPPORTED_EXTENSIONS:
        extension = parts[0].lower()
    if len(parts) >= 2:
        filesize_string = parts[-1]

    fields: Dict[str, Any] = {
        "title": _text(data.get("name")),
        "author": " · ".join(authors),
        "description": _text(data.get("description")),
        "publisher": publisher or props.get("publisher", ""),
        "year": normalize_year(data.get("datePublished") or props.get("year", "")),
        "language": language or props.get("language", ""),
        "edition": props.get("edition", ""),
        "isbn": _text(data.get("isbn")),
        "pages": str(data.get("numberOfPages") or props.get("pages", "") or "").strip(),
        "rating": rating,
        "cover": _text(data.get("image")),
        "extension": extension,
        "filesize_string": filesize_string,
        "filesize": parse_size(filesize_string),
        "download_url": _download_token(html, domain=domain),
    }
    # 页数 0、空简介这类“网站没给”的值直接丢掉，交给合并逻辑保留原值。
    if str(fields["pages"]).strip() in ("0", ""):
        fields.pop("pages")
    return {key: value for key, value in fields.items() if str(value).strip() not in ("", "0")}
