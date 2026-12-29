"""The controls of this computer: screen, sound, radios, power, recycle bin, clipboard and what it says about itself.

:class:`Machine` is the one place that touches them, so that tests use a stand-in and never change a real computer.
Every change is read back from Windows, and the method returns what is true afterwards. What a person asks for in words
is understood by :mod:`openskydive.everyday`; nothing here asks questions or decides whether something is allowed.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import ctypes.wintypes as wt
import datetime as dt
import logging
import platform
import shutil
import socket
import threading
import time
import winreg
from collections import Counter
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import comtypes
import comtypes.client
import psutil

from openskydive import mixer, newfolder, playing, screens, shell, windows
from openskydive.com import apart
from openskydive.geometry import Rect
from openskydive.win32 import advapi32, kernel32, ntdll, shell32, user32

log = logging.getLogger(__name__)

RadioKind = Literal["wifi", "bluetooth"]

_THEME = r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
_CONSENT = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore"
_THEME_VALUES = ("AppsUseLightTheme", "SystemUsesLightTheme")
_HWND_BROADCAST, _WM_SETTINGCHANGE, _WM_SYSCOMMAND, _SMTO_ABORTIFHUNG = 0xFFFF, 0x1A, 0x112, 2
_SC_MONITORPOWER, _MONITOR_OFF = 0xF170, 2
_CF_UNICODETEXT = 13
_NO_CONFIRMATION_PROGRESS_SOUND = 0x7
_TOKEN_ADJUST_PRIVILEGES, _TOKEN_QUERY, _SE_PRIVILEGE_ENABLED = 0x20, 0x8, 2
_EWX_LOGOFF = 0
# "Other, planned": what the event log shows as the reason.
_PLANNED = 0x80000000
_NO_SHUTDOWN_IN_PROGRESS = 1116
_ES_CONTINUOUS, _ES_SYSTEM, _ES_DISPLAY = 0x80000000, 1, 2
_UNKNOWN_CHARGE, _NO_BATTERY = 255, 128
_ANSWER_S = 6.0
_ALL_PROCESSES, _TOO_SMALL = 5, -0x3FFFFFFC


class MachineError(RuntimeError):
    """Windows did not do or tell something; the message can be shown to the user."""


@dataclass(frozen=True)
class Battery:
    """The charge in percent, whether the charger is in, and the minutes left on battery if Windows knows."""

    percent: int
    plugged_in: bool
    minutes_left: int | None = None


@dataclass(frozen=True)
class Network:
    """The connection in use: its name, whether it is Wi-Fi, and whether it reaches the internet."""

    name: str = ""
    wifi: bool = False
    internet: bool = False


@dataclass(frozen=True)
class Space:
    """How full a drive is, in bytes."""

    name: str
    free: int
    total: int


@dataclass(frozen=True)
class Load:
    """How busy the computer is, and with what."""

    cpu_percent: int
    memory_percent: int
    memory_total: int
    # The programs that use most of the processor and most of the memory, with their share in percent and bytes.
    busiest: tuple[tuple[str, int], ...] = ()
    largest: tuple[tuple[str, int], ...] = ()


class _Rubbish(ctypes.Structure):
    """Windows' ``SHQUERYRBINFO``."""

    _fields_ = [("size", wt.DWORD), ("bytes", ctypes.c_int64), ("items", ctypes.c_int64)]


class _Power(ctypes.Structure):
    """Windows' ``SYSTEM_POWER_STATUS``."""

    _fields_ = [
        ("line", ctypes.c_ubyte),
        ("flag", ctypes.c_ubyte),
        ("percent", ctypes.c_ubyte),
        ("saver", ctypes.c_ubyte),
        ("seconds", wt.DWORD),
        ("full_seconds", wt.DWORD),
    ]


