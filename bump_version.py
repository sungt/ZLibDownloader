# -*- coding: utf-8 -*-
"""一次性同步 ZLibraryDownloader 的五处版本号，避免"改漏一处、打包仍是旧版本"。

用法：
    python bump_version.py 1.9.9            # 只改版本号，构建日期取今天
    python bump_version.py 1.9.9 2026-10-13 # 指定构建日期
    python bump_version.py --check          # 只检查五处是否一致，不改动

五处位置（tests/zlib/test_release.py 会逐一校验）：
    zlib_dl/config.py 的 APP_VERSION 与 BUILD_DATE（构建日期唯一来源）
    docs/version.json 的 version / build_date
    README_ZLIB.txt 第一行
    docs/使用说明.txt 第一行
    docs/更新记录.txt 第一行（最新一条在最上面）

写文件时保留原有的 BOM 与换行符（README/使用说明带 BOM，更新记录是 CRLF），
不要整文件重写成 LF，否则 Windows 上的 diff 会全变。
"""

from __future__ import annotations

import datetime
import io
import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")

# 五处版本号所在文件（相对仓库根目录）；tests/zlib/test_release.py 会逐一校验
VERSION_FILES = ("README_ZLIB.txt", "docs/使用说明.txt", "docs/更新记录.txt")


def read_bytes(root: str, *parts: str) -> bytes:
    with open(os.path.join(root, *parts), "rb") as handle:
        return handle.read()


def write_bytes(path: str, raw: bytes) -> None:
    with open(path, "wb") as handle:
        handle.write(raw)


def decode(raw: bytes):
    """返回 (文本, BOM 前缀, 换行符)。换行符按文件中出现最多的那种保留。"""
    bom = "\ufeff" if raw.startswith(b"\xef\xbb\xbf") else ""
    text = raw.decode("utf-8-sig")
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    return text, bom, ("\r\n" if crlf > lf else "\n")


def current_version(root: str = ROOT) -> str:
    text, _, _ = decode(read_bytes(root, "zlib_dl", "config.py"))
    found = re.search(r'^APP_VERSION\s*=\s*"([^"]+)"', text, re.MULTILINE)
    if not found:
        raise SystemExit("zlib_dl/config.py 里找不到 APP_VERSION")
    return found.group(1)


def replace_first_version_line(text: str, version: str, build_date: str) -> str:
    """把第一行里的版本号替换掉；README/使用说明顺带更新第二行的构建日期。"""
    lines = text.split("\n")
    if not lines:
        raise SystemExit("文件是空的")
    lines[0] = re.sub(r"\d+\.\d+\.\d+", version, lines[0], count=1)
    if len(lines) > 1 and re.search(r"构建日期：\d{4}-\d{2}-\d{2}", lines[1]):
        lines[1] = re.sub(r"构建日期：\d{4}-\d{2}-\d{2}", "构建日期：" + build_date, lines[1], count=1)
    return "\n".join(lines)


