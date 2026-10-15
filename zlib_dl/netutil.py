# -*- coding: utf-8 -*-
"""网络与文件工具：可中断等待、退避、文件名清洗、磁盘空间、路径去重。

文件名规则面向 Windows 11：非法字符、保留设备名、尾部点/空格、超长中文名。
"""

from __future__ import annotations

import os
import re
import shutil
import time
from typing import Callable, Iterable, Optional

from . import config

# Windows 非法字符（/ \ : * ? " < > | 与控制字符）
_ILLEGAL_CHARS_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(("COM%d" % i) for i in range(1, 10)),
    *(("LPT%d" % i) for i in range(1, 10)),
}
_TRAILING_SPACE_DOT_RE = re.compile(r"[ .]+$")


def sleep_cancelable(seconds: float, cancel_event=None) -> bool:
    """等待 seconds 秒；cancel_event 触发时提前返回 False（表示被取消）。"""
    deadline = time.monotonic() + max(0.0, seconds)
    while True:
        if cancel_event is not None and cancel_event.is_set():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        if cancel_event is not None:
            cancel_event.wait(min(0.25, remaining))
        else:
            time.sleep(min(0.25, remaining))


def retry_delay(attempt: int, base: float = 1.0, cap: float = 30.0) -> float:
    """attempt 从 1 开始：base, 2*base, 4*base ... 封顶 cap。"""
    if attempt < 1:
        attempt = 1
    return min(cap, base * (2 ** (attempt - 1)))


def is_retryable_status(status_code: int) -> bool:
    return status_code in config.RETRYABLE_STATUS


def sanitize_filename(name: str, max_length: int = config.MAX_FILENAME_LENGTH, fallback: str = "download") -> str:
    """清洗文件名：去掉目录成分与非法字符，处理保留名/尾部点空格/超长。

    中文名保留原样；不改变大小写；扩展名最后一段保留。
    """
    if not name:
        return fallback
    # 统一分隔符后只取最后一段，防 ../ 逃逸
    name = str(name).replace("\\", "/").split("/")[-1]
    name = _ILLEGAL_CHARS_RE.sub("_", name).strip()
    if not name or name in (".", ".."):
        return fallback
    stem, ext = os.path.splitext(name)
    stem = _TRAILING_SPACE_DOT_RE.sub("", stem)
    ext = _TRAILING_SPACE_DOT_RE.sub("", ext)
    if not stem:
        stem = fallback
    if stem.upper() in _RESERVED_NAMES:
        stem = "_" + stem
    # 按字符数截断（Windows 文件名按 UTF-16 计数，中文也算 1）
    if len(stem) > max_length:
        stem = stem[:max_length].rstrip(" .")
        if not stem:
            stem = fallback
    if ext and not ext.startswith("."):
        ext = "." + ext
    return stem + ext


def unique_path(directory: str, filename: str) -> str:
    """目标已存在时生成 "name (2).ext"，不覆盖已有文件。"""
    path = os.path.join(directory, filename)
    if not os.path.exists(path):
        return path
    stem, ext = os.path.splitext(filename)
    index = 2
    while True:
        candidate = os.path.join(directory, "%s (%d)%s" % (stem, index, ext))
        if not os.path.exists(candidate):
            return candidate
        index += 1


