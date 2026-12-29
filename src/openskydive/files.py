"""Opening files by name (CR7): "open the budget spreadsheet", "open the PDF I downloaded yesterday".

An index of the names and dates of the files in the user's folders, and of the names of folders elsewhere, is built in
memory (never written to disk). It is made in the background, again after ten minutes, and at once when a request finds
nothing or asks for the newest file. A request counts only if it names a kind of file, a file ending or a time, so "open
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
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from openskydive import shell, win32
from openskydive.downloads import default_roots
from openskydive.macros import BLOCKED_TYPES
from openskydive.state import words

log = logging.getLogger(__name__)

MAX_FILES = 20_000
MAX_DEPTH = 5
KEEP_INDEX_S = 600.0
# A search that needs the newest files reads the folders again, unless that was just done.
RENEW_AFTER_S = 10.0
# Folders elsewhere, such as on a data drive, are known by name only, down to this depth and for at most this long.
MAX_FOLDERS, FOLDER_DEPTH, FOLDERS_S = 5_000, 4, 2.0
MAX_LISTED = 5
_SKIPPED_DIRS = {"node_modules", "appdata", "__pycache__", ".git", ".venv", "venv", "$recycle.bin", "site-packages"}
# Folders of Windows and its programs at the top of a drive, which nobody opens by name.
_SYSTEM_DIRS = frozenset(
    {
        "windows",
        "program files",
        "program files (x86)",
        "programdata",
        "users",
        "perflogs",
        "recovery",
        "system volume information",
        "msocache",
        "windowsapps",
        "onedrivetemp",
    }
)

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
# Files that people make, look at or listen to.
DOCUMENTS = frozenset().union(*KINDS.values()) | frozenset(
    "odg odf pages key numbers epub mobi htm html zip 7z rar psd ai svg tif tiff indd blend xcf kra als flp aup3 mscz "
    "musicxml mid kdenlive prproj drp srt eml msg ics vcf ipynb drawio vsdx one mpg mpeg wmv m4v ogg opus aac".split()
)
# Pictures, drawings, tracks and models as cameras, phones, planners and printers make them: data and nothing else.
_DATA = frozenset(
    "jfif avif jxl heif dng cr2 cr3 nef arw orf rw2 raf raw dwg dxf gpx kml kmz geojson stl obj 3mf step stp ply glb "
    "gltf fbx skp ttf otf ass vtt lrc m3u m3u8 cue mka mts m2ts 3gp flv aiff aif wma amr djvu cbz cbr fb2 azw3 xps "
    "oxps gz tar bz2 xz zst parquet sqlite dbf bmp ico webm wps wpd dotx potx xltx".split()
)
# Text of programs and settings, which opens in an editor.
_TEXTS = frozenset(
    "json jsonl xml yaml yml toml ini cfg conf log tsv css scss c h cc cpp hpp cs java kt go rs rb swift ts tsx jsx "
    "sql "
    "tex bib diff patch".split()
)
# Scripts of languages that run only where somebody has installed them.
_SCRIPTS = frozenset("py pyw pyz rb pl php sh bash ahk au3 lua r jl tcl".split())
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
    # Whether a kind of file was named: "today's weather" has only a time, and is not about a file.
    says_file: bool = True

    @property
    def by_time(self) -> bool:
        """Whether the request tells the file by its age, such as the latest one."""
        return bool(self.days) or self.newest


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
    return FileRequest(name_words, frozenset(endings - BLOCKED_TYPES), days, newest, bool(kinds or endings))


def choice(text: str) -> int | None:
    """Return the number in "open 2" or "number 2", 0-based, or ``None``."""
    match = _CHOICE.match(text.strip())
    return int(match["n"]) - 1 if match else None


def folders_below(root: Path, limit: int = MAX_FOLDERS, seconds: float = FOLDERS_S) -> list[Path]:
    """Return the folders below ``root``, those near the top first, without looking at any file."""
    found: list[Path] = []
    queue = deque([(root, 0)])
    until = time.perf_counter() + seconds
    while queue and len(found) < limit and time.perf_counter() < until:
        folder, depth = queue.popleft()
        try:
            with os.scandir(folder) as listed:
                below = [Path(e.path) for e in listed if e.is_dir(follow_symlinks=False) and not _is_skipped(e.name)]
        except OSError:
            continue
        if folder == Path(folder.anchor):
            below = [path for path in below if path.name.casefold() not in _SYSTEM_DIRS]
        found += below
        if depth + 1 < FOLDER_DEPTH:
            queue.extend((path, depth + 1) for path in below)
    return found[:limit]


def _is_skipped(name: str) -> bool:
    return name.startswith((".", "~$", "$")) or name.casefold() in _SKIPPED_DIRS


def _walk(root: Path, folders: list[Path]) -> Iterable[Found]:
    """Yield the files below ``root``, and add the folders on the way to ``folders``."""
    stack = [(root, 0)]
    while stack:
        folder, depth = stack.pop()
        try:
            entries = list(os.scandir(folder))
        except OSError:
            continue
        for entry in entries:
            if _is_skipped(entry.name):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry.path))
                    if depth < MAX_DEPTH:
                        stack.append((Path(entry.path), depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    yield Found(Path(entry.path), entry.stat(follow_symlinks=False).st_mtime)
            except OSError:
                continue


class FileIndex:
    """Names and dates of the user's files, and the names of folders, in memory only."""

    def __init__(
        self,
        roots: Callable[[], list[Path]] = default_roots,
        clock: Callable[[], float] = time.time,
        more_folders: Callable[[], list[Path]] = list,
    ) -> None:
        """Index the files and folders below ``roots``, and only the folders below ``more_folders``."""
        self._roots, self._more_folders, self._clock = roots, more_folders, clock
        self._files: list[Found] = []
        self._folders: list[Path] = []
        # When the index was made; ``None`` before the first time.
        self._built: float | None = None
        self._lock = threading.Lock()
        # The last list shown to the user, for "open 2".
        self.offered: list[Path] = []

    def files(self) -> list[Found]:
        """Return the index. One older than ten minutes is still returned, while a new one is made."""
        if self._built is None:
            self._build()
        elif self._clock() - self._built > KEEP_INDEX_S:
            self.prepare()
        return self._files

    def folders(self) -> list[Path]:
        """Return the folders in the index, as :meth:`files` does with the files."""
        self.files()
        return self._folders

    def prepare(self) -> threading.Thread:
        """Make the index in the background, so that no request has to wait for it."""
        maker = threading.Thread(target=self._build, name="file-index", daemon=True)
        maker.start()
        return maker

    def renew(self) -> bool:
        """Make the index again for a request that found nothing; return whether it was old enough for that."""
        if self._built is not None and self._clock() - self._built <= RENEW_AFTER_S:
            return False
        self._build()
        return True

    def _build(self) -> None:
        asked = self._clock()
        with self._lock:
            if self._built is not None and self._built >= asked:
                return  # another thread has just made it
            found: list[Found] = []
            folders: list[Path] = []
            for root in self._roots():
                for item in _walk(root, folders):
                    if item.path.suffix.lower().lstrip(".") not in BLOCKED_TYPES:
                        found.append(item)
                    if len(found) >= MAX_FILES:
                        break
            for root in self._more_folders():
                folders += folders_below(root)
            self._files, self._folders, self._built = found, list(dict.fromkeys(folders)), self._clock()

    def search(self, request: FileRequest) -> list[Found]:
        """Return the fitting files, best first."""
        # "The file I just downloaded" is newer than the index.
        if request.by_time:
            self.renew()
        return self._search(request) or (self._search(request) if self.renew() else [])

    def _search(self, request: FileRequest) -> list[Found]:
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


