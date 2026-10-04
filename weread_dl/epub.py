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
from typing import Dict, List, Optional, Tuple

from .assets import image_extension_and_type
from .cover import _rewrite_cover_page_image
from .logs import log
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

# 注释样式（参考朱鎔基傳 EPUB 的多看/duokan 写法）。
# 无论书籍自带 CSS 如何都追加，确保注释图标与章末注释块渲染正确。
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

FOOTNOTE_CSS = """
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


def _xe(value: str) -> str:
    return html.escape(value, quote=True)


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


def _nav_items(nodes: List[dict], depth: int = 0) -> str:
    out = []
    pad = "  " * (depth + 3)
    for node in nodes:
        ch, href = node["chapter"], _chapter_href(node["index"])
        if node["children"]:
            out.append("%s<li>\n%s  <a href=\"%s\">%s</a>\n%s  <ol>\n%s\n%s  </ol>\n%s</li>" % (
                pad, pad, href, _xe(ch.title), pad,
                _nav_items(node["children"], depth + 1), pad, pad))
        else:
            out.append('%s<li><a href="%s">%s</a></li>' % (pad, href, _xe(ch.title)))
    return "\n".join(out)


def _ncx_points(nodes: List[dict], counter: List[int], depth: int = 1) -> str:
    out = []
    for node in nodes:
        counter[0] += 1
        n = counter[0]
        ch, href = node["chapter"], _chapter_href(node["index"])
        inner = _ncx_points(node["children"], counter, depth + 1) if node["children"] else ""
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


def _collect_cross_link_meta(chapters: List[Chapter], workspace) -> Tuple[List[set], List[List[Tuple[str, str]]]]:
    ids_by_chapter: List[set] = []
    refs_by_chapter: List[List[Tuple[str, str]]] = []
    for i, _ch in enumerate(chapters, 1):
        try:
            with open(workspace.chapter_path(i), encoding="utf-8") as fp:
                text = fp.read()
        except OSError:
            text = ""
        ids = {m.group(2) for m in _ID_ATTR_RE.finditer(text)}
        refs: List[Tuple[str, str]] = []
        for m in _LOCAL_HREF_RE.finditer(text):
            parsed = _split_local_xhtml_ref(m.group(2))
            if parsed:
                refs.append(parsed)
        ids_by_chapter.append(ids)
        refs_by_chapter.append(refs)
    return ids_by_chapter, refs_by_chapter


def build_cross_chapter_link_map(chapters: List[Chapter], workspace) -> Tuple[Dict[str, int], int, int]:
    """建立旧章节文件名 → 当前打包序号(1-based) 映射。

    返回 (mapping, observed_old_ref_count, unresolved_old_name_count)。
    """
    ids_by_chapter, refs_by_chapter = _collect_cross_link_meta(chapters, workspace)
    n = len(chapters)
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


def choose_epub_output_path(outdir: str, title: str, book_id: str) -> Tuple[str, bool]:
    """同名书不覆盖：同一本可更新原文件，不同 bookId 自动追加 [bookId]。"""
    safe_title = re.sub(r'[\\/:*?"<>|]', "_", str(title or "")).strip().rstrip(". ")[:80] or str(book_id)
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


def build_epub(out_path: str, title: str, author: str, book_id: str, book_url: str,
               chapters: List[Chapter], workspace: Workspace,
               css: str, cover_data: Optional[bytes]) -> Tuple[str, List[str]]:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    book_uuid = stable_book_uuid(book_id)
    tree = _build_toc_tree(chapters)

    manifest: List[str] = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="toc" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
        '<item id="style" href="styles/style.css" media-type="text/css"/>',
    ]
    spine: List[str] = []

    # 在真正写 ZIP 前先解析整本书的旧章节互链，建立旧文件名 → 新序号映射。
    cross_link_map, old_ref_count, unresolved_old_names = build_cross_chapter_link_map(
        chapters, workspace)
    if cross_link_map:
        log.info("  [link] 已建立跨章节映射: %d 个旧文件名（检测到 %d 处旧式链接）" %
              (len(cross_link_map), old_ref_count))
    if unresolved_old_names:
        log.info("  [link] 尚有 %d 个旧章节文件名无法安全映射，将在 EPUB 校验中继续报告" %
              unresolved_old_names)
    fixed_cross_links = 0
    fixed_cover_refs = 0

    tmp = out_path + ".tmp"
    with zipfile.ZipFile(tmp, "w") as z:
        z.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip",
                   compress_type=zipfile.ZIP_STORED)
        z.writestr("META-INF/container.xml", CONTAINER_XML,
                   compress_type=zipfile.ZIP_DEFLATED)
        final_css = (css or FALLBACK_CSS) + COVER_CSS + FOOTNOTE_CSS
        z.writestr("OEBPS/styles/style.css", final_css.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

        # v3.6：最终封面使用保留文件名，并在写图片前先选一个工作区中不存在的路径，
        # 从根源避免 ZIP 里出现两个 OEBPS/images/cover.jpg 同名 entry。
        cover_href = ""
        cover_mime = ""
        if cover_data:
            cover_ext, cover_mime = image_extension_and_type(cover_data)
            if not cover_ext:
                cover_ext, cover_mime = ".jpg", "image/jpeg"
            stem = "wr-cover-final"
            cover_href = stem + cover_ext
            suffix = 2
            while os.path.exists(os.path.join(workspace.images_dir, cover_href)):
                cover_href = "%s_%d%s" % (stem, suffix, cover_ext)
                suffix += 1

        # 图片（已压缩格式直接 STORED，避免无意义 Deflate）
        img_count = 0
        for name in sorted(os.listdir(workspace.images_dir)):
            ext = os.path.splitext(name)[1].lower().lstrip(".")
            mime = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                    "gif": "image/gif", "webp": "image/webp", "svg": "image/svg+xml"}.get(ext)
            if not mime:
                continue
            compress = zipfile.ZIP_STORED if ext in ("jpg", "jpeg", "png", "webp") \
                else zipfile.ZIP_DEFLATED
            z.write(os.path.join(workspace.images_dir, name), "OEBPS/images/" + name,
                    compress_type=compress)
            manifest.append('<item id="img_%04d" href="images/%s" media-type="%s"/>' % (
                img_count, _xe(name), mime))
            img_count += 1

        # 最终封面单独写入一个唯一保留路径。
        if cover_data and cover_href:
            z.writestr(zipfile.ZipInfo("OEBPS/images/" + cover_href), cover_data,
                       compress_type=zipfile.ZIP_STORED)
            manifest.append(
                '<item id="cover-image" href="images/%s" media-type="%s" '
                'properties="cover-image"/>' % (cover_href, cover_mime))

        # 章节（两遍扫描：前面只取链接/锚点元数据，这里再流式写入）
        for i, ch in enumerate(chapters, 1):
            href = _chapter_href(i)
            with open(workspace.chapter_path(i), "rb") as fp:
                body_text = fp.read().decode("utf-8", "replace")

            # 修复微信读书原文件名在章节重命名后失效的问题。
            body_text, fixed_here = rewrite_cross_chapter_hrefs(
                body_text, cross_link_map, i)
            fixed_cross_links += fixed_here

            # 封面占位图修复：大小写不敏感，并兼容封面章里任意首图占位。
            if cover_href:
                body_text, cover_fixed_here = _rewrite_cover_page_image(
                    body_text, cover_href, ch.title)
                fixed_cover_refs += cover_fixed_here
            body = body_text.encode("utf-8")
            doc = (
                '<?xml version="1.0" encoding="utf-8"?>\n'
                '<!DOCTYPE html>\n'
                '<html xmlns="http://www.w3.org/1999/xhtml" '
                'xmlns:epub="http://www.idpf.org/2007/ops" lang="zh-CN" xml:lang="zh-CN">\n'
                "<head>\n  <meta charset=\"utf-8\"/>\n  <title>%s</title>\n"
                '  <link rel="stylesheet" type="text/css" href="../styles/style.css"/>\n'
                "</head>\n<body>\n" % _xe(ch.title)
            ).encode("utf-8") + body + b"\n</body>\n</html>\n"
            z.writestr(zipfile.ZipInfo("OEBPS/" + href), doc,
                       compress_type=zipfile.ZIP_DEFLATED)
            cid = "chapter_%03d" % i
            manifest.append('<item id="%s" href="%s" media-type="application/xhtml+xml"/>' % (cid, href))
            spine.append('<itemref idref="%s"/>' % cid)

        nav = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" '
            'xmlns:epub="http://www.idpf.org/2007/ops" lang="zh-CN" xml:lang="zh-CN">\n'
            '<head><meta charset="utf-8"/><title>目录</title>'
            '<link rel="stylesheet" type="text/css" href="styles/style.css"/></head>\n'
            '<body>\n<nav epub:type="toc" id="toc">\n  <h2>目录</h2>\n  <ol>\n'
            + _nav_items(tree) +
            '\n  </ol>\n</nav>\n</body>\n</html>\n'
        )
        z.writestr("OEBPS/nav.xhtml", nav.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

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
        ) % (_xe(book_uuid), _xe(title), _ncx_points(tree, [0]))
        z.writestr("OEBPS/toc.ncx", ncx.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

        opf = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" '
            'unique-identifier="bookid" xml:lang="zh-CN">\n'
            '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
            '    <dc:identifier id="bookid">%s</dc:identifier>\n'
            "    <dc:title>%s</dc:title>\n"
            "    <dc:creator>%s</dc:creator>\n"
            "    <dc:language>zh-CN</dc:language>\n"
            "    <dc:source>%s</dc:source>\n"
            "%s"
            '    <meta property="dcterms:modified">%s</meta>\n'
            "  </metadata>\n  <manifest>\n    %s\n  </manifest>\n"
            '  <spine toc="toc">\n    %s\n  </spine>\n</package>\n'
        ) % (
            _xe(book_uuid), _xe(title), _xe(author), _xe(book_url),
            ('    <meta name="cover" content="cover-image"/>\n' if cover_href else ''),
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "\n    ".join(manifest), "\n    ".join(spine),
        )
        z.writestr("OEBPS/content.opf", opf.encode("utf-8"),
                   compress_type=zipfile.ZIP_DEFLATED)

    if fixed_cross_links:
        log.info("  [link] 已修复跨章节链接: %d 处" % fixed_cross_links)
    if cover_href:
        if fixed_cover_refs:
            log.info("  [cover] 已修复封面页图片引用: %d 处 -> images/%s"
                  % (fixed_cover_refs, cover_href))
        else:
            log.info("  [cover] 已写入 OPF cover-image: images/%s" % cover_href)

    os.replace(tmp, out_path)
    return out_path, validate_epub(out_path)


def validate_epub(path: str) -> List[str]:
    """基础 EPUB 校验 + 本地链接/锚点校验。

    与旧版不同：文件存在性检查会先去掉 #fragment；若目标是 XHTML，
    还会进一步确认 fragment 对应的 id/name 锚点确实存在。
    """
    problems: List[str] = []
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
        if z.read("mimetype") != b"application/epub+zip":
            problems.append("mimetype 内容不正确")

        names = {i.filename for i in infos}
        for req in ("META-INF/container.xml", "OEBPS/content.opf", "OEBPS/nav.xhtml"):
            if req not in names:
                problems.append("缺少 %s" % req)

        # 封面专项校验：cover-image 必须真实存在，且不允许残留 frontcover 占位引用。
        opf_text = z.read("OEBPS/content.opf").decode("utf-8", "ignore") \
            if "OEBPS/content.opf" in names else ""
        cover_item = re.search(
            r'<item\b[^>]*\bid=["\']cover-image["\'][^>]*\bhref=["\']([^"\']+)["\'][^>]*/?>',
            opf_text, flags=re.I)
        if cover_item:
            cover_target = posixpath.normpath("OEBPS/" + cover_item.group(1))
            if cover_target not in names:
                problems.append("OPF cover-image 指向不存在的文件: %s" % cover_target)

        import xml.etree.ElementTree as ET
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
            for elem in root.iter():
                for key in ("id", "name", "{http://www.w3.org/XML/1998/namespace}id"):
                    val = elem.attrib.get(key)
                    if val:
                        aset.add(val)
            anchors[n.filename] = aset

        for filename, txt in xhtml_text.items():
            base = posixpath.dirname(filename)
            for _attr, ref in re.findall(r'\b(src|href)\s*=\s*["\']([^"\']+)["\']', txt, flags=re.I):
                raw_ref = html.unescape(ref)
                try:
                    parts = urllib.parse.urlsplit(raw_ref)
                except ValueError:
                    problems.append("%s 含无法解析的链接 %s" % (filename, ref))
                    continue

                # 任何带 scheme / //host 的资源都由网络或 data URI 负责，不做 ZIP 内校验。
                if parts.scheme or parts.netloc:
                    continue

                frag = urllib.parse.unquote(parts.fragment or "")
                path_part = urllib.parse.unquote(parts.path or "").replace("\\", "/")
                if path_part:
                    target = posixpath.normpath(posixpath.join(base, path_part))
                else:
                    target = filename

                if target not in names:
                    problems.append("%s 引用了不存在的 %s（→ %s）" % (filename, ref, target))
                    continue

                # 对本地 XHTML 的 #fragment 再做锚点存在性检查。
                if frag and target.endswith(".xhtml") and target in anchors:
                    if frag not in anchors[target]:
                        problems.append("%s 链接锚点不存在: %s（→ %s#%s）" %
                                        (filename, ref, target, frag))
    return problems
