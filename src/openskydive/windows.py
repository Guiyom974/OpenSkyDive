"""Lists, focuses and moves top-level windows."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import time
from pathlib import PureWindowsPath

from openskydive import win32
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.state import Window
from openskydive.win32 import advapi32, dwmapi, kernel32, user32

_QUERY_LIMITED = 0x1000
_TOKEN_QUERY, _TOKEN_ELEVATION = 0x8, 20
# Parts of the Windows shell that count as windows but are not something a person would call one.
_SHELL_CLASSES = frozenset(
    {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow"}
)

_process_cache: dict[int, tuple[str, bool]] = {}


def _process_info(pid: int) -> tuple[str, bool]:
    """Return a process's program name and whether it runs as administrator."""
    if pid in _process_cache:
        return _process_cache[pid]
    exe, elevated = "", False
    handle = kernel32.OpenProcess(_QUERY_LIMITED, False, pid)
    if handle:
        buffer, size = ctypes.create_unicode_buffer(1024), wt.DWORD(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            exe = PureWindowsPath(buffer.value).name
        token = wt.HANDLE()
        if advapi32.OpenProcessToken(handle, _TOKEN_QUERY, ctypes.byref(token)):
            value, length = wt.DWORD(), wt.DWORD()
            advapi32.GetTokenInformation(token, _TOKEN_ELEVATION, ctypes.byref(value), 4, ctypes.byref(length))
            elevated = bool(value.value)
            kernel32.CloseHandle(token)
        else:
            # A normal process may not even look at an administrator's token.
            elevated = True
        kernel32.CloseHandle(handle)
    if len(_process_cache) > 500:
        _process_cache.clear()  # process ids are reused over time
    _process_cache[pid] = (exe, elevated)
    return exe, elevated


def running_as_administrator() -> bool:
    """Return whether this process itself is elevated, in which case no window is out of reach."""
    return _process_info(os.getpid())[1]


def _pid_of(hwnd: int) -> int:
    pid = wt.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _is_cloaked(hwnd: int) -> bool:
    value = wt.DWORD()
    dwmapi.DwmGetWindowAttribute(hwnd, win32.DWMWA_CLOAKED, ctypes.byref(value), 4)
    return bool(value.value)


def rect_of(hwnd: int) -> Rect:
    """Return the visible frame of a window, without the invisible resize border Windows adds."""
    rect = wt.RECT()
    if dwmapi.DwmGetWindowAttribute(hwnd, win32.DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), ctypes.sizeof(rect)):
        user32.GetWindowRect(hwnd, ctypes.byref(rect))
    return Rect(rect.left, rect.top, rect.right, rect.bottom)


def describe(hwnd: int) -> Window:
    """Read one window's current state."""
    pid = _pid_of(hwnd)
    exe, elevated = _process_info(pid)
    if exe.casefold() == "applicationframehost.exe":
        exe = _store_app_exe(hwnd) or exe
    return Window(
        hwnd=hwnd,
        title=win32.window_text(hwnd),
        exe=exe,
        pid=pid,
        rect=rect_of(hwnd),
        class_name=win32.class_name(hwnd),
        minimized=bool(user32.IsIconic(hwnd)),
        maximized=bool(user32.IsZoomed(hwnd)),
        elevated=elevated and not running_as_administrator(),
    )


def _store_app_exe(hwnd: int) -> str:
    """Return the real program behind a Store app's frame window, for example the calculator's."""
    frame_pid, found = _pid_of(hwnd), ""

    def visit(child: int, _data: int) -> bool:
        nonlocal found
        pid = _pid_of(child)
        if pid != frame_pid:
            found = _process_info(pid)[0]
            return False
        return True

    user32.EnumChildWindows(hwnd, win32.ENUM_WINDOWS_PROC(visit), 0)
    return found


def _top_level() -> list[int]:
    handles: list[int] = []

    def visit(hwnd: int, _data: int) -> bool:
        handles.append(hwnd)
        return True

    user32.EnumWindows(win32.ENUM_WINDOWS_PROC(visit), 0)
    return handles


