# -*- coding: utf-8 -*-
"""本地存储：路径定义、JSON 原子读写、配置管理。

目录布局（需求指定）：
    config/accounts.json
    config/settings.json
    sessions/account_001.json
    zlibrary.db（阶段 7）
    cache/（搜索缓存、封面缓存）
    logs/zlibrary.log
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field, fields as dataclass_fields
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from . import config
from .logs import log
from .models import Settings
from .secrets import protect, unprotect
from .vision_secrets import (VISION_SECRET_FIELD, VISION_SECRET_SENTINEL,
                             decode_api_key, split_key_for_save)

PROXY_SECRET_FIELD = "proxy_protected"   # settings.json 里保存 DPAPI 密文的字段
PROXY_SECRET_SENTINEL = "***"           # 磁盘/界面里代替密码的占位符

# 配置文件结构版本：用于“先备份后迁移”。旧版 settings.json 没有该字段（视为版本 0），
# 首次以新版保存前会把原文件备份为 settings.json.pre-v0，便于回滚。
SETTINGS_SCHEMA_VERSION = 1


@dataclass
class AppPaths:
    """所有本地路径的唯一来源。root 可被设置/测试覆盖。"""

    root: str = ""

    config_dir: str = field(init=False, default="")
    sessions_dir: str = field(init=False, default="")
    cache_dir: str = field(init=False, default="")
    covers_dir: str = field(init=False, default="")
    logs_dir: str = field(init=False, default="")
    settings_path: str = field(init=False, default="")
    accounts_path: str = field(init=False, default="")
    db_path: str = field(init=False, default="")
    search_cache_path: str = field(init=False, default="")
    log_path: str = field(init=False, default="")

    def __post_init__(self) -> None:
        self.root = self.root or config.user_data_root()
        self.config_dir = os.path.join(self.root, "config")
        self.sessions_dir = os.path.join(self.root, "sessions")
        self.cache_dir = os.path.join(self.root, "cache")
        self.covers_dir = os.path.join(self.cache_dir, "covers")
        self.logs_dir = os.path.join(self.root, "logs")
        self.settings_path = os.path.join(self.config_dir, "settings.json")
        self.accounts_path = os.path.join(self.config_dir, "accounts.json")
        self.db_path = os.path.join(self.root, "zlibrary.db")
        self.search_cache_path = os.path.join(self.cache_dir, "search.sqlite3")
        self.log_path = os.path.join(self.logs_dir, "zlibrary.log")

    def ensure(self) -> "AppPaths":
        for directory in (self.root, self.config_dir, self.sessions_dir,
                          self.cache_dir, self.covers_dir, self.logs_dir):
            os.makedirs(directory, exist_ok=True)
        return self


def atomic_write_json(path: str, data: Any) -> None:
    """原子写 JSON：临时文件名带线程/进程后缀，避免并发写互撞；
    Windows 上 os.replace 偶尔会被杀毒/索引器短暂占用，重试几次。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        last_error: Optional[OSError] = None
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError as exc:  # 文件被占用：换一会儿再试
                last_error = exc
                time.sleep(0.05 * (attempt + 1))
        raise last_error or OSError("无法替换文件：%s" % path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def read_json(path: str, default: Any = None) -> Any:
    """读 JSON；损坏时另存 .corrupt-时间戳 并返回 default（不抛异常）。"""
    if not os.path.exists(path):
        return default
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError) as exc:
        log.warning("配置文件损坏：%s（%s）", path, exc)
        backup = "%s.corrupt-%d" % (path, int(time.time()))
        try:
            shutil.copy2(path, backup)
        except OSError:
            pass
        return default


# —— 代理地址解析与凭据保护 —— #

def proxy_parts(url: str) -> Optional[Tuple[str, Optional[str], Optional[str], str, str, str, str]]:
    """拆分代理地址为 (scheme, 用户名, 密码, host:port, path, query, fragment)。

    用户名/密码为 None 表示地址里没有用户信息；空串/无法解析时返回 None。
    不用 urlsplit 的 .username/.password 是为了原样保留百分号编码；
    也不使用 urlunsplit（socks5h 不在 urllib 的 uses_netloc 里，会丢掉 //）。
    """
    text = str(url or "").strip()
    if not text:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if not parts.netloc:
        return None
    netloc = parts.netloc
    user: Optional[str] = None
    password: Optional[str] = None
    if "@" in netloc:
        userinfo, netloc = netloc.rsplit("@", 1)
        if ":" in userinfo:
            user, password = userinfo.split(":", 1)
        else:
            user = userinfo
    return parts.scheme, user, password, netloc, parts.path, parts.query, parts.fragment


