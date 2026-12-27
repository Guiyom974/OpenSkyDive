"""Lists, focuses and moves top-level windows, and tells when Windows itself is asking the user something."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import functools
import logging
import os
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PureWindowsPath

import psutil

from openskydive import win32
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.state import Window
from openskydive.win32 import advapi32, dwmapi, kernel32, user32

log = logging.getLogger(__name__)

_QUERY_LIMITED = 0x1000
_TOKEN_QUERY, _TOKEN_ELEVATION = 0x8, 20
# Parts of the Windows shell that count as windows but are not something a person would call one.
_SHELL_CLASSES = frozenset(
    {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd", "Windows.UI.Core.CoreWindow"}
)
# Prompts of Windows itself that may also appear on the normal desktop: UAC with dimming switched off, and the
# credential prompt.
_WINDOWS_PROMPTS = frozenset({"consent.exe", "credentialuibroker.exe"})

_process_cache: dict[int, tuple[str, bool]] = {}
_store_exe_cache: dict[tuple[int, int], tuple[int, int, str]] = {}


def _process_info(pid: int) -> tuple[str, bool]:
    """Return a process's program name and whether it runs as administrator."""
    if pid in _process_cache:
        return _process_cache[pid]
    exe, elevated = "", False
    handle = kernel32.OpenProcess(_QUERY_LIMITED, False, pid)
    if not handle:
        # Processes of the system, such as consent.exe of UAC, cannot be opened; their name still tells a prompt.
        # Process 0 is no program: a window that is gone has it.
        exe = _name_from_snapshot(pid) if pid else ""
    else:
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


def _name_from_snapshot(pid: int) -> str:
    """Return the program name of a process that cannot be opened, from Windows' list of processes; empty if gone."""
    try:
        return psutil.Process(pid).name()
    except psutil.Error as exc:
        log.debug("no name for process %d: %s", pid, exc)
        return ""


@functools.cache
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


def describe(
    hwnd: int,
    *,
    pid: int | None = None,
    title: str | None = None,
    cls: str | None = None,
) -> Window:
    """Read one window's current state, reusing already-fetched fields when supplied (CR53)."""
    resolved_pid = _pid_of(hwnd) if pid is None else pid
    exe, elevated = _process_info(resolved_pid)
    if exe.casefold() == "applicationframehost.exe":
        exe = _store_app_exe(hwnd, resolved_pid) or exe
    return Window(
        hwnd=hwnd,
        title=win32.window_text(hwnd) if title is None else title,
        exe=exe,
        pid=resolved_pid,
        rect=rect_of(hwnd),
        class_name=win32.class_name(hwnd) if cls is None else cls,
        minimized=bool(user32.IsIconic(hwnd)),
        maximized=bool(user32.IsZoomed(hwnd)),
        elevated=elevated and not running_as_administrator(),
    )


def _store_app_exe(hwnd: int, frame_pid: int | None = None) -> str:
    """Return the real program behind a Store app's frame window, verified against HWND reuse (CR53)."""
    resolved_pid = _pid_of(hwnd) if frame_pid is None else frame_pid
    key = (hwnd, resolved_pid)
    if (cached := _store_exe_cache.get(key)) is not None:
        child_hwnd, child_pid, cached_exe = cached
        if user32.IsChild(hwnd, child_hwnd) and _pid_of(child_hwnd) == child_pid:
            return cached_exe
        _store_exe_cache.pop(key, None)
    found_child, found_pid, found = 0, 0, ""

    def visit(child: int, _data: int) -> bool:
        nonlocal found_child, found_pid, found
        pid = _pid_of(child)
        if pid != resolved_pid:
            found_child, found_pid, found = child, pid, _process_info(pid)[0]
            return False
        return True

    user32.EnumChildWindows(hwnd, win32.ENUM_WINDOWS_PROC(visit), 0)
    if found:
        if len(_store_exe_cache) >= 256:
            _store_exe_cache.clear()
        _store_exe_cache[key] = (found_child, found_pid, found)
    return found


def _top_level() -> list[int]:
    handles: list[int] = []

    def visit(hwnd: int, _data: int) -> bool:
        handles.append(hwnd)
        return True

    user32.EnumWindows(win32.ENUM_WINDOWS_PROC(visit), 0)
    return handles


