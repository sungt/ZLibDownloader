# -*- coding: utf-8 -*-
"""文件命名模板：{书名}、{作者} 等占位符；“/”表示子文件夹。

规则：
- 模板为空 = 使用网站提供的文件名（与旧版本一致）；
- 每一段路径单独清洗（非法字符、Windows 保留名、长度），不允许 .. 或绝对路径逃出下载目录；
- 元数据缺失时，自动清掉因此留下的空括号和多余分隔符，例如“书名（，2005）”→“书名（2005）”；
- 扩展名由下载接口返回的真实格式决定，模板里不用写。
"""
from __future__ import annotations

import re
from typing import Dict, List, Tuple

from .netutil import sanitize_filename

PLACEHOLDERS = {
    "书名": "title", "作者": "author", "出版社": "publisher", "年份": "year",
    "语言": "language", "格式": "extension", "ID": "id",
}

PRESETS = [
    "",
    "{书名}",
    "{书名} - {作者}",
    "{作者}/{书名}",
    "{作者}/{书名}（{出版社}，{年份}）",
    "{格式}/{书名} - {作者}",
]

PRESET_LABELS = {"": "网站原文件名（默认）"}

_FIELD_RE = re.compile(r"\{([^{}]*)\}")
_MAX_DEPTH = 3          # 最多 3 层子文件夹
_DIR_LENGTH = 60        # 子文件夹名长度上限，给 Windows 260 字符路径留余量
_NAME_LENGTH = 120


def validate_template(template: str) -> str:
    """返回清理后的模板；不合法时抛出 ValueError（说明原因）。"""
    template = str(template or "").strip()
    if not template:
        return ""
    unknown = [name for name in _FIELD_RE.findall(template) if name not in PLACEHOLDERS]
    if unknown:
        raise ValueError("命名模板含未知占位符：%s；可用：%s" % (
            "、".join("{%s}" % name for name in unknown), "、".join("{%s}" % name for name in PLACEHOLDERS)))
    if "{" in _FIELD_RE.sub("", template) or "}" in _FIELD_RE.sub("", template):
        raise ValueError("命名模板的花括号不成对")
    normalized = template.replace("\\", "/")
    if normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized):
        raise ValueError("命名模板不能是绝对路径，只能写下载目录里面的相对位置")
    parts = normalized.split("/")
    if any(part.strip() in ("", ".", "..") for part in parts):
        raise ValueError("命名模板的每一级都不能为空，也不能使用 . 或 ..")
    if len(parts) - 1 > _MAX_DEPTH:
        raise ValueError("命名模板最多 %d 层子文件夹" % _MAX_DEPTH)
    if "{书名}" not in parts[-1] and "{ID}" not in parts[-1]:
        raise ValueError("文件名部分需要包含 {书名} 或 {ID}，否则不同的书会重名")
    return normalized


def book_fields(**values) -> Dict[str, str]:
    fields = {}
    for label, key in PLACEHOLDERS.items():
        value = str(values.get(key) or "").strip()
        if key == "year" and value in ("0", "0000"):
            value = ""
        if key == "extension":
            value = value.lstrip(".").upper()
        fields[label] = value
    return fields


def _tidy(text: str) -> str:
    """清掉缺失元数据留下的空括号与多余分隔符。"""
    pairs = (("（", "）"), ("(", ")"), ("[", "]"), ("【", "】"))
    for _ in range(3):
        for left, right in pairs:
            l, r = re.escape(left), re.escape(right)
            text = re.sub(l + r"[\s，,、;；\-]*" + r, "", text)                    # 空括号
            text = re.sub(l + r"[\s，,、;；]+", left, text)                         # 括号后开头的分隔符
            text = re.sub(r"[\s，,、;；]+" + r, right, text)                        # 括号前结尾的分隔符
        text = re.sub(r"([，,、;；])\s*[，,、;；]+", r"\1", text)                   # 连续分隔符
        text = re.sub(r"(?:^|\s)-\s*(?=$)|^\s*-\s+", "", text)                     # 首尾悬空的连字符
        text = re.sub(r"\s+-\s*$", "", text)
    return re.sub(r"\s{2,}", " ", text).strip(" ，,、;；-_")


def render(template: str, fields: Dict[str, str]) -> Tuple[List[str], str]:
    """按模板生成（子文件夹列表, 文件名主干）；文件名主干不含扩展名。"""
    template = validate_template(template)
    parts = template.split("/")
    rendered = []
    for index, part in enumerate(parts):
        text = _FIELD_RE.sub(lambda m: fields.get(m.group(1), ""), part)
        text = _tidy(text)
        last = index == len(parts) - 1
        fallback = fields.get("ID") or "download" if last else "未知"
        # 段内的斜杠来自元数据本身（如“上/下册”），不能变成额外目录
        text = text.replace("/", "／").replace("\\", "＼")
        rendered.append(sanitize_filename(text, max_length=_NAME_LENGTH if last else _DIR_LENGTH, fallback=fallback)
                        if last else _clean_dir(text, fallback))
    return rendered[:-1], rendered[-1]


def _clean_dir(text: str, fallback: str) -> str:
    """目录名清洗：与文件名规则相同，但不把点号后的部分当扩展名（“M.肯尼迪”保持原样）。"""
    from .netutil import _ILLEGAL_CHARS_RE, _RESERVED_NAMES, _TRAILING_SPACE_DOT_RE
    text = _ILLEGAL_CHARS_RE.sub("_", text).strip()
    text = text[:_DIR_LENGTH]
    text = _TRAILING_SPACE_DOT_RE.sub("", text).strip()
    if not text or text in (".", ".."):
        return fallback
    if text.upper() in _RESERVED_NAMES or text.split(".")[0].upper() in _RESERVED_NAMES:
        text = "_" + text
    return text


def preview(template: str, extension: str = "epub") -> str:
    sample = book_fields(title="中国现代小说史", author="夏志清", publisher="复旦大学出版社", year="2005",
                         language="chinese", extension=extension, id="5719912")
    dirs, stem = render(template, sample)
    return "/".join(dirs + [stem + "." + extension.lower()])
