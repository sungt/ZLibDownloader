# -*- coding: utf-8 -*-
"""下载进度事件（替代旧版 GUI 对日志文字的正则解析）。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import List

# 章节状态
CH_START = "start"      # 开始处理
CH_DONE = "done"        # 新下载完成
CH_CACHED = "cached"    # 断点命中，跳过
CH_FAILED = "failed"    # 重试后仍失败


@dataclass
class BookMeta:
    book_id: str
    title: str
    author: str = ""
    chapter_count: int = 0
    word_count: int = 0


@dataclass
class ChapterEvent:
    index: int          # 全书序号（1 起）
    total: int          # 全书章数
    title: str
    status: str         # CH_*
    detail: str = ""


@dataclass
class EpubBuilt:
    path: str
    problems: List[str] = field(default_factory=list)
    book_id: str = ""


class DownloadReporter:
    """下载过程回调。默认什么也不做；GUI/测试按需覆盖。

    回调可能来自并发章节线程，实现须线程安全（GUI 实现只往队列里放消息）。
    """

    def book_meta(self, meta: BookMeta) -> None:
        pass

    def chapter(self, event: ChapterEvent) -> None:
        pass

    def epub_built(self, event: EpubBuilt) -> None:
        pass


class RecordingReporter(DownloadReporter):
    """把所有事件按顺序记下来（测试与调试用）。"""

    def __init__(self) -> None:
        self.events: list = []

    def book_meta(self, meta: BookMeta) -> None:
        self.events.append(meta)

    def chapter(self, event: ChapterEvent) -> None:
        self.events.append(event)

    def epub_built(self, event: EpubBuilt) -> None:
        self.events.append(event)
