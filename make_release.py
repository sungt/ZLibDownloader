# -*- coding: utf-8 -*-
"""打包后生成带版本号的发布目录、zip 与 sha256（build_zlib_exe.bat 第 4 步调用）。

PyInstaller 只输出 zlib-dist/ZLibraryDownloader/。本脚本在此基础上生成：
    zlib-dist/ZLibraryDownloader-v<版本>/                    可直接运行的完整目录
    zlib-dist/ZLibraryDownloader-v<版本>-Windows-x64.zip      分享用压缩包（内层文件夹名为 ZLibraryDownloader/）
    zlib-dist/ZLibraryDownloader-v<版本>-Windows-x64.zip.sha256

目录和压缩包里除了 EXE 与 _internal，还附带 README_ZLIB.txt 与 启动ZLibrary.bat。
版本号取自刚打出的 _internal/version.json，并与 docs/version.json 核对，避免把旧 EXE 当新版本发布。
同版本重复打包时覆盖旧的发布目录与压缩包。

用法：
    python make_release.py                # 默认读写 zlib-dist
    python make_release.py --dist 目录    # 测试或自定义输出目录
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import zipfile

ROOT = os.path.dirname(os.path.abspath(__file__))
APP = "ZLibraryDownloader"
EXTRA_FILES = ("README_ZLIB.txt", "启动ZLibrary.bat")


class ReleaseError(RuntimeError):
    pass


def _read_version(path: str) -> str:
    try:
        with open(path, encoding="utf-8-sig") as handle:
            return str(json.load(handle)["version"])
    except (OSError, ValueError, KeyError) as exc:
        raise ReleaseError("读不到版本号：%s（%s）" % (path, exc)) from exc


def _remove(path: str) -> None:
    if os.path.isdir(path):
        shutil.rmtree(path)
    elif os.path.exists(path):
        os.remove(path)


def sha256_of(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def make_release(root: str = ROOT, dist: str = "") -> dict:
    dist = dist or os.path.join(root, "zlib-dist")
    built = os.path.join(dist, APP)
    exe = os.path.join(built, APP + ".exe")
    if not os.path.isfile(exe):
        raise ReleaseError("没有找到刚打包的程序：%s" % exe)
    version = _read_version(os.path.join(built, "_internal", "version.json"))
    source_version = _read_version(os.path.join(root, "docs", "version.json"))
    if version != source_version:
        raise ReleaseError("打包结果是 v%s，源码是 v%s：EXE 不是本次构建的，已停止生成发布包"
                           % (version, source_version))

    folder = os.path.join(dist, "%s-v%s" % (APP, version))
    zip_name = "%s-v%s-Windows-x64.zip" % (APP, version)
    zip_path = os.path.join(dist, zip_name)
    sha_path = zip_path + ".sha256"

    # 1. 版本目录：先复制到临时目录，成功后再替换，失败不会留下半个目录
    staging = folder + ".tmp"
    _remove(staging)
    shutil.copytree(built, staging)
    for name in EXTRA_FILES:
        source = os.path.join(root, name)
        if os.path.isfile(source):
            shutil.copy2(source, os.path.join(staging, name))
    _remove(folder)
    os.replace(staging, folder)

    # 2. 压缩包：内层文件夹名固定为 ZLibraryDownloader/，与以前的发布包一致
    partial = zip_path + ".part"
    _remove(partial)
    with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        for current, dirs, files in os.walk(folder):
            dirs.sort()
            for name in sorted(files):
                path = os.path.join(current, name)
                relative = os.path.relpath(path, folder).replace(os.sep, "/")
                archive.write(path, APP + "/" + relative)
    os.replace(partial, zip_path)

    # 3. 校验值：与以前一样为“哈希  文件名”加 CRLF
    digest = sha256_of(zip_path)
    with open(sha_path, "wb") as handle:
        handle.write(("%s  %s\r\n" % (digest, zip_name)).encode("ascii"))
    return {"version": version, "folder": folder, "zip": zip_path, "sha256": digest}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成带版本号的发布目录与 zip")
    parser.add_argument("--dist", default="", help="输出目录，默认 zlib-dist")
    args = parser.parse_args(argv)
    try:
        result = make_release(dist=args.dist)
    except (ReleaseError, OSError) as exc:
        print("[ERROR] 生成发布包失败：%s" % exc)
        return 1
    print("Release folder: %s" % os.path.relpath(result["folder"], ROOT))
    print("Release zip:    %s" % os.path.relpath(result["zip"], ROOT))
    print("SHA256:         %s" % result["sha256"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
