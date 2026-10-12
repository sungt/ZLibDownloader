# -*- coding: utf-8 -*-
"""测试用的假托盘：记录调用、可注入事件，不触碰任何 Windows 接口。"""
from __future__ import annotations

import queue
from typing import List, Tuple


class FakeTray:
    """与 zlib_dl.gui.tray.TrayIcon 相同的对外接口。"""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.available = True
        self.started = False
        self.stopped = False
        self.events: "queue.Queue[str]" = queue.Queue()
        self.notifications: List[Tuple[str, str]] = []
        self.tooltips: List[str] = []

    def start(self) -> bool:
        self.started = True
        return True

    def notify(self, title, text, **kwargs) -> None:
        self.notifications.append((str(title), str(text)))

    def set_tooltip(self, text) -> None:
        self.tooltips.append(str(text))

    def poll(self) -> List[str]:
        items: List[str] = []
        while True:
            try:
                items.append(self.events.get_nowait())
            except queue.Empty:
                return items

    def stop(self) -> None:
        self.stopped = True

    def push(self, *events: str) -> None:
        for event in events:
            self.events.put(event)