class _Name(ctypes.Structure):
    """Windows' ``UNICODE_STRING``."""

    _fields_ = [("length", wt.USHORT), ("room", wt.USHORT), ("text", ctypes.c_void_p)]

    def __str__(self) -> str:
        return ctypes.wstring_at(self.text, self.length // 2) if self.text else ""


class _Process(ctypes.Structure):
    """The beginning of Windows' ``SYSTEM_PROCESS_INFORMATION``."""

    _fields_ = [
        ("next_entry", wt.ULONG),
        ("threads", wt.ULONG),
        ("private_bytes", ctypes.c_int64),
        ("hard_faults", wt.ULONG),
        ("most_threads", wt.ULONG),
        ("cycles", ctypes.c_uint64),
        ("created", ctypes.c_int64),
        ("user_time", ctypes.c_int64),
        ("kernel_time", ctypes.c_int64),
        ("name", _Name),
        ("priority", wt.LONG),
        ("pid", ctypes.c_size_t),
    ]


class _Privilege(ctypes.Structure):
    """Windows' ``TOKEN_PRIVILEGES`` with one entry."""

    _pack_ = 4
    _fields_ = [("count", wt.DWORD), ("luid", ctypes.c_int64), ("attributes", wt.DWORD)]


class Machine:
    """The real computer. Methods raise :class:`MachineError`, and the sound and media ones their own errors."""

    def __init__(self) -> None:
        """Touch nothing yet."""
        self._awake: threading.Event | None = None

    # --- sound and media ---------------------------------------------------------------------------------------------

    def level(self, side: mixer.Side = "speakers") -> mixer.Level:
        """Return the volume of the loudspeakers or the microphone."""
        return mixer.level(side)

    def set_level(self, percent: int, side: mixer.Side = "speakers") -> mixer.Level:
        """Set the volume; return what it is now."""
        return mixer.set_level(percent, side)

    def set_muted(self, muted: bool, side: mixer.Side = "speakers") -> mixer.Level:
        """Mute or unmute; return what it is now."""
        return mixer.set_muted(muted, side)

    def app_levels(self) -> list[mixer.AppLevel]:
        """Return the programs in the volume mixer."""
        return mixer.apps()

    def set_app_level(self, exe: str, percent: int) -> int | None:
        """Set the volume of one program; return what it is now, or ``None`` if it plays nothing."""
        return mixer.set_app_level(exe, percent)

    def track(self) -> playing.Track | None:
        """Return what plays or is paused."""
        return playing.now()

    def media(self, do: playing.Command, value: float = 0.0, player: str = "") -> playing.Answer | None:
        """Tell the player to do something; ``None`` if there is none."""
        return playing.command(do, value, player)

    # --- the screen --------------------------------------------------------------------------------------------------

    def brightness(self) -> int | None:
        """Return the brightness of the built-in screen in percent, or ``None`` if Windows cannot tell."""
        return _wmi("SELECT CurrentBrightness FROM WmiMonitorBrightness WHERE Active=TRUE", _current_brightness)

    def set_brightness(self, percent: int) -> int | None:
        """Set the brightness of the built-in screen; return what it is now, or ``None`` if it cannot be set."""
        wanted = min(max(percent, 0), 100)

        def change(items: list[Any]) -> bool:
            for item in items:
                values = item.Methods_.Item("WmiSetBrightness").InParameters.SpawnInstance_()
                values.Properties_.Item("Timeout").Value = 1
                values.Properties_.Item("Brightness").Value = wanted
                item.ExecMethod_("WmiSetBrightness", values)
            return bool(items)

        if not _wmi("SELECT * FROM WmiMonitorBrightnessMethods WHERE Active=TRUE", change):
            return None
        until = time.monotonic() + 1.5
        # The screen only has some steps, so the nearest one is as good as it gets.
        while (now := self.brightness()) is not None and abs(now - wanted) > 5 and time.monotonic() < until:
            time.sleep(0.1)
        return now

    def folder(self, name: str) -> Path | None:
        """Return one of the user's own folders by its key in :data:`openskydive.shell.FOLDERS`."""
        return shell.folder_of(name)

    def new_folder(self, parent: Path, name: str) -> Path:
        """Make the folder ``name`` directly in ``parent`` and return it.

        Raises:
            FileExistsError: if something there has that name already; it is not touched.
            MachineError: if the name is not one for a folder, or Windows refuses.
        """
        if why := newfolder.problem(name):
            raise MachineError(f"that name cannot be used: {why}")
        path = parent / name
        try:
            path.mkdir()
        except FileExistsError:
            raise
        except OSError as exc:
            raise MachineError("Windows did not let me make a folder there") from exc
        return path

    def remove_empty_folder(self, path: Path) -> None:
        """Remove a folder that was just made, only if nothing is in it.

        Raises:
            MachineError: if something is in it by now, or it is gone.
        """
        try:
            path.rmdir()
        except OSError as exc:
            raise MachineError("the folder is not empty any more, so I left it") from exc

    def is_dark(self) -> bool:
        """Return whether apps are shown in dark colours."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _THEME) as key:
                return winreg.QueryValueEx(key, _THEME_VALUES[0])[0] == 0
        except FileNotFoundError:
            return False

    def set_dark(self, dark: bool) -> bool:
        """Switch apps and the taskbar to dark or light colours; return whether they are dark now."""
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _THEME, 0, winreg.KEY_SET_VALUE) as key:
                for value in _THEME_VALUES:
                    winreg.SetValueEx(key, value, 0, winreg.REG_DWORD, 0 if dark else 1)
        except OSError as exc:
            raise MachineError("Windows did not let me change its colours") from exc
        name, answer = ctypes.create_unicode_buffer("ImmersiveColorSet"), ctypes.c_ssize_t()
        address = ctypes.cast(name, ctypes.c_void_p).value or 0
        # With a time limit, because one hung program would hold it up.
        user32.SendMessageTimeoutW(
            _HWND_BROADCAST, _WM_SETTINGCHANGE, 0, address, _SMTO_ABORTIFHUNG, 200, ctypes.byref(answer)
        )
        return self.is_dark()

    def screen_off(self) -> None:
        """Switch the screens off; the next key or mouse movement switches them on again."""
        user32.PostMessageW(_HWND_BROADCAST, _WM_SYSCOMMAND, _SC_MONITORPOWER, _MONITOR_OFF)

    def screenshot(self, window: int = 0) -> Path:
        """Save a picture of all screens, or of one ``window``, among the user's screenshots; return its path."""
        if window:
            region = windows.rect_of(window)
        else:
            rects = [monitor.rect for monitor in screens.read_layout().monitors]
            region = Rect(
                min(r.left for r in rects),
                min(r.top for r in rects),
                max(r.right for r in rects),
                max(r.bottom for r in rects),
            )
        folder = self.screenshots()
        path = folder / f"Screenshot {dt.datetime.now():%Y-%m-%d %H%M%S}.png"
        try:
            folder.mkdir(parents=True, exist_ok=True)
            screens.capture(region).save(path)
        except OSError as exc:
            raise MachineError("the screenshot could not be saved") from exc
        return path

    def screenshots(self) -> Path:
        """Return the folder where Windows keeps screenshots."""
        pictures = shell.folder_of("pictures") or Path.home() / "Pictures"
        return shell.folder_of("screenshots") or pictures / "Screenshots"

    # --- power and session -------------------------------------------------------------------------------------------

    def battery(self) -> Battery | None:
        """Return the state of the battery, or ``None`` for a computer without one."""
        state = _Power()
        if not kernel32.GetSystemPowerStatus(ctypes.byref(state)):
            raise MachineError("Windows does not tell the state of the battery")
        if state.percent == _UNKNOWN_CHARGE or (state.flag != _UNKNOWN_CHARGE and state.flag & _NO_BATTERY):
            return None
        left = state.seconds // 60 if state.seconds != 0xFFFFFFFF else None
        return Battery(state.percent, state.line == 1, left)

    def lock(self) -> None:
        """Lock the session, as Windows+L does."""
        if not user32.LockWorkStation():
            raise MachineError("Windows did not lock the computer")

    def sleep(self) -> None:
        """Put the computer to sleep. Returns when it is awake again."""
        _allow_shutdown()
        if not ctypes.WinDLL("powrprof", use_last_error=True).SetSuspendState(False, False, False):
            raise MachineError("Windows did not go to sleep")

    def shut_down(self, seconds: int, *, restart: bool = False) -> None:
        """Shut down or restart after ``seconds``. Programs are not forced, so one with unsaved work can hold it up."""
        _allow_shutdown()
        note = 'OpenSkyDive: you asked for this. Say "cancel the shutdown" to stop it.'
        if not advapi32.InitiateSystemShutdownExW(None, note, max(seconds, 0), False, restart, _PLANNED):
            raise MachineError("Windows did not accept it; perhaps a shutdown is already waiting")

    def cancel_shutdown(self) -> bool:
        """Cancel a waiting shutdown or restart; return whether there was one."""
        _allow_shutdown()
        if advapi32.AbortSystemShutdownW(None):
            return True
        if ctypes.get_last_error() == _NO_SHUTDOWN_IN_PROGRESS:
            return False
        raise MachineError("Windows did not cancel the shutdown")

    def sign_out(self) -> None:
        """Sign the user out. Programs may ask about unsaved work."""
        if not user32.ExitWindowsEx(_EWX_LOGOFF, _PLANNED):
            raise MachineError("Windows did not sign you out")

    def keep_awake(self, hours: float) -> None:
        """Keep the computer and its screen on for ``hours``; 0 lets them rest again."""
        if self._awake is not None:
            self._awake.set()
            self._awake = None
        if hours <= 0:
            return
        over = self._awake = threading.Event()

        def hold() -> None:
            # Windows ties this to the thread, so the thread has to live as long as it is wanted.
            kernel32.SetThreadExecutionState(_ES_CONTINUOUS | _ES_SYSTEM | _ES_DISPLAY)
            over.wait(hours * 3600)
            kernel32.SetThreadExecutionState(_ES_CONTINUOUS)

        threading.Thread(target=hold, name="keep-awake", daemon=True).start()

    # --- radios and network ------------------------------------------------------------------------------------------

    def radio(self, kind: RadioKind) -> bool | None:
        """Return whether Wi-Fi or Bluetooth is on; ``None`` if this computer has no such radio."""

        async def look() -> bool | None:
            found = await _radio(kind)
            return _is_on(found) if found is not None else None

        return _wait(look())

    def set_radio(self, kind: RadioKind, on: bool) -> bool | None:
        """Switch Wi-Fi or Bluetooth; return whether it is on now, or ``None`` if there is no such radio."""

        async def change() -> bool | None:
            from winrt.windows.devices.radios import RadioAccessStatus, RadioState

            found = await _radio(kind)
            if found is None:
                return None
            if await found.set_state_async(RadioState.ON if on else RadioState.OFF) != RadioAccessStatus.ALLOWED:
                return _is_on(found)
            for _ in range(30):
                if _is_on(found) == on:
                    break
                await asyncio.sleep(0.1)
            return _is_on(found)

        return _wait(change())

    def network(self) -> Network:
        """Return the connection in use; an empty name when there is none."""
        try:
            from winrt.windows.networking.connectivity import NetworkConnectivityLevel, NetworkInformation

            profile = NetworkInformation.get_internet_connection_profile()
            if profile is None:
                return Network()
            details = profile.wlan_connection_profile_details
            name = (details.get_connected_ssid() if details is not None else "") or profile.profile_name
            online = profile.get_network_connectivity_level() == NetworkConnectivityLevel.INTERNET_ACCESS
            return Network(name or "", details is not None, online)
        except (ImportError, OSError) as exc:
            raise MachineError("Windows does not tell about the network") from exc

    def address(self) -> str:
        """Return the address of this computer in its own network, or nothing when it is in none."""
        with contextlib.suppress(OSError), socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            # Choosing a route sends nothing; 192.0.2.1 is reserved for documentation and never answers.
            probe.connect(("192.0.2.1", 9))
            return str(probe.getsockname()[0])
        return ""

    # --- what the computer says about itself -------------------------------------------------------------------------

    def drives(self) -> list[Space]:
        """Return how full each drive is."""
        found = []
        for drive in shell.drives():
            with contextlib.suppress(OSError):
                usage = shutil.disk_usage(drive.root)
                found.append(Space(f"{drive.root[0]}:", usage.free, usage.total))
        return found

    def load(self) -> Load:
        """Measure for half a second how busy the computer is, and with which programs."""
        before, started = {pid: spent for pid, _name, spent, _size in _programs()}, time.perf_counter()
        psutil.cpu_percent()
        time.sleep(0.5)
        total, listed = psutil.cpu_percent(), _programs()
        passed = (time.perf_counter() - started) * (psutil.cpu_count() or 1)
        cpu: Counter[str] = Counter()
        memory: Counter[str] = Counter()
        for pid, name, spent, size in listed:
            cpu[name] += round((spent - before.get(pid, spent)) / passed * 1000)
            memory[name] += size
        used = psutil.virtual_memory()
        busiest = tuple((name, round(share / 10)) for name, share in cpu.most_common(3) if share >= 10)
        return Load(round(total), round(used.percent), used.total, busiest, tuple(memory.most_common(3)))

    def users_of(self, device: Literal["webcam", "microphone"]) -> tuple[str, ...]:
        """Return the programs that use the camera or the microphone now, as the privacy page of Windows knows them."""
        found = []
        with contextlib.suppress(OSError), winreg.OpenKey(winreg.HKEY_CURRENT_USER, rf"{_CONSENT}\{device}") as root:
            for name in _keys_in(root):
                if name != "NonPackaged":
                    if _is_using(root, name):
                        found.append(name.partition("_")[0])
                    continue
                with winreg.OpenKey(root, name) as others:
                    # A path with "#" for each backslash.
                    found += [path.rpartition("#")[2] for path in _keys_in(others) if _is_using(others, path)]
        return tuple(found)

    def running_since(self) -> dt.datetime:
        """Return when Windows started."""
        return dt.datetime.fromtimestamp(psutil.boot_time())

    def about(self) -> tuple[str, str]:
        """Return the name of this computer and its version of Windows."""
        build = platform.version()
        release = "11" if int(build.rpartition(".")[2] or 0) >= 22000 else platform.release()
        return platform.node(), f"Windows {release} ({build})"

    # --- recycle bin, windows and clipboard --------------------------------------------------------------------------

    def rubbish(self) -> tuple[int, int]:
        """Return how many things are in the Recycle Bin and their size in bytes."""
        state = _Rubbish(ctypes.sizeof(_Rubbish))
        if shell32.SHQueryRecycleBinW(None, ctypes.byref(state)) != 0:
            raise MachineError("Windows does not tell what is in the Recycle Bin")
        return state.items, state.bytes

    def empty_rubbish(self) -> tuple[int, int]:
        """Delete for good what is in the Recycle Bin; return what is left in it."""
        shell32.SHEmptyRecycleBinW(None, None, _NO_CONFIRMATION_PROGRESS_SOUND)
        return self.rubbish()

    def minimize_all(self) -> None:
        """Minimize every window, so that the desktop shows."""
        self._shell_command("MinimizeAll")

    def restore_all(self) -> None:
        """Bring back the windows that :meth:`minimize_all` minimized."""
        self._shell_command("UndoMinimizeALL")

    @staticmethod
    def _shell_command(name: str) -> None:
        def call() -> None:
            getattr(comtypes.client.CreateObject("Shell.Application", dynamic=True), name)()

        try:
            apart(call)
        except (OSError, comtypes.COMError) as exc:
            raise MachineError("Windows did not arrange the windows") from exc

    def clipboard(self) -> str:
        """Return the text on the clipboard; empty if there is none."""
        with _clipboard():
            handle = user32.GetClipboardData(_CF_UNICODETEXT)
            pointer = kernel32.GlobalLock(handle) if handle else None
            if not pointer:
                return ""
            try:
                return ctypes.wstring_at(pointer)
            finally:
                kernel32.GlobalUnlock(handle)

    def clear_clipboard(self) -> None:
        """Take everything off the clipboard."""
        with _clipboard():
            user32.EmptyClipboard()


@contextlib.contextmanager
def _clipboard() -> Any:
    # Another program may be using it for a moment.
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.03)
    else:
        raise MachineError("another program is using the clipboard")
    try:
        yield
    finally:
        user32.CloseClipboard()


