"""数据库暂不可写时，在成品所在目录保留最小恢复记录。"""
import json
import os
import re
from pathlib import Path

from .models import DownloadTask, TaskStatus
from .storage import atomic_write_json
from .secrets import redact


def journal_path(task):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", task.id):
        raise ValueError("任务编号无效")
    return Path(task.file_path).parent / ".zlib-parts" / (task.id + ".record.json")


def save(task):
    path = journal_path(task)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = task.to_dict()
    data.pop("download_url", None)
    data["status"] = TaskStatus.RECORD_PENDING.value
    data["error"] = redact(data.get("error", ""))
    atomic_write_json(str(path), {"version": 1, "task": data})


def remove(task):
    try:
        journal_path(task).unlink(missing_ok=True)
    except OSError:
        pass


def load(directory):
    directory = Path(directory).resolve()
    records = []
    for path in (directory / ".zlib-parts").glob("*.record.json"):
        try:
            if path.stat().st_size > 131072:
                continue
            raw = json.loads(path.read_text(encoding="utf-8"))
            if raw.get("version") != 1:
                continue
            task = DownloadTask.from_dict(raw["task"])
            if journal_path(task).name != path.name or Path(task.file_path).resolve().parent != directory:
                continue
            if task.status != TaskStatus.RECORD_PENDING.value:
                continue
            if not os.path.isfile(task.file_path) or os.path.getsize(task.file_path) != task.downloaded:
                continue
            records.append(task)
        except (OSError, ValueError, TypeError, KeyError):
            continue
    return records
