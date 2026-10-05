# -*- coding: utf-8 -*-
"""EPUB3 打包（nav + ncx 双目录、封面、跨章节链接修复）与结构/链接/锚点自检。"""

from __future__ import annotations

import html
import os
import posixpath
import re
import time
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from . import presets as _presets
from .assets import _load_note_icon, image_extension_and_type
from .cover import _image_dimensions, _is_explicit_cover_chapter, _rewrite_cover_page_image
from .logs import log
from .metadata import BookMetadata, opf_metadata_xml, strip_xml_invalid
from .protocol import reader_url_for

from typing import TYPE_CHECKING
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from .reader import Chapter
    from .workspace import Workspace

# ══════════════════════════════════════════════════════════════════════
# 8. EPUB3 组装（mimetype 第一条且 STORED；nav.xhtml + toc.ncx 双目录；多级 TOC）
# ══════════════════════════════════════════════════════════════════════
CONTAINER_XML = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

FALLBACK_CSS = """@charset "utf-8";
body { font-family: "Songti SC", "Source Han Serif CN", "Noto Serif CJK SC", SimSun, serif;
       line-height: 1.75; text-align: justify; }
h1, h2, h3 { font-weight: bold; }
img { max-width: 100%; height: auto; }
"""

# v4.19：封面/脚注附加样式按输出预设区分，定义移到 presets.py（这里保留旧名以兼容）。
COVER_CSS = _presets.COVER_CSS
FOOTNOTE_CSS = _presets.DUOKAN_FOOTNOTE_CSS


def _xe(value: str) -> str:
    # v4.19：同时去掉 XML 不允许的控制字符（章节标题等偶尔夹带），否则 nav/ncx/OPF 整个无法解析
    return html.escape(strip_xml_invalid(value), quote=True)


def _chapter_href(index: int) -> str:
    return "text/chapter-%03d.xhtml" % index


def _build_toc_tree(chapters: List[Chapter]) -> List[dict]:
    """按 chapter.level 组装层级目录（content.lua build_chapter_tree 同款思路）"""
    root: List[dict] = []
    stack: List[Tuple[int, List[dict]]] = [(0, root)]
    for i, ch in enumerate(chapters, 1):
        node = {"chapter": ch, "index": i, "children": []}
        level = max(1, ch.level)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack[-1][1].append(node)
        stack.append((level, node["children"]))
    return root


def _nav_items(nodes: List[dict], depth: int = 0, href_of: Optional[Callable[[int], str]] = None) -> str:
    href_of = href_of or _chapter_href
    out = []
    pad = "  " * (depth + 3)
    for node in nodes:
        ch, href = node["chapter"], href_of(node["index"])
        if node["children"]:
            out.append("%s<li>\n%s  <a href=\"%s\">%s</a>\n%s  <ol>\n%s\n%s  </ol>\n%s</li>" % (
                pad, pad, href, _xe(ch.title), pad,
                _nav_items(node["children"], depth + 1, href_of), pad, pad))
        else:
            out.append('%s<li><a href="%s">%s</a></li>' % (pad, href, _xe(ch.title)))
    return "\n".join(out)


def _ncx_points(nodes: List[dict], counter: List[int], depth: int = 1,
                href_of: Optional[Callable[[int], str]] = None) -> str:
    href_of = href_of or _chapter_href
    out = []
    for node in nodes:
        counter[0] += 1
        n = counter[0]
        ch, href = node["chapter"], href_of(node["index"])
        inner = _ncx_points(node["children"], counter, depth + 1, href_of) if node["children"] else ""
        out.append(
            '    <navPoint id="navPoint-%d" playOrder="%d">\n'
            "      <navLabel><text>%s</text></navLabel>\n"
            '      <content src="%s"/>\n%s\n    </navPoint>' % (
                n, n, _xe(ch.title), href, inner))
    return "\n".join(out)


# ══════════════════════════════════════════════════════════════════════
# 8A. 跨章节链接重写
# 微信读书原 XHTML 可能保留 ../Text/chapter03_0005.xhtml#B1 这类链接，
# 但本工具打包时统一改名为 text/chapter-014.xhtml。若不重写，脚注/返回链接会失效。
# 这里不依赖旧文件名与新序号的固定算式，而是综合：
#   1) 目标锚点唯一性；
#   2) B1/BT1 等双向链接的互指关系；
#   3) 同一旧文件组（如 chapter13_0001~0005）的稳定序号偏移
# 自动建立“旧文件名 → 新 chapter-NNN.xhtml”映射。
# ══════════════════════════════════════════════════════════════════════
_LOCAL_HREF_RE = re.compile(r'\bhref\s*=\s*(["\'])([^"\']+)\1', flags=re.I)
_ID_ATTR_RE = re.compile(r'\bid\s*=\s*(["\'])([^"\']+)\1', flags=re.I)


def _split_local_xhtml_ref(ref: str) -> Optional[Tuple[str, str]]:
    """返回 (旧文件 basename.lower(), fragment)。非本地 HTML/XHTML 链接返回 None。"""
    raw = html.unescape(ref or "").strip()
    if not raw or raw.startswith("#"):
        return None
    try:
        parts = urllib.parse.urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    path = urllib.parse.unquote(parts.path or "").replace("\\", "/")
    ext = posixpath.splitext(path)[1].lower()
    if ext not in (".xhtml", ".html", ".htm"):
        return None
    return posixpath.basename(path).lower(), urllib.parse.unquote(parts.fragment or "")


