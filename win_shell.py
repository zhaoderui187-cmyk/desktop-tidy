"""Small Windows shell integrations. Uses the system STA dialog on its calling thread."""
import ctypes as c
from ctypes import wintypes as wt
import os
import uuid

_ptr = c.c_void_p
_uint = c.c_uint
_ole = c.WinDLL("ole32")
_shell = c.WinDLL("shell32")
_user = c.WinDLL("user32")


def _prototype(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes, fn.restype = args, result
    return fn


_init = _prototype(_ole, "CoInitializeEx", c.c_long, _ptr, wt.DWORD)
_uninit = _prototype(_ole, "CoUninitialize", None)
_free = _prototype(_ole, "CoTaskMemFree", None, _ptr)
_create = _prototype(_ole, "CoCreateInstance", c.c_long, _ptr, _ptr, wt.DWORD, _ptr, c.POINTER(_ptr))
_parse = _prototype(_shell, "SHCreateItemFromParsingName", c.c_long, wt.LPCWSTR, _ptr, _ptr, c.POINTER(_ptr))
_foreground = _prototype(_user, "GetForegroundWindow", wt.HWND)


def _guid(s):
    return (c.c_ubyte * 16).from_buffer_copy(uuid.UUID(s).bytes_le)


def _check(hr):
    if hr < 0:
        raise OSError("Windows 文件选择器错误 0x%08X" % (hr & 0xffffffff))


def _invoke(interface, index, *types):
    table = c.cast(interface, c.POINTER(c.POINTER(_ptr))).contents
    method = c.WINFUNCTYPE(c.c_long, _ptr, *types)(table[index])
    return lambda *args: method(interface, *args)


def choose_folder(initial):
    """IFileOpenDialog in folder mode, without spawning a second Python process."""
    _check(_init(None, 2))  # COINIT_APARTMENTTHREADED
    dialog, start, result, path = _ptr(), _ptr(), _ptr(), _ptr()
    try:
        _check(_create(_guid("dc1c5a9c-e88a-4dde-a5a1-60f82a20aef7"), None, 1,
                       _guid("d57c7288-d4ad-4768-be02-9d969532d960"), c.byref(dialog)))
        flags = _uint()
        _check(_invoke(dialog, 10, c.POINTER(_uint))(c.byref(flags)))  # GetOptions
        _check(_invoke(dialog, 9, _uint)(flags.value | 0x20 | 0x40 | 0x02000000))
        _check(_invoke(dialog, 17, wt.LPCWSTR)("选择目标文件夹"))
        if initial and os.path.isdir(initial):
            if _parse(initial, None, _guid("43826d1e-e718-42ee-bc55-a1e261c37bfe"), c.byref(start)) >= 0:
                _invoke(dialog, 12, _ptr)(start)  # SetFolder
        hr = _invoke(dialog, 3, wt.HWND)(_foreground())
        if hr & 0xffffffff == 0x800704c7:  # User cancelled
            return ""
        _check(hr)
        _check(_invoke(dialog, 20, c.POINTER(_ptr))(c.byref(result)))  # GetResult
        _check(_invoke(result, 5, _uint, c.POINTER(_ptr))(0x80058000, c.byref(path)))  # SIGDN_FILESYSPATH
        return c.wstring_at(path)
    finally:
        if path:
            _free(path)
        for obj in (result, start, dialog):
            if obj:
                _invoke(obj, 2)()  # IUnknown.Release
        _uninit()


class NotifyData(c.Structure):
    _fields_ = [("size", wt.DWORD), ("hwnd", wt.HWND), ("id", wt.UINT), ("flags", wt.UINT),
                ("callback", wt.UINT), ("icon", wt.HICON), ("tip", wt.WCHAR * 128),
                ("state", wt.DWORD), ("mask", wt.DWORD), ("info", wt.WCHAR * 256),
                ("version", wt.UINT), ("title", wt.WCHAR * 64), ("info_flags", wt.DWORD),
                ("guid", c.c_ubyte * 16), ("balloon_icon", wt.HICON)]


_notify = _prototype(_shell, "Shell_NotifyIconW", wt.BOOL, wt.DWORD, c.POINTER(NotifyData))
_destroy = _prototype(_user, "DestroyIcon", wt.BOOL, wt.HICON)
_register = _prototype(_user, "RegisterWindowMessageW", wt.UINT, wt.LPCWSTR)
TASKBAR_CREATED = _register("TaskbarCreated")


class Tray:
    def __init__(self, hwnd, message, icon):
        self.data = NotifyData()
        self.data.size = c.sizeof(self.data)
        self.data.hwnd = hwnd
        self.data.id = 1
        self.data.flags = 1 | 2 | 4
        self.data.callback = message
        self.data.icon = icon
        self.data.tip = "桌面整理 · 单击显示或隐藏，右键打开菜单"
        self.add()

    def add(self):
        self.ready = bool(_notify(0, c.byref(self.data)))

    def remove(self):
        _notify(2, c.byref(self.data))
        if self.data.icon:
            _destroy(self.data.icon)
            self.data.icon = None
        self.ready = False