def list_windows(own_pids: frozenset[int] = frozenset()) -> list[Window]:
    """Return the windows a person would see in Alt+Tab, front to back.

    Args:
        own_pids: Processes whose windows are left out, so the assistant cannot operate itself.
    """
    found = []
    for hwnd in _top_level():
        if not user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd) or _pid_of(hwnd) in own_pids:
            continue
        style = user32.GetWindowLongPtrW(hwnd, win32.GWL_EXSTYLE)
        owner = user32.GetWindow(hwnd, win32.GW_OWNER)
        if style & win32.WS_EX_TOOLWINDOW or (owner and user32.IsWindowVisible(owner) and not _is_dialog(hwnd)):
            continue
        if win32.class_name(hwnd) in _SHELL_CLASSES or not win32.window_text(hwnd).strip():
            continue
        found.append(describe(hwnd))
    return found


def _is_dialog(hwnd: int) -> bool:
    return win32.class_name(hwnd) == "#32770"


def popups_of(window: Window, own_pids: frozenset[int] = frozenset()) -> list[int]:
    """Return open menus, dropdowns and dialogs that belong to ``window``, front to back.

    They are separate top-level windows, so looking only inside ``window`` would miss them.
    """
    found = []
    for hwnd in _top_level():
        if hwnd == window.hwnd:
            break  # everything further back is behind the window
        if not user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
            continue
        pid = _pid_of(hwnd)
        # The taskbar is a pop-up of the same program as every File Explorer window, always on top, and full of buttons.
        if pid in own_pids or win32.class_name(hwnd) in _SHELL_CLASSES:
            continue
        owned = user32.GetAncestor(user32.GetWindow(hwnd, win32.GW_OWNER) or 0, win32.GA_ROOT) == window.hwnd
        # Many toolkits do not set an owner for menus, but they are always pop-ups without a title bar.
        style = user32.GetWindowLongPtrW(hwnd, win32.GWL_STYLE)
        menu = pid == window.pid and bool(style & win32.WS_POPUP) and not style & win32.WS_CAPTION
        if (owned or menu) and rect_of(hwnd).area > 0:
            found.append(hwnd)
    return found


def foreground(own_pids: frozenset[int] = frozenset()) -> int:
    """Return the window the user is working in, skipping the assistant's own windows."""
    hwnd = user32.GetAncestor(user32.GetForegroundWindow() or 0, win32.GA_ROOT) or 0
    return 0 if _pid_of(hwnd) in own_pids else hwnd


def visible_instead_of(hwnd: int, own_pids: frozenset[int] = frozenset()) -> int:
    """Return ``hwnd``, or the frontmost visible window of the same program if ``hwnd`` itself cannot be seen.

    When a running Firefox is given an address, Windows sometimes leaves the keyboard with a hidden helper window of it.
    """
    if user32.IsWindowVisible(hwnd):
        return hwnd
    pid = _pid_of(hwnd)
    return next((w.hwnd for w in list_windows(own_pids) if w.pid == pid), 0)


def exists(hwnd: int) -> bool:
    """Return whether the window is still there."""
    return bool(user32.IsWindow(hwnd))


def root_at(point: Point) -> int:
    """Return the top-level window that would receive a click at ``point``."""
    return int(user32.GetAncestor(user32.WindowFromPoint(wt.POINT(point.x, point.y)) or 0, win32.GA_ROOT) or 0)