def _old_chapter_group(old_name: str) -> Optional[Tuple[str, int]]:
    """chapter13_0005.xhtml -> ('chapter13', 5)，用于同组偏移推断。"""
    m = re.match(r"^(.*?)[_-](\d+)\.(?:xhtml|html|htm)$", old_name or "", flags=re.I)
    if not m:
        return None
    return m.group(1).lower(), int(m.group(2))


def _collect_cross_link_meta_from_texts(texts: List[str]) -> Tuple[List[set], List[List[Tuple[str, str]]]]:
    ids_by_chapter: List[set] = []
    refs_by_chapter: List[List[Tuple[str, str]]] = []
    for text in texts:
        ids = {m.group(2) for m in _ID_ATTR_RE.finditer(text)}
        refs: List[Tuple[str, str]] = []
        for m in _LOCAL_HREF_RE.finditer(text):
            parsed = _split_local_xhtml_ref(m.group(2))
            if parsed:
                refs.append(parsed)
        ids_by_chapter.append(ids)
        refs_by_chapter.append(refs)
    return ids_by_chapter, refs_by_chapter


def _read_workspace_texts(chapters: List[Chapter], workspace) -> List[str]:
    texts = []
    for i, _ch in enumerate(chapters, 1):
        try:
            # 按字节读再解码：保留原始换行（文本模式会把 CRLF 变成 LF），与 v4.18 输出逐字一致
            with open(workspace.chapter_path(i), "rb") as fp:
                texts.append(fp.read().decode("utf-8", "replace"))
        except OSError:
            texts.append("")
    return texts


def build_cross_chapter_link_map(chapters: List[Chapter], workspace) -> Tuple[Dict[str, int], int, int]:
    """兼容旧接口：从工作区章节文件建立映射。"""
    return build_cross_chapter_link_map_from_texts(_read_workspace_texts(chapters, workspace))


def build_cross_chapter_link_map_from_texts(texts: List[str]) -> Tuple[Dict[str, int], int, int]:
    """建立旧章节文件名 → 当前打包序号(1-based) 映射。

    返回 (mapping, observed_old_ref_count, unresolved_old_name_count)。
    """
    ids_by_chapter, refs_by_chapter = _collect_cross_link_meta_from_texts(texts)
    n = len(texts)
    final_names = {posixpath.basename(_chapter_href(i)).lower() for i in range(1, n + 1)}

    anchor_index: Dict[str, List[int]] = {}
    for i, ids in enumerate(ids_by_chapter, 1):
        for anchor in ids:
            anchor_index.setdefault(anchor, []).append(i)

    observed_old: set = set()
    observed_ref_count = 0
    for refs in refs_by_chapter:
        for old_name, _frag in refs:
            if old_name not in final_names:
                observed_old.add(old_name)
                observed_ref_count += 1

    mapping: Dict[str, int] = {}
    conflicts: set = set()

    def set_map(old_name: str, target_i: int) -> bool:
        if old_name in final_names or not (1 <= target_i <= n):
            return False
        prev = mapping.get(old_name)
        if prev is None:
            mapping[old_name] = target_i
            return True
        if prev != target_i:
            conflicts.add(old_name)
            mapping.pop(old_name, None)
        return False

    # ① 锚点在整本书中唯一：可直接确定目标章节。
    for src_i, refs in enumerate(refs_by_chapter, 1):
        for old_name, frag in refs:
            if old_name in final_names or not frag:
                continue
            candidates = anchor_index.get(frag, [])
            if len(candidates) == 1:
                set_map(old_name, candidates[0])

    # ② 双向链接：正文 BT1 -> 注释 B1，同时注释 B1 -> 正文 BT1。
    # B1/BT1 往往在整本书重复，因此再用旧文件组（chapter03 / chapter13）消歧。
    changed = True
    while changed:
        changed = False
        for src_i, refs in enumerate(refs_by_chapter, 1):
            src_ids = ids_by_chapter[src_i - 1]
            for old_name, frag in refs:
                if old_name in final_names or old_name in mapping or old_name in conflicts or not frag:
                    continue
                group_info = _old_chapter_group(old_name)
                group = group_info[0] if group_info else None
                candidates = anchor_index.get(frag, [])
                good: List[Tuple[int, str]] = []
                for cand_i in candidates:
                    if cand_i == src_i:
                        continue
                    for back_old, back_frag in refs_by_chapter[cand_i - 1]:
                        if not back_frag or back_frag not in src_ids:
                            continue
                        back_group_info = _old_chapter_group(back_old)
                        back_group = back_group_info[0] if back_group_info else None
                        if group and back_group == group:
                            good.append((cand_i, back_old))
                            break
                cand_set = {x[0] for x in good}
                if len(cand_set) == 1:
                    target_i = next(iter(cand_set))
                    if set_map(old_name, target_i):
                        changed = True
                    # 同时反推目标章节中“返回正文”的旧文件名就是当前 src_i。
                    for cand_i, back_old in good:
                        if cand_i == target_i and set_map(back_old, src_i):
                            changed = True

    # ③ 同组稳定偏移兜底：若同一组已有至少两条可靠映射，且偏移一致，
    # 则可推断该组其他被引用旧文件名。例如 chapter13_0001 -> 60、0002 -> 61，
    # 可知该组 offset=59，因此 chapter13_0005 -> 64。
    group_offsets: Dict[str, List[int]] = {}
    for old_name, target_i in list(mapping.items()):
        gi = _old_chapter_group(old_name)
        if gi:
            group, old_no = gi
            group_offsets.setdefault(group, []).append(target_i - old_no)
    stable_offsets = {
        group: vals[0]
        for group, vals in group_offsets.items()
        if len(vals) >= 2 and len(set(vals)) == 1
    }
    for old_name in sorted(observed_old):
        if old_name in mapping or old_name in conflicts:
            continue
        gi = _old_chapter_group(old_name)
        if not gi:
            continue
        group, old_no = gi
        if group in stable_offsets:
            set_map(old_name, old_no + stable_offsets[group])

    unresolved = len([x for x in observed_old if x not in mapping])
    return mapping, observed_ref_count, unresolved


