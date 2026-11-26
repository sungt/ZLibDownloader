# -*- coding: utf-8 -*-
"""从书单 / 阅读记录文件里抽取可供 AI 分辨书目的纯文本与书名候选（不联网）。

职责边界：
- 本模块只负责「本地文件 → 分段纯文本 / 书名候选」，不调用 AI、不创建 Tk 控件、不写用户数据；
- 支持 PDF、DOCX/DOC（纯文本部分）、XLSX/XLS/CSV、TXT/MD/HTML 及粘贴文本；
- 保留编号、书名号、作者名与上下文，但不把标题、正文说明、日期、网页栏目误判为书名；
- 扫描版 PDF 没有文字层时明确提示改用图片找书 / OCR，不静默返回空清单。

书名候选（`extract_title_candidates`）是**召回保险**：AI 只返回一部分时，本模块用
书名号、编号条目和英文引用格式把原文里明确的书名找出来，再由 AI 补作者 / 判断歧义，
避免「原文 139 本、AI 只认出 12 本」。

文本提取优先用已在打包依赖中的 PyMuPDF；旧格式用 Python 标准库解析 OOXML /
CSV / HTML，不额外引入 python-docx、openpyxl、xlrd 等运行时依赖。
"""
from __future__ import annotations

import csv
import html
import io
import os
import re
import zipfile
from dataclasses import dataclass
from typing import Iterable, List, Sequence
from xml.etree import ElementTree

from . import vision as vision_core

MAX_DOCUMENT_CHARS = 320_000       # 防止把整本书塞给 API；超长只取含书目线索最密的部分
MAX_CHUNK_CHARS = 4_000            # 单段文字预算：一段约 30–50 本，避免输出被 max_tokens 截断
MAX_CHUNKS = 48                    # 1104 本等超长阅读记录分多次请求
MIN_TEXT_CHARS = 8
_TEXT_SUFFIXES = (".txt", ".md", ".markdown", ".csv", ".tsv", ".html", ".htm",
                  ".json", ".xml", ".epub", ".mobi", ".log", ".text", ".rst")
_TABLE_SUFFIXES = (".xlsx", ".xlsm", ".xls", ".ods", ".csv", ".tsv")
_PDF_SUFFIXES = (".pdf",)
_DOC_SUFFIXES = (".docx", ".doc", ".odt", ".rtf")
_SUPPORTED_SUFFIXES = _PDF_SUFFIXES + _DOC_SUFFIXES + _TABLE_SUFFIXES + _TEXT_SUFFIXES
_TITLE_HINT = re.compile(
    r"[《〈\[【(（]|[》〉\]】)）]|作者|书目|书单|荐书|读过|阅读|出版社|豆瓣|"
    r"(?m:^\s*(?:\d+|[一二三四五六七八九十]+)\s*[\.、．:：)）])|"
    r"(?m:^\s*[-•·*]\s+\S)")
_PAGE_BREAK = re.compile(r"[\f\x0b]+")
_SPACES = re.compile(r"[ \t\u00a0]+")
_BLANKS = re.compile(r"\n{3,}")
_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_XML_TAG = re.compile(r"<[^>]{1,300}>")
_XML_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# 书名号里的条目：中文书单最可靠的信号。
_QUOTED = re.compile(r"《([^》\n]{1,120})》")
_ENTRY_START = re.compile(r"^\s*(?:(\d{1,3})[\.、．)）]|[-•·*])\s*")
_SECTION = re.compile(r"^\s*(?:第[一二三四五六七八九十百]+部分|Part\s+[IVXLC]+|Chapter\s+\d+)")
_YEAR = re.compile(r"^(?:19|20)\d{2}\.?$")
_ROLE = re.compile(r"(?:著|编著|主编|编|译|撰|选编|校注|等)$")
_NATIONALITY = re.compile(r"^[\[［(（【〔]\s*[^\]］)）】〕]{1,8}\s*[\]］)）】〕]\s*")
_PUBLISHER_STRONG = re.compile(
    r"(?i)\b(?:press|publishers?|publishing|company|inc\.?|ltd\.?|llc)\b")
