"""Finds and starts installed apps, and opens web addresses.

Only entries of the Windows app list can be started, by their identifier and without arguments. A model or a web page
can therefore name an app, but never a path or a command line.

Before a start, :func:`needs_admin` reads the program's manifest, mapped as a data file so that nothing in it runs, to
find out whether Windows will ask for administrator rights (CR22).
"""

from __future__ import annotations

import ctypes
import difflib
import logging
import os
import re
import uuid
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from urllib.parse import quote

import comtypes.client

from openskydive import win32
from openskydive.com import apart
from openskydive.paths import DATA_DIR
from openskydive.state import words
from openskydive.win32 import kernel32, ole32, shell32

log = logging.getLogger(__name__)

# What people say, where it differs from the name Windows shows.
_SPOKEN = {
    "vs code": "visual studio code", "vscode": "visual studio code", "chrome": "google chrome",
    "edge": "microsoft edge", "ms edge": "microsoft edge", "browser": "microsoft edge",
    "explorer": "file explorer", "files": "file explorer", "email": "outlook", "mail": "outlook",
    "terminal": "terminal", "word": "word", "ms word": "word", "ms excel": "excel",
    "ms paint": "paint", "mspaint": "paint", "bloc notes": "notepad", "editor": "notepad", "rechner": "calculator",
    "calculatrice": "calculator",
}  # fmt: skip
# The same program under its English and its French Windows name, whichever of them this computer shows.
_SAME = (
    ("calculator", "calculatrice"), ("notepad", "bloc-notes"), ("file explorer", "explorateur de fichiers"),
    ("settings", "parametres", "paramètres", "reglages"), ("clock", "horloge"), ("camera", "caméra", "appareil photo"),
    ("task manager", "gestionnaire des taches", "gestionnaire des tâches"), ("calendar", "calendrier"),
    ("control panel", "panneau de configuration"), ("snipping tool", "outil capture d'écran", "outil capture"),
    ("command prompt", "invite de commandes"), ("sound recorder", "voice recorder", "enregistreur vocal"),
    ("sticky notes", "pense-bêtes"), ("weather", "météo"), ("photos", "photo"),
    ("microsoft store", "store", "app store"), ("visual studio code", "code"), ("firefox", "mozilla firefox"),
    ("mail", "courrier"), ("maps", "cartes"),
)  # fmt: skip
_NOISE = frozenset("app application program the microsoft windows please".split())
# Manifests are a few kilobytes; anything longer is cut, since its content is untrusted.
MAX_MANIFEST = 64 * 1024
# "highestAvailable" also makes Windows ask, for every user who is an administrator, as most home users are.
_ASKS_FOR_ADMIN = frozenset({"requireadministrator", "highestavailable"})
_LEVEL = re.compile(r"requestedExecutionLevel\b[^>]*?\blevel\s*=\s*[\"']([A-Za-z]{1,40})[\"']")
# Desktop programs in the app list are given as "{known folder}\rest\of\path.exe".
_IN_KNOWN_FOLDER = re.compile(r"^\{([0-9A-Fa-f-]{36})\}\\(.+)$")
# Drives that are part of this computer. A letter mapped to a share is DRIVE_REMOTE, and a drive Windows cannot tell
# apart is left alone too: reading from it could reach another computer before the user was asked anything.
_LOCAL_DRIVES = frozenset({win32.DRIVE_REMOVABLE, win32.DRIVE_FIXED, win32.DRIVE_CDROM, win32.DRIVE_RAMDISK})


@dataclass(frozen=True)
class App:
    """One entry of the Windows app list."""

    name: str
    target: str


def installed() -> list[App]:
    """Read the Windows app list, the same one the Start menu shows."""
    return apart(_entries)


def _entries() -> list[App]:
    items = comtypes.client.CreateObject("Shell.Application", dynamic=True).NameSpace("shell:AppsFolder").Items()
    apps = []
    for number in range(items.Count):
        item = items.Item(number)
        # Entries that are links to web pages or documents would open with arguments of their own.
        if item is not None and not item.Path.casefold().startswith(("http:", "https:", "file:")):
            apps.append(App(str(item.Name), str(item.Path)))
    return apps


