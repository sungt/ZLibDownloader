# -*- coding: utf-8 -*-
"""可选的 EPUBCheck 校验（v4.19）。

需要本机已装 Java 和 EPUBCheck（https://github.com/w3c/epubcheck/releases）。
查找顺序：界面/命令行指定的路径（epubcheck.jar、其所在文件夹，或 epubcheck 可执行文件）
→ 环境变量 EPUBCHECK_JAR → 程序目录下 epubcheck/ 或 epubcheck-*/ → Sigil 的 EpubCheck 插件目录
→ PATH 里的 epubcheck 命令。

远程资源（RSC-006 “不允许引用远程资源”、OPF-014 “应声明 remote-resources” 等）
降级为警告：正文里偶尔保留下载失败的远程图片，这类问题不影响本地阅读器打开。
"""

from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from typing import List, Optional

from .config import HERE

REMOTE_CODES = {"RSC-006", "RSC-006b", "RSC-031"}
SEVERITY_ORDER = {"FATAL": 0, "ERROR": 1, "WARNING": 2, "USAGE": 3, "INFO": 4}


@dataclass
class CheckMessage:
    code: str
    severity: str           # FATAL / ERROR / WARNING / USAGE / INFO（远程资源已降为 WARNING）
    message: str
    location: str = ""
    downgraded: bool = False

    def line(self) -> str:
        note = "（远程资源，已降为警告）" if self.downgraded else ""
        loc = (" %s" % self.location) if self.location else ""
        return "%s(%s)%s: %s%s" % (self.severity, self.code, loc, self.message, note)


@dataclass
class EpubcheckReport:
    ran: bool = False
    tool: str = ""                    # 实际使用的 epubcheck（路径/版本）
    version: str = ""
    error: str = ""                   # 无法运行时的原因
    messages: List[CheckMessage] = field(default_factory=list)

    def count(self, *severities: str) -> int:
        return sum(1 for m in self.messages if m.severity in severities)

    @property
    def errors(self) -> int:
        return self.count("FATAL", "ERROR")

    @property
    def warnings(self) -> int:
        return self.count("WARNING")

    def summary(self) -> str:
        if not self.ran:
            return "未运行：%s" % (self.error or "未知原因")
        remote = sum(1 for m in self.messages if m.downgraded)
        text = "%d 个错误 / %d 个警告" % (self.errors, self.warnings)
        if remote:
            text += "（其中 %d 个远程资源问题按警告计）" % remote
        return text

    def text_report(self, epub_path: str) -> str:
        head = ["EPUBCheck 报告", "文件：%s" % epub_path,
                "工具：%s %s" % (self.tool, self.version), "结果：%s" % self.summary(), ""]
        body = [m.line() for m in sorted(self.messages, key=lambda m: SEVERITY_ORDER.get(m.severity, 9))]
        return "\n".join(head + body) + "\n"


def _java() -> Optional[str]:
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        for name in ("java.exe", "java"):
            cand = os.path.join(java_home, "bin", name)
            if os.path.isfile(cand):
                return cand
    return shutil.which("java")


def _sigil_plugin_dirs() -> List[str]:
    dirs = []
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(os.path.join(local, "sigil-ebook", "sigil", "plugins"))
    home = os.path.expanduser("~")
    dirs.append(os.path.join(home, ".local", "share", "sigil-ebook", "sigil", "plugins"))
    dirs.append(os.path.join(home, "Library", "Application Support", "sigil-ebook", "sigil", "plugins"))
    return dirs


def _jar_in(folder: str) -> Optional[str]:
    if not folder or not os.path.isdir(folder):
        return None
    for pattern in ("epubcheck.jar", "*/epubcheck.jar", "*/*/epubcheck.jar"):
        hits = sorted(glob.glob(os.path.join(glob.escape(folder), pattern)), reverse=True)  # 版本号大的优先
        if hits:
            return hits[0]
    return None


def find_epubcheck(custom_path: str = "") -> Optional[List[str]]:
    """返回可直接 subprocess 运行的命令前缀；找不到返回 None。"""
    java = _java()
    custom = os.path.expandvars(os.path.expanduser(str(custom_path or "").strip().strip('"')))
    if custom:
        if os.path.isdir(custom):
            jar = _jar_in(custom)
            if jar and java:
                return [java, "-jar", jar]
        elif custom.lower().endswith(".jar"):
            if os.path.isfile(custom) and java:
                return [java, "-jar", custom]
        elif os.path.isfile(custom):
            return [custom]
        return None
    env_jar = os.environ.get("EPUBCHECK_JAR")
    if env_jar and os.path.isfile(env_jar) and java:
        return [java, "-jar", env_jar]
    if java:
        roots = [HERE, os.path.dirname(HERE)]
        if getattr(sys, "frozen", False):
            roots.insert(0, os.path.dirname(os.path.abspath(sys.executable)))
        for root in roots:
            for folder in [root] + sorted(glob.glob(os.path.join(glob.escape(root), "epubcheck*")), reverse=True):
                jar = _jar_in(folder)
                if jar:
                    return [java, "-jar", jar]
        for plugins in _sigil_plugin_dirs():
            for folder in sorted(glob.glob(os.path.join(glob.escape(plugins), "*")), reverse=True):
                if "epubcheck" in os.path.basename(folder).lower():
                    jar = _jar_in(folder)
                    if jar:
                        return [java, "-jar", jar]
    exe = shutil.which("epubcheck")
    return [exe] if exe else None