_PUBLISHER_BRANDS = re.compile(
    r"(?i)\b(?:norton|penguin|random house|simon\s*&\s*schuster|harper|collins|knopf|"
    r"doubleday|viking|faber|macmillan|wiley|springer|elsevier|routledge|oxford|cambridge|"
    r"harvard|yale|princeton|columbia|mit|allen lane|picador|vintage|anchor|bantam|ballantine|"
    r"scribner|free press|publicaffairs|versobooks|verso|little,\s*brown|basic books|"
    r"beacon|pantheon|palgrave|bloomsbury|rowman|zondervan|thames|abrams|houghton mifflin|"
    r"harper\s*&\s*row)\b")
_EDITOR_WORDS = re.compile(r"(?i)^(?:editors?|edited by|translated by|with an? introduction by|"
                           r"introduction by|foreword by|preface by|edited and translated)")
_AUTHOR_MARKER = re.compile(
    r"(?i)\b(?:staff|editors?|edit(?:ed|ion)|translat(?:ed|ors?)|compiled|committee|"
    r"association|society|institute|department|college|center|centre)\b")
_CJK = re.compile(r"[\u3400-\u9fff]")


class BooklistError(Exception):
    """文件无法读取 / 格式不支持 / 没有可交给 AI 的文本。"""


@dataclass
class DocumentChunk:
    text: str
    label: str
    index: int = 0

    def as_dict(self):
        return {"text": self.text, "label": self.label, "index": self.index}


@dataclass
class TitleCandidate:
    """本地预抽的书名：不保证都是书，但《》与编号条目召回率高，交 AI 复核后合并。"""
    title: str
    author: str = ""
    evidence: str = ""
    kind: str = "quote"        # quote（书名号）/ entry（编号条目）/ english（英文引用）
    confidence: str = "high"   # high / medium


@dataclass
class BooklistDocument:
    label: str
    text: str
    chunks: List[DocumentChunk]
    source_kind: str = "text"
    truncated: bool = False
    candidates: List[TitleCandidate] = None

    @property
    def char_count(self) -> int:
        return len(self.text)


def supported_file(path: str) -> bool:
    return str(path or "").lower().endswith(_SUPPORTED_SUFFIXES)


def file_dialog_types():
    return [
        ("书单 / 阅读记录 / 文档",
         "*.pdf *.doc *.docx *.xls *.xlsx *.xlsm *.ods *.csv *.tsv *.txt *.md "
         "*.html *.htm *.epub *.json *.xml *.rtf"),
        ("PDF 文档", "*.pdf"),
        ("Word / Excel / 文本", "*.doc *.docx *.xls *.xlsx *.xlsm *.ods *.csv *.tsv *.txt *.md"),
        ("所有文件", "*.*"),
    ]


def clean_text(text: str) -> str:
    """统一换行、去控制字符和不可见字符，保留中文书名号与编号。"""
    value = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    value = _PAGE_BREAK.sub("\n", value)
    value = _CONTROL.sub(" ", value)
    value = "".join(ch for ch in value if ch in "\n\t" or ord(ch) >= 32)
    value = "\n".join(_SPACES.sub(" ", line).strip() for line in value.split("\n"))
    return _BLANKS.sub("\n\n", value).strip()


def _read_text_file(path: str) -> str:
    raw = open(path, "rb").read()
    for encoding in ("utf-8-sig", "gb18030", "big5", "utf-16", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def _tag_text(node) -> str:
    return "".join(node.itertext())


def _read_docx(path: str) -> str:
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist()
                 if name == "word/document.xml" or
                 (name.startswith("word/") and name.endswith(".xml")
                  and any(part in name for part in ("header", "footer", "footnote", "endnote")))]
        names.sort(key=lambda name: (name != "word/document.xml", name))
        parts = []
        for name in names:
            try:
                root = ElementTree.fromstring(archive.read(name))
            except (ElementTree.ParseError, KeyError):
                continue
            for para in root.iter(_W_NS + "p"):
                line = _tag_text(para).strip()
                if line:
                    parts.append(line)
                elif parts and parts[-1]:
                    parts.append("")
        return "\n".join(parts)


