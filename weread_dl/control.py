# -*- coding: utf-8 -*-
"""任务控制：停止 / 暂停 / 跳过当前书。

控制信号绑定在线程上（thread-local），下载线程与豆瓣匹配、分类抓取、书架读取等
辅助线程互不干扰。网络层与下载流程在安全检查点调用 check_cancel()。

新代码请用 JobControl：
    control = JobControl(cancel_event, pause_event, skip_event)
    with control.bound():
        ...            # 本线程内的 check_cancel() 读取这组事件
未绑定任何控制的线程（例如命令行）中 check_cancel() 什么也不做。
"""

from __future__ import annotations

import contextlib
import threading
import time
from typing import Iterator, Optional

_THREAD_CONTROL = threading.local()
_FIELDS = ("active", "cancel_event", "pause_event", "skip_event")


class SkipCurrentBook(BaseException):
    """GUI 请求仅跳过当前书籍；必须绕过正文内部的 except Exception。"""


class AnyEvent:
    """只读的“任一事件已触发”组合，用于给并发章节线程追加内部中止信号。"""

    def __init__(self, *events) -> None:
        self._events = [e for e in events if e is not None]

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)


class JobControl:
    """一组停止/暂停/跳过事件。任一项可为 None。"""

    def __init__(self, cancel_event=None, pause_event=None, skip_event=None) -> None:
        self.cancel_event = cancel_event
        self.pause_event = pause_event
        self.skip_event = skip_event

    @contextlib.contextmanager
    def bound(self) -> Iterator["JobControl"]:
        """在当前线程绑定本控制；退出时恢复此前的绑定（可嵌套）。"""
        saved = {k: getattr(_THREAD_CONTROL, k) for k in _FIELDS if hasattr(_THREAD_CONTROL, k)}
        _set_gui_thread_control(self.cancel_event, self.pause_event, self.skip_event)
        try:
            yield self
        finally:
            _clear_gui_thread_control()
            for k, v in saved.items():
                setattr(_THREAD_CONTROL, k, v)

    @staticmethod
    def current() -> "JobControl":
        """当前线程绑定的控制（未绑定时返回空控制）。"""
        return JobControl(_gui_control_event("cancel_event"),
                          _gui_control_event("pause_event"),
                          _gui_control_event("skip_event"))


def _set_gui_thread_control(cancel_event=None, pause_event=None, skip_event=None) -> None:
    _THREAD_CONTROL.active = True
    _THREAD_CONTROL.cancel_event = cancel_event
    _THREAD_CONTROL.pause_event = pause_event
    _THREAD_CONTROL.skip_event = skip_event


def _clear_gui_thread_control() -> None:
    for name in _FIELDS:
        try:
            delattr(_THREAD_CONTROL, name)
        except AttributeError:
            pass


def _gui_control_event(name: str):
    if getattr(_THREAD_CONTROL, "active", False):
        return getattr(_THREAD_CONTROL, name, None)
    return None


def check_cancel() -> None:
    """安全检查点：停止 → KeyboardInterrupt；跳过 → SkipCurrentBook；暂停 → 阻塞等待。"""
    cancel_event = _gui_control_event("cancel_event")
    pause_event = _gui_control_event("pause_event")
    skip_event = _gui_control_event("skip_event")
    if cancel_event is not None and cancel_event.is_set():
        raise KeyboardInterrupt("用户已停止任务")
    if skip_event is not None and skip_event.is_set():
        _try_clear(skip_event)
        raise SkipCurrentBook("用户跳过当前书籍")
    if pause_event is None or not pause_event.is_set():
        return
    _PAUSE_ACK.set()
    try:
        while pause_event.is_set():
            if cancel_event is not None and cancel_event.is_set():
                raise KeyboardInterrupt("用户已停止任务")
            if skip_event is not None and skip_event.is_set():
                _try_clear(skip_event)
                raise SkipCurrentBook("用户跳过当前书籍")
            time.sleep(0.12)
    finally:
        _PAUSE_ACK.clear()


# v4.21：后台线程真正停在暂停检查点时置位，界面据此显示“已暂停”
_PAUSE_ACK = threading.Event()


def pause_acknowledged() -> bool:
    return _PAUSE_ACK.is_set()


def interruptible_sleep(seconds: float) -> None:
    """可被停止/跳过打断的 sleep。"""
    deadline = time.monotonic() + max(0.0, float(seconds or 0))
    while True:
        check_cancel()
        left = deadline - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(0.2, left))


def _try_clear(event: Optional[object]) -> None:
    try:
        event.clear()  # type: ignore[union-attr]
    except Exception:
        pass


# 兼容旧名称（各模块仍有引用）
_check_gui_cancel = check_cancel
