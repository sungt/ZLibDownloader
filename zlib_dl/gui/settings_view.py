# -*- coding: utf-8 -*-
"""设置页面：下载目录、格式偏好、语言、并发/超时/重试、代理、域名、开关。"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from .. import config
from ..logs import log
from .widgets import action_button, DataTable

_LANGUAGE_LABEL_TO_CODE = {label: code for code, label in config.LANGUAGE_LABELS.items()}


class SettingsMixin:
    def test_network_settings(self):
        from .network_tools import test_network
        test_network(self)
    def _build_settings_page(self, parent) -> None:
        from .settings_tools import build_settings
        build_settings(self, parent)

    # —— 行为 ——

    def _browse_download_dir(self) -> None:
        chosen = filedialog.askdirectory(parent=self.root, initialdir=self.setting_download_dir.get() or os.path.expanduser("~"))
        if chosen:
            self.setting_download_dir.set(chosen)

    def _move_format(self, delta: int) -> None:
        widget = self.setting_format_list
        selection = widget.curselection()
        if not selection:
            self.toast("请先在首选格式列表中选择格式", 'warning')
            return
        index = selection[0]
        target = index + delta
        if target < 0 or target >= widget.size():
            self.toast("该格式已经在列表%s" % ("顶部" if delta < 0 else "底部"), "info")
            return
        value = widget.get(index)
        widget.delete(index)
        widget.insert(target, value)
        widget.selection_set(target)
        from .settings_tools import mark_dirty
        mark_dirty(self)

    def _add_format(self) -> None:
        value = self.setting_format_add.get().strip().upper()
        if not value:
            return
        existing = [self.setting_format_list.get(i) for i in range(self.setting_format_list.size())]
        if value in existing:
            self.toast("%s 已在首选格式列表中" % value, "info")
            return
        self.setting_format_list.insert("end", value)
        from .settings_tools import mark_dirty
        mark_dirty(self)

    def _remove_format(self) -> None:
        selection = self.setting_format_list.curselection()
        if not selection:
            self.toast("请先在首选格式列表中选择格式", 'warning')
            return
        self.setting_format_list.delete(selection[0])
        from .settings_tools import mark_dirty
        mark_dirty(self)

    def save_settings(self, *, on_saved=None):
        from .settings_tools import save_settings
        return save_settings(self, on_saved=on_saved)

    def reset_settings(self) -> None:
        if getattr(self, '_settings_saving', False):
            self.settings_save_hint.set('正在保存，请等待操作完成后恢复默认')
            return
        if not messagebox.askyesno("恢复默认", "确定把设置恢复为默认值吗？", parent=self.root):
            return
        from ..models import Settings

        defaults = Settings.from_dict({})
        for key in ('saved_searches', 'recent_searches', 'table_layouts', 'newbooks_filter'):
            setattr(defaults, key, getattr(self.ctx.settings, key))
        self.ctx.update_settings(**defaults.to_dict())
        self.ctx.config_manager.save(self.ctx.settings)
        self._sync_settings_controls()
        from .widgets import setup_theme
        setup_theme(self.root, self.ctx.settings)
        self.refresh_window_minimum()
        self.search_download_mode_var.set(config.DOWNLOAD_MODES[self.ctx.settings.download_mode])
        self.newbooks_download_mode_var.set(config.DOWNLOAD_MODES[self.ctx.settings.download_mode])
        self.nav_panel.apply_width(self.nav_width())
        self.update_theme_toggle()
        log.info("设置已恢复默认")
        self.toast("已恢复默认设置。", 'success')

    def _sync_settings_controls(self) -> None:
        self._syncing_settings = True
        self.setting_download_mode.set(config.DOWNLOAD_MODES[self.ctx.settings.download_mode])
        settings = self.ctx.settings
        self.setting_download_dir.set(settings.download_dir or config.default_download_dir())
        self.setting_format_list.delete(0, "end")
        for ext in settings.format_preference:
            self.setting_format_list.insert("end", ext)
        self.setting_language.set(config.LANGUAGE_LABELS.get(settings.language_filter, config.LANGUAGE_LABELS[config.LANGUAGE_ALL]))
        fields = {"max_concurrent": "max_concurrent", "timeout": "network_timeout", "retries": "max_retries",
                  "cache_ttl": "search_cache_ttl", "proxy": "proxy", "domain": "domain",
                  "auto_domain": "auto_detect_domain", "auto_failover": "auto_failover",
                  "refresh_quota": "refresh_quota_on_start",
                  "notify": "notify_on_complete", "cache": "cache_enabled", "resume": "resume_enabled",
                  "auto_resume": "auto_resume"}
        for var_name, field in fields.items():
            value = getattr(settings, field)
            if var_name == "timeout":
                value = int(value)
            getattr(self, "setting_" + var_name).set(value)
        if hasattr(self, "setting_preferred_domains"):
            self.setting_preferred_domains.set(" ".join(getattr(settings, "preferred_domains", ()) or ()))

        from .settings_tools import finish_sync
        finish_sync(self)
        if hasattr(self, '_sync_newbooks_auto_refresh_controls'):
            self._sync_newbooks_auto_refresh_controls()

    def clear_search_cache(self) -> None:
        self.ctx.cache.clear()
        log.info("搜索缓存已清空")
        self.toast("搜索缓存已清空。", 'success')

    def clear_cover_cache(self) -> None:
        removed = self.ctx.covers.clear()
        log.info("封面缓存已清空（%d 个文件）", removed)
        self.toast("已清除 %d 个封面缓存文件。" % removed, "success")

    def clear_douban_cache(self) -> None:
        """清空豆瓣评分缓存；下次列表刷新时重新联网查询。"""
        removed = self.ctx.db.clear_douban_ratings()
        loader = getattr(self, 'douban_loader', None)
        if loader is not None:
            loader.values.clear()
            loader.retry_now()
        log.info("豆瓣评分缓存已清空（%d 条）", removed)
        self.toast("已清除 %d 条豆瓣评分缓存。" % removed, "success")

    def retry_douban_now(self) -> None:
        """普通失败会退避两分钟，让用户能立刻重试而不是干等。"""
        loader = getattr(self, 'douban_loader', None)
        if loader is None:
            return
        loader.retry_now()
        log.info("已手动重试豆瓣评分查询")
        self.toast("正在重新查询豆瓣评分…", "info")

    # —— 域名检测对话框 ——

    def check_domains_dialog(self) -> None:
        dialog = tk.Toplevel(self.root)
        dialog.title("域名检测（doctor）")
        dialog.transient(self.root)
        dialog.geometry("820x420")
        frame = ttk.Frame(dialog, padding=10)
        frame.pack(fill="both", expand=True)
        status = tk.StringVar(master=self.root, value="正在探测候选域名（未登录只读请求）…")
        ttk.Label(frame, textvariable=status).pack(anchor="w")
        table = DataTable(frame, columns=[
            ("domain", "域名", 220), ("status", "状态", 120), ("http", "HTTP", 60),
            ("detail", "详情", 380),
        ], height=12, show_tree=False)
        table.frame.pack(fill="both", expand=True, pady=6)
        hint = tk.StringVar(master=self.root, value="")
        ttk.Label(frame, textvariable=hint, style="Muted.TLabel").pack(anchor="w")

        def work():
            return self.ctx.domain_manager.checks(force=True)

        def done(checks):
            if checks:
                current = self.ctx.current_domain()
                self.ctx.network.domain_result(next((check for check in checks if check.domain == current), checks[0]))
            if not dialog.winfo_exists():
                return
            status.set("域名检测完成")
            table.clear()
            usable = []
            for check in checks:
                table.add((check.domain, check.status.label, check.http_status or "-", check.detail or check.final_url))
                if check.usable:
                    usable.append(check)
            if usable:
                hint.set("选择可用域名后点“采用所选域名”；写入表单后仍需保存设置。")
            else:
                hint.set("未找到可用域名。请检查网络或代理，查看随包使用说明中的连接故障处理。")
            log.info("域名检测完成：可用 %d 个", len(usable))

        def failed(exc):
            if dialog.winfo_exists():
                status.set("域名检测失败")
                hint.set(str(exc))

        self.run_async(work, on_done=done, on_error=failed, name="域名检测")
        def adopt():
            selected = table.selected()
            if not selected:
                hint.set('请先选择一行可用域名')
                return
            values = table.tree.item(selected[0], 'values')
            if values[1] not in ('正常', '需要验证', '可用', 'JS 挑战（可自动通过）'):
                from ..models import DomainStatus
                if values[1] not in (DomainStatus.HEALTHY.label, DomainStatus.CHALLENGED.label):
                    hint.set('该域名目前不可用，请选择健康或可通过验证的域名')
                    return
            self.setting_domain.set(values[0])
            hint.set('已填入网络设置表单；保存后应用')
        action_button(frame, text='采用所选域名', icon='check', role='accent', command=adopt).pack(anchor='w')
        action_button(frame, text="关闭", command=dialog.destroy).pack(anchor="e")
        dialog.grab_set()