def _read_odt(path: str) -> str:
    with zipfile.ZipFile(path) as archive:
        root = ElementTree.fromstring(archive.read("content.xml"))
    parts = []
    for para in root.iter():
        if para.tag.endswith("}p") or para.tag.endswith("}h"):
            line = _tag_text(para).strip()
            if line:
                parts.append(line)
    return "\n".join(parts)


def _read_xlsx(path: str) -> str:
    """OOXML 工作表：sharedStrings + 所有 sheet*.xml，单元格按行拼成文本。"""
    with zipfile.ZipFile(path) as archive:
        shared: List[str] = []
        if "xl/sharedStrings.xml" in archive.namelist():
            root = ElementTree.fromstring(archive.read("xl/sharedStrings.xml"))
            for item in root.iter(_XML_NS + "si"):
                shared.append(_tag_text(item).strip())
        sheets = sorted(name for name in archive.namelist()
                        if name.startswith("xl/worksheets/sheet") and name.endswith(".xml"))
        lines = []
        for name in sheets:
            if len(lines) > 40_000:
                break
            lines.append("── 工作表 %s ──" % os.path.basename(name))
            root = ElementTree.fromstring(archive.read(name))
            for row in root.iter(_XML_NS + "row"):
                values = []
                for cell in row.iter(_XML_NS + "c"):
                    value = ""
                    kind = cell.get("t")
                    if kind == "inlineStr":
                        node = cell.find(_XML_NS + "is")
                        value = _tag_text(node) if node is not None else ""
                    else:
                        node = cell.find(_XML_NS + "v")
                        raw = _tag_text(node) if node is not None else ""
                        if kind == "s":
                            try:
                                value = shared[int(raw)]
                            except (ValueError, IndexError):
                                value = raw
                        else:
                            value = raw
                    value = value.strip()
                    if value:
                        values.append(value)
                if values:
                    lines.append("\t".join(values))
        return "\n".join(lines)


def _read_legacy_xls(path: str) -> str:
    """BIFF 里的 LABEL / LABELSST / NUMBER / RK / MULRK / FORMULA 字符串兜底。"""
    raw = open(path, "rb").read()
    if not raw.startswith(b"\xd0\xcf\x11\xe0"):
        return _read_text_file(path)
    chunks: List[str] = []
    index = 0
    while index + 4 <= len(raw):
        record_type = int.from_bytes(raw[index:index + 2], "little")
        size = int.from_bytes(raw[index + 2:index + 4], "little")
        body = raw[index + 4:index + 4 + size]
        index += 4 + size
        if len(body) < 6:
            continue
        if record_type == 0x00FD:
            continue
        if record_type == 0x0204:
            length = int.from_bytes(body[4:6], "little")
            payload = body[6:6 + length]
            flags = body[6 + length] if len(body) > 6 + length else 0
            try:
                value = payload.decode("utf-16le" if flags & 1 else "latin-1").strip()
            except UnicodeDecodeError:
                continue
            if len(value) >= 2:
                chunks.append(value)
        elif record_type == 0x0006 and any(32 <= b < 127 or b >= 128 for b in body):
            try:
                value = body.decode("gb18030", "ignore").strip()
            except UnicodeDecodeError:
                continue
            if _TITLE_HINT.search(value):
                chunks.append(value)
    return "\n".join(chunks)


def _read_doc(path: str) -> str:
    """旧 .doc：优先用 Windows COM（若可用），否则抽取 WordDocument 流里的文本片段。"""
    try:
        import win32com.client  # type: ignore
        word = win32com.client.Dispatch("Word.Application")
        word.Visible = False
        try:
            doc = word.Documents.Open(os.path.abspath(path), ReadOnly=True)
            try:
                return doc.Content.Text
            finally:
                doc.Close(False)
        finally:
            word.Quit()
    except Exception:  # noqa: BLE001 - 没有 Word / pywin32 是正常降级路径
        pass
    raw = open(path, "rb").read()
    pieces = []
    for match in re.finditer(rb"(?:[\x20-\x7e]\x00){3,}", raw):
        try:
            value = match.group(0).decode("utf-16le").strip()
        except UnicodeDecodeError:
            continue
        if len(value) >= 3:
            pieces.append(value)
    return "\n".join(pieces)


