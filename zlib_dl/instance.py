"""Windows 命名互斥体按用户数据目录隔离；第二次启动唤醒原窗口。"""
import ctypes
import hashlib
import os
import time
from ctypes import wintypes


class InstanceLock:
    def __init__(self, directory):
        self.directory = os.path.normcase(os.path.realpath(directory))
        os.makedirs(self.directory, exist_ok=True)
        self.signal = os.path.join(self.directory, '.activate-instance')
        self.handle = None
        self.acquired = False
        self._seen = 0

    def acquire(self):
        if os.name != 'nt':
            raise OSError('此分享版的单实例保护需要 Windows')
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel.CreateMutexW.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
        kernel.CreateMutexW.restype = wintypes.HANDLE
        name = 'Local\\ZLibrary-' + hashlib.sha256(self.directory.encode('utf-8')).hexdigest()
        handle = kernel.CreateMutexW(None, False, name)
        error = ctypes.get_last_error()
        if not handle:
            raise ctypes.WinError(error)
        if error == 183:
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel.CloseHandle(handle)
            with open(self.signal, 'w', encoding='ascii') as f:
                f.write(str(time.time_ns()))
            return False
        self.handle = handle
        self.acquired = True
        try:
            self._seen = os.stat(self.signal).st_mtime_ns
        except OSError:
            pass
        return True

    def poll_activation(self, root):
        try:
            stamp = os.stat(self.signal).st_mtime_ns
        except OSError:
            return
        if stamp != self._seen:
            self._seen = stamp
            root.deiconify()
            root.lift()
            root.focus_force()

    def close(self):
        if self.handle:
            kernel = ctypes.WinDLL('kernel32', use_last_error=True)
            kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
            kernel.CloseHandle(self.handle)
            self.handle = None
            self.acquired = False
