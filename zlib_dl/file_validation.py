# -*- coding: utf-8 -*-
"""下载完成前的基础内容校验；只读取归档，不解压到文件系统。"""
from __future__ import annotations

import os
import posixpath
import re
import time
import zlib
import zipfile
from xml.etree import ElementTree as ET
from urllib.parse import unquote, urlsplit

from .errors import DownloadCancelledError, DownloadContentError


def reject_webpage(path: str, filename: str) -> None:
    """在大小校验之前识别错误网页，避免把登录页当作可续传的短文件。"""
    with open(path, "rb") as handle:
        _reject_webpage(handle.read(4096), os.path.splitext(filename)[1].lstrip(".").lower())


def _reject_webpage(head: bytes, extension: str) -> None:
    sample = head.lstrip(b"\xef\xbb\xbf\x00\t\r\n ").lower()
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        sample = head.decode("utf-16", errors="ignore").strip().lower().encode("utf-8")
    webpage = re.match(br"(?:<\?xml[^>]*>\s*)?(?:<!doctype\s+html\b|<(?:html|head|body|form|script)\b)", sample)
    if extension not in ("html", "htm", "xhtml") and webpage:
        raise DownloadContentError("下载内容是网页，可能为登录页或错误页面；未保存为书籍")


def validate_download(path: str, filename: str, *, cancel_event=None, checkpoint=None) -> None:
    extension = os.path.splitext(filename)[1].lstrip(".").lower()
    try:
        with open(path, "rb") as handle:
            head = handle.read(4096)
        _reject_webpage(head, extension)
        if extension == "pdf":
            if not re.search(br"%PDF-\d\.\d", head[:1024]):
                raise DownloadContentError("内容与 PDF 格式不符，未找到 PDF 文件头")
        elif extension == "epub":
            _validate_epub(path, cancel_event=cancel_event, checkpoint=checkpoint)
    except DownloadContentError:
        raise
    except (OSError, ValueError, RuntimeError, NotImplementedError, zipfile.BadZipFile, ET.ParseError, zlib.error) as exc:
        raise DownloadContentError("书籍内容校验失败：%s" % exc) from exc


def _read_metadata(archive: zipfile.ZipFile, name: str, limit: int) -> bytes:
    try:
        entry = archive.getinfo(name)
    except KeyError as exc:
        raise DownloadContentError("EPUB 缺少必要文件：%s" % name) from exc
    if entry.file_size > limit:
        raise DownloadContentError("EPUB 元数据文件过大：%s" % name)
    return archive.read(entry)


def _validate_epub(path: str, *, cancel_event=None, checkpoint=None) -> None:
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        if len(set(names)) != len(names):
            raise DownloadContentError("EPUB 含重复的归档路径")
        expanded_limit = min(16 * 1024 ** 3, max(1024 ** 3, os.path.getsize(path) * 100))
        if sum(item.file_size for item in archive.infolist()) > expanded_limit:
            raise DownloadContentError("EPUB 展开体积异常，无法安全校验")
        if _read_metadata(archive, "mimetype", 128) != b"application/epub+zip":
            raise DownloadContentError("ZIP 内容不是 EPUB（mimetype 不匹配）")
        container = ET.fromstring(_read_metadata(archive, "META-INF/container.xml", 1024 * 1024))
        namespace = "{urn:oasis:names:tc:opendocument:xmlns:container}"
        if container.tag != namespace + "container":
            raise DownloadContentError("EPUB 的 container.xml 结构无效")
        rootfiles = container.findall(namespace + "rootfiles/" + namespace + "rootfile")
        packages = [item.get("full-path", "") for item in rootfiles
                    if item.get("media-type") == "application/oebps-package+xml"]
        if not packages:
            raise DownloadContentError("EPUB 未声明有效的内容包")
        for package_path in packages:
            package_path = package_path if package_path in names else unquote(package_path)
            if package_path.startswith("/") or ".." in package_path.split("/"):
                raise DownloadContentError("EPUB 的内容包路径无效")
            package = ET.fromstring(_read_metadata(archive, package_path, 4 * 1024 * 1024))
            if package.tag != "{http://www.idpf.org/2007/opf}package":
                raise DownloadContentError("EPUB 的内容包结构无效")
            opf = "{http://www.idpf.org/2007/opf}"
            items = {item.get("id"): item.get("href", "") for item in package.findall(opf + "manifest/" + opf + "item")}
            spine = package.findall(opf + "spine/" + opf + "itemref")
            if not items or not spine:
                raise DownloadContentError("EPUB 缺少正文清单或阅读顺序")
            for reference in spine:
                href = items.get(reference.get("idref"), "")
                if not href:
                    raise DownloadContentError("EPUB 阅读顺序引用不存在的正文")
                location = urlsplit(href)
                if not location.scheme:
                    content_path = posixpath.normpath(posixpath.join(posixpath.dirname(package_path), unquote(location.path)))
                    if content_path.startswith(("/", "../")) or content_path not in names:
                        raise DownloadContentError("EPUB 缺少正文文件：%s" % content_path)
        # 分块读取完成 CRC 校验，内存占用有界；取消/暂停不丢弃有效断点。
        last_check = 0.0
        for entry in archive.infolist():
            with archive.open(entry) as handle:
                while handle.read(64 * 1024):
                    if cancel_event is not None and cancel_event.is_set():
                        raise DownloadCancelledError("下载取消")
                    now = time.monotonic()
                    if checkpoint and now - last_check >= 0.25:
                        checkpoint()
                        last_check = now


_MD5_PATTERN = re.compile(r"[0-9a-f]{32}")


def file_md5(path: str, *, cancel_event=None) -> str:
    import hashlib
    digest = hashlib.md5()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            if cancel_event is not None and cancel_event.is_set():
                raise DownloadCancelledError("下载取消")
            digest.update(chunk)
    return digest.hexdigest()


def verify_md5(part_path: str, expected: str, filename: str, *, cancel_event=None) -> None:
    """网站提供 MD5 时逐字节校验。

    第一次不符：丢弃临时文件并记下这次的 MD5，交由任务重试从头下载。
    第二次仍不符但与上次完全相同：说明两次拿到的是同一份文件，多半是网站记录有误，
    保留文件并在日志中警告，避免这本书永远无法下载。两次不同则继续判为损坏。
    """
    from .errors import DownloadIncompleteError
    from .logs import log
    from .resume import md5_mismatch_path

    expected = str(expected or "").strip().lower()
    if not _MD5_PATTERN.fullmatch(expected):
        return
    actual = file_md5(part_path, cancel_event=cancel_event)
    marker = md5_mismatch_path(part_path)
    if actual == expected:
        try:
            os.remove(marker)
        except OSError:
            pass
        log.info("MD5 校验通过：%s", filename)
        return
    previous = ""
    try:
        with open(marker, "r", encoding="ascii") as handle:
            previous = handle.read().strip()
    except OSError:
        pass
    if previous == actual:
        try:
            os.remove(marker)
        except OSError:
            pass
        log.warning("MD5 与网站记录不一致，但两次完整下载结果相同，已保留文件：%s（网站 %s，实际 %s）",
                    filename, expected, actual)
        return
    try:
        with open(marker, "w", encoding="ascii") as handle:
            handle.write(actual)
    except OSError:
        pass
    for path in (part_path, part_path + ".json"):
        try:
            os.remove(path)
        except OSError:
            pass
    raise DownloadIncompleteError("MD5 校验不符（网站 %s，实际 %s），已丢弃临时文件，将从头重新下载"
                                  % (expected[:8], actual[:8]))