def _read_rtf(path: str) -> str:
    raw = _read_text_file(path)
    raw = re.sub(r"\\'([0-9a-fA-F]{2})", lambda m: bytes([int(m.group(1), 16)]).decode(
        "gb18030", "ignore"), raw)
    raw = re.sub(r"\\u(-?\d+)\??", lambda m: chr(int(m.group(1)) % 65536), raw)
    raw = re.sub(r"\\[a-zA-Z]+-?\d*\s?", " ", raw)
    return raw.replace("{", " ").replace("}", " ")


def _read_pdf(path: str) -> str:
    """PyMuPDF 文字层；无文字层时提示扫描件，绝不伪造内容。"""
    try:
        import fitz  # PyMuPDF；已在 requirements-zlib-build.txt 中锁定
    except ImportError:
        try:
            from pypdf import PdfReader
        except ImportError as exc:  # pragma: no cover - 依赖缺失由打包检查把关
            raise BooklistError("缺少 PDF 解析组件，请用源码方式运行或重新打包") from exc
        reader = PdfReader(path)
        pages = [(page.extract_text() or "") for page in reader.pages]
    else:
        document = fitz.open(path)
        try:
            pages = [page.get_text("text") or "" for page in document]
        finally:
            document.close()
    useful = [page for page in pages if clean_text(page)]
    if not useful and pages:
        raise BooklistError("这个 PDF 没有可复制的文字层（可能是扫描件）；"
                            "请先用图片找书，或转成带文字层的 PDF / Word / TXT")
    return "\n\n".join("── 第 %d 页 ──\n%s" % (index, page)
                       for index, page in enumerate(pages, 1) if clean_text(page))


def _read_csv(path: str) -> str:
    text = _read_text_file(path)
    delimiter = "\t" if path.lower().endswith((".tsv", ".tab")) else ","
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    except csv.Error:
        return text
    lines = ["\t".join(cell.strip() for cell in row if cell and cell.strip()) for row in rows]
    return "\n".join(line for line in lines if line)


def _read_html(path: str) -> str:
    raw = _read_text_file(path)
    raw = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</tr>|</h\d>", "\n", raw)
    raw = _XML_TAG.sub("\t", raw)
    return html.unescape(raw)


def _read_epub(path: str) -> str:
    with zipfile.ZipFile(path) as archive:
        names = [name for name in archive.namelist()
                 if name.lower().endswith((".xhtml", ".html", ".htm"))]
        parts = []
        for name in sorted(names)[:200]:
            raw = archive.read(name).decode("utf-8", "replace")
            raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
            raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>|</h\d>", "\n", raw)
            parts.append(html.unescape(_XML_TAG.sub("\t", raw)))
        return "\n".join(parts)


def _read_json(path: str) -> str:
    """JSON 书单：把嵌套结构摊成每行一个值，保留键名帮助 AI 找 title/author 字段。"""
    import json
    raw = _read_text_file(path)
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    lines: List[str] = []

    def walk(value, key=""):
        if len(lines) > 20_000:
            return
        if isinstance(value, dict):
            for child_key, child in value.items():
                walk(child, str(child_key))
        elif isinstance(value, list):
            for child in value:
                walk(child, key)
        elif value is not None:
            text = str(value).strip()
            if text:
                lines.append(("%s：%s" % (key, text)) if key else text)
    walk(data)
    return "\n".join(lines)


