# -*- coding: utf-8 -*-
"""错误分类（网络/限流/登录/权限/解析/章节/打包），供日志与 GUI 展示。"""

from __future__ import annotations


class WeReadError(RuntimeError):
    """可向用户说明的微信读书下载器错误基类。"""
    category = "程序错误"


class NetworkError(WeReadError):
    category = "网络错误"


class RateLimitError(NetworkError):
    category = "请求受限"


class AuthError(WeReadError):
    category = "登录状态失效"


class PermissionDeniedError(WeReadError):
    category = "无阅读权限"


class LockedChapterError(PermissionDeniedError):
    """服务器只返回了试读片段（纯文本、约 200 字、以“...”结尾），说明当前会话无此章阅读权限。

    重试不会改变结果：要么 Cookie 未登录（游客），要么账号未购买/会员卡不覆盖，要么书已下架。
    """

    def __init__(self, message: str, preview_chars: int = 0) -> None:
        super().__init__(message)
        self.preview_chars = preview_chars


class ParseError(WeReadError):
    category = "页面/接口解析异常"


class SearchServiceError(WeReadError):
    category = "微信读书搜索异常"


class ApiError(WeReadError):
    category = "微信读书接口错误"


class ChapterError(WeReadError):
    category = "章节下载异常"


class EpubBuildError(WeReadError):
    category = "EPUB 打包异常"


def _error_summary(exc: BaseException) -> str:
    """把内部异常转换成适合日志/GUI 展示的稳定分类。"""
    category = getattr(exc, "category", "程序内部错误")
    msg = str(exc).strip() or exc.__class__.__name__
    return "%s：%s" % (category, msg)