def ensure_directory(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def free_space(path: str) -> int:
    """返回 path 所在磁盘剩余字节；路径不存在时向上一级查找。"""
    probe = os.path.abspath(path)
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    try:
        return shutil.disk_usage(probe).free
    except OSError:
        return -1


def has_enough_space(path: str, expected_bytes: int, factor: float = 1.1) -> bool:
    if expected_bytes <= 0:
        return True
    free = free_space(path)
    if free < 0:
        return True  # 无法判断时不拦截
    return free >= int(expected_bytes * factor)


def human_size(num_bytes: int) -> str:
    if not num_bytes or num_bytes <= 0:
        return ""
    units = ("B", "KB", "MB", "GB", "TB")
    value = float(num_bytes)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return "%d B" % int(value)
            return "%.2f %s" % (value, unit)
        value /= 1024
    return "%d B" % num_bytes


def human_speed(bytes_per_second: float) -> str:
    """下载速度文本（队列“速度”列）：按单位自动切换，慢速不会显示成 0.0 MB/s。

    小于 1 KB/s 用 B/s、小于 1 MB/s 用 KB/s，避免 20 KB/s 被四舍五入成
    “0.0 MB/s”看起来像卡死；0 或负数返回空串，由调用方决定占位符。
    """
    if not bytes_per_second or bytes_per_second <= 0:
        return ""
    if bytes_per_second < 1024:
        return "%.1f B/s" % bytes_per_second if bytes_per_second < 10 else "%d B/s" % int(bytes_per_second)
    if bytes_per_second < 1024 ** 2:
        return "%.0f KB/s" % (bytes_per_second / 1024)
    if bytes_per_second < 1024 ** 3:
        return "%.1f MB/s" % (bytes_per_second / 1024 ** 2)
    return "%.2f GB/s" % (bytes_per_second / 1024 ** 3)


def parse_size_text(text: str) -> int:
    """把 "1.29 MB" / "748 KB" / "1936779" 转成字节数（失败返回 0）。"""
    if not text:
        return 0
    text = str(text).strip().replace(",", "")
    match = re.match(r"^([\d.]+)\s*([KMGT]?B?)$", text, re.IGNORECASE)
    if not match:
        try:
            return int(float(text))
        except (TypeError, ValueError):
            return 0
    value = float(match.group(1))
    unit = (match.group(2) or "").upper()
    factor = {"": 1, "B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3, "TB": 1024 ** 4}
    return int(value * factor.get(unit, 1))


def content_disposition_filename(header_value: str) -> str:
    """解析 Content-Disposition：优先 RFC 5987 的 filename*（中文名常见），回退 filename。"""
    if not header_value:
        return ""
    from urllib.parse import unquote

    # filename*=UTF-8''%E4%B8%AD%E6%96%87.epub
    match = re.search(r"filename\*\s*=\s*([^;]+)", header_value, re.IGNORECASE)
    if match:
        value = match.group(1).strip().strip('"')
        if "''" in value:
            charset, _, encoded = value.partition("''")
            try:
                return unquote(encoded, encoding=charset or "utf-8")
            except Exception:
                return unquote(encoded)
        return unquote(value)
    match = re.search(r'filename\s*=\s*"([^"]*)"', header_value, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"filename\s*=\s*([^;]+)", header_value, re.IGNORECASE)
    if match:
        return match.group(1).strip().strip("'\"")
    return ""


def filename_from_url(url: str) -> str:
    from urllib.parse import unquote, urlparse

    path = urlparse(url).path
    name = unquote(path.rsplit("/", 1)[-1]) if path else ""
    return name


def clean_library_suffix(name: str) -> str:
    """去掉书名尾部的 " (z-library.sk, ...)" 域名组（参考 cleanFilename）。"""
    stem, ext = os.path.splitext(name)
    # 无扩展名的 description 也会包含域名里的点号，不能把 .sk) 当扩展名。
    if ext.lstrip(".").upper() not in config.SUPPORTED_EXTENSIONS:
        stem, ext = name, ""
    index = stem.rfind(" (")
    if index >= 0:
        tail = stem[index + 2:]
        if tail.endswith(")") and "z-lib" in tail.lower():
            stem = stem[:index]
    stem = stem.strip()
    return (stem + ext) if stem else name


def call_quietly(fn: Optional[Callable], *args, **kwargs) -> None:
    if fn is None:
        return
    try:
        fn(*args, **kwargs)
    except Exception:
        pass


def chunked(iterable: Iterable, size: int):
    batch = []
    for item in iterable:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def parse_book_reference(raw: str) -> tuple:
    """把用户输入转成 (book_id, hash)。支持：
    - 5719912:ceb0ab / 5719912 ceb0ab / 5719912-abc123
    - https://zlib.bz/book/5719912/ceb0ab?...（或 /book/... 路径）
    返回 hash 可能为空（纯 Book ID 时需要用户补 hash）。"""
    from urllib.parse import urlparse

    text = (raw or "").strip()
    if not text:
        return "", ""
    if text.startswith("http://") or text.startswith("https://") or "/book/" in text:
        path = urlparse(text).path if text.startswith("http") else text.split("?", 1)[0]
        segments = [seg for seg in path.split("/") if seg]
        if "book" in segments:
            segments = segments[segments.index("book") + 1:]
        if len(segments) >= 2:
            return segments[0], segments[1]
        if segments:
            return segments[0], ""
        return "", ""
    parts = [part for part in re.split(r"[:\s/]+", text) if part]
    if len(parts) >= 2:
        return parts[0], parts[1]
    return parts[0] if parts else "", ""
