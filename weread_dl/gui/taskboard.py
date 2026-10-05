# -*- coding: utf-8 -*-
"""GUI：“当前任务”面板（v4.23）——下载、豆瓣匹配、榜单解析可以同时进行，同时显示。

  · 下载任务沿用 current_book_var / batch_stats_var（jobs.py 照旧写入）；
  · 豆瓣书单匹配、微信榜单解析通过 _set_side_task(key, text, stats, done) 上报；
  · 面板最多同时显示 2 行（窗口太矮时 1 行）。任务数超过行数时，最后一行每 3 秒轮播其余任务，
    文字前标“(2/3)”；
  · 已结束的旁路任务（等待选择 / 失败 / 已停止）只在没有其它进行中的任务时显示。
  · 进度条与底部状态文字归下载任务所有：下载进行中时，旁路任务不再改写它们（进度写在自己那一行里）。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

ROTATE_SECONDS = 3.0
TICK_MS = 1000
SINGLE_ROW_MAX_HEIGHT = 560          # 主窗口高度低于此值（像素）时只显示 1 行，全部轮播

_SIDE_ORDER = ("douban", "category")


class TaskBoardMixin:

    def _build_task_board(self, parent) -> None:
        tk, ttk = self.tk, self.ttk
        parent.columnconfigure(0, weight=1)
        self.task_rows: List[Tuple[Any, Any, Any, Any]] = []
        fonts = (("Microsoft YaHei UI", 14, "bold"), ("Microsoft YaHei UI", 12, "bold"))
        for i, font in enumerate(fonts):
            text_var, stats_var = tk.StringVar(value=""), tk.StringVar(value="")
            lt = ttk.Label(parent, textvariable=text_var, font=font, anchor="w")
            ls = ttk.Label(parent, textvariable=stats_var, font=("Microsoft YaHei UI", 10, "bold"), anchor="e")
            lt.grid(row=i, column=0, sticky="ew", pady=((4, 0) if i else 0))
            ls.grid(row=i, column=1, sticky="e", padx=(12, 0), pady=((4, 0) if i else 0))
            self.task_rows.append((text_var, stats_var, lt, ls))
        self.side_tasks: Dict[str, Dict[str, Any]] = {}
        self._task_rotate_index = 0
        self._task_rotate_at = time.time()
        self._download_task_touched = time.time()

        def touched(*_a):
            self._download_task_touched = time.time()
            self._render_task_board()
        self.current_book_var.trace_add("write", touched)
        self.batch_stats_var.trace_add("write", touched)
        self._render_task_board()
        self.root.after(TICK_MS, self._task_board_tick)

    # ── 旁路任务上报（主线程调用）──
    def _set_side_task(self, key: str, text: Optional[str] = None, stats: Optional[str] = None,
                       done: Optional[bool] = None) -> None:
        task = self.side_tasks.setdefault(key, {"text": "", "stats": "", "done": False, "at": 0.0})
        if text is not None:
            task["text"] = str(text)
            task["done"] = bool(done) if done is not None else False
        elif done is not None:
            task["done"] = bool(done)
        if stats is not None:
            task["stats"] = "" if str(stats).endswith("：—") else str(stats)
        task["at"] = time.time()
        self._render_task_board()

    def _clear_side_task(self, key: str) -> None:
        if self.side_tasks.pop(key, None) is not None:
            self._render_task_board()

    def _side_progress(self, value) -> None:
        if not self._download_running():
            self.progress_var.set(value)

    def _side_status(self, text: str) -> None:
        if not self._download_running():
            self.status_var.set(text)

    # ── 显示 ──
    def _task_entries(self) -> List[Tuple[str, str]]:
        """当前要显示的任务（进行中的在前）；都没在进行时显示最近更新的那个。"""
        download = (self.current_book_var.get(), self.batch_stats_var.get())
        active: List[Tuple[str, str]] = []
        if self._download_running():
            active.append(download)
        for key in list(_SIDE_ORDER) + sorted(k for k in self.side_tasks if k not in _SIDE_ORDER):
            t = self.side_tasks.get(key)
            if t and not t["done"] and self._side_task_alive(key):
                active.append((t["text"], t["stats"]))
        if active:
            return active
        latest, latest_at = download, self._download_task_touched
        for t in self.side_tasks.values():
            if t["at"] > latest_at:
                latest, latest_at = (t["text"], t["stats"]), t["at"]
        return [latest]

    def _side_task_alive(self, key: str) -> bool:
        """后台线程已经结束却没上报终态（异常退出等）的旁路任务不再算“进行中”。"""
        try:
            return self._aux_running(key)
        except Exception:
            return True

    def _task_row_capacity(self) -> int:
        try:
            h = int(self.root.winfo_height())
        except Exception:
            h = 0
        return 1 if 1 < h < SINGLE_ROW_MAX_HEIGHT else len(self.task_rows)

    def _render_task_board(self) -> None:
        rows = getattr(self, "task_rows", None)
        if not rows:
            return
        entries = self._task_entries()
        cap = max(1, min(self._task_row_capacity(), len(rows)))
        shown: List[Tuple[str, str]] = []
        if len(entries) <= cap:
            shown = entries
            self._task_rotating = False
        else:
            fixed = entries[:cap - 1]                 # 前几行固定（下载任务优先）
            pool = entries[cap - 1:]
            i = self._task_rotate_index % len(pool)
            text, stats = pool[i]
            pos = len(fixed) + i + 1
            shown = fixed + [("(%d/%d) %s" % (pos, len(entries), text), stats)]
            self._task_rotating = True
        for idx, (text_var, stats_var, lt, ls) in enumerate(rows):
            if idx < len(shown):
                if text_var.get() != shown[idx][0]:
                    text_var.set(shown[idx][0])
                if stats_var.get() != shown[idx][1]:
                    stats_var.set(shown[idx][1])
                if idx and not lt.winfo_ismapped():
                    lt.grid()
                    ls.grid()
            elif idx:
                text_var.set("")
                stats_var.set("")
                lt.grid_remove()
                ls.grid_remove()

    def _task_board_tick(self) -> None:
        try:
            if getattr(self, "_task_rotating", False) and time.time() - self._task_rotate_at >= ROTATE_SECONDS:
                self._task_rotate_index += 1
                self._task_rotate_at = time.time()
            self._render_task_board()
        except Exception:
            pass
        try:
            self.root.after(TICK_MS, self._task_board_tick)
        except Exception:
            pass

    def _task_board_lines(self) -> List[str]:
        """测试/诊断用：当前面板上显示的各行（文字｜统计）。"""
        out = []
        for text_var, stats_var, lt, _ls in getattr(self, "task_rows", []):
            if text_var.get():
                out.append(text_var.get() + ("｜" + stats_var.get() if stats_var.get() else ""))
        return out
