# -*- coding: utf-8 -*-
"""各列表的默认列宽、列布局与排序状态的保存（从 app.py 拆出）。"""

from __future__ import annotations

from ..logs import log


class TableLayoutMixin:
    # —— 列布局：重要列优先，列显示和手动列宽按页面保存 ——

    def _configure_table_layouts(self):
        profiles = {
            "search": (self.search_table, ["checked", "title", "author", "douban_rating", "year", "extension", "size", "status"]),
            "newbooks": (self.newbooks_table, ["title", "author", "douban_rating", "year", "language", "extension", "size", "first_seen", "status"]),
            # 队列默认列精简：进度条与百分比在最左列，速度在底部“当前下载”条里；豆瓣评分对排队中的书意义不大
            "queue": (self.queue_table, ["status", "title", "year", "extension", "size", "completed_at", "error"]),
            "history": (self.history_table, ["time", "title", "author", "douban_rating", "year", "extension", "size", "account"]),
            "home_recent": (self.home_recent_table, ["time", "title", "douban_rating", "year", "extension", "account"]),
            "home_new": (self.home_new_table, ["title", "author", "douban_rating", "year", "language", "extension", "status"]),
            'library': (self.library_table, ['checked', 'status', 'title', 'douban_rating', 'year', 'extension', 'quality', 'read', 'tags']),
        }
        # 队列列较多：格式列不需要搜索页“EPUB +2”的宽度，其它列也略收，最小窗口下给书名留足空间
        column_widths = {"queue": {"checked": 44, "status": 72, "year": 52, "extension": 56, "size": 76,
                                   "progress": 56, "speed": 84, "completed_at": 92, "error": 96,
                                   "douban_rating": 72},
                         # 收录页多了“首次发现”列：语言、状态列略收，最小窗口下书名仍有空间
                         "newbooks": {"checked": 44, "first_seen": 76, "language": 62, "status": 76,
                                      "extension": 50, "author": 92, "size": 62, "year": 44,
                                      "douban_rating": 66},
                         "history": {"checked": 46, "time": 116, "author": 100, "year": 44,
                                     "extension": 50, "size": 64, "account": 84, "douban_rating": 72},
                         "library": {"checked": 44, "status": 80, "year": 46, "extension": 56,
                                     "read": 50, "tags": 80, "douban_rating": 66, "quality": 108},
                         "home_recent": {"author": 108},
                         "home_new": {"author": 108, "status": 76},
                         # 账户表列多、内容短：默认可见列合计要能装进最小窗口的 786px
                         "accounts": {"no": 48, "name": 160, "status": 116, "today": 84,
                                      "remaining": 84, "domain": 132, "last_used": 118,
                                      "email": 190, "last_error": 240}}
        # 布局修订号：默认列或列宽有较大调整时加一，旧版保存的布局（列被截断、出现横向滚动条）作废一次
        layout_revisions = {"queue": 2}
        for key, (table, columns) in profiles.items():
            saved = self.ctx.settings.table_layouts.get(key)
            table.layout_rev = layout_revisions.get(key, 1)
            if isinstance(saved, dict) and int(saved.get("rev", 1) or 1) < table.layout_rev:
                saved = None
            table.configure_layout(columns, saved=saved,
                                   column_widths=column_widths.get(key),
                                   on_change=lambda layout, name=key: self._save_table_layout(name, layout))
        # 「图片找书 → 识别出的书名清单」表格与下方匹配表共用同一套列宽 / 列序逻辑，
        # 布局保存在独立的 vision_books 键里（VisionBookTable.configure_layout 自己读取）。
        books = getattr(self, "vision_book_table", None)
        if books is not None:
            books.configure_layout()

    def table_sort_state(self, key):
        """读取某页上次保存的排序：返回 (列名, 是否降序)；没保存过或数据异常时给 ('', False)。"""
        sorts = self.ctx.settings.table_sorts
        saved = sorts.get(key) if isinstance(sorts, dict) else None
        if not isinstance(saved, dict):
            return "", False
        return str(saved.get("key") or ""), bool(saved.get("desc"))

    def _save_table_sort(self, key, column, descending):
        self.ctx.settings.table_sorts[key] = {"key": str(column), "desc": bool(descending)}
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存排序状态失败：%s", exc)

    def _save_table_layout(self, key, layout):
        self.ctx.settings.table_layouts[key] = layout
        try:
            self.ctx.config_manager.save(self.ctx.settings)
        except OSError as exc:
            log.warning("保存列布局失败：%s", exc)
