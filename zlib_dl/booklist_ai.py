# -*- coding: utf-8 -*-
"""书单 / 阅读记录 → 书名清单：本地候选 + AI 逐段核对，兼顾齐全与准确。

与 vision.py 共用配置校验、HTTP 会话、脱敏日志、响应字段兼容和 JSON 解析；
本模块只发送**文本**，不发送图片。

为什么不是「全部交给模型」：真实书单常有上百本（例如 139 本的荐书目录），
一次性让模型输出全部书名会被 max_tokens 截断，或只挑出眼熟的十几本。这里改为
1) `booklist_extract.extract_title_candidates()` 先按书名号 / 编号条目 / 英文引用格式
   在本地把候选书名全部抽出来（高召回、可验证）；
2) 把候选清单连同原文一起发给 AI，让它逐条核对（保留 / 修正 / 拒绝）并补充裸书名；
3) 合并「AI 结果 ∪ 未被拒绝的候选」，保证不会因为模型漏看而整段丢书。
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Sequence, Tuple

from . import vision as vision_core
from .booklist_extract import (BooklistDocument, DocumentChunk, TitleCandidate,
                               chunk_text, extract_title_candidates)
from .logs import log
from .title_match import normalize

BOOKLIST_PROMPT = """你是严谨的中文书目整理助手。输入是一段书单、阅读记录、他人荐书文章、
论坛帖子、表格或粘贴文本，另附「程序预抽候选」——由程序按书名号与英文引用格式挑出的书名，
召回高但仍可能有错、也可能有遗漏。

任务：找出**这段原文里所有明确出现、可供检索的书籍**，逐本输出，不要总结、不要挑选。

完整性（最重要）：
- 原文有多少本就要输出多少本。编号条目、书名号、表格里的书名行、引文括注通常一 一对应一本书；
  原文 100 本时输出 100 本，不要只给眼熟的十几本。
- 一行里用顿号 / 逗号 / 分号连续列举多个书名时逐本拆开；中英文两个书名指向同一本书时
  保留中文书名，把英文名放进 original_title。
- 候选清单要逐条核对：属于书的保留（可修正书名 / 作者 / 译者），不属于书的原样写进 rejected。

准确性：
1. 只输出原文有证据的书名；不补全、不据作者推测、不编造、不翻译。
2. 排除：文章 / 章节标题、分类名、作者 / 译者 / 出版社、网站 / 频道 / 视频 / 播客 / 电视剧 /
   专栏名、日期、评分、阅读状态、正文句子、推荐语、丛书名、期刊名、纯地名 / 人名。
   若书名本身含出版社名（如《商务印书馆百年》），仍按书名保留。
3. 中国古代典籍（如《资治通鉴》、旧唐书）是书目时照常输出，多本并列时逐本拆开。
4. 作者只取书名外的署名；国籍标注、译者、出版社不进作者；不确定就留空。
5. confidence：书名号 / 编号书单 / 表格书名列 / 英文引用格式为 high；正文顺带提及、
   裸书名为 medium；字形不清、疑似但证据不足为 low（仍要输出）。

只输出一个 JSON 对象：
{"books":[{"title":"书名","original_title":"原文英文名或空字符串","author":"作者或空字符串",
           "confidence":"high|medium|low","evidence":"原文中最短的可定位片段（≤60字）"}],
 "rejected":["候选里不是书的原文"]}
