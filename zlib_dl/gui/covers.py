# -*- coding: utf-8 -*-
"""列表封面：后台线程下载、主线程生成缩略图；行已消失或请求已过期时丢弃结果。

从主窗口拆出的独立组件。主窗口保留 load_covers / _apply_covers 与 _cover_* 属性作为转发，
其它模块无需改动。
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Tuple

try:
    from PIL import Image, ImageTk
    HAVE_PIL = True
except Exception:  # 没有 Pillow 也不影响主要功能，只是不显示封面
    HAVE_PIL = False

# 显示封面的列表（属性名）；队列行首用于进度条，不显示封面
_LIST_TABLES = ("search_table", "newbooks_table", "home_new_table", "library_table")
_APPLY_TABLES = ("search_table", "newbooks_table", "home_new_table", "queue_table", "library_table")


class CoverLoader:
    def __init__(self, app, *, workers: int = 3) -> None:
        self.app = app
        self.refs: Dict[str, Any] = {}       # iid → PhotoImage（必须持有引用，否则 Tk 会回收图片）
        self.paths: Dict[str, str] = {}      # iid → 本地缓存文件（悬浮大图用）
        self.expected: Dict[str, str] = {}   # iid → 当前期望的封面 URL
        self.futures: Dict[str, Any] = {}
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix='zlib-cover')

    def _tables(self, names):
        return [table for table in (getattr(self.app, name, None) for name in names) if table is not None]

    def load(self, pairs: List[Tuple[str, str]], *, search_request_id=None) -> None:
        app = self.app
        from ..cache import CoverCache
        # 网站的“无封面”占位地址不发请求：这些书直接保留生成的书名封面
        pairs = [(url, iid) for url, iid in pairs if url and iid and CoverCache.usable_url(url)]
        if not HAVE_PIL:
            return
        tables = self._tables(_LIST_TABLES)
        live = {iid for table in tables for iid in table.tree.get_children()}
        # 行已不在任何列表中：释放图片、取消未完成的下载
        for iid in set(self.refs) | set(self.paths) | set(self.expected):
            if iid not in live:
                self.refs.pop(iid, None)
                self.paths.pop(iid, None)
                self.expected.pop(iid, None)
        for iid, future in list(self.futures.items()):
            if iid not in live:
                future.cancel()
                self.futures.pop(iid, None)
        if not pairs:
            return
        visible = {iid for table in tables for iid in table.tree.get_children() if table.tree.bbox(iid)}
        pairs.sort(key=lambda pair: pair[1] not in visible)   # 可见行优先
        for url, iid in pairs:
            if iid not in live:
                continue
            self.expected[iid] = url

            def done(path, row=iid, expected=url, generation=search_request_id):
                self.futures.pop(row, None)
                if app._closing or self.expected.get(row) != expected:
                    return
                if generation is not None and generation != app._search_request_id:
                    return
                if path:
                    self.apply([(row, path)])
            future = self.executor.submit(app.ctx.covers.get, url)
            self.futures[iid] = future

            def complete(f, callback=done):
                if app._closing or f.cancelled():
                    return
                try:
                    path = f.result()
                except Exception:
                    return
                app.queue.put(('job_done', {'callback': callback, 'result': path}))
            future.add_done_callback(complete)

    def apply(self, loaded) -> None:
        if not HAVE_PIL:
            return
        app = self.app
        tables = self._tables(_APPLY_TABLES)
        for iid, path in loaded or []:
            if not any(table.exists(iid) for table in tables):
                continue
            try:
                with Image.open(path) as source:
                    image = source.copy()
                rowheight = int(app.style.lookup("Treeview", "rowheight") or 32)
                image.thumbnail((44, max(16, rowheight - 4)))
                photo = ImageTk.PhotoImage(image, master=app.root)
                self.refs[iid] = photo
                self.paths[iid] = path
                for table in tables:
                    if table.exists(iid):
                        table.tree.item(iid, image=photo)
            except Exception:
                continue

    def shutdown(self) -> None:
        self.executor.shutdown(wait=False, cancel_futures=True)
