"""Windows 原生资源管理器定位；使用 PIDL，支持中文、空格和逗号文件名。"""
import ctypes
import os
from ctypes import wintypes


def reveal_file(path):
    path = os.path.abspath(os.path.expandvars(os.path.expanduser(str(path or '').strip().strip('"'))))
    if not os.path.isfile(path):
        raise FileNotFoundError('文件已被移动或删除：' + path)
    if os.name != 'nt':
        raise OSError('在文件夹中选中文件需要 Windows 资源管理器')
    shell = ctypes.WinDLL('shell32', use_last_error=True)
    ole = ctypes.WinDLL('ole32', use_last_error=True)
    ole.CoInitializeEx.argtypes = (ctypes.c_void_p, wintypes.DWORD)
    ole.CoInitializeEx.restype = ctypes.c_long
    ole.CoUninitialize.argtypes = ()
    ole.CoUninitialize.restype = None
    ole.CoTaskMemFree.argtypes = (ctypes.c_void_p,)
    ole.CoTaskMemFree.restype = None
    shell.SHParseDisplayName.argtypes = (wintypes.LPCWSTR, ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p), wintypes.DWORD, ctypes.c_void_p)
    shell.SHParseDisplayName.restype = ctypes.c_long
    shell.SHOpenFolderAndSelectItems.argtypes = (ctypes.c_void_p, wintypes.UINT, ctypes.c_void_p, wintypes.DWORD)
    shell.SHOpenFolderAndSelectItems.restype = ctypes.c_long
    initialized = ole.CoInitializeEx(None, 2)
    if initialized not in (0, 1, -2147417850):  # RPC_E_CHANGED_MODE：线程已按其它模式初始化。
        raise OSError('资源管理器初始化失败（0x%08X）' % (initialized & 0xffffffff))
    pidl = ctypes.c_void_p()
    try:
        parsed = shell.SHParseDisplayName(path, None, ctypes.byref(pidl), 0, None)
        if parsed < 0 or not pidl.value:
            raise OSError('无法定位文件（0x%08X）' % (parsed & 0xffffffff))
        # cidl=0：pidl 是文件的完整 ID；资源管理器打开其父目录并选中它。
        result = shell.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        if result < 0:
            raise OSError('打开所在目录失败（0x%08X）' % (result & 0xffffffff))
        return path
    finally:
        if pidl.value:
            ole.CoTaskMemFree(pidl)
        if initialized in (0, 1):
            ole.CoUninitialize()
