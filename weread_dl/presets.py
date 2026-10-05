# -*- coding: utf-8 -*-
"""输出预设（v4.19）：同一份下载结果按不同阅读器的习惯打包。

工作区保存的是“原始正文”（只做了 XML 修复和图片本地化，脚注仍是微信读书原样），
打包时按预设转换，因此保留工作区后换预设重跑一次即可重新打包，无需重下。

  duokan   多看：脚注 → <sup><a class="duokan-footnote">图标</a></sup> + 章末
           <ol class="duokan-footnote-content">（v4.18 及以前的唯一输出形式）
  kindle   Kindle：在多看形式基础上改为 <a epub:type="noteref">[N]</a> +
           <aside epub:type="footnote">，文字角标，Kindle 可弹出注释
  epub3    通用 EPUB3：同 Kindle 的 aside 结构，再加 DPUB-ARIA 角色
           （doc-noteref / doc-footnote / doc-backlink），供 Apple Books、Readest 等
  archive  原样存档：不转换脚注（qqreader-footnote 图标只改为本地 note.png），
           其它保持微信读书原始标记，便于日后自己在 Sigil 里加工

旧版工作区里的章节已经是多看形式；多看转换对它是幂等的，Kindle/EPUB3 照样能转，
只有“原样存档”拿不到原始脚注（打包日志会提示）。
"""

from __future__ import annotations

import re
from typing import Dict, List, Tuple

from .postprocess import convert_numeric_footnotes, replace_reader_builtin_images

PRESET_DUOKAN = "duokan"
PRESET_KINDLE = "kindle"
PRESET_EPUB3 = "epub3"
PRESET_ARCHIVE = "archive"
DEFAULT_PRESET = PRESET_DUOKAN

# key → (界面名称, 输出文件名后缀)
PRESETS: Dict[str, Tuple[str, str]] = {
    PRESET_DUOKAN: ("多看", ""),
    PRESET_KINDLE: ("Kindle", " [Kindle]"),
    PRESET_EPUB3: ("通用 EPUB3", " [EPUB3]"),
    PRESET_ARCHIVE: ("原样存档", " [原样存档]"),
}


def normalize_preset(value: str) -> str:
    """接受 key 或界面名称；无法识别时回到默认（多看）。"""
    v = str(value or "").strip()
    if v in PRESETS:
        return v
    low = v.lower()
    for key, (label, _suffix) in PRESETS.items():
        if v == label or low == key or (label.lower() in low):
            return key
    return DEFAULT_PRESET


def parse_presets(value) -> List[str]:
    """“多看,Kindle” / ["duokan","kindle"] → ["duokan","kindle"]（去重保序；空则默认多看）。"""
    items = value if isinstance(value, (list, tuple)) else str(value or "").replace("，", ",").split(",")
    out: List[str] = []
    for item in items:
        if str(item).strip():
            key = normalize_preset(str(item))
            if key not in out:
                out.append(key)
    return out or [DEFAULT_PRESET]


def join_presets(keys) -> str:
    return ",".join(parse_presets(keys)) if keys else ""


def presets_label(value) -> str:
    """单本预设在表格里的显示：“多看+Kindle”。"""
    if not str(value or "").strip() and not isinstance(value, (list, tuple)):
        return ""
    return "+".join(preset_label(k) for k in parse_presets(value))


def preset_label(key: str) -> str:
    return PRESETS.get(normalize_preset(key), PRESETS[DEFAULT_PRESET])[0]


def preset_suffix(key: str) -> str:
    return PRESETS.get(normalize_preset(key), PRESETS[DEFAULT_PRESET])[1]


# ══════════════════════════════════════════════════════════════════════
# 多看形式（下载时校验用，打包时 duokan/kindle/epub3 的共同起点）
# ══════════════════════════════════════════════════════════════════════
def to_duokan(body: str) -> str:
    """原始正文 → 多看脚注形式。对已经是多看形式的旧工作区章节幂等。"""
    body, note_block = replace_reader_builtin_images(body)
    if note_block:
        body = body.rstrip() + "\n" + note_block
    return convert_numeric_footnotes(body)


