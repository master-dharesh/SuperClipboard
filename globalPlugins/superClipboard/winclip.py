# -*- coding: UTF-8 -*-
# Super Clipboard -- the Windows clipboard through ctypes: a hidden message window that Windows tells about every clipboard
# change (WM_CLIPBOARDUPDATE), reading text, copied files and the size of an image, the privacy flags that password
# managers set, and writing text or files back. No NVDA needed: the window lives on the thread that creates it, and in
# NVDA that is the main thread, whose wx message loop delivers the messages.
# All handle types are pointer sized (64-bit Python).
# Author: dharesh

import ctypes
import itertools
import os
import time
from ctypes import wintypes

CF_TEXT = 1
CF_DIB = 8
CF_UNICODETEXT = 13
CF_HDROP = 15
WM_CLIPBOARDUPDATE = 0x031D
GMEM_MOVEABLE = 0x0002
HWND_MESSAGE = -3
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DROPEFFECT_COPY = 1
DROPEFFECT_MOVE = 2
DROPEFFECT_LINK = 4
MAX_TEXT_CHARS = 1000000

LRESULT = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
shell32 = ctypes.WinDLL("shell32", use_last_error=True)


def _sig(dll, name, restype, *argtypes):
    f = getattr(dll, name)
    f.restype = restype
    f.argtypes = list(argtypes)
    return f


HANDLE = ctypes.c_void_p
OpenClipboard = _sig(user32, "OpenClipboard", wintypes.BOOL, wintypes.HWND)
CloseClipboard = _sig(user32, "CloseClipboard", wintypes.BOOL)
EmptyClipboard = _sig(user32, "EmptyClipboard", wintypes.BOOL)
GetClipboardData = _sig(user32, "GetClipboardData", HANDLE, wintypes.UINT)
SetClipboardData = _sig(user32, "SetClipboardData", HANDLE, wintypes.UINT, HANDLE)
IsClipboardFormatAvailable = _sig(user32, "IsClipboardFormatAvailable", wintypes.BOOL, wintypes.UINT)
CountClipboardFormats = _sig(user32, "CountClipboardFormats", ctypes.c_int)
EnumClipboardFormats = _sig(user32, "EnumClipboardFormats", wintypes.UINT, wintypes.UINT)
RegisterClipboardFormatW = _sig(user32, "RegisterClipboardFormatW", wintypes.UINT, wintypes.LPCWSTR)
GetClipboardSequenceNumber = _sig(user32, "GetClipboardSequenceNumber", wintypes.DWORD)
GetClipboardOwner = _sig(user32, "GetClipboardOwner", wintypes.HWND)
GetWindowThreadProcessId = _sig(user32, "GetWindowThreadProcessId", wintypes.DWORD, wintypes.HWND,
                                ctypes.POINTER(wintypes.DWORD))
AddClipboardFormatListener = _sig(user32, "AddClipboardFormatListener", wintypes.BOOL, wintypes.HWND)
RemoveClipboardFormatListener = _sig(user32, "RemoveClipboardFormatListener", wintypes.BOOL, wintypes.HWND)
DefWindowProcW = _sig(user32, "DefWindowProcW", LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
CreateWindowExW = _sig(user32, "CreateWindowExW", wintypes.HWND, wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
                       wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND,
                       wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID)
DestroyWindow = _sig(user32, "DestroyWindow", wintypes.BOOL, wintypes.HWND)
UnregisterClassW = _sig(user32, "UnregisterClassW", wintypes.BOOL, wintypes.LPCWSTR, wintypes.HINSTANCE)
IsWindow = _sig(user32, "IsWindow", wintypes.BOOL, wintypes.HWND)
GlobalAlloc = _sig(kernel32, "GlobalAlloc", HANDLE, wintypes.UINT, ctypes.c_size_t)
GlobalLock = _sig(kernel32, "GlobalLock", ctypes.c_void_p, HANDLE)
GlobalUnlock = _sig(kernel32, "GlobalUnlock", wintypes.BOOL, HANDLE)
GlobalSize = _sig(kernel32, "GlobalSize", ctypes.c_size_t, HANDLE)
GlobalFree = _sig(kernel32, "GlobalFree", HANDLE, HANDLE)
GetModuleHandleW = _sig(kernel32, "GetModuleHandleW", wintypes.HMODULE, wintypes.LPCWSTR)
OpenProcess = _sig(kernel32, "OpenProcess", HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
CloseHandle = _sig(kernel32, "CloseHandle", wintypes.BOOL, HANDLE)
QueryFullProcessImageNameW = _sig(kernel32, "QueryFullProcessImageNameW", wintypes.BOOL, HANDLE, wintypes.DWORD,
                                  wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
DragQueryFileW = _sig(shell32, "DragQueryFileW", wintypes.UINT, HANDLE, wintypes.UINT, wintypes.LPWSTR, wintypes.UINT)


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HICON), ("hCursor", HANDLE), ("hbrBackground", wintypes.HBRUSH),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON)]