def rewrite_cross_chapter_hrefs(text: str, mapping: Dict[str, int], current_i: int) -> Tuple[str, int]:
    """把 ../Text/chapterXX_XXXX.xhtml#锚点 改成当前 EPUB 中的 chapter-NNN.xhtml#锚点。"""
    fixed = 0

    def _rep(m: "re.Match[str]") -> str:
        nonlocal fixed
        quote, raw_ref = m.group(1), m.group(2)
        parsed = _split_local_xhtml_ref(raw_ref)
        if not parsed:
            return m.group(0)
        old_name, _frag_decoded = parsed
        target_i = mapping.get(old_name)
        if not target_i:
            return m.group(0)
        try:
            parts = urllib.parse.urlsplit(html.unescape(raw_ref))
        except ValueError:
            return m.group(0)
        target_name = posixpath.basename(_chapter_href(target_i))
        # 同一文件时优先缩成 #anchor；跨文件则只保留同目录 basename。
        if target_i == current_i and parts.fragment and not parts.query:
            new_ref = "#" + parts.fragment
        else:
            new_ref = urllib.parse.urlunsplit(("", "", target_name, parts.query, parts.fragment))
        new_ref = new_ref.replace("&", "&amp;")
        if new_ref == raw_ref:
            return m.group(0)
        fixed += 1
        return "href=%s%s%s" % (quote, new_ref, quote)

    return _LOCAL_HREF_RE.sub(_rep, text), fixed

def stable_book_uuid(book_id: str) -> str:
    """同一微信读书 bookId 永远得到相同 EPUB identifier。"""
    value = uuid.uuid5(uuid.NAMESPACE_URL, "https://weread.qq.com/book/" + str(book_id))
    return "urn:uuid:" + str(value)


def _epub_matches_book(path: str, book_id: str) -> bool:
    """判断已有 EPUB 是否就是同一本微信读书，供同名冲突处理。"""
    if not os.path.isfile(path):
        return False
    expected_uuid = stable_book_uuid(book_id)
    expected_source = reader_url_for(book_id)
    try:
        with zipfile.ZipFile(path) as z:
            if "OEBPS/content.opf" not in z.namelist():
                return False
            opf = z.read("OEBPS/content.opf").decode("utf-8", "ignore")
        return expected_uuid in opf or expected_source in opf
    except (OSError, zipfile.BadZipFile, KeyError):
        return False


_WIN_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {"COM%d" % i for i in range(1, 10)} | {"LPT%d" % i for i in range(1, 10)}


def _safe_filename_stem(title: str, book_id: str, max_len: int = 80) -> str:
    """Windows 安全的文件名主干：去掉非法字符和控制字符、避开保留名（CON、NUL…）、限制长度。"""
    stem = re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', "_", str(title or ""))
    stem = re.sub(r"\s+", " ", stem).strip().strip(". ")[:max_len].rstrip(". ")
    if not stem:
        return str(book_id)
    if stem.split(".")[0].upper() in _WIN_RESERVED:
        stem = "_" + stem
    return stem


def choose_epub_output_path(outdir: str, title: str, book_id: str, suffix: str = "") -> Tuple[str, bool]:
    """同名书不覆盖：同一本可更新原文件，不同 bookId 自动追加 [bookId]。

    v4.19：suffix 为输出预设后缀（如 " [Kindle]"），不同预设的成品可以并存。
    """
    # Windows 默认路径上限 260：输出目录很深时进一步缩短书名（留出 [bookId]、后缀和 .tmp 的余量）
    room = 235 - len(os.path.abspath(outdir)) - len(suffix or "") - len(str(book_id)) - 12
    safe_title = _safe_filename_stem(title, book_id, max_len=max(16, min(80, room)))
    safe_title += re.sub(r'[\\/:*?"<>|]', "_", suffix or "")
    base = os.path.join(outdir, safe_title + ".epub")
    if not os.path.exists(base) or _epub_matches_book(base, book_id):
        return base, False

    candidate = os.path.join(outdir, "%s [%s].epub" % (safe_title, book_id))
    if not os.path.exists(candidate) or _epub_matches_book(candidate, book_id):
        return candidate, True

    n = 2
    while True:
        candidate = os.path.join(outdir, "%s [%s]-%d.epub" % (safe_title, book_id, n))
        if not os.path.exists(candidate) or _epub_matches_book(candidate, book_id):
            return candidate, True
        n += 1




# ══════════════════════════════════════════════════════════════════════
# 8B. 打包选项（v4.19）：输出预设 + Sigil 友好目录
# ══════════════════════════════════════════════════════════════════════
@dataclass
class PackOptions:
    preset: str = _presets.DEFAULT_PRESET
    sigil: bool = False          # Text/ Images/ Styles/ 目录、SVG 封面页、剔除未引用图片


@dataclass
class PackResult:
    path: str
    problems: List[str] = field(default_factory=list)   # 结构/链接问题（有则保留工作区）
    warnings: List[str] = field(default_factory=list)   # 远程资源、预设相关提示等