def list_windows(own_pids: frozenset[int] = frozenset(), *, handles: Sequence[int] | None = None) -> list[Window]:
    """Return the windows a person would see in Alt+Tab, front to back.

    Args:
        own_pids: Processes whose windows are left out, so the assistant cannot operate itself.
        handles: Optional pre-enumerated top-level handles to avoid duplicate ``EnumWindows`` walks (CR53).
    """
    found = []
    for hwnd in _top_level() if handles is None else handles:
        if not user32.IsWindowVisible(hwnd) or _is_cloaked(hwnd):
            continue
        pid = _pid_of(hwnd)
        if pid in own_pids:
            continue
        style = user32.GetWindowLongPtrW(hwnd, win32.GWL_EXSTYLE)
        owner = user32.GetWindow(hwnd, win32.GW_OWNER)
        cls = win32.class_name(hwnd)
        if style & win32.WS_EX_TOOLWINDOW or (owner and user32.IsWindowVisible(owner) and cls != "#32770"):
            continue
        if cls in _SHELL_CLASSES:
            continue
        title = win32.window_text(hwnd)
        if not title.strip():
            continue
        found.append(describe(hwnd, pid=pid, title=title, cls=cls))
    return found


def _is_dialog(hwnd: int) -> bool:
    return win32.class_name(hwnd) == "#32770"


def popups_of(
    window: Window, own_pids: frozenset[int] = frozenset(), *, handles: Sequence[int] | None = None
) -> list[int]:
    """Return open menus, dropdowns and dialogs that belong to ``window``, front to back.

    They are separate top-level windows, so looking only inside ``window`` would miss them.
    """
    found = []
    for hwnd in _top_level() if handles is None else handles:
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


@dataclass(frozen=True)
class FocusState:
    """Foreground window, thread focus, caret rectangle, and cursor position (CR17)."""

    hwnd: int
    thread_id: int = 0
    focus_hwnd: int = 0
    caret_hwnd: int = 0
    caret_rect: Rect | None = None
    cursor: Point | None = None


def capture_focus(own_pids: frozenset[int] = frozenset()) -> FocusState:
    """Read the foreground window, focused control, caret, and cursor without activating anything."""
    hwnd = foreground(own_pids)
    cursor_pt = wt.POINT()
    cursor = Point(cursor_pt.x, cursor_pt.y) if user32.GetCursorPos(ctypes.byref(cursor_pt)) else None
    if not hwnd:
        return FocusState(hwnd=0, cursor=cursor)
    thread_id = int(user32.GetWindowThreadProcessId(hwnd, None) or 0)
    focus_hwnd, caret_hwnd, caret_rect = 0, 0, None
    if thread_id:
        info = win32.GUITHREADINFO()
        info.cbSize = ctypes.sizeof(win32.GUITHREADINFO)
        if user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
            focus_hwnd = int(info.hwndFocus or 0)
            caret_hwnd = int(info.hwndCaret or 0)
            if caret_hwnd:
                rc = info.rcCaret
                caret_rect = Rect(rc.left, rc.top, rc.right, rc.bottom)
    return FocusState(
        hwnd=hwnd,
        thread_id=thread_id,
        focus_hwnd=focus_hwnd,
        caret_hwnd=caret_hwnd,
        caret_rect=caret_rect,
        cursor=cursor,
    )


def restore_focus(state: FocusState, own_pids: frozenset[int] = frozenset()) -> bool:
    """Give focus back to ``state.hwnd`` (and its focused control if changed); return whether it is in front."""
    if not state.hwnd or not exists(state.hwnd):
        return False
    ok = True if foreground(own_pids) == state.hwnd else focus(state.hwnd)
    if ok and state.focus_hwnd and exists(state.focus_hwnd) and state.thread_id:
        info = win32.GUITHREADINFO()
        info.cbSize = ctypes.sizeof(win32.GUITHREADINFO)
        if (
            user32.GetGUIThreadInfo(state.thread_id, ctypes.byref(info))
            and int(info.hwndFocus or 0) != state.focus_hwnd
        ):
            own = kernel32.GetCurrentThreadId()
            attached = state.thread_id != own and user32.AttachThreadInput(own, state.thread_id, True)
            try:
                user32.SetFocus(state.focus_hwnd)
            finally:
                if attached:
                    user32.AttachThreadInput(own, state.thread_id, False)
    return ok