def extract_file_text(path: str) -> tuple[str, str]:
    """返回 (纯文本, 来源类型)。路径不存在 / 不支持 / 无文本时抛 BooklistError。"""
    path = str(path or "")
    if not os.path.isfile(path):
        raise BooklistError("文件不存在：%s" % (os.path.basename(path) or path))
    suffix = os.path.splitext(path)[1].lower()
    try:
        if suffix in _PDF_SUFFIXES:
            return clean_text(_read_pdf(path)), "PDF"
        if suffix == ".docx":
            return clean_text(_read_docx(path)), "DOCX"
        if suffix == ".doc":
            return clean_text(_read_doc(path)), "DOC"
        if suffix == ".odt":
            return clean_text(_read_odt(path)), "ODT"
        if suffix == ".rtf":
            return clean_text(_read_rtf(path)), "RTF"
        if suffix in (".xlsx", ".xlsm"):
            return clean_text(_read_xlsx(path)), "XLSX"
        if suffix == ".xls":
            return clean_text(_read_legacy_xls(path)), "XLS"
        if suffix == ".ods":
            return clean_text(_read_odt(path)), "ODS"
        if suffix in (".csv", ".tsv"):
            return clean_text(_read_csv(path)), "CSV"
        if suffix in (".html", ".htm", ".xml"):
            return clean_text(_read_html(path)), "HTML"
        if suffix == ".epub":
            return clean_text(_read_epub(path)), "EPUB"
        if suffix == ".json":
            return clean_text(_read_json(path)), "JSON"
        if suffix in _TEXT_SUFFIXES or not suffix:
            return clean_text(_read_text_file(path)), "文本"
    except BooklistError:
        raise
    except Exception as exc:  # noqa: BLE001 - 单个坏文件不应让 GUI 崩溃
        raise BooklistError("读取「%s」失败：%s" % (os.path.basename(path), exc)) from None
    raise BooklistError("暂不支持此格式：%s；请转成 PDF / Word / Excel / TXT 或粘贴文本" % (suffix or "无扩展名"))


# —— 书名候选（本地召回保险）——

def _author_before(text: str, index: int) -> str:
    """取《》前面同一行的作者；识别「[美] 作者」「作者：名」「三种视角：李碧妍」等写法。"""
    start = max(0, text.rfind("\n", 0, index) + 1)
    prefix = text[start:index]
    prefix = re.sub(r"[，,；;：:、\s]+$", "", prefix.strip())
    if not prefix:
        return ""
    # 去掉行首编号与国籍标记，再从右侧取最近的作者名。
    prefix = re.sub(r"^\s*\d{1,3}[\.、．)）]\s*", "", prefix)
    prefix = _NATIONALITY.sub("", prefix).strip()
    for separator in ("：", ":", "，", ",", "；", ";", "、"):
        if separator in prefix:
            prefix = prefix.split(separator)[-1].strip()
    prefix = re.sub(r"\s*(?:著|编著|主编|编|译|撰|选编|校注|等著)\s*$", "", prefix)
    prefix = re.sub(r"^(?:作者|文|推荐人)\s*[:：]?\s*", "", prefix)
    prefix = _NATIONALITY.sub("", prefix).strip()
    prefix = re.sub(r"(?:老师|先生|女士|教授|博士|导演|主播)$", "", prefix).strip()
    if not prefix or len(prefix) > 40:
        return ""
    if re.search(r"\d{3,}|出版社|出版|年第|页$", prefix):
        return ""
    if not re.search(r"[\u4e00-\u9fffA-Za-z]", prefix):
        return ""
    return prefix


def _looks_like_publisher(segment: str) -> bool:
    """出版社名：带 Press / Publishers / Inc 等，或短句里只有知名品牌。

    不能只要出现 “Columbia” 就判出版社："The Columbia History of the World"
    是书名（6 个词，超过短句阀值）。
    """
    if _PUBLISHER_STRONG.search(segment):
        return True
    words = [word for word in re.split(r"\s+", segment.strip()) if word]
    return len(words) <= 5 and bool(_PUBLISHER_BRANDS.search(segment))


def _name_like(segment: str) -> bool:
    """像人名（作者）：≤ 6 个词、无冒号、不含 the/of/for 这类书名常见词。"""
    words = segment.split()
    if not words or len(words) > 6:
        return False
    if ":" in segment or len(segment) > 42:
        return False
    lowered = " %s " % segment.lower()
    # “A.” 是姓名缩写，不能当成英文冠词 a；冠词只在后接小写单词时才算。
    if re.search(r"\b(?:the|of|for|from|with|in|on|to)\b", lowered):
        return False
    if re.search(r"\b(?:a|an)\s+[a-z]", lowered):
        return False
    return bool(re.search(r"[A-Za-z\u4e00-\u9fff]", segment))