RegisterClassExW = _sig(user32, "RegisterClassExW", wintypes.ATOM, ctypes.POINTER(WNDCLASSEXW))


class DROPFILES(ctypes.Structure):
    _fields_ = [("pFiles", wintypes.DWORD), ("x", wintypes.LONG), ("y", wintypes.LONG), ("fNC", wintypes.BOOL),
                ("fWide", wintypes.BOOL)]


_formats = {}


def registered_format(name):
    if name not in _formats:
        _formats[name] = RegisterClipboardFormatW(name)
    return _formats[name]


# Formats that password managers and similar programs put on the clipboard to say "do not record this".
EXCLUDE_FORMAT = "ExcludeClipboardContentFromMonitorProcessing"
HISTORY_FORMAT = "CanIncludeInClipboardHistory"     # a DWORD; 0 = keep out of any history
VIEWER_IGNORE_FORMAT = "Clipboard Viewer Ignore"
DROP_EFFECT_FORMAT = "Preferred DropEffect"         # a DWORD; Explorer sets DROPEFFECT_MOVE when files are cut


class ClipboardBusy(Exception):
    """Another program has the clipboard open; try again a moment later."""


class Snapshot:
    """What was on the clipboard at one moment. Only one of text, files and image is set (files win over text,
    text over an image). excluded is a reason (str) when the content must not be recorded."""

    def __init__(self, seq=0):
        self.seq = seq
        self.empty = False
        self.text = None
        self.files = None
        self.moved = False          # files were cut (Explorer's "Preferred DropEffect" says move)
        self.image = None           # (width, height)
        self.too_long = 0           # number of characters of a text too long to read
        self.excluded = None
        self.owner_pid = 0
        self.owner_app = ""

    def __repr__(self):  # never the content
        kind = "files" if self.files is not None else "text" if self.text is not None else "image" if self.image else "other"
        return "<Snapshot seq=%d %s excluded=%r app=%r>" % (self.seq, kind, self.excluded, self.owner_app)


def process_name(pid):
    """"notepad" for C:\\Windows\\notepad.exe; "" when unknown."""
    if not pid:
        return ""
    h = OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(size.value)
        if not QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
            return ""
        name = os.path.basename(buf.value).lower()
        return name[:-4] if name.endswith(".exe") else name
    finally:
        CloseHandle(h)


def owner_process():
    hwnd = GetClipboardOwner()
    if not hwnd:
        return 0
    pid = wintypes.DWORD(0)
    GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


class _Opened:
    """with _Opened(hwnd): ... -- the clipboard is open inside; raises ClipboardBusy when it cannot be opened."""

    def __init__(self, hwnd, tries=1, wait=0.02):
        self.hwnd = hwnd
        self.tries = tries
        self.wait = wait

    def __enter__(self):
        for i in range(self.tries):
            if OpenClipboard(self.hwnd):
                return self
            if i + 1 < self.tries:
                time.sleep(self.wait)
        raise ClipboardBusy("OpenClipboard failed (Windows error %d)" % ctypes.get_last_error())

    def __exit__(self, *exc):
        CloseClipboard()
        return False


def _locked(handle):
    """(pointer, size) of a global memory handle, or (None, 0)."""
    if not handle:
        return None, 0
    size = GlobalSize(handle)
    ptr = GlobalLock(handle)
    if not ptr:
        return None, 0
    return ptr, size


def _read_dword(fmt):
    h = GetClipboardData(fmt)
    ptr, size = _locked(h)
    if not ptr:
        return None
    try:
        return ctypes.c_uint32.from_address(ptr).value if size >= 4 else None
    finally:
        GlobalUnlock(h)


def _read_text():
    """(text, too_long_chars)."""
    h = GetClipboardData(CF_UNICODETEXT)
    ptr, size = _locked(h)
    if not ptr:
        return None, 0
    try:
        chars = size // 2
        if chars == 0:
            return "", 0
        # GlobalSize may be rounded up by the allocator or exceed the NUL-terminated string length.
        to_read = min(chars, MAX_TEXT_CHARS + 1)
        text = ctypes.wstring_at(ptr, to_read)
    finally:
        GlobalUnlock(h)
    end = text.find("\0")
    if end >= 0:
        return (text[:end], 0) if end <= MAX_TEXT_CHARS else (None, end)
    if chars > MAX_TEXT_CHARS:
        return None, chars
    return text, 0


