"""Files that a macro downloads (CR5): wait until the browser has finished one, name it and put it into a folder.

The folder must lie inside one of the allowed roots (Documents, Downloads, Desktop, or folders named in the settings),
after resolving links; programs and scripts are never filed; nothing is overwritten and nothing is opened.
"""

from __future__ import annotations

import ctypes
import logging
import re
import shutil
import time
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path

from openskydive.macros import BLOCKED_TYPES

log = logging.getLogger(__name__)

WAIT_S = 120.0
STABLE_S = 1.0
MAX_NAME = 120
# Files that a browser is still writing.
_UNFINISHED = (".part", ".crdownload", ".tmp", ".download", ".partial")
_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')
_RESERVED = re.compile(r"^(?:con|prn|aux|nul|com\d|lpt\d)$", re.IGNORECASE)


class DownloadError(RuntimeError):
    """The download did not arrive, or may not be filed; the message is for the user."""


def _known_folder(guid: str) -> Path | None:
    """Return a Windows known folder (Documents, Downloads, Desktop), also when the user moved it."""
    path = ctypes.c_wchar_p()
    folder = uuid.UUID(guid)
    raw = (ctypes.c_byte * 16).from_buffer_copy(folder.bytes_le)
    try:
        if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(raw), 0, None, ctypes.byref(path)) != 0:
            return None
        return Path(path.value) if path.value else None
    except (OSError, AttributeError):
        return None
    finally:
        ctypes.windll.ole32.CoTaskMemFree(path)


def downloads_folder() -> Path:
    """Return the user's Downloads folder, where browsers save files unless told otherwise."""
    return _known_folder("374DE290-123F-4565-9164-39C4925E467B") or Path.home() / "Downloads"


def pictures_folder() -> Path:
    """Return the user's Pictures folder."""
    return _known_folder("33E28130-4E1E-4676-835A-98395C3BC3BB") or Path.home() / "Pictures"


def default_roots() -> list[Path]:
    """Return Documents, Downloads and Desktop."""
    documents = _known_folder("FDD39AD0-238F-46AF-ADB4-6C85480369C7") or Path.home() / "Documents"
    desktop = _known_folder("B4BFCC3A-DB2C-424C-B029-7FE99A87C641") or Path.home() / "Desktop"
    return [documents, downloads_folder(), desktop]


def target_folder(text: str, roots: Iterable[Path]) -> Path:
    """Turn "Documents/Invoices" or a full path into a folder inside one of ``roots``.

    Raises:
        DownloadError: if the folder is UNC/device/NUL-bearing or would lie outside every root, also through a link.
    """
    raw = text.strip().strip('"')
    if not raw or "\x00" in raw or raw.replace("/", "\\").startswith("\\\\"):
        raise DownloadError("UNC, device, and NUL-bearing folder paths are not allowed")
    real_roots = [root.resolve() for root in roots]
    given = Path(raw)
    if not given.is_absolute():
        first, *rest = given.parts or ("",)
        root = next((r for r in real_roots if r.name.casefold() == first.casefold()), None)
        if root is None:
            raise DownloadError(f'"{text}" does not start with Documents, Downloads or Desktop')
        given = root.joinpath(*rest)
    if ".." in given.parts:
        raise DownloadError("a folder with .. in it is not allowed")
    real = given.resolve()
    if not any(real == root or root in real.parents for root in real_roots):
        raise DownloadError(f'"{text}" is outside the folders that macros may save into')
    return real


def safe_name(text: str) -> str:
    """Return ``text`` as a file name without an ending: no path signs, no reserved names, at most 120 characters."""
    name = _UNSAFE.sub("-", " ".join(text.split())).strip(" .-")[:MAX_NAME].strip(" .-")
    if not name or _RESERVED.match(name):
        name = f"download-{name}" if name else "download"
    return name


def ending(path: Path) -> str:
    """Return the file's ending without the dot, in lower case."""
    return path.suffix.lower().lstrip(".")


def snapshot(folder: Path) -> set[str]:
    """Return the names of the files in ``folder`` now."""
    try:
        return {p.name for p in folder.iterdir() if p.is_file()}
    except OSError:
        return set()


def wait_for_new_file(
    folder: Path,
    before: set[str],
    check: Callable[[], None],
    wait_s: float = WAIT_S,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> Path:
    """Return the first new, finished file in ``folder``: not one a browser still writes, and its size still for 1 s.

    Raises:
        DownloadError: if none arrives in time.
    """
    deadline = clock() + wait_s
    sizes: dict[str, tuple[int, float]] = {}
    while clock() < deadline:
        check()
        names = snapshot(folder) - before
        busy = any(name.lower().endswith(_UNFINISHED) for name in names)
        for name in sorted(names):
            if name.lower().endswith(_UNFINISHED) or busy:
                continue
            try:
                size = (folder / name).stat().st_size
            except OSError:
                continue
            seen = sizes.get(name)
            if seen is None or seen[0] != size:
                sizes[name] = (size, clock())
            elif clock() - seen[1] >= STABLE_S and size > 0:
                return folder / name
        sleep(0.25)
    raise DownloadError("no download started" if not sizes else "the download did not finish in time")


def file_away(source: Path, folder: Path, name: str, types: Iterable[str], max_mb: int) -> Path:
    """Move a downloaded file to ``folder`` as ``name`` plus its own ending; never overwrite, never a program.

    Raises:
        DownloadError: if its type or size is not allowed; the file then stays where it is.
    """
    kind = ending(source)
    if kind in BLOCKED_TYPES:
        raise DownloadError(f"a .{kind} file is never filed by a macro; it stays in Downloads")
    if kind not in set(types):
        raise DownloadError(f"the file is .{kind or 'without an ending'}, not {'/'.join(types)}; it stays in Downloads")
    if source.stat().st_size > max_mb * 2**20:
        raise DownloadError(f"the file is bigger than {max_mb} MB; it stays in Downloads")
    folder.mkdir(parents=True, exist_ok=True)
    base = safe_name(name)
    target = folder / f"{base}.{kind}"
    number = 2
    while target.exists():
        target = folder / f"{base}-{number}.{kind}"
        number += 1
    # shutil.move also works when Downloads and the target folder are on different drives.
    return Path(shutil.move(str(source), str(target)))
