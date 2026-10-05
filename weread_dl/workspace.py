# -*- coding: utf-8 -*-
"""断点续传工作区 .resume-<bookId>：章节文件 + checkpoint（SHA256 + 正文完整性）。"""

from __future__ import annotations

import hashlib
import os
import tempfile
from typing import Dict

from .errors import ChapterError
from .postprocess import _normalize_visible_text, chapter_body_quality
from .protocol import md5_hex

from typing import TYPE_CHECKING
if TYPE_CHECKING:  # 仅用于类型注解，避免循环导入
    from .reader import Chapter

# ══════════════════════════════════════════════════════════════════════
# 6. 断点续传工作区
#    <outdir>/.resume/
#      ├── text/chapter-001.xhtml          原始章节（图片 URL 已重写；v4.19 起脚注保持原样，打包时按预设转换）
#      ├── checkpoints/chapter-001.xhtml.meta   uid / length / sha256 / css
#      ├── images/                          全部图片
#      ├── styles/<hash>.css                v4.19：各章 CSS，按内容去重（meta 里 css=<hash> 指向）
#      └── style.css                        v4.18 及以前：整本书只存一份 CSS（旧工作区兜底用）
# ══════════════════════════════════════════════════════════════════════
class Workspace:
    def __init__(self, root: str) -> None:
        self.root = root
        self.text_dir = os.path.join(root, "text")
        self.ckpt_dir = os.path.join(root, "checkpoints")
        self.images_dir = os.path.join(root, "images")
        self.css_path = os.path.join(root, "style.css")
        self.styles_dir = os.path.join(root, "styles")
        for d in (self.text_dir, self.ckpt_dir, self.images_dir, self.styles_dir):
            os.makedirs(d, exist_ok=True)
        self.src_map: Dict[str, str] = {}
        self.written: Dict[str, str] = {}
        # 已有图片重建 src_map（供恢复时继续重写 URL）
        for name in os.listdir(self.images_dir):
            if name.endswith(".part"):        # 上次写到一半的图片：丢弃，需要时会重新下载
                try:
                    os.remove(os.path.join(self.images_dir, name))
                except OSError:
                    pass
                continue
            stem = os.path.splitext(name)[0]
            self.src_map[stem] = "../images/" + name
            self.src_map[name] = "../images/" + name
            try:
                with open(os.path.join(self.images_dir, name), "rb") as fp:
                    self.written[name] = md5_hex(fp.read())
            except OSError:
                pass

    @staticmethod
    def fname(index: int) -> str:
        return "chapter-%03d.xhtml" % index

    def chapter_path(self, index: int) -> str:
        return os.path.join(self.text_dir, self.fname(index))

    def meta_path(self, index: int) -> str:
        return os.path.join(self.ckpt_dir, self.fname(index) + ".meta")

    def save_chapter(self, index: int, chapter: Chapter, xhtml: str, css_key: str = "") -> None:
        data = xhtml.encode("utf-8")
        ok, visible, expected, reason = chapter_body_quality(chapter, xhtml)
        if not ok:
            raise ChapterError("拒绝保存疑似残缺章节：%s" % reason)
        with open(self.chapter_path(index), "wb") as fp:
            fp.write(data)
        with open(self.meta_path(index), "w", encoding="utf-8") as fp:
            fp.write("uid=%s\nlength=%d\nsha256=%s\nvisible=%d\nexpected=%d\nextractor=multi-body-v2\n"
                     "body=raw\ncss=%s\n" % (
                         chapter.uid, len(data), hashlib.sha256(data).hexdigest(), visible, expected, css_key))

    def _meta(self, index: int) -> Dict[str, str]:
        try:
            with open(self.meta_path(index), encoding="utf-8") as fp:
                return dict(line.split("=", 1) for line in fp.read().splitlines() if "=" in line)
        except (OSError, ValueError):
            return {}

    # ── v4.19：逐章 CSS（按内容去重）──
    def save_chapter_css(self, css: str) -> str:
        """保存一份章节 CSS，返回内容键；相同内容只存一次。"""
        if not css:
            return ""
        key = hashlib.sha256(css.encode("utf-8")).hexdigest()[:16]
        path = os.path.join(self.styles_dir, key + ".css")
        if not os.path.isfile(path):
            # 唯一临时文件 + 原子替换：并发章节同时保存同一份 CSS 时互不干扰
            fd, tmp = tempfile.mkstemp(prefix=key + "-", suffix=".tmp", dir=self.styles_dir)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fp:
                    fp.write(css)
                os.replace(tmp, path)
            except OSError:
                if not os.path.isfile(path):   # 别的线程已写好同一份就算成功
                    raise
            finally:
                if os.path.exists(tmp):
                    try:
                        os.remove(tmp)
                    except OSError:
                        pass
        return key

    def chapter_css_key(self, index: int) -> str:
        key = self._meta(index).get("css", "").strip()
        return key if key and os.path.isfile(os.path.join(self.styles_dir, key + ".css")) else ""

    def load_chapter_css(self, key: str) -> str:
        try:
            with open(os.path.join(self.styles_dir, key + ".css"), encoding="utf-8") as fp:
                return fp.read()
        except OSError:
            return ""

    def chapter_valid(self, index: int, chapter: Chapter) -> bool:
        """存在 ≠ 完整：哈希正确之外，还必须通过正文语义完整性校验。

        这会自动淘汰旧版已经缓存的“只有标题”章节，因此升级后无需手工删除
        .resume，也无需为了这个问题强制 --fresh。
        """
        try:
            with open(self.meta_path(index), encoding="utf-8") as fp:
                meta = dict(line.split("=", 1) for line in fp.read().splitlines() if "=" in line)
            with open(self.chapter_path(index), "rb") as fp:
                data = fp.read()
            basic_ok = (
                meta.get("uid") == chapter.uid
                and int(meta.get("length", "-1")) == len(data)
                and meta.get("sha256") == hashlib.sha256(data).hexdigest()
            )
            if not basic_ok:
                return False
            text = data.decode("utf-8", "replace")

            # v2.5 兼容旧 checkpoint：大多数已完成正文无需重下；但若旧缓存本身
            # 很短/近似只有标题，则强制按“多 body 提取器”重新抓取一次，避免
            # v2.3/v2.4 把第一段标题壳永久缓存下来。
            if meta.get("extractor") != "multi-body-v2":
                vis = _normalize_visible_text(text)
                title = _normalize_visible_text(chapter.title or "")
                residual = vis.replace(title, "", 1) if title else vis
                expected = max(0, int(chapter.words or 0))
                suspicious_legacy = (
                    len(residual) <= 48
                    or (expected >= 300 and len(vis) < max(80, int(expected * 0.20)))
                )
                if suspicious_legacy:
                    return False

            ok, _visible, _expected, _reason = chapter_body_quality(chapter, text)
            return ok
        except (OSError, ValueError):
            return False

    def load_css(self) -> str:
        if os.path.isfile(self.css_path):
            with open(self.css_path, encoding="utf-8") as fp:
                return fp.read()
        return ""

    def save_css(self, css: str) -> None:
        with open(self.css_path, "w", encoding="utf-8") as fp:
            fp.write(css)
