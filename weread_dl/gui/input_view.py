# -*- coding: utf-8 -*-
"""GUI：书籍链接输入、Cookie 粘贴、剪贴板监听、批量输入窗口。"""

from __future__ import annotations

import os
from typing import List

from ..inputs import _extract_clipboard_reader_refs, _parse_batch_book_refs, _write_netscape_cookie_file
from ..sources.category import _normalize_category_url
from ..sources.douban import _normalize_douban_booklist_url
from ..storage import _program_dir
from .platform import fit_geometry, fit_minsize
from ..cookies import LoginCheck, check_login_online, inspect_cookie_file, is_in_program_folder, migrate_cookie_file, user_cookie_path

def _clipboard_sequence_number():
    """Windows 剪贴板变更序号（每次复制 +1）；非 Windows 或获取失败返回 None。"""
    if os.name != "nt":
        return None
    try:
        import ctypes
        value = int(ctypes.windll.user32.GetClipboardSequenceNumber())
        return value or None
    except Exception:
        return None


class InputMixin:


    def _paste_book_link_overwrite(self) -> None:
        """从剪贴板粘贴书籍链接/ID，并无条件覆盖输入框旧内容。"""
        try:
            value = self.root.clipboard_get().strip()
        except Exception:
            value = ""
        if not value:
            return
        self.book_var.set(value)
        try:
            self.book_entry.icursor("end")
            self.book_entry.selection_clear()
            self.book_entry.focus_set()
        except Exception:
            pass

    def _paste_book_link_overwrite_event(self, _event=None):
        self._paste_book_link_overwrite()
        return "break"

    def _select_all_book_link(self) -> None:
        try:
            self.book_entry.focus_set()
            self.book_entry.selection_range(0, "end")
            self.book_entry.icursor("end")
        except Exception:
            pass

    def _show_book_entry_menu(self, event) -> str:
        try:
            self.book_entry.focus_set()
            self.book_entry_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.book_entry_menu.grab_release()
            except Exception:
                pass
        return "break"

    def _browse_cookie(self) -> None:
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选择 Netscape Cookie 文件",
            filetypes=[("Cookie 文本", "*.txt"), ("所有文件", "*.*")])
        if p:
            # v4.18：选中的文件若在程序文件夹里，先移到用户目录（避免分享程序时泄露）。
            if is_in_program_folder(p):
                try:
                    p, note = migrate_cookie_file(p)
                except Exception as exc:
                    note = "迁移失败，继续使用原位置：%s" % exc
                if note:
                    from tkinter import messagebox
                    messagebox.showinfo("Cookie 已移到用户目录", note, parent=self.root)
                    self._append_log("[cookie] %s\n" % note)
            self.cookie_var.set(p)
            self._save_settings()

    def _browse_out(self) -> None:
        from tkinter import filedialog
        p = filedialog.askdirectory(title="选择 EPUB 输出目录", initialdir=self.out_var.get() or _program_dir())
        if p:
            self.out_var.set(p)
            self._save_settings()

    def _browse_epubcheck(self) -> None:
        from tkinter import filedialog
        p = filedialog.askopenfilename(
            title="选择 epubcheck.jar（或 epubcheck 可执行文件）",
            filetypes=[("EPUBCheck", "epubcheck.jar *.jar *.exe *.bat"), ("所有文件", "*.*")])
        if p:
            self.epubcheck_path_var.set(p)
            self._save_settings()

    def _on_preset_check(self, key: str) -> None:
        """勾选/取消某种输出格式（v4.21.2）。至少保留一种：全部取消时回到“多看”。"""
        from ..presets import preset_choices
        keys = [k for k, _l in preset_choices() if self.preset_check_vars[k].get()]
        if not keys:                         # 不能一种都不选：刚取消的那个重新勾上
            self.preset_check_vars[key].set(True)
            keys = [key]
        self.output_preset_var.set(",".join(keys))
        self._save_settings()

    def _sync_preset_checks(self) -> None:
        """变量 → 复选框（设置读入、外部修改时）。"""
        from ..presets import parse_presets
        keys = parse_presets(self.output_preset_var.get())
        for k, var in getattr(self, "preset_check_vars", {}).items():
            if var.get() != (k in keys):
                var.set(k in keys)
        self._update_preset_hint()

    def _update_preset_hint(self) -> None:
        """输出格式旁的一句说明（v4.19；v4.21.2 支持多选）。"""
        from ..presets import PRESET_ARCHIVE, PRESET_EPUB3, PRESET_KINDLE, parse_presets
        keys = parse_presets(self.output_preset_var.get())
        if len(keys) > 1:
            try:
                self.preset_hint_var.set("每本书下载一次，生成 %d 个 EPUB" % len(keys))
            except Exception:
                pass
            return
        key = keys[0]
        hint = {
            PRESET_KINDLE: "文字角标 + aside 弹注，文件名加 [Kindle]",
            PRESET_EPUB3: "aside 脚注 + 无障碍角色，适合 Apple Books / Readest",
            PRESET_ARCHIVE: "脚注等保持微信读书原样，便于自己再加工",
        }.get(key, "多看弹注（与之前版本相同）")
        try:
            self.preset_hint_var.set(hint)
        except Exception:
            pass

    def _paste_cookie_dialog(self) -> None:
        tk, ttk = self.tk, self.ttk
        from tkinter import messagebox, filedialog
        win = tk.Toplevel(self.root)
        win.title("粘贴浏览器 Cookie")
        win.geometry("860x430")
        win.transient(self.root)
        win.grab_set()
        frm = ttk.Frame(win, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="粘贴形如  wr_gid=...; wr_skey=...  的 Cookie 字符串：").pack(anchor="w")
        txt = tk.Text(frm, wrap="word", height=12, font=("Microsoft YaHei UI", 12))
        txt.pack(fill="both", expand=True, pady=8)
        try:
            clip = self.root.clipboard_get()
            if "=" in clip:
                txt.insert("1.0", clip)
        except Exception:
            pass

        def save_cookie():
            raw = txt.get("1.0", "end").strip()
            if not raw:
                messagebox.showwarning("Cookie 为空", "请先粘贴 Cookie 字符串。", parent=win)
                return
            # v4.18：默认保存到用户目录，而不是程序文件夹
            current = self.cookie_var.get().strip()
            default = current if (current and not is_in_program_folder(current)) else user_cookie_path()
            p = filedialog.asksaveasfilename(
                parent=win, title="保存 Netscape Cookie 文件",
                defaultextension=".txt",
                initialdir=os.path.dirname(default),
                initialfile=os.path.basename(default),
                filetypes=[("Cookie 文本", "*.txt"), ("所有文件", "*.*")])
            if not p:
                return
            try:
                n = _write_netscape_cookie_file(raw, p)
            except Exception as e:
                messagebox.showerror("转换失败", str(e), parent=win)
                return
            self.cookie_var.set(p)
            self._save_settings()
            messagebox.showinfo("已保存", "已转换并保存 %d 个 Cookie。" % n, parent=win)
            win.destroy()

        row = ttk.Frame(frm)
        row.pack(fill="x")
        ttk.Button(row, text="保存为 Netscape Cookie", command=save_cookie).pack(side="right")
        ttk.Button(row, text="取消", command=win.destroy).pack(side="right", padx=8)

    # ---------------------------------------------------- 剪贴板自动探测 v2.8
    def _on_clipboard_watch_toggle(self) -> None:
        """用户显式开关剪贴板监听；关闭时完全不读取剪贴板。"""
        if self.clipboard_watch_var.get():
            # v4.18.2：只记下当前剪贴板作为基准，不把开启前已复制的链接加入队列。
            self._reset_clipboard_baseline()
            self.clipboard_watch_status_var.set("剪贴板：监听中")
            self._append_log("\n[clipboard] 已开启自动探测：从现在起复制的微信读书阅读页/详情页链接将加入待下载队列"
                             "（开启前已在剪贴板里的内容不会加入）。\n")
        else:
            self.clipboard_watch_status_var.set("剪贴板：关闭")
            self._append_log("\n[clipboard] 已关闭自动探测。\n")
        self._save_settings()

    def _poll_clipboard_watch(self) -> None:
        """Tk 主线程周期轮询。只有开关开启时才访问系统剪贴板。"""
        try:
            if self.clipboard_watch_var.get():
                self._scan_clipboard_once()
        finally:
            try:
                self.root.after(650, self._poll_clipboard_watch)
            except Exception:
                pass

    def _reset_clipboard_baseline(self) -> None:
        """把剪贴板“现状”记为基准：之后只有新的复制动作才会被处理。"""
        self._clipboard_last_seq = _clipboard_sequence_number()
        try:
            clip = self.root.clipboard_get()
            self._clipboard_last_text = clip if isinstance(clip, str) else ""
        except Exception:
            self._clipboard_last_text = ""      # 剪贴板为空或非文本

    def _scan_clipboard_once(self) -> None:
        # Windows：用系统剪贴板变更序号判断“有没有新的复制”，同一链接再次复制也能识别；
        # 其它系统退回到比较文本内容。
        seq = _clipboard_sequence_number()
        if seq is not None and self._clipboard_last_seq is not None:
            if seq == self._clipboard_last_seq:
                return
            self._clipboard_last_seq = seq
            try:
                clip = self.root.clipboard_get()
            except Exception:
                return
            if not isinstance(clip, str):
                return
            self._clipboard_last_text = clip
        else:
            try:
                clip = self.root.clipboard_get()
            except Exception:
                return
            if not isinstance(clip, str):
                return
            if self._clipboard_last_text is None:
                # 尚无基准（理论上不会发生）：先记基准，不入队
                self._clipboard_last_text = clip
                return
            if clip == self._clipboard_last_text:
                return
            self._clipboard_last_text = clip
        refs, _links = _extract_clipboard_reader_refs(clip)
        if not refs:
            return
        added = self._add_pending_batch_refs(refs)
        if not added:
            return
        self._sync_pending_refs_to_batch_dialog(added)
        preview = "、".join(added[:5]) + ("……" if len(added) > 5 else "")
        self._append_log("[clipboard] 自动加入待批量列表：%d 本（bookId：%s）\n" % (len(added), preview))
        self.clipboard_watch_status_var.set("剪贴板：待下载 %d 本" % len(self.batch_pending_refs))

    def _add_pending_batch_refs(self, refs: List[str]) -> List[str]:
        """v3.7：剪贴板探测直接进入统一持久化队列。"""
        return self._enqueue_download_refs(refs, source="剪贴板探测")

    def _consume_pending_batch_refs(self, refs: List[str]) -> None:
        """兼容旧调用：统一队列不在启动时删除任务，而是通过状态流转管理。"""
        self._refresh_download_queue_ui()

    def _update_batch_button_text(self) -> None:
        # v4.4：批量按钮只负责“添加来源”，队列数量统一由队列状态栏显示。
        if hasattr(self, "batch_btn"):
            self.batch_btn.configure(text="批量添加…")

    def _collect_ready_download_refs(self, include_input: bool = True) -> List[str]:
        """返回统一队列中的待下载任务；可先把主输入框内容加入队列。"""
        if include_input:
            current = self.book_var.get().strip()
            if current and not _normalize_category_url(current) and not _normalize_douban_booklist_url(current):
                parsed, _invalid = _parse_batch_book_refs(current)
                if parsed:
                    self._enqueue_download_refs(parsed, source="单本输入")
        return self.download_tasks.refs(("queued",))

    def _batch_button_action(self) -> None:
        """批量按钮：有分类页先选书；有队列则直接执行；否则打开手工批量输入。"""
        douban_url = _normalize_douban_booklist_url(self.book_var.get())
        if douban_url:
            self._start_douban_fetch(douban_url)
            return
        category_url = _normalize_category_url(self.book_var.get())
        if category_url:
            self._start_category_fetch(category_url)
            return
        refs = self._collect_ready_download_refs(include_input=True)
        if refs:
            if self._download_running():
                self._append_log("\n[queue] 当前正在下载；批量输入/探测到的 %d 本继续保留在统一队列，当前批次结束后自动续跑。\n" % len(refs))
            else:
                self._append_log("\n[queue] ‘批量下载’启动统一队列：%d 本。\n" % len(refs))
                self._start_persistent_queue(source="批量按钮")
            return
        self._open_batch_dialog()

    def _sync_pending_refs_to_batch_dialog(self, refs: List[str]) -> None:
        txt = self._batch_dialog_text
        win = self._batch_dialog_window
        try:
            if not txt or not win or not win.winfo_exists():
                return
            existing, _invalid = _parse_batch_book_refs(txt.get("1.0", "end"))
            have = set(existing)
            append = [x for x in refs if x not in have]
            if not append:
                return
            current = txt.get("1.0", "end-1c")
            if current and not current.endswith("\n"):
                txt.insert("end", "\n")
            txt.insert("end", "\n".join(append) + "\n")
            txt.see("end")
        except Exception:
            pass

    def _close_batch_dialog(self) -> None:
        win = self._batch_dialog_window
        self._batch_dialog_window = None
        self._batch_dialog_text = None
        try:
            if win is not None and win.winfo_exists():
                win.destroy()
        except Exception:
            pass

    # ---------------------------------------------------------- 批量下载
    def _open_batch_dialog(self) -> None:
        """打开批量输入窗口：每行一个 Reader/bookDetail 链接或 bookId。"""
        from tkinter import messagebox
        # 下载进行中也允许继续批量添加；新增项目先进入统一队列。
        # 已经打开时直接置前，避免出现多个彼此不同步的批量窗口。
        try:
            if self._batch_dialog_window is not None and self._batch_dialog_window.winfo_exists():
                self._batch_dialog_window.lift()
                self._batch_dialog_window.focus_force()
                return
        except Exception:
            self._batch_dialog_window = None
            self._batch_dialog_text = None
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        self._batch_dialog_window = win
        win.title("批量下载（待批量 %d 本）" % len(self.batch_pending_refs))
        fit_geometry(win, "820x560")
        fit_minsize(win, 680, 440)
        win.transient(self.root)
        frm = ttk.Frame(win, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(
            frm,
            text="每行一个微信读书 bookId、Reader 链接或 bookDetail 链接；重复书籍会自动去重。",
        ).pack(anchor="w")
        ttk.Label(
            frm,
            text="批量任务顺序执行；单本失败会记录后继续下一本；开启剪贴板自动探测时，新 Reader 链接会实时追加到此列表。",
        ).pack(anchor="w", pady=(2, 6))
        txt = tk.Text(frm, wrap="none", height=18, font=("Consolas", 11), undo=True)
        txt.pack(fill="both", expand=True)
        self._batch_dialog_text = txt
        win.protocol("WM_DELETE_WINDOW", self._close_batch_dialog)

        # 自动探测到的待批量项目优先回填；上方当前输入也一并保留。
        prefill: List[str] = list(self.batch_pending_refs)
        current = self.book_var.get().strip()
        if current:
            cur_refs, _ = _parse_batch_book_refs(current)
            cur_id = cur_refs[0] if cur_refs else ""
            if not cur_id or cur_id not in set(prefill):
                prefill.append(current)
        if prefill:
            txt.insert("1.0", "\n".join(prefill) + "\n")

        count_var = tk.StringVar(value="0 本")
        def refresh_count(_event=None):
            refs, invalid = _parse_batch_book_refs(txt.get("1.0", "end"))
            extra = "；%d 行无法识别" % len(invalid) if invalid else ""
            count_var.set("有效 %d 本%s" % (len(refs), extra))
        txt.bind("<<Modified>>", lambda e: (txt.edit_modified(False), refresh_count()))
        txt.edit_modified(False)
        refresh_count()

        tools = ttk.Frame(frm)
        tools.pack(fill="x", pady=(8, 0))
        ttk.Label(tools, textvariable=count_var).pack(side="left")

        def paste_overwrite():
            try:
                clip = self.root.clipboard_get()
            except Exception:
                clip = ""
            if clip:
                txt.delete("1.0", "end")
                txt.insert("1.0", clip)
                refresh_count()

        def start_batch():
            raw = txt.get("1.0", "end")
            refs, invalid = _parse_batch_book_refs(raw)
            if not refs:
                messagebox.showwarning("没有有效书籍", "没有解析到有效的微信读书链接或 bookId。", parent=win)
                return
            if invalid:
                preview = "\n".join("- " + x[:120] for x in invalid[:8])
                if len(invalid) > 8:
                    preview += "\n- ……另 %d 行" % (len(invalid) - 8)
                ok = messagebox.askyesno(
                    "存在无法识别的行",
                    "以下内容将跳过：\n%s\n\n继续下载其余 %d 本吗？" % (preview, len(refs)),
                    parent=win,
                )
                if not ok:
                    return
            self._enqueue_download_refs(refs, source="批量输入")
            self._close_batch_dialog()
            if self._download_running():
                self._append_log("[batch] 正在下载中，本次新增 %d 本已追加到统一队列；当前批次结束后自动继续。\n" % len(refs))
            else:
                self._start_persistent_queue(source="批量输入")

        ttk.Button(tools, text="从剪贴板覆盖", command=paste_overwrite).pack(side="right")
        ttk.Button(tools, text="清空", command=lambda: (txt.delete("1.0", "end"), refresh_count())).pack(side="right", padx=6)
        ttk.Button(tools, text="取消", command=self._close_batch_dialog).pack(side="right", padx=6)
        ttk.Button(tools, text="开始批量下载", command=start_batch).pack(side="right", padx=6)
        txt.focus_set()

    # ── Cookie 状态与登录检查（v4.18）──
    def _refresh_cookie_status(self, online: str = "", ok=None) -> None:
        path = self.cookie_var.get().strip()
        text = inspect_cookie_file(path).summary()
        if path and is_in_program_folder(path):
            text += " · ⚠ 位于程序文件夹，分享程序时会一起带走"
        if online:
            text = "%s · %s" % (online, text)
        self.cookie_status_var.set("Cookie：" + text)
        colour = {True: "#1a7f37", False: "#c62828"}.get(ok, "")
        try:
            self.cookie_status_label.configure(foreground=colour)
        except Exception:
            pass

    def _on_cookie_path_changed(self) -> None:
        """路径变化（浏览/粘贴/手输）：立即刷新离线状态，停顿 1.2 秒后再联网检查。"""
        self._refresh_cookie_status()
        if self._cookie_check_after is not None:
            try:
                self.root.after_cancel(self._cookie_check_after)
            except Exception:
                pass
        self._cookie_check_after = self.root.after(1200, self._start_login_check)

    def _start_login_check(self) -> None:
        self._cookie_check_after = None
        path = self.cookie_var.get().strip()
        if not path or not os.path.isfile(path):
            self._refresh_cookie_status()
            return
        if self._start_aux_thread("login", self._worker_login_check, args=(path,)):
            self._refresh_cookie_status("正在联网检查登录…")

    def _worker_login_check(self, path: str) -> None:
        try:
            result = check_login_online(path)
        except Exception as exc:
            result = LoginCheck(None, "检查失败：%s" % str(exc)[:80])
        self.queue.put(("login_status", {"path": path, "result": result}))

    def _evt_login_status(self, payload) -> None:
        self._finish_aux_thread("login")
        if str(payload.get("path") or "") != self.cookie_var.get().strip():
            return      # 检查期间换了 Cookie，结果已过时
        res = payload["result"]
        mark = {True: "✓", False: "✗"}.get(res.logged_in, "?")
        self._refresh_cookie_status("%s %s" % (mark, res.detail), res.logged_in)
        self._append_log("[cookie] 登录检查：%s\n" % res.detail)