def _build_proxy(scheme: str, userinfo: Optional[str], host: str, path: str = "",
                 query: str = "", fragment: str = "") -> str:
    text = "%s://%s%s" % (scheme, (userinfo + "@") if userinfo else "", host)
    if path:
        text += path
    if query:
        text += "?" + query
    if fragment:
        text += "#" + fragment
    return text


def sanitize_proxy(url: str) -> str:
    """把代理地址里的认证信息替换为占位符（写入 settings.json / 备份 / 提示文本时使用）。"""
    parsed = proxy_parts(url)
    if not parsed or parsed[1] is None:
        return str(url or "").strip()
    scheme, user, password, host, path, query, fragment = parsed
    userinfo = "%s:%s" % (user, PROXY_SECRET_SENTINEL) if password is not None else PROXY_SECRET_SENTINEL
    return _build_proxy(scheme, userinfo, host, path, query, fragment)


def proxy_host(url: str) -> str:
    parsed = proxy_parts(url)
    return parsed[3] if parsed else ""


def strip_proxy_credentials(url: str) -> str:
    """去掉认证信息，只留 scheme://host:port（解密失败时避免把 *** 当成密码发出去）。"""
    parsed = proxy_parts(url)
    if not parsed or parsed[1] is None:
        return str(url or "").strip()
    scheme, _user, _password, host, path, query, fragment = parsed
    return _build_proxy(scheme, None, host, path, query, fragment)


def _has_sentinel(parsed) -> bool:
    return parsed[1] == PROXY_SECRET_SENTINEL or parsed[2] == PROXY_SECRET_SENTINEL


def encode_proxy_secret(url: str) -> str:
    payload = json.dumps({"proxy": str(url)}, ensure_ascii=False).encode("utf-8")
    return base64.b64encode(protect(payload)).decode("ascii")


