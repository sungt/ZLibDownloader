"""任务断点元数据：版本路径、URL 指纹及服务端强校验标识。"""
from __future__ import annotations

import hashlib
import json
import os
import re
from email.utils import parsedate_to_datetime

from .storage import atomic_write_json


def response_validator(headers):
    etag = str(headers.get("ETag") or "")
    if len(etag) <= 512 and re.fullmatch(r'"[^"\r\n]*"', etag):
        return "etag", etag
    modified = str(headers.get("Last-Modified") or "")
    try:
        stamp = parsedate_to_datetime(modified)
        response_date = parsedate_to_datetime(str(headers.get("Date") or ""))
        # HTTP 日期只有满足强校验条件时才可用于 If-Range。
        if stamp.tzinfo and response_date.tzinfo and (response_date - stamp).total_seconds() >= 60:
            return "last_modified", modified
    except (TypeError, ValueError, OverflowError):
        pass
    return "", ""


def content_range(value):
    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", str(value or ""), re.I)
    if not match:
        return None
    start, end, total = map(int, match.groups())
    return (start, end, total) if 0 <= start <= end < total else None


class ResumeState:
    def __init__(self, part_path, url, expected_size=0):
        self.part_path = part_path
        self.path = part_path + ".json"
        self.identity = os.path.basename(part_path)
        self.url_hash = hashlib.sha256(url.encode("utf-8")).hexdigest()
        self.expected_size = int(expected_size or 0)

    def load(self, offset):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.loads(handle.read(16385))
            if not isinstance(data, dict) or data.get("version") != 1:
                return None
            if data.get("identity") != self.identity or data.get("url_hash") != self.url_hash:
                return None
            if self.expected_size and data.get("expected_size") and self.expected_size != data["expected_size"]:
                return None
            kind, validator = data.get("kind"), data.get("validator")
            if kind == "etag":
                if not isinstance(validator, str) or len(validator) > 512 or not re.fullmatch(r'"[^"\r\n]*"', validator):
                    return None
            elif kind == "last_modified":
                if not isinstance(validator, str) or "\r" in validator or "\n" in validator:
                    return None
                if not parsedate_to_datetime(validator).tzinfo:
                    return None
            else:
                return None
            total = int(data.get("total") or 0)
            if total and offset > total:
                return None
            return data
        except (OSError, ValueError, TypeError, AttributeError, OverflowError):
            return None

    @staticmethod
    def matches(data, headers):
        header = "ETag" if data["kind"] == "etag" else "Last-Modified"
        return headers.get(header) == data["validator"]

    def save(self, headers, total):
        kind, validator = response_validator(headers)
        atomic_write_json(self.path, {
            "version": 1, "identity": self.identity, "url_hash": self.url_hash,
            "expected_size": self.expected_size, "kind": kind,
            "validator": validator, "total": int(total or 0),
        })

    def remove(self):
        try:
            os.remove(self.path)
        except OSError:
            pass
        # 断点作废时，上一次 MD5 不符的记录也一并作废
        try:
            os.remove(md5_mismatch_path(self.part_path))
        except (OSError, AttributeError):
            pass


def md5_mismatch_path(part_path: str) -> str:
    return part_path + ".md5-mismatch"