class _Layout:
    """EPUB 内部目录布局。默认 text/ images/ styles/；Sigil 友好时 Text/ Images/ Styles/。"""

    def __init__(self, sigil: bool) -> None:
        self.sigil = sigil
        self.text_dir = "Text" if sigil else "text"
        self.image_dir = "Images" if sigil else "images"
        self.style_dir = "Styles" if sigil else "styles"
        self.nav_href = "Text/nav.xhtml" if sigil else "nav.xhtml"
        self.cover_page_href = "Text/cover.xhtml"

    def chapter_href(self, i: int) -> str:
        return "%s/chapter-%03d.xhtml" % (self.text_dir, i)

    @staticmethod
    def rel(href: str, from_href: str) -> str:
        """OEBPS 内路径 href，相对于 from_href 所在目录的写法。"""
        return posixpath.relpath(href, posixpath.dirname(from_href) or ".")


_IMG_DIR_ATTR_RE = re.compile(r'(\b(?:src|href)\s*=\s*["\'])\.\./images/', re.I)
_IMG_DIR_URL_RE = re.compile(r'(url\(\s*(?:["\']|&quot;|&#39;|&#x27;|&apos;)?)\.\./images/', re.I)
_RES_REF_RE = re.compile(r'\b(?:src|href)\s*=\s*["\']([^"\']+)["\']', re.I)
_CSS_URL_RE = re.compile(r'url\(\s*["\']?([^"\')]+?)["\']?\s*\)', re.I)
_IMAGE_MIME = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
               "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"}


def _to_layout_images(text: str, layout: _Layout) -> str:
    """工作区里正文/CSS 一律写 ../images/；Sigil 布局改成 ../Images/。"""
    if not layout.sigil:
        return text
    text = _IMG_DIR_ATTR_RE.sub(r"\1../Images/", text)
    return _IMG_DIR_URL_RE.sub(r"\1../Images/", text)


def _referenced_image_names(texts: List[str]) -> set:
    """正文（src/href/xlink:href）与 CSS（url()）里引用到的本地图片文件名。"""
    names = set()
    for text in texts:
        # style="…url(&quot;../images/x.png&quot;)" 这类写法先反转义再找 url()
        refs = [m.group(1) for m in _RES_REF_RE.finditer(text)] + \
               [m.group(1) for m in _CSS_URL_RE.finditer(html.unescape(text))]
        for ref in refs:
            raw = html.unescape(ref).strip()
            try:
                parts = urllib.parse.urlsplit(raw)
            except ValueError:
                continue
            if parts.scheme or parts.netloc:
                continue
            path = urllib.parse.unquote(parts.path or "").replace("\\", "/")
            if "/images/" in ("/" + path).lower():
                names.add(posixpath.basename(path))
    return names


def _svg_cover_page(img_rel: str, width: int, height: int, lang: str = "zh-CN") -> str:
    """Sigil “添加封面”同款 SVG 封面页：按比例铺满一屏，不受书籍 CSS 影响。"""
    width, height = (width, height) if width > 0 and height > 0 else (600, 800)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" '
        'lang="%s" xml:lang="%s">\n'
        '<head>\n  <meta charset="utf-8"/>\n  <title>封面</title>\n</head>\n'
        '<body>\n  <div style="text-align: center; padding: 0pt; margin: 0pt;">\n'
        '    <svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" '
        'height="100%%" preserveAspectRatio="xMidYMid meet" version="1.1" viewBox="0 0 %d %d" width="100%%">\n'
        '      <image width="%d" height="%d" xlink:href="%s"/>\n'
        '    </svg>\n  </div>\n</body>\n</html>\n' % (lang, lang, width, height, width, height, _xe(img_rel)))


def _chapter_doc(title: str, css_rel: str, body: str, lang: str = "zh-CN") -> bytes:
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" lang="%s" xml:lang="%s">\n'
        "<head>\n  <meta charset=\"utf-8\"/>\n  <title>%s</title>\n"
        '  <link rel="stylesheet" type="text/css" href="%s"/>\n'
        "</head>\n<body>\n" % (lang, lang, _xe(title), _xe(css_rel))
    ).encode("utf-8") + body.encode("utf-8") + b"\n</body>\n</html>\n"


def _plan_css(chapter_css: List[str]) -> Tuple[List[str], List[int]]:
    """各章 CSS → (去重后的 CSS 列表, 每章使用的下标)。

    用得最多的一份作为 style.css（并列时取先出现的）；没有取到 CSS 的章节用它；
    整本书都没有 CSS 时用内置兜底样式。
    """
    order: List[str] = []
    counts: Dict[str, int] = {}
    for css in chapter_css:
        if not css:
            continue
        if css not in counts:
            order.append(css)
            counts[css] = 0
        counts[css] += 1
    if not order:
        return [FALLBACK_CSS], [0] * len(chapter_css)
    ranked = sorted(order, key=lambda c: (-counts[c], order.index(c)))
    index = {c: i for i, c in enumerate(ranked)}
    return ranked, [index[c] if c else 0 for c in chapter_css]


def _zinfo(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=time.localtime()[:6])
    info.external_attr = 0o644 << 16
    return info