_DK_REF_RE = re.compile(
    r'<sup><a epub:type="noteref" class="duokan-footnote" href="#note_(\d+)" id="noteref_(\d+(?:_\d+)?)">'
    r'(.*?)</a></sup>', flags=re.S)
_DK_BLOCK_RE = re.compile(r'<ol class="duokan-footnote-content">(.*?)</ol>', flags=re.S)
_DK_ITEM_RE = re.compile(
    r'<li class="duokan-footnote-item" id="note_(\d+)"><p class="footnote">'
    r'(?:<a href="#noteref_(\d+)">◎</a>|◎)(.*?)</p></li>', flags=re.S)
_LEADING_NUM_RE = re.compile(r"^\s*(\[\d+\])\s*")


def _aside_notes(body: str, aria: bool) -> str:
    """多看形式 → <a epub:type="noteref">[N]</a> + <aside epub:type="footnote">。"""
    markers: Dict[str, str] = {}

    def _ref(m: "re.Match[str]") -> str:
        n, inner = m.group(1), m.group(3)
        text = re.sub(r"<[^>]+>", "", inner).strip()
        marker = text if re.fullmatch(r"\[\d+\]", text or "") else "[%s]" % n
        markers[n] = marker
        role = ' role="doc-noteref"' if aria else ""
        return ('<sup><a class="noteref" epub:type="noteref"%s href="#note_%s" id="noteref_%s">%s</a></sup>'
                % (role, n, m.group(2), marker))

    body = _DK_REF_RE.sub(_ref, body)

    def _block(bm: "re.Match[str]") -> str:
        items = list(_DK_ITEM_RE.finditer(bm.group(1)))
        rest = _DK_ITEM_RE.sub("", bm.group(1)).strip()
        if not items or rest:
            return bm.group(0)          # 结构不认识：原样保留，不冒险
        out: List[str] = []
        for im in items:
            n, back_n, content = im.group(1), im.group(2), im.group(3).strip()
            lead = _LEADING_NUM_RE.match(content)
            if lead:
                marker, content = lead.group(1), content[lead.end():]
            else:
                marker = markers.get(n, "[%s]" % n)
            if not back_n:
                # 正文里没有引用它的角标：做成 aside 会被阅读器隐藏且无处可点，改为普通段落留在章末
                out.append('<p class="footnote" id="note_%s">%s %s</p>' % (n, marker, content))
                continue
            role = ' role="doc-backlink"' if aria else ""
            back = '<a href="#noteref_%s"%s>%s</a>' % (back_n, role, marker)
            role = ' role="doc-footnote"' if aria else ""
            out.append('<aside class="footnote" epub:type="footnote"%s id="note_%s">'
                       '<p class="footnote">%s %s</p></aside>' % (role, n, back, content))
        return "\n".join(out)

    body = _DK_BLOCK_RE.sub(_block, body)
    # aside 脚注在 Kindle / Apple Books 等阅读器里不显示在正文流中（只在点击时弹出），
    # 紧挨着它们的“【注释】”标题会孤零零留在章末，一并去掉。
    return _NOTE_HEAD_BEFORE_ASIDE_RE.sub("", body)


_NOTE_HEAD_BEFORE_ASIDE_RE = re.compile(
    r'<p class="content"><span class="bold">【注释】</span></p>\s*(?=<aside class="footnote")')
_QQ_FOOTNOTE_SRC_RE = re.compile(
    r'(<img\b[^>]*?\bclass="[^"]*qqreader-footnote[^"]*"[^>]*?\bsrc=")[^"]*(")', flags=re.I)