def decode_proxy_secret(blob: str) -> str:
    raw = unprotect(base64.b64decode(str(blob), validate=True)).decode("utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        return ""
    return str(data.get("proxy") or "")


class ConfigManager:
    """settings.json 的读写；字段缺失/多余都安全。

    代理认证信息不落盘：磁盘上 proxy 是 http://user:***@host:port，
    真密码单独用当前 Windows 用户的 DPAPI 加密保存在 proxy_protected 字段；
    load() 时还原成完整地址注入内存中的 Settings.proxy（网络层无需感知）。

    结构版本与恢复：
    - 文件带 schema_version；旧版（无该字段）首次保存前备份为 *.pre-v0；
    - 每次保存前保留上一份为 *.bak；主文件损坏时自动回退到 .bak 并记录日志；
    - 迁移只新增字段、不清空账户/会话/下载记录。
    """

    def __init__(self, paths: Optional[AppPaths] = None) -> None:
        self.paths = paths or AppPaths()
        self._settings: Optional[Settings] = None
        self._protected_proxy_blob = ""   # 磁盘上现有的密文
        self._secret_proxy_url = ""        # 解密得到的完整代理地址
        self._loaded_proxy = ""            # 磁盘上的脱敏地址（用于判断主机是否被改过）
        self._vision_key_blob = ""        # 兼容旧版：单套 AI API Key 的 DPAPI 密文
        self._vision_key = ""             # 解密后的完整密钥（只在内存）
        self._vision_key_cleared = False  # 用户明确点「清除」时允许一次 save 清空密钥
        self._vision_keys = {}            # 多套配置：索引 → 明文密钥（只在本次会话内存）
        self._extra_fields: Dict[str, Any] = {}   # 本版不认识的字段：保存时原样写回
        self.recovered_from_backup = False

    def _read_document(self) -> Dict[str, Any]:
        """读 settings.json；损坏时尝试 *.bak 回退（迁移/崩溃后仍能恢复原配置）。"""
        path = self.paths.settings_path
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
            if isinstance(raw, dict):
                return raw
            raise ValueError("设置文件不是 JSON 对象")
        except (OSError, ValueError) as exc:
            log.warning("设置文件损坏：%s（%s）", path, exc)
            try:
                shutil.copy2(path, "%s.corrupt-%d" % (path, int(time.time())))
            except OSError:
                pass
            backup = path + ".bak"
            if os.path.isfile(backup):
                try:
                    with open(backup, "r", encoding="utf-8") as handle:
                        recovered = json.load(handle)
                    if isinstance(recovered, dict):
                        self.recovered_from_backup = True
                        log.warning("已从上次保存的备份恢复设置：%s", backup)
                        return recovered
                except (OSError, ValueError) as backup_error:
                    log.warning("设置备份也无法读取：%s", backup_error)
            return {}

    def _backup_before_migration(self, document: Dict[str, Any]) -> None:
        """旧结构首次迁移前保留原文件；同版本重复启动不会重复备份。"""
        version = document.get("schema_version")
        if version == SETTINGS_SCHEMA_VERSION:
            return
        target = "%s.pre-v%s" % (self.paths.settings_path, version if version is not None else 0)
        if os.path.exists(self.paths.settings_path) and not os.path.exists(target):
            try:
                shutil.copy2(self.paths.settings_path, target)
                log.info("升级配置前已备份原设置：%s", os.path.basename(target))
            except OSError as exc:
                log.warning("备份旧设置失败（%s）；保存仍会继续，原文件保留在数据目录", exc)

    def load(self, *, force: bool = False) -> Settings:
        if self._settings is not None and not force:
            return self._settings
        raw = self._read_document()
        if not isinstance(raw, dict):
            raw = {}
        self._backup_before_migration(raw)
        raw = dict(raw)
        raw.pop("schema_version", None)
        protected = str(raw.pop(PROXY_SECRET_FIELD, "") or "")
        vision_blob = str(raw.pop(VISION_SECRET_FIELD, "") or "")
        # 旧版单密钥迁移：把密文挂到第一套配置上，避免升级后要求重新填 Key。
        from .vision_profiles import default_profile
        profiles = raw.get("vision_profiles")
        if vision_blob and isinstance(profiles, list) and profiles and not profiles[0].get("key_blob"):
            profiles = [dict(item) for item in profiles]
            profiles[0] = dict(profiles[0], key_blob=vision_blob, has_key=True)
            raw = dict(raw, vision_profiles=profiles)
        known = {item.name for item in dataclass_fields(Settings)}
        self._extra_fields = {key: value for key, value in raw.items() if key not in known}
        settings = Settings.from_dict(raw)
        self._loaded_proxy = settings.proxy
        self._protected_proxy_blob = protected
        self._secret_proxy_url = ""
        self._vision_key_blob = vision_blob
        self._vision_key = ""
        if vision_blob:
            try:
                self._vision_key = decode_api_key(vision_blob)
            except Exception as exc:  # noqa: BLE001 - 换用户/密文损坏不猜密钥
                log.warning("无法解密已保存的 AI API Key（%s）；请重新填写", exc)
            if not settings.vision_api_key or settings.vision_api_key == VISION_SECRET_SENTINEL:
                settings.vision_api_key = VISION_SECRET_SENTINEL   # 只放占位符，明文由 vision_api_key() 提供
        self._vision_keys = {}
        if self._vision_key and settings.vision_profiles:
            self._vision_keys[int(settings.vision_active_profile)] = self._vision_key
        if protected:
            try:
                secret = decode_proxy_secret(protected)
            except Exception as exc:  # 换用户/换电脑或密文损坏：保留原密文，不猜密码
                log.warning("无法解密已保存的代理凭据（%s）；代理认证信息需重新填写", exc)
                settings.proxy = strip_proxy_credentials(settings.proxy)
            else:
                parsed = proxy_parts(settings.proxy)
                if parsed and parsed[1] is not None and not _has_sentinel(parsed):
                    # 磁盘上出现明文凭据（手动编辑或旧版遗留）：以磁盘为准，下次保存重新加密
                    self._secret_proxy_url = settings.proxy
                    self._protected_proxy_blob = ""
                else:
                    self._secret_proxy_url = secret
                    settings.proxy = secret
        self._settings = settings
        return settings

    def save(self, settings: Settings) -> None:
        self._settings = settings
        data = settings.to_dict()
        # 保留本版不认识的字段（降级/回滚时不会悄悄丢掉新版本配置）。
        for key, value in self._extra_fields.items():
            data.setdefault(key, value)
        data["schema_version"] = SETTINGS_SCHEMA_VERSION
        # 多套 AI 配置的密钥保存在各 profile 的 key_blob 里；
        # 顶层 vision_api_key 只是当前配置「有没有密钥」的占位符，绝不能写明文。
        from .vision_profiles import normalize_profile
        active = max(0, min(len(data.get("vision_profiles") or []) - 1,
                            int(data.get("vision_active_profile") or 0)))
        profiles = [normalize_profile(item, index=i)
                    for i, item in enumerate(data.get("vision_profiles") or [])]
        if not profiles:
            profiles = [normalize_profile({}, 0)]
        current_key = self._vision_keys.get(active, "") or (
            self._vision_key if active == 0 else "")
        form_key = str(data.get("vision_api_key") or "").strip()
        if form_key and form_key != VISION_SECRET_SENTINEL:
            current_key = form_key
        # 明文密钥（无论来自表单还是 _vision_keys）都要确保当前 profile 有密文；
        # 这样重启后仍能解密，换配置也不会丢。
        from .vision_profiles import encrypt_key
        if current_key and not profiles[active].get("key_blob"):
            blob, stored = encrypt_key(current_key)
            profiles[active]["key_blob"] = blob if stored else ""
        if form_key and form_key != VISION_SECRET_SENTINEL:
            self._vision_keys[active] = form_key
            if active == 0:
                self._vision_key = form_key
            blob, stored = encrypt_key(form_key)
            profiles[active]["key_blob"] = blob if stored else ""
        if getattr(self, "_vision_key_cleared", False):
            current_key = ""
            self._vision_keys.pop(active, None)
            if active == 0:
                self._vision_key = ""
                self._vision_key_blob = ""
            profiles[active]["key_blob"] = ""
            self._vision_key_cleared = False
        profiles[active]["has_key"] = bool(profiles[active]["key_blob"]) or bool(current_key)
        data["vision_profiles"] = profiles
        settings.vision_profiles = profiles   # 内存与磁盘保持一致，避免下次 save 把密文冲掉
        settings.vision_api_key = VISION_SECRET_SENTINEL if profiles[active]["has_key"] else ""
        data["vision_active_profile"] = active
        data["vision_api_key"] = VISION_SECRET_SENTINEL if profiles[active]["has_key"] else ""
        # 兼容旧版单密钥字段：当前套的密文同时写一份，降级时不会丢密钥。
        if active == 0 and profiles[active]["key_blob"]:
            data[VISION_SECRET_FIELD] = profiles[active]["key_blob"]
            self._vision_key_blob = profiles[active]["key_blob"]
        else:
            data.pop(VISION_SECRET_FIELD, None)
        full = self._resolve_proxy_for_save(str(data.get("proxy") or ""))
        if proxy_parts(full) and proxy_parts(full)[1] is not None:
            try:
                blob = encode_proxy_secret(full)
            except Exception as exc:  # 非 Windows / DPAPI 不可用：退回明文并明确记录
                log.warning("代理凭据加密失败（%s），本机代理密码将明文保存；请改用可用的 Windows 用户环境", exc)
                data["proxy"] = full
                data.pop(PROXY_SECRET_FIELD, None)
                self._secret_proxy_url = full
                self._protected_proxy_blob = ""
            else:
                data["proxy"] = sanitize_proxy(full)
                data[PROXY_SECRET_FIELD] = blob
                self._secret_proxy_url = full
                self._protected_proxy_blob = blob
        else:
            data["proxy"] = full
            known_host = proxy_host(self._secret_proxy_url) or proxy_host(self._loaded_proxy)
            if self._protected_proxy_blob and known_host and proxy_host(full) == known_host:
                # 同一代理只是没重新填认证（含解密失败的场景）：保留原密文，不要抹掉凭据
                data[PROXY_SECRET_FIELD] = self._protected_proxy_blob
            else:
                data.pop(PROXY_SECRET_FIELD, None)
                self._secret_proxy_url = ""
                self._protected_proxy_blob = ""
        self._loaded_proxy = str(data.get("proxy") or "")
        self._keep_previous_backup()
        atomic_write_json(self.paths.settings_path, data)

    def _keep_previous_backup(self) -> None:
        """保存前保留上一份设置，用于主文件损坏/写入中断时回退。失败不影响本次保存。"""
        path = self.paths.settings_path
        if not os.path.isfile(path):
            return
        try:
            shutil.copy2(path, path + ".bak")
        except OSError as exc:
            log.debug("保留设置备份失败：%s", exc)

    def _resolve_proxy_for_save(self, proxy: str) -> str:
        """把界面回传的占位符（user:***@host）换成已保存的真实凭据；没有已存凭据时去掉占位符。"""
        parsed = proxy_parts(proxy)
        if not parsed or parsed[1] is None:
            return str(proxy or "").strip()
        scheme, user, password, host, path, query, fragment = parsed
        known = proxy_parts(self._secret_proxy_url) if self._secret_proxy_url else None
        if user == PROXY_SECRET_SENTINEL:
            user = known[1] if known else None
        if password == PROXY_SECRET_SENTINEL and known:
            password = known[2]   # 可能是 None（用户名即令牌，没有密码部分）
        if user is None or user == PROXY_SECRET_SENTINEL:
            return _build_proxy(scheme, None, host, path, query, fragment)
        userinfo = "%s:%s" % (user, password) if password is not None else user
        return _build_proxy(scheme, userinfo, host, path, query, fragment)

    def update(self, **changes) -> Settings:
        settings = self.load()
        data = settings.to_dict()
        data.update(changes)
        # 明文 AI API Key 只由 save() 加密进 profile；内存 Settings 永远只留占位符。
        key = str(data.get('vision_api_key') or '').strip()
        if key and key != VISION_SECRET_SENTINEL:
            active = max(0, min(len(data.get('vision_profiles') or []) - 1,
                                int(data.get('vision_active_profile') or 0)))
            self._vision_keys[active] = key
            if active == 0:
                self._vision_key = key
            data['vision_api_key'] = VISION_SECRET_SENTINEL
        self._settings = Settings.from_dict(data)
        self.save(self._settings)
        return self._settings

    @property
    def settings(self) -> Settings:
        return self.load()

    def vision_api_key(self, index: Optional[int] = None) -> str:
        """供视觉服务取当前（或指定）AI 配置的完整密钥；明文只存在内存。"""
        self.load()   # 新建的 ConfigManager 还没读 settings.json 时先把密文载入内存
        settings = self._settings
        chosen = int(getattr(settings, "vision_active_profile", 0)) if index is None else int(index)
        if chosen in self._vision_keys:
            return self._vision_keys[chosen]
        profiles = list(getattr(settings, "vision_profiles", ()) or ())
        if 0 <= chosen < len(profiles):
            from .vision_profiles import profile_key
            key = profile_key(profiles[chosen])
            if key:
                self._vision_keys[chosen] = key
                return key
        # 旧版迁移路径：单套密钥密文不在 profiles 里时仍能取到。
        if chosen == 0 and not self._vision_key and self._vision_key_blob:
            try:
                self._vision_key = decode_api_key(self._vision_key_blob)
            except Exception:  # noqa: BLE001 - 换用户/密文损坏，交给环境变量或提示重填
                self._vision_key = ""
        return self._vision_key if chosen == 0 else ""

    def set_vision_api_key(self, key: str, index: Optional[int] = None) -> None:
        """保存当前（或指定）AI 配置的密钥：写入密文，不写明文。"""
        settings = self.load()
        chosen = int(settings.vision_active_profile) if index is None else int(index)
        profiles = [dict(item) for item in settings.vision_profiles]
        if not 0 <= chosen < len(profiles):
            return
        from .vision_profiles import encrypt_key, normalize_profile
        blob, stored = encrypt_key(key)
        text = str(key or "").strip()
        if text and text != VISION_SECRET_SENTINEL:
            self._vision_keys[chosen] = text
            if chosen == 0:
                self._vision_key = text
            if stored:
                profiles[chosen]["key_blob"] = blob
            else:
                # DPAPI 不可用时只保留本次会话内存，密文字段不动或不落盘。
                profiles[chosen]["key_blob"] = ""
        elif not text:
            self._vision_keys.pop(chosen, None)
            if chosen == 0:
                self._vision_key = ""
                self._vision_key_blob = ""
            profiles[chosen]["key_blob"] = ""
        profiles[chosen]["has_key"] = bool(profiles[chosen].get("key_blob")) or bool(
            self._vision_keys.get(chosen))
        settings.vision_profiles = [normalize_profile(item, index=i)
                                    for i, item in enumerate(profiles)]
        settings.vision_api_key = VISION_SECRET_SENTINEL if settings.vision_profiles[chosen]["has_key"] else ""
        self.save(settings)


def load_accounts_document(paths: Optional[AppPaths] = None) -> Dict[str, Any]:
    paths = paths or AppPaths()
    raw = read_json(paths.accounts_path, {"version": 1, "accounts": []})
    if not isinstance(raw, dict):
        raw = {"version": 1, "accounts": []}
    if not isinstance(raw.get("accounts"), list):
        raw["accounts"] = []
    raw.setdefault("version", 1)
    return raw


def save_accounts_document(document: Dict[str, Any], paths: Optional[AppPaths] = None) -> None:
    paths = paths or AppPaths()
    document = dict(document)
    document["version"] = int(document.get("version") or 1)
    document["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    atomic_write_json(paths.accounts_path, document)
