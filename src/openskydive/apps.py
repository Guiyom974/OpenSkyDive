"""Finds and starts installed apps, and opens web addresses.

Only entries of the Windows app list can be started, by their identifier and without arguments. A model or a web page
can therefore name an app, but never a path or a command line.
"""

from __future__ import annotations

import difflib
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import comtypes
import comtypes.client

from openskydive.paths import DATA_DIR
from openskydive.state import words

log = logging.getLogger(__name__)

# What people say, where it differs from the name Windows shows.
_SPOKEN = {
    "vs code": "visual studio code", "vscode": "visual studio code", "chrome": "google chrome",
    "edge": "microsoft edge", "ms edge": "microsoft edge", "browser": "microsoft edge",
    "explorer": "file explorer", "files": "file explorer", "email": "outlook", "mail": "outlook",
    "terminal": "terminal", "word": "word", "ms word": "word", "ms excel": "excel",
    "ms paint": "paint", "mspaint": "paint", "bloc notes": "notepad", "editor": "notepad", "rechner": "calculator",
}  # fmt: skip
_NOISE = frozenset("app application program the microsoft windows please".split())


@dataclass(frozen=True)
class App:
    """One entry of the Windows app list."""

    name: str
    target: str


def installed() -> list[App]:
    """Read the Windows app list, the same one the Start menu shows."""
    # The shell's objects only work properly in a thread of the single-threaded COM kind. Read from any other thread,
    # they caused access violations now and then, which end the whole process.
    with ThreadPoolExecutor(1, "app-list") as pool:
        return pool.submit(_read_app_list).result()


def _read_app_list() -> list[App]:
    comtypes.CoInitialize()
    try:
        return _entries()
    finally:
        # Every shell object is released by now; afterwards would be too late.
        comtypes.CoUninitialize()


def _entries() -> list[App]:
    items = comtypes.client.CreateObject("Shell.Application", dynamic=True).NameSpace("shell:AppsFolder").Items()
    apps = []
    for number in range(items.Count):
        item = items.Item(number)
        # Entries that are links to web pages or documents would open with arguments of their own.
        if item is not None and not item.Path.casefold().startswith(("http:", "https:", "file:")):
            apps.append(App(str(item.Name), str(item.Path)))
    return apps


def match(spoken: str, apps: list[App]) -> App | None:
    """Find the app a person means, tolerating small speech-recognition errors.

    Uninstallers, help files and similar entries only match when named outright.
    """
    wanted = " ".join(spoken.casefold().split())
    wanted = _SPOKEN.get(wanted, wanted)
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


def open_url(url: str) -> None:
    """Open a web address, already judged by the policy, in the default browser.

    Raises:
        ValueError: if it is not a plain web address. Checked again here because this call could start anything.
        OSError: if no browser is set up.
    """
    if not url.casefold().startswith(("https://", "http://")):
        raise ValueError("not a web address")
    os.startfile(url)  # noqa: S606 - limited to http and https above