def build_epub(out_path: str, meta: BookMetadata, book_id: str, book_url: str,
               chapters: List[Chapter], workspace: Workspace,
               cover_data: Optional[bytes], options: Optional[PackOptions] = None,
               css: str = "") -> PackResult:
    """把工作区打包成 EPUB3。

    workspace 需提供 chapter_path(i)、images_dir；若还提供 css_for(i)，各章使用自己的 CSS
    （v4.19），否则整本书使用参数 css。
    """
    options = options or PackOptions()
    preset = _presets.normalize_preset(options.preset)
    layout = _Layout(bool(options.sigil))
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    book_uuid = stable_book_uuid(book_id)
    tree = _build_toc_tree(chapters)
    n = len(chapters)
    pack_warnings: List[str] = []
    lang = _xe(meta.language or "zh-CN")

    # ① 章节：原始正文 → 按预设转换
    raw_texts = _read_workspace_texts(chapters, workspace)
    if _presets.is_archive(preset):
        legacy = sum(1 for t in raw_texts if _presets.looks_converted(t))
        if legacy:
            pack_warnings.append("原样存档：%d 章来自旧版工作区，脚注已是多看形式，无法还原微信读书原样"
                                 "（勾选“全部重下”可取得原始脚注）" % legacy)
    docs = [_presets.apply_preset(t, preset) for t in raw_texts]

    # ② 跨章节链接
    cross_link_map, old_ref_count, unresolved_old_names = build_cross_chapter_link_map_from_texts(docs)
    if cross_link_map:
        log.info("  [link] 已建立跨章节映射: %d 个旧文件名（检测到 %d 处旧式链接）" %
                 (len(cross_link_map), old_ref_count))
    if unresolved_old_names:
        log.info("  [link] 尚有 %d 个旧章节文件名无法安全映射，将在 EPUB 校验中继续报告" %
                 unresolved_old_names)
    fixed_cross_links = 0
    for i in range(n):
        docs[i], fixed = rewrite_cross_chapter_hrefs(docs[i], cross_link_map, i + 1)
        fixed_cross_links += fixed

    # ③ 封面：最终封面写成工作区里不存在的唯一文件名，避免 ZIP 同名条目
    existing_images = set(os.listdir(workspace.images_dir)) if os.path.isdir(workspace.images_dir) else set()
    cover_href = ""
    cover_mime = ""
    if cover_data:
        cover_ext, cover_mime = image_extension_and_type(cover_data)
        if not cover_ext:
            cover_ext, cover_mime = ".jpg", "image/jpeg"
        stem = "cover" if layout.sigil else "wr-cover-final"
        cover_href = stem + cover_ext
        suffix = 2
        while cover_href in existing_images:
            cover_href = "%s_%d%s" % (stem, suffix, cover_ext)
            suffix += 1
    fixed_cover_refs = 0
    if cover_href:
        for i, ch in enumerate(chapters):
            docs[i], fixed = _rewrite_cover_page_image(docs[i], cover_href, ch.title)
            fixed_cover_refs += fixed

    # ④ Sigil 友好：生成 SVG 封面页；首章若只是“封面”图片页，由生成的封面页取代
    cover_page = bool(layout.sigil and cover_href)
    skip_index = 0
    if cover_page and n and _is_explicit_cover_chapter(chapters[0].title):
        from .postprocess import _CONTENT_IMG_RE, _normalize_visible_text
        if len(_normalize_visible_text(docs[0])) <= 20 and len(_CONTENT_IMG_RE.findall(docs[0])) <= 1:
            skip_index = 1

    def href_of(i: int) -> str:
        return layout.cover_page_href if i == skip_index else layout.chapter_href(i)

    docs = [_to_layout_images(d, layout) for d in docs]

    # ⑤ CSS：各章 CSS 不一致时全部保留，分成 style.css / style-2.css …
    css_for = getattr(workspace, "css_for", None)
    chapter_css = [(css_for(i) if css_for else css) or "" for i in range(1, n + 1)]
    css_list, css_index = _plan_css(chapter_css)
    extra_css = _presets.preset_css(preset)
    css_files: List[Tuple[str, str]] = []      # (OEBPS 内路径, 内容)
    for k, book_css in enumerate(css_list):
        name = "style.css" if k == 0 else "style-%d.css" % (k + 1)
        css_files.append(("%s/%s" % (layout.style_dir, name), _to_layout_images(book_css, layout) + extra_css))
    if len(css_files) > 1:
        log.info("  [css] 各章样式不完全相同：保留 %d 份 CSS（%s）"
                 % (len(css_files), "、".join(posixpath.basename(p) for p, _c in css_files)))

    # ⑥ 图片：Sigil 友好时剔除未被引用的图片；正文引用了 note.png 但没有时补内置图标
    written_docs = [d for i, d in enumerate(docs, 1) if i != skip_index]
    referenced = _referenced_image_names(written_docs + [c for _p, c in css_files])
    image_sources: Dict[str, Optional[bytes]] = {}       # 文件名 → None（工作区文件）或内容
    for name in sorted(existing_images):
        ext = os.path.splitext(name)[1].lower().lstrip(".")
        if ext in _IMAGE_MIME:
            image_sources[name] = None
    if "note.png" in referenced and "note.png" not in image_sources:
        icon = _load_note_icon()
        if icon:
            image_sources["note.png"] = icon
            log.info("  [note] 未取得原始角标资源，已写入内置 note.png")
    if layout.sigil:
        unused = [name for name in image_sources if name not in referenced]
        for name in unused:
            image_sources.pop(name)
        if unused:
            log.info("  [sigil] 已剔除 %d 张未被引用的图片" % len(unused))
    if preset == _presets.PRESET_KINDLE:
        webp = [name for name in image_sources if name.lower().endswith(".webp")]
        if webp:
            pack_warnings.append("Kindle 不支持 WebP 图片：%d 张（%s）" % (len(webp), "、".join(webp[:3])))

    # ⑦ 写 ZIP
    manifest: List[str] = [
        '<item id="nav" href="%s" media-type="application/xhtml+xml" properties="nav"/>' % layout.nav_href,
        '<item id="toc" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
    ]
    for k, (path, _content) in enumerate(css_files):
        manifest.append('<item id="%s" href="%s" media-type="text/css"/>'
                        % ("style" if k == 0 else "style_%d" % (k + 1), path))
    spine: List[str] = []
    tmp = out_path + ".tmp"
    try:
        with zipfile.ZipFile(tmp, "w") as z:
            z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", compress_type=zipfile.ZIP_STORED)
            z.writestr(_zinfo("META-INF/container.xml"), CONTAINER_XML, compress_type=zipfile.ZIP_DEFLATED)
            for path, content in css_files:
                z.writestr(_zinfo("OEBPS/" + path), content.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

            # 图片（已压缩格式直接 STORED，避免无意义 Deflate）
            for img_no, (name, data) in enumerate(sorted(image_sources.items())):
                ext = os.path.splitext(name)[1].lower().lstrip(".")
                compress = zipfile.ZIP_STORED if ext in ("jpg", "jpeg", "png", "webp") else zipfile.ZIP_DEFLATED
                arc = "OEBPS/%s/%s" % (layout.image_dir, name)
                if data is None:
                    z.write(os.path.join(workspace.images_dir, name), arc, compress_type=compress)
                else:
                    z.writestr(_zinfo(arc), data, compress_type=compress)
                manifest.append('<item id="img_%04d" href="%s/%s" media-type="%s"/>'
                                % (img_no, layout.image_dir, _xe(name), _IMAGE_MIME[ext]))

            if cover_href:
                z.writestr(_zinfo("OEBPS/%s/%s" % (layout.image_dir, cover_href)), cover_data,
                           compress_type=zipfile.ZIP_STORED)
                manifest.append('<item id="cover-image" href="%s/%s" media-type="%s" properties="cover-image"/>'
                                % (layout.image_dir, cover_href, cover_mime))

            if cover_page:
                w, h = _image_dimensions(cover_data)
                img_rel = layout.rel("%s/%s" % (layout.image_dir, cover_href), layout.cover_page_href)
                z.writestr(_zinfo("OEBPS/" + layout.cover_page_href), _svg_cover_page(img_rel, w, h, lang).encode("utf-8"),
                           compress_type=zipfile.ZIP_DEFLATED)
                manifest.append('<item id="cover-page" href="%s" media-type="application/xhtml+xml" properties="svg"/>'
                                % layout.cover_page_href)
                spine.append('<itemref idref="cover-page"/>')

            for i, ch in enumerate(chapters, 1):
                if i == skip_index:
                    continue
                href = layout.chapter_href(i)
                css_rel = layout.rel(css_files[css_index[i - 1]][0], href)
                body = docs[i - 1]
                z.writestr(_zinfo("OEBPS/" + href), _chapter_doc(ch.title, css_rel, body, lang),
                           compress_type=zipfile.ZIP_DEFLATED)
                cid = "chapter_%03d" % i
                props = ' properties="svg"' if re.search(r"<svg\b", body, flags=re.I) else ""
                manifest.append('<item id="%s" href="%s" media-type="application/xhtml+xml"%s/>' % (cid, href, props))
                spine.append('<itemref idref="%s"/>' % cid)

            # 导航：目录 + landmarks（封面 / 正文起点）
            nav_rel = lambda h: layout.rel(h, layout.nav_href)  # noqa: E731
            cover_target = layout.cover_page_href if cover_page else (
                layout.chapter_href(1) if n and _is_explicit_cover_chapter(chapters[0].title) else "")
            start_target = ""
            if meta.start_chapter_uid:
                for i, ch in enumerate(chapters, 1):
                    if str(ch.uid) == meta.start_chapter_uid and i != skip_index:
                        start_target = layout.chapter_href(i)
                        break
            landmarks = []
            if cover_target:
                landmarks.append('<li><a epub:type="cover" href="%s">封面</a></li>' % nav_rel(cover_target))
            # 注意：不放指向 nav 自身的 toc 条目——nav 不在书脊里，epubcheck 会报 RSC-011
            if start_target:
                landmarks.append('<li><a epub:type="bodymatter" href="%s">正文</a></li>' % nav_rel(start_target))
            nav = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<!DOCTYPE html>\n'
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops" lang="%s" xml:lang="%s">\n'
                '<head><meta charset="utf-8"/><title>目录</title>'
                '<link rel="stylesheet" type="text/css" href="%s"/></head>\n'
                '<body>\n<nav epub:type="toc" id="toc">\n  <h2>目录</h2>\n  <ol>\n' % (lang, lang, nav_rel(css_files[0][0]))
                + _nav_items(tree, href_of=lambda i: nav_rel(href_of(i))) +
                '\n  </ol>\n</nav>\n'
                + (('<nav epub:type="landmarks" id="landmarks" hidden="hidden">\n  <h2>导航</h2>\n  <ol>\n    '
                    + "\n    ".join(landmarks) + '\n  </ol>\n</nav>\n') if landmarks else '')
                + '</body>\n</html>\n'
            )
            z.writestr(_zinfo("OEBPS/" + layout.nav_href), nav.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

            ncx = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
                "  <head>\n"
                '    <meta name="dtb:uid" content="%s"/>\n'
                '    <meta name="dtb:depth" content="1"/>\n'
                '    <meta name="dtb:totalPageCount" content="0"/>\n'
                '    <meta name="dtb:maxPageNumber" content="0"/>\n'
                "  </head>\n"
                "  <docTitle><text>%s</text></docTitle>\n"
                "  <navMap>\n%s\n  </navMap>\n</ncx>\n"
            ) % (_xe(book_uuid), _xe(meta.title), _ncx_points(tree, [0], href_of=href_of))
            z.writestr(_zinfo("OEBPS/toc.ncx"), ncx.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)

            guide = []
            if cover_target:
                guide.append('<reference type="cover" title="封面" href="%s"/>' % cover_target)
            guide.append('<reference type="toc" title="目录" href="%s"/>' % layout.nav_href)
            if start_target:
                guide.append('<reference type="text" title="正文" href="%s"/>' % start_target)
            opf = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
                'unique-identifier="bookid" xml:lang="%s">\n'
                '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
                "%s"
                "  </metadata>\n  <manifest>\n    %s\n  </manifest>\n"
                '  <spine toc="toc">\n    %s\n  </spine>\n'
                "  <guide>\n    %s\n  </guide>\n</package>\n"
            ) % (
                lang,
                opf_metadata_xml(meta, book_uuid, book_url, time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                                 bool(cover_href)),
                "\n    ".join(manifest), "\n    ".join(spine), "\n    ".join(guide),
            )
            z.writestr(_zinfo("OEBPS/content.opf"), opf.encode("utf-8"), compress_type=zipfile.ZIP_DEFLATED)
    except BaseException:
        # v4.20：写到一半出错（磁盘满、图片被删……）时不留下半个 .tmp 文件
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise

    if fixed_cross_links:
        log.info("  [link] 已修复跨章节链接: %d 处" % fixed_cross_links)
    if cover_href:
        if fixed_cover_refs:
            log.info("  [cover] 已修复封面页图片引用: %d 处 -> %s/%s" % (fixed_cover_refs, layout.image_dir, cover_href))
        else:
            log.info("  [cover] 已写入 OPF cover-image: %s/%s" % (layout.image_dir, cover_href))
        if cover_page:
            log.info("  [sigil] 已生成封面页 %s%s" % (layout.cover_page_href,
                                                 "（取代原“封面”章）" if skip_index else ""))

    # v4.20：先自检临时文件；有问题且原来已有同一本书的成品时，不覆盖原来的好文件，
    # 新文件另存为“书名 (自检有问题).epub”，方便对比。
    problems, warnings = validate_epub_report(tmp)
    final = out_path
    if problems and os.path.isfile(out_path):
        stem, ext = os.path.splitext(out_path)
        final = stem + " (自检有问题)" + ext
        pack_warnings.append("新打包的文件自检有问题，没有覆盖原来的 %s；新文件另存为 %s"
                             % (os.path.basename(out_path), os.path.basename(final)))
    os.replace(tmp, final)
    return PackResult(final, problems, pack_warnings + warnings)


