# -*- coding: utf-8 -*-
"""日志：内核统一写 logging（logger 名 "weread"），不再 print。

命令行：setup_console_logging() 把日志原样打印到 stdout；
GUI：QueueLogHandler 把每条日志作为 ("log", text) 放进界面事件队列。
进度不再从日志文字里解析，而是走 events.DownloadReporter。
"""

from __future__ import annotations

import logging
import sys

log = logging.getLogger("weread")
log.addHandler(logging.NullHandler())
log.setLevel(logging.INFO)
log.propagate = False


class _PlainFormatter(logging.Formatter):
    def __init__(self) -> None:
        super().__init__("%(message)s")


def setup_console_logging(stream=None) -> logging.Handler:
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(_PlainFormatter())
    handler.setLevel(logging.INFO)
    log.addHandler(handler)
    return handler


class QueueLogHandler(logging.Handler):
    """把日志行投递到 GUI 事件队列（线程安全，GUI 主线程消费）。"""

    def __init__(self, event_queue) -> None:
        super().__init__(logging.INFO)
        self.event_queue = event_queue
        self.setFormatter(_PlainFormatter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.event_queue.put(("log", self.format(record) + "\n"))
        except Exception:
            self.handleError(record)