def focus(hwnd: int, timeout: float = 1.0) -> bool:
    """Bring a window to the front and return whether that really worked."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, win32.SW_RESTORE)
    attempts = (user32.SetForegroundWindow, _borrow_focus_right, _earn_focus_right)
    for attempt in attempts:
        if user32.GetForegroundWindow() == hwnd:
            return True
        attempt(hwnd)
        deadline = time.perf_counter() + timeout / len(attempts)
        while time.perf_counter() < deadline:
            if user32.GetForegroundWindow() == hwnd:
                return True
            time.sleep(0.01)
    return False


def _borrow_focus_right(hwnd: int) -> None:
    """Focus ``hwnd`` while attached to the thread that has the focus now.

    Windows only lets the foreground thread hand the focus over; attaching makes us count as that thread.
    """
    current = user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), None)
    own = kernel32.GetCurrentThreadId()
    attached = current and current != own and user32.AttachThreadInput(own, current, True)
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
    finally:
        if attached:
            user32.AttachThreadInput(own, current, False)


def _earn_focus_right(hwnd: int) -> None:
    """Focus ``hwnd`` right after injecting a key that no app reacts to.

    Windows also allows a focus change to the process that caused the latest input event.
    """
    events = (win32.INPUT * 2)()
    for event, flags in zip(events, (0, win32.KEYEVENTF_KEYUP), strict=True):
        event.type = win32.INPUT_KEYBOARD
        event.ki.wVk, event.ki.dwFlags, event.ki.dwExtraInfo = win32.VK_UNASSIGNED, flags, win32.OWN_TAG
    user32.SendInput(2, events, ctypes.sizeof(win32.INPUT))
    user32.SetForegroundWindow(hwnd)


def move_to(hwnd: int, monitor: Monitor, layout: Layout) -> bool:
    """Move a window to ``monitor`` and return whether most of it is now there.

    A maximised window is restored first and maximised again afterwards. The size is kept in relation to the monitor's
    scaling and limited to its work area.
    """
    maximized = bool(user32.IsZoomed(hwnd))
    if maximized or user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, win32.SW_RESTORE)
        _settle(hwnd)
    source = layout.monitor_of(rect_of(hwnd)) or layout.main
    rect, work = rect_of(hwnd), monitor.work
    factor = monitor.scale / source.scale
    width = min(int(rect.width * factor), int(work.width * 0.9))
    height = min(int(rect.height * factor), int(work.height * 0.9))
    left, top = work.left + (work.width - width) // 2, work.top + (work.height - height) // 2
    flags = win32.SWP_NOZORDER | win32.SWP_NOACTIVATE
    # Crossing between scaling factors makes the app resize itself, so the size is applied again once it has.
    for _ in range(2):
        user32.SetWindowPos(hwnd, None, left, top, width, height, flags)
        _settle(hwnd)
    if maximized:
        user32.ShowWindow(hwnd, win32.SW_MAXIMIZE)
        _settle(hwnd)
    return layout.monitor_of(rect_of(hwnd)) == monitor


def arrange(hwnd: int, how: str, layout: Layout) -> bool:
    """Maximize, minimize, restore, close a window or put it on one half of its screen; return whether that worked.

    Closing only asks the app, like a click on its X: it may still want to know about unsaved changes.
    """
    if how == "close":
        user32.PostMessageW(hwnd, win32.WM_CLOSE, 0, 0)
        deadline = time.perf_counter() + 2
        while time.perf_counter() < deadline:
            if not user32.IsWindow(hwnd) or not user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
                return True
            time.sleep(0.05)
        return False
    if how == "maximize":
        user32.ShowWindow(hwnd, win32.SW_MAXIMIZE)
        _settle(hwnd)
        return bool(user32.IsZoomed(hwnd))
    if how == "minimize":
        user32.ShowWindow(hwnd, win32.SW_MINIMIZE)
        return bool(user32.IsIconic(hwnd))
    if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, win32.SW_RESTORE)
        _settle(hwnd)
    if how == "restore":
        return not user32.IsZoomed(hwnd) and not user32.IsIconic(hwnd)
    work = (layout.monitor_of(rect_of(hwnd)) or layout.main).work
    left = work.left if how == "left half" else work.left + work.width // 2
    user32.SetWindowPos(hwnd, None, left, work.top, work.width // 2, work.height, win32.SWP_NOZORDER)
    _settle(hwnd)
    middle = rect_of(hwnd).center.x
    return left <= middle < left + work.width // 2


def _settle(hwnd: int, timeout: float = 0.6) -> None:
    """Wait until a window's rectangle stops changing (animations, scaling changes)."""
    deadline, last = time.perf_counter() + timeout, None
    while time.perf_counter() < deadline:
        rect = rect_of(hwnd)
        if rect == last:
            return
        last = rect
        time.sleep(0.05)