def _is_remote(code: str, message: str) -> bool:
    return code in REMOTE_CODES or "remote" in (message or "").lower()


def parse_json_report(data: dict) -> EpubcheckReport:
    report = EpubcheckReport(ran=True)
    checker = data.get("checker") or {}
    report.version = str(checker.get("checkerVersion") or "")
    for msg in data.get("messages") or []:
        code = str(msg.get("ID") or "")
        severity = str(msg.get("severity") or "ERROR").upper()
        text = str(msg.get("message") or "")
        locs = msg.get("locations") or []
        loc = ""
        if locs:
            first = locs[0]
            loc = str(first.get("path") or "")
            line = first.get("line")
            if isinstance(line, int) and line > 0:
                loc += "(%d)" % line
            if len(locs) > 1:
                loc += " 等 %d 处" % len(locs)
        downgraded = severity in ("ERROR", "FATAL") and _is_remote(code, text)
        report.messages.append(CheckMessage(code, "WARNING" if downgraded else severity, text, loc, downgraded))
    return report


_TEXT_LINE_RE = re.compile(r"^(FATAL|ERROR|WARNING|USAGE|INFO)\(([A-Z]{3}-\d{3}[a-z]?)\):\s*(?:(.+?\(\d+,\d+\)|[^:]+?):\s*)?(.*)$")


def parse_text_output(output: str) -> EpubcheckReport:
    """兜底：没有 JSON 时解析控制台输出 “ERROR(RSC-006): 文件(行,列): 说明”。"""
    report = EpubcheckReport(ran=True)
    for raw in (output or "").splitlines():
        m = _TEXT_LINE_RE.match(raw.strip())
        if not m:
            continue
        severity, code, loc, text = m.group(1), m.group(2), (m.group(3) or "").strip(), m.group(4)
        downgraded = severity in ("ERROR", "FATAL") and _is_remote(code, text)
        report.messages.append(CheckMessage(code, "WARNING" if downgraded else severity, text, loc, downgraded))
    return report


def run_epubcheck(epub_path: str, custom_path: str = "", timeout: float = 300) -> EpubcheckReport:
    cmd = find_epubcheck(custom_path)
    if not cmd:
        if custom_path:
            why = "指定的 epubcheck 路径不可用（%s）" % custom_path
            if str(custom_path).lower().endswith(".jar") or os.path.isdir(str(custom_path)):
                why += "，或本机没有 Java"
            return EpubcheckReport(error=why)
        return EpubcheckReport(error="未找到 epubcheck。请安装 Java，并下载 EPUBCheck 解压到程序目录的 "
                                     "epubcheck 文件夹，或在高级设置里指定 epubcheck.jar 的位置")
    if not os.path.isfile(epub_path):
        return EpubcheckReport(error="EPUB 文件不存在：%s" % epub_path, tool=cmd[-1])
    # 把 EPUB 复制到临时文件夹、用纯 ASCII 的相对文件名调用：Windows 上 java.exe 按 ANSI 代码页接收参数，
    # 书名里的 •、™、韩文、emoji 等会变成 ?；经 .bat 包装时书名里的 & % 还会被 cmd.exe 解释。
    work = tempfile.mkdtemp(prefix="weread-epubcheck-")
    try:
        shutil.copyfile(epub_path, os.path.join(work, "book.epub"))
        # 打包成无控制台 exe 时：不弹黑框（CREATE_NO_WINDOW），stdin 显式给 DEVNULL（否则可能报句柄无效）
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            proc = subprocess.run(cmd + ["book.epub", "--locale", "en", "--json", "report.json"],
                                  cwd=work, capture_output=True, stdin=subprocess.DEVNULL,
                                  timeout=timeout, **kwargs)
        except subprocess.TimeoutExpired:
            return EpubcheckReport(error="epubcheck 运行超时（%d 秒）" % timeout, tool=cmd[-1])
        except OSError as exc:
            return EpubcheckReport(error="无法启动 epubcheck：%s" % exc, tool=cmd[-1])
        output = (proc.stdout or b"").decode("utf-8", "replace") + (proc.stderr or b"").decode("utf-8", "replace")
        report: Optional[EpubcheckReport] = None
        json_path = os.path.join(work, "report.json")
        try:
            if os.path.isfile(json_path) and os.path.getsize(json_path) > 0:
                with open(json_path, encoding="utf-8") as fp:
                    report = parse_json_report(json.load(fp))
        except (OSError, ValueError):
            report = None
        if report is None:
            report = parse_text_output(output)
        # 非 0 退出却没有任何错误信息 = 根本没检查成（找不到文件、jar 损坏、Java 版本不对……），不能当作“通过”
        raw_errors = sum(1 for m in report.messages if m.severity in ("FATAL", "ERROR") or m.downgraded)
        if proc.returncode != 0 and raw_errors == 0:
            tail = [ln.strip() for ln in output.splitlines()
                    if ln.strip() and "JAVA_TOOL_OPTIONS" not in ln][-2:]
            return EpubcheckReport(error="epubcheck 未能完成检查（退出码 %s）%s"
                                         % (proc.returncode, ("：" + " / ".join(tail)[:200]) if tail else ""),
                                   tool=cmd[-1])
        report.tool = cmd[-1]
        return report
    finally:
        shutil.rmtree(work, ignore_errors=True)