def _keys_in(key: winreg.HKEYType) -> list[str]:
    return [winreg.EnumKey(key, index) for index in range(winreg.QueryInfoKey(key)[0])]


def _is_using(key: winreg.HKEYType, name: str) -> bool:
    """Return whether a program started to use the device and has not stopped yet."""
    try:
        with winreg.OpenKey(key, name) as entry:
            started = winreg.QueryValueEx(entry, "LastUsedTimeStart")[0]
            return bool(started) and winreg.QueryValueEx(entry, "LastUsedTimeStop")[0] == 0
    except OSError:
        return False


def _programs() -> list[tuple[int, str, float, int]]:
    """Return the number, the name, the processor seconds and the memory of every program, all from one call.

    Asking Windows about each program by itself takes many seconds when hundreds of them run.
    """
    size = wt.ULONG(1 << 20)
    while True:
        buffer = ctypes.create_string_buffer(size.value)
        status = ntdll.NtQuerySystemInformation(_ALL_PROCESSES, buffer, size.value, ctypes.byref(size))
        if status != _TOO_SMALL:
            break
        size.value += 1 << 18  # some may have started meanwhile
    if status != 0:
        raise MachineError("Windows does not tell which programs run")
    found, place = [], 0
    while True:
        entry = _Process.from_buffer(buffer, place)
        # Number 0 stands for the time in which nothing runs, and 4 for Windows itself.
        if entry.pid not in {None, 0, 4}:
            spent = (entry.user_time + entry.kernel_time) / 10_000_000
            found.append((entry.pid, str(entry.name), spent, entry.private_bytes))
        if not entry.next_entry:
            return found
        place += entry.next_entry


