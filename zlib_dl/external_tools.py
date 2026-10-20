# -*- coding: utf-8 -*-
"""书库“外部工具”：把选中的本地文件交给 Sigil 等程序、复制到工作目录，或运行自定义脚本。

工具保存在 settings.external_tools，每项：
    {"name": "用 Sigil 编辑", "kind": "program", "path": "C:/…/Sigil.exe", "args": "\"{file}\"", "formats": "epub"}
    {"name": "复制到工作目录", "kind": "copy", "path": "E:/Ebook/工作区", "formats": ""}
- kind=program：path 是程序或脚本（.exe/.bat/.cmd/.py/.ps1），args 按空格分词后逐个替换占位符，
  不经过 shell，路径里有空格也不会拆开；占位符 {file} {dir} {name} {stem} {ext}。
- kind=copy：把文件复制到 path 目录，重名时自动加“ (2)”。
- formats：逗号分隔的扩展名（空 = 全部格式），不符合的文件不交给该工具。
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

KINDS = {"program": "运行程序 / 脚本", "copy": "复制到目录"}
MAX_TOOLS = 20
PLACEHOLDERS = ("{file}", "{dir}", "{name}", "{stem}", "{ext}")
SIGIL_CANDIDATES = (r"C:\Program Files\Sigil-Ebook\Sigil\Sigil.exe", r"C:\Program Files\Sigil\Sigil.exe",
                    r"C:\Program Files (x86)\Sigil\Sigil.exe")


def normalize_tool(raw: Any) -> Optional[Dict[str, str]]:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()[:40]
    kind = str(raw.get("kind") or "program")
    path = str(raw.get("path") or "").strip()
    if not name or not path or kind not in KINDS:
        return None
    args = str(raw.get("args") if raw.get("args") is not None else '"{file}"').strip()
    formats = ",".join(part.strip().lstrip(".").lower() for part in str(raw.get("formats") or "").split(",") if part.strip())
    return {"name": name, "kind": kind, "path": path, "args": args if kind == "program" else "", "formats": formats}


def normalize_tools(raw: Any) -> List[Dict[str, str]]:
    tools, names = [], set()
    for item in raw if isinstance(raw, list) else []:
        tool = normalize_tool(item)
        if tool is None or tool["name"] in names:
            continue
        names.add(tool["name"])
        tools.append(tool)
    return tools[:MAX_TOOLS]


def accepts(tool: Dict[str, str], path: str) -> bool:
    formats = [f for f in str(tool.get("formats") or "").split(",") if f]
    return not formats or os.path.splitext(path)[1].lstrip(".").lower() in formats


def _fill(token: str, path: str) -> str:
    folder, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    return (token.replace("{file}", path).replace("{dir}", folder).replace("{name}", name)
            .replace("{stem}", stem).replace("{ext}", ext.lstrip(".")))


def build_command(tool: Dict[str, str], path: str) -> List[str]:
    """把工具与文件组合成参数列表（不经过 shell）。"""
    program = tool["path"]
    # posix=False：Windows 路径里的反斜杠不当转义符；分词后去掉两端引号
    try:
        tokens = shlex.split(tool.get("args") or "", posix=False)
    except ValueError:
        tokens = (tool.get("args") or "").split()
    tokens = [token[1:-1] if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'" else token
              for token in tokens]
    args = [_fill(token, path) for token in tokens]
    if not any(any(mark in token for mark in PLACEHOLDERS) for token in tokens):
        args.append(path)   # 没写占位符：文件路径放在最后
    lower = program.lower()
    if lower.endswith(".py"):
        return ["pyw" if os.name == "nt" else sys.executable or "python3", program, *args]
    if lower.endswith(".ps1"):
        return ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", program, *args]
    if lower.endswith((".bat", ".cmd")):
        return ["cmd", "/c", program, *args]
    return [program, *args]


def _unique_target(folder: str, name: str) -> str:
    target = os.path.join(folder, name)
    stem, ext = os.path.splitext(name)
    index = 2
    while os.path.exists(target):
        target = os.path.join(folder, "%s (%d)%s" % (stem, index, ext))
        index += 1
    return target


def run_tool(tool: Dict[str, str], paths: Sequence[str], *, popen=None) -> Tuple[bool, str]:
    """对选中的文件执行工具；返回（是否全部成功，给用户看的说明）。"""
    files = [path for path in paths if path and os.path.isfile(path)]
    usable = [path for path in files if accepts(tool, path)]
    if not files:
        return False, "所选书目没有可用的本地文件"
    if not usable:
        return False, "「%s」只处理 %s 格式，所选文件都不符合" % (tool["name"], tool["formats"].upper())
    skipped = len(files) - len(usable)
    if tool["kind"] == "copy":
        folder = tool["path"]
        try:
            os.makedirs(folder, exist_ok=True)
            for path in usable:
                shutil.copy2(path, _unique_target(folder, os.path.basename(path)))
        except OSError as exc:
            return False, "复制到 %s 失败：%s" % (folder, exc)
        message = "已复制 %d 个文件到 %s" % (len(usable), folder)
    else:
        if not os.path.isfile(tool["path"]):
            return False, "找不到「%s」的程序：%s" % (tool["name"], tool["path"])
        popen = popen or subprocess.Popen
        try:
            for path in usable:
                popen(build_command(tool, path), cwd=os.path.dirname(path) or None)
        except OSError as exc:
            return False, "启动「%s」失败：%s" % (tool["name"], exc)
        message = "已用「%s」打开 %d 个文件" % (tool["name"], len(usable))
    if skipped:
        message += "（%d 个格式不符已跳过）" % skipped
    return True, message


def find_sigil() -> str:
    for path in SIGIL_CANDIDATES:
        if os.path.isfile(path):
            return path
    return ""


def presets() -> List[Dict[str, str]]:
    """管理对话框里的“快速添加”模板。"""
    return [
        {"name": "用 Sigil 编辑", "kind": "program", "path": find_sigil(), "args": '"{file}"', "formats": "epub"},
        {"name": "复制到工作目录", "kind": "copy", "path": "", "args": "", "formats": ""},
        {"name": "自定义脚本", "kind": "program", "path": "", "args": '"{file}"', "formats": ""},
    ]