不要输出解释、Markdown 代码块或任何额外文字；确实没有书时返回 {"books":[],"rejected":[]}。
"""

MAX_SPLIT_DEPTH = 3          # 输出被截断时递归对半切分的最深层数
MIN_SPLIT_CHARS = 700        # 再小就不切了，避免把一条书目切成两半


class _TruncatedResponse(Exception):
    """模型输出被 max_tokens 截断：需要把这段原文切小后重试。"""


def _candidate_lines(candidates: Sequence[TitleCandidate], limit: int = 240) -> str:
    lines = []
    for index, item in enumerate(list(candidates)[:limit], 1):
        author = (" / " + item.author) if item.author else ""
        lines.append("%d. %s%s" % (index, item.title, author))
    return "\n".join(lines)


def build_messages(chunk: DocumentChunk, *, extra_hint: str = "",
                   compact: bool = False, part: int = 1, total: int = 1,
                   candidates: Sequence[TitleCandidate] = ()) -> List[Dict[str, Any]]:
    hint = str(extra_hint or "").strip()[:300]
    header = BOOKLIST_PROMPT
    if hint:
        header += "\n用户补充说明：" + hint
    if total > 1:
        header += ("\n这是第 %d / %d 段；只处理本段原文，跨段重复会在程序里合并。"
                   "不要为了凑数输出本段没有出现的书。" % (part, total))
    label = str(chunk.label or "书单")[:120]
    checklist = _candidate_lines(candidates)
    if checklist:
        header += ("\n\n程序预抽候选（%d 条，必须逐条核对；不是书的写进 rejected）：\n%s"
                   % (len(candidates), checklist))
    user = ("来源标签：%s\n以下是原文，开始整理书目：\n---\n%s\n---"
            % (label, str(chunk.text or "")))
    if compact:
        return [{"role": "user", "content": header + "\n\n" + user}]
    return [{"role": "system", "content": "你是严谨的中文书目整理助手；只依据原文证据抽取书名，"
                                          "按原文顺序逐本输出，不遗漏、不编造，只输出请求的 JSON。"},
            {"role": "user", "content": header + "\n\n" + user}]


def build_payload(model: str, messages: Sequence[Dict[str, Any]], *, json_mode: bool,
                  max_tokens: int = vision_core.COMPAT_MAX_TOKENS) -> Dict[str, Any]:
    return vision_core.build_payload(model, messages, json_mode=json_mode, max_tokens=max_tokens)


def _looks_like_non_book(title: str, chunk: DocumentChunk) -> bool:
    """方括号 / 全角方括号里的视频节目、纯 URL 不算书。"""
    text = str(chunk.text or "")
    key = normalize(title)
    if not key:
        return True
    for match in re.finditer(r"[\[［【][^\]］】]{2,80}[\]］】]", text):
        if normalize(title) in normalize(match.group(0)) and (
                "油管" in text[max(0, match.start() - 30):match.start()]
                or "B站" in text[max(0, match.start() - 30):match.start()]
                or "http" in match.group(0) or "://" in match.group(0)):
            return True
    return key.startswith("http") or key.startswith("www")


def _has_text_evidence(title: str, entry: Dict[str, Any], chunk: DocumentChunk) -> bool:
    """书名本身或 evidence 必须在原文出现；不替代 AI 判断，只挡明显的臆造。"""
    key = normalize(title)
    if not key or len(key) < 2:
        return False
    text = normalize(str(chunk.text or ""))
    if key in text:
        return True
    evidence = str(entry.get("evidence") or "").strip()
    if not evidence:
        return False
    evidence_key = normalize(evidence)
    # evidence 必须是原文片段，且包含该书名（防止「示例里的原则」这类解释）。
    return bool(evidence_key) and key in evidence_key and evidence_key[:40] in text


def _same_title(left: str, right: str) -> bool:
    """同一本书的简写 / 全称：完全相同、副标题缀接，或高度相似。"""
    if not left or not right:
        return False
    a, b = normalize(left), normalize(right)
    if not a or not b:
        return False
    if a == b:
        return True
    # 编号 / 卷次不同的书名是两本书（如「书名01」「书名02」）。
    numbers_a = re.findall(r"\d+", a)
    numbers_b = re.findall(r"\d+", b)
    if numbers_a and numbers_b and numbers_a != numbers_b:
        return False
    # 副标题缀接：用未去标点的原文判断，否则冒号已被 normalize 抹掉。
    raw_a, raw_b = str(left).strip(), str(right).strip()
    short_raw, long_raw = (raw_a, raw_b) if len(raw_a) <= len(raw_b) else (raw_b, raw_a)
    if long_raw.startswith(short_raw) and \
            long_raw[len(short_raw):len(short_raw) + 1] in ":：—–-（）()《》":
        return True
    short, long = (a, b) if len(a) <= len(b) else (b, a)
    if long.startswith(short) and long[len(short):len(short) + 1] in ":：—–-（）()":
        return True
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio() >= 0.9


def _payload_from_content(content: Any) -> Any:
    data = {"choices": [{"message": content if isinstance(content, dict) else {"content": content}}]}
    fields = vision_core._message_fields(data)
    raw_text = vision_core._content_text(fields[0][1]) if fields else ""
    try:
        return vision_core._json_from_text(raw_text)
    except vision_core.VisionResponseError:
        return {}


def parse_chunk_payload(content: Any, *, chunk: DocumentChunk
                        ) -> Tuple[List[vision_core.DetectedBook], List[str]]:
    """解析一段响应，返回 (书名, 被模型拒绝的候选)。

    复用 vision 的多字段 / 代码块 / reasoning_content 兼容与系列名过滤，再复核原文证据。
    """
    data = {"choices": [{"message": content if isinstance(content, dict) else {"content": content}}]}
    try:
        result = vision_core.BookVisionService._parse_response(data)
    except vision_core.VisionNoBooksError:
        # books 为空是合法结果（本段没有书）；但 rejected 仍要保留，否则候选无法被排除。
        result = []
    payload = _payload_from_content(content)
    raw_books = payload.get("books") if isinstance(payload, dict) else (
        payload if isinstance(payload, list) else [])
    entries = [item for item in raw_books if isinstance(item, dict)] if isinstance(raw_books, list) else []
    rejected = payload.get("rejected") if isinstance(payload, dict) else None
    rejected = [str(item).strip() for item in rejected
                if str(item or "").strip()] if isinstance(rejected, list) else []
    exact = []
    for book in result:
        title = str(book.title or "").strip()
        matching = [entry for entry in entries
                    if normalize(str(entry.get("title") or "")) == normalize(title)]
        if matching and any(_has_text_evidence(title, entry, chunk) for entry in matching):
            exact.append(book)
        elif not entries:
            exact.append(book)
    return [book for book in exact if not _looks_like_non_book(book.title, chunk)], rejected


def parse_chunk_books(content: Any, *, chunk: DocumentChunk) -> List[vision_core.DetectedBook]:
    """兼容旧调用：只返回书名。"""
    return parse_chunk_payload(content, chunk=chunk)[0]


def _split_chunk(chunk: DocumentChunk) -> List[DocumentChunk]:
    """在最近的换行处把一段对半切开，用于输出被截断时重试。"""
    text = chunk.text
    middle = len(text) // 2
    cut = text.rfind("\n", 0, middle)
    if cut < len(text) // 4:
        cut = text.find("\n", middle)
    if cut <= 0:
        cut = middle
    left, right = text[:cut].strip(), text[cut:].strip()
    if not left or not right:
        return [chunk]
    return [DocumentChunk(left, chunk.label, chunk.index),
            DocumentChunk(right, chunk.label, chunk.index)]


class BooklistAIService:
    """把分段文本逐段发给 AI；每段沿用视觉服务的凭据、代理、脱敏与重试机制。"""

    def __init__(self, vision_service=None, *, settings_provider=None):
        self.vision = vision_service
        self._settings_provider = settings_provider
        self.last_stats: Dict[str, int] = {}

    def _service(self):
        if self.vision is not None:
            return self.vision
        return vision_core.BookVisionService(settings_provider=self._settings_provider)

    def _settings(self):
        if self.vision is not None:
            return self.vision._settings_provider()
        return self._settings_provider()

    def has_api_key(self) -> bool:
        return bool(self._service().has_api_key())

    def _request_chunk(self, service, chunk: DocumentChunk, *, model: str,
                       extra_hint: str, json_mode: bool, part: int, total: int,
                       kwargs: Dict[str, Any]) -> Tuple[List[vision_core.DetectedBook], List[str]]:
        candidates = extract_title_candidates(chunk.text)
        messages = build_messages(chunk, extra_hint=extra_hint, part=part, total=total,
                                  candidates=candidates)
        payload = build_payload(model, messages, json_mode=json_mode)
        try:
            data = service._post(payload, **kwargs)
        except vision_core.VisionError as exc:
            if "response_format" in payload and (
                    "400" in str(exc) or "422" in str(exc) or "请求被拒绝" in str(exc)):
                log.info("书单 AI：服务端不支持 JSON 输出模式，关闭后重试一次")
                data = service._post(payload, fallback_json_off=True, **kwargs)
            else:
                raise
        choices = data.get("choices") or []
        finish = str((choices[0] or {}).get("finish_reason") or "") if choices else ""
        if finish == "length":
            raise _TruncatedResponse()
        content = vision_core.BookVisionService._message_content(data)
        try:
            return parse_chunk_payload(content, chunk=chunk)
        except vision_core.VisionNoBooksError:
            return [], []
        except vision_core.VisionResponseError as exc:
            log.warning("书单 AI：标准响应未解析出书名（%s），改用兼容请求重试一次",
                        vision_core._preview(exc, 200))
            compat = build_payload(model, build_messages(chunk, extra_hint=extra_hint,
                                                        compact=True, part=part, total=total,
                                                        candidates=candidates),
                                   json_mode=False)
            data = service._post(compat, **kwargs)
            choices = data.get("choices") or []
            if choices and str((choices[0] or {}).get("finish_reason") or "") == "length":
                raise _TruncatedResponse()
            try:
                return parse_chunk_payload(
                    vision_core.BookVisionService._message_content(data), chunk=chunk)
            except vision_core.VisionNoBooksError:
                return [], []

    def _candidates_for(self, chunk: DocumentChunk) -> List[TitleCandidate]:
        try:
            return extract_title_candidates(chunk.text)
        except (ValueError, TypeError):  # pragma: no cover - 防御性：候选失败不影响 AI
            return []

    def _merge(self, chunk: DocumentChunk, books: Sequence[vision_core.DetectedBook],
               rejected: Iterable[str], candidates: Sequence[TitleCandidate],
               *, label: str) -> Tuple[List[vision_core.DetectedBook], List[vision_core.DetectedBook]]:
        """返回 (AI 结果, 本地补全)；AI 优先，补上「模型没有拒绝、也没有输出」的候选。"""
        rejected_keys = {normalize(item) for item in rejected if normalize(item)}
        kept_ai: List[vision_core.DetectedBook] = []
        supplement: List[vision_core.DetectedBook] = []

        def existing(title: str):
            for book in kept_ai + supplement:
                if _same_title(book.title, title):
                    return book
            return None

        for book in books:
            if _looks_like_non_book(book.title, chunk):
                continue
            book.source = book.source or label
            found = existing(book.title)
            if found is not None:
                if not found.author and book.author:
                    found.author = book.author
                continue
            kept_ai.append(book)
        for candidate in candidates:
            key = normalize(candidate.title)
            if not key or key in rejected_keys:
                continue
            found = existing(candidate.title)
            if found is not None:
                # 原文里的全称（含副标题）比模型简写更完整，用原文名替换。
                if len(normalize(candidate.title)) > len(normalize(found.title)):
                    found.title = candidate.title
                if not found.author and candidate.author:
                    found.author = candidate.author
                continue
            supplement.append(vision_core.DetectedBook(
                title=candidate.title, author=candidate.author,
                confidence=candidate.confidence, source=label))
        return kept_ai, supplement

    def recognize_document(self, document: BooklistDocument, *, extra_hint: str = "",
                           cancel=None, progress=None) -> List[vision_core.DetectedBook]:
        service = self._service()
        settings = self._settings()
        base_url, model, key = vision_core.resolve_credentials(settings, api_key=service._key())
        if not key:
            raise vision_core.VisionConfigError(
                "尚未填写 AI API Key：请在「设置 → AI 识别」里填写，或用环境变量 ZLIB_VISION_API_KEY")
        chunks: Sequence[DocumentChunk] = list(document.chunks)
        kwargs = dict(timeout=float(getattr(settings, "vision_timeout", vision_core.DEFAULT_TIMEOUT)),
                      use_proxy=bool(getattr(settings, "vision_use_proxy", False)),
                      proxy=str(getattr(settings, "proxy", "") or ""), cancel=cancel)
        json_mode = bool(getattr(settings, "vision_json_mode", False))
        found: List[vision_core.DetectedBook] = []
        seen: set = set()
        stats = {"chunks": 0, "ai_books": 0, "candidates": 0, "supplemented": 0,
                 "rejected": 0, "failed_chunks": 0}

        def absorb(books: Sequence[vision_core.DetectedBook], *, from_ai: bool) -> int:
            added = 0
            for book in books:
                title_key = normalize(book.title)
                if not title_key:
                    continue
                duplicate = next((item for item in found if _same_title(item.title, book.title)),
                                 None)
                if duplicate is not None:
                    if len(title_key) > len(normalize(duplicate.title)):
                        duplicate.title = book.title
                    if not duplicate.author and book.author:
                        duplicate.author = book.author
                    continue
                found.append(book)
                added += 1
                if from_ai:
                    stats["ai_books"] += 1
                else:
                    stats["supplemented"] += 1
            return added

        def walk(chunk: DocumentChunk, depth: int) -> None:
            if cancel is not None and cancel.is_set():
                return
            stats["chunks"] += 1
            candidates = self._candidates_for(chunk)
            stats["candidates"] += len(candidates)
            try:
                books, rejected = self._request_chunk(
                    service, chunk, model=model, extra_hint=extra_hint,
                    json_mode=json_mode, part=len(chunks), total=len(chunks), kwargs=kwargs)
            except _TruncatedResponse:
                if depth < MAX_SPLIT_DEPTH and len(chunk.text) > MIN_SPLIT_CHARS:
                    log.info("书单 AI：本段输出被截断，切成两段重试（第 %d 层）", depth + 1)
                    for half in _split_chunk(chunk):
                        walk(half, depth + 1)
                    return
                log.warning("书单 AI：本段输出仍被截断，改用本地候选兜底")
                ai_part, local_part = self._merge(chunk, [], (), candidates, label=document.label)
                absorbed = absorb(ai_part, from_ai=True) + absorb(local_part, from_ai=False)
                if progress is not None:
                    progress(stats["chunks"], len(chunks), absorbed, "输出被截断，已用本地候选兜底")
                return
            except vision_core.VisionError as exc:
                stats["failed_chunks"] += 1
                log.warning("书单 AI：本段请求失败（%s），改用本地候选兜底",
                            vision_core._preview(exc, 160))
                ai_part, local_part = self._merge(chunk, [], (), candidates, label=document.label)
                absorbed = absorb(ai_part, from_ai=True) + absorb(local_part, from_ai=False)
                if progress is not None:
                    progress(stats["chunks"], len(chunks), absorbed, "AI 请求失败，已用本地候选兜底")
                return
            stats["rejected"] += len(rejected)
            ai_part, local_part = self._merge(chunk, books, rejected, candidates,
                                              label=document.label)
            absorbed = absorb(ai_part, from_ai=True) + absorb(local_part, from_ai=False)
            if progress is not None:
                progress(stats["chunks"], len(chunks), absorbed, "")

        for chunk in chunks:
            walk(chunk, 0)
        self.last_stats = dict(stats)
        log.info("书单 AI 完成：%s 共 %d 段，AI 输出 %d 本，候选 %d 条，补全 %d 本，拒绝 %d 条，"
                 "失败 %d 段，最终 %d 本",
                 document.label, stats["chunks"], stats["ai_books"], stats["candidates"],
                 stats["supplemented"], stats["rejected"], stats["failed_chunks"], len(found))
        return found

    def test_connection(self) -> str:
        return self._service().test_connection()
