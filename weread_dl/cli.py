# -*- coding: utf-8 -*-
"""
微信读书下载器 （纯 HTTP API 路线，无浏览器）
===================================================================

实现原理来自 finlater/weread.koplugin（docs/weread_koplugin_full_book_download_flow.md），
参考其实现 scripts/fetch_weread_epub.py 与 weread/lib/{protocol,content}.lua：

    微信读书 Web Reader 的正文不在 DOM 里，而是由
        POST /web/book/chapter/e_0
        POST /web/book/chapter/e_1
        POST /web/book/chapter/e_3        (CSS: e_2, st=1)
        TXT 书: t_0 / t_1
    三个分片返回，每片带 32 字符 MD5 前缀校验，拼接后经
    「字符交换逆变换 → base64url 解码 → UTF-8 修复」还原成 XHTML。

    每个分片请求需要:
        b  = _e(bookId)          c  = _e(chapterUid)
        ps = psvts               pc = _e(ct)
        ct = unix 秒             r  = random(0..9999)^2
        sc = 1                   st = 0 (CSS 时 1)
        prevChapter = false      s  = sign(sorted_query(params))

    psvts 来自 Reader 页面 window.__INITIAL_STATE__.reader.psvts，
    每章下载前重新 GET 该章 Reader 页刷新（插件同款行为）。

与 v1 (weread_dl.py, Canvas Hook) 的差异
-------------------------------------------------------------------
* 无 Playwright / 无浏览器，单章 ~4 次 HTTP 请求，快 10-100 倍
* 拿到的是服务端原始 XHTML（保留排版/样式/脚注结构），不是 canvas 重建文本
* 断点续传：每章写入 .resume/text/ + SHA256 checkpoint，中断后自动跳过已完成章
* 图片：chapter.tar（实际可能是 zip）+ XHTML 内远程图 → 全部本地化并重写 URL
* 限制：拿不到"划线高亮/想法"等 canvas 层信息；付费章仍需账号有权限（与 v1 相同）

使用
-------------------------------------------------------------------
    # 下载（cookie 默认读 ../weread.qq.com_cookies.txt）
    python WeReadDownloader_GUI.py 695233
    python WeReadDownloader_GUI.py "https://weread.qq.com/web/reader/9e632270813abc06dg01440e"

    # 不带参数 → 交互式输入书籍 ID / 链接
    python WeReadDownloader_GUI.py

    # 只看目录不下载
    python WeReadDownloader_GUI.py 695233 --list

    # 中断后续跑（自动跳过已完成章节）；--fresh 强制重下
    python WeReadDownloader_GUI.py 695233
    python WeReadDownloader_GUI.py 695233 --fresh

免责声明
-------------------------------------------------------------------
仅供个人学习与技术研究使用。本工具只能读取当前登录账号**有权限阅读**的内容，
不具备、也不尝试绕过任何付费授权。请遵守微信读书用户协议与相关法律。
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from .config import APP_VERSION, DEFAULT_OUT_ROOT
from .cookies import default_cookie_path
from .downloader import MAX_WORKERS, DownloadConfig, download_book
from .errors import WeReadError
from .logs import setup_console_logging
from .presets import DEFAULT_PRESET, preset_choices


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="微信读书下载器 v%s" % APP_VERSION,
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=__doc__)
    ap.add_argument("book", nargs="?",
                    help="数字 bookId / reader URL / bookDetail URL（省略时进入交互式输入）")
    ap.add_argument("-b", "--book-id", dest="book_opt",
                    help="同位置参数（等价写法，可选）")
    ap.add_argument("--cookie-file", default=None,
                    help="Netscape cookie 文件（默认：用户目录 %s；找不到时沿用程序目录里的旧文件）"
                    % default_cookie_path().replace("%", "%%"))
    ap.add_argument("--cookie-string", help="直接给 Cookie 头字符串")
    ap.add_argument("--out-root", default=DEFAULT_OUT_ROOT,
                    help="输出根目录（默认: %(default)s）")
    ap.add_argument("--list", action="store_true", help="只列目录，不下载")
    ap.add_argument("--limit", type=int, default=0, help="只下载前 N 章")
    ap.add_argument("--skip", type=int, default=0, help="跳过前 N 章")
    ap.add_argument("--sleep", type=float, default=0.3,
                    help="分片请求间隔秒数（默认: %(default)s，防风控）")
    ap.add_argument("--chapter-sleep", type=float, default=0.8,
                    help="章节间隔秒数（默认: %(default)s）")
    ap.add_argument("--workers", type=int, default=1, choices=range(1, MAX_WORKERS + 1),
                    help="并发章节数（实验功能，默认 1 = 与旧版相同的顺序下载）")
    ap.add_argument("--fresh", action="store_true", help="忽略 checkpoint 全部重下")
    ap.add_argument("--no-renew", action="store_true", help="跳过 cookie 续期")
    ap.add_argument("--keep-workspace", action="store_true",
                    help="打包成功后保留 .resume 工作区（默认成功后删除）")
    ap.add_argument("--dump-meta", action="store_true",
                    help="额外导出 meta.json（默认不落地，输出目录只留 .epub）")
    ap.add_argument("--preset", default=DEFAULT_PRESET,
                    help="输出预设：duokan=多看（默认）/ kindle=Kindle 弹注 / epub3=通用 EPUB3 / archive=原样存档；"
                         "多个用逗号分隔，如 duokan,kindle（只下载一次，生成多个 EPUB）")
    ap.add_argument("--sigil", action="store_true",
                    help="Sigil 友好：Text/ Images/ Styles/ 目录、生成 SVG 封面页、剔除未引用的图片")
    ap.add_argument("--skip-downloaded", action="store_true",
                    help="已下载书库里已有这本书时直接跳过（默认只提示、照常下载）")
    ap.add_argument("--epubcheck", action="store_true", help="打包后调用 epubcheck 校验（需要 Java）")
    ap.add_argument("--epubcheck-path", default="",
                    help="epubcheck.jar（或其所在文件夹、epubcheck 可执行文件）的位置；默认自动查找")
    return ap


def _check_presets(ap: argparse.ArgumentParser, value: str) -> str:
    keys = {k for k, _l in preset_choices()}
    items = [x.strip() for x in str(value or "").split(",") if x.strip()]
    bad = [x for x in items if x not in keys]
    if bad:
        ap.error("--preset 不认识：%s（可用：%s）" % ("、".join(bad), ", ".join(sorted(keys))))
    return ",".join(dict.fromkeys(items)) or DEFAULT_PRESET


def config_from_argv(argv: List[str]) -> DownloadConfig:
    ap = build_parser()
    args = ap.parse_args(argv)
    ref = args.book_opt or args.book
    if not ref:
        try:
            ref = input("请输入微信读书书籍 ID 或 Reader 链接: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            ap.error("未提供书籍 ID 或 URL")
        if not ref:
            ap.error("未提供书籍 ID 或 URL")
    return DownloadConfig(
        book=ref, cookie_file=args.cookie_file or default_cookie_path(), cookie_string=args.cookie_string,
        out_root=args.out_root, list_only=args.list, limit=args.limit, skip=args.skip,
        sleep=args.sleep, chapter_sleep=args.chapter_sleep, fresh=args.fresh,
        no_renew=args.no_renew, keep_workspace=args.keep_workspace,
        dump_meta=args.dump_meta, workers=args.workers, preset=_check_presets(ap, args.preset), sigil=args.sigil,
        epubcheck=bool(args.epubcheck or args.epubcheck_path), epubcheck_path=args.epubcheck_path)


def main(argv: Optional[List[str]] = None) -> int:
    """命令行下载；返回进程退出码（0 成功，2 有章节失败，130 中断）。

    登录/网络等致命错误以 WeReadError 抛出（由 run_cli 打印并转为退出码 1）。
    """
    argv = list(sys.argv[1:] if argv is None else argv)
    config = config_from_argv(argv)
    lib = None
    if not config.list_only:
        # v4.22：已下载书库（与 GUI 共用）。打不开时只提示，不影响下载。
        try:
            from .library import DownloadedLibrary, describe
            from .protocol import parse_book_ref
            lib = DownloadedLibrary()
            rec = lib.get(parse_book_ref(str(config.book)) or str(config.book))
            if rec:
                print("  ⚠ 这本书此前已经下载过：%s" % describe(rec))
                if "--skip-downloaded" in argv:
                    print("  已按 --skip-downloaded 跳过。")
                    return 0
        except Exception as exc:
            print("  [书库] 已下载书库无法打开（不影响下载）：%s" % exc)
            lib = None
    result = download_book(config)
    if lib is not None and result.code == 0 and result.book_id:
        try:
            lib.record(result.book_id, title=result.title, author=result.author, presets=config.preset,
                       epub_paths=result.epub_paths or ([result.epub_path] if result.epub_path else []),
                       out_dir=config.out_root, source="命令行")
        except Exception as exc:
            print("  [书库] 记录失败（不影响 EPUB）：%s" % exc)
    return result.code


def run_cli(argv: List[str]) -> int:
    handler = setup_console_logging()
    try:
        return main(argv)
    except KeyboardInterrupt:
        print("\n  ⏸ 已中断。工作区保留在 .resume/，重跑自动续传。")
        return 130
    except WeReadError as exc:
        print("\n[错误][%s] %s" % (exc.category, exc), file=sys.stderr)
        return 1
    finally:
        from .logs import log
        log.removeHandler(handler)
