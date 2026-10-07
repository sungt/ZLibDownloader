# -*- coding: utf-8 -*-
"""Z-Library 图书管理与下载工具 —— 内核包。

分层：config/models/errors/logs/netutil（基础）
      challenge/domains（反爬与域名）
      client/session（网络与会话）
      accounts/services/db（业务，后续阶段）
      gui（界面，绝不直接发 HTTP）
"""

from .config import APP_NAME, APP_VERSION

__all__ = ["APP_NAME", "APP_VERSION"]