_QQ_FOOTNOTE_SRC_FIRST_RE = re.compile(
    r'(<img\b[^>]*?\bsrc=")[^"]*("[^>]*?\bclass="[^"]*qqreader-footnote[^"]*")', flags=re.I)


def _archive(body: str) -> str:
    """原样存档：只把阅读器内置的脚注图标指向本地 images/note.png（否则是失效链接）。"""
    body = _QQ_FOOTNOTE_SRC_RE.sub(r"\1../images/note.png\2", body)
    return _QQ_FOOTNOTE_SRC_FIRST_RE.sub(r"\1../images/note.png\2", body)


def apply_preset(body: str, preset: str) -> str:
    preset = normalize_preset(preset)
    if preset == PRESET_ARCHIVE:
        return _archive(body)
    body = to_duokan(body)
    if preset == PRESET_KINDLE:
        return _aside_notes(body, aria=False)
    if preset == PRESET_EPUB3:
        return _aside_notes(body, aria=True)
    return body


def looks_converted(body: str) -> bool:
    """章节是否已是多看形式（旧版工作区）。用于原样存档时提示。"""
    return 'class="duokan-footnote' in body


def is_archive(preset: str) -> bool:
    return normalize_preset(preset) == PRESET_ARCHIVE


# ══════════════════════════════════════════════════════════════════════
# 各预设附加 CSS（追加在书籍自带 CSS 之后）
# ══════════════════════════════════════════════════════════════════════
COVER_CSS = """
/* 封面：避免原始 HTML 的小尺寸 width/style 把高清封面缩成小图 */
img.wr-epub-cover {
  display: block !important;
  width: 100% !important;
  max-width: 100% !important;
  height: auto !important;
  margin: 0 auto !important;
  padding: 0 !important;
  border: 0 !important;
}
"""

# 注释样式（参考朱鎔基傳 EPUB 的多看/duokan 写法）。
DUOKAN_FOOTNOTE_CSS = """
/* 脚注：正文上标小图标 */
a.duokan-footnote img { width: 0.8em; height: 0.8em; border: 0; vertical-align: middle; }
sup { font-size: 0.75em; line-height: 0; }
/* 章末注释块 */
ol.duokan-footnote-content {
  clear: both; text-align: left; padding: 5px !important;
  list-style-position: outside; list-style-type: none;
  color: #999; border: 1px dashed #CCC; box-shadow: 5px 5px 2px #CCC;
}
li.duokan-footnote-item { margin: 0.3em 0; }
p.footnote {
  margin: 0; text-indent: 0; font-size: 0.9em; line-height: 1.5em; color: #000;
}
p.footnote a { text-decoration: none; color: #b06a2c; }
"""

ASIDE_FOOTNOTE_CSS = """
/* 脚注：正文上标文字角标 + 章末 aside（Kindle / 通用 EPUB3 阅读器点击弹出） */
sup { font-size: 0.75em; line-height: 0; }
a.noteref { text-decoration: none; }
aside.footnote { margin: 0.4em 0 0 0; }
p.footnote { margin: 0; text-indent: 0; font-size: 0.9em; line-height: 1.5em; text-align: left; }
p.footnote a { text-decoration: none; }
"""

ARCHIVE_CSS = """
/* 原样存档：微信读书阅读器内置的脚注图标（注释全文在 alt 里） */
img.qqreader-footnote { width: 0.8em; height: 0.8em; border: 0; vertical-align: super; }
"""


def preset_css(preset: str) -> str:
    preset = normalize_preset(preset)
    if preset == PRESET_ARCHIVE:
        return COVER_CSS + ARCHIVE_CSS
    if preset in (PRESET_KINDLE, PRESET_EPUB3):
        return COVER_CSS + ASIDE_FOOTNOTE_CSS
    return COVER_CSS + DUOKAN_FOOTNOTE_CSS


def preset_choices() -> List[Tuple[str, str]]:
    """(key, 界面名称)，界面下拉框用。"""
    return [(k, v[0]) for k, v in PRESETS.items()]
