# -*- coding: utf-8 -*-
"""本地持久化：GUI 设置、统一下载队列、下载历史、已保存结果、书单快捷入口。"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

from .config import DOUBAN_BUILTIN_SHORTCUTS, HERE, WEREAD_BUILTIN_SHORTCUTS
from .protocol import parse_book_ref

# ══════════════════════════════════════════════════════════════════════
# 12. Windows 桌面 GUI（Tkinter，标准库，无额外运行依赖）
# ══════════════════════════════════════════════════════════════════════
def _program_dir() -> str:
    """GUI 默认文件目录：打包 EXE 时取 EXE 所在目录，源码运行时取脚本目录。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return HERE


def _settings_file_path() -> str:
    """GUI 配置使用用户可写目录，避免 EXE 放在 Program Files 时保存失败。"""
    if os.name == "nt":
        root = os.environ.get("APPDATA") or os.path.expanduser("~")
        return os.path.join(root, "WeReadDownloader", "settings.json")
    root = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(root, "WeReadDownloader", "settings.json")


def _load_gui_settings() -> Dict[str, Any]:
    path = _settings_file_path()
    try:
        with open(path, encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_gui_settings(data: Dict[str, Any]) -> None:
    path = _settings_file_path()
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(data, fp, ensure_ascii=False, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _download_queue_path() -> str:
    """v3.7：统一下载队列保存在用户配置目录，和具体输出目录解耦。"""
    return os.path.join(os.path.dirname(_settings_file_path()), "download_queue.json")


def _saved_results_dir() -> str:
    """v4.7：榜单/书单解析与匹配结果的持久化目录。"""
    return os.path.join(os.path.dirname(_settings_file_path()), "saved_results")


def _booklist_shortcuts_path() -> str:
    """v4.7：用户自定义的微信/豆瓣书单快捷入口，并记录左栏分组。"""
    return os.path.join(os.path.dirname(_settings_file_path()), "booklist_shortcuts.json")


class BooklistShortcutStore:
    """持久化用户自定义书单快捷入口；内置入口只读。"""

    BUILTINS = {
        "weread": WEREAD_BUILTIN_SHORTCUTS,
        "douban": DOUBAN_BUILTIN_SHORTCUTS,
    }

    def __init__(self, path: str) -> None:
        self.path = path
        self.custom: Dict[str, List[Dict[str, Any]]] = {"weread": [], "douban": []}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fp:
                obj = json.load(fp)
            if not isinstance(obj, dict):
                return
            for kind in ("weread", "douban"):
                rows = obj.get(kind)
                if not isinstance(rows, list):
                    continue
                clean = []
                seen = set()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    url = str(row.get("url") or "").strip()
                    name = str(row.get("name") or "").strip()
                    rid = str(row.get("id") or uuid.uuid4().hex)
                    if not url or not name or url in seen:
                        continue
                    seen.add(url)
                    group = str(row.get("group") or "custom")
                    if group not in ("builtin", "custom"):
                        group = "custom"
                    clean.append({
                        "id": rid, "name": name, "url": url,
                        "builtin": False, "group": group,
                    })
                self.custom[kind] = clean
        except (OSError, ValueError, TypeError):
            pass

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        payload = {
            "version": 2,
            "weread": [{k: r.get(k) for k in ("id", "name", "url", "group")} for r in self.custom["weread"]],
            "douban": [{k: r.get(k) for k in ("id", "name", "url", "group")} for r in self.custom["douban"]],
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def rows(self, kind: str) -> List[Dict[str, Any]]:
        kind = "douban" if kind == "douban" else "weread"
        builtins = [dict(x, id="builtin_%s" % i, builtin=True, group="builtin")
                    for i, x in enumerate(self.BUILTINS[kind])]
        return builtins + [dict(x) for x in self.custom[kind]]

    def find_by_url(self, kind: str, url: str) -> Optional[Dict[str, Any]]:
        target = str(url or "").strip()
        for row in self.rows(kind):
            if str(row.get("url") or "").strip() == target:
                return row
        return None

    def is_fixed(self, kind: str, url: str) -> bool:
        return self.find_by_url(kind, url) is not None

    def get_custom(self, kind: str, item_id: str) -> Optional[Dict[str, Any]]:
        kind = "douban" if kind == "douban" else "weread"
        for row in self.custom[kind]:
            if str(row.get("id")) == str(item_id):
                return row
        return None

    def add(self, kind: str, name: str, url: str, group: str = "custom") -> Tuple[Optional[Dict[str, Any]], bool]:
        kind = "douban" if kind == "douban" else "weread"
        existing = self.find_by_url(kind, url)
        if existing is not None:
            return existing, False
        group = "builtin" if str(group) == "builtin" else "custom"
        row = {
            "id": uuid.uuid4().hex, "name": str(name).strip(),
            "url": str(url).strip(), "builtin": False, "group": group,
        }
        self.custom[kind].append(row)
        self.save()
        return row, True

    def update(self, kind: str, item_id: str, name: str, url: str,
               group: Optional[str] = None) -> Dict[str, Any]:
        kind = "douban" if kind == "douban" else "weread"
        row = self.get_custom(kind, item_id)
        if row is None:
            raise ValueError("只能修改用户自定义书单")
        conflict = self.find_by_url(kind, url)
        if conflict is not None and str(conflict.get("id")) != str(item_id):
            raise ValueError("该链接已经存在于左侧书单中")
        row["name"] = str(name).strip()
        row["url"] = str(url).strip()
        if group is not None:
            row["group"] = "builtin" if str(group) == "builtin" else "custom"
        elif str(row.get("group") or "") not in ("builtin", "custom"):
            row["group"] = "custom"
        self.save()
        return row

    def rename_existing(self, kind: str, url: str, name: str) -> bool:
        row = self.find_by_url(kind, url)
        if not row or row.get("builtin"):
            return False
        custom = self.get_custom(kind, str(row.get("id") or ""))
        if not custom:
            return False
        custom["name"] = str(name).strip()
        self.save()
        return True

    def delete(self, kind: str, item_id: str) -> bool:
        kind = "douban" if kind == "douban" else "weread"
        before = len(self.custom[kind])
        self.custom[kind] = [r for r in self.custom[kind] if str(r.get("id")) != str(item_id)]
        changed = len(self.custom[kind]) != before
        if changed:
            self.save()
        return changed


class SavedResultStore:
    """保存可重复调用的榜单/书单结果。

    同一来源 + 同一结果类型 + 同一匹配策略使用稳定文件名，重新保存会原子覆盖最新版本。
    """

    TYPE_LABELS = {
        "weread_category": "微信榜单/分类页",
        "douban_match": "豆瓣→微信读书匹配",
    }

    def __init__(self, folder: str) -> None:
        self.folder = folder
        os.makedirs(self.folder, exist_ok=True)

    def _path(self, kind: str, source_url: str, options: Optional[Dict[str, Any]] = None) -> str:
        mode = str((options or {}).get("mode") or "")
        digest = hashlib.sha1((str(kind) + "\n" + str(source_url) + "\n" + mode).encode("utf-8")).hexdigest()[:16]
        return os.path.join(self.folder, "%s_%s.json" % (kind, digest))

    def save(self, kind: str, source_url: str, title: str, data: Any,
             meta: Optional[Dict[str, Any]] = None,
             options: Optional[Dict[str, Any]] = None) -> str:
        path = self._path(kind, source_url, options)
        payload = {
            "version": 1,
            "kind": str(kind),
            "type_label": self.TYPE_LABELS.get(str(kind), str(kind)),
            "source_url": str(source_url or ""),
            "title": str(title or ""),
            "saved_at": int(time.time()),
            "meta": dict(meta or {}),
            "options": dict(options or {}),
            "data": data,
        }
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return path

    def list(self) -> List[Dict[str, Any]]:
        rows: List[Dict[str, Any]] = []
        try:
            names = [n for n in os.listdir(self.folder) if n.lower().endswith(".json")]
        except OSError:
            names = []
        for name in names:
            path = os.path.join(self.folder, name)
            try:
                with open(path, encoding="utf-8") as fp:
                    obj = json.load(fp)
                if not isinstance(obj, dict):
                    continue
                data = obj.get("data")
                count = len(data) if isinstance(data, list) else 0
                rows.append({
                    "path": path,
                    "kind": str(obj.get("kind") or ""),
                    "type_label": str(obj.get("type_label") or self.TYPE_LABELS.get(str(obj.get("kind") or ""), "")),
                    "source_url": str(obj.get("source_url") or ""),
                    "title": str(obj.get("title") or ""),
                    "saved_at": int(obj.get("saved_at") or 0),
                    "count": count,
                    "options": obj.get("options") if isinstance(obj.get("options"), dict) else {},
                })
            except Exception:
                continue
        rows.sort(key=lambda x: int(x.get("saved_at") or 0), reverse=True)
        return rows

    def load(self, path: str) -> Dict[str, Any]:
        with open(path, encoding="utf-8") as fp:
            obj = json.load(fp)
        if not isinstance(obj, dict) or not isinstance(obj.get("data"), list):
            raise ValueError("保存结果文件格式无效")
        return obj

    def delete(self, path: str) -> bool:
        try:
            os.remove(path)
            return True
        except OSError:
            return False


class PersistentDownloadQueue:
    """跨重启持久化的统一下载任务队列。

    所有下载入口（单本、剪贴板、批量、书架、分类页、失败重试）最终都写入这里。
    GUI 事件队列仍使用 WeReadDownloaderApp.queue，两者职责完全分离。
    """
    VALID_STATUSES = {"queued", "running", "completed", "failed", "stopped"}

    def __init__(self, path: str) -> None:
        self.path = path
        self.items: List[Dict[str, Any]] = []
        self._load()

    @staticmethod
    def _book_id(ref: str) -> str:
        raw = str(ref or "").strip()
        try:
            parsed = parse_book_ref(raw)
        except Exception:
            parsed = ""
        return str(parsed or raw).strip()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fp:
                payload = json.load(fp)
            items = payload.get("items") if isinstance(payload, dict) else []
            if not isinstance(items, list):
                items = []
        except (OSError, ValueError, TypeError):
            items = []

        normalized: List[Dict[str, Any]] = []
        seen = set()
        changed = False
        for row in items:
            if not isinstance(row, dict):
                continue
            book_id = self._book_id(row.get("book_id") or row.get("ref") or "")
            if not book_id or book_id in seen:
                continue
            seen.add(book_id)
            status = str(row.get("status") or "queued")
            if status not in self.VALID_STATUSES:
                status = "queued"
                changed = True
            # 程序异常退出时，running 不能永久卡死；下次启动自动回到待下载。
            if status == "running":
                status = "queued"
                changed = True
                row = dict(row)
                row["last_error"] = "上次程序退出时任务尚未完成，已自动恢复到待下载"
            now = int(time.time())
            normalized.append({
                "book_id": book_id,
                "ref": str(row.get("ref") or book_id),
                "title": str(row.get("title") or ""),
                "source": str(row.get("source") or "历史任务"),
                "sources": list(row.get("sources") or []),
                "status": status,
                "added_at": int(row.get("added_at") or now),
                "updated_at": int(row.get("updated_at") or now),
                "last_code": row.get("last_code"),
                "last_error": str(row.get("last_error") or ""),
                "epub_path": str(row.get("epub_path") or ""),   # v4.18.4：完成后的 EPUB 位置
            })
        self.items = normalized
        if changed:
            self.save()

    def save(self) -> None:
        folder = os.path.dirname(self.path)
        os.makedirs(folder, exist_ok=True)
        tmp = self.path + ".tmp"
        payload = {
            "version": 1,
            "saved_at": int(time.time()),
            "items": self.items,
        }
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def get(self, book_id: str) -> Optional[Dict[str, Any]]:
        bid = self._book_id(book_id)
        for row in self.items:
            if row.get("book_id") == bid:
                return row
        return None

    def add(self, ref: str, title: str = "", source: str = "",
            reactivate_completed: bool = False, _save_now: bool = True) -> Tuple[Dict[str, Any], bool]:
        book_id = self._book_id(ref)
        if not book_id:
            raise ValueError("空 bookId")
        now = int(time.time())
        row = self.get(book_id)
        created = row is None
        source = str(source or "未知来源")
        if row is None:
            row = {
                "book_id": book_id,
                "ref": str(ref or book_id).strip() or book_id,
                "title": str(title or ""),
                "source": source,
                "sources": [source] if source else [],
                "status": "queued",
                "added_at": now,
                "updated_at": now,
                "last_code": None,
                "last_error": "",
                "epub_path": "",
            }
            self.items.append(row)
        else:
            if title:
                row["title"] = str(title)
            sources = list(row.get("sources") or [])
            if source and source not in sources:
                sources.append(source)
            row["sources"] = sources
            if source:
                row["source"] = source
            status = str(row.get("status") or "queued")
            if status in ("failed", "stopped"):
                row["status"] = "queued"
                row["last_error"] = ""
                row["last_code"] = None
            elif status == "completed" and reactivate_completed:
                row["status"] = "queued"
                row["last_error"] = ""
                row["last_code"] = None
            row["updated_at"] = now
        if _save_now:
            self.save()
        return row, created

    def add_many(self, refs: Iterable[str], title_map: Optional[Dict[str, str]] = None,
                 source: str = "", reactivate_completed: bool = False) -> List[str]:
        title_map = title_map or {}
        added: List[str] = []
        changed = False
        for ref in refs:
            raw = str(ref or "").strip()
            if not raw:
                continue
            bid = self._book_id(raw)
            before = self.get(bid)
            before_status = str(before.get("status")) if before else ""
            row, created = self.add(
                raw, title=title_map.get(bid, ""), source=source,
                reactivate_completed=reactivate_completed, _save_now=False)
            # “added”表示这次确实进入可下载状态，而非仅命中已完成/运行项。
            if row.get("status") == "queued" and (created or before_status != "queued"):
                added.append(bid)
            elif created:
                added.append(bid)
            changed = True
        if changed:
            self.save()
        return added

    def refs(self, statuses: Iterable[str] = ("queued",)) -> List[str]:
        wanted = set(statuses)
        return [str(x.get("book_id")) for x in self.items if x.get("status") in wanted]

    def mark(self, book_id: str, status: str, code: Any = None, error: str = "") -> None:
        if status not in self.VALID_STATUSES:
            raise ValueError("invalid queue status: %s" % status)
        row = self.get(book_id)
        if row is None:
            row, _ = self.add(book_id, source="运行时恢复")
        row["status"] = status
        row["updated_at"] = int(time.time())
        if code is not None:
            row["last_code"] = code
        if error:
            row["last_error"] = str(error)
        elif status in ("queued", "running", "completed"):
            row["last_error"] = ""
            if status in ("queued", "running", "completed"):
                row["last_code"] = None if status != "failed" else row.get("last_code")
        self.save()

    def set_epub_path(self, book_id: str, path: str) -> None:
        row = self.get(book_id)
        if row is None or not path or row.get("epub_path") == path:
            return
        row["epub_path"] = str(path)
        self.save()

    def update_title(self, book_id: str, title: str) -> None:
        if not title:
            return
        row = self.get(book_id)
        if row is None:
            row, _ = self.add(book_id, title=title, source="运行时识别")
        elif row.get("title") != title:
            row["title"] = title
            row["updated_at"] = int(time.time())
            self.save()

    def retry_failed(self) -> List[str]:
        refs = []
        now = int(time.time())
        for row in self.items:
            if row.get("status") in ("failed", "stopped"):
                row["status"] = "queued"
                row["updated_at"] = now
                row["last_error"] = ""
                row["last_code"] = None
                refs.append(str(row.get("book_id")))
        if refs:
            self.save()
        return refs

    def reorder(self, book_ids: Iterable[str]) -> None:
        """v4.18.8：按给定 bookId 顺序重排（拖动排序）；未列出的任务保持原相对顺序排在后面。"""
        rank = {}
        for b in book_ids:
            rank.setdefault(self._book_id(b), len(rank))
        indexed = list(enumerate(self.items))
        indexed.sort(key=lambda t: (rank.get(t[1].get("book_id"), len(rank) + t[0])))
        new_items = [row for _i, row in indexed]
        if new_items != self.items:
            self.items = new_items
            self.save()

    def move_to_front(self, book_id: str) -> bool:
        """v4.18.6：把任务移到队列最前（插队/设为下一本时调整显示与下次运行的顺序）。"""
        row = self.get(book_id)
        if row is None:
            return False
        self.items.remove(row)
        self.items.insert(0, row)
        self.save()
        return True

    def remove(self, book_ids: Iterable[str]) -> int:
        ids = {self._book_id(x) for x in book_ids}
        before = len(self.items)
        self.items = [x for x in self.items if x.get("book_id") not in ids or x.get("status") == "running"]
        removed = before - len(self.items)
        if removed:
            self.save()
        return removed

    def clear_completed(self) -> int:
        before = len(self.items)
        self.items = [x for x in self.items if x.get("status") != "completed"]
        removed = before - len(self.items)
        if removed:
            self.save()
        return removed

    def clear_all(self) -> Tuple[int, int]:
        """清空全部非运行任务；返回 (removed, running_kept)。"""
        running = [x for x in self.items if x.get("status") == "running"]
        removed = len(self.items) - len(running)
        self.items = running
        if removed:
            self.save()
        return removed, len(running)

    def counts(self) -> Dict[str, int]:
        out = {s: 0 for s in self.VALID_STATUSES}
        for row in self.items:
            st = str(row.get("status") or "")
            if st in out:
                out[st] += 1
        out["total"] = len(self.items)
        return out


def _download_history_path() -> str:
    return os.path.join(os.path.dirname(_settings_file_path()), "download_history.json")


class DownloadHistory:
    """轻量持久化下载历史。只记录终态，不参与下载调度。"""

    def __init__(self, path: str, max_items: int = 2000) -> None:
        self.path = path
        self.max_items = max_items
        self.items: List[Dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as fp:
                payload = json.load(fp)
            rows = payload.get("items") if isinstance(payload, dict) else []
            self.items = [x for x in (rows or []) if isinstance(x, dict)][-self.max_items:]
        except (OSError, ValueError, TypeError):
            self.items = []

    def save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump({"version": 1, "items": self.items[-self.max_items:]}, fp,
                      ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def add(self, book_id: str, title: str, source: str, status: str,
            code: Any = None, error: str = "") -> None:
        now = int(time.time())
        row = {
            "time": now,
            "book_id": str(book_id or ""),
            "title": str(title or ""),
            "source": str(source or ""),
            "status": str(status or ""),
            "code": code,
            "error": str(error or ""),
        }
        # 同一本书同一终态在 2 秒内重复上报时去重，避免 task_status + 收尾重复记两次。
        if self.items:
            prev = self.items[-1]
            if (prev.get("book_id") == row["book_id"] and
                    prev.get("status") == row["status"] and
                    now - int(prev.get("time") or 0) <= 2):
                self.items[-1] = row
                self.save()
                return
        self.items.append(row)
        self.items = self.items[-self.max_items:]
        self.save()

    def clear(self) -> None:
        self.items = []
        self.save()
