# -*- coding: utf-8 -*-
"""Z-Library 内核测试包（不联网）。

非 Windows 环境的测试垫片（只在测试进程内生效，不改变程序本身的安全行为）：
- os.startfile 不存在时补一个空函数，使 mock.patch("os.startfile") 可用；
- 会话加密依赖 Windows DPAPI，测试中改用可逆变换，让账户/队列相关用例也能在其它系统执行。
"""
import os

if not hasattr(os, "startfile"):
    os.startfile = lambda *args, **kwargs: None  # type: ignore[attr-defined]

if os.name != "nt":
    from zlib_dl import secrets as _secrets

    _secrets._crypt = lambda data, decrypt=False: bytes(byte ^ 0x5A for byte in data)