def canonical(spoken: str) -> str:
    """Return the English app name for ``spoken`` when it is a common alias, else ``spoken`` in lower case."""
    text = " ".join(spoken.casefold().split())
    return _SPOKEN.get(text, text)


def spoken_names(name: str) -> tuple[str, ...]:
    """Return what people also call the app that Windows shows as ``name``, in lower case and without accents."""
    low = name.casefold()
    aliases = [said for said, meant in _SPOKEN.items() if meant == low and said != low]
    aliases += [said for group in _SAME for said in group if low in group and said != low]
    return tuple(dict.fromkeys(aliases))


def match(spoken: str, apps: list[App]) -> App | None:
    """Find the app a person means, tolerating small speech-recognition errors.

    Uninstallers, help files and similar entries only match when named outright.
    """
    wanted = canonical(spoken)
    wanted_words = (words(wanted) - _NOISE) or words(wanted)
    if not wanted_words:
        return None
    best: tuple[float, App] | None = None
    for app in apps:
        name = app.name.casefold()
        name_words = (words(name) - _NOISE) or words(name)
        if words(name) & {"uninstall", "readme", "help", "documentation", "website"} - wanted_words:
            continue
        if name == wanted:
            score = 3.0
        elif wanted_words <= name_words:
            # "word" should find "Word" before "WordPad classic viewer": fewer extra words wins.
            score = 2.0 - 0.1 * len(name_words - wanted_words)
        else:
            score = difflib.SequenceMatcher(None, wanted, name).ratio()
            # Lower values would let "photoshop" open Photos.
            if score < 0.86:
                continue
        if best is None or score > best[0]:
            best = (score, app)
    return best[1] if best else None


def is_exactly(spoken: str, apps: list[App]) -> bool:
    """Return whether ``spoken`` is the full name, or the usual spoken name, of an installed app."""
    wanted = " ".join(spoken.casefold().split())
    wanted = _SPOKEN.get(wanted, wanted)
    return any(app.name.casefold() == wanted for app in apps)


def needs_admin(app: App) -> bool:
    """Return whether starting ``app`` makes Windows ask for administrator rights, as its manifest requests.

    Store apps and entries that are not a program file on this computer return ``False``: they cannot ask.

    Raises:
        OSError: if the program file exists but cannot be read.
    """
    path = program_path(app.target)
    return path is not None and requested_level(read_manifest(path)).casefold() in _ASKS_FOR_ADMIN


def program_path(target: str) -> Path | None:
    """Return the program file that an app list entry starts, or ``None`` if it is no plain ``.exe`` on this computer.

    Accepts absolute paths and paths below a known folder, such as ``{1AC14E77-...}\\msconfig.exe`` for System32.
    Paths with ``..`` are not examined, and neither are network and device paths (``\\\\server\\share``, ``\\\\?\\``)
    nor paths on a drive letter that is not a drive of this computer, such as a mapped network drive: looking at them
    would reach out of this computer, with no time limit, before the user was asked anything.
    """
    found = _IN_KNOWN_FOLDER.match(target)
    rest = found[2] if found else target
    if not rest or ".." in PureWindowsPath(rest).parts:
        return None
    if found:
        base = known_folder(found[1])
        if base is None:
            return None
        path = base / rest
    else:
        path = Path(rest)
    if not path.is_absolute() or path.suffix.casefold() != ".exe" or not _on_this_computer(PureWindowsPath(path)):
        return None
    return path if path.is_file() else None


def _on_this_computer(path: PureWindowsPath) -> bool:
    """Return whether ``path`` is on a drive of this computer: not a share, a device path or a mapped network drive."""
    if path.drive.startswith("\\\\"):
        return False
    return drive_kind(path.anchor) in _LOCAL_DRIVES