def may_run(path: Path) -> bool:
    """Return whether opening the file at ``path`` could run something: a program, a script or a macro.

    Only endings that are known to be harmless count as such. There is always one more that Windows can start.
    """
    ending = path.suffix.casefold().lstrip(".")
    return ending not in DOCUMENTS and ending not in _TEXTS and ending not in _DATA


def is_program(path: Path) -> bool:
    """Return whether the file at ``path`` is known to be a program, a script or an installer, by its ending."""
    return path.suffix.casefold().lstrip(".") in BLOCKED_TYPES | _SCRIPTS


def open_file(path: Path, roots: list[Path]) -> None:
    """Open ``path`` with its usual program.

    Raises:
        PermissionError: for unsafe UNC/device/NUL paths, programs and scripts, what may run and was downloaded, or
            anything outside user folders.
    """
    if is_unsafe_windows_path(str(path)):
        raise PermissionError("UNC, device, and NUL-bearing paths are not allowed")
    real = path.resolve()
    if real.suffix.lower().lstrip(".") in BLOCKED_TYPES:
        raise PermissionError("programs and scripts are not opened by name")
    if may_run(real) and shell.is_from_the_web(real):
        raise PermissionError("it came from the internet and may run a program")
    if not any(root.resolve() in real.parents for root in roots):
        raise PermissionError("that file is outside your folders")
    os.startfile(str(real))  # noqa: S606 - a document of the user's, by its own program; programs are refused above