def _name_list(segment: str) -> bool:
    """多作者：「A and B」「A, B」「A & B」；用于跳过整行作者。"""
    if not re.search(r"\s(?:and|&)\s|,\s", segment, re.I):
        return False
    parts = re.split(r"\s*(?:,|\band\b|&)\s*", segment, flags=re.I)
    parts = [part for part in parts if part.strip()]
    return 2 <= len(parts) <= 6 and all(_name_like(part) for part in parts)


def _english_title(entry: str) -> tuple[str, str]:
    """从「Author. Title. Publisher. Year.」里取标题与作者；判断不了就返回空。"""
    text = _ENTRY_START.sub("", entry.strip())
    text = re.sub(r"\s+", " ", text).strip()
    text = text.lstrip("([（").strip()
    text = re.sub(r"(?:\s|^)(?:19|20)\d{2}\.?\s*$", "", text).strip()
    text = re.sub(r"\s+\d{1,3}$", "", text)           # 行尾页码
    # 保护人名缩写（John D. Rockefeller / W. W. Norton / E. G.），避免按句号切开。
    protected = re.sub(r"\b([A-Z])\.(?=\s+[A-Z\u4e00-\u9fff])", r"\1·", text)
    segments = [segment.strip(" .") for segment in protected.split(". ") if segment.strip(" .")]
    segments = [segment.replace("·", ".") for segment in segments]
    if not segments:
        return "", ""

    def usable(segment: str) -> bool:
        return not (_YEAR.match(segment) or _EDITOR_WORDS.search(segment)
                    or _looks_like_publisher(segment) or len(segment) < 4
                    or not re.search(r"[A-Za-z]{3,}", segment))

    filtered = [segment for segment in segments if usable(segment)]
    if not filtered:
        return "", ""
    author, start = "", 0
    # 英文引用格式固定是「作者. 书名. 出版社. 年份.」：第一段是人名（可多人）时跳过。
    if len(filtered) >= 2 and (_name_like(filtered[0]) or _name_list(filtered[0])
                              or _AUTHOR_MARKER.search(filtered[0])):
        author, start = filtered[0], 1
    title = filtered[start]
    title = re.sub(r"\s*(?:19|20)\d{2}\.?$", "", title).strip(" .\"“”")
    if len(title) < 6 or title.lower() == (author or "").lower():
        return "", ""
    return title, author.strip(" .\"“”")