def _read_files():
    h = GetClipboardData(CF_HDROP)
    if not h:
        return None
    count = DragQueryFileW(h, 0xFFFFFFFF, None, 0)
    files = []
    for i in range(count):
        n = DragQueryFileW(h, i, None, 0)
        buf = ctypes.create_unicode_buffer(n + 1)
        DragQueryFileW(h, i, buf, n + 1)
        if buf.value:
            files.append(buf.value)
    return files


def _read_image_size():
    h = GetClipboardData(CF_DIB)
    ptr, size = _locked(h)
    if not ptr:
        return None
    try:
        if size < 12:
            return None
        header_size = ctypes.c_uint32.from_address(ptr).value
        if header_size == 12:
            width = ctypes.c_uint16.from_address(ptr + 4).value
            height = ctypes.c_uint16.from_address(ptr + 6).value
            return width, height
        if size < 16:
            return None
        width = ctypes.c_int32.from_address(ptr + 4).value
        height = ctypes.c_int32.from_address(ptr + 8).value
        return abs(width), abs(height)
    finally:
        GlobalUnlock(h)


def read(hwnd):
    """Reads the clipboard into a Snapshot. Raises ClipboardBusy."""
    snap = Snapshot(GetClipboardSequenceNumber())
    with _Opened(hwnd):
        snap.seq = GetClipboardSequenceNumber()
        snap.owner_pid = owner_process()
        if CountClipboardFormats() == 0:
            snap.empty = True
            return snap
        if IsClipboardFormatAvailable(registered_format(EXCLUDE_FORMAT)):
            snap.excluded = "marked ExcludeClipboardContentFromMonitorProcessing"
        elif IsClipboardFormatAvailable(registered_format(VIEWER_IGNORE_FORMAT)):
            snap.excluded = "marked Clipboard Viewer Ignore"
        elif IsClipboardFormatAvailable(registered_format(HISTORY_FORMAT)) and _read_dword(registered_format(HISTORY_FORMAT)) == 0:
            snap.excluded = "marked CanIncludeInClipboardHistory = 0"
        if snap.excluded:
            return snap
        if IsClipboardFormatAvailable(CF_HDROP):
            snap.files = _read_files()
            effect = _read_dword(registered_format(DROP_EFFECT_FORMAT)) if IsClipboardFormatAvailable(
                registered_format(DROP_EFFECT_FORMAT)) else None
            snap.moved = bool(effect is not None and effect & DROPEFFECT_MOVE)
            if snap.files:
                return snap
            snap.files = None
        if IsClipboardFormatAvailable(CF_UNICODETEXT):
            snap.text, snap.too_long = _read_text()
            if snap.text is not None or snap.too_long:
                return snap
        if IsClipboardFormatAvailable(CF_DIB):
            snap.image = _read_image_size()
    return snap


def owner_app(snap):
    if snap.owner_pid and not snap.owner_app:
        try:
            snap.owner_app = process_name(snap.owner_pid)
        except Exception:
            snap.owner_app = ""
    return snap.owner_app


def is_empty():
    return CountClipboardFormats() == 0


def _global_from_bytes(data):
    h = GlobalAlloc(GMEM_MOVEABLE, len(data))
    if not h:
        raise MemoryError("GlobalAlloc failed")
    ptr = GlobalLock(h)
    if not ptr:
        GlobalFree(h)
        raise MemoryError("GlobalLock failed")
    try:
        ctypes.memmove(ptr, data, len(data))
    finally:
        GlobalUnlock(h)
    return h


def _set(fmt, data):
    h = _global_from_bytes(data)
    if not SetClipboardData(fmt, h):
        GlobalFree(h)
        raise OSError("SetClipboardData failed (Windows error %d)" % ctypes.get_last_error())


def write_text(hwnd, text):
    """Puts text on the clipboard. Returns the clipboard sequence number afterwards (to recognise the change as ours)."""
    data = (text + "\0").encode("utf-16-le", errors="replace")
    with _Opened(hwnd, tries=10):
        if not EmptyClipboard():
            raise ClipboardBusy("EmptyClipboard failed")
        _set(CF_UNICODETEXT, data)
    return GetClipboardSequenceNumber()


