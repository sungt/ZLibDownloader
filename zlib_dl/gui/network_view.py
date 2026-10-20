# -*- coding: utf-8 -*-
"""网络诊断中心：域名分层探测、代理检测与四层测试、诊断快照/导出。

线程规则：所有联网探测都在后台线程执行（run_async），主线程只更新控件。
不登录、不消耗下载额度；探测请求均为只读匿名请求。
"""

from __future__ import annotations

import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from ..diagnostics import export_text
from ..domains import CHALLENGE_NOTE
from ..logs import log
from ..proxy_tools import detect_proxy_candidates, normalize_proxy_url, test_proxy
from ..secrets import redact
from .widgets import action_button, DataTable
from .flow_toolbar import FlowToolbar


class NetworkMixin:
    # —— 构建 ——

    def _build_network_page(self, parent) -> None:
        header = ttk.Frame(parent)
        header.pack(fill="x", pady=(0, 6))
        ttk.Label(header, text="网络诊断", style="Heading.TLabel").pack(side="left")
        self.network_status = tk.StringVar(master=self.root, value="正在读取诊断快照…")
        ttk.Label(header, textvariable=self.network_status, style="Info.TLabel").pack(side="left", padx=12)
        action_button(header, text="刷新快照", icon="refresh",
                      command=self.refresh_network_report).pack(side="right")
        action_button(header, text="导出诊断", icon="save",
                      command=self.export_network_report).pack(side="right", padx=6)

        notebook = ttk.Notebook(parent)
        notebook.pack(fill="both", expand=True)
        self.network_notebook = notebook

        # —— 概览 ——
        overview = ttk.Frame(notebook, padding=8)
        notebook.add(overview, text="诊断概览")
        self.network_summary_table = DataTable(overview, columns=[
            ("item", "项目", 150), ("value", "当前状态", 520),
        ], height=12, show_tree=False)
        self.network_summary_table.frame.pack(fill="both", expand=True)
        self.network_summary_hint = tk.StringVar(master=self.root, value="")
        ttk.Label(overview, textvariable=self.network_summary_hint,
                  style="Muted.TLabel", wraplength=760, justify="left").pack(anchor="w", pady=(6, 0))

        # —— 域名 ——
        domains = ttk.Frame(notebook, padding=8)
        notebook.add(domains, text="域名与搜索")
        actions = ttk.Frame(domains)
        actions.pack(fill="x", pady=(0, 6))
        self.network_probe_button = action_button(actions, text="检测全部域名（L1–L4）", icon="globe",
                                                  role="accent", command=self.probe_all_domains)
        self.network_probe_button.pack(side="left")
        action_button(actions, text="只测当前域名", icon="search",
                      command=self.probe_current_domain).pack(side="left", padx=6)
        self.network_cancel_button = action_button(actions, text="取消检测", command=self.cancel_probe)
        self.network_cancel_button.pack(side="left", padx=6)
        self.network_cancel_button.state(["disabled"])
        action_button(actions, text="采用所选为全局域名", icon="check",
                      command=self.adopt_network_domain).pack(side="right")
        action_button(actions, text="恢复上次正常域名",
                      command=self.restore_last_good_domain).pack(side="right", padx=6)
        self.network_domain_table = DataTable(domains, columns=[
            ("domain", "域名", 210), ("l1", "网络/代理", 90), ("l2", "TLS", 70),
            ("l3", "网站", 80), ("search", "搜索 API", 170), ("score", "健康分", 60),
            ("breaker", "熔断", 60), ("latency", "平均延迟", 80), ("trusted", "可信", 50),
            ("source", "来源", 60), ("failure", "最近失败", 300),
        ], height=12, show_tree=False)
        self.network_domain_table.frame.pack(fill="both", expand=True)
        ttk.Label(domains, text="说明：搜索 API 是功能级验证（匿名只读）；只有通过验证的域名才会用于登录与下载。",
                  style="Muted.TLabel").pack(anchor="w", pady=(6, 0))

        # —— 代理 ——
        proxy = ttk.Frame(notebook, padding=8)
        notebook.add(proxy, text="代理与系统")
        row = FlowToolbar(proxy)
        row.pack(fill="x", pady=(0, 6))
        address = row.group()
        ttk.Label(address, text="代理地址").pack(side="left")
        self.network_proxy_var = tk.StringVar(master=self.root, value=self.ctx.settings.proxy or "")
        entry = ttk.Entry(address, textvariable=self.network_proxy_var, width=26, show="*")
        entry.pack(side="left", padx=6)
        self.network_proxy_reveal(entry)
        self.network_test_proxy_button = action_button(row, text="测试代理（四层）", icon="globe",
                                                       command=self.test_proxy_settings)
        row.add(self.network_test_proxy_button)
        row.add(action_button(row, text="检测本机代理", command=self.detect_local_proxies))
        row.add(action_button(row, text="采用所选代理", icon="check", command=self.adopt_network_proxy))
        self.network_proxy_table = DataTable(proxy, columns=[
            ("proxy", "候选代理", 300), ("source", "来源", 200), ("detail", "说明", 400),
        ], height=8, show_tree=False)
        self.network_proxy_table.frame.pack(fill="both", expand=True)
        self.network_proxy_hint = tk.StringVar(master=self.root,
            value="只读取系统/环境变量里的代理，不修改系统设置；使用 TUN 模式时通常无需填写代理。")
        ttk.Label(proxy, textvariable=self.network_proxy_hint, style="Muted.TLabel",
                  wraplength=760, justify="left").pack(anchor="w", pady=(6, 0))

    def network_proxy_reveal(self, entry) -> None:
        reveal = tk.BooleanVar(master=self.root, value=False)
        ttk.Checkbutton(entry.master, text="显示", variable=reveal,
                        command=lambda: entry.configure(show="" if reveal.get() else "*")).pack(side="left")

    def _on_show_network(self) -> None:
        self.refresh_network_report()

    # —— 快照 ——

    def refresh_network_report(self, *, refresh_domains: bool = True) -> None:
        report = self.ctx.network_report()
        table = self.network_summary_table
        table.clear()
        for line in report.get("lines", []):
            mark = "" if line.get("ok") in (True, None) else "⚠ "
            table.add((mark + str(line.get("label", "")), str(line.get("value", ""))))
        if refresh_domains and report.get("domains"):
            self._fill_domain_table([self._snapshot_row(row) for row in report["domains"]])
        hint = "快照时间：%s；数据仅来自本机记录，点“检测全部域名”才会发起联网探测。" % time.strftime(
            "%H:%M:%S", time.localtime(report.get("at", time.time())))
        switch = report.get("events", {}).get("last_switch")
        if switch is not None:
            hint += " 最近切换：%s → %s（%s）" % (switch.from_domain or "自动", switch.to_domain,
                                                  "已验证" if switch.verified else "未验证")
        self.network_summary_hint.set(hint)
        self.network_status.set("诊断快照已刷新")

    def _snapshot_row(self, row) -> dict:
        caps = row.get("capabilities") or {}
        search = caps.get("search") if isinstance(caps, dict) else ""
        return {
            "domain": row.get("domain", ""),
            "l1": "-", "l2": "未检测", "l3": row.get("homepage") or "未检测",
            "search": str(search or row.get("status") or "未检测"),
            "score": row.get("score", "-"),
            "breaker": row.get("breaker", "-"),
            "latency": ("%sms" % row.get("avg_latency_ms")) if row.get("avg_latency_ms") else "-",
            "trusted": "是" if row.get("trusted") else "否",
            "source": row.get("source", ""),
            "failure": row.get("last_failure", "") or "-",
        }

    def _probe_row(self, probe) -> dict:
        manager = self.ctx.domain_manager
        record = manager.health(probe.domain)

        def layer(name, fallback="未检测"):
            item = probe.layer(name)
            if item is None:
                return fallback
            text = item.label
            if item.detail:
                text += "（%s）" % item.detail
            return text

        search = probe.search
        if search.ok:
            search_text = "正常"
        elif search.kind == "challenge":
            # 搜索接口返回 JS 挑战页：客户端会自动求解，界面不再显示成“异常”
            search_text = "需验证"
        else:
            search_text = "异常"
        if search.kind == "challenge":
            search_text += "（%s）" % CHALLENGE_NOTE
        elif search.detail:
            search_text += "（%s）" % search.detail
        return {
            "domain": probe.domain,
            "l1": layer("L1"), "l2": layer("L2"), "l3": layer("L3"),
            "search": search_text,
            "score": record.health_score(),
            "breaker": manager.breaker_label(probe.domain),
            "latency": ("%sms" % round(record.avg_latency_ms)) if record.avg_latency_ms else "-",
            "trusted": "是" if record.trusted else "否",
            "source": record.source,
            "failure": record.last_failure or "-",
        }

    def _fill_domain_table(self, rows) -> None:
        table = self.network_domain_table
        table.clear()
        for row in rows:
            table.add((row["domain"], row["l1"], row["l2"], row["l3"], row["search"],
                       row["score"], row["breaker"], row["latency"], row["trusted"],
                       row["source"], row["failure"]))
        if not rows:
            self.network_status.set("还没有探测记录：点“检测全部域名”开始")

    # —— 域名探测 ——

    def probe_all_domains(self) -> None:
        if getattr(self, "_probe_running", False):
            self.network_status.set("已有探测在进行中")
            return
        self._probe_running = True
        self._probe_cancel = threading.Event()
        self.network_probe_button.state(["disabled"])
        self.network_cancel_button.state(["!disabled"])
        self.network_status.set("正在后台探测候选域名（L1 网络/代理 → L2 TLS → L3 网站 → L4 搜索 API）…")

        def work():
            return self.ctx.domain_manager.probe_all(cancel_event=self._probe_cancel, include_search=True)

        def done(probes):
            self._probe_finished()
            if self._probe_cancel.is_set():
                self.network_status.set("域名探测已取消")
                return
            self._show_probes(probes)
            self.network_status.set("探测完成：%s" % self._probe_summary(probes))

        def failed(exc):
            self._probe_finished()
            self.network_status.set("域名探测失败：%s" % redact(exc))
            log.warning("域名探测失败：%s", exc)

        self.run_async(work, on_done=done, on_error=failed, name="域名探测", silent_error=True)

    def _probe_finished(self) -> None:
        self._probe_running = False
        self.network_probe_button.state(["!disabled"])
        self.network_cancel_button.state(["disabled"])

    def cancel_probe(self) -> None:
        cancel = getattr(self, "_probe_cancel", None)
        if cancel is not None:
            cancel.set()
            self.network_status.set("正在取消…已发出的请求会很快结束")

    def probe_current_domain(self) -> None:
        domain = self.ctx.current_domain()
        if not domain:
            self.network_status.set("当前域名尚未确定，请先检测候选域名")
            return
        self.network_status.set("正在探测 %s …" % domain)

        def work():
            return self.ctx.domain_manager.probe_health(domain, force=True, include_search=True)

        def done(probe):
            self._fill_domain_table([self._probe_row(probe)])
            self.network_status.set("当前域名探测完成：%s"
                                    % ("搜索 API 正常" if probe.usable_for_search else "搜索 API 未通过"))
            self.refresh_network_report(refresh_domains=False)

        def failed(exc):
            self.network_status.set("探测当前域名失败：%s" % redact(exc))

        self.run_async(work, on_done=done, on_error=failed, name="当前域名探测", silent_error=True)

    def _show_probes(self, probes) -> None:
        ordered = sorted(probes, key=lambda probe: (0 if probe.usable_for_search else 1,
                                                    -self.ctx.domain_manager.health(probe.domain).health_score()))
        self._fill_domain_table([self._probe_row(probe) for probe in ordered])
        # 保留探测表的 L1–L4 细节，只刷新上方诊断概览。
        self.refresh_network_report(refresh_domains=False)

    @staticmethod
    def _probe_summary(probes) -> str:
        usable = sum(1 for probe in probes if getattr(probe, "usable_for_search", False))
        return "搜索可用 %d / %d 个域名" % (usable, len(probes))

    # —— 采用 / 恢复 / 导出 ——

    def _selected_domain(self) -> str:
        selected = self.network_domain_table.selected()
        if not selected:
            self.network_status.set("请先在域名表中选择一行")
            return ""
        return self.network_domain_table.tree.item(selected[0], "values")[0]

    def adopt_network_domain(self) -> None:
        domain = self._selected_domain()
        if not domain:
            return
        if not messagebox.askyesno("采用域名", "把所选域名 %s 设为全局域名？\n\n保存后所有账户都会优先使用它。" % domain,
                                   parent=self.root):
            return
        try:
            self.ctx.update_settings(domain=domain)
            self.ctx.config_manager.save(self.ctx.settings)
        except Exception as exc:  # noqa: BLE001 - 设置失败要在界面说明
            self.network_status.set("保存域名失败：%s" % redact(exc))
            return
        if hasattr(self, "_sync_settings_controls"):
            self._sync_settings_controls()
        self.network_status.set("已将 %s 设为全局域名（各账户下次操作生效）" % domain)
        log.info("用户采用域名：%s", domain)

    def restore_last_good_domain(self) -> None:
        domain = self.ctx.domain_manager.last_good() if hasattr(self.ctx.domain_manager, "last_good") else ""
        if not domain:
            self.network_status.set("没有通过搜索验证的历史域名可恢复")
            return
        if not messagebox.askyesno("恢复域名", "恢复上一次通过搜索验证的域名 %s？" % domain, parent=self.root):
            return
        try:
            self.ctx.update_settings(domain=domain)
            self.ctx.config_manager.save(self.ctx.settings)
        except Exception as exc:  # noqa: BLE001
            self.network_status.set("恢复域名失败：%s" % redact(exc))
            return
        if hasattr(self, "_sync_settings_controls"):
            self._sync_settings_controls()
        self.network_status.set("已恢复上次正常域名：%s" % domain)

    def export_network_report(self) -> None:
        report = self.ctx.network_report()
        path = filedialog.asksaveasfilename(
            parent=self.root, title="导出网络诊断",
            defaultextension=".txt",
            initialfile="ZLibrary网络诊断-%s.txt" % time.strftime("%Y%m%d-%H%M%S"))
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(export_text(report))
        except OSError as exc:
            self.network_status.set("导出失败：%s" % exc)
            return
        self.network_status.set("诊断已导出：%s（已脱敏，无账户/密码信息）" % path)
        log.info("网络诊断已导出：%s", path)

    # —— 代理 ——

    def detect_local_proxies(self) -> None:
        # Tk 变量只能在主线程读取：先把当前值取出来再交给后台线程。
        configured = self.network_proxy_var.get().strip()
        self.network_proxy_hint.set("正在读取已保存设置、环境变量与 Windows 系统代理…")

        def work():
            return detect_proxy_candidates(configured=configured)

        def done(candidates):
            table = self.network_proxy_table
            table.clear()
            for candidate in candidates:
                table.add((candidate.display, candidate.source_label, candidate.detail))
            if candidates:
                self.network_proxy_hint.set("发现 %d 个候选代理；请选择后点“测试代理”，确认搜索 API 层通过再采用。" % len(candidates))
            else:
                self.network_proxy_hint.set("未发现显式代理：当前按直连或 TUN 处理（这是常见且正常的状态）。")

        def failed(exc):
            self.network_proxy_hint.set("检测代理失败：%s" % redact(exc))

        self.run_async(work, on_done=done, on_error=failed, name="代理检测", silent_error=True)

    def _selected_proxy(self) -> str:
        selected = self.network_proxy_table.selected()
        if selected:
            return str(self.network_proxy_table.tree.item(selected[0], "values")[0])
        return self.network_proxy_var.get().strip()

    def test_proxy_settings(self) -> None:
        raw = self._selected_proxy()
        try:
            proxy = normalize_proxy_url(raw) if raw else ""
        except ValueError as exc:
            self.network_proxy_hint.set("代理地址无效：%s" % exc)
            return
        if raw and not proxy:
            self.network_proxy_hint.set("代理地址无效，请按 http://主机:端口 格式填写")
            return
        self.network_test_proxy_button.state(["disabled"])
        self.network_proxy_hint.set("正在测试%s（本地代理 → TLS → 网站 → 搜索 API）…"
                                    % ("代理 " + redact(raw) if proxy else "直连"))
        domain = self.ctx.current_domain()

        def work():
            return test_proxy(proxy, domain=domain, timeout=float(self.ctx.settings.network_timeout))

        def done(report):
            self.network_test_proxy_button.state(["!disabled"])
            self.network_proxy_hint.set(report.summary_text())
            self._show_proxy_report(report)
            if report.ok:
                log.info("代理测试通过：%s", redact(proxy) if proxy else "直连")
            else:
                log.warning("代理测试未全部通过：%s", report.detail_text())

        def failed(exc):
            self.network_test_proxy_button.state(["!disabled"])
            self.network_proxy_hint.set("代理测试失败：%s" % redact(exc))

        self.run_async(work, on_done=done, on_error=failed, name="代理测试", silent_error=True)

    def _show_proxy_report(self, report) -> None:
        """代理测试结果弹窗。

        尺寸按内容和界面缩放计算：以前固定 620×300，高 DPI 下只能看到两行、说明文字被截断、
        “关闭”按钮也被挤出窗口。现在先放底部按钮与说明，再让表格占剩余空间，四层结果全部可见。
        """
        dialog = tk.Toplevel(self.root)
        dialog.title("代理测试结果")
        dialog.transient(self.root)
        scale = float(getattr(self, "_ui_scale", 1.0) or 1.0)
        frame = ttk.Frame(dialog, padding=(16, 14, 16, 14))
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="对象：%s　　目标域名：%s" % (
            redact(report.proxy) if report.proxy else "直连（未使用显式代理）", report.domain),
            style="Info.TLabel").pack(side="top", anchor="w")
        bottom = ttk.Frame(frame)
        bottom.pack(side="bottom", fill="x", pady=(10, 0))
        action_button(bottom, text="关闭", command=dialog.destroy).pack(side="right")
        note = ttk.Label(frame, text="整链路以“搜索 API”层为准：只有它通过，代理才真正可用于搜索与下载。"
                                     "“需验证”表示网站先返回了 JS 挑战页，程序搜索和下载时会自动求解，不算失败。",
                         style="Muted.TLabel", wraplength=round(680 * scale), justify="left")
        note.pack(side="bottom", anchor="w", fill="x")
        frame.bind("<Configure>", lambda event: note.configure(wraplength=max(240, event.width - 36)), add="+")
        lines = report.lines()
        table = DataTable(frame, columns=[("layer", "层", 120), ("state", "结果", 80),
                                          ("detail", "详情", 420)], height=max(4, len(lines)), show_tree=False)
        table.frame.pack(side="top", fill="both", expand=True, pady=8)
        for name, layer in lines:
            table.add((name, report.state_text(layer), layer.detail or layer.status),
                      tags=() if layer.ok and layer.status != "challenge" else
                      (("paused",) if layer.ok else ("failed",)))
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        # 按内容定尺寸：宽度至少 720（随缩放放大），高度取实际需要，并限制在屏幕内、居中于主窗口
        dialog.update_idletasks()
        width = min(max(round(720 * scale), frame.winfo_reqwidth()), dialog.winfo_screenwidth() - 80)
        height = min(frame.winfo_reqheight() + round(12 * scale), dialog.winfo_screenheight() - 120)
        try:
            x = self.root.winfo_rootx() + max(0, (self.root.winfo_width() - width) // 2)
            y = self.root.winfo_rooty() + max(0, (self.root.winfo_height() - height) // 3)
            dialog.geometry("%dx%d+%d+%d" % (width, height, x, y))
        except tk.TclError:
            dialog.geometry("%dx%d" % (width, height))
        dialog.minsize(min(width, round(560 * scale)), height)
        self._proxy_report_dialog = {"dialog": dialog, "table": table, "note": note}
        dialog.grab_set()

    def adopt_network_proxy(self) -> None:
        raw = self._selected_proxy()
        if not raw:
            self.network_proxy_hint.set("请先选择或填写代理地址")
            return
        try:
            proxy = normalize_proxy_url(raw)
        except ValueError as exc:
            self.network_proxy_hint.set("代理地址无效：%s" % exc)
            return
        if not proxy:
            self.network_proxy_hint.set("代理地址无效，请按 http://主机:端口 格式填写")
            return
        if not messagebox.askyesno("采用代理", "把代理 %s 填入网络设置？\n\n还需要点设置页的“保存设置”才会生效。"
                                   % redact(proxy), parent=self.root):
            return
        self.network_proxy_var.set(proxy)
        if hasattr(self, "setting_proxy"):
            self.setting_proxy.set(proxy)
        if hasattr(self, "settings_save_hint"):
            self.settings_save_hint.set("已填入代理地址；请到设置页确认并保存")
        self.network_proxy_hint.set("已填入代理地址；请到设置页保存，然后回到这里测试。")
