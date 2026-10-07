"""Windows 当前用户 DPAPI 会话保护及诊断文本中的凭据脱敏。"""
from __future__ import annotations

import ctypes
import os
import re
from ctypes import wintypes


class SessionProtectionError(OSError):
    pass


def _crypt(data: bytes, *, decrypt=False) -> bytes:
    if os.name != "nt":
        raise SessionProtectionError("会话加密需要 Windows DPAPI，无法安全保存登录会话")

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    blob_pointer = ctypes.POINTER(Blob)
    function = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    function.argtypes = [blob_pointer, ctypes.c_void_p if decrypt else wintypes.LPCWSTR,
                        blob_pointer, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob_pointer]
    function.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    result = Blob()
    # 不设置 LOCAL_MACHINE；禁止系统提示窗，仅由当前用户解密。
    if not function(ctypes.byref(source), None if decrypt else "ZLibrary session",
                    None, None, None, 1, ctypes.byref(result)):
        code = ctypes.get_last_error()
        raise SessionProtectionError("Windows 会话%s失败（错误 %d），请在原 Windows 用户下重新登录" %
                                     ("解密" if decrypt else "加密", code))
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        kernel32.LocalFree(ctypes.cast(result.data, ctypes.c_void_p))


def protect(data: bytes) -> bytes:
    return _crypt(data)


def unprotect(data: bytes) -> bytes:
    return _crypt(data, decrypt=True)


def redact(text) -> str:
    text = str(text)
    text = re.sub(r"(?i)(https?://|socks5h?://)([^\s/]+@)", r"\1[凭据已隐藏]@", text)
    text = re.sub(r"(?i)([\"']?cookies?[\"']?\s*[:=]\s*)[^\r\n]+", r"\1[已隐藏]", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*)(?:bearer|basic)\s+[^\s,;]+", r"\1[已隐藏]", text)
    text = re.sub(r'''(?ix)(["']?(?:remix[_-]user(?:key|id)|password|passwd|cookie|(?:access[_-]|refresh[_-])?token|c_token|api[_-]?key|secret|signature|credential|x-amz-signature)["']?\s*[:=]\s*)
                     (?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s;,}&]+)''', r"\1[已隐藏]", text)
    return text
