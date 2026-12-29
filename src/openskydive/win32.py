"""Typed bindings for the few Windows functions OpenSkyDive needs. Nothing here makes decisions.

Importing this module also makes the process per-monitor DPI aware. That has to happen before any window, capture or
accessibility call, otherwise Windows reports scaled coordinates and clicks land in the wrong place on mixed displays.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt

user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
dwmapi = ctypes.WinDLL("dwmapi")
advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
shcore = ctypes.WinDLL("shcore")
shell32 = ctypes.WinDLL("shell32")
shlwapi = ctypes.WinDLL("shlwapi")
ole32 = ctypes.WinDLL("ole32")
ntdll = ctypes.WinDLL("ntdll")

ULONG_PTR = ctypes.c_size_t
LRESULT = ctypes.c_ssize_t
HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)
ENUM_WINDOWS_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
ENUM_MONITORS_PROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HMONITOR, wt.HDC, ctypes.POINTER(wt.RECT), wt.LPARAM)

WH_KEYBOARD_LL, WH_MOUSE_LL = 13, 14
WM_KEYDOWN, WM_KEYUP, WM_SYSKEYDOWN, WM_SYSKEYUP = 0x100, 0x101, 0x104, 0x105
WM_MOUSEMOVE, WM_HOTKEY, WM_TIMER, WM_QUIT = 0x200, 0x312, 0x113, 0x12
WM_LBUTTONDOWN, WM_LBUTTONUP, WM_RBUTTONDOWN, WM_RBUTTONUP, WM_MOUSEWHEEL = 0x201, 0x202, 0x204, 0x205, 0x20A
LLKHF_INJECTED, LLMHF_INJECTED = 0x10, 0x01
# GetStdHandle's identifier of standard input, (DWORD)-10.
STD_INPUT_HANDLE = 0xFFFFFFF6
PM_REMOVE = 1
GA_ROOT, GW_OWNER = 2, 4
GWL_STYLE, WS_POPUP, WS_CAPTION = -16, 0x80000000, 0xC00000
GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_APPWINDOW, WS_EX_NOACTIVATE = -20, 0x80, 0x40000, 0x08000000
DWMWA_EXTENDED_FRAME_BOUNDS, DWMWA_CLOAKED = 9, 14
SW_MAXIMIZE, SW_MINIMIZE, SW_RESTORE, SW_SHOWNOACTIVATE, SW_SHOWMINNOACTIVE = 3, 6, 9, 4, 7
WM_CLOSE = 0x10
SWP_NOZORDER, SWP_NOACTIVATE = 0x4, 0x10
MONITORINFOF_PRIMARY = 1
INPUT_KEYBOARD, KEYEVENTF_KEYUP, VK_UNASSIGNED = 1, 2, 0xE8
INPUT_MOUSE, MOUSEEVENTF_LEFTUP = 0, 4
# Reading a program's resources without running any of it (CR22): mapped as a data file and as an image of resources.
LOAD_LIBRARY_AS_DATAFILE, LOAD_LIBRARY_AS_IMAGE_RESOURCE = 0x2, 0x20
RT_MANIFEST, CREATEPROCESS_MANIFEST_RESOURCE_ID = 24, 1
# What GetDriveTypeW says a drive is: only the remote kind is a share behind a drive letter.
DRIVE_UNKNOWN, DRIVE_NO_ROOT_DIR, DRIVE_REMOVABLE, DRIVE_FIXED, DRIVE_REMOTE, DRIVE_CDROM, DRIVE_RAMDISK = range(7)
DESKTOP_READOBJECTS, UOI_NAME = 0x1, 2
# Marks our own injected events, so the guard can report having seen them and never takes them for the user's.
OWN_TAG = 0x05D15D1E


class KBDLLHOOKSTRUCT(ctypes.Structure):
    """Keyboard event as a low-level hook receives it."""

    _fields_ = [
        ("vkCode", wt.DWORD),
        ("scanCode", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MSLLHOOKSTRUCT(ctypes.Structure):
    """Mouse event as a low-level hook receives it."""

    _fields_ = [
        ("pt", wt.POINT),
        ("mouseData", wt.DWORD),
        ("flags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class MOUSEINPUT(ctypes.Structure):
    """Mouse event to inject."""

    _fields_ = [
        ("dx", wt.LONG),
        ("dy", wt.LONG),
        ("mouseData", wt.DWORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class KEYBDINPUT(ctypes.Structure):
    """Keyboard event to inject."""

    _fields_ = [
        ("wVk", wt.WORD),
        ("wScan", wt.WORD),
        ("dwFlags", wt.DWORD),
        ("time", wt.DWORD),
        ("dwExtraInfo", ULONG_PTR),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    """One event for ``SendInput``."""

    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _InputUnion)]


class MONITORINFOEXW(ctypes.Structure):
    """Rectangles and device name of a monitor."""

    _fields_ = [
        ("cbSize", wt.DWORD),
        ("rcMonitor", wt.RECT),
        ("rcWork", wt.RECT),
        ("dwFlags", wt.DWORD),
        ("szDevice", wt.WCHAR * 32),
    ]


class GUITHREADINFO(ctypes.Structure):
    """Focus and caret state of a GUI thread, read without activating its window (CR17)."""

    _fields_ = [
        ("cbSize", wt.DWORD),
        ("flags", wt.DWORD),
        ("hwndActive", wt.HWND),
        ("hwndFocus", wt.HWND),
        ("hwndCapture", wt.HWND),
        ("hwndMenuOwner", wt.HWND),
        ("hwndMoveSize", wt.HWND),
        ("hwndCaret", wt.HWND),
        ("rcCaret", wt.RECT),
    ]


def _declare(function: object, result: object, *arguments: object) -> None:
    function.restype = result  # type: ignore[attr-defined]
    function.argtypes = list(arguments)  # type: ignore[attr-defined]


_declare(user32.SetProcessDpiAwarenessContext, wt.BOOL, ctypes.c_void_p)
_declare(user32.SetWindowsHookExW, wt.HHOOK, ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD)
_declare(user32.CallNextHookEx, LRESULT, wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM)
_declare(user32.UnhookWindowsHookEx, wt.BOOL, wt.HHOOK)
_declare(user32.GetMessageW, wt.BOOL, ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT)
_declare(user32.PostThreadMessageW, wt.BOOL, wt.DWORD, wt.UINT, wt.WPARAM, wt.LPARAM)
_declare(user32.SetTimer, ULONG_PTR, wt.HWND, ULONG_PTR, wt.UINT, ctypes.c_void_p)
_declare(user32.RegisterHotKey, wt.BOOL, wt.HWND, ctypes.c_int, wt.UINT, wt.UINT)
_declare(user32.SendInput, wt.UINT, wt.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
_declare(user32.GetAsyncKeyState, wt.SHORT, ctypes.c_int)
_declare(user32.GetCursorPos, wt.BOOL, ctypes.POINTER(wt.POINT))
_declare(user32.WindowFromPoint, wt.HWND, wt.POINT)
_declare(user32.GetAncestor, wt.HWND, wt.HWND, wt.UINT)
_declare(user32.GetWindow, wt.HWND, wt.HWND, wt.UINT)
_declare(user32.GetForegroundWindow, wt.HWND)
_declare(user32.SetForegroundWindow, wt.BOOL, wt.HWND)
_declare(user32.BringWindowToTop, wt.BOOL, wt.HWND)
_declare(user32.EnumWindows, wt.BOOL, ENUM_WINDOWS_PROC, wt.LPARAM)
_declare(user32.EnumDisplayMonitors, wt.BOOL, wt.HDC, ctypes.POINTER(wt.RECT), ENUM_MONITORS_PROC, wt.LPARAM)
_declare(user32.GetMonitorInfoW, wt.BOOL, wt.HMONITOR, ctypes.POINTER(MONITORINFOEXW))
_declare(user32.EnumChildWindows, wt.BOOL, wt.HWND, ENUM_WINDOWS_PROC, wt.LPARAM)
_declare(user32.AttachThreadInput, wt.BOOL, wt.DWORD, wt.DWORD, wt.BOOL)
_declare(user32.IsWindow, wt.BOOL, wt.HWND)
_declare(user32.IsChild, wt.BOOL, wt.HWND, wt.HWND)
_declare(user32.IsWindowVisible, wt.BOOL, wt.HWND)
_declare(user32.IsIconic, wt.BOOL, wt.HWND)
_declare(user32.IsZoomed, wt.BOOL, wt.HWND)
_declare(user32.PostMessageW, wt.BOOL, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)
_declare(user32.IsHungAppWindow, wt.BOOL, wt.HWND)
_declare(user32.ShowWindow, wt.BOOL, wt.HWND, ctypes.c_int)
_declare(user32.GetWindowTextW, ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_declare(user32.GetClassNameW, ctypes.c_int, wt.HWND, wt.LPWSTR, ctypes.c_int)
_declare(user32.GetWindowRect, wt.BOOL, wt.HWND, ctypes.POINTER(wt.RECT))
_declare(user32.GetWindowLongPtrW, ctypes.c_ssize_t, wt.HWND, ctypes.c_int)
_declare(user32.SetWindowPos, wt.BOOL, wt.HWND, wt.HWND, *[ctypes.c_int] * 4, wt.UINT)
_declare(user32.GetWindowThreadProcessId, wt.DWORD, wt.HWND, ctypes.POINTER(wt.DWORD))
_declare(user32.GetGUIThreadInfo, wt.BOOL, wt.DWORD, ctypes.POINTER(GUITHREADINFO))
_declare(user32.SetFocus, wt.HWND, wt.HWND)
_declare(kernel32.OpenProcess, wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_declare(kernel32.CloseHandle, wt.BOOL, wt.HANDLE)
_declare(
    kernel32.GetPrivateProfileStringW,
    wt.DWORD,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.LPCWSTR,
    wt.LPWSTR,
    wt.DWORD,
    wt.LPCWSTR,
)
_declare(kernel32.GetModuleHandleW, wt.HMODULE, wt.LPCWSTR)
_declare(kernel32.GetCurrentThreadId, wt.DWORD)
_declare(kernel32.GetStdHandle, wt.HANDLE, wt.DWORD)
_declare(kernel32.FlushConsoleInputBuffer, wt.BOOL, wt.HANDLE)
_declare(kernel32.QueryFullProcessImageNameW, wt.BOOL, wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD))
_declare(advapi32.OpenProcessToken, wt.BOOL, wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.HANDLE))
_declare(
    advapi32.GetTokenInformation, wt.BOOL, wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)
)
_declare(kernel32.LoadLibraryExW, wt.HMODULE, wt.LPCWSTR, wt.HANDLE, wt.DWORD)
_declare(kernel32.FreeLibrary, wt.BOOL, wt.HMODULE)
_declare(kernel32.FindResourceW, wt.HANDLE, wt.HMODULE, ctypes.c_void_p, ctypes.c_void_p)
_declare(kernel32.SizeofResource, wt.DWORD, wt.HMODULE, wt.HANDLE)
_declare(kernel32.LoadResource, wt.HANDLE, wt.HMODULE, wt.HANDLE)
_declare(kernel32.LockResource, ctypes.c_void_p, wt.HANDLE)
_declare(kernel32.GetDriveTypeW, wt.UINT, wt.LPCWSTR)
_declare(kernel32.GetLogicalDrives, wt.DWORD)
_declare(kernel32.SetThreadErrorMode, wt.BOOL, wt.DWORD, wt.LPDWORD)
_declare(
    kernel32.GetVolumeInformationW, wt.BOOL, wt.LPCWSTR, wt.LPWSTR, wt.DWORD, *[wt.LPDWORD] * 3, wt.LPWSTR, wt.DWORD
)
_declare(ntdll.NtQuerySystemInformation, wt.LONG, ctypes.c_int, ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG))
_declare(kernel32.GetSystemPowerStatus, wt.BOOL, ctypes.c_void_p)
_declare(kernel32.SetThreadExecutionState, wt.DWORD, wt.DWORD)
_declare(kernel32.GetCurrentProcess, wt.HANDLE)
_declare(kernel32.GlobalLock, ctypes.c_void_p, wt.HGLOBAL)
_declare(kernel32.GlobalUnlock, wt.BOOL, wt.HGLOBAL)
_declare(user32.OpenClipboard, wt.BOOL, wt.HWND)
_declare(user32.CloseClipboard, wt.BOOL)
_declare(user32.EmptyClipboard, wt.BOOL)
_declare(user32.GetClipboardData, wt.HANDLE, wt.UINT)
_declare(user32.LockWorkStation, wt.BOOL)
_declare(user32.ExitWindowsEx, wt.BOOL, wt.UINT, wt.DWORD)
_declare(advapi32.LookupPrivilegeValueW, wt.BOOL, wt.LPCWSTR, wt.LPCWSTR, ctypes.c_void_p)
_declare(
    advapi32.AdjustTokenPrivileges, wt.BOOL, wt.HANDLE, wt.BOOL, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.LPDWORD
)
_declare(advapi32.InitiateSystemShutdownExW, wt.BOOL, wt.LPWSTR, wt.LPWSTR, wt.DWORD, wt.BOOL, wt.BOOL, wt.DWORD)
_declare(advapi32.AbortSystemShutdownW, wt.BOOL, wt.LPWSTR)
_declare(shell32.SHQueryRecycleBinW, ctypes.c_long, wt.LPCWSTR, ctypes.c_void_p)
_declare(shell32.SHEmptyRecycleBinW, ctypes.c_long, wt.HWND, wt.LPCWSTR, wt.DWORD)
_declare(user32.OpenInputDesktop, wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
_declare(user32.CloseDesktop, wt.BOOL, wt.HANDLE)
_declare(user32.GetUserObjectInformationW, wt.BOOL, wt.HANDLE, ctypes.c_int, ctypes.c_void_p, wt.DWORD, wt.LPDWORD)
_declare(shell32.SHGetKnownFolderPath, ctypes.c_long, ctypes.c_void_p, wt.DWORD, wt.HANDLE, ctypes.c_void_p)
_declare(
    shlwapi.AssocQueryStringW, ctypes.c_long, wt.DWORD, ctypes.c_int, wt.LPCWSTR, wt.LPCWSTR, wt.LPWSTR, wt.LPDWORD
)
_declare(ole32.CoTaskMemFree, None, ctypes.c_void_p)
_declare(dwmapi.DwmGetWindowAttribute, ctypes.c_long, wt.HWND, wt.DWORD, ctypes.c_void_p, wt.DWORD)
_declare(shcore.GetDpiForMonitor, ctypes.c_long, wt.HMONITOR, ctypes.c_int, *[ctypes.POINTER(wt.UINT)] * 2)

_PER_MONITOR_AWARE_V2 = -4
# Fails harmlessly when the process is already aware, for example because Qt got there first.
user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(_PER_MONITOR_AWARE_V2))


def is_per_monitor_aware() -> bool:
    """Return whether this thread sees physical pixels on every monitor."""
    _declare(user32.GetThreadDpiAwarenessContext, ctypes.c_void_p)
    _declare(user32.AreDpiAwarenessContextsEqual, wt.BOOL, ctypes.c_void_p, ctypes.c_void_p)
    return bool(
        user32.AreDpiAwarenessContextsEqual(
            user32.GetThreadDpiAwarenessContext(), ctypes.c_void_p(_PER_MONITOR_AWARE_V2)
        )
    )


def window_text(hwnd: int) -> str:
    """Return a window's title."""
    buffer = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW(hwnd, buffer, 512)
    return buffer.value