def _entry_blocks(text: str) -> List[str]:
    """把文本按「编号 / 项目符号」切成条目，续行合并，供英文引用格式解析。"""
    blocks: List[str] = []
    current: List[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            if current:
                blocks.append(" ".join(current))
                current = []
            continue
        if line.startswith("──"):
            # 分页标记不切断条目：跨页的引用格式仍是一个整体。
            continue
        if _SECTION.match(line):
            if current:
                blocks.append(" ".join(current))
                current = []
            continue
        if _ENTRY_START.match(line):
            if current:
                blocks.append(" ".join(current))
            current = [line]
        elif current:
            current.append(line)
        else:
            current = [line]
    if current:
        blocks.append(" ".join(current))
    return [block for block in blocks if block.strip()]


def extract_title_candidates(text: str) -> List[TitleCandidate]:
    """本地预抽书名：书名号优先，其次编号条目里的英文引用格式；按标题去重。

    结果只用于「召回保险」与给 AI 的核对清单，不代表最终书目；调用方还应过滤
    系列名 / 出版社，并把作者交给 AI 或正则复核。
    """
    from .title_match import normalize
    value = clean_text(text)
    found: List[TitleCandidate] = []
    seen = set()

    def add(candidate: TitleCandidate) -> None:
        key = normalize(candidate.title)
        if not key or key in seen or len(candidate.title) < 2:
            return
        if _PUBLISHER_BRANDS.search(candidate.title) and not _CJK.search(candidate.title) \
                and _looks_like_publisher(candidate.title):
            return
        seen.add(key)
        found.append(candidate)

    for match in _QUOTED.finditer(value):
        title = match.group(1).strip()
        if not title:
            continue
        author = _author_before(value, match.start())
        add(TitleCandidate(title=title, author=author,
                           evidence=value[max(0, match.start() - 40):match.end() + 10].strip(),
                           kind="quote", confidence="high"))

    for block in _entry_blocks(value):
        if "《" in block:
            continue
        title, author = _english_title(block)
        if not title:
            continue
        add(TitleCandidate(title=title, author=author,
                           evidence=block[:160], kind="english", confidence="medium"))
    return found


def _score_lines(lines: Sequence[str]) -> int:
    """给窗口打分：书名号、编号、作者/出版社/荐书/评分等线索越密越优先保留。"""
    return sum(bool(_TITLE_HINT.search(line)) for line in lines)


def _focus_text(text: str, limit: int = MAX_DOCUMENT_CHARS) -> tuple[str, bool]:
    """超长文档只保留书目线索最密的连续窗口，避免把前言/随笔挤掉书单主体。"""
    text = clean_text(text)
    if len(text) <= limit:
        return text, False
    lines = text.split("\n")
    window = max(30, min(500, limit // 80))
    best_start, best_score = 0, -1
    for start in range(0, len(lines), max(1, window // 3)):
        score = _score_lines(lines[start:start + window])
        if score > best_score:
            best_start, best_score = start, score
    kept = "\n".join(lines[best_start:best_start + window])
    if len(kept) > limit:
        kept = kept[:limit]
    return kept.strip(), True


def chunk_text(text: str, *, label: str = "书单", max_chars: int = MAX_CHUNK_CHARS,
               max_chunks: int = MAX_CHUNKS) -> List[DocumentChunk]:
    """按空行 / 行边界切分，每段尽量留出重叠上下文，避免把连续编号书单切坏。"""
    value = clean_text(text)
    paragraphs = [part.strip() for part in re.split(r"\n\s*\n", value) if part.strip()]
    chunks: List[DocumentChunk] = []
    current: List[str] = []
    current_len = 0
    overlap = ""
    for paragraph in paragraphs:
        while len(paragraph) > max_chars:
            if current:
                chunks.append(DocumentChunk("\n\n".join(current), label, len(chunks) + 1))
                current, current_len = [], 0
            part = paragraph[:max_chars]
            chunks.append(DocumentChunk((overlap + "\n" + part).strip(), label, len(chunks) + 1))
            overlap = part[-200:]
            paragraph = paragraph[max_chars:]
        addition = len(paragraph) + (2 if current else 0)
        if current and current_len + addition > max_chars:
            chunks.append(DocumentChunk("\n\n".join(current), label, len(chunks) + 1))
            overlap = "\n".join(current)[-200:]
            current = [overlap, paragraph] if overlap else [paragraph]
            current_len = len("\n\n".join(current))
        else:
            current.append(paragraph)
            current_len += addition
        if len(chunks) >= max_chunks:
            break
    if current and len(chunks) < max_chunks:
        chunks.append(DocumentChunk("\n\n".join(current), label, len(chunks) + 1))
    return chunks


def build_document(path: str = "", *, pasted_text: str = "", label: str = "") -> BooklistDocument:
    """文件 / 粘贴文本统一入口：返回可直接交给 AI 的分段文档与本地书名候选。"""
    if path:
        text, kind = extract_file_text(path)
        name = label or os.path.basename(path)
    else:
        text, kind = clean_text(pasted_text), "粘贴文本"
        name = label or "粘贴书单"
    if len(text) < MIN_TEXT_CHARS:
        raise BooklistError("没有读到可识别的文字；扫描版 PDF 请先 OCR，或把书单内容粘贴到文本框")
    text, truncated = _focus_text(text)
    chunks = chunk_text(text, label=name)
    if not chunks:
        raise BooklistError("没有可交给 AI 的文本段落")
    return BooklistDocument(label=name, text=text, chunks=chunks,
                            source_kind=kind, truncated=truncated,
                            candidates=extract_title_candidates(text))


def books_from_documents(documents: Iterable[BooklistDocument]):
    """兼容辅助：把 AI 返回的 DetectedBook 合并去重（与图片找书同一套数据模型）。"""
    from .title_match import normalize
    books = []
    seen = set()
    for document in documents:
        for book in getattr(document, "books", ()) or ():
            if not isinstance(book, vision_core.DetectedBook):
                continue
            key = normalize(book.title)
            if not key or key in seen:
                continue
            seen.add(key)
            books.append(book)
    return books