def show_no_activate(hwnd: int) -> None:
    """Restore a minimized window without taking the foreground (CR17)."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, win32.SW_SHOWNOACTIVATE)


def input_desktop() -> str:
    """Return the name of the desktop that receives input now: ``Default`` normally.

    The secure desktop of UAC and of the sign-in screen (``Winlogon``) cannot be opened by a normal process, so it
    shows as an empty name.
    """
    handle = user32.OpenInputDesktop(0, False, win32.DESKTOP_READOBJECTS)
    if not handle:
        return ""
    try:
        name, needed = ctypes.create_unicode_buffer(256), wt.DWORD()
        if not user32.GetUserObjectInformationW(
            handle, win32.UOI_NAME, name, ctypes.sizeof(name), ctypes.byref(needed)
        ):
            return ""
        return name.value
    finally:
        user32.CloseDesktop(handle)


def windows_is_asking(own_pids: frozenset[int] = frozenset()) -> bool:
    """Return whether Windows shows a prompt of its own that the user must answer, such as UAC (CR22).

    Input sent meanwhile would not reach the secure desktop, and the user may be typing a password there.
    """
    if input_desktop().casefold() != "default":
        return True
    front = foreground(own_pids)
    return bool(front) and describe(front).exe.casefold() in _WINDOWS_PROMPTS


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


def _maximize_no_activate(hwnd: int, work: Rect) -> bool:
    """Size ``hwnd`` to fill ``work`` without activating it or stealing focus (CR17)."""
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, win32.SW_SHOWNOACTIVATE)
        _settle(hwnd)
    flags = win32.SWP_NOZORDER | win32.SWP_NOACTIVATE
    for _ in range(2):
        user32.SetWindowPos(hwnd, None, work.left, work.top, work.width, work.height, flags)
        _settle(hwnd)
    if user32.IsZoomed(hwnd):
        return True
    placed = rect_of(hwnd)
    return work.area > 0 and placed.intersect(work).area >= work.area * 0.9


def move_to(hwnd: int, monitor: Monitor, layout: Layout, *, activate: bool = True) -> bool:
    """Move a window to ``monitor`` and return whether most of it is now there.

    A maximised window is restored first and maximised again afterwards. The size is kept in relation to the monitor's
    scaling and limited to its work area. When ``activate`` is ``False``, restoring and resizing avoid stealing focus.
    """
    maximized = bool(user32.IsZoomed(hwnd))
    if maximized or user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, win32.SW_RESTORE if activate else win32.SW_SHOWNOACTIVATE)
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
        if activate:
            user32.ShowWindow(hwnd, win32.SW_MAXIMIZE)
            _settle(hwnd)
        else:
            _maximize_no_activate(hwnd, work)
    return layout.monitor_of(rect_of(hwnd)) == monitor


def arrange(hwnd: int, how: str, layout: Layout, *, activate: bool = True) -> bool:
    """Maximize, minimize, restore, close a window or put it on one half of its screen; return whether that worked.

    Closing only asks the app, like a click on its X: it may still want to know about unsaved changes.
    When ``activate`` is ``False``, minimizes, maximizes, restores and snaps avoid stealing the foreground (CR17).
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
        if activate:
            user32.ShowWindow(hwnd, win32.SW_MAXIMIZE)
            _settle(hwnd)
            return bool(user32.IsZoomed(hwnd))
        if user32.IsZoomed(hwnd):
            return True
        work = (layout.monitor_of(rect_of(hwnd)) or layout.main).work
        return _maximize_no_activate(hwnd, work)
    if how == "minimize":
        user32.ShowWindow(hwnd, win32.SW_MINIMIZE if activate else win32.SW_SHOWMINNOACTIVE)
        return bool(user32.IsIconic(hwnd))
    if user32.IsZoomed(hwnd) or user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, win32.SW_RESTORE if activate else win32.SW_SHOWNOACTIVATE)
        _settle(hwnd)
    if how == "restore":
        return not user32.IsZoomed(hwnd) and not user32.IsIconic(hwnd)
    work = (layout.monitor_of(rect_of(hwnd)) or layout.main).work
    left = work.left if how == "left half" else work.left + work.width // 2
    flags = win32.SWP_NOZORDER if activate else (win32.SWP_NOZORDER | win32.SWP_NOACTIVATE)
    user32.SetWindowPos(hwnd, None, left, work.top, work.width // 2, work.height, flags)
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
