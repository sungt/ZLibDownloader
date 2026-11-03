# -*- coding: utf-8 -*-
"""Tk 对象只在主线程释放：防止后台线程回收 Tk 变量 / 图片 / 字体时从错误的线程调用 Tcl。

背景：Windows 上偶发 “access violation” 崩溃，崩溃点在 Tk 主循环内部，没有 Python 调用栈
（crash.log，2026-10 至 11 月多次）。Tkinter 里有几类对象在 Python 回收时会调用 Tcl：

- tkinter.Variable（StringVar 等）：unset 变量，并 deletecommand 掉 trace 回调；
- tkinter.Image / PhotoImage、PIL.ImageTk.PhotoImage：image delete；
- tkinter.font.Font：font delete。

这些对象的最后一个引用如果在后台线程里消失（例如 run_async 的工作函数闭包在后台线程结束时释放，
或 Python 的循环垃圾回收恰好在后台线程运行），析构就会在那个线程里调用 Tcl。Tcl 解释器只能由创建它的
线程使用，从别的线程删除命令、删除图片可能破坏 Tk 的内部状态，过一会儿在主循环里崩溃——与日志现象一致。

做法：给这几个类的 __del__ 加一层判断。在主线程照常执行；在其它线程只把对象放进待释放队列，
由主线程定时（事件泵每 100 毫秒）调用 drain() 真正释放。Python 对同一个对象只调用一次 __del__，
放进队列等于暂时“复活”，主线程执行原析构后放手，不会重复释放。
"""
from __future__ import annotations

import threading
from collections import deque
from typing import Any, Callable, Deque, List, Tuple

_pending: Deque[Tuple[Callable[[Any], None], Any]] = deque()
_originals: List[Tuple[type, Callable[[Any], None]]] = []
_installed = False
_deferred_total = 0


def _wrap(original: Callable[[Any], None]) -> Callable[[Any], None]:
    def __del__(self) -> None:  # noqa: N807 - 替换析构函数
        global _deferred_total
        if threading.current_thread() is threading.main_thread():
            original(self)
            return
        _deferred_total += 1
        _pending.append((original, self))   # deque.append 线程安全
    __del__._zlib_threadsafe = True  # type: ignore[attr-defined]
    __del__.__wrapped__ = original   # type: ignore[attr-defined]
    return __del__


def _targets() -> List[type]:
    import tkinter
    import tkinter.font
    classes: List[type] = [tkinter.Variable, tkinter.Image, tkinter.font.Font]
    try:
        from PIL import ImageTk
        classes.append(ImageTk.PhotoImage)
    except Exception:  # noqa: BLE001 - 没有 Pillow 时只保护 Tk 自带的类
        pass
    return classes


def install() -> bool:
    """给 Tk 相关类装上“只在主线程释放”的析构；重复调用无副作用。返回本次是否新装。"""
    global _installed
    if _installed:
        return False
    for cls in _targets():
        original = cls.__dict__.get("__del__")
        if original is None or getattr(original, "_zlib_threadsafe", False):
            continue
        _originals.append((cls, original))
        cls.__del__ = _wrap(original)
    _installed = True
    return True


def uninstall() -> None:
    """恢复原析构（测试用）；先在主线程释放掉还在排队的对象。"""
    global _installed
    drain()
    for cls, original in _originals:
        cls.__del__ = original
    _originals.clear()
    _installed = False


def drain(limit: int = 500) -> int:
    """在主线程调用：释放后台线程交回来的 Tk 对象。返回本次释放的个数。"""
    if threading.current_thread() is not threading.main_thread():
        return 0
    done = 0
    while _pending and done < limit:
        original, obj = _pending.popleft()
        try:
            original(obj)
        except Exception:  # noqa: BLE001 - 根窗口已销毁等情况：与原析构一样忽略
            pass
        del obj
        done += 1
    return done


def pending() -> int:
    return len(_pending)


def deferred_total() -> int:
    """累计有多少个 Tk 对象是从后台线程交回主线程释放的（诊断用）。"""
    return _deferred_total
