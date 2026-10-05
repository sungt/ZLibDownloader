# -*- coding: utf-8 -*-
"""单本书下载流程：download_book(config, reporter, control) -> DownloadResult。

流程：续期 Cookie → 打开 Reader → 读取目录 → 逐章抓取/校验/落盘（断点续传）
→ 脚注图标兜底 → 选封面 → 打包 EPUB → 自检。

- 文字日志写 logging（logs.log），由 CLI 打印或由 GUI 显示；
- 进度通过 reporter（events.DownloadReporter）以结构化事件报告；
- 停止/暂停/跳过由 control（control.JobControl）控制；
- 返回码：0 成功；2 有章节失败/磁盘校验未通过（不打包，可断点续传）。
  登录、权限、网络等致命错误以 WeReadError 子类抛出；用户停止抛 KeyboardInterrupt，
  跳过当前书抛 control.SkipCurrentBook。
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

from .assets import _load_note_icon, download_chapter_assets, download_remote_images, rewrite_image_sources
from .client import WeReadClient
from .config import DEFAULT_OUT_ROOT
from .control import AnyEvent, JobControl, check_cancel, interruptible_sleep
from .cookies import api_login_state, default_cookie_path, log_cookie_status
from .cover import _image_dimensions, normalize_cover_url, select_cover_data
from .epub import build_epub, choose_epub_output_path
from .errors import EpubBuildError, LockedChapterError, ParseError, PermissionDeniedError, WeReadError
from .events import CH_CACHED, CH_DONE, CH_FAILED, CH_START, BookMeta, ChapterEvent, DownloadReporter, EpubBuilt
from .logs import log
from .postprocess import body_fragment_count, chapter_body_quality, convert_numeric_footnotes, dedup_tag_attributes, extract_body, fix_undefined_entities, replace_reader_builtin_images
from .protocol import md5_hex, parse_book_ref, reader_url_for
from .reader import Chapter, FetchError, fetch_catalog, fetch_chapter_xhtml, open_reader_state, readable_chapters
from .workspace import Workspace

MAX_CHAPTER_ATTEMPTS = 4
MAX_WORKERS = 3
CSS_MAX_TRIES = 3


@dataclass
class DownloadConfig:
    """一次单本下载的全部参数（与命令行选项一一对应）。"""
    book: str                                   # bookId / Reader 链接 / bookDetail 链接
    cookie_file: Optional[str] = field(default_factory=lambda: default_cookie_path())
    cookie_string: Optional[str] = None
    out_root: str = DEFAULT_OUT_ROOT
    list_only: bool = False                     # 只列目录
    limit: int = 0                              # 只下载前 N 章（0 = 不限）
    skip: int = 0                               # 跳过前 N 章
    sleep: float = 0.3                          # 分片请求间隔
    chapter_sleep: float = 0.8                  # 章节间隔
    fresh: bool = False                         # 忽略断点全部重下
    no_renew: bool = False                      # 跳过 Cookie 续期
    keep_workspace: bool = False                # 成功后保留 .resume 工作区
    dump_meta: bool = False                     # 额外导出 meta.json
    workers: int = 1                            # 并发章节数（实验，1~3）


@dataclass
class DownloadResult:
    code: int                                   # 0 成功；2 章节失败/未打包
    book_id: str = ""
    title: str = ""
    author: str = ""
    epub_path: str = ""
    problems: List[str] = field(default_factory=list)     # EPUB 自检问题
    downloaded: int = 0                         # 本次新下载章数
    cached: int = 0                             # 断点命中章数
    failed_chapters: List[Tuple[int, str, str]] = field(default_factory=list)  # (序号, 标题, 原因)
    locked_chapters: List[Tuple[int, str]] = field(default_factory=list)       # 无阅读权限（只给试读片段）
    logged_in: Optional[bool] = None
    chapters: List[Chapter] = field(default_factory=list)


class _Ctx:
    """单本下载过程中各章共享的状态（并发时由锁保护）。"""

    def __init__(self, client: WeReadClient, ws: Workspace, book_id: str, config: DownloadConfig,
                 css: str) -> None:
        self.client = client
        self.ws = ws
        self.book_id = book_id
        self.config = config
        self.css = css
        self.css_tries = 0
        self.content_format = ["auto"]
        self.lock = threading.Lock()          # css / 计数
        self.locked = False                   # 已发现无权限章节：其余未下章节不再请求
        self.lock_renew_tried = False         # 遇到试读片段时只续期重试一次
        self.asset_lock = threading.Lock()    # 图片落盘与 src_map


def download_book(config: DownloadConfig, reporter: Optional[DownloadReporter] = None,
                  control: Optional[JobControl] = None) -> DownloadResult:
    """下载一本书。control 不为 None 时在本线程绑定停止/暂停/跳过信号。"""
    if control is None:
        return _download_book(config, reporter or DownloadReporter())
    with control.bound():
        return _download_book(config, reporter or DownloadReporter())


def _download_book(config: DownloadConfig, reporter: DownloadReporter) -> DownloadResult:
    book_id = parse_book_ref(str(config.book or "").strip())
    if not book_id or not book_id.isdigit():
        raise ParseError("无法从 %r 解析出数字 bookId" % config.book)

    # 输出直接放 out_root 根目录；断点工作区用隐藏的 .resume-{bookId}（成功后删除）。
    outdir = config.out_root
    os.makedirs(outdir, exist_ok=True)
    ws = Workspace(os.path.join(outdir, ".resume-%s" % book_id))
    client = WeReadClient(config.cookie_file, config.cookie_string)
    if config.cookie_file and not config.cookie_string:
        log_cookie_status(config.cookie_file)

    if not config.no_renew:
        try:
            if client.renew():
                log.info("  [cookie] 续期成功")
            else:
                log.info("  [cookie] 续期返回非成功（%s），继续使用现有 cookie" % _renew_detail(client))
        except Exception as e:
            log.info("  [cookie] 续期失败（继续使用现有 cookie）: %s" % str(e)[:120])

    # ── Reader 会话 ──
    first_reader_url = reader_url_for(book_id)
    log.info("  打开 Reader: %s" % first_reader_url)
    state = open_reader_state(client, first_reader_url)
    book_id = book_id or state.book_id
    log.info("  《%s》 %s (bookId=%s)" % (state.book_title, state.author, book_id))
    login = api_login_state(client)
    _log_access_preflight(state, login)

    # ── 目录 ──
    record, chapters = fetch_catalog(client, book_id, first_reader_url)
    chapters = readable_chapters(chapters)
    if not chapters:
        raise ParseError("目录为空")
    book_obj = record.get("book", {}) or {}
    title = book_obj.get("title") or record.get("title") or state.book_title
    author = book_obj.get("author") or record.get("author") or state.author
    cover_url_raw = book_obj.get("cover") or record.get("cover") or state.cover or ""
    total_words = sum(c.words for c in chapters)
    log.info("  共 %d 章 / 约 %s 字" % (len(chapters), format(total_words, ",")))
    reporter.book_meta(BookMeta(book_id=book_id, title=title, author=author,
                                chapter_count=len(chapters), word_count=total_words))
    result = DownloadResult(code=0, book_id=book_id, title=title, author=author, chapters=chapters,
                            logged_in=login.logged_in)

    if config.list_only:
        for i, c in enumerate(chapters, 1):
            log.info("  %3d. %s%s (%s 字)" % (i, "  " * (c.level - 1), c.title, format(c.words, ",")))
        return result

    selected = chapters[config.skip:]
    if config.limit:
        selected = selected[:config.limit]
    if not selected:
        raise ParseError("没有选中任何章节")
    # checkpoint 用全局序号，保证 --skip 续传一致
    index_of = {id(c): i for i, c in enumerate(chapters, 1)}

    if config.fresh:
        shutil.rmtree(ws.root, ignore_errors=True)
        ws = Workspace(ws.root)
    ctx = _Ctx(client, ws, book_id, config, css=ws.load_css())
    t_start = time.time()

    # ── 逐章下载 ──
    todo: List[Tuple[int, Chapter]] = []
    for chapter in selected:
        check_cancel()
        gi = index_of[id(chapter)]
        if ws.chapter_valid(gi, chapter):
            label = _label(gi, len(chapters), chapter)
            log.info("  → %s" % label)
            log.info("  ✓ %s（checkpoint 命中，跳过）" % label)
            result.cached += 1
            reporter.chapter(ChapterEvent(gi, len(chapters), chapter.title, CH_CACHED))
        else:
            todo.append((gi, chapter))

    def run_one(gi: int, chapter: Chapter) -> bool:
        """处理一章；返回是否真的发出了网络请求（用于决定是否需要章节间隔）。"""
        if ctx.locked:
            # 已确认当前会话无权限：后续章节同样只会返回试读片段，不再请求。
            with ctx.lock:
                result.locked_chapters.append((gi, chapter.title))
            reporter.chapter(ChapterEvent(gi, len(chapters), chapter.title, CH_FAILED, "无阅读权限（未请求）"))
            return False
        label = _label(gi, len(chapters), chapter)
        log.info("  → %s" % label)
        reporter.chapter(ChapterEvent(gi, len(chapters), chapter.title, CH_START))
        try:
            detail = _download_chapter(ctx, gi, chapter)
        except LockedChapterError as e:
            with ctx.lock:
                ctx.locked = True
                result.locked_chapters.append((gi, chapter.title))
            log.info("  ✗ %s — %s；其余未下载章节不再请求" % (label, e))
            reporter.chapter(ChapterEvent(gi, len(chapters), chapter.title, CH_FAILED, str(e)))
            return True
        except Exception as e:
            reason = str(e)[:160]
            with ctx.lock:
                result.failed_chapters.append((gi, chapter.title, reason))
            log.info("  ✗ %s — %s" % (label, reason))
            reporter.chapter(ChapterEvent(gi, len(chapters), chapter.title, CH_FAILED, reason))
            return True
        with ctx.lock:
            result.downloaded += 1
        log.info("  ✓ %s（%s）" % (label, detail))
        reporter.chapter(ChapterEvent(gi, len(chapters), chapter.title, CH_DONE, detail))
        return True

    workers = max(1, min(MAX_WORKERS, int(config.workers or 1)))
    if workers == 1 or len(todo) <= 1:
        for seq, (gi, chapter) in enumerate(todo, 1):
            check_cancel()
            requested = run_one(gi, chapter)
            if requested and config.chapter_sleep and seq < len(todo):
                interruptible_sleep(config.chapter_sleep)
    else:
        log.info("  [并发] %d 个章节线程（实验功能）" % workers)
        _run_parallel(todo, run_one, workers, config.chapter_sleep)

    # ── 无阅读权限：明确说明原因（已下载的可读章节保留在断点工作区）──
    if result.locked_chapters:
        result.locked_chapters.sort()
        raise PermissionDeniedError(_locked_message(state, result, len(chapters)))  # 用 result.logged_in

    # ── 有失败章不打包残缺 EPUB ──
    if result.failed_chapters:
        result.failed_chapters.sort()
        log.info("\n  ⚠️ %d 章失败，不生成残缺 EPUB。修复后重跑即可断点续传：" % len(result.failed_chapters))
        for gi, ch_title, err in result.failed_chapters[:20]:
            log.info("     - [%d] %s: %s" % (gi, ch_title[:40], err))
        result.code = 2
        return result

    # 打包前从磁盘重新全量校验（防外部删文件/checkpoint 损坏）
    missing = [gi for gi, c in enumerate(chapters, 1) if c in selected and not ws.chapter_valid(gi, c)]
    if missing:
        log.info("\n  ⚠️ 磁盘校验发现 %d 章不完整: %s，请重跑续传" % (len(missing), missing[:10]))
        result.code = 2
        return result

    _ensure_note_icon(ws, chapters, selected)

    # ── 封面 ──
    cover_data, cover_src, cover_source_label = select_cover_data(
        client, ws, chapters, cover_url_raw, first_reader_url)
    if cover_data is not None:
        w, h = _image_dimensions(cover_data)
        log.info("  [cover] 来源：%s" % cover_source_label)
        size_info = (" / %dx%d" % (w, h)) if w and h else ""
        log.info("  [cover] 已取得封面：%s / %d KB%s / 将写入独立最终封面文件"
                 % (cover_src[:100], len(cover_data) // 1024, size_info))
        if "device_phone_frontcover" in cover_src.lower():
            log.info("  [cover] ✓ 已优先采用微信读书原始 device_phone_frontcover")
    else:
        log.info("  [cover] ⚠ 未取得有效封面；为避免误用正文插图，本次不猜测封面")

    # ── 打包（只打包 selected 范围；续传全集时 selected == chapters）──
    pack_chapters = selected if (config.skip or config.limit) else chapters
    out_path, renamed_for_conflict = choose_epub_output_path(outdir, title, book_id)
    if renamed_for_conflict:
        log.info("  [output] 检测到同名但不同 bookId 的 EPUB，已避免覆盖：%s" % os.path.basename(out_path))
    view = _PackView(ws, chapters, pack_chapters)
    try:
        out_path, problems = build_epub(out_path, title, author, book_id, reader_url_for(book_id),
                                        pack_chapters, view, ctx.css, cover_data)
    except WeReadError:
        raise
    except Exception as exc:
        raise EpubBuildError(str(exc)) from exc
    result.epub_path, result.problems = out_path, list(problems)

    if config.dump_meta:
        with open(os.path.join(outdir, "meta.json"), "w", encoding="utf-8") as fp:
            json.dump({
                "bookId": book_id, "title": title, "author": author,
                "cover": normalize_cover_url(cover_url_raw), "readerUrl": reader_url_for(book_id),
                "chapters": [{"uid": c.uid, "title": c.title, "level": c.level, "words": c.words}
                             for c in chapters],
                "epub": out_path,
            }, fp, ensure_ascii=False, indent=2)

    size = os.path.getsize(out_path)
    elapsed = time.time() - t_start
    log.info("\n  ✅ 完成: %s" % out_path)
    log.info("     %d 章（新下 %d / 续传跳过 %d）/ %.1f KB / 用时 %ds" % (
        len(pack_chapters), result.downloaded, result.cached, size / 1024, elapsed))
    reporter.epub_built(EpubBuilt(out_path, list(problems), book_id))
    if problems:
        log.info("  ⚠️ EPUB 校验发现 %d 个问题:" % len(problems))
        for p in problems[:10]:
            log.info("     - %s" % p)
    else:
        log.info("  ✓ EPUB 结构校验通过")
        if not config.keep_workspace:
            shutil.rmtree(ws.root, ignore_errors=True)
            log.info("  ✓ 已清理工作区（--keep-workspace 可保留）")

    client.persist_cookies()
    return result


def _renew_detail(client: WeReadClient) -> str:
    info = getattr(client, "last_renew_result", None) or {}
    code = info.get("errCode", info.get("errcode"))
    msg = info.get("errMsg") or info.get("errmsg") or ""
    if code is None and not msg:
        return "服务器未说明原因"
    return "errCode=%s%s" % (code, (" " + str(msg)[:60]) if msg else "")


def _log_access_preflight(state, login) -> None:
    """打开 Reader 后立刻说明登录状态与本书权限，失败时用户一眼能看出原因。"""
    if login.logged_in is True:
        log.info("  [cookie] 登录状态：%s" % login.detail)
    elif login.logged_in is False:
        log.info("  [cookie] ⚠ 登录状态：%s——Cookie 已失效且续期未成功。"
                 "免费书可正常下载；付费/会员书只能拿到试读章节。请重新导出 Cookie。" % login.detail)
    else:
        log.info("  [cookie] 登录状态：%s" % login.detail)
    flags = state.book_flags or {}
    if flags.get("soldout") == 1 and not flags.get("paid"):
        log.info("  [book] ⚠ 本书已下架：未曾购买过的账号无法阅读试读以外的章节")
    elif flags.get("free") == 0 and not flags.get("paid") and flags.get("maxFreeChapter"):
        log.info("  [book] 本书为付费书（账号未单独购买），可免费试读前 %s 章；"
                 "其余章节需要购买或能覆盖本书的会员卡" % flags.get("maxFreeChapter"))


def _locked_message(state, result: "DownloadResult", total: int) -> str:
    first_gi = result.locked_chapters[0][0]
    n_locked = len(result.locked_chapters)
    have = result.downloaded + result.cached
    head = "第 %d 章起共 %d 章只返回试读片段（已保存可读的 %d 章，可断点续传）。" % (first_gi, n_locked, have)
    flags = state.book_flags or {}
    if result.logged_in is False:
        return head + ("原因：当前 Cookie 未登录（游客身份），自动续期也未成功。"
                       "请在浏览器登录 weread.qq.com 后重新导出 Cookie，或在程序里“粘贴 Cookie”更新，然后重试。")
    if flags.get("soldout") == 1 and not flags.get("paid"):
        return head + "原因：本书已下架，未曾购买过的账号无法再阅读，重试无效。"
    return head + ("原因：当前账号没有这本书的阅读权限——需要购买，或需要能覆盖本书的会员卡"
                   "（付费会员卡/体验卡）。可在微信读书网页或 App 中打开对应章节确认能否读全文。")


def _label(gi: int, total: int, chapter: Chapter) -> str:
    return "[%d/%d] %s" % (gi, total, chapter.title[:40])


def _download_chapter(ctx: _Ctx, gi: int, chapter: Chapter) -> str:
    """抓取、校验、后处理并落盘一章；返回日志用的简短说明。失败抛异常。"""
    client, ws, config = ctx.client, ctx.ws, ctx.config
    # 同一章最多抓 4 次。每次都会重新 GET Reader 页取得新的 psvts；若正文只有标题/明显过短，
    # 则不落 checkpoint，刷新会话后再抓，避免一次短响应把残缺章永久缓存。
    body = ""
    visible_chars = 0
    expected_words = int(chapter.words or 0)
    last_reason = ""
    for attempt in range(1, MAX_CHAPTER_ATTEMPTS + 1):
        try:
            with ctx.lock:
                want_css = (not ctx.css) and ctx.css_tries < CSS_MAX_TRIES
                if want_css:
                    ctx.css_tries += 1
            xhtml, chapter_css = fetch_chapter_xhtml(
                client, ctx.book_id, chapter, ctx.content_format, config.sleep, want_css=want_css)
            # 立即保存：同章后续重试不再请求 e_2，不能让空值覆盖已取得的 CSS。
            if chapter_css:
                with ctx.lock:
                    if not ctx.css:
                        ctx.css = chapter_css
                        ws.save_css(chapter_css)
            body_count = body_fragment_count(xhtml)
            body = extract_body(xhtml)
            if body_count > 1:
                log.info("    ↳ 检出 %d 个 XHTML body，已全部合并（首段常为标题壳）" % body_count)
            body = dedup_tag_attributes(body)
            body = fix_undefined_entities(body)
            ok, visible_chars, expected_words, last_reason = chapter_body_quality(chapter, body)
            if not ok:
                raise FetchError(last_reason)
        except LockedChapterError:
            # 试读片段：重试不会变。唯一可能有用的是续期 Cookie（游客 → 已登录），只试一次。
            with ctx.lock:
                if ctx.lock_renew_tried or ctx.locked:
                    raise
                ctx.lock_renew_tried = True
            log.info("    ⚠ 只拿到试读片段，续期 Cookie 后重试一次")
            try:
                if client.renew():
                    log.info("    ↻ Cookie 已续期")
                else:
                    log.info("    ↻ Cookie 续期未成功（%s）" % _renew_detail(client))
            except Exception as renew_exc:
                log.info("    ↻ Cookie 续期失败：%s" % str(renew_exc)[:100])
            continue
        except Exception as attempt_exc:
            last_reason = str(attempt_exc)[:240]
            if attempt >= MAX_CHAPTER_ATTEMPTS:
                raise FetchError("连续 %d 次抓取均失败/疑似残缺：%s" % (MAX_CHAPTER_ATTEMPTS, last_reason)) from attempt_exc
            log.info("    ⚠ 第 %d 次抓取失败/疑似残缺：%s；刷新 Reader/psvts 后重试" % (attempt, last_reason))
            if attempt == 1:  # 首次异常后顺便续期一次 Cookie；失败不终止
                try:
                    if client.renew():
                        log.info("    ↻ Cookie 已续期")
                except Exception as renew_exc:
                    log.info("    ↻ Cookie 续期失败，继续刷新 Reader：%s" % str(renew_exc)[:100])
            interruptible_sleep(max(1.05, float(config.sleep or 0)))
            continue
        if attempt > 1:
            log.info("    ↻ 第 %d 次抓取恢复完整：可见正文 %d / 目录 %d 字" % (attempt, visible_chars, expected_words))
        break

    # 图片必须先于脚注结构转换：原始角标常形如 CB_xxx_note.png，先本地化（统一命名为 images/note.png），
    # 再把 qqreader-footnote 转成标准 noteref。图片落盘与 src_map 共享，并发时串行化。
    referer = reader_url_for(ctx.book_id, chapter.uid)
    with ctx.asset_lock:
        n_tar = download_chapter_assets(client, chapter, referer, ws.images_dir, ws.src_map, ws.written)
        body = rewrite_image_sources(body, ws.src_map)
        body, n_remote = download_remote_images(client, body, referer, ws.images_dir, ws.src_map, ws.written)

    body, note_block = replace_reader_builtin_images(body)
    if note_block:
        body = body.rstrip() + "\n" + note_block
    body = convert_numeric_footnotes(body)

    # 图片/脚注改写后再做一次最终校验，防后处理意外清空正文。
    ok_final, visible_final, expected_final, reason_final = chapter_body_quality(chapter, body)
    if not ok_final:
        raise FetchError("章节后处理后完整性校验失败：%s" % reason_final)
    ws.save_chapter(gi, chapter, body)

    imgs = (" / 图 %d+%d" % (n_tar, n_remote)) if (n_tar or n_remote) else ""
    quality = ("正文 %d/%d" % (visible_final, expected_final)) if expected_final > 0 else "结构章"
    return quality + imgs


def _run_parallel(todo: List[Tuple[int, Chapter]], run_one: Callable[[int, Chapter], None],
                  workers: int, chapter_sleep: float) -> None:
    """并发下载章节。停止/跳过信号传播到所有线程；任一线程收到后整体中止。"""
    parent = JobControl.current()
    abort = threading.Event()
    child = JobControl(AnyEvent(parent.cancel_event, abort), parent.pause_event, parent.skip_event)

    def task(gi: int, chapter: Chapter) -> None:
        with child.bound():
            check_cancel()
            run_one(gi, chapter)
            if chapter_sleep:
                interruptible_sleep(chapter_sleep)

    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="weread-chapter")
    futures = [pool.submit(task, gi, ch) for gi, ch in todo]
    try:
        while True:
            done, pending = wait(futures, timeout=0.2, return_when=FIRST_EXCEPTION)
            for f in done:
                exc = f.exception()
                if exc is not None:
                    raise exc
            if not pending:
                return
            check_cancel()   # 主线程也响应停止/跳过/暂停
    except BaseException:
        abort.set()
        for f in futures:
            f.cancel()
        raise
    finally:
        pool.shutdown(wait=True)


def _ensure_note_icon(ws: Workspace, chapters: List[Chapter], selected: List[Chapter]) -> None:
    """只要任一章节引用 ../images/note.png，就保证 EPUB 内存在该文件。

    优先用从微信读书原资源抓到并重命名的真实图标；没有时用外部/内置 note_icon.png 兜底。
    """
    note_path = os.path.join(ws.images_dir, "note.png")
    note_ref_count = 0
    for c in selected:
        gi = chapters.index(c) + 1
        try:
            with open(ws.chapter_path(gi), encoding="utf-8") as fp:
                note_ref_count += fp.read().count("../images/note.png")
        except OSError:
            pass
    if note_ref_count and not os.path.isfile(note_path):
        note_icon = _load_note_icon()
        if not note_icon:
            raise EpubBuildError("正文存在脚注角标引用，但无法生成 images/note.png")
        with open(note_path, "wb") as fp:
            fp.write(note_icon)
        ws.written["note.png"] = md5_hex(note_icon)
        ws.src_map["note.png"] = "../images/note.png"
        log.info("  [note] 未取得原始角标资源，已生成兜底 images/note.png")
    elif note_ref_count:
        log.info("  [note] 已确认角标图片: images/note.png（正文引用 %d 处）" % note_ref_count)


class _PackView:
    """打包用工作区视图：build_epub 按 1..N 连续序号读章节，这里映射回全局序号文件。"""

    def __init__(self, ws: Workspace, chapters_all: List[Chapter], subset: List[Chapter]) -> None:
        self._ws = ws
        self._map: Dict[int, int] = {i: chapters_all.index(c) + 1 for i, c in enumerate(subset, 1)}
        self.images_dir = ws.images_dir

    def chapter_path(self, i: int) -> str:
        return self._ws.chapter_path(self._map[i])
