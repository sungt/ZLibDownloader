# -*- coding: utf-8 -*-
"""测试替身：不联网、不需要 Cookie 的“假微信读书服务端”。

正文按真实协议编码（MD5 前缀分片 + 字符交换 + base64url），因此测试走的是
完整的 解码 → 后处理 → 打包 → 自检 流程，而不是把解码打桩跳过。
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from typing import Dict, List, Optional

from weread_dl import protocol

# 1x1 PNG
PNG_1x1 = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")


def encode_payload(text: str) -> str:
    """decode_encoded_payload 的精确逆运算（测试专用）。"""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")
    b64 = b64.replace("+", "-").replace("/", "_")
    # swap_positions 只依赖末尾几个字符和长度，交换不会触及末尾，故编码前后算出的位置一致。
    positions = protocol.swap_positions(b64)
    chars = list(b64)
    for i in range(1, len(positions), 2):
        for k in (0, 1):
            left = positions[i] + k
            right = positions[i - 1] + k
            chars[left], chars[right] = chars[right], chars[left]
    return "x" + "".join(chars)


def make_shards(text: str, parts: int = 3) -> List[str]:
    payload = encode_payload(text)
    size = max(1, len(payload) // parts + 1)
    pieces = [payload[i:i + size] for i in range(0, len(payload), size)]
    return [protocol.md5_hex(p).upper() + p for p in pieces]


class FakeChapter:
    def __init__(self, uid: int, title: str, body: str, words: Optional[int] = None, level: int = 1) -> None:
        self.uid, self.title, self.body, self.level = uid, title, body, level
        self.words = words if words is not None else max(1, len(body) // 2)


def default_chapters(n: int = 5) -> List[FakeChapter]:
    out = []
    for i in range(1, n + 1):
        text = "".join("<p>第%d章正文第%d段，内容充足。</p>" % (i, k) for k in range(30))
        out.append(FakeChapter(1000 + i, "第%d章" % i, "<h1>第%d章</h1>%s" % (i, text), words=400))
    return out


class FakeServer:
    """模拟 Reader 页、chapterInfos、e_0/e_1/e_2/e_3 分片与图片下载。"""

    def __init__(self, book_id: str = "695233", title: str = "测试书", author: str = "某人",
                 chapters: Optional[List[FakeChapter]] = None, css: Optional[str] = "p{text-indent:2em}") -> None:
        self.book_id, self.title, self.author = book_id, title, author
        self.chapters = chapters if chapters is not None else default_chapters()
        self.css = css
        self.css_from_call = 1           # 第几次 e_2 请求起才返回 CSS
        self.missing_psvts = None        # None / "once" / "always"
        self.fail_uids = set()           # 这些章节 e_0 一直返回 "{}"
        self.short_once_uids = set()     # 这些章节第一次只返回标题（模拟残缺响应）
        self.request_delay = 0.0
        self.calls: Dict[str, int] = {}
        self.max_concurrency = 0
        self._inflight = 0
        self.lock = threading.Lock()
        self._uid_by_e = {protocol.weread_e(str(c.uid)): c for c in self.chapters}
        self._served_short = set()
        # —— 权限模型（v4.17.1）——
        self.logged_in = True             # Reader 页 user.skey 是否有值
        self.member = True                # 账号是否有能覆盖本书的权限（购买/会员卡）
        self.locked_from = None           # 第几章（1 起）开始需要权限；None = 全书免费
        self.renew_logs_in = False        # 续期是否能把游客恢复为已登录
        self.book_flags = {}              # 写进 bookInfo 的 paid/free/soldout/maxFreeChapter
        self._pos = {c.uid: i for i, c in enumerate(self.chapters, 1)}

    def accessible(self, ch) -> bool:
        if self.locked_from is None or self._pos[ch.uid] < self.locked_from:
            return True
        return self.logged_in and self.member

    def _count(self, key: str) -> int:
        with self.lock:
            self.calls[key] = self.calls.get(key, 0) + 1
            return self.calls[key]

    # —— 供 FakeClient 调用 ——
    def reader_html(self, url: str = "") -> str:
        n = self._count("reader")
        info = {"bookId": self.book_id, "title": self.title, "author": self.author, "cover": ""}
        info.update(self.book_flags)
        reader = {"bookInfo": info}
        if not (self.missing_psvts == "always" or (self.missing_psvts == "once" and n == 1)):
            reader["psvts"] = "PSVTS"
        # 真实情况：无论是否登录，Reader/书架页面里的 user 字段都可能为空（2026-10 用户实测），
        # 登录状态只能靠需登录的接口判断。这里固定为空，防止代码重新依赖它。
        user = {"skey": "", "name": "", "avatar": "", "gender": 0}
        return "<script>window.__INITIAL_STATE__=%s;(function(){})</script>" % json.dumps({"user": user, "reader": reader})

    def chapter_infos(self, data=None) -> dict:
        self._count("chapterInfos")
        return {"data": [{"bookId": self.book_id, "book": {"title": self.title, "author": self.author},
                          "updated": [{"chapterUid": c.uid, "title": c.title, "level": c.level,
                                       "wordCount": c.words, "chapterIdx": i}
                                      for i, c in enumerate(self.chapters, 1)]}]}

    def shard(self, endpoint: str, params: dict) -> bytes:
        with self.lock:
            self._inflight += 1
            self.max_concurrency = max(self.max_concurrency, self._inflight)
        try:
            if self.request_delay:
                time.sleep(self.request_delay)
            self._count(endpoint)
            if endpoint == "e_2":
                n = self.calls["e_2"]
                if self.css is None or n < self.css_from_call:
                    return b"{}"
                return make_shards(self.css, 1)[0].encode()
            ch = self._uid_by_e[params["c"]]
            if ch.uid in self.fail_uids:
                return b"{}"
            if not self.accessible(ch):
                # 真实服务端行为：不报错，只返回约 200 字纯文本试读片段
                preview = (ch.title + "\n" + "无权限时服务器返回的试读文字。" * 12)[:190] + "..."
                return make_shards(preview, 3)[{"e_0": 0, "e_1": 1, "e_3": 2}[endpoint]].encode()
            body = ch.body
            if ch.uid in self.short_once_uids and ch.uid not in self._served_short:
                if endpoint == "e_3":
                    self._served_short.add(ch.uid)
                body = "<h1>%s</h1>" % ch.title
            doc = "<html><head></head><body>%s</body></html>" % body
            shards = make_shards(doc, 3)
            return shards[{"e_0": 0, "e_1": 1, "e_3": 2}[endpoint]].encode()
        finally:
            with self.lock:
                self._inflight -= 1


class MultiBookServer:
    """多本书的假服务端：按 URL/参数里的书号路由到各自的 FakeServer（用于队列、插队测试）。

    记录每本书开始下载的顺序（.started）以检验队列调度。
    """

    def __init__(self, *servers: "FakeServer") -> None:
        self.servers = {s.book_id: s for s in servers}
        self._by_enc = {protocol.weread_e(s.book_id): s for s in servers}
        self.logged_in = True
        self.renew_logs_in = False
        self.started: List[str] = []
        self.lock = threading.Lock()

    def _count(self, key: str) -> int:
        return 0

    def _by_url(self, url: str) -> "FakeServer":
        for enc, srv in self._by_enc.items():
            if "/web/reader/" + enc in url:
                return srv
        return next(iter(self.servers.values()))

    def reader_html(self, url: str = "") -> str:
        return self._by_url(url).reader_html(url)

    def chapter_infos(self, data=None) -> dict:
        bid = str((data or {}).get("bookIds", [""])[0])
        with self.lock:
            self.started.append(bid)
        srv = self.servers.get(bid)
        if srv is None:
            return {"data": []}
        return srv.chapter_infos(data)

    def shard(self, endpoint: str, params: dict) -> bytes:
        return self._by_enc[params["b"]].shard(endpoint, params)


class FakeClient:
    """替换 WeReadClient：接口一致，数据来自 FakeServer。"""
    server: FakeServer = None  # 由 install() 设置

    def __init__(self, cookie_file=None, cookie_string=None, save_cookies=None) -> None:
        self.srv = FakeClient.server
        self.cookie_jar = []

    def renew(self, *a, **k) -> bool:
        self.srv._count("renew")
        if self.srv.renew_logs_in:
            self.srv.logged_in = True
            return True
        self.last_renew_result = {"succ": 0, "errCode": -2012, "errMsg": "登录超时"} if not self.srv.logged_in else {"succ": 1}
        return self.srv.logged_in

    def persist_cookies(self) -> None:
        pass

    def get_text(self, url, *, referer="") -> str:
        return self.srv.reader_html(url)

    def post_json(self, url, data, *, referer="") -> dict:
        if url.endswith("/chapterInfos"):
            return self.srv.chapter_infos(data)
        if url.endswith("/renewal"):
            return {"succ": 1}
        raise AssertionError("unexpected post_json %s" % url)

    def request(self, url, *, method="GET", data=None, referer="", accept="", max_bytes=None) -> bytes:
        from weread_dl.control import check_cancel
        check_cancel()
        tail = url.rsplit("/", 1)[-1]
        if "/web/user?" in url or "/web/book/getProgress?" in url:
            self.srv._count("login_probe")
            if self.srv.logged_in:
                return json.dumps({"userVid": 12345880, "name": "读者"} if "/web/user?" in url
                                  else {"bookId": "695233", "book": {}}).encode()
            return json.dumps({"errCode": -2010, "errMsg": "用户不存在"}).encode()
        if tail in ("e_0", "e_1", "e_2", "e_3"):
            return self.srv.shard(tail, data or {})
        if tail.endswith((".png", ".jpg")):
            self.srv._count("image")
            return PNG_1x1
        raise AssertionError("unexpected request %s" % url)


class TempEnvTestCase(unittest.TestCase):
    """每个测试使用独立的临时配置目录与输出目录；安装假服务端。"""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="weread-test-")
        self._env = {k: os.environ.get(k) for k in ("APPDATA", "XDG_CONFIG_HOME")}
        os.environ["APPDATA"] = os.environ["XDG_CONFIG_HOME"] = os.path.join(self.tmp, "config")
        self.out = os.path.join(self.tmp, "out")
        self.cookie = os.path.join(self.tmp, "cookies.txt")
        with open(self.cookie, "w") as fp:
            fp.write("# Netscape HTTP Cookie File\n")
        self._patches = []

    def patch(self, obj, name, value) -> None:
        self._patches.append((obj, name, getattr(obj, name)))
        setattr(obj, name, value)

    def install_server(self, server: FakeServer) -> FakeServer:
        import weread_dl.downloader as DL
        FakeClient.server = server
        self.patch(DL, "WeReadClient", FakeClient)
        # 章节重试之间的等待在测试里缩短（仍保留停止检查）
        from weread_dl.control import check_cancel
        self.patch(DL, "interruptible_sleep", lambda s: check_cancel())
        return server

    def tearDown(self) -> None:
        for obj, name, value in reversed(self._patches):
            setattr(obj, name, value)
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        shutil.rmtree(self.tmp, ignore_errors=True)

    def config(self, **kw):
        from weread_dl.downloader import DownloadConfig
        base = dict(book=FakeClient.server.book_id if FakeClient.server else "695233",
                    cookie_file=self.cookie, out_root=self.out, sleep=0, chapter_sleep=0, no_renew=True)
        base.update(kw)
        return DownloadConfig(**base)
