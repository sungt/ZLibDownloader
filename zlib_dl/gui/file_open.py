# -*- coding: utf-8 -*-
"""打开文件 / 目录 / 网页，以及文件被移走后的查找（从 app.py 拆出）。"""

from __future__ import annotations

import os
import subprocess
from tkinter import messagebox
from .. import config
from ..logs import log
from ..models import Book


class FileOpenMixin:
    # —— 打开文件/目录/链接 ——

    def open_path(self, path: str) -> None:
        path = self._normalize_path(path)
        if not path:
            messagebox.showwarning("打开失败", "没有文件路径", parent=self.root)
            return
        if not os.path.exists(path):
            self.missing_file(path)
            return
        try:
            from ..osutil import open_with_default
            open_with_default(path)
        except OSError as open_error:
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
                messagebox.showinfo("打开文件", "无法用默认程序打开文件：%s\n已在文件夹中定位，请选择阅读器打开。" % open_error,
                                    parent=self.root)
            except Exception as exc:
                messagebox.showerror("打开失败", str(exc), parent=self.root)

    @staticmethod
    def _normalize_path(path: str) -> str:
        path = str(path or "").strip().strip('"')
        return os.path.abspath(os.path.expanduser(os.path.expandvars(path))) if path else ""

    def open_with_dialog(self, path: str) -> None:
        """弹出“打开方式”对话框选择程序打开文件；本机没有该功能时退回默认程序。"""
        path = self._normalize_path(path)
        if not path:
            messagebox.showwarning("打开方式", "没有文件路径", parent=self.root)
            return
        if not os.path.isfile(path):
            self.missing_file(path)
            return
        try:
            from ..osutil import open_with_choice
            open_with_choice(path)
        except OSError as exc:
            messagebox.showerror("打开方式", str(exc), parent=self.root)

    def open_directory(self, path: str) -> None:
        try:
            path = (self._normalize_path(path) or self._normalize_path(self.ctx.settings.download_dir)
                    or self._normalize_path(config.default_download_dir()))
            if not path:
                raise ValueError("没有可用的下载目录，请在设置中选择目录")
            os.makedirs(path, exist_ok=True)
            from ..osutil import open_with_default
            open_with_default(path)
        except Exception as exc:
            log.warning("打开目录失败：%s", exc)
            messagebox.showerror("打开目录失败", str(exc), parent=self.root)

    def missing_file(self, path: str) -> None:
        """文件被移走或删除：不弹错误框，提示一行并提供“在下载目录里查找”。"""
        name = os.path.basename(path) or path
        log.warning("文件已被移动或删除：%s", path)
        self.toast("文件已被移动或删除：%s" % name, "warning", action=("在下载目录里查找", lambda: self.find_moved_file(path)))

    def find_moved_file(self, path: str) -> None:
        """在下载目录（最多 4 层子目录）里找同名文件；找到就在资源管理器里选中它。"""
        name = os.path.basename(path)
        root_dir = self._normalize_path(self.ctx.settings.download_dir) or self._normalize_path(config.default_download_dir())

        def work():
            from ..osutil import find_file_named
            return find_file_named(root_dir, name, max_depth=4)

        def done(found):
            if not found:
                self.toast("下载目录里没有找到“%s”；可在书库用“修复路径”重新定位" % name, "warning")
                return
            self.reveal_file(found)
            self.toast("找到同名文件：%s（书库“修复路径”可更新记录）" % found, "success")
        self.run_async(work, on_done=done, name="查找移动的文件", silent_error=True)

    def reveal_file(self, path: str) -> None:
        from ..shell import reveal_file
        if path and not os.path.exists(self._normalize_path(path)):
            self.missing_file(self._normalize_path(path))
            return
        # PIDL 解析和资源管理器调用在后台执行，避免慢目录使界面停止响应。
        self.run_async(lambda: reveal_file(path), name='打开所在目录并选中文件')

    def open_url(self, url: str) -> None:
        url = (url or "").strip()
        if not url:
            messagebox.showwarning("打开链接", "没有可用的网页链接", parent=self.root)
            return
        try:
            import webbrowser

            if not webbrowser.open(url):
                raise OSError("系统未能启动默认浏览器，请检查浏览器设置")
        except Exception as exc:
            messagebox.showerror("打开链接失败", str(exc), parent=self.root)

    def book_url(self, book: Book) -> str:
        """书目详情页链接（右键“复制书目链接”与“打开书目链接”共用）。"""
        if str(book.id).startswith('local:'):
            return ''
        url = book.href
        if not url and book.id:
            url = "%s/book/%s" % (self.ctx.current_domain().rstrip("/"), book.id)
            if book.hash:
                url += "/" + book.hash
        return url or ""

    def open_book_page(self, book: Book) -> None:
        url = self.book_url(book)
        if not url:
            messagebox.showinfo("打开书目链接", "这本书没有书目链接，无法打开。", parent=self.root)
            return
        self.open_url(url)
