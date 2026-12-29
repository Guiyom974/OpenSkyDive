"""What Windows' shell knows about this computer: desktops, shortcuts, drives and special folders.

Apps come from the Windows app list (:mod:`openskydive.apps`). A shortcut that somebody put on the desktop is not in
that list, and neither is a folder or a drive, so they are read here. Everything is read-only except :func:`open_path`
and :func:`open_place`, which do what a double-click does, :func:`show_path` and :func:`write_link`.

Main entry points: :func:`desktops`, :func:`entries`, :func:`read_link`, :func:`drives`, :func:`open_path`,
:func:`open_place`. Which of these a request may open is decided by :mod:`openskydive.places` and the policy.
"""

from __future__ import annotations

import ctypes
import logging
import os
import re
from collections.abc import Iterable
from ctypes import POINTER, byref, c_int, c_uint, c_void_p, c_wchar_p
from ctypes.wintypes import BOOL, DWORD, HWND, MAX_PATH, WORD
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

import comtypes
import comtypes.client
from comtypes import COMMETHOD, GUID, HRESULT, IUnknown

from openskydive import win32
from openskydive.apps import drive_kind, known_folder
from openskydive.com import apart
from openskydive.win32 import ole32, shell32

log = logging.getLogger(__name__)

# Windows' names for the folders of the user, which keep working when they are moved to OneDrive or have a name in
# another language ("Bureau").
_DESKTOP, _PUBLIC_DESKTOP = "B4BFCC3A-DB2C-424C-B029-7FE99A87C641", "C4AA340D-F20F-4863-AFEF-F87EF2E6BA25"
FOLDERS = {
    "desktop": _DESKTOP,
    "documents": "FDD39AD0-238F-46AF-ADB4-6C85480369C7",
    "downloads": "374DE290-123F-4565-9164-39C4925E467B",
    "pictures": "33E28130-4E1E-4676-835A-98395C3BC3BB",
    "music": "4BD8D571-6D19-48D3-BE97-422220080E43",
    "videos": "18989B1D-99B5-455B-841C-AB7C74E4DDFC",
    "screenshots": "B7BEDE81-DF94-4682-A7D8-57A52620B86F",
    "home": "5E6C858F-0E22-4760-9AFE-EA3317B67173",
}
# Fixed addresses of places that are no folder on a disk. Nothing the user says becomes part of an address.
PLACES = {
    "this pc": "shell:MyComputerFolder",
    "recycle bin": "shell:RecycleBinFolder",
    "network": "shell:NetworkPlacesFolder",
    "control panel": "shell:ControlPanelFolder",
    "printers": "shell:PrintersFolder",
}
# Fixed addresses of pages where the person can switch what Windows lets no program switch. Nothing that is said becomes
# part of an address.
PAGES = {
    "about settings": "ms-settings:about",
    "airplane mode settings": "ms-settings:network-airplanemode",
    "background settings": "ms-settings:personalization-background",
    "battery settings": "ms-settings:powersleep",
    "bluetooth settings": "ms-settings:bluetooth",
    "clipboard settings": "ms-settings:clipboard",
    "hotspot settings": "ms-settings:network-mobilehotspot",
    "mouse pointer settings": "ms-settings:easeofaccess-mousepointer",
    "night light settings": "ms-settings:nightlight",
    "notification settings": "ms-settings:notifications",
    "screen recorder": "ms-screenclip://capture/video?user-agent=OpenSkyDive",
    "screen snip": "ms-screenclip://capture/image?rectangle&user-agent=OpenSkyDive",
    "sound settings": "ms-settings:sound",
    "storage settings": "ms-settings:storagesense",
    "text size settings": "ms-settings:easeofaccess-display",
    "wi-fi networks": "ms-availablenetworks:",
    "windows update settings": "ms-settings:windowsupdate",
}
# [MS-SHLLINK] 2.1: the header is 76 bytes, begins with its size, and holds the LinkFlags at offset 0x14.
_LINK_HEADER, _LINK_FLAGS, _RUN_AS_USER = 0x4C, 0x14, 1 << 13
_SLGP_RAWPATH, _STGM_READ = 4, 0
_MAX_TEXT = 1024
# An internet shortcut has a few lines.
_MAX_SHORTCUT = 16 * 1024
# URLZONE_INTERNET; 4 is the zone of sites the user does not trust.
_WEB_ZONE = 3
_SEM_FAILCRITICALERRORS = 1


