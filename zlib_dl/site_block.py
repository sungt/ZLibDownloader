# -*- coding: utf-8 -*-
"""网站整体拦截诊断：多个账户同时被网站拒绝时，判断是“网络出口被拦”而不是账户出了问题。

背景（2026-11-01 日志）：换了翻墙工具后，10 个账户刷新全部返回 HTTP 403，域名探测全是 JS 挑战 /
DiamWall 拦截；程序却对每个账户各写一句“凭据被拒或访问受限，请检查账户”，把人往错误方向引。
账户不会同时一起坏掉：全部启用账户同时被拒，几乎总是代理节点的出口 IP 被 Z-Library 拦截，
换一个节点（最好换地区）就恢复。

只做判断与文案，不依赖 Tk；界面在刷新完成后调用 diagnose()。
"""
from __future__ import annotations

import re
from typing import Iterable, Mapping

# 账户刷新结果里表示“被网站拒绝 / 拦截”的标记（errors.friendly_message 与原始异常文本都覆盖）
_BLOCK = re.compile(r"HTTP 40[3]|HTTP 513|HTTP 418|DiamWall|反爬|JS 挑战|challenge|网站拒绝访问", re.I)
MIN_ACCOUNTS = 2


def looks_blocked(text: str) -> bool:
    return bool(_BLOCK.search(str(text or "")))


def blocked_count(results: Iterable[str]) -> int:
    return sum(1 for text in results if looks_blocked(text))


def diagnose(results: Mapping[str, str], *, min_accounts: int = MIN_ACCOUNTS) -> str:
    """results 是 {账户 id: 刷新结果文本}。全部账户都被网站拒绝时返回一段说明，否则返回空串。

    只要有一个账户正常，就不是出口问题（可能只是个别账户被限），不下这个结论。
    """
    texts = [str(value or "") for value in results.values()]
    if len(texts) < min_accounts:
        return ""
    if blocked_count(texts) != len(texts):
        return ""
    return ("Z-Library 拒绝了当前网络出口：%d 个账户同时被拒（HTTP 403 / 反爬拦截）。"
            "账户不会同时一起失效，这几乎总是代理节点的 IP 被网站拦截，不是账户或密码的问题。"
            "请在翻墙工具里换一个节点（换个地区更有效），再到“设置 → 网络”点“检测域名”或“测试代理 / 连接”。"
            % len(texts))


def short_text(results: Mapping[str, str]) -> str:
    """提示条用的短句。"""
    return "网站拒绝了当前网络出口（%d 个账户同时被拒）：多半是代理节点 IP 被拦，换个节点即可" % len(results)
