# -*- coding: utf-8 -*-
"""网络诊断：把当前的域名、代理、能力健康、账户会话与下载服务汇总成只读快照。

供 GUI“网络诊断”页与诊断导出使用；不发起任何网络请求（探测由调用方显式触发），
不包含 Cookie、密码、令牌等敏感信息。
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from . import config
from .health import CAPABILITIES, CAPABILITY_LABELS, HEALTHY
from .logs import log
from .models import AccountStatus, TaskStatus
from .secrets import redact
from .storage import proxy_parts


def _stamp(value: float) -> str:
    if not value:
        return "尚未成功"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))


def proxy_display(proxy: str) -> str:
    """代理地址的界面/日志安全显示：隐藏认证信息。"""
    if not proxy:
        return "未配置"
    parsed = proxy_parts(proxy)
    if not parsed or parsed[1] is None:
        return redact(proxy)
    scheme, _user, _password, host, path, _query, _fragment = parsed
    return "%s://[凭据已隐藏]@%s%s" % (scheme, host, path or "")


def _proxy_mode(proxy: str) -> str:
    if proxy:
        return "手动 / 已保存设置"
    try:
        from .proxy_tools import detect_proxy_candidates
        found = detect_proxy_candidates(configured="")
    except Exception:  # noqa: BLE001 - 检测只是提示信息
        found = []
    if found:
        sources = "、".join(sorted({item.source_label for item in found}))
        return "检测到 %s（未显式配置；requests 会自动沿用，可在网络诊断中测试并显式采用）" % sources
    return "直连或 TUN（未配置显式代理）"


def _account_summary(accounts) -> Dict[str, Any]:
    if accounts is None:
        return {"total": 0, "usable": 0, "session_ok": 0, "labels": []}
    summary = []
    session_ok = 0
    for account in accounts.accounts():
        has_session = bool(getattr(account, "has_session", False))
        if has_session:
            session_ok += 1
        summary.append({
            "id": account.record.id,
            "name": account.display_name,
            "status": account.status.label,
            "status_code": account.status.value,
            "has_session": has_session,
            "domain": account.record.domain or "",
            "remaining": account.record.downloads_remaining,
            "last_success": account.record.last_success_at or "",
            "last_error": account.record.last_error or "",
        })
    enabled, usable, remaining = accounts.quota_summary()
    return {"total": len(summary), "enabled": enabled, "usable": usable,
            "session_ok": session_ok, "remaining": remaining, "accounts": summary}


def _queue_summary(downloads) -> Dict[str, Any]:
    if downloads is None:
        return {"running": 0, "waiting": 0, "downloading": 0, "failed": 0, "resumable": 0}
    try:
        tasks = downloads.queue.all()
    except Exception:  # noqa: BLE001
        tasks = []
    counts = {status.value: 0 for status in TaskStatus}
    for task in tasks:
        if task.status in counts:
            counts[task.status] += 1
    return {
        "running": downloads.running_workers() if hasattr(downloads, "running_workers") else 0,
        "waiting": counts[TaskStatus.WAITING.value] + counts[TaskStatus.PLANNED.value],
        "downloading": counts[TaskStatus.DOWNLOADING.value],
        "failed": counts[TaskStatus.FAILED.value],
        "conditions": sum(counts[s.value] for s in (TaskStatus.WAITING_ACCOUNT, TaskStatus.WAITING_QUOTA,
                                                    TaskStatus.WAITING_NETWORK)),
        "resumable": sum(1 for t in tasks if t.part_path and t.status in
                         (TaskStatus.PAUSED.value, TaskStatus.WAITING_NETWORK.value,
                          TaskStatus.DOWNLOADING.value, TaskStatus.WAITING.value)),
    }


def _last_events(ctx) -> Dict[str, Any]:
    manager = getattr(ctx, "domain_manager", None)
    last_failure = {"text": "", "at": 0.0}
    last_success = {"text": "", "at": 0.0}
    tls = {"text": "", "at": 0.0}
    if manager is not None and hasattr(manager, "_health"):
        for record in manager._health.values():   # 只读内部记录，用于汇总
            if record.last_failure_at > last_failure["at"]:
                last_failure = {"text": "%s：%s" % (record.domain, record.last_failure),
                                "at": record.last_failure_at}
            if record.last_success_at > last_success["at"]:
                last_success = {"text": "%s（%s）" % (record.domain, record.capability("search").label),
                                "at": record.last_success_at}
            if record.tls_error_at > tls["at"]:
                tls = {"text": "%s：%s" % (record.domain, record.tls_error), "at": record.tls_error_at}
    network = ctx.network.snapshot() if getattr(ctx, "network", None) is not None else {}
    switch = None
    if manager is not None and hasattr(manager, "switches"):
        entries = manager.switches(1)
        if entries:
            switch = entries[-1]
    return {
        "network_text": network.get("text", "尚未检测"),
        "network_ok": network.get("ok"),
        "last_failure": last_failure,
        "last_success": last_success,
        "last_tls_error": tls,
        "last_switch": switch,
    }


def build_network_report(ctx) -> Dict[str, Any]:
    """汇总一次网络诊断快照。返回 dict（GUI 与导出共用）。"""
    accounts = getattr(ctx, "accounts", None)
    manager = getattr(ctx, "domain_manager", None)
    settings = getattr(ctx, "settings", None)
    proxy = getattr(settings, "proxy", "") or ""
    current = ctx.current_domain() if hasattr(ctx, "current_domain") else ""
    account_list = accounts.accounts() if accounts is not None and hasattr(accounts, "accounts") else []
    account_for_source = next((a for a in account_list if a.record.domain == current), None)
    source = accounts.domain_source(account_for_source) if accounts is not None and hasattr(accounts, "domain_source") else "未知"

    domain_snapshot = {}
    domains: List[Dict[str, Any]] = []
    if manager is not None and hasattr(manager, "snapshot"):
        try:
            domain_snapshot = manager.snapshot()
            domains = domain_snapshot.get("domains", [])
        except Exception as exc:  # noqa: BLE001
            log.debug("读取域名健康快照失败：%s", exc)
    current_row = next((row for row in domains if row.get("domain") == current), None)
    search_state = current_row["status"] if current_row else "未检测"
    search_ok: Optional[bool] = None
    if current_row:
        search_ok = current_row.get("capability_status") == HEALTHY

    account_info = _account_summary(accounts)
    queue_info = _queue_summary(getattr(ctx, "downloads", None))
    events = _last_events(ctx)

    lines = [
        {"label": "当前 API 域名", "value": current or "未确定", "ok": bool(current)},
        {"label": "域名配置来源", "value": source, "ok": True},
        {"label": "代理模式", "value": _proxy_mode(proxy), "ok": True},
        {"label": "代理地址", "value": proxy_display(proxy), "ok": bool(proxy) or None},
        {"label": "搜索 API", "value": search_state if current_row else "未检测（可点“检测全部域名”）",
         "ok": bool(search_ok) if search_ok is not None else None},
        {"label": "账户会话", "value": "%d 个账户，%d 个有会话；可用 %d 个"
                                      % (account_info["total"], account_info["session_ok"], account_info["usable"]),
         "ok": account_info["usable"] > 0 if account_info["total"] else None},
        {"label": "下载服务", "value": "活动 %d，等待 %d，失败 %d，可续传 %d"
                                       % (queue_info["running"], queue_info["waiting"],
                                          queue_info["failed"], queue_info["resumable"]),
         "ok": queue_info["failed"] == 0 or None},
        {"label": "最近一次故障", "value": events["last_failure"]["text"] or "无记录",
         "ok": not events["last_failure"]["text"],
         "at": _stamp(events["last_failure"]["at"])},
        {"label": "最近自动切换", "value": events["last_switch"].text if events["last_switch"] else "无记录",
         "ok": True},
        {"label": "最近成功连接", "value": events["last_success"]["text"] or "尚未成功",
         "ok": bool(events["last_success"]["text"])},
        {"label": "最近 TLS 错误", "value": events["last_tls_error"]["text"] or "无记录",
         "ok": not events["last_tls_error"]["text"]},
        {"label": "网络状态摘要", "value": events["network_text"], "ok": events["network_ok"]},
    ]
    return {
        "ok": True,
        "at": time.time(),
        "current_domain": current,
        "domain_source": source,
        "proxy": proxy_display(proxy),
        "proxy_mode": _proxy_mode(proxy),
        "search_ok": search_ok,
        "search_state": search_state,
        "domains": domains,
        "last_good": domain_snapshot.get("last_good", ""),
        "switches": domain_snapshot.get("switches", []),
        "accounts": account_info,
        "queue": queue_info,
        "events": events,
        "lines": lines,
    }


def export_text(report: Dict[str, Any]) -> str:
    """把诊断快照转成可复制的纯文本（已脱敏）。"""
    if not report or not report.get("ok"):
        return "诊断失败：%s" % (report or {}).get("error", "未知错误")
    rows = ["ZLibraryDownloader 网络诊断（%s）" % _stamp(report.get("at", 0))]
    for line in report.get("lines", []):
        marker = "" if line.get("ok") in (True, None) else "⚠ "
        rows.append("%s%s：%s" % (marker, line.get("label", ""), line.get("value", "")))
    if report.get("domains"):
        rows.append("")
        rows.append("候选域名（按健康分）：")
        for row in report["domains"]:
            rows.append("  %s 分=%s 搜索=%s 熔断=%s 平均延迟=%sms 可信=%s 来源=%s"
                        % (row.get("domain"), row.get("score"), row.get("status"),
                           row.get("breaker"), row.get("avg_latency_ms") or "-",
                           "是" if row.get("trusted") else "否", row.get("source")))
            if row.get("last_failure"):
                rows.append("      最近失败：%s" % row["last_failure"])
    if report.get("switches"):
        rows.append("")
        rows.append("最近自动切换：")
        for item in report["switches"][-5:]:
            rows.append("  %s → %s（%s，%s）" % (item.get("from_domain") or "自动", item.get("to_domain"),
                                                item.get("reason") or "未说明",
                                                "已验证" if item.get("verified") else "未验证"))
    return "\n".join(rows)