def write_files(hwnd, paths):
    """Puts files on the clipboard the way Explorer does for Copy (so Paste in Explorer copies them)."""
    header = DROPFILES()
    header.pFiles = ctypes.sizeof(DROPFILES)
    header.fWide = True
    names = ("\0".join(paths) + "\0\0").encode("utf-16-le")
    data = bytes(header) + names
    with _Opened(hwnd, tries=10):
        if not EmptyClipboard():
            raise ClipboardBusy("EmptyClipboard failed")
        _set(CF_HDROP, data)
        _set(registered_format(DROP_EFFECT_FORMAT), (DROPEFFECT_COPY | DROPEFFECT_LINK).to_bytes(4, "little"))
    return GetClipboardSequenceNumber()


def sequence():
    return GetClipboardSequenceNumber()


GetDriveTypeW = _sig(kernel32, "GetDriveTypeW", wintypes.UINT, wintypes.LPCWSTR)
_LOCAL_DRIVES = (2, 3)      # DRIVE_REMOVABLE, DRIVE_FIXED


def is_local(path):
    """True for a path on a local disk or USB drive ("C:\\..."); False for network paths, where checking whether a
    file exists can take seconds."""
    if len(path) < 3 or path[1:3] != ":\\":
        return False
    try:
        return GetDriveTypeW(path[:3]) in _LOCAL_DRIVES
    except Exception:
        return False


GetAsyncKeyState = _sig(user32, "GetAsyncKeyState", ctypes.c_short, ctypes.c_int)
_MODIFIER_VKS = (0x10, 0x11, 0x12, 0x5B, 0x5C)   # Shift, Control, Alt, left and right Windows key


def modifiers_down():
    """True while Shift, Control, Alt or a Windows key is held. A Control+C sent while the user still holds the Shift of
    NVDA+Shift+A would reach the program as Control+Shift+C (in Word: copy formatting)."""
    return any(GetAsyncKeyState(vk) & 0x8000 for vk in _MODIFIER_VKS)


# ---------------------------------------------------------------------------------------------------------------------
# The listener window
# ---------------------------------------------------------------------------------------------------------------------
_window_ids = itertools.count(1)


class ClipboardWindow:
    """A hidden message-only window. on_update() is called for every clipboard change while it is listening.
    It is also the window the clipboard is opened with (Windows needs one to write)."""

    def __init__(self, on_update):
        self.on_update = on_update
        self.hwnd = None
        self.listening = False
        self._class_name = "SuperClipboardWindow_%d_%d" % (os.getpid(), next(_window_ids))
        self._proc = WNDPROC(self._window_proc)   # kept alive as long as the window exists
        self._hinstance = GetModuleHandleW(None)
        self._registered = False

    def _window_proc(self, hwnd, msg, wparam, lparam):
        if msg == WM_CLIPBOARDUPDATE:
            try:
                self.on_update()
            except Exception:
                pass
            return 0
        return DefWindowProcW(hwnd, msg, wparam, lparam)

    def create(self):
        wc = WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
        wc.lpfnWndProc = self._proc
        wc.hInstance = self._hinstance
        wc.lpszClassName = self._class_name
        if not RegisterClassExW(ctypes.byref(wc)):
            raise OSError("RegisterClassExW failed (Windows error %d)" % ctypes.get_last_error())
        self._registered = True
        self.hwnd = CreateWindowExW(0, self._class_name, "Super Clipboard", 0, 0, 0, 0, 0,
                                    wintypes.HWND(HWND_MESSAGE), None, self._hinstance, None)
        if not self.hwnd:
            err = ctypes.get_last_error()
            self.destroy()
            raise OSError("CreateWindowExW failed (Windows error %d)" % err)
        self.listening = bool(AddClipboardFormatListener(self.hwnd))
        return self.listening

    def destroy(self):
        if self.hwnd:
            if self.listening:
                RemoveClipboardFormatListener(self.hwnd)
                self.listening = False
            DestroyWindow(self.hwnd)
            self.hwnd = None
        if self._registered:
            UnregisterClassW(self._class_name, self._hinstance)
            self._registered = False


class WindowsClipboard:
    """The clipboard as the recorder sees it (the tests use a fake with the same methods)."""

    def __init__(self, window):
        self.window = window

    def sequence(self):
        return sequence()

    def is_empty(self):
        return is_empty()

    def read(self):
        snap = read(self.window.hwnd)
        owner_app(snap)
        return snap

    def own_process(self, snap):
        return snap.owner_pid == os.getpid()

    def write_text(self, text):
        return write_text(self.window.hwnd, text)

    def write_files(self, paths):
        return write_files(self.window.hwnd, paths)
