# -*- coding: utf-8 -*-
"""下载完成后的动作：加入 Calibre 书库，或运行用户自定义命令。

安全约定：
- 不经过命令行解释器（shell=False），书名里的 & | > " 等字符不会被当作命令；
- 每个占位符的值都作为一个完整参数加引号；模板里给占位符多写的引号会自动去掉，避免重复引号；
- 在独立线程中执行并有超时，命令卡住也不会阻塞下载队列。
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from typing import Dict, List, Tuple, Union

ACTIONS = {"none": "不执行", "calibre": "加入 Calibre 书库", "command": "运行自定义命令"}
PLACEHOLDERS = ("文件", "文件夹", "书名", "作者", "格式", "ID")
TIMEOUT = 300
_FIELD_RE = re.compile(r"\{([^{}]*)\}")
_CALIBRE_DEFAULTS = (r"C:\Program Files\Calibre2\calibredb.exe", r"C:\Program Files (x86)\Calibre2\calibredb.exe",
                     "/Applications/calibre.app/Contents/MacOS/calibredb")


def find_calibredb() -> str:
    found = shutil.which("calibredb")
    if found:
        return found
    for path in _CALIBRE_DEFAULTS:
        if os.path.isfile(path):
            return path
    return ""


def validate_command(template: str) -> str:
    template = str(template or "").strip()
    if not template:
        raise ValueError("请填写下载完成后要运行的命令")
    unknown = [name for name in _FIELD_RE.findall(template) if name not in PLACEHOLDERS]
    if unknown:
        raise ValueError("命令含未知占位符：%s；可用：%s" % (
            "、".join("{%s}" % n for n in unknown), "、".join("{%s}" % n for n in PLACEHOLDERS)))
    if "{文件}" not in template and "{文件夹}" not in template:
        raise ValueError("命令需要包含 {文件} 或 {文件夹}，否则不知道处理哪本书")
    return template


def values_for(task, path: str) -> Dict[str, str]:
    return {"文件": os.path.abspath(path), "文件夹": os.path.dirname(os.path.abspath(path)),
            "书名": str(getattr(task, "title", "") or ""), "作者": str(getattr(task, "author", "") or ""),
            "格式": os.path.splitext(path)[1].lstrip(".").upper(), "ID": str(getattr(task, "book_id", "") or "")}


def render_command(template: str, values: Dict[str, str], *, windows: bool = os.name == "nt") -> Union[str, List[str]]:
    """Windows 返回命令行字符串（交给 CreateProcess 解析）；其它系统返回参数列表。"""
    template = validate_command(template)
    # "{文件}" 这类用户自己加的引号去掉，统一由我们按平台规则加引号
    template = re.sub(r"([\"'])\{(%s)\}\1" % "|".join(PLACEHOLDERS), r"{\2}", template)
    quote = (lambda value: subprocess.list2cmdline([value])) if windows else shlex.quote
    line = _FIELD_RE.sub(lambda m: quote(values.get(m.group(1), "")), template)
    return line if windows else shlex.split(line)


def build(settings, task, path: str) -> Tuple[Union[str, List[str], None], str]:
    action = getattr(settings, "after_download_action", "none")
    if action == "calibre":
        calibredb = find_calibredb()
        if not calibredb:
            raise FileNotFoundError("未找到 calibredb：请安装 Calibre，或改用自定义命令")
        args = [calibredb, "add", os.path.abspath(path)]
        library = str(getattr(settings, "calibre_library", "") or "").strip()
        if library:
            args += ["--library-path", library]
        return args, "加入 Calibre"
    if action == "command":
        return render_command(getattr(settings, "after_download_command", ""), values_for(task, path)), "自定义命令"
    return None, ""


def run(settings, task, path: str, *, timeout: int = TIMEOUT) -> Tuple[bool, str]:
    """执行下载后动作；返回（是否成功, 说明）。未设置动作时返回 (True, "")。"""
    try:
        command, label = build(settings, task, path)
    except (ValueError, FileNotFoundError) as exc:
        return False, str(exc)
    if command is None:
        return True, ""
    flags = 0x08000000 if os.name == "nt" else 0   # CREATE_NO_WINDOW：不弹出黑色命令行窗口
    try:
        completed = subprocess.run(command, shell=False, capture_output=True, timeout=timeout,
                                   creationflags=flags, cwd=os.path.dirname(os.path.abspath(path)))
    except subprocess.TimeoutExpired:
        return False, "%s超过 %d 秒未结束，已放弃等待" % (label, timeout)
    except OSError as exc:
        return False, "%s无法启动：%s" % (label, exc)
    output = (completed.stderr or completed.stdout or b"")
    text = _decode(output).strip().splitlines()
    tail = text[-1][:200] if text else ""
    if completed.returncode != 0:
        return False, "%s失败（退出码 %d）%s" % (label, completed.returncode, "：" + tail if tail else "")
    return True, "%s完成%s" % (label, "：" + tail if tail else "")


def _decode(data: bytes) -> str:
    for encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")
