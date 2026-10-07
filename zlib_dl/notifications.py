"""可选的 Windows 本机气泡通知，不依赖附加安装包。"""
import ctypes
from ctypes import wintypes


def notify(hwnd, title, text):
    class GUID(ctypes.Structure):
        _fields_ = [('data1', wintypes.DWORD), ('data2', wintypes.WORD), ('data3', wintypes.WORD), ('data4', ctypes.c_ubyte * 8)]
    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [('cbSize', wintypes.DWORD), ('hWnd', wintypes.HWND), ('uID', wintypes.UINT), ('uFlags', wintypes.UINT),
            ('uCallbackMessage', wintypes.UINT), ('hIcon', wintypes.HICON), ('szTip', wintypes.WCHAR * 128),
            ('dwState', wintypes.DWORD), ('dwStateMask', wintypes.DWORD), ('szInfo', wintypes.WCHAR * 256),
            ('uTimeout', wintypes.UINT), ('szInfoTitle', wintypes.WCHAR * 64), ('dwInfoFlags', wintypes.DWORD),
            ('guidItem', GUID), ('hBalloonIcon', wintypes.HICON)]
    shell, user = ctypes.WinDLL('shell32'), ctypes.WinDLL('user32')
    user.LoadIconW.argtypes = (wintypes.HINSTANCE, ctypes.c_void_p)
    user.LoadIconW.restype = wintypes.HICON
    data = NOTIFYICONDATAW()
    data.cbSize, data.hWnd, data.uID = ctypes.sizeof(data), hwnd, 1
    data.uFlags = 2 | 4 | 16
    data.hIcon = user.LoadIconW(None, ctypes.c_void_p(32516))
    data.szTip = 'ZLibraryDownloader'
    data.szInfo = str(text)[:255]
    data.szInfoTitle = str(title)[:63]
    data.dwInfoFlags = 1
    data.uTimeout = 10000
    shell.Shell_NotifyIconW.argtypes = (wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW))
    if not shell.Shell_NotifyIconW(0, ctypes.byref(data)):
        return None
    def remove():
        shell.Shell_NotifyIconW(2, ctypes.byref(data))
    return remove