class _IPersistFile(IUnknown):
    _iid_ = GUID("{0000010b-0000-0000-C000-000000000046}")
    _methods_ = [
        COMMETHOD([], HRESULT, "GetClassID", (["out"], POINTER(GUID), "pClassID")),
        COMMETHOD([], HRESULT, "IsDirty"),
        COMMETHOD([], HRESULT, "Load", (["in"], c_wchar_p, "pszFileName"), (["in"], DWORD, "dwMode")),
        COMMETHOD([], HRESULT, "Save", (["in"], c_wchar_p, "pszFileName"), (["in"], BOOL, "fRemember")),
    ]


class _IShellLinkW(IUnknown):
    """The methods up to SetPath, in the order of ShObjIdl_core.h; the unused ones only keep their place."""

    _iid_ = GUID("{000214F9-0000-0000-C000-000000000046}")
    _methods_ = [
        COMMETHOD(
            [], HRESULT, "GetPath", (["in"], c_wchar_p, "f"), (["in"], c_int, "n"), (["in"], c_void_p, "d"),
            (["in"], DWORD, "flags"),
        ),
        COMMETHOD([], HRESULT, "GetIDList", (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "SetIDList", (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "GetDescription", (["in"], c_wchar_p, "s"), (["in"], c_int, "n")),
        COMMETHOD([], HRESULT, "SetDescription", (["in"], c_wchar_p, "s")),
        COMMETHOD([], HRESULT, "GetWorkingDirectory", (["in"], c_wchar_p, "s"), (["in"], c_int, "n")),
        COMMETHOD([], HRESULT, "SetWorkingDirectory", (["in"], c_wchar_p, "s")),
        COMMETHOD([], HRESULT, "GetArguments", (["in"], c_wchar_p, "s"), (["in"], c_int, "n")),
        COMMETHOD([], HRESULT, "SetArguments", (["in"], c_wchar_p, "s")),
        COMMETHOD([], HRESULT, "GetHotkey", (["in"], POINTER(WORD), "p")),
        COMMETHOD([], HRESULT, "SetHotkey", (["in"], WORD, "w")),
        COMMETHOD([], HRESULT, "GetShowCmd", (["in"], POINTER(c_int), "p")),
        COMMETHOD([], HRESULT, "SetShowCmd", (["in"], c_int, "n")),
        COMMETHOD(
            [], HRESULT, "GetIconLocation", (["in"], c_wchar_p, "s"), (["in"], c_int, "n"),
            (["in"], POINTER(c_int), "i"),
        ),
        COMMETHOD([], HRESULT, "SetIconLocation", (["in"], c_wchar_p, "s"), (["in"], c_int, "i")),
        COMMETHOD([], HRESULT, "SetRelativePath", (["in"], c_wchar_p, "s"), (["in"], DWORD, "r")),
        COMMETHOD([], HRESULT, "Resolve", (["in"], HWND, "h"), (["in"], DWORD, "flags")),
        COMMETHOD([], HRESULT, "SetPath", (["in"], c_wchar_p, "s")),
    ]  # fmt: skip


_SHELL_LINK = GUID("{00021401-0000-0000-C000-000000000046}")


@dataclass(frozen=True)
class Entry:
    """One thing on a desktop."""

    path: Path
    folder: bool


@dataclass(frozen=True)
class Link:
    """What a shortcut starts. ``target`` is empty for one that leads to no file, such as to a Store app."""

    target: str
    arguments: str = ""
    admin: bool = False


@dataclass(frozen=True)
class Drive:
    """A drive of this computer: its root folder, such as ``D:\\``, and the name that Explorer shows, if any."""

    root: str
    label: str = ""


def desktops() -> list[Path]:
    """Return the folders whose contents Windows shows on the desktop: the user's own and the one of all users."""
    found = [known_folder(identifier) for identifier in (_DESKTOP, _PUBLIC_DESKTOP)]
    return [folder for folder in found if folder is not None and folder.is_dir()]


def folder_of(name: str) -> Path | None:
    """Return the user's folder called ``name`` in :data:`FOLDERS`, or ``None`` if Windows has none."""
    folder = known_folder(FOLDERS[name])
    return folder if folder is not None and folder.is_dir() else None


def entries(folders: Iterable[Path]) -> list[Entry]:
    """Return what is directly in ``folders``, without hidden and temporary files. An unreadable folder has nothing."""
    found = []
    for folder in folders:
        try:
            with os.scandir(folder) as listed:
                for item in listed:
                    if item.name.startswith((".", "~$")) or item.name.casefold() in {"desktop.ini", "thumbs.db"}:
                        continue
                    found.append(Entry(Path(item.path), item.is_dir()))
        except OSError as exc:
            log.info("a desktop folder cannot be read: %s", type(exc).__name__)
    return found


def read_link(path: Path) -> Link:
    """Return what the shortcut at ``path`` starts. Nothing is started, looked up on a network or changed.

    Raises:
        OSError: if it is no shortcut or cannot be read.
    """
    with path.open("rb") as file:
        header = file.read(_LINK_HEADER)
    if len(header) < _LINK_HEADER or int.from_bytes(header[:4], "little") != _LINK_HEADER:
        raise OSError("this is no shortcut")
    flags = int.from_bytes(header[_LINK_FLAGS : _LINK_FLAGS + 4], "little")

    def look() -> tuple[str, str]:
        link: Any = comtypes.client.CreateObject(_SHELL_LINK, interface=_IShellLinkW)
        stored: Any = link.QueryInterface(_IPersistFile)
        stored.Load(str(path), _STGM_READ)
        target, arguments = ctypes.create_unicode_buffer(MAX_PATH), ctypes.create_unicode_buffer(_MAX_TEXT)
        # The path as it is stored; Resolve would search for a target that has moved, also on other computers.
        link.GetPath(target, MAX_PATH, None, _SLGP_RAWPATH)
        link.GetArguments(arguments, _MAX_TEXT)
        return target.value, arguments.value

    try:
        target, arguments = apart(look)
        return Link(os.path.expandvars(target), arguments, bool(flags & _RUN_AS_USER))
    except comtypes.COMError as exc:
        raise OSError(f"the shortcut cannot be read: {exc.hresult & 0xFFFFFFFF:#x}") from exc


def write_link(path: Path, target: Path, *, arguments: str = "", start_in: Path | None = None) -> None:
    """Make a shortcut at ``path`` that starts ``target``.

    Raises:
        OSError: if it cannot be written.
    """

    def make() -> None:
        link: Any = comtypes.client.CreateObject(_SHELL_LINK, interface=_IShellLinkW)
        link.SetPath(str(target))
        link.SetArguments(arguments)
        link.SetWorkingDirectory(str(start_in or target.parent))
        stored: Any = link.QueryInterface(_IPersistFile)
        stored.Save(str(path), True)

    try:
        apart(make)
    except comtypes.COMError as exc:
        raise OSError(f"the shortcut cannot be written: {exc.hresult & 0xFFFFFFFF:#x}") from exc


def read_address(path: Path) -> str:
    """Return the address in the internet shortcut (``.url``) at ``path``, such as a web page or a game.

    The function of Windows that Explorer relies on reads it. A file is easily written so that people and programs see
    another address in it than Windows does, so every other address in it has to be the same one; otherwise the answer
    is nothing, because the one that would open is not certain.

    Raises:
        OSError: if it cannot be read.
    """
    with path.open(encoding="utf-8-sig", errors="replace") as file:
        text = file.read(_MAX_SHORTCUT + 1)
    buffer = ctypes.create_unicode_buffer(_MAX_SHORTCUT)
    win32.kernel32.GetPrivateProfileStringW("InternetShortcut", "URL", "", buffer, len(buffer), str(path.resolve()))
    address = buffer.value.strip()
    if len(text) > _MAX_SHORTCUT or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", text):
        return ""
    others, counts = [], True
    for line in text.splitlines():
        if line.lstrip().startswith("["):
            counts = "internetshortcut" in line.casefold()  # Windows also takes "[InternetShortcut ] x" for its section
        name, _, value = line.partition("=")
        if counts and "url" in name.casefold():
            others.append(value)
    return address if all(_same_address(other, address) for other in others) else ""


def _same_address(one: str, other: str) -> bool:
    """Return whether two addresses in a shortcut are the same but for a slash or quotation marks around them."""
    return one.strip().strip('"').rstrip("/") == other.strip('"').rstrip("/")


def is_elsewhere(target: str) -> bool:
    """Return whether ``target`` is on another computer, without looking at it, which could take a minute."""
    path = target.strip().strip('"')
    if path.casefold().startswith("file:"):
        path = path[5:].replace("/", "\\")
        path = path.lstrip("\\") if re.match(r"\\{3}[A-Za-z]:", path) else path
    if path.startswith("\\\\"):
        return True
    drive = PureWindowsPath(path).drive
    return len(drive) == 2 and drive_kind(f"{drive}\\") == win32.DRIVE_REMOTE


def drives() -> list[Drive]:
    """Return the drives of this computer, without mapped ones: asking a network for a name can take minutes."""
    found = []
    mask = win32.kernel32.GetLogicalDrives()
    before = DWORD(0)
    # No "insert a disk" window for an empty card reader.
    win32.kernel32.SetThreadErrorMode(_SEM_FAILCRITICALERRORS, ctypes.byref(before))
    try:
        for number in range(26):
            root = f"{chr(ord('A') + number)}:\\"
            if not mask >> number & 1 or drive_kind(root) not in {win32.DRIVE_FIXED, win32.DRIVE_REMOVABLE}:
                continue
            label = ctypes.create_unicode_buffer(MAX_PATH)
            named = win32.kernel32.GetVolumeInformationW(root, label, MAX_PATH, None, None, None, None, 0)
            if named or drive_kind(root) == win32.DRIVE_FIXED:
                found.append(Drive(root, label.value if named else ""))
    finally:
        win32.kernel32.SetThreadErrorMode(before, None)
    return found


def is_from_the_web(path: Path) -> bool:
    """Return whether a browser or mail program marked the file at ``path`` as coming from the internet."""
    try:
        with Path(f"{path}:Zone.Identifier").open(encoding="utf-8", errors="replace") as mark:
            text = mark.read(2048)
    except OSError:
        return False
    zone = next((line.partition("=")[2].strip() for line in text.splitlines() if line.startswith("ZoneId")), "")
    return zone.isdigit() and int(zone) >= _WEB_ZONE


def open_path(path: Path) -> None:
    """Open the file, folder, drive or shortcut at ``path`` as a double-click does.

    The caller has found it on this computer and has asked the policy; no text of a model comes here.

    Raises:
        PermissionError: for anything but a full path on a drive letter.
        OSError: if Windows cannot open it.
    """
    pure = PureWindowsPath(path)
    if not pure.is_absolute() or pure.drive.startswith("\\\\") or "\x00" in str(path):
        raise PermissionError("only full paths on this computer can be opened")
    os.startfile(str(path))  # noqa: S606 - a path that was found on this computer, never one that a model wrote


def show_path(path: Path) -> None:
    """Show the file or folder at ``path`` selected in its folder, as "Open file location" does.

    Raises:
        PermissionError: for anything but a full path on a drive letter.
        OSError: if Windows cannot show it.
    """
    pure = PureWindowsPath(path)
    if not pure.is_absolute() or pure.drive.startswith("\\\\") or "\x00" in str(path):
        raise PermissionError("only full paths on this computer can be shown")
    parse, show = shell32.SHParseDisplayName, shell32.SHOpenFolderAndSelectItems
    parse.argtypes = [c_wchar_p, c_void_p, POINTER(c_void_p), DWORD, c_void_p]
    show.argtypes = [c_void_p, c_uint, c_void_p, DWORD]
    parse.restype = show.restype = ctypes.HRESULT

    def select() -> None:
        item = c_void_p()
        parse(str(path), None, byref(item), 0, None)
        try:
            # An item without a list of children means: open the folder it is in, and select it there.
            show(item, 0, None, 0)
        finally:
            ole32.CoTaskMemFree(item)

    apart(select)


def address_of(name: str) -> str:
    """Return the fixed address of the place or page called ``name``.

    Raises:
        KeyError: if there is no such place.
    """
    return PLACES[name] if name in PLACES else PAGES[name]


def open_place(name: str) -> None:
    """Open the place or page called ``name`` in :data:`PLACES` or :data:`PAGES`, such as the Recycle Bin.

    Raises:
        KeyError: if there is no such place.
        OSError: if Windows cannot open it.
    """
    os.startfile(address_of(name))  # noqa: S606 - a fixed address from the tables above
