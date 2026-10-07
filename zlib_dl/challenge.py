# -*- coding: utf-8 -*-
"""Z-Library JS 反爬挑战 与 DiamWall 判定。

移植自参考项目 challenge.go 与 client.go：
- 挑战页特征：`'<40位十六进制>','c_token='`，HTTP 503；
- 求解：找最小 i 使 sha1(c + str(i))[n1] == 0xb0 且 [n1+1] == 0x0b，n1 = int(c[0],16)；
- DiamWall：513/517 状态，或 HTML <title> 含 diamwall（窄检测，避免误伤正文）。
"""

from __future__ import annotations

import hashlib
import re
from typing import Optional, Tuple

from . import config

# 参考 challenge.go challengeRe
_CHALLENGE_RE = re.compile(r"'([0-9A-Fa-f]{40})','c_token='")

# 参考 client.go diamWallTitleRe：只认 <title> 里的 diamwall。
_DIAMWALL_TITLE_RE = re.compile(r"<title[^>]*>[^<]*diamwall[^<]*</title>", re.IGNORECASE | re.DOTALL)

# 挑战预算必须精确匹配参考项目：探测结果决定可用域名，10 次是实测需要的。
_CHALLENGE_MAX_ITERATIONS = 10_000_000


def is_challenge_page(html: str) -> bool:
    """参考 client.go isChallengePage：短页面 + 挑战特征串。"""
    if not html:
        return False
    return len(html) < 20000 and _CHALLENGE_RE.search(html) is not None


def find_challenge_string(html: str) -> Optional[str]:
    match = _CHALLENGE_RE.search(html or "")
    return match.group(1) if match else None


def solve_challenge(html: str, max_iterations: int = _CHALLENGE_MAX_ITERATIONS) -> Tuple[Optional[str], Optional[str]]:
    """返回 (c_token, error)。找不到挑战串或超出迭代预算时 c_token 为 None。"""
    challenge = find_challenge_string(html)
    if not challenge:
        return None, "页面中没有找到挑战串"
    try:
        index = int(challenge[0], 16)
    except ValueError:
        return None, "挑战串前缀不是十六进制"
    for i in range(max_iterations):
        digest = hashlib.sha1((challenge + str(i)).encode("ascii")).digest()
        if digest[index] == 0xB0 and index + 1 < len(digest) and digest[index + 1] == 0x0B:
            return challenge + str(i), None
    return None, "在 %d 次迭代内未找到挑战解" % max_iterations


def is_diamwall_status(status_code: int) -> bool:
    return status_code in config.DIAMWALL_STATUS


def is_html_body(content_type: str) -> bool:
    """Content-Type 缺失或不可解析时按 HTML 处理（与参考 isHTMLBody 一致）。"""
    if not content_type:
        return True
    media_type = content_type.split(";", 1)[0].strip().lower()
    return media_type in ("text/html", "application/xhtml+xml")


def is_bot_protection_response(status_code: int, content_type: str, body: bytes) -> bool:
    """参考 client.go isBotProtectionResponse：只认状态码或 HTML 标题。

    不扫描正文裸字符串，也不把 __diamwall cookie 当拦截证据（它是放行 cookie）。
    """
    if is_diamwall_status(status_code):
        return True
    if not is_html_body(content_type):
        return False
    if not body:
        return False
    head = body[:64 * 1024]
    try:
        text = head.decode("utf-8", errors="replace")
    except Exception:
        text = head.decode("latin-1", errors="replace")
    return _DIAMWALL_TITLE_RE.search(text) is not None


def is_login_page(html: str) -> bool:
    return bool(html) and config.LOGIN_PAGE_MARKER in html
