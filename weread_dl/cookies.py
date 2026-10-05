# -*- coding: utf-8 -*-
"""Cookie 文件的存放位置、迁移与登录状态检查。

存放位置（v4.18 起）：用户配置目录（Windows：%APPDATA%\\WeReadDownloader\\weread.qq.com_cookies.txt）。
旧版放在程序目录里，打包/分享程序文件夹时会把登录凭据一起送出去；启动时自动迁移。

两种检查：
- inspect_cookie_file()：离线读取文件，判断账号（只显示 vid 尾号）、登录令牌 wr_skey 与
  续期令牌 wr_rt 的过期时间。不联网、不输出任何 Cookie 值。
- check_login_online()：续期一次后调用需登录的接口（/web/user、getProgress），
  由服务器判断当前 Cookie 是否已登录（游客返回 errCode -2010）。
"""

from __future__ import annotations

import http.cookiejar
import json
import os
import shutil
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from .config import HERE, ROOT
from .logs import log

COOKIE_FILENAME = "weread.qq.com_cookies.txt"


# ── 位置 ───────────────────────────────────────────────────────────────
def user_cookie_path() -> str:
    """推荐位置：与 settings.json 同目录（用户私有，不随程序文件夹分发）。"""
    from .storage import _settings_file_path
    return os.path.join(os.path.dirname(_settings_file_path()), COOKIE_FILENAME)


def _program_dirs() -> List[str]:
    from .storage import _program_dir
    dirs, seen = [], set()
    for d in (_program_dir(), HERE, os.path.dirname(HERE)):
        d = os.path.abspath(d)
        key = os.path.normcase(d)      # 只用于去重；返回值保留原大小写（Windows 上 normcase 会转小写）
        if key not in seen:
            seen.add(key)
            dirs.append(d)
    return dirs


def legacy_cookie_paths() -> List[str]:
    """旧版默认位置：程序目录及其上一级。"""
    return [os.path.join(d, COOKIE_FILENAME) for d in _program_dirs()]


def is_in_program_folder(path: str) -> bool:
    """Cookie 是否放在程序目录（或其子目录）里——那样分享程序时会泄露。"""
    if not path:
        return False
    p = os.path.normcase(os.path.abspath(path))
    from .storage import _program_dir
    roots = {os.path.normcase(os.path.abspath(d)) for d in (_program_dir(), HERE)}
    return any(p == r or p.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def default_cookie_path() -> str:
    """命令行/首次启动的默认 Cookie：优先用户目录；否则沿用找得到的旧位置。"""
    up = user_cookie_path()
    if os.path.isfile(up):
        return up
    for p in legacy_cookie_paths():
        if os.path.isfile(p):
            return p
    return up


def migrate_cookie_file(path: str) -> Tuple[str, str]:
    """若 Cookie 在程序目录里，移到用户目录。返回 (新路径, 给用户看的说明；未迁移时为空串)。

    - 用户目录已有文件且更新：保留用户目录那份，只移除程序目录里的旧文件；
    - 程序目录那份更新：覆盖用户目录；
    - 删除旧文件失败（只读、占用）：保留副本并提示手动删除。
    """
    if not path or not os.path.isfile(path) or not is_in_program_folder(path):
        return path, ""
    # 保留原文件名：程序目录里若有多个账号的 Cookie（不同文件名），迁移后互不覆盖。
    dest = os.path.join(os.path.dirname(user_cookie_path()), os.path.basename(path))
    if os.path.normcase(os.path.abspath(dest)) == os.path.normcase(os.path.abspath(path)):
        return path, ""
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if not os.path.isfile(dest) or os.path.getmtime(path) > os.path.getmtime(dest):
        shutil.copy2(path, dest)
    try:
        os.remove(path)
        note = "已把 Cookie 从程序文件夹移到用户目录：%s（分享程序文件夹不会再带上登录凭据）" % dest
    except OSError as exc:
        note = ("已把 Cookie 复制到用户目录：%s；但程序文件夹里的旧文件无法删除（%s），"
                "请手动删除 %s" % (dest, exc, path))
    return dest, note


# ── 离线检查 ────────────────────────────────────────────────────────────
@dataclass
class CookieStatus:
    path: str
    exists: bool = False
    readable: bool = False
    vid_tail: str = ""                 # 账号 vid 末 3 位（不显示完整 vid）
    nickname: str = ""                 # wr_name（URL 编码的昵称，可能为空）
    skey_expires: Optional[float] = None
    rt_expires: Optional[float] = None
    has_skey: bool = False
    has_rt: bool = False
    problems: List[str] = field(default_factory=list)

    @property
    def can_renew(self) -> bool:
        return self.has_rt and (self.rt_expires is None or self.rt_expires > time.time())

    @property
    def skey_valid(self) -> bool:
        return self.has_skey and (self.skey_expires is None or self.skey_expires > time.time())

    def summary(self) -> str:
        """一行状态，供界面显示。"""
        if not self.exists:
            return "未找到 Cookie 文件：请点“粘贴…”或“浏览…”导入"
        if not self.readable:
            return "Cookie 文件无法读取：" + "；".join(self.problems)
        who = "账号尾号 %s" % self.vid_tail if self.vid_tail else "缺少账号信息（wr_vid）"
        if self.nickname:
            who += "（%s）" % self.nickname
        if self.skey_valid:
            when = _fmt_time(self.skey_expires) if self.skey_expires else "会话期内"
            tok = "登录令牌有效（至 %s）" % when
        elif self.has_skey:
            tok = "登录令牌已过期（%s）" % _fmt_time(self.skey_expires)
        else:
            tok = "缺少登录令牌"
        if self.can_renew:
            rt = "可自动续期（续期令牌至 %s）" % (_fmt_date(self.rt_expires) if self.rt_expires else "会话期内")
        elif self.has_rt:
            rt = "续期令牌已过期，需重新导出 Cookie"
        else:
            rt = "缺少续期令牌，过期后需重新导出 Cookie"
        return "%s · %s · %s" % (who, tok, rt)


def _fmt_time(ts: Optional[float]) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(ts)) if ts else "?"


