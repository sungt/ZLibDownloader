# -*- coding: utf-8 -*-
"""Z-Library 内核测试包（不联网）。

非 Windows 环境的测试垫片（只在测试进程内生效，不改变程序本身的安全行为）：
- os.startfile 不存在时补一个空函数，使 mock.patch("os.startfile") 可用；
- 会话加密依赖 Windows DPAPI，测试中改用可逆变换，让账户/队列相关用例也能在其它系统执行。
"""
import os

if not hasattr(os, "startfile"):
    os.startfile = lambda *args, **kwargs: None  # type: ignore[attr-defined]

# 测试窗口不抢前台焦点（Windows）：GUI 用例会创建大量 Tk 窗口，默认让它们不激活；
# 需要肉眼看界面时设 ZLIB_TEST_FOREGROUND=1。失败不影响测试本身，见 desktop.py。
try:
    from . import desktop as _desktop

    _desktop.install()
except Exception:  # noqa: BLE001 - 桌面优化不可用时照常跑测试
    pass

if os.name != "nt":
    from zlib_dl import secrets as _secrets

    _secrets._crypt = lambda data, decrypt=False: bytes(byte ^ 0x5A for byte in data)

# 网络守卫：ZLibrary 测试一律离线。任何连接外部地址的尝试立即报错，并指明该用 fake_http 模拟。
# （曾有用例在 Windows 上真的联网：本机没网时通过、有网时行为不同；守卫让两边结果一致。）
import socket as _socket

_real_connect = _socket.socket.connect
_real_connect_ex = _socket.socket.connect_ex


def _from_zlibrary() -> bool:
    """只管 ZLibrary 的代码：run_tests.py 会把微信读书工具的测试和本包放在同一进程里跑，不能影响它们。"""
    import sys
    frame = sys._getframe(2)
    while frame is not None:
        name = frame.f_globals.get("__name__", "")
        if name.startswith(("zlib_dl", "tests.zlib")):
            return True
        frame = frame.f_back
    return False


def _is_local(sock, address) -> bool:
    """只放行本机进程间通信（Unix 套接字）。localhost 也不放行：本机常开的代理（如 127.0.0.1:7890）会把请求转发到外网。"""
    return getattr(_socket, "AF_UNIX", None) is not None and sock.family == _socket.AF_UNIX


def _guarded_connect(self, address):
    if not _is_local(self, address) and _from_zlibrary():
        raise ConnectionRefusedError("测试不允许访问外部网络：%r（请用 tests/zlib/fake_http.py 模拟）" % (address,))
    return _real_connect(self, address)


def _guarded_connect_ex(self, address):
    if not _is_local(self, address) and _from_zlibrary():
        raise ConnectionRefusedError("测试不允许访问外部网络：%r（请用 tests/zlib/fake_http.py 模拟）" % (address,))
    return _real_connect_ex(self, address)


_socket.socket.connect = _guarded_connect
_socket.socket.connect_ex = _guarded_connect_ex
