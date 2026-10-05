# -*- coding: utf-8 -*-
"""章节后处理：CSS font-size:0 修复、正文完整性判定、多 body 合并、属性/实体修复、脚注转换。"""

from __future__ import annotations

import html
import re
from typing import Dict, List, Tuple


from typing import TYPE_CHECKING

from .logs import log
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from .reader import Chapter

# CSS font-size:0 安全处理（v1.5）
#
# 旧版使用正则 `font-size\s*:\s*0...` 直接删除，存在两个问题：
# 1) 会把合法的 0.75em / 0.9em 等误识别为 0；
# 2) font-size:0 有时是 inline-block 消缝等正常布局技巧，不能一刀切删除。
#
# 新版只识别“数值确实为 0”的声明，并采用保守策略：
# - 明显属于正文/章节文本容器，且没有子元素字号恢复规则时：改为 1em；
# - 布局/图标/伪元素用途，或存在后代非零字号规则时：原样保留。
_FONT_SIZE_DECL_RE = re.compile(
    r"(?P<prefix>\bfont-size\s*:\s*)(?P<value>[^;{}]+)(?P<semi>;?)",
    flags=re.I,
)
_ZERO_FONT_SIZE_VALUE_RE = re.compile(
    r"^\s*[+-]?0+(?:\.0+)?(?:px|pt|pc|in|cm|mm|q|em|rem|ex|ch|vw|vh|vmin|vmax|%|lh|rlh)?"
    r"\s*(?:!important\s*)?$",
    flags=re.I,
)
_CSS_SIMPLE_BLOCK_RE = re.compile(r"(?P<selectors>[^{}]+)\{(?P<body>[^{}]*)\}", flags=re.S)
_CSS_LAYOUT_HINT_RE = re.compile(
    r"(?:^|[-_#.])(?:icon|ico|spacer|gap|clear|clearfix|hidden|mask|placeholder|bullet|dot|"
    r"separator|sep|toolbar|button|btn|svg|image|img|figure|cover|logo)(?:$|[-_:#.])",
    flags=re.I,
)
_CSS_TEXT_HINT_RE = re.compile(
    r"(?:content|chapter|reader|text|paragraph|para|article|body|book|main|page|正文)",
    flags=re.I,
)


def _is_exact_zero_font_size(value: str) -> bool:
    """只把 0 / 0px / 0.0em 等判定为零；0.75em、0.9em 必须保留。"""
    return bool(_ZERO_FONT_SIZE_VALUE_RE.fullmatch(value or ""))


def _has_nonzero_font_size(body: str) -> bool:
    for m in _FONT_SIZE_DECL_RE.finditer(body):
        if not _is_exact_zero_font_size(m.group("value")):
            return True
    return False


def _selector_has_descendant_font_restore(css: str, selector_text: str) -> bool:
    """检测 `.wrapper {font-size:0}` + `.wrapper span {font-size:1em}` 这类正常消缝写法。"""
    anchors = re.findall(r"[.#][A-Za-z0-9_-]+", selector_text)
    if not anchors:
        return False
    # 优先最后一个 class/id，它通常最能代表当前容器。
    anchor = anchors[-1]
    base = " ".join(selector_text.split())
    for bm in _CSS_SIMPLE_BLOCK_RE.finditer(css):
        other_sel = " ".join(bm.group("selectors").split())
        if other_sel == base or anchor not in other_sel:
            continue
        # 必须看起来是后代/子元素规则，而不是完全无关的同名片段。
        if not re.search(re.escape(anchor) + r"(?:\s+|\s*[>+~]\s*)", other_sel):
            continue
        if _has_nonzero_font_size(bm.group("body")):
            return True
    return False


