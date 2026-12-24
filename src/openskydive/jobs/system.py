"""The parts of Windows that jobs change: Recycle Bin, screens, Do Not Disturb, slides, printers, programs.

:class:`RealWindows` is the only implementation of :class:`~openskydive.jobs.world.Windows` that touches the computer.
It decides nothing: every question to the user has been asked by the job before one of these methods is called. All
methods raise ``OSError`` when Windows refuses, because that is what the jobs handle.

Two things have no official interface. Whether Do Not Disturb is on is read from a state that Windows keeps for its own
shell, and it is switched by its button in Settings. If either does not work, the job tells the user to do it.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.wintypes as wt
import datetime as dt
import logging
import os
import re
import subprocess  # noqa: S404 - starts PowerPoint with a list of arguments, never through a shell
import threading
import time
import winreg
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import comtypes
import comtypes.client

from openskydive import screens, windows
from openskydive.jobs.world import Printer, PrintJob
from openskydive.state import Element, words
from openskydive.uia import Uia, UiaError

log = logging.getLogger(__name__)

_FO_DELETE = 3
# No progress window and no question, but Windows itself still asks before a file that does not fit into the Recycle
# Bin would be deleted for good (FOF_WANTNUKEWARNING).
_FOF = 0x0004 | 0x0010 | 0x0040 | 0x4000
_DRIVE_FIXED = 3
_SHARING_VIOLATION = 32
_INTERNAL = frozenset({0x80000000, 11, 13})  # built-in screens: internal, embedded DisplayPort, embedded UDI
_MODES = {1: "internal", 2: "clone", 4: "extend", 8: "external"}
_DND_STATE = 0x0D83063EA3BF1C75
_DND_NAMES = ("do not disturb", "ne pas déranger")
_SETTINGS_S = 8.0
# Windows' own flags for a print job: error, offline, out of paper, blocked, needs a person.
_STUCK_FLAGS = 0x2 | 0x20 | 0x40 | 0x200 | 0x400
_STUCK_AFTER = dt.timedelta(minutes=10)
_PRINTER_ERRORS = {
    3: "low paper", 4: "no paper", 5: "low toner", 6: "no toner", 7: "a door is open", 8: "paper jam",
    9: "offline", 10: "service requested", 11: "output bin full",
}  # fmt: skip


class _FileOperation(ctypes.Structure):
    _fields_ = (
        ("hwnd", wt.HWND), ("func", wt.UINT), ("source", ctypes.c_void_p), ("target", wt.LPCWSTR),
        ("flags", ctypes.c_ushort),
        ("aborted", wt.BOOL), ("names", ctypes.c_void_p), ("title", wt.LPCWSTR),
    )  # fmt: skip


class _Execute(ctypes.Structure):
    _fields_ = (
        ("size", wt.DWORD), ("mask", ctypes.c_ulong), ("hwnd", wt.HWND), ("verb", wt.LPCWSTR), ("file", wt.LPCWSTR),
        ("parameters", wt.LPCWSTR), ("directory", wt.LPCWSTR), ("show", ctypes.c_int), ("instance", wt.HINSTANCE),
        ("ids", ctypes.c_void_p), ("class_name", wt.LPCWSTR), ("class_key", wt.HKEY), ("hot_key", wt.DWORD),
        ("icon", wt.HANDLE), ("process", wt.HANDLE),
    )  # fmt: skip


@contextlib.contextmanager
def _com() -> Iterator[None]:
    """Use COM in this thread; an error of it becomes the ``OSError`` that jobs handle."""
    comtypes.CoInitialize()
    try:
        yield
    except (comtypes.COMError, AttributeError, NameError, ValueError) as exc:
        raise OSError(f"Windows did not answer: {type(exc).__name__}") from exc
    finally:
        comtypes.CoUninitialize()


def _ask_windows(query: str, names: Sequence[str]) -> list[dict[str, Any]]:
    """Return the named properties of every object that a WMI query finds. ``query`` is always a text of this module."""
    with _com():
        service = comtypes.client.CoGetObject("winmgmts:root\\cimv2", dynamic=True)
        return [{name: item.Properties_(name).Value for name in names} for item in service.ExecQuery(query)]


def _refuse(what: str, code: int = 0) -> OSError:
    return ctypes.WinError(code, what) if code else OSError(what)


def time_zone() -> str:
    """Return the IANA name of the time zone, such as Europe/Paris; empty if Windows does not say."""
    try:
        name, code = ctypes.create_unicode_buffer(128), ctypes.c_int(0)
        ctypes.WinDLL("icu.dll").ucal_getDefaultTimeZone(name, 128, ctypes.byref(code))
    except (OSError, AttributeError):
        return ""
    return name.value if code.value <= 0 and re.fullmatch(r"[A-Za-z_]+(?:/[\w+-]+)+", name.value) else ""


def _paths() -> tuple[int, list[tuple[bytes, int, int]]]:
    """Return the display mode, and adapter, source and technology of every active screen."""
    user32 = ctypes.WinDLL("user32.dll")
    count, modes, topology = ctypes.c_uint32(), ctypes.c_uint32(), ctypes.c_uint32()
    if code := user32.GetDisplayConfigBufferSizes(4, ctypes.byref(count), ctypes.byref(modes)):
        raise _refuse("the screens could not be read", code)
    paths = ctypes.create_string_buffer(72 * max(1, count.value))
    unused = ctypes.create_string_buffer(64 * max(1, modes.value))
    if code := user32.QueryDisplayConfig(
        4, ctypes.byref(count), paths, ctypes.byref(modes), unused, ctypes.byref(topology)
    ):
        raise _refuse("the screens could not be read", code)
    found = []
    for i in range(count.value):
        # DISPLAYCONFIG_PATH_INFO: source adapter (8 bytes) and id (4), then the target with its technology at 36.
        raw = paths.raw[72 * i : 72 * (i + 1)]
        found.append((raw[:8], int.from_bytes(raw[8:12], "little"), int.from_bytes(raw[36:40], "little")))
    return topology.value, found


def _internal_devices() -> set[str]:
    r"""Return the names, such as ``\\.\DISPLAY1``, of the screens that are built into the laptop."""
    user32, names = ctypes.WinDLL("user32.dll"), set()
    for adapter, source, technology in _paths()[1]:
        if technology not in _INTERNAL:
            continue
        # DISPLAYCONFIG_SOURCE_DEVICE_NAME: type 1, size 84, adapter, id, then 32 characters.
        head = (1).to_bytes(4, "little") + (84).to_bytes(4, "little") + adapter + source.to_bytes(4, "little")
        packet = ctypes.create_string_buffer(head, 84)
        if user32.DisplayConfigGetDeviceInfo(packet) == 0:
            names.add(packet.raw[20:].decode("utf-16-le").split("\0")[0])
    return names


def is_stuck(flags: int, waited: dt.timedelta) -> bool:
    """Return whether a print job needs help: Windows says so, or it has waited longer than any real print."""
    return bool(flags & _STUCK_FLAGS) or waited > _STUCK_AFTER


def best_program(found: Sequence[tuple[str, str]], name: str) -> tuple[str, str] | None:
    """Return name and version of the installed program that is meant: the exact name, else the shortest that has it."""
    wanted = words(name)
    fitting = [(n, v) for n, v in dict.fromkeys(found) if v and wanted and wanted <= words(n)]
    exact = [p for p in fitting if p[0].casefold() == name.casefold()]
    return min(exact or fitting, key=lambda p: len(p[0]), default=None)


class RealWindows:
    """Windows as it is on this computer; see :class:`openskydive.jobs.world.Windows` for each method."""

    def __init__(self, uia: Callable[[], Uia], check: Callable[[], None]) -> None:
        """Connect to the reader of controls, needed for one button in Settings, and to the stop key."""
        self._uia, self._check = uia, check
        self._awake: threading.Event | None = None

    # --- files -------------------------------------------------------------------------------------------------------

    def recycle(self, path: Path) -> None:
        """Send a file to the Recycle Bin, and make sure that it left its place."""
        if ctypes.WinDLL("kernel32.dll").GetDriveTypeW(path.anchor) != _DRIVE_FIXED:
            raise OSError("this drive has no Recycle Bin")
        # A list of names, each ended by a zero and the list by another one; the buffer adds the last.
        names = ctypes.create_unicode_buffer(f"{path}\0")
        operation = _FileOperation(None, _FO_DELETE, ctypes.addressof(names), None, _FOF, False, None, None)
        code = ctypes.WinDLL("shell32.dll").SHFileOperationW(ctypes.byref(operation))
        if code or operation.aborted or path.exists():
            raise OSError("Windows did not move it to the Recycle Bin")

    def in_use(self, path: Path) -> bool:
        """Return whether another program has the file open, by asking for it alone for a moment."""
        kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)
        kernel32.CreateFileW.restype = wt.HANDLE
        kernel32.CreateFileW.argtypes = (wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE)
        for attempt in range(2):
            handle = kernel32.CreateFileW(str(path), 0x80000000, 0, None, 3, 0, None)
            if handle not in (None, wt.HANDLE(-1).value):
                kernel32.CloseHandle(wt.HANDLE(handle))
                return (path.parent / f"~${path.name}").exists()
            if ctypes.get_last_error() != _SHARING_VIOLATION:
                return False
            if not attempt:
                time.sleep(0.2)  # a virus scanner looks at a new file only for a moment
        return True

    def selected_files(self) -> list[Path]:
        """Return the files selected in the topmost File Explorer window."""
        order = [w.hwnd for w in windows.list_windows(frozenset({os.getpid()})) if w.exe.casefold() == "explorer.exe"]
        with _com():
            opened = comtypes.client.CreateObject("Shell.Application", dynamic=True).Windows()
            by_window: dict[int, list[Path]] = {}
            for number in range(opened.Count):
                window = opened.Item(number)
                if window is None or not str(window.LocationURL or "").startswith("file:"):
                    continue
                items = window.Document.SelectedItems()
                paths = [Path(str(items.Item(i).Path)) for i in range(items.Count)]
                by_window.setdefault(int(window.HWND), []).extend(p for p in paths if p.is_file())
        return next((by_window[hwnd] for hwnd in order if by_window.get(hwnd)), [])

    # --- screens -----------------------------------------------------------------------------------------------------

    def screens(self) -> int:
        """Return how many screens are in use."""
        return len(screens.read_layout().monitors)

    def screen_mode(self) -> str:
        """Return ``extend``, ``clone``, ``internal`` or ``external``."""
        return _MODES.get(_paths()[0], "extend")

    def set_screen_mode(self, mode: str) -> None:
        """Switch how the screens are used, as Win+P does."""
        flag = next(number for number, name in _MODES.items() if name == mode)
        if code := ctypes.WinDLL("user32.dll").SetDisplayConfig(0, None, 0, None, 0x80 | flag):
            raise _refuse("the screens could not be switched", code)

    def keep_awake(self, on: bool) -> None:
        """Keep the screen on. The wish belongs to a thread, so one waits for as long as it should hold."""
        if self._awake is not None:
            self._awake.set()
            self._awake = None
        if not on:
            return
        done, ready, worked = threading.Event(), threading.Event(), [False]

        def hold() -> None:
            state = ctypes.WinDLL("kernel32.dll").SetThreadExecutionState
            worked[0] = bool(state(ctypes.c_uint32(0x80000000 | 0x1 | 0x2)))
            ready.set()
            done.wait()
            state(ctypes.c_uint32(0x80000000))

        threading.Thread(target=hold, name="keep-awake", daemon=True).start()
        if not ready.wait(2) or not worked[0]:
            done.set()
            raise OSError("Windows did not keep the screen on")
        self._awake = done

    # --- Do Not Disturb ----------------------------------------------------------------------------------------------

    def do_not_disturb(self) -> bool | None:
        """Return whether Do Not Disturb is on; ``None`` if Windows does not say."""
        try:
            query = ctypes.WinDLL("ntdll.dll").NtQueryWnfStateData
        except (OSError, AttributeError):
            return None
        name, stamp = ctypes.c_ulonglong(_DND_STATE), ctypes.c_ulong()
        value, size = ctypes.c_ulong(), ctypes.c_ulong(4)
        status = query(ctypes.byref(name), None, None, ctypes.byref(stamp), ctypes.byref(value), ctypes.byref(size))
        # 0 is off, 1 lets only priority notifications through, 2 only alarms.
        return value.value != 0 if status == 0 and size.value == 4 and value.value <= 2 else None

    def set_do_not_disturb(self, on: bool) -> bool:
        """Press the button of Do Not Disturb in Settings, and close Settings again if it was opened for that."""
        if self.do_not_disturb() is on:
            return True
        before = self._settings()
        os.startfile("ms-settings:notifications")  # noqa: S606 - a fixed address of Windows' own Settings
        deadline = time.monotonic() + _SETTINGS_S
        try:
            while time.monotonic() < deadline:
                self._check()
                time.sleep(0.4)
                for hwnd in self._settings():
                    button = self._quiet_button(hwnd)
                    if button is None:
                        continue
                    if button.on is not on:
                        self._uia().activate(button)
                    return self._became(on)
        except UiaError:
            log.warning("the button of Do Not Disturb could not be pressed")
        finally:
            for hwnd in set(self._settings()) - set(before):
                ctypes.WinDLL("user32.dll").PostMessageW(wt.HWND(hwnd), 0x0010, 0, 0)  # WM_CLOSE
        return False

    def _settings(self) -> list[int]:
        own = frozenset({os.getpid()})
        return [w.hwnd for w in windows.list_windows(own) if w.exe.casefold() == "systemsettings.exe"]

    def _quiet_button(self, hwnd: int) -> Element | None:
        controls, _ = self._uia().controls(hwnd)
        return next((e for e in controls if e.on is not None and e.name.casefold().strip() in _DND_NAMES), None)

    def _became(self, on: bool) -> bool:
        for _ in range(10):
            time.sleep(0.2)
            if self.do_not_disturb() is on:
                return True
        return False

    # --- slides ------------------------------------------------------------------------------------------------------

    def slide_windows(self) -> dict[str, str]:
        """Return on which screen PowerPoint shows the slides and the notes."""
        inside, layout = _internal_devices(), screens.read_layout()
        found: dict[str, str] = {}
        for window in windows.list_windows(frozenset({os.getpid()})):
            what = {"screenclass": "slides", "podiumparent": "notes"}.get(window.class_name.casefold())
            monitor = layout.monitor_of(window.rect) if what else None
            if what and monitor is not None:
                found[what] = "internal" if monitor.device in inside else "external"
        return found

    def start_show(self, path: Path) -> None:
        """Start PowerPoint with the slide show of a presentation."""
        place = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\powerpnt.exe"
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, place) as key:
            program = Path(str(winreg.QueryValue(key, None)).strip('"'))
        if program.name.casefold() != "powerpnt.exe" or not program.is_file():
            raise OSError("PowerPoint is not installed")
        subprocess.Popen([str(program), "/S", str(path)])  # noqa: S603 - a list, no shell; the file is the user's

    # --- printers ----------------------------------------------------------------------------------------------------

    def printers(self) -> list[Printer]:
        """Return the installed printers with what Windows knows about their trouble."""
        names = ("Name", "Default", "WorkOffline", "PrinterStatus", "DetectedErrorState")
        listed = _ask_windows("SELECT * FROM Win32_Printer", names)
        found = []
        for item in listed:
            error = int(item["DetectedErrorState"] or 0)
            offline = bool(item["WorkOffline"]) or int(item["PrinterStatus"] or 0) == 7 or error == 9
            problem = "" if error == 9 else _PRINTER_ERRORS.get(error, "")
            found.append(Printer(str(item["Name"]), bool(item["Default"]), offline, problem))
        return found

    def print_jobs(self) -> list[PrintJob]:
        """Return what waits to be printed."""
        names = ("Name", "JobId", "Document", "JobStatus", "StatusMask", "TimeSubmitted")
        listed = _ask_windows("SELECT * FROM Win32_PrintJob", names)
        found = []
        for item in listed:
            stamp = re.match(r"\d{14}", str(item["TimeSubmitted"] or ""))
            waited = dt.datetime.now() - dt.datetime.strptime(stamp[0], "%Y%m%d%H%M%S") if stamp else dt.timedelta()
            stuck = is_stuck(int(item["StatusMask"] or 0), waited)
            # "Name" is the name of the printer, a comma, and the number.
            printer = str(item["Name"]).rsplit(",", 1)[0]
            status = str(item["JobStatus"] or "")
            found.append(PrintJob(printer, int(item["JobId"]), str(item["Document"] or ""), status, stuck))
        return found

    def cancel_print(self, job: PrintJob) -> None:
        """Take one document out of the queue of its printer."""
        spool, handle = ctypes.WinDLL("winspool.drv", use_last_error=True), wt.HANDLE()
        if not spool.OpenPrinterW(wt.LPCWSTR(job.printer), ctypes.byref(handle), None):
            raise _refuse("the printer could not be opened", ctypes.get_last_error())
        try:
            if not spool.SetJobW(handle, wt.DWORD(job.number), 0, None, 5):  # JOB_CONTROL_DELETE
                raise _refuse("the document could not be cancelled", ctypes.get_last_error())
        finally:
            spool.ClosePrinter(handle)

    def set_default_printer(self, name: str) -> None:
        """Make a printer the default."""
        spool = ctypes.WinDLL("winspool.drv", use_last_error=True)
        if not spool.SetDefaultPrinterW(wt.LPCWSTR(name)):
            raise _refuse("the default printer could not be changed", ctypes.get_last_error())

    def restart_spooler(self) -> bool:
        """Restart the print service. Windows shows its administrator prompt, which only the user can answer."""
        shell = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        info = _Execute(mask=0x40 | 0x400, verb="runas", file=str(shell), show=0)  # keep the process, no error window
        info.size = ctypes.sizeof(info)
        info.parameters = "-NoProfile -NonInteractive -Command Restart-Service -Name Spooler -Force -ErrorAction Stop"
        if not ctypes.WinDLL("shell32.dll").ShellExecuteExW(ctypes.byref(info)) or not info.process:
            return False  # the user said no
        kernel32, process, code = ctypes.WinDLL("kernel32.dll"), wt.HANDLE(info.process), wt.DWORD(1)
        try:
            for _ in range(120):
                self._check()
                if kernel32.WaitForSingleObject(process, 500) == 0:
                    break
            kernel32.GetExitCodeProcess(process, ctypes.byref(code))
        finally:
            kernel32.CloseHandle(process)
        found = _ask_windows("SELECT State FROM Win32_Service WHERE Name='Spooler'", ("State",))
        return code.value == 0 and any(item["State"] == "Running" for item in found)

    def test_page(self, name: str) -> None:
        """Print the Windows test page."""
        with _com():
            service = comtypes.client.CoGetObject("winmgmts:root\\cimv2", dynamic=True)
            for item in service.ExecQuery("SELECT * FROM Win32_Printer"):
                if str(item.Properties_("Name").Value) == name:
                    if int(item.ExecMethod_("PrintTestPage").Properties_("ReturnValue").Value) != 0:
                        raise OSError("the printer took no test page")
                    return
        raise OSError("the printer is gone")

    # --- programs ----------------------------------------------------------------------------------------------------

    def installed_version(self, name: str) -> tuple[str, str] | None:
        """Return the full name and the version of an installed program, from the list that Settings shows."""
        place, found = r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall", list[tuple[str, str]]()
        for root, view in (
            (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_64KEY),
            (winreg.HKEY_LOCAL_MACHINE, winreg.KEY_WOW64_32KEY),
            (winreg.HKEY_CURRENT_USER, 0),
        ):
            with contextlib.suppress(OSError), winreg.OpenKey(root, place, 0, winreg.KEY_READ | view) as key:
                for number in range(winreg.QueryInfoKey(key)[0]):
                    with contextlib.suppress(OSError), winreg.OpenKey(key, winreg.EnumKey(key, number)) as entry:
                        shown = str(winreg.QueryValueEx(entry, "DisplayName")[0])
                        found.append((shown, str(winreg.QueryValueEx(entry, "DisplayVersion")[0])))
        return best_program(found, name)