def drive_kind(root: str) -> int:
    """Return what Windows says the drive with the root folder ``root`` (such as ``Z:\\``) is: one of ``DRIVE_*``.

    Only the drive's kind is asked for; no file on it is opened.
    """
    return int(kernel32.GetDriveTypeW(root))


def known_folder(text: str) -> Path | None:
    """Return the folder that Windows knows under the identifier ``text``, or ``None``."""
    try:
        identifier = (ctypes.c_byte * 16).from_buffer_copy(uuid.UUID(text).bytes_le)
    except ValueError:
        return None
    found = ctypes.c_void_p()
    result = shell32.SHGetKnownFolderPath(ctypes.byref(identifier), 0, None, ctypes.byref(found))
    try:
        return Path(ctypes.wstring_at(found.value)) if result == 0 and found.value else None
    finally:
        # Windows allocates the text even when it fails; it must be freed either way.
        ole32.CoTaskMemFree(found)


def read_manifest(path: Path) -> bytes:
    """Return the manifest embedded in the program at ``path``, or the one beside it, cut at :data:`MAX_MANIFEST`.

    The program is mapped as a data file, so none of its code runs.

    Raises:
        OSError: if the file cannot be opened.
    """
    flags = win32.LOAD_LIBRARY_AS_DATAFILE | win32.LOAD_LIBRARY_AS_IMAGE_RESOURCE
    module = kernel32.LoadLibraryExW(str(path), None, flags)
    if not module:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        found = kernel32.FindResourceW(
            module,
            ctypes.c_void_p(win32.CREATEPROCESS_MANIFEST_RESOURCE_ID),
            ctypes.c_void_p(win32.RT_MANIFEST),
        )
        if found:
            size = min(kernel32.SizeofResource(module, found), MAX_MANIFEST)
            data = kernel32.LockResource(kernel32.LoadResource(module, found))
            if data and size:
                return ctypes.string_at(data, size)
    finally:
        kernel32.FreeLibrary(module)
    beside = path.with_name(f"{path.name}.manifest")
    if beside.is_file():
        with beside.open("rb") as manifest:
            return manifest.read(MAX_MANIFEST)
    return b""


def requested_level(manifest: bytes) -> str:
    """Return the ``requestedExecutionLevel`` of a manifest, such as ``requireAdministrator``; empty if it has none."""
    utf16 = manifest.startswith((b"\xff\xfe", b"\xfe\xff"))
    text = manifest[:MAX_MANIFEST].decode("utf-16" if utf16 else "utf-8", errors="replace")
    found = _LEVEL.search(text)
    return found[1] if found else ""


def launch(app: App) -> None:
    """Start an app from the list.

    Raises:
        OSError: if Windows cannot start it.
    """
    os.startfile(f"shell:AppsFolder\\{app.target}")  # noqa: S606 - target comes from Windows, never from a model


def open_result_folder(folder: Path) -> None:
    """Show the folder of a finished program in File Explorer. Nothing in it is started.

    Raises:
        ValueError: if it is not a folder inside this app's data.
    """
    folder = folder.resolve()
    if not folder.is_dir() or not folder.is_relative_to(DATA_DIR.resolve()):
        raise ValueError("not a result folder")
    os.startfile(folder, "explore")  # noqa: S606 - a folder of our own


def open_spotify(about: str) -> None:
    """Show the search results for ``about`` in the Spotify app; the words are quoted, so they stay a search.

    Raises:
        OSError: if no program is set up for these addresses.
    """
    os.startfile(f"spotify:search:{quote(about, safe='')}")  # noqa: S606 - a fixed scheme with quoted words


def open_url(url: str) -> None:
    """Open a web address, already judged by the policy, in the default browser.

    Raises:
        ValueError: if it is not a plain web address. Checked again here because this call could start anything.
        OSError: if no browser is set up.
    """
    if not url.casefold().startswith(("https://", "http://")):
        raise ValueError("not a web address")
    os.startfile(url)  # noqa: S606 - limited to http and https above