def _font_zero_risk(selector_text: str, body: str, css: str) -> tuple[bool, str]:
    sel = " ".join(selector_text.split())
    low = sel.lower()

    # 伪元素、图标、占位/分隔类通常故意使用 0，不动。
    if "::before" in low or "::after" in low or _CSS_LAYOUT_HINT_RE.search(low):
        return False, "布局/图标用途"

    # 常见 inline-block / flex / grid 容器可能用 0 消除空隙；保守保留。
    if re.search(r"\bdisplay\s*:\s*(?:inline-block|inline-flex|flex|grid)\b", body, flags=re.I):
        return False, "布局容器"
    if re.search(r"\b(?:width|height)\s*:\s*0(?:px|em|rem|%)?\b", body, flags=re.I):
        return False, "零尺寸辅助元素"

    # 如果有后代元素重新设置了非零字号，这是典型的父级 font-size:0 消缝技巧。
    if _selector_has_descendant_font_restore(css, selector_text):
        return False, "检测到后代字号恢复规则"

    # 明确文本标签，或类/id 名称带正文语义，才视为高风险。
    if re.search(r"(?:^|[,\s>+~])(?:html|body|p|article|section|main|blockquote|li|td|th)(?=[.#:\[\s>+~,]|$)", low):
        return True, "文本元素可能被整体隐藏"
    if _CSS_TEXT_HINT_RE.search(low):
        return True, "正文/章节容器可能被整体隐藏"

    return False, "用途不明确，按保守策略保留"


def sanitize_book_css(css: str) -> str:
    """保守修复真正危险的 font-size:0；不再全局删除。"""
    if not css or "font-size" not in css.lower():
        return css

    fixed: List[Tuple[str, str]] = []
    kept: List[Tuple[str, str]] = []

    def _block_repl(bm: "re.Match[str]") -> str:
        selectors = bm.group("selectors")
        body = bm.group("body")
        if not any(_is_exact_zero_font_size(m.group("value")) for m in _FONT_SIZE_DECL_RE.finditer(body)):
            return bm.group(0)

        risk, reason = _font_zero_risk(selectors, body, css)
        short_sel = " ".join(selectors.split())[:160]
        if not risk:
            kept.append((short_sel, reason))
            return bm.group(0)

        def _decl_repl(dm: "re.Match[str]") -> str:
            value = dm.group("value")
            if not _is_exact_zero_font_size(value):
                return dm.group(0)
            important = " !important" if "!important" in value.lower() else ""
            return dm.group("prefix") + "1em" + important + dm.group("semi")

        fixed.append((short_sel, reason))
        return selectors + "{" + _FONT_SIZE_DECL_RE.sub(_decl_repl, body) + "}"

    cleaned = _CSS_SIMPLE_BLOCK_RE.sub(_block_repl, css)

    if fixed or kept:
        log.info("      [css] font-size:0 保守检查：修复 %d 处，保留 %d 处" % (len(fixed), len(kept)))
        for sel, reason in fixed[:8]:
            log.info("        [修复] %s -> 1em（%s）" % (sel, reason))
        if len(fixed) > 8:
            log.info("        [修复] 其余 %d 处省略" % (len(fixed) - 8))
        for sel, reason in kept[:8]:
            log.info("        [保留] %s（%s）" % (sel, reason))
        if len(kept) > 8:
            log.info("        [保留] 其余 %d 处省略" % (len(kept) - 8))

    return cleaned


# ── 章节正文完整性检测（v2.5）────────────────────────────────────────────
# 微信读书偶发会返回“MD5 正确、可正常解码，但正文实际只有标题”的短响应。
# 旧版 checkpoint 只校验 uid / length / sha256，因此这种残缺章一旦落盘，
# 后续续传还会一直命中 checkpoint，导致残缺内容被永久保留。
# v2.4 使用 chapterInfos.wordCount + 可见正文字符数做二次语义校验。
_BODY_SCRIPT_STYLE_RE = re.compile(r"<(?:script|style)\b[^>]*>.*?</(?:script|style)>", re.I | re.S)
_BODY_TAG_RE = re.compile(r"<[^>]+>", re.S)
_BODY_IMG_RE = re.compile(r"<img\b", re.I)
# 内容图片：排除脚注角标图标（qqreader-footnote / note.png），它们不代表章节有内容。
_CONTENT_IMG_RE = re.compile(
    r"<img\b(?![^>]*(?:qqreader-footnote|duokan-footnote|/note\.png))[^>]*>", re.I)