def class_name(hwnd: int) -> str:
    """Return a window's class name."""
    buffer = ctypes.create_unicode_buffer(256)
    user32.GetClassNameW(hwnd, buffer, 256)
    return buffer.value


# --- R12: accessibility wake and capture-blocked windows ------------------------------------------------------------

_declare(
    user32.SendMessageTimeoutW,
    wt.LPARAM,
    wt.HWND,
    wt.UINT,
    wt.WPARAM,
    wt.LPARAM,
    wt.UINT,
    wt.UINT,
    ctypes.POINTER(ctypes.c_ssize_t),
)
_declare(user32.GetWindowDisplayAffinity, wt.BOOL, wt.HWND, ctypes.POINTER(wt.DWORD))

WM_GETOBJECT = 0x003D
_OBJID_CLIENT = ctypes.c_ssize_t(-4)
_SMTO_ABORTIFHUNG = 0x0002


def wake_accessibility(root: int) -> bool:
    """Ask a Chromium or Electron window to build its control tree; True when a message was delivered (R12).

    Some Chromium-based apps build their accessibility tree only when a client asks a renderer window for an object.
    ``WM_GETOBJECT`` sent to those child windows makes the real control tree appear, so OpenSkyDive can read controls
    instead of falling back to OCR.
    """
    sent = False
    result = ctypes.c_ssize_t(0)

    def visit(hwnd: int, _data: int) -> bool:
        nonlocal sent
        name = class_name(hwnd)
        if "Chrome_RenderWidgetHost" in name or "Intermediate D3D Window" in name or "Chrome_WidgetWin" in name:
            ok = user32.SendMessageTimeoutW(
                hwnd, WM_GETOBJECT, 0, _OBJID_CLIENT, _SMTO_ABORTIFHUNG, 250, ctypes.byref(result)
            )
            sent = bool(ok) or sent
        return True

    user32.EnumChildWindows(root, ENUM_WINDOWS_PROC(visit), 0)
    return sent


def capture_blocked(hwnd: int) -> bool:
    """Return whether Windows hides this window from screen captures (WDA_MONITOR or WDA_EXCLUDEFROMCAPTURE) (R12)."""
    affinity = wt.DWORD(0)
    ok = user32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity))
    return bool(ok) and affinity.value in {0x01, 0x11}