def check(root: str = ROOT) -> int:
    import importlib.util

    spec = importlib.util.spec_from_file_location("_bump_config", os.path.join(root, "zlib_dl", "config.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    app_version = module.APP_VERSION
    places = {}
    payload = None
    try:
        payload = json.loads(read_bytes(root, "docs", "version.json"))
        places["docs/version.json"] = payload["version"]
    except Exception as exc:  # noqa: BLE001
        places["docs/version.json"] = "<读取失败：%s>" % exc
    for name in VERSION_FILES:
        text, _, _ = decode(read_bytes(root, *name.split("/")))
        lines = text.splitlines()
        found = re.search(r"\d+\.\d+\.\d+", lines[0] if lines else "")
        places[name] = found.group(0) if found else "<第一行没有版本号>"
    bad = {name: value for name, value in places.items() if value != app_version}
    print("zlib_dl/config.py：%s" % app_version)
    for name, value in places.items():
        print("  %-24s %s%s" % (name, value, "" if value == app_version else "   ← 不一致"))
    if payload is not None:
        # 构建日期只以 config.py 的 BUILD_DATE 为准（关于页/诊断读它），version.json 必须一致
        app_date = getattr(module, "BUILD_DATE", "")
        build_date = str(payload.get("build_date") or "")
        print("zlib_dl/config.py BUILD_DATE：%s" % app_date)
        print("  %-24s %s%s" % ("docs/version.json build_date", build_date,
                                  "" if build_date == app_date else "   ← 不一致"))
        if build_date != app_date:
            bad["docs/version.json build_date"] = build_date
    if bad:
        print("\n版本号/构建日期不一致：请运行 python bump_version.py %s" % app_version)
        return 1
    print("\n五处版本号与构建日期一致。")
    return 0


def bump(version: str, build_date: str, root: str = ROOT) -> None:
    if not VERSION_RE.match(version):
        raise SystemExit("版本号格式应为 x.y.z，例如 1.9.9")

    # 1) config.py：替换第一个 APP_VERSION 与 BUILD_DATE 的引号内容，其余保持原样
    text, bom, nl = decode(read_bytes(root, "zlib_dl", "config.py"))
    text = text.replace("\r\n", "\n")
    new_text, count = re.subn(r'(^APP_VERSION\s*=\s*")[^"]+(")', r"\g<1>%s\g<2>" % version, text,
                              count=1, flags=re.MULTILINE)
    if not count:
        raise SystemExit("zlib_dl/config.py 里找不到 APP_VERSION")
    new_text, date_count = re.subn(r'(^BUILD_DATE\s*=\s*")[^"]+(")', r"\g<1>%s\g<2>" % build_date,
                                   new_text, count=1, flags=re.MULTILINE)
    if not date_count:
        raise SystemExit("zlib_dl/config.py 里找不到 BUILD_DATE")
    write_bytes(os.path.join(root, "zlib_dl", "config.py"),
                (bom + new_text.replace("\n", nl)).encode("utf-8"))
    print("已更新 zlib_dl/config.py")

    # 2) version.json
    payload = json.loads(read_bytes(root, "docs", "version.json").decode("utf-8-sig"))
    payload["version"] = version
    payload["build_date"] = build_date
    text, bom, nl = decode(read_bytes(root, "docs", "version.json"))
    write_bytes(os.path.join(root, "docs", "version.json"),
                (bom + json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    print("已更新 docs/version.json")

    # 3-5) 三个文本文件的第一行（README/使用说明还会更新第二行构建日期）
    for name in VERSION_FILES:
        path = os.path.join(root, *name.split("/"))
        text, bom, nl = decode(read_bytes(root, *name.split("/")))
        body = text.replace("\r\n", "\n")
        body = replace_first_version_line(body, version, build_date)
        write_bytes(path, (bom + body.replace("\n", nl)).encode("utf-8"))
        print("已更新 %s" % name)

    print("\n完成：%s（构建日期 %s）。" % (version, build_date))
    print("请运行 python -m unittest tests.zlib.test_release 校验一致性。")


def missing_highlights(version: str) -> bool:
    """新版本是否还没在 zlib_dl/gui/highlights.py 里配“本次更新亮点”。

    没配不会报错，但 test_first_run_highlights 会失败（弹窗直接返回 None），
    升版本时先提醒一句，省得等到跑全量测试才发现。
    """
    try:
        text = read_bytes(ROOT, "zlib_dl", "gui", "highlights.py").decode("utf-8", errors="replace")
    except OSError:
        return False
    return ('"%s":' % version) not in text


def release_notes_not_opened(build_date: str) -> bool:
    """更新记录是否还没为新版本另起一条。

    bump 只把首行的版本号替换掉，日期仍是上一版的；若直接去写条目，
    上一版的标题会被覆盖，两条不同版本的更新就挤在同一个标题下（真实发生过）。
    首行日期对不上本次构建日期，就说明还没“另起一条”。
    """
    try:
        text = read_bytes(ROOT, "docs", "更新记录.txt").decode("utf-8-sig", errors="replace")
    except OSError:
        return False
    first_line = text.splitlines()[0] if text.strip() else ""
    return build_date not in first_line


def main(argv) -> int:
    args = [a for a in argv[1:] if a != "--check"]
    if "--check" in argv[1:]:
        return check()
    if not args:
        print(__doc__)
        print("当前版本：%s" % current_version())
        return 1
    version = args[0]
    build_date = args[1] if len(args) > 1 else datetime.date.today().isoformat()
    bump(version, build_date)
    if missing_highlights(version):
        print("提醒：zlib_dl/gui/highlights.py 还没有 %s 的“本次更新亮点”，"
              "补上之前 test_first_run_highlights 会失败。" % version)
    if release_notes_not_opened(build_date):
        print("提醒：docs/更新记录.txt 首行日期还不是 %s，说明还没为新版本另起一条；"
              "直接往下写会把上一版的标题覆盖掉。" % build_date)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
