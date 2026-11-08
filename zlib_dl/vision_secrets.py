# -*- coding: utf-8 -*-
"""用户自填的 AI API Key：与代理密码一样用当前 Windows 用户的 DPAPI 保护。

settings.json 里只有 `***` 占位符和密文字段；备份、诊断、日志一律不含密钥。
非 Windows / DPAPI 不可用时不能安全落盘：保留在本次会话内存里，并明确记录警告。
"""

from __future__ import annotations

import base64
import json
from typing import Tuple

from .logs import log
from .secrets import SessionProtectionError, protect, unprotect

VISION_SECRET_FIELD = "vision_key_protected"
VISION_SECRET_SENTINEL = "***"


def encode_api_key(key: str) -> str:
    payload = json.dumps({"api_key": str(key or "")}, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(protect(payload)).decode("ascii")


def decode_api_key(blob: str) -> str:
    raw = unprotect(base64.b64decode(str(blob), validate=True)).decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        return ""
    return str(data.get("api_key") or "")


def split_key_for_save(value: str, previous_key: str, previous_blob: str) -> Tuple[str, str, str]:
    """返回 (settings.json 中的显示值, 需要写入的密文, 本次会话的完整密钥)。

    - 新填写的密钥 → 返回占位符 + 新密文；
    - 表单里仍是占位符（用户没改）→ 原密文原样保留，不重复加密；
    - 清空 → 两者都清空。
    加密失败时不落盘，只用当前会话内存保存，避免明文写入 settings.json。
    """
    text = str(value or "").strip()
    if not text:
        return "", "", ""
    if text == VISION_SECRET_SENTINEL:
        if previous_key or previous_blob:
            return VISION_SECRET_SENTINEL, "", previous_key
        return "", "", ""
    try:
        blob = encode_api_key(text)
    except (SessionProtectionError, OSError, ValueError) as exc:
        log.warning("AI API Key 无法安全保存（%s）：本次运行有效，重启后需重新填写", exc)
        return "", "", text
    return VISION_SECRET_SENTINEL, blob, text