def _current_brightness(items: list[Any]) -> int | None:
    return int(items[0].Properties_.Item("CurrentBrightness").Value) if items else None


def _wmi[T](query: str, work: Callable[[list[Any]], T]) -> T | None:
    """Return what ``work`` makes of the answer to a fixed ``query``; ``None`` if this computer has no such thing."""

    def ask() -> T:
        service = comtypes.client.CoGetObject(r"winmgmts:root\wmi", dynamic=True)
        return work(list(service.ExecQuery(query)))

    try:
        return apart(ask)
    except (OSError, comtypes.COMError) as exc:
        log.info("Windows' management service gives nothing: %s", type(exc).__name__)
        return None


def _wait[T](work: Coroutine[Any, Any, T]) -> T:
    async def limited() -> T:
        return await asyncio.wait_for(work, _ANSWER_S)

    try:
        return asyncio.run(limited())
    except ImportError as exc:
        raise MachineError("the radio controls of Windows are not installed") from exc
    except (OSError, TimeoutError) as exc:
        raise MachineError("Windows does not answer about its radios") from exc


async def _radio(kind: RadioKind) -> Any | None:
    from winrt.windows.devices import radios

    wanted = radios.RadioKind.WI_FI if kind == "wifi" else radios.RadioKind.BLUETOOTH
    return next((radio for radio in await radios.Radio.get_radios_async() if radio.kind == wanted), None)


def _is_on(radio: Any) -> bool:
    from winrt.windows.devices.radios import RadioState

    return bool(radio.state == RadioState.ON)


def _allow_shutdown() -> None:
    """Switch on the right to shut down, which Windows gives every user but leaves off."""
    token, luid = wt.HANDLE(), ctypes.c_int64()
    access = _TOKEN_ADJUST_PRIVILEGES | _TOKEN_QUERY
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), access, ctypes.byref(token)):
        raise MachineError("Windows did not allow it")
    try:
        advapi32.LookupPrivilegeValueW(None, "SeShutdownPrivilege", ctypes.byref(luid))
        wanted = _Privilege(1, luid.value, _SE_PRIVILEGE_ENABLED)
        advapi32.AdjustTokenPrivileges(token, False, ctypes.byref(wanted), 0, None, None)
        # It returns success also when it changed nothing; only the error number tells.
        if ctypes.get_last_error() != 0:
            raise MachineError("Windows did not allow it")
    finally:
        kernel32.CloseHandle(token)
