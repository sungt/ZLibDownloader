# -*- coding: utf-8 -*-
"""接入本机安装的 Amazon “Send to Kindle” 桌面应用，把已下载的电子书发到 Kindle。

Windows 版官方应用安装后提供 SendToKindle.exe。右键“发送到 Kindle”本质上是用
「-cmd send -launcher shellextension -file <路径>」调用它（可重复 -file）。
这里不经过 StkSendToHandler.exe：老版本 handler 内置扩展名白名单，曾把 EPUB
误判为“不支持”（只认 MOBI），直接调用主程序可绕开该缺陷。

未安装时 find_send_to_kindle() 返回空串，界面据此不显示“发送到 Kindle”菜单项；
调用失败只返回说明文字，不抛异常，由界面用提示条转达。
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from typing import Dict, Iterable, List, Sequence, Tuple

# Amazon 官方支持发送的格式（https://www.amazon.com/sendtokindle，2026-10 核对）。
SUPPORTED_FORMATS = ("EPUB", "PDF", "DOC", "DOCX", "TXT", "RTF", "HTM", "HTML",
                     "PNG", "GIF", "JPG", "JPEG", "BMP")
SUPPORTED_EXTENSIONS = frozenset(extension.lower() for extension in SUPPORTED_FORMATS)
# 官方一次最多 25 个文件；超过时拆成多次调用。
MAX_FILES_PER_SEND = 25
EXECUTABLE_NAME = "SendToKindle.exe"
IS_WINDOWS = os.name == "nt"
_cache: Dict[str, str] = {}


def file_extension(path: str) -> str:
    """文件扩展名（小写、不含点）；没有扩展名时返回空串。"""
    return os.path.splitext(str(path or ""))[1].lstrip(".").lower()


def supported_file(path: str) -> bool:
    """该文件是否属于 Send to Kindle 支持的格式。"""
    return file_extension(path) in SUPPORTED_EXTENSIONS


def supported_formats_text() -> str:
    """给用户看的支持格式列表，如 EPUB、PDF…。"""
    return "、".join(SUPPORTED_FORMATS)


def find_send_to_kindle(refresh: bool = False) -> str:
    """返回本机 SendToKindle.exe 的路径；未安装返回空串。结果按进程缓存。

    安装/卸载后想让程序重新探测时传 refresh=True（界面正常使用走缓存，
    避免每次右键都扫注册表）。
    """
    if refresh or "path" not in _cache:
        _cache["path"] = _locate()
    return _cache["path"] or ""


def _locate() -> str:
    for candidate in _standard_candidates():
        if os.path.isfile(candidate):
            return os.path.abspath(candidate)
    found = shutil.which(os.path.splitext(EXECUTABLE_NAME)[0])
    if found:
        return found
    return _registry_candidate()


def _standard_candidates() -> List[str]:
    """默认安装位置：Program Files (x86) 是官方安装器的默认目录。"""
    directories = []
    for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
        base = os.environ.get(variable)
        if base:
            directories.append(os.path.join(base, "Amazon", "SendToKindle"))
    return [os.path.join(directory, EXECUTABLE_NAME) for directory in directories]


def _registry_candidate() -> str:
    """从卸载注册表读取自定义安装目录（安装器允许改路径，默认目录可能不存在）。"""
    if not IS_WINDOWS:
        return ""
    try:
        import winreg
    except ImportError:  # 精简运行环境
        return ""
    locations = (
        (winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
    )
    for hive, subkey in locations:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                index = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, index)
                    except OSError:
                        break
                    index += 1
                    candidate = _candidate_from_uninstall_entry(winreg, key, name)
                    if candidate:
                        return candidate
        except OSError:
            continue
    return ""


def _candidate_from_uninstall_entry(winreg, parent, name: str) -> str:
    """检查一条卸载记录；DisplayName 含 Kindle 时从安装位置还原出 main exe。"""
    try:
        with winreg.OpenKey(parent, name) as entry:
            display = str(_registry_value(winreg, entry, "DisplayName") or "")
            if "kindle" not in display.lower():
                return ""
            for field in ("InstallLocation", "UninstallString"):
                value = _registry_value(winreg, entry, field)
                if value:
                    candidate = _exe_from_install_value(str(value))
                    if candidate:
                        return candidate
    except OSError:
        return ""
    return ""


def _registry_value(winreg, key, name: str):
    try:
        return winreg.QueryValueEx(key, name)[0]
    except OSError:
        return ""


def _exe_from_install_value(value: str) -> str:
    """把注册表里的安装目录或卸载程序路径还原成安装目录，再拼出主程序。

    常见取值：目录（InstallLocation）或带引号/带参数的 uninstall.exe（UninstallString）。
    """
    value = str(value or "").strip()
    if not value:
        return ""
    if value.startswith('"'):
        end = value.find('"', 1)
        executable = value[1:end] if end > 1 else value.strip('"')
    elif re.search(r"(?i)\.exe(?:\s|$)", value):
        executable = re.split(r"(?i)\.exe", value, maxsplit=1)[0] + ".exe"
    else:
        executable = ""
    directory = os.path.dirname(executable) if executable else value
    candidate = os.path.join(directory, EXECUTABLE_NAME)
    return candidate if directory and os.path.isfile(candidate) else ""


def send_to_kindle(paths: Iterable[str], *, executable: str = "") -> Tuple[bool, str]:
    """把本地文件交给 Send to Kindle 应用；返回（是否已启动, 说明）。

    只发送存在且格式受支持的文件；一次超过 25 个时按官方上限拆成多次。
    不等待应用退出：启动成功后由用户在应用窗口里确认发送。
    """
    executable = executable or find_send_to_kindle()
    files: List[str] = []
    skipped: List[str] = []
    missing = 0
    seen = set()
    for item in paths:
        path = os.path.abspath(os.path.expanduser(str(item or "").strip().strip('"')))
        if not path or path in seen:
            continue
        seen.add(path)
        if not os.path.isfile(path):
            missing += 1
            continue
        if not supported_file(path):
            skipped.append(os.path.basename(path))
            continue
        files.append(path)
    if not executable:
        return False, "未检测到本机安装的 Amazon Send to Kindle"
    if not files:
        if skipped:
            return False, "这些文件格式不受 Send to Kindle 支持（支持 %s）" % supported_formats_text()
        return False, "没有找到可发送的本地文件" if missing else "没有可发送的文件"
    chunks = _chunks(files, MAX_FILES_PER_SEND)
    try:
        for chunk in chunks:
            command = [executable, "-cmd", "send", "-launcher", "shellextension"]
            for path in chunk:
                command += ["-file", path]
            subprocess.Popen(command, close_fds=True)
    except OSError as exc:
        return False, "无法启动 Send to Kindle：%s" % exc
    message = "已交给 Send to Kindle 发送 %d 个文件" % len(files)
    if len(chunks) > 1:
        message += "（分 %d 次，每次最多 %d 个）" % (len(chunks), MAX_FILES_PER_SEND)
    if skipped:
        message += "；跳过 %d 个格式不受支持的文件" % len(skipped)
    if missing:
        message += "；跳过 %d 个已不存在的文件" % missing
    return True, message


def _chunks(items: Sequence[str], size: int) -> List[List[str]]:
    return [list(items[index:index + size]) for index in range(0, len(items), size)]
