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

import json
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, Optional

from . import config
from .logs import log
from .models import Settings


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


class ConfigManager:
    """settings.json 的读写；字段缺失/多余都安全。"""

    def __init__(self, paths: Optional[AppPaths] = None) -> None:
        self.paths = paths or AppPaths()
        self._settings: Optional[Settings] = None

    def load(self, *, force: bool = False) -> Settings:
        if self._settings is not None and not force:
            return self._settings
        raw = read_json(self.paths.settings_path, {})
        if not isinstance(raw, dict):
            raw = {}
        self._settings = Settings.from_dict(raw)
        return self._settings

    def save(self, settings: Settings) -> None:
        self._settings = settings
        atomic_write_json(self.paths.settings_path, settings.to_dict())

    def update(self, **changes) -> Settings:
        settings = self.load()
        data = settings.to_dict()
        data.update(changes)
        self._settings = Settings.from_dict(data)
        self.save(self._settings)
        return self._settings

    @property
    def settings(self) -> Settings:
        return self.load()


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
