# -*- coding: utf-8 -*-
"""全局快捷键与 Ctrl+V 识别剪贴板（从 app.py 拆出）。"""

from __future__ import annotations

import tkinter as tk
from .pages import PAGES


class ShortcutsMixin:
    def smart_paste(self, event=None):
        """主窗口 Ctrl+V：按剪贴板内容走对应的批量功能；图片则打开图片找书。"""
        try:
            focus = self.root.focus_get()
        except (tk.TclError, KeyError):
            focus = None
        if focus is not None and focus.winfo_class() in self._TEXT_INPUT_CLASSES:
            return None
        if focus is not None and focus.winfo_toplevel() is not self.root:
            return None   # 弹窗里不接管
        from ..vision import clipboard_image
        image = clipboard_image()
        if image is not None:
            self.show_page('vision')
            # 统一走图片页的添加流程：有旧结果时询问保留/清空，保留时可直接识别新增图片。
            self.vision_paste_image(image=image, auto_recognize=True)
            return 'break'
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            text = ""
        from ..paste_detect import classify
        from ..booklist_extract import _TITLE_HINT
        kind, count = classify(text)
        # 大段荐书文章 / 阅读记录不是「每行一本」的规范清单：交给书单找书，
        # 由 AI 从书名号、编号、上下文证据里抽取，不用正则把正文说明当书名。
        lines = [line for line in text.splitlines() if line.strip()]
        if kind != "links" and kind != "isbn" and (
                len(text) >= 800 or (len(lines) >= 8 and sum(
                    bool(_TITLE_HINT.search(line)) for line in lines) >= 3)):
            self.show_page('booklist')
            self._booklist_set_text(text, label='粘贴书单 / 阅读记录', replace=True)
            self.toast('已打开书单找书，请点「AI 提取书名」核对书目', 'info')
            return 'break'
        if kind == "links":
            self.toast("已识别 %d 条书目链接，可预览后入队" % count, "info")
            self.import_book_links(initial_text=text)
        elif kind == "isbn":
            self.toast("已识别 %d 个 ISBN，点“开始查找”逐条检索" % count, "info")
            self.import_isbn_list(initial_text=text)
        elif kind == "titles":
            self.toast("已识别 %d 行书名清单，点“开始匹配”逐条检索" % count, "info")
            self.import_title_list(initial_text=text)
        elif kind == "query":
            self.show_page("search")
            self.search_var.set(text.strip())
            self.do_search(1)
        else:
            self.toast("剪贴板里没有可识别的书目链接、ISBN 或书名", "warning")
        return "break"

    def _install_shortcuts(self):
        def search(event=None):
            self.show_page('search')
            if self.current_page == 'search':
                self.search_entry.focus_set()
            return 'break'
        def download(event=None):
            if self.current_page == 'search':
                self.download_selected_books()
            elif self.current_page == 'newbooks':
                self._newbooks_add(True)
            return 'break'
        self.root.bind('<Control-f>', search)
        self.root.bind('<Control-Return>', download)
        self.root.bind('<Control-q>', lambda e: self.quit_explicitly())
        self.root.bind('<F5>', lambda e: self.refresh_current_page())
        # Ctrl+K 命令面板：键盘直达页面、动作与已下载的书（评审 §4.9）
        self.root.bind('<Control-k>', self.show_command_palette)
        # Ctrl+V（焦点不在输入框时）：识别剪贴板里的书目链接 / ISBN / 书名清单，打开对应的批量功能
        self.root.bind('<Control-v>', self.smart_paste)
        self.root.bind('<Control-V>', self.smart_paste)
        # F1 / ? 快捷键帮助浮层（输入框里按 ? 不打断打字）
        self.root.bind('<F1>', self.show_shortcuts)
        self.root.bind('<question>', self.show_shortcuts)
        # Ctrl+1…9 / Alt+1…9 切换页面；Ctrl+, / Alt+, 打开设置
        for index, page in enumerate(PAGES[:9], 1):
            for template in ('<Control-Key-%d>', '<Alt-Key-%d>'):
                self.root.bind(template % index, lambda event, key=page.key: self._switch_page(key))
        for sequence in ('<Control-comma>', '<Alt-comma>'):
            self.root.bind(sequence, lambda event: self._switch_page('settings'))
        # Alt 助记符：常用页面不必记数字（设置用 Alt+, ，避免和 EPUB 的 Alt+E 冲突）
        for letter, page_key in (('s', 'search'), ('q', 'queue'), ('h', 'history'),
                                 ('l', 'library'), ('n', 'notices'), ('a', 'accounts')):
            self.root.bind('<Alt-Key-%s>' % letter, lambda event, key=page_key: self._switch_page(key))
        # 搜索页“全选 PDF / 全选 EPUB”两个按钮补 Alt 助记符（按钮上也画下划线）
        self.root.bind('<Alt-Key-p>', lambda event: self._search_format_shortcut('pdf'))
        self.root.bind('<Alt-Key-e>', lambda event: self._search_format_shortcut('epub'))

    def _switch_page(self, key):
        """Ctrl/Alt+数字与 Alt 助记符：切换页面；到搜索页顺手聚焦输入框。"""
        self.show_page(key)
        if key == 'search' and self.current_page == 'search':
            try:
                self.search_entry.focus_set()
            except (AttributeError, tk.TclError):
                pass
        return 'break'

    def _search_format_shortcut(self, extension):
        if self.current_page == 'search':
            self.select_search_format(extension)
        return 'break'

    def _typing_focus(self) -> bool:
        try:
            widget = self.root.focus_get()
        except (KeyError, tk.TclError):
            return False
        return widget is not None and widget.winfo_class() in self.TYPING_WIDGET_CLASSES

    def show_shortcuts(self, event=None):
        """F1 / ?：快捷键帮助浮层；在输入框里按 ? 时正常输入、不弹窗。"""
        if getattr(event, 'keysym', '') == 'question' and self._typing_focus():
            return None
        from .shortcuts import show_shortcuts_dialog
        show_shortcuts_dialog(self)
        return 'break'