def _fmt_date(ts: Optional[float]) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "?"


def inspect_cookie_file(path: str) -> CookieStatus:
    st = CookieStatus(path=path or "")
    if not path or not os.path.isfile(path):
        return st
    st.exists = True
    jar = http.cookiejar.MozillaCookieJar()
    try:
        from .client import load_cookie_jar
        load_cookie_jar(jar, path)
    except Exception as exc:
        st.problems.append("不是有效的 Netscape Cookie 文件（%s）" % str(exc)[:80])
        return st
    st.readable = True
    by_name = {}
    for c in jar:
        if "weread.qq.com" in (c.domain or ""):
            by_name[c.name] = c
    vid = by_name.get("wr_vid")
    st.vid_tail = (vid.value[-3:] if vid and vid.value else "")
    name = by_name.get("wr_name")
    if name and name.value:
        st.nickname = urllib.parse.unquote(name.value)[:20]
    skey = by_name.get("wr_skey")
    if skey and skey.value:
        st.has_skey = True
        st.skey_expires = float(skey.expires) if skey.expires else None
    rt = by_name.get("wr_rt")
    if rt and rt.value:
        st.has_rt = True
        st.rt_expires = float(rt.expires) if rt.expires else None
    if not vid:
        st.problems.append("缺少 wr_vid")
    if not st.has_skey and not st.has_rt:
        st.problems.append("缺少 wr_skey 与 wr_rt，无法登录")
    return st


# ── 联网检查 ────────────────────────────────────────────────────────────
@dataclass
class LoginCheck:
    logged_in: Optional[bool]          # None = 无法判断（网络/页面结构变化）
    detail: str
    nickname: str = ""
    renewed: Optional[bool] = None


# 需登录才能调用的轻量接口：游客/登录失效时返回 errCode -2010“用户不存在”或 -2012“登录超时”，
# 已登录时正常返回数据（/web/user 还带昵称）。2026-10 实测。
LOGIN_ERRCODES = {-2010, -2012}
LOGIN_PROBE_BOOK_ID = "695233"


def api_login_state(client) -> LoginCheck:
    """用服务器自己的判断确认是否已登录（不依赖页面里的 user 字段）。"""
    vid = ""
    for c in getattr(client, "cookie_jar", None) or []:
        if getattr(c, "name", "") == "wr_vid" and getattr(c, "value", ""):
            vid = c.value
    probes = []
    if vid:
        probes.append(ROOT + "/web/user?userVid=" + urllib.parse.quote(vid))
    probes.append(ROOT + "/web/book/getProgress?bookId=" + LOGIN_PROBE_BOOK_ID)
    last = ""
    for url in probes:
        try:
            data = json.loads(client.request(url, referer=ROOT + "/").decode("utf-8", "replace"))
        except Exception as exc:
            last = str(exc)[:80]
            continue
        if not isinstance(data, dict):
            last = "返回格式异常"
            continue
        code = data.get("errCode", data.get("errcode"))
        if code in (None, 0, "0"):
            name = str(data.get("name") or "")
            return LoginCheck(True, "已登录" + ("：%s" % name if name else ""), name)
        try:
            code = int(code)
        except (TypeError, ValueError):
            pass
        msg = str(data.get("errMsg") or data.get("errmsg") or "")
        if code in LOGIN_ERRCODES:
            return LoginCheck(False, "未登录（服务器返回 errCode=%s %s）" % (code, msg))
        last = "errCode=%s %s" % (code, msg)
    return LoginCheck(None, "无法确认登录状态：%s" % (last or "网络错误"))


def check_login_online(path: str, client=None) -> LoginCheck:
    """续期一次，再调用需登录的接口确认登录状态。不下载任何书籍内容。"""
    from .client import WeReadClient
    if client is None:
        if not path or not os.path.isfile(path):
            return LoginCheck(None, "未找到 Cookie 文件")
        client = WeReadClient(path, None)
    renewed: Optional[bool] = None
    renew_note = ""
    try:
        renewed = bool(client.renew())
        if not renewed:
            info = getattr(client, "last_renew_result", None) or {}
            code = info.get("errCode", info.get("errcode"))
            if code is not None:
                renew_note = "；续期未成功 errCode=%s" % code
    except Exception as exc:
        renewed = False
        renew_note = "；续期出错：%s" % str(exc)[:60]
    res = api_login_state(client)
    res.renewed = renewed
    if res.logged_in is False:
        res.detail += renew_note + "——请重新导出或粘贴 Cookie"
    return res


def log_cookie_status(path: str) -> CookieStatus:
    st = inspect_cookie_file(path)
    log.info("  [cookie] %s" % st.summary())
    return st
