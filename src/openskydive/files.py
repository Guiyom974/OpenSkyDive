"""Opening files by name (CR7): "open the budget spreadsheet", "open the PDF I downloaded yesterday".

An index of the names and dates of the files in Documents, Desktop and Downloads is built in memory (never written to
disk) and kept for ten minutes. A request counts only if it names a kind of file, a file ending or a time, so "open
Excel" still opens the program. A clear winner opens with its usual program; otherwise the user gets a short numbered
list and says "open 2". Programs and scripts are never opened this way.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime as dt
import logging
import os
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from openskydive import win32
from openskydive.downloads import default_roots
from openskydive.macros import BLOCKED_TYPES
from openskydive.state import words

log = logging.getLogger(__name__)

MAX_FILES = 20_000
MAX_DEPTH = 5
KEEP_INDEX_S = 600.0
MAX_LISTED = 5
_SKIPPED_DIRS = {"node_modules", "appdata", "__pycache__", ".git", ".venv", "venv", "$recycle.bin"}

KINDS: dict[str, frozenset[str]] = {
    "spreadsheet": frozenset({"xlsx", "xls", "csv", "ods"}),
    "sheet": frozenset({"xlsx", "xls", "csv", "ods"}),
    "excel": frozenset({"xlsx", "xls", "csv"}),
    "document": frozenset({"docx", "doc", "pdf", "odt", "txt", "rtf", "md"}),
    "doc": frozenset({"docx", "doc"}),
    "word": frozenset({"docx", "doc"}),
    "pdf": frozenset({"pdf"}),
    "presentation": frozenset({"pptx", "ppt", "odp"}),
    "slides": frozenset({"pptx", "ppt", "odp"}),
    "powerpoint": frozenset({"pptx", "ppt"}),
    "photo": frozenset({"jpg", "jpeg", "png", "heic", "webp", "gif"}),
    "picture": frozenset({"jpg", "jpeg", "png", "heic", "webp", "gif", "bmp"}),
    "image": frozenset({"jpg", "jpeg", "png", "heic", "webp", "gif", "bmp"}),
    "video": frozenset({"mp4", "mov", "mkv", "avi", "webm"}),
    "song": frozenset({"mp3", "flac", "wav", "m4a"}),
    "music": frozenset({"mp3", "flac", "wav", "m4a"}),
    "text": frozenset({"txt", "md"}),
    "file": frozenset(),
}
_PLURAL = {f"{kind}s": kind for kind in KINDS}
_OPEN = re.compile(r"^(?:please\s+)?(?:open|show me|show|bring up|pull up)\s+(?P<what>.+?)[.!?]*$", re.IGNORECASE)
_CHOICE = re.compile(r"^(?:open\s+)?(?:number\s+|the\s+)?(?P<n>[1-9])(?:st|nd|rd|th)?(?:\s+one)?[.!]?$", re.IGNORECASE)
_ENDING = re.compile(r"\.(?P<ext>[a-z0-9]{2,5})\b", re.IGNORECASE)
_FILLER = words("the a an my that this file i which with from in on of called named downloaded saved made got wrote "
                "received yesterday today last week recent latest newest new")  # fmt: skip
_TIMES = {"today": 1, "yesterday": 2, "week": 8, "recent": 14, "latest": 3650, "newest": 3650, "last": 3650}


@dataclass(frozen=True)
class FileRequest:
    """What the user is looking for: words of its name, its kinds of file, and how recent it should be."""

    name_words: frozenset[str]
    endings: frozenset[str]
    days: int = 0
    newest: bool = False


@dataclass(frozen=True)
class Found:
    """A file on the disk with its last change."""

    path: Path
    changed: float


def understand(text: str) -> FileRequest | None:
    """Return what file ``text`` asks to open, or ``None`` if it asks for something else (such as a program)."""
    match = _OPEN.match(" ".join(text.split()))
    if not match:
        return None
    what = match["what"]
    said = [w.casefold() for w in re.findall(r"[\w.]+", what)]
    said = [_PLURAL.get(w, w) for w in said]
    endings: set[str] = set()
    kinds = [w for w in said if w in KINDS]
    for kind in kinds:
        endings |= KINDS[kind]
    if found := _ENDING.search(what):
        endings.add(found["ext"].casefold())
    times = [w for w in said if w in _TIMES]
    days = max((_TIMES[w] for w in times if w not in {"latest", "newest", "last"}), default=0)
    newest = any(w in {"latest", "newest", "last", "recent"} for w in times)
    name_words = frozenset(words(_ENDING.sub("", what)) - _FILLER - set(KINDS) - set(_PLURAL))
    if not (kinds or endings or times):
        return None
    if not name_words and not times:
        return None  # "open excel" or "open a document": a program, or nothing to look for
    return FileRequest(name_words, frozenset(endings - BLOCKED_TYPES), days, newest)


def choice(text: str) -> int | None:
    """Return the number in "open 2" or "number 2", 0-based, or ``None``."""
    match = _CHOICE.match(text.strip())
    return int(match["n"]) - 1 if match else None


def _walk(root: Path) -> Iterable[Found]:
    stack = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            name = entry.name
            if name.startswith((".", "~$", "$")):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < MAX_DEPTH and name.casefold() not in _SKIPPED_DIRS:
                        stack.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    yield Found(Path(entry.path), entry.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue


class FileIndex:
    """Names and dates of the user's files, in memory only."""

    def __init__(self, roots: Callable[[], list[Path]] = default_roots, clock: Callable[[], float] = time.time) -> None:
        """Index the folders that ``roots`` returns."""
        self._roots, self._clock = roots, clock
        self._files: list[Found] = []
        self._built = -KEEP_INDEX_S
        # The last list shown to the user, for "open 2".
        self.offered: list[Path] = []

    def files(self) -> list[Found]:
        """Return the index, building it again if it is older than ten minutes."""
        if self._clock() - self._built > KEEP_INDEX_S:
            found: list[Found] = []
            for root in self._roots():
                for item in _walk(root):
                    if item.path.suffix.lower().lstrip(".") not in BLOCKED_TYPES:
                        found.append(item)
                    if len(found) >= MAX_FILES:
                        break
            self._files, self._built = found, self._clock()
        return self._files

    def search(self, request: FileRequest) -> list[Found]:
        """Return the fitting files, best first."""
        now = self._clock()
        scored: list[tuple[float, float, Found]] = []
        for item in self.files():
            ending = item.path.suffix.lower().lstrip(".")
            if request.endings and ending not in request.endings:
                continue
            if request.days and now - item.changed > request.days * 86_400:
                continue
            name = words(re.sub(r"[_.-]+", " ", item.path.stem))
            hits = len(request.name_words & name)
            if request.name_words and not hits:
                continue
            score = hits / max(len(request.name_words), 1) + (hits / max(len(name), 1)) * 0.5
            scored.append((score, item.changed, item))
        scored.sort(key=lambda s: (s[0], s[1]), reverse=True)
        return [item for _, _, item in scored]


