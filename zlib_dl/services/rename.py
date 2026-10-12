# -*- coding: utf-8 -*-
"""按当前命名模板重排书库文件：只算计划、不直接动文件，便于先预览再执行。

设计要点：
- 只处理"书库里有记录且文件存在"的条目；文件缺失的跳过并说明原因；
- 目标位置由 naming.render 计算，重名时用 unique_path 加 "(2)" 后缀，绝不覆盖；
- 计划是纯函数（plan_rename），执行（apply_rename）只做 os.replace 与数据库更新，
  两者分开后测试不必真的移动文件，界面也能先显示"从哪到哪"。
- 已经符合模板的文件不列入计划，避免无意义的改动。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional

from ..logs import log
from ..naming import book_fields, render
from ..netutil import unique_path


@dataclass
class RenameItem:
    record_id: int
    title: str
    author: str
    extension: str
    source: str
    target: str
    reason: str = ""        # 非空表示跳过（不执行），例如"文件不存在"
    conflict: bool = False  # 目标被别的文件占用，执行时会加 (2) 后缀

    @property
    def skipped(self) -> bool:
        return bool(self.reason)

    @property
    def changed(self) -> bool:
        return not self.skipped and os.path.normcase(self.source) != os.path.normcase(self.target)


@dataclass
class RenamePlan:
    base_dir: str
    template: str
    items: List[RenameItem] = field(default_factory=list)

    @property
    def moves(self) -> List[RenameItem]:
        return [item for item in self.items if item.changed and not item.skipped]

    @property
    def skipped(self) -> List[RenameItem]:
        return [item for item in self.items if item.skipped]

    @property
    def unchanged(self) -> List[RenameItem]:
        return [item for item in self.items if not item.skipped and not item.changed]


def plan_rename(records: List[Dict], *, base_dir: str, template: str, exists=os.path.isfile) -> RenamePlan:
    """计算重排计划。

    records 是书库行（dict，含 id/title/author/extension/file_path/year 等）。
    base_dir 是保存目录；模板为空时返回空计划（界面会提示先设置模板）。
    """
    plan = RenamePlan(base_dir=base_dir, template=template)
    if not template:
        return plan
    taken = set()   # 计划内已占用的目标（Windows 下大小写不敏感）
    for record in records:
        source = str(record.get("file_path") or "")
        extension = str(record.get("extension") or os.path.splitext(source)[1].lstrip(".")).lower()
        item = RenameItem(record_id=int(record.get("id") or 0), title=str(record.get("title") or ""),
                          author=str(record.get("author") or ""), extension=extension, source=source,
                          target="")
        if not source:
            item.reason = "没有文件路径"
            plan.items.append(item)
            continue
        if not exists(source):
            item.reason = "文件不存在"
            plan.items.append(item)
            continue
        try:
            fields = book_fields(title=record.get("title"), author=record.get("author"),
                                 publisher=record.get("publisher"), year=record.get("year"),
                                 language=record.get("language"), extension=extension,
                                 id=record.get("book_id"))
            folders, stem = render(template, fields)
        except ValueError as exc:
            item.reason = "模板无效：%s" % exc
            plan.items.append(item)
            continue
        target = os.path.join(base_dir, *folders, "%s.%s" % (stem, extension) if extension else stem)
        if os.path.normcase(target) == os.path.normcase(source):
            item.target = target
            plan.items.append(item)
            continue
        # 计划内互相冲突或磁盘上已有同名文件：加 (2)/(3) 后缀，绝不覆盖
        key = os.path.normcase(target)
        if key in taken or exists(target):
            target = unique_path(os.path.dirname(target), os.path.basename(target))
            key = os.path.normcase(target)
            item.conflict = True
        taken.add(key)
        item.target = target
        plan.items.append(item)
    return plan


def apply_rename(plan: RenamePlan, *, update_path) -> Dict[str, int]:
    """执行计划：先移动文件，成功后再更新数据库路径。

    update_path(record_id, new_path) 由调用方提供（书库页传 ctx.db.relink_download）。
    单个条目失败不影响其它条目；返回 {moved, skipped, failed}。
    """
    result = {"moved": 0, "skipped": len(plan.skipped), "failed": 0}
    for item in plan.moves:
        try:
            folder = os.path.dirname(item.target)
            if folder:
                os.makedirs(folder, exist_ok=True)
            os.replace(item.source, item.target)
        except OSError as exc:
            item.reason = "移动失败：%s" % exc
            result["failed"] += 1
            log.warning("重排文件失败：%s → %s：%s", item.source, item.target, exc)
            continue
        try:
            update_path(item.record_id, item.target)
        except Exception as exc:  # noqa: BLE001 - 文件已移动，数据库更新失败只记录
            item.reason = "文件已移动，但更新记录失败：%s" % exc
            result["failed"] += 1
            log.warning("重排后更新书库记录失败：%s", exc)
            continue
        result["moved"] += 1
    return result


def describe(item: RenameItem, *, base_dir: str) -> str:
    """给界面显示的简短描述：相对保存目录的路径。"""
    def shorten(path: str) -> str:
        if not path:
            return ""
        try:
            relative = os.path.relpath(path, base_dir)
        except ValueError:      # Windows 上不同盘符
            return path
        return path if relative.startswith("..") else relative
    return shorten(item.source)
