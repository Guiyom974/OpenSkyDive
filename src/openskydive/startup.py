"""Switches starting with Windows on and off, through the user's own "Run" entry in the registry. Off by default."""

from __future__ import annotations

import sys
import winreg
from pathlib import Path

_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
ENTRY = "OpenSkyDive"


class StartupError(RuntimeError):
    """Windows did not accept the change."""


def command() -> str:
    """Return the command line that starts the app without a console window."""
    return f'"{Path(sys.prefix) / "Scripts" / "pythonw.exe"}" -m openskydive run'


def starts_with_windows(entry: str = ENTRY) -> bool:
    """Return whether the app starts at sign-in, from this very folder."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _RUN_KEY) as key:
            return bool(winreg.QueryValueEx(key, entry)[0] == command())
    except OSError:
        return False


def set_start_with_windows(on: bool, entry: str = ENTRY) -> None:
    """Add or remove the entry for the current user.

    Raises:
        StartupError: if Windows refuses.
    """
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
            if on:
                winreg.SetValueEx(key, entry, 0, winreg.REG_SZ, command())
            else:
                try:
                    winreg.DeleteValue(key, entry)
                except FileNotFoundError:
                    return  # it was off already
    except OSError as exc:
        raise StartupError("Windows did not accept the change") from exc
