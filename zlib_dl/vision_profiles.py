# -*- coding: utf-8 -*-
"""多套 AI 视觉接口配置的管理（设置页 / 图片找书页共用）。

每套配置保存服务地址、模型、开关和密钥密文；明文 API Key 只通过
ConfigManager 的 DPAPI 保管，绝不会写进 Settings、备份或诊断。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

from .logs import log
from .vision import (DEFAULT_BASE_URL, DEFAULT_MAX_SIDE, DEFAULT_MODEL, DEFAULT_TIMEOUT,
                     MAX_SIDE, MIN_SIDE, normalize_vision_settings,
                     validate_model, validate_service_url)
from .vision_secrets import VISION_SECRET_SENTINEL, decode_api_key, encode_api_key

MAX_PROFILES = 12
MAX_NAME_LENGTH = 40

# 配置字段（在保存时一并整理）；密钥单独放 key_blob。
_PROFILE_FIELDS = ("vision_base_url", "vision_model", "vision_timeout", "vision_max_side",
                   "vision_split", "vision_use_proxy", "vision_json_mode", "vision_auto_match")
_DEFAULT_PROFILE_NAME = "DeepSeek 官方"


def default_profile() -> Dict[str, Any]:
    """默认配置：DeepSeek 官方；强制 JSON 输出默认开启。"""
    return {
        "name": _DEFAULT_PROFILE_NAME,
        "vision_base_url": DEFAULT_BASE_URL,
        "vision_model": DEFAULT_MODEL,
        "vision_timeout": DEFAULT_TIMEOUT,
        "vision_max_side": DEFAULT_MAX_SIDE,
        "vision_split": True,
        "vision_use_proxy": False,
        "vision_json_mode": True,
        "vision_auto_match": True,
        "key_blob": "",
        "has_key": False,
    }


def _clean_name(name: Any, fallback: str = "AI 配置") -> str:
    text = re.sub(r"[\x00-\x1f\x7f]", " ", str(name or "")).strip()
    return (text[:MAX_NAME_LENGTH] or fallback)


def _blob_text(value: Any) -> str:
    return str(value or "").strip()


def normalize_profile(raw: Any, *, index: int = 0) -> Dict[str, Any]:
    """把任意来源的配置整理成合法 dict；坏值回落到默认，不抛异常。"""
    source = raw if isinstance(raw, dict) else {}
    cleaned: Dict[str, Any] = {"name": _clean_name(source.get("name"), "AI 配置 %d" % (index + 1))}
    for field in _PROFILE_FIELDS:
        # 缺省字段用 default_profile() 的值，而不是让 normalize_vision_settings
        # 按「字段不存在」猜；这样新加入的配置默认强制 JSON 输出。
        cleaned[field] = source.get(field, default_profile()[field])
    normalized = normalize_vision_settings(cleaned)
    result = default_profile()
    for field in _PROFILE_FIELDS:
        result[field] = normalized[field]
    result["name"] = cleaned["name"]
    result["key_blob"] = _blob_text(source.get("key_blob"))[:8192]
    result["has_key"] = bool(result["key_blob"])
    return result


def normalize_profiles(raw: Any, *, active: Any = None) -> Tuple[List[Dict[str, Any]], int]:
    """返回 (配置列表, 当前配置索引)；列表至少包含一项，索引永远有效。"""
    candidates = raw if isinstance(raw, (list, tuple)) else []
    profiles: List[Dict[str, Any]] = []
    for index, item in enumerate(candidates[:MAX_PROFILES]):
        profile = normalize_profile(item, index=index)
        if not any(existing["name"] == profile["name"] for existing in profiles):
            profiles.append(profile)
    if not profiles:
        profiles = [default_profile()]
    try:
        chosen = int(active)
    except (TypeError, ValueError):
        chosen = 0
    return profiles, max(0, min(len(profiles) - 1, chosen))


def field_values(settings) -> Dict[str, Any]:
    """从当前 Settings 中抽取可保存进配置文件的字段。"""
    normalized = normalize_vision_settings(settings.to_dict())
    return {field: normalized[field] for field in _PROFILE_FIELDS}


def validate_form_values(values: Dict[str, Any]) -> Dict[str, Any]:
    """保存配置前严格校验地址 / 模型 / 数值；返回合法字段。"""
    cleaned = normalize_vision_settings(values)
    try:
        cleaned["vision_base_url"] = validate_service_url(values.get("vision_base_url"))
        cleaned["vision_model"] = validate_model(values.get("vision_model"))
    except ValueError as exc:
        raise ValueError("AI 识别设置：%s" % exc) from None
    for key, low, high in (("vision_timeout", 5, 300), ("vision_max_side", MIN_SIDE, MAX_SIDE)):
        try:
            value = int(float(values.get(key)))
        except (TypeError, ValueError):
            raise ValueError("%s 必须是数字" % key) from None
        if not low <= value <= high:
            raise ValueError("%s 需在 %d–%d 之间" % (key, low, high))
        cleaned[key] = value
    return {field: cleaned[field] for field in _PROFILE_FIELDS}


def profile_key(profile: Dict[str, Any]) -> str:
    """解密某套配置的 API Key；失败返回空串（不猜密钥、不写日志明文）。"""
    blob = _blob_text(profile.get("key_blob"))
    if not blob:
        return ""
    try:
        return decode_api_key(blob)
    except Exception as exc:  # noqa: BLE001 - 换 Windows 用户/密文损坏
        log.warning("无法解密 AI 配置「%s」的 API Key（%s）；请重新填写",
                    profile.get("name", ""), exc)
        return ""


def encrypt_key(key: str) -> Tuple[str, bool]:
    """返回 (密文, 是否成功落盘)；失败时不保存明文。"""
    text = str(key or "").strip()
    if not text or text == VISION_SECRET_SENTINEL:
        return "", False
    try:
        return encode_api_key(text), True
    except (OSError, ValueError) as exc:
        log.warning("AI API Key 无法安全保存（%s）：本次运行有效，重启后需重新填写", exc)
        return "", False


def unique_name(profiles: List[Dict[str, Any]], wanted: str, *, exclude: int = -1) -> str:
    """重名时自动加 (2)、(3)，避免切换时无法区分。"""
    base = _clean_name(wanted, "AI 配置")
    names = {str(item.get("name") or "").casefold() for index, item in enumerate(profiles)
             if index != exclude}
    if base.casefold() not in names:
        return base
    for number in range(2, 1000):
        candidate = "%s (%d)" % (base, number)
        if candidate.casefold() not in names:
            return candidate
    return base[:MAX_NAME_LENGTH - 8] + " (多个)"


def public_profiles(profiles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """用于备份 / 诊断 / 下拉框的只读摘要，绝不含 key_blob、has_key 的内部状态或密钥。"""
    result = []
    for item in profiles:
        clean = default_profile()
        for field in ("name", *_PROFILE_FIELDS):
            clean[field] = item.get(field, clean[field])
        clean.pop("key_blob", None)
        clean.pop("has_key", None)
        result.append(clean)
    return result