def _normalize_visible_text(text: str) -> str:
    """去掉标签/脚本/空白，得到用于完整性判断的可见文本。"""
    text = _BODY_SCRIPT_STYLE_RE.sub(" ", text or "")
    text = _BODY_TAG_RE.sub(" ", text)
    text = html.unescape(text)
    # 去掉普通空白、全角空格、零宽字符；标点保留（wordCount 本身也只是近似值）。
    return re.sub(r"[\s\u3000\u200b\ufeff]+", "", text)


def chapter_body_quality(chapter: Chapter, body: str) -> Tuple[bool, int, int, str]:
    """判断章节正文是否足够完整。

    v2.5 在 v2.4 的长度校验上加入两类结构例外：
    1) 封面页：本来就可能只有极少文字 + 图片；
    2) 父级标题页：目录下一条 level 更深时，当前条目可能合法地只有文章总标题。

    真正的叶子章节若 wordCount 较大、却只剩标题，仍会判为失败并重试。
    """
    expected = max(0, int(chapter.words or 0))
    visible_text = _normalize_visible_text(body)
    visible = len(visible_text)
    img_count = len(_BODY_IMG_RE.findall(body or ""))

    title_text = _normalize_visible_text(chapter.title or "")
    residual = visible_text
    if title_text:
        residual = residual.replace(title_text, "", 1)

    if (chapter.title or "").strip() in ("封面", "封皮", "书封"):
        if img_count >= 1 or visible >= 1:
            return True, visible, expected, "封面页"

    if expected <= 0:
        return True, visible, expected, "目录结构章（wordCount=0）"

    # 父级条目允许是纯标题壳；真正正文通常位于其子节。
    if bool(getattr(chapter, "has_children", False)) and len(residual) <= 48:
        return True, visible, expected, "父级标题页（正文在子节）"

    # 极短且以图片为主的章节允许通过（如扉页、图版页、“文前”插图页）。
    # v4.16.1：图片计数修复后才真正生效；须放在“只有标题”判断之前，
    # 否则“标题 + 一张图 + 图注”的图版页仍会被误判为残缺。
    # v4.18.7：去掉“至少 4 个可见字”的要求——纯图片页（如《罪与罚》文前：
    # 目录标 1 字、正文 5 张图 0 字）图片本身就是内容；脚注角标不算内容图片。
    content_imgs = len(_CONTENT_IMG_RE.findall(body or ""))
    if content_imgs >= 1 and expected <= 180:
        return True, visible, expected, "短图文章（%d 图）" % content_imgs

    # 明显只有章节标题（或标题外只剩少量标点/页码）。
    if expected >= 50 and len(residual) <= 18:
        return False, visible, expected, "正文几乎只有章节标题"

    # 对极短章节不再强制至少 48 字；v2.4 的硬下限会把 7 字、20 字一类
    # 合法短页误报。长章仍采用约 12% 的保守完整性底线。
    # v4.18.7：底线不超过目录标注字数本身（目录标 1 字时不能要求至少 8 字）。
    # v4.18.9：极短章再放宽到“目录字数的一半”。目录 wordCount 只是近似值，
    # 常把标题等也算进去：《帝王总统》“致词”目录标 7 字，正文实为“致亚历山德拉”6 字，
    # 旧底线 min(7, 8)=7 判为残缺，4 次重试结果都一样，整本书因此失败。
    # 目录 ≥16 字时 ceil(expected/2) ≥ 8，底线与旧版完全相同，长章不受影响。
    min_visible = min(expected, max(8, min(1000, int(expected * 0.12))), (expected + 1) // 2)

    if visible < min_visible:
        ratio = (visible / expected) if expected else 1.0
        return False, visible, expected, (
            "可见正文过短：%d 字，目录标注 %d 字（%.1f%%，最低需约 %d 字）"
            % (visible, expected, ratio * 100.0, min_visible)
        )

    return True, visible, expected, "正文长度正常"


def extract_body(source: str) -> str:
    """提取并合并解码结果中的全部 <body>。

    v2.5 关键修复：微信读书部分 EPUB 章节会把多个 XHTML 文档串接在同一次
    e_0/e_1/e_3 解码结果里。第一个 <body> 往往只有文章/章节标题，真正正文在
    第二个、第三个甚至更多 <body> 中。旧版只取第一个 body，因此稳定地产生
    “只有标题没有正文”，无论重试多少次结果都一样。
    """
    source = source or ""
    bodies = [m.group(1).strip() for m in re.finditer(
        r"<body\b[^>]*>(.*?)</body\s*>", source, flags=re.I | re.S)]
    bodies = [b for b in bodies if b]
    if bodies:
        return "\n".join(bodies)

    # 容错：极少数响应的最后一个 body 可能没有闭合标签。
    opens = list(re.finditer(r"<body\b[^>]*>", source, flags=re.I | re.S))
    if opens:
        return source[opens[0].end():].strip()

    # 若本来就不是完整 XHTML 包裹，则保留原片段，但去掉常见 XML/DOCTYPE 壳。
    source = re.sub(r"<\?xml[^>]*\?>", "", source, flags=re.I)
    source = re.sub(r"<!DOCTYPE[^>]*>", "", source, flags=re.I | re.S)
    return source.strip()


def body_fragment_count(source: str) -> int:
    """统计解码结果中完整 <body> 的数量，仅用于诊断日志。"""
    return len(re.findall(r"<body\b[^>]*>.*?</body\s*>", source or "", flags=re.I | re.S))


# 微信读书部分章节的 <img> 标签含重复属性（如 data-w="720px" ... data-w="720px"），
# XML 不允许同名属性，会导致整章 not well-formed。逐标签去重（保留首个出现的值）。
_TAG_RE = re.compile(r"<[a-zA-Z][^<>]*>")
_ATTR_RE = re.compile(r'([\w:-]+)\s*=\s*("[^"]*"|\'[^\']*\')')


def dedup_tag_attributes(xhtml: str) -> str:
    def _fix(m: "re.Match[str]") -> str:
        tag = m.group(0)
        seen = set()
        out = []
        last = 0
        for am in _ATTR_RE.finditer(tag):
            out.append(tag[last:am.start()])
            name = am.group(1).lower()
            if name not in seen:
                seen.add(name)
                out.append(am.group(0))
            last = am.end()
        out.append(tag[last:])
        return "".join(out)
    return _TAG_RE.sub(_fix, xhtml)


# 微信读书正文含 HTML 命名实体（如 &nbsp; &mdash;），但 XHTML/XML 只预定义
# 5 个（amp/lt/gt/quot/apos），其余都是 undefined entity 导致整章解析失败。
# 把所有未定义命名实体转成对应 Unicode 字符（数字实体 &#NNN; 本就合法，不动）。
_XML_PREDEFINED = {"amp", "lt", "gt", "quot", "apos"}
_ENTITY_RE = re.compile(r"&([a-zA-Z][a-zA-Z0-9]*);")


def fix_undefined_entities(xhtml: str) -> str:
    def _rep(m: "re.Match[str]") -> str:
        name = m.group(1)
        if name in _XML_PREDEFINED:
            return m.group(0)
        ch = html.unescape("&%s;" % name)
        # html.unescape 认不出就原样保留（理论上不该发生）
        return ch if ch != "&%s;" % name else m.group(0)
    return _ENTITY_RE.sub(_rep, xhtml)


# 微信读书阅读器内置脚注图标（<img class="qqreader-footnote" src="../Images/note.png">）。
# 这是阅读器 UI 资源而非书籍内容，不在章节 tar 包里，直接引用会产生失效链接。
# 替换为内联 data URI 小图标（一个 1x1 透明点 + CSS 上标样式由 class 控制），
# 既消除失效引用，又不增加 EPUB 文件数。
# 用户提供的脚注图标（note_icon.png，48x48 棕色圆形"注"字），base64 内联。
# base64 只含 [A-Za-z0-9+/=]，在 XML 属性值里完全安全（不像 SVG 含 < > '）。
_FOOTNOTE_IMG_RE = re.compile(
    r'<img([^>]*?\bclass="[^"]*qqreader-footnote[^"]*"[^>]*?)\bsrc="[^"]*"((?:(?!/?>)[^>])*)/?>',
    flags=re.I)


def replace_reader_builtin_images(xhtml: str) -> str:
    """把微信读书的脚注 <img> 转成参考书（朱鎔基傳）的双向跳转注释。

    微信读书形态:  <img alt="注释全文" class="qqreader-footnote" src="../Images/note.png"/>
                   （注释内容在 alt 属性里，章末没有注释列表）
    目标形态（多看/参考书风格）:
      正文: <sup><a epub:type="noteref" class="duokan-footnote"
                  href="#note_N" id="noteref_N"><img src="..."/></a></sup>
      章末: <ol class="duokan-footnote-content">
              <li class="duokan-footnote-item" id="note_N">
                <p class="footnote"><a href="#noteref_N">◎</a>注释全文</p></li>
            </ol>
    返回 (转换后 xhtml, 章末注释块 HTML 或 "")。
    """
    notes: List[Tuple[int, str]] = []
    # v4.20：编号避开本章已有的 note_N / noteref_N（以前可能与原书 id 重复）
    taken = {int(x) for x in re.findall(r'\bid=["\'](?:note|noteref)_(\d+)["\']', xhtml)}
    counter = [0]

    def _next_n() -> int:
        counter[0] += 1
        while counter[0] in taken:
            counter[0] += 1
        return counter[0]

    def _rep(m: "re.Match[str]") -> str:
        tag = m.group(0)
        attrs = {am.group(1).lower(): am.group(2)[1:-1] for am in _ATTR_RE.finditer(tag)}
        if "qqreader-footnote" not in attrs.get("class", "").split():
            return tag
        # v4.20：属性顺序、单双引号都不影响识别（以前要求 class 写在 src 前面）
        note_text = html.unescape(attrs.get("alt", "")).strip()
        n = _next_n()
        notes.append((n, note_text))
        return (
            '<sup><a epub:type="noteref" class="duokan-footnote" '
            'href="#note_%d" id="noteref_%d">'
            '<img alt="" src="../images/note.png"/></a></sup>'
            % (n, n))

    body = re.sub(r"<img\b[^>]*>", _rep, xhtml, flags=re.I)

    if not notes:
        return body, ""
    items = "\n".join(
        '  <li class="duokan-footnote-item" id="note_%d">'
        '<p class="footnote"><a href="#noteref_%d">◎</a>%s</p></li>'
        % (i, i, html.escape(t))
        for i, t in notes)
    return body, '<ol class="duokan-footnote-content">\n%s\n</ol>' % items


# ── 第二种注释形态：数字编号注释 ──
#   正文引用: <a href="#{note_hash}" id="{ref_hash}"><span class="text-sup">[7]</span></a>
#   章末定义: <p class="content"><a href="#{ref_hash}" id="{note_hash}"><span class="">[7]</span></a> 注释全文</p>
#   章末还有 <p class="content"><span class="bold">【注释】</span></p> 标题段。
# 两者通过 32 位 hash 互指（正文 href→章末 id，章末 href→正文 id）。
# 转成与上面一致的 noteref_N ↔ note_N 标准双向结构。
_NUM_NOTEREF_RE = re.compile(
    r'<a href="#([0-9a-f]{32})" id="([0-9a-f]{32})">'
    r'<span class="text-sup">\[(\d+)\]</span></a>')
_NUM_NOTEDEF_RE = re.compile(
    r'<p class="content"><a href="#([0-9a-f]{32})" id="([0-9a-f]{32})">'
    r'<span class="[^"]*">\[(\d+)\]</span></a>\s?(.*?)</p>',
    flags=re.S)
_NUM_NOTEHEAD_RE = re.compile(
    r'<p class="content"><span class="bold">【注释】</span></p>')


def convert_numeric_footnotes(xhtml: str) -> str:
    """把数字编号注释转成标准 noteref_N ↔ note_N。无此形态则原样返回。

    v4.16.1 修正：
    1) N 改为本章内唯一的递增序号（按正文引用出现顺序），不再直接用原注号。
       多个 <body> 合并后各段注号都从 [1] 开始时，旧版会产生重复 id；
       显示的 [7] 等原注号保持不变。若本章已有 qqreader-footnote 转换出的
       note_1…note_k，则从 k+1 起编，互不冲突。
    2) <ol class="duokan-footnote-content"> 只包住连续的注释条目，并保证成对闭合。
       旧版在没有【注释】标题时会只写 </ol> 不写 <ol>，导致整章 XML 不合法；
       有标题时则闭合到全章最后一个 </li>，可能把无关列表也包进去。
    3) 正文引用找不到章末定义时保留原样；章末定义没有正文引用时不生成回链，
       避免产生指向不存在锚点的链接。
    """
    if "text-sup" not in xhtml:
        return xhtml

    # ① 收集章末定义: note_hash → (原注号, 内容)
    defs: Dict[str, Tuple[str, str]] = {}
    for m in _NUM_NOTEDEF_RE.finditer(xhtml):
        _ref_hash, note_hash, num, content = m.groups()
        defs[note_hash] = (num, content.strip())

    if not defs:
        return xhtml

    used = [int(x) for x in re.findall(r'\bid="(?:note|noteref)_(\d+)"', xhtml)]
    next_seq = [max(used) if used else 0]
    seq_of: Dict[str, int] = {}

    def _seq(note_hash: str) -> int:
        if note_hash not in seq_of:
            next_seq[0] += 1
            seq_of[note_hash] = next_seq[0]
        return seq_of[note_hash]

    # ② 替换正文引用（按出现顺序编号）
    referenced = set()

    ref_count: Dict[str, int] = {}

    def _rep_ref(m: "re.Match[str]") -> str:
        note_hash, _ref_hash, num = m.groups()
        if note_hash not in defs:
            return m.group(0)
        n = _seq(note_hash)
        referenced.add(note_hash)
        # v4.20：同一条注被正文引用多次时，第二处起 id 加后缀，避免重复 id（epubcheck 报错）
        ref_count[note_hash] = ref_count.get(note_hash, 0) + 1
        rid = "noteref_%d" % n if ref_count[note_hash] == 1 else "noteref_%d_%d" % (n, ref_count[note_hash])
        return (
            '<sup><a epub:type="noteref" class="duokan-footnote" '
            'href="#note_%d" id="%s">[%s]</a></sup>'
            % (n, rid, num))

    body = _NUM_NOTEREF_RE.sub(_rep_ref, xhtml)

    # ③ 替换章末定义；先打临时标记，便于下一步只包住这些条目
    marker = ' data-wr-numnote="1"'

    def _rep_def(m: "re.Match[str]") -> str:
        _ref_hash, note_hash, num, content = m.groups()
        n = _seq(note_hash)
        if note_hash in referenced:
            back = '<a href="#noteref_%d">◎</a>' % n
        else:
            back = "◎"
        return (
            '<li class="duokan-footnote-item"%s id="note_%d">'
            '<p class="footnote">%s[%s] %s</p></li>'
            % (marker, n, back, num, content.strip()))

    body = _NUM_NOTEDEF_RE.sub(_rep_def, body)

    # ④ 每一段连续的注释条目各自包进一个 <ol>，成对闭合
    run_re = re.compile(
        r'(?:<li class="duokan-footnote-item"%s id="note_\d+">.*?</li>\s*)+' % re.escape(marker),
        flags=re.S)

    def _wrap(m: "re.Match[str]") -> str:
        block = m.group(0)
        tail = block[len(block.rstrip()):]
        return ('<ol class="duokan-footnote-content">\n%s\n</ol>%s'
                % (block.rstrip(), tail))

    body = run_re.sub(_wrap, body)
    return body.replace(marker, "")
