# -*- coding: utf-8 -*-
"""多套 AI 配置：设置页 / 图片找书页共用的切换、另存、删除动作。"""
from __future__ import annotations

import tkinter as tk


class VisionProfilesMixin:
    def _vision_profile_names(self):
        return [str(item.get("name") or "") for item in self.ctx.settings.vision_profiles]

    def _vision_selected_profile_name(self):
        widget = getattr(self, "setting_vision_profile_var", None) or getattr(self, "vision_profile_var", None)
        return widget.get() if widget is not None else ""

    def _apply_vision_profile(self, index, *, notify: bool = True):
        """把指定配置写进 ctx.settings 并同步设置/图片找书表单；不影响其它设置。"""
        from ..vision_profiles import normalize_profiles
        profiles, active = normalize_profiles(self.ctx.settings.vision_profiles, active=index)
        profile = profiles[active]
        fields = ("vision_base_url", "vision_model", "vision_timeout", "vision_max_side",
                  "vision_split", "vision_use_proxy", "vision_json_mode", "vision_auto_match")
        changes = {key: profile[key] for key in fields}
        changes.update(vision_profiles=profiles, vision_active_profile=active,
                       vision_profile_name=profile["name"],
                       vision_api_key="***" if self.ctx.config_manager.vision_api_key(active) else "")
        self.ctx.settings = self.ctx.config_manager.update(**changes)
        self._vision_profiles = [dict(item) for item in self.ctx.settings.vision_profiles]
        self._vision_active = active
        self._sync_settings_controls()
        if hasattr(self, "vision_profile_combo"):
            self.vision_profile_combo.configure(values=self._vision_profile_names())
            self.vision_profile_var.set(profile["name"])
        if notify:
            self.toast("已切换 AI 配置：%s" % profile["name"], "success")
        return active

    def switch_vision_profile(self, event=None):
        """设置页下拉框 / 图片找书页下拉框共用；切走前先把当前表单存回当前配置。"""
        names = self._vision_profile_names()
        wanted = self._vision_selected_profile_name()
        if wanted not in names:
            return
        current = int(getattr(self, "_vision_active", 0))
        if (getattr(self, "_settings_dirty", False)
                and hasattr(self, "setting_vision_base_url")):
            from ..vision_profiles import validate_form_values
            from .settings_tools import snapshot
            values = snapshot(self)
            try:
                form = validate_form_values(values)
            except (ValueError, TypeError, tk.TclError) as exc:
                self.setting_vision_profile_var.set(names[current])
                self.toast("当前 AI 设置有误，先修正再切换：%s" % exc, "warning")
                return
            profiles = [dict(item) for item in self.ctx.settings.vision_profiles]
            profiles[current].update(form)
            profiles[current]["name"] = str(values.get("vision_profile_name")
                                            or profiles[current].get("name"))
            self.ctx.settings = self.ctx.config_manager.update(vision_profiles=profiles)
        self._apply_vision_profile(names.index(wanted))

    def save_vision_profile_as(self):
        """把当前表单另存成新配置（复制当前密钥，也可随后替换）。"""
        from tkinter import simpledialog
        from ..vision_profiles import (MAX_PROFILES, default_profile, unique_name,
                                       validate_form_values)
        from .settings_tools import snapshot
        if len(self.ctx.settings.vision_profiles) >= MAX_PROFILES:
            self.toast("最多保存 %d 套 AI 配置" % MAX_PROFILES, "warning")
            return
        initial = self.setting_vision_profile_name.get() + " 副本"
        name = simpledialog.askstring("另存为 AI 配置", "新配置名称：", parent=self.root,
                                     initialvalue=initial)
        if not name or not name.strip():
            return
        try:
            values = snapshot(self)
            form = validate_form_values(values)
        except (ValueError, TypeError, tk.TclError) as exc:
            self.toast("AI 设置有误，无法另存：%s" % exc, "warning")
            return
        profiles = [dict(item) for item in self.ctx.settings.vision_profiles]
        current = dict(profiles[self._vision_active])
        new = default_profile()
        new.update(form)
        new.update(name=unique_name(profiles, name),
                   key_blob=current.get("key_blob", ""), has_key=bool(current.get("key_blob")))
        profiles.append(new)
        # 复制当前明文密钥到新索引；密文字段已经复制，重启后同样可用。
        key = self.ctx.config_manager.vision_api_key(self._vision_active)
        if key:
            self.ctx.config_manager._vision_keys[len(profiles) - 1] = key
        self.ctx.settings = self.ctx.config_manager.update(
            vision_profiles=profiles, vision_api_key="")
        self._apply_vision_profile(len(profiles) - 1, notify=False)
        self.toast("已保存 AI 配置「%s」" % new["name"], "success")

    def delete_vision_profile(self):
        from tkinter import messagebox
        if len(self.ctx.settings.vision_profiles) <= 1:
            self.toast("至少要保留一套 AI 配置", "warning")
            return
        name = self.ctx.settings.vision_profile_name
        if not messagebox.askyesno("删除 AI 配置", "删除「%s」及其保存的 API Key？" % name,
                                   parent=self.root):
            return
        active = int(self._vision_active)
        profiles = [dict(item) for index, item in enumerate(self.ctx.settings.vision_profiles)
                    if index != active]
        # 删除后索引整体左移；同步重编号内存密钥。
        manager = self.ctx.config_manager
        keys = {index: key for index, key in manager._vision_keys.items() if index != active}
        manager._vision_keys = {index - (1 if index > active else 0): key
                                for index, key in keys.items()}
        self.ctx.settings = self.ctx.config_manager.update(
            vision_profiles=profiles, vision_active_profile=0, vision_api_key="")
        self._apply_vision_profile(0, notify=False)
        self.toast("已删除 AI 配置「%s」" % name, "success")
