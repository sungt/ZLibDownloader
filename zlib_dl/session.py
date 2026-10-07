# -*- coding: utf-8 -*-
"""账号系统：每账户一份 session 文件 + 一个独立 ZLibraryClient（cookie 完全隔离）。

对应需求：禁止明文保存密码；优先保存和复用 remix_userid / remix_userkey；
旧明文会话首次读取时原子迁移为当前 Windows 用户范围的 DPAPI 密文。
"""

from __future__ import annotations

import json
import base64
import os
import threading
import time
from dataclasses import asdict, dataclass, field
from typing import Dict, Optional

from .logs import log
from .netutil import ensure_directory
from .storage import atomic_write_json
from .secrets import protect, unprotect


@dataclass
class SessionRecord:
    """一个账户的持久化会话（这个文件等同于账号密码，必须妥善保护）。"""

    cookies: Dict[str, str] = field(default_factory=dict)
    domain: str = ""
    mode: str = "eapi"
    user_id: str = ""
    email: str = ""
    saved_at: str = ""

    @classmethod
    def from_dict(cls, raw: Dict) -> "SessionRecord":
        return cls(
            cookies={str(k): str(v) for k, v in (raw.get("cookies") or {}).items()},
            domain=str(raw.get("domain") or ""),
            mode=str(raw.get("mode") or "eapi"),
            user_id=str(raw.get("user_id") or ""),
            email=str(raw.get("email") or ""),
            saved_at=str(raw.get("saved_at") or ""),
        )

    def to_dict(self) -> Dict:
        return asdict(self)


class SessionStore:
    """sessions/ 目录读写；原子写入；损坏文件不致命；多线程安全。"""

    def __init__(self, root: str) -> None:
        self.dir = os.path.join(root, "sessions")
        self._lock = threading.RLock()
        self.errors = {}

    def path(self, account_id: str) -> str:
        return os.path.join(self.dir, "%s.json" % account_id)

    def save(self, account_id: str, record: SessionRecord) -> str:
        with self._lock:
            ensure_directory(self.dir)
            record.saved_at = time.strftime("%Y-%m-%d %H:%M:%S")
            path = self.path(account_id)
            payload = protect(json.dumps(record.to_dict(), ensure_ascii=False).encode("utf-8"))
            atomic_write_json(path, {"version": 2, "protection": "windows-dpapi-user",
                                     "payload": base64.b64encode(payload).decode("ascii")})
            self.errors.pop(account_id, None)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass  # Windows 上 chmod 语义有限，尽力而为
            log.debug("已保存账户会话：%s", account_id)
            return path

    def load(self, account_id: str) -> Optional[SessionRecord]:
        path = self.path(account_id)
        with self._lock:
            if not os.path.exists(path):
                return None
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = json.load(handle)
                if not isinstance(raw, dict):
                    raise ValueError("会话文件结构无效")
                if raw.get("protection"):
                    if raw.get("protection") != "windows-dpapi-user" or raw.get("version") != 2:
                        raise ValueError("会话保护版本不受支持")
                    decoded = unprotect(base64.b64decode(raw["payload"], validate=True))
                    record = SessionRecord.from_dict(json.loads(decoded))
                else:
                    record = SessionRecord.from_dict(raw)
                    self.save(account_id, record)  # 原子迁移，不创建明文备份。
                self.errors.pop(account_id, None)
                return record
            except OSError as exc:
                # 保留原文件：加密暂时失败或换电脑后仍可回到原环境恢复。
                self.errors[account_id] = str(exc)
                log.warning("账户 %s 无法读取加密会话：%s", account_id, exc)
                return None
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                self.errors[account_id] = "会话文件损坏，请重新登录"
                log.warning("账户 %s 的会话文件损坏，请重新登录", account_id)
                corrupt = path + ".corrupt-%d" % int(time.time())
                try:
                    os.replace(path, corrupt)
                except OSError:
                    pass
                return None

    def delete(self, account_id: str) -> None:
        path = self.path(account_id)
        with self._lock:
            for candidate in (path, path + ".tmp"):
                try:
                    if os.path.exists(candidate):
                        os.remove(candidate)
                except OSError as exc:
                    log.warning("删除会话文件失败：%s（%s）", candidate, exc)

    def list_ids(self) -> list:
        if not os.path.isdir(self.dir):
            return []
        result = []
        for name in sorted(os.listdir(self.dir)):
            if name.endswith(".json"):
                result.append(name[:-5])
        return result
