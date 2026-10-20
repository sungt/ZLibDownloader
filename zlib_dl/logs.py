# -*- coding: utf-8 -*-
"""日志：logger 名 "zlib"。

- 文件日志：logs/zlibrary.log，每天零点轮转为 zlibrary.log.YYYY-MM-DD，保留 14 天（见 setup_file_logging）；
- 控制台：纯文本；
- GUI：QueueLogHandler 投递 ("log", 文本) 事件（线程安全，主线程消费）。
内核（除 gui/ 外）只写日志、不 print。
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
from functools import wraps
from logging.handlers import TimedRotatingFileHandler
from .secrets import redact

log = logging.getLogger("zlib")
log.addHandler(logging.NullHandler())
log.setLevel(logging.DEBUG)
log.propagate = False

_FORMAT = "[%(asctime)s] %(levelname)s %(message)s"
_DATEFMT = "%H:%M:%S"
_task_context = threading.local()


def with_task_logging(method):
    @wraps(method)
    def call(self, task, *args, **kwargs):
        previous = getattr(_task_context, 'id', '')
        _task_context.id = task.id
        try:
            return method(self, task, *args, **kwargs)
        finally:
            _task_context.id = previous
    return call


class _PlainFormatter(logging.Formatter):
    def __init__(self, with_level: bool = True) -> None:
        super().__init__(_FORMAT if with_level else "%(message)s", datefmt=_DATEFMT)

    def format(self, record):
        record.task_id = getattr(_task_context, 'id', '')
        text = super().format(record)
        if record.task_id:
            text = '[任务 %s] ' % record.task_id + text
        return redact(text)


LOG_KEEP_DAYS = 14


class DailyFileHandler(TimedRotatingFileHandler):
    """按天轮转；轮转失败（Windows 上日志文件被其它程序打开）时继续写当前文件，不刷错误到控制台。"""

    def __init__(self, path: str) -> None:
        super().__init__(path, when="midnight", backupCount=LOG_KEEP_DAYS, encoding="utf-8", delay=False)

    def doRollover(self):
        try:
            super().doRollover()
        except OSError:
            # 改名失败：保持写入原文件，明天再试
            if self.stream is None:
                self.stream = self._open()
            self.rolloverAt = self.computeRollover(int(time.time()))


def cleanup_old_logs(path: str, *, keep_days: int = LOG_KEEP_DAYS, now: float | None = None) -> int:
    """删掉旧版按大小轮转留下的 zlibrary.log.1…5 中超过保留期的文件；返回删除个数。"""
    import time as _time
    folder, base = os.path.split(os.path.abspath(path))
    limit = (now if now is not None else _time.time()) - keep_days * 86400
    removed = 0
    try:
        names = os.listdir(folder)
    except OSError:
        return 0
    for name in names:
        suffix = name[len(base) + 1:] if name.startswith(base + ".") else ""
        if not suffix.isdigit():
            continue
        full = os.path.join(folder, name)
        try:
            if os.path.getmtime(full) < limit:
                os.remove(full)
                removed += 1
        except OSError:
            continue
    return removed


_file_handler: DailyFileHandler | None = None


def setup_file_logging(path: str, level: int = logging.DEBUG) -> DailyFileHandler:
    """配置文件日志（幂等：重复调用只更新路径）。"""
    global _file_handler
    if _file_handler is not None:
        try:
            log.removeHandler(_file_handler)
            _file_handler.close()
        except Exception:
            pass
        _file_handler = None
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    cleanup_old_logs(path)
    handler = DailyFileHandler(path)
    handler.setFormatter(_PlainFormatter())
    handler.setLevel(level)
    log.addHandler(handler)
    _file_handler = handler
    return handler


def setup_console_logging(stream=None, level: int = logging.INFO) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(_PlainFormatter())
    handler.setLevel(level)
    log.addHandler(handler)
    return handler


class QueueLogHandler(logging.Handler):
    """把日志投递到 GUI 事件队列（与 weread_dl.logs.QueueLogHandler 相同模式）。"""

    def __init__(self, event_queue, level: int = logging.DEBUG) -> None:
        super().__init__(level)
        self.event_queue = event_queue
        self.setFormatter(_PlainFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            text = self.format(record) + '\n'
            self.event_queue.put(("log", {"level": record.levelname, "text": text, 'task_id': record.task_id}))
        except Exception:
            self.handleError(record)