def clear_winner(found: list[Found], request: FileRequest) -> Found | None:
    """Return the one file that is meant, or ``None`` if the user has to choose."""
    if len(found) == 1:
        return found[0]
    if found and (request.newest or not request.name_words):
        return max(found[: MAX_LISTED * 4], key=lambda f: f.changed)
    return None


def describe(found: list[Found]) -> str:
    """Return the numbered list that the user chooses from."""
    lines = []
    for number, item in enumerate(found[:MAX_LISTED], 1):
        when = dt.datetime.fromtimestamp(item.changed).strftime("%d %b %Y")
        lines.append(f"{number}. {item.path.name} ({item.path.parent.name}, {when})")
    return "\n".join(lines)


def opener_of(path: Path) -> str:
    """Return the lower-case executable name Windows uses to open ``path``, or empty if unknown."""
    suffix = path.suffix.lower()
    if not suffix:
        return ""
    size = wt.DWORD(0)
    # ASSOCF_NONE = 0, ASSOCSTR_EXECUTABLE = 2
    win32.shlwapi.AssocQueryStringW(0, 2, suffix, "open", None, ctypes.byref(size))
    if size.value <= 1 or size.value > 4096:
        return ""
    buffer = ctypes.create_unicode_buffer(size.value)
    if win32.shlwapi.AssocQueryStringW(0, 2, suffix, "open", buffer, ctypes.byref(size)) != 0 or not buffer.value:
        return ""
    return PureWindowsPath(buffer.value).name.casefold()


def is_unsafe_windows_path(raw: str) -> bool:
    """Return whether ``raw`` contains NUL bytes, a UNC share (``\\\\server\\...``), or a Windows device path."""
    if not raw or "\x00" in raw:
        return True
    normalized = raw.replace("/", "\\")
    return normalized.startswith("\\\\")


def open_file(path: Path, roots: list[Path]) -> None:
    """Open ``path`` with its usual program.

    Raises:
        PermissionError: for unsafe UNC/device/NUL paths, programs and scripts, or anything outside user folders.
    """
    if is_unsafe_windows_path(str(path)):
        raise PermissionError("UNC, device, and NUL-bearing paths are not allowed")
    real = path.resolve()
    if real.suffix.lower().lstrip(".") in BLOCKED_TYPES:
        raise PermissionError("programs and scripts are not opened by name")
    if not any(root.resolve() in real.parents for root in roots):
        raise PermissionError("that file is outside your folders")
    os.startfile(str(real))  # noqa: S606 - a document of the user's, by its own program; programs are refused above
