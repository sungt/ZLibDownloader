"""只读文件核对、根目录映射预览及登记；不移动、覆盖或删除电子书。"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import os
from pathlib import Path
import threading

from ..library_catalog import path_key
from ..models import TaskStatus


class LibraryCancelled(ValueError):
    pass


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise LibraryCancelled('操作已取消，文件未修改')


def fingerprint(path, cancel=None):
    """读取前后都核对 stat，避免把读取中被替换的文件当作同一内容。"""
    check_cancel(cancel)
    before = os.stat(path)
    if not os.path.isfile(path):
        raise ValueError('不是普通文件')
    digest = hashlib.sha256()
    with open(path, 'rb') as stream:
        while True:
            check_cancel(cancel)
            block = stream.read(1024*1024)
            if not block:
                break
            digest.update(block)
    after = os.stat(path)
    identity = lambda stat: (stat.st_size, stat.st_mtime_ns, stat.st_ino)
    if identity(before) != identity(after):
        raise ValueError('文件在读取期间发生变化，请重新扫描')
    return {'sha256':digest.hexdigest(), 'filesize':after.st_size, 'mtime_ns':after.st_mtime_ns}


def inside(path, root):
    try:
        return os.path.commonpath((path_key(path), path_key(root))) == path_key(root)
    except ValueError:
        return False


def active_books(tasks):
    terminal = {TaskStatus.COMPLETED.value, TaskStatus.CANCELLED.value, TaskStatus.FAILED.value, TaskStatus.SKIPPED.value}
    return {(str(task.book_id), str(task.book_hash)) for task in tasks if task.status not in terminal}


@dataclass
class PathCandidate:
    id: int
    title: str
    before: str
    after: str = ''
    status: str = 'blocked'
    reason: str = ''
    sha256: str = ''
    filesize: int = 0
    mtime_ns: int = 0


@dataclass
class PathPlan:
    old_root: str
    new_root: str
    candidates: list[PathCandidate] = field(default_factory=list)


def plan_paths(records, old_root, new_root, *, missing_only=True, tasks=(), cancel=None, progress=None):
    old_root, new_root = os.path.abspath(old_root), os.path.abspath(new_root)
    if path_key(old_root) == path_key(new_root):
        raise ValueError('新旧根目录不能相同')
    if not os.path.isdir(new_root):
        raise ValueError('新根目录不存在')
    plan = PathPlan(old_root, new_root)
    busy = active_books(tasks)
    seen_targets, hashes = {}, {}
    for index, row in enumerate(records):
        check_cancel(cancel)
        candidate = PathCandidate(int(row['id']), row['title'], row['file_path'] or '')
        plan.candidates.append(candidate)
        if progress:
            progress(index+1, row['file_path'])
        if not candidate.before or not inside(candidate.before, old_root):
            candidate.reason = '不在旧根目录内'
            continue
        relative = os.path.relpath(os.path.abspath(candidate.before), old_root)
        candidate.after = os.path.abspath(os.path.join(new_root, relative))
        if not inside(candidate.after, new_root):
            candidate.reason = '目标链接指向新根目录之外'
            continue
        if (str(row['book_id']), str(row['book_hash'])) in busy:
            candidate.reason = '存在待处理或活动下载，请先处理对应任务'
            continue
        if missing_only and os.path.isfile(candidate.before):
            candidate.status, candidate.reason = 'unchanged', '原文件仍可用'
            continue
        if not os.path.isfile(candidate.after):
            candidate.reason = '新位置没有对应文件'
            continue
        if Path(candidate.after).suffix.lower().lstrip('.') != str(row['extension']).lower():
            candidate.reason = '文件格式与记录不一致'
            continue
        key = path_key(candidate.after)
        if key in seen_targets and path_key(candidate.before) != seen_targets[key]:
            candidate.reason = '多个不同原路径指向同一目标，需单独核对'
            continue
        seen_targets[key] = path_key(candidate.before)
        try:
            if key not in hashes:
                hashes[key] = fingerprint(candidate.after, cancel)
            info = hashes[key]
            candidate.sha256, candidate.filesize, candidate.mtime_ns = info['sha256'], info['filesize'], info['mtime_ns']
            if row.get('filesize') and int(row['filesize']) != info['filesize']:
                candidate.reason = '文件大小与原记录不一致'
                continue
            expected = row.get('content_sha256') or ''
            if not expected and os.path.isfile(candidate.before):
                expected = fingerprint(candidate.before, cancel)['sha256']
            if expected:
                if info['sha256'] != expected:
                    candidate.reason = '内容指纹不一致'
                    continue
                candidate.status, candidate.reason = 'verified', '内容 SHA-256 指纹一致'
            elif row.get('filesize'):
                candidate.status, candidate.reason = 'review', '相对路径、格式和大小一致；缺少原内容指纹'
            else:
                candidate.reason = '原文件无指纹且记录没有大小，无法确认'
        except LibraryCancelled:
            raise
        except (OSError, ValueError) as error:
            candidate.reason = str(error)
    return plan


def sync_completed_tasks(context, changes):
    paths = {(item['id'], item['before']):item['after'] for item in changes}
    records = {row['id']:row for row in context.db.catalog_records([item['id'] for item in changes])}
    for task in context.downloads.queue.all():
        if task.status != TaskStatus.COMPLETED.value:
            continue
        for (record_id, old), new in paths.items():
            row = records.get(record_id)
            if row and task.file_path == old and (task.book_id, task.book_hash, task.extension.lower()) == (
                    row['book_id'], row['book_hash'], row['extension'].lower()):
                context.downloads.queue.update(task.id, file_path=new)
                break


def apply_paths(context, candidates, *, allow_review=False, cancel=None):
    selected = list(candidates)
    if not selected:
        raise ValueError('请勾选要登记的候选文件')
    busy = active_books(context.downloads.queue.all())
    current = {row['id']:row for row in context.db.catalog_records([item.id for item in selected])}
    changes = []
    for item in selected:
        check_cancel(cancel)
        row = current.get(item.id)
        if row is None or (str(row['book_id']), str(row['book_hash'])) in busy:
            raise ValueError('记录不存在或已有待处理下载，请重新预览')
        if item.status != 'verified' and not (allow_review and item.status == 'review'):
            raise ValueError('候选尚未核实；弱匹配需明确确认')
        info = fingerprint(item.after, cancel)
        if info != {'sha256':item.sha256, 'filesize':item.filesize, 'mtime_ns':item.mtime_ns}:
            raise ValueError('候选文件已变化，请重新预览')
        changes.append({'id':item.id, 'before':item.before, 'after':item.after,
                        'sha256':item.sha256, 'mtime_ns':item.mtime_ns})
    check_cancel(cancel)
    with context.downloads.queue._cond:
        busy = active_books(context.downloads.queue.all())
        if any((str(row['book_id']),str(row['book_hash'])) in busy for row in current.values()):
            raise ValueError('预览后出现了待处理下载，请重新预览')
        result = context.db.catalog_relink(changes)
        sync_completed_tasks(context, result['changes'])
    context.invalidate_library_stats()
    return result


def index_fingerprints(context, records, *, cancel=None):
    updates, failures = [], []
    for row in records:
        check_cancel(cancel)
        try:
            info = fingerprint(row['file_path'], cancel)
            if row.get('filesize') and int(row['filesize']) != info['filesize']:
                raise ValueError('当前文件大小与原记录不一致，未建立指纹')
            if row.get('content_sha256') and row['content_sha256'] != info['sha256']:
                raise ValueError('当前内容与已有指纹不一致，保留原指纹')
            updates.append(dict(info, id=row['id'], path=row['file_path']))
        except LibraryCancelled:
            raise
        except (OSError, ValueError) as error:
            failures.append({'path':row['file_path'], 'reason':str(error)})
    check_cancel(cancel)
    return {'indexed':context.db.catalog_fingerprints(updates), 'failures':failures}


def undo_operation(context, operation_id):
    # 路径撤销也不能影响待处理下载；其他操作不改变下载目标。
    with context.db._lock:
        row = context.db._conn.execute('SELECT kind,changes FROM library_operations WHERE id=?', (operation_id,)).fetchone()
    with context.downloads.queue._cond:
        if row is not None and row['kind'] == 'paths':
            import json
            records = context.db.catalog_records([item['id'] for item in json.loads(row['changes'])])
            busy = active_books(context.downloads.queue.all())
            if any((str(item['book_id']), str(item['book_hash'])) in busy for item in records):
                raise ValueError('存在对应的待处理下载，请先处理任务再撤销路径登记')
        result = context.db.catalog_undo(operation_id)
        sync_completed_tasks(context, result['paths'])
    context.invalidate_library_stats()
    return result