# ══════════════════════════════════════════════════════════════════════
# 9. 自检：容器/清单/书脊一致性 + 本地链接/锚点 + 远程资源（警告）
# ══════════════════════════════════════════════════════════════════════
def validate_epub(path: str) -> List[str]:
    """兼容旧接口：只返回问题（不含警告）。"""
    return validate_epub_report(path)[0]


def validate_epub_report(path: str) -> Tuple[List[str], List[str]]:
    """基础 EPUB 校验 + 本地链接/锚点校验。返回 (问题, 警告)。

    v4.19：OPF 位置从 container.xml 读取（兼容 Sigil 布局）；检查清单里的文件都存在、
    ZIP 里的文件都列入清单、书脊条目都在清单里；正文/CSS 引用的远程资源列为警告。
    """
    import xml.etree.ElementTree as ET

    problems: List[str] = []
    warnings: List[str] = []
    with zipfile.ZipFile(path) as z:
        infos = z.infolist()
        seen_names: Dict[str, int] = {}
        for info in infos:
            seen_names[info.filename] = seen_names.get(info.filename, 0) + 1
        duplicate_names = [name for name, count in seen_names.items() if count > 1]
        if duplicate_names:
            problems.append("ZIP 存在重复条目: %s" % ", ".join(duplicate_names[:8]))
        if not infos or infos[0].filename != "mimetype":
            problems.append("mimetype 不是第一个条目")
        elif infos[0].compress_type != zipfile.ZIP_STORED:
            problems.append("mimetype 未使用 STORED 存储")
        names = {i.filename for i in infos}
        if "mimetype" not in names or z.read("mimetype") != b"application/epub+zip":
            problems.append("mimetype 内容不正确")

        if "META-INF/container.xml" not in names:
            problems.append("缺少 META-INF/container.xml")
            return problems, warnings
        container = z.read("META-INF/container.xml").decode("utf-8", "ignore")
        m = re.search(r'full-path\s*=\s*["\']([^"\']+)["\']', container)
        opf_path = m.group(1) if m else ""
        if not opf_path or opf_path not in names:
            problems.append("缺少 %s" % (opf_path or "OPF（container.xml 未指明）"))
            return problems, warnings
        opf_dir = posixpath.dirname(opf_path)
        opf_raw = z.read(opf_path)
        opf_text = opf_raw.decode("utf-8", "ignore")
        # OPF / NCX 本身必须是合法 XML（元数据里混进控制字符时整本书在阅读器里打不开）
        for xml_name in [opf_path] + [nm for nm in sorted(names) if nm.endswith(".ncx")]:
            try:
                ET.fromstring(opf_raw if xml_name == opf_path else z.read(xml_name))
            except ET.ParseError as e:
                problems.append("%s 不是合法 XML: %s" % (xml_name, str(e)[:80]))

        manifest: Dict[str, str] = {}          # id → ZIP 内完整路径
        nav_path = ""
        for item in re.finditer(r"<item\b[^>]*/?>", opf_text, flags=re.I):
            tag = item.group(0)
            idm = re.search(r'\bid\s*=\s*["\']([^"\']+)["\']', tag)
            hm = re.search(r'\bhref\s*=\s*["\']([^"\']+)["\']', tag)
            if not idm or not hm:
                continue
            full = posixpath.normpath(posixpath.join(opf_dir, urllib.parse.unquote(html.unescape(hm.group(1)))))
            manifest[idm.group(1)] = full
            pm = re.search(r'\bproperties\s*=\s*["\']([^"\']+)["\']', tag)
            props = pm.group(1).split() if pm else []
            if "nav" in props:
                nav_path = full
            if full not in names:
                if "cover-image" in props:
                    problems.append("OPF cover-image 指向不存在的文件: %s" % full)
                else:
                    problems.append("清单列出的文件不存在: %s" % full)
        if not nav_path:
            problems.append("缺少 nav 导航文档（OPF 清单没有 properties=\"nav\" 的条目）")
        listed = set(manifest.values())
        unlisted = sorted(nm for nm in names
                          if nm != "mimetype" and not nm.startswith("META-INF/") and nm != opf_path
                          and not nm.endswith("/") and nm not in listed)
        if unlisted:
            problems.append("ZIP 中有 %d 个文件未列入 OPF 清单: %s" % (len(unlisted), ", ".join(unlisted[:5])))
        for ref in re.findall(r'<itemref\b[^>]*\bidref\s*=\s*["\']([^"\']+)["\']', opf_text, flags=re.I):
            if ref not in manifest:
                problems.append("书脊引用了清单中不存在的条目: %s" % ref)

        xhtml_text: Dict[str, str] = {}
        anchors: Dict[str, set] = {}
        for n in infos:
            if not n.filename.endswith(".xhtml"):
                continue
            raw = z.read(n.filename)
            try:
                root = ET.fromstring(raw)
            except Exception as e:
                problems.append("%s 不是合法 XML: %s" % (n.filename, str(e)[:80]))
                continue
            txt = raw.decode("utf-8", "ignore")
            xhtml_text[n.filename] = txt
            if re.search(r'\bsrc\s*=\s*["\'][^"\']*frontcover[^"\']*["\']', txt, flags=re.I):
                problems.append("%s 仍引用未重写的 frontcover 封面占位图" % n.filename)
            aset = set()
            dup_ids = []
            for elem in root.iter():
                for key in ("id", "name", "{http://www.w3.org/XML/1998/namespace}id"):
                    val = elem.attrib.get(key)
                    if val:
                        if key != "name" and val in aset and val not in dup_ids:
                            dup_ids.append(val)
                        aset.add(val)
            if dup_ids:
                problems.append("%s 有重复的 id：%s" % (n.filename, "、".join(dup_ids[:5])))
            anchors[n.filename] = aset

        remote: Dict[str, List[str]] = {}
        for filename, txt in xhtml_text.items():
            base = posixpath.dirname(filename)
            for m in re.finditer(r'<([a-zA-Z][\w:-]*)\b[^>]*>', txt):
                tag_name = m.group(1).lower()
                for attr, ref in re.findall(r'\b(src|href)\s*=\s*["\']([^"\']+)["\']', m.group(0), flags=re.I):
                    raw_ref = html.unescape(ref)
                    try:
                        parts = urllib.parse.urlsplit(raw_ref)
                    except ValueError:
                        problems.append("%s 含无法解析的链接 %s" % (filename, ref))
                        continue
                    if parts.scheme or parts.netloc:
                        # 超链接（<a href>）指向网页是正常的；src / 样式表 / SVG 图片引用远程资源才算
                        if parts.scheme in ("http", "https", "") and not (tag_name == "a" and attr.lower() == "href"):
                            remote.setdefault(filename, []).append(raw_ref)
                        continue

                    frag = urllib.parse.unquote(parts.fragment or "")
                    path_part = urllib.parse.unquote(parts.path or "").replace("\\", "/")
                    target = posixpath.normpath(posixpath.join(base, path_part)) if path_part else filename
                    if target not in names:
                        problems.append("%s 引用了不存在的 %s（→ %s）" % (filename, ref, target))
                        continue
                    # 对本地 XHTML 的 #fragment 再做锚点存在性检查。
                    if frag and target.endswith(".xhtml") and target in anchors:
                        if frag not in anchors[target]:
                            problems.append("%s 链接锚点不存在: %s（→ %s#%s）" %
                                            (filename, ref, target, frag))
        def _check_css_urls(owner: str, css_text: str) -> None:
            base = posixpath.dirname(owner)
            for url in _CSS_URL_RE.findall(css_text):
                url = url.strip()
                if re.match(r"^(?:https?:)?//", url):
                    remote.setdefault(owner, []).append(url)
                    continue
                if not url or url.startswith("#") or re.match(r"^[a-zA-Z][\w+.-]*:", url):
                    continue            # data: 等
                path_part = urllib.parse.unquote(urllib.parse.urlsplit(url).path).replace("\\", "/")
                target = posixpath.normpath(posixpath.join(base, path_part))
                if path_part and target not in names:
                    problems.append("%s 的样式引用了不存在的 %s（→ %s）" % (owner, url, target))

        for n in infos:
            if n.filename.endswith(".css"):
                _check_css_urls(n.filename, z.read(n.filename).decode("utf-8", "ignore"))
        for filename, txt in xhtml_text.items():
            for style in re.findall(r'\bstyle\s*=\s*"([^"]*)"', txt) + re.findall(r"\bstyle\s*=\s*'([^']*)'", txt):
                if "url(" in style:
                    _check_css_urls(filename, html.unescape(style))
        for filename, urls in sorted(remote.items()):
            warnings.append("远程资源：%s 引用了 %d 个网络地址（如 %s），离线阅读时无法显示"
                            % (filename, len(urls), urls[0][:80]))
    return problems, warnings
