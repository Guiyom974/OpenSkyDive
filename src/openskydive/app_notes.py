"""Notes the owner teaches for one program by voice, and where they are kept (CR32).

"In Excel, remember that the totals are on the second sheet" is advice for the planner, and only while that program is
in front: it is shown with the program's tip and never as a global note. The notes are kept in ``data/app_memory.json``,
apart from ``data/memory.md``, so that the older file is never rewritten. They are advice, never permission:
nothing here reaches :class:`openskydive.policy.Policy`.

Entry points: :class:`AppMemoryStore`, :func:`understand` (a spoken command) and :func:`resolve_app`.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from openskydive import language
from openskydive.pages import BROWSERS
from openskydive.paths import APP_MEMORY_PATH
from openskydive.policy import holds_secret
from openskydive.state import clean

MAX_APPS = 40
MAX_PER_APP = 10
MAX_NOTE = 200
# What the planner may be shown for one program, the program's own tip included.
MAX_PROMPT = 600

# What people call a program, by the name of its executable.
KNOWN_NAMES = {
    "excel": "excel.exe",
    "word": "winword.exe",
    "powerpoint": "powerpnt.exe",
    "outlook": "outlook.exe",
    "notepad": "notepad.exe",
    "paint": "mspaint.exe",
    "calculator": "calculatorapp.exe",
    "calculatrice": "calculatorapp.exe",
    "vs code": "code.exe",
    "vscode": "code.exe",
    "visual studio code": "code.exe",
    "file explorer": "explorer.exe",
    "explorer": "explorer.exe",
    "explorateur": "explorer.exe",
    "spotify": "spotify.exe",
    "vlc": "vlc.exe",
    "teams": "ms-teams.exe",
}
_THIS_APP = frozenset(
    {"this app", "this program", "this application", "this window", "cette application", "ce programme"}
)


class NotesError(ValueError):
    """The notes cannot be kept as asked; the message is the answer to the person."""


class AppMemoryStore:
    """Short notes per program, in a JSON file written as a whole through a temporary file."""

    def __init__(self, path: Path = APP_MEMORY_PATH) -> None:
        """Keep the notes in ``path``."""
        self._path = path
        self._lock = threading.RLock()
        self._cache_stat: tuple[int, int] | None = None
        self._cache_apps: dict[str, list[str]] = {}

    def load(self) -> dict[str, list[str]]:
        """Return the notes by program, oldest first; a missing or damaged file gives none."""
        with self._lock:
            try:
                st = self._path.stat()
            except OSError:
                self._cache_stat = None
                self._cache_apps = {}
                return {}
            stat_key = (st.st_mtime_ns, st.st_size)
            if self._cache_stat == stat_key:
                return {exe: list(notes) for exe, notes in self._cache_apps.items()}
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                apps = data["apps"]
                parsed = {
                    str(exe): [clean(str(n), MAX_NOTE) for n in notes if clean(str(n), MAX_NOTE)]
                    for exe, notes in apps.items()
                    if isinstance(notes, list)
                }
                self._cache_stat = stat_key
                self._cache_apps = {exe: list(notes) for exe, notes in parsed.items()}
                return parsed
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                self._cache_stat = None
                self._cache_apps = {}
                return {}

    def _save(self, apps: dict[str, list[str]]) -> None:
        with self._lock:
            self._cache_stat = None
            self._cache_apps = {}
            self._path.parent.mkdir(parents=True, exist_ok=True)
            kept = {exe: notes for exe, notes in apps.items() if notes}
            temporary = self._path.with_suffix(".tmp")
            temporary.write_text(
                json.dumps({"version": 1, "apps": kept}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            temporary.replace(self._path)

    def add(self, exe: str, note: str) -> str:
        """Keep ``note`` for the program ``exe`` and return the cleaned note.

        Raises:
            NotesError: for an empty note, a secret, a browser, or when a limit is reached.
        """
        exe = exe.casefold()
        cleaned = clean(note, MAX_NOTE)
        if not cleaned:
            raise NotesError("There is nothing to remember.")
        if holds_secret(cleaned):
            raise NotesError("I do not save passwords, payment details or secrets.")
        if exe in BROWSERS:
            raise NotesError("I do not keep notes for a browser, because they would apply to every site.")
        with self._lock:
            apps = self.load()
            if exe not in apps and len(apps) >= MAX_APPS:
                raise NotesError(f"I already keep notes for {MAX_APPS} programs. Forget some first.")
            notes = [n for n in apps.get(exe, []) if n.casefold() != cleaned.casefold()]
            apps[exe] = [*notes, cleaned][-MAX_PER_APP:]
            self._save(apps)
            return cleaned

    def notes(self, exe: str) -> list[str]:
        """Return the notes of one program, oldest first."""
        return self.load().get(exe.casefold(), [])

    def clear_app(self, exe: str) -> int:
        """Forget the notes of one program and return how many there were."""
        with self._lock:
            apps = self.load()
            removed = len(apps.pop(exe.casefold(), []))
            if removed:
                self._save(apps)
            return removed

    def clear(self) -> int:
        """Forget every note and return how many there were (used by "wipe my data")."""
        with self._lock:
            count = sum(len(notes) for notes in self.load().values())
            self._path.unlink(missing_ok=True)
            self._cache_stat = None
            self._cache_apps = {}
            return count

    def prompt_text(self, exe: str, budget: int = MAX_PROMPT) -> str:
        """Return the notes of ``exe`` for the planner, newest first, as lines within ``budget`` characters."""
        lines: list[str] = []
        used = 0
        for note in reversed(self.notes(exe)):
            if used + len(note) + 3 > budget:
                break
            lines.append(f"- {note}")
            used += len(note) + 3
        lines.reverse()
        return "\n".join(lines)


@dataclass(frozen=True)
class Command:
    """A spoken command about notes: ``add`` and ``clear`` need an app, ``list`` may name one."""

    kind: Literal["add", "list", "clear"]
    app: str
    note: str = ""


_APP = r"[\w .+-]+"
_REMEMBER = r"(?:remember|note|retiens|rappelle toi|souviens toi)"
_ADD = re.compile(
    rf"^(?:please )?(?:(?:in|for|dans|pour) (?P<app>{_APP}?)[, ]+(?:please )?{_REMEMBER}"
    r"(?: for (?:this app|this program))?(?: that| que)?"
    rf"|{_REMEMBER} for (?P<app2>this app|this program|cette application|ce programme|[\w.+-]+))"
    r"[:, ]+(?P<note>.+)$"
)
_LIST = re.compile(
    r"^(?:what do you know about|what notes do you have (?:for|on)|que sais tu (?:sur|de)"
    rf"|quelles notes (?:as tu )?(?:pour|sur)) (?P<app>{_APP})$"
)
_CLEAR = re.compile(
    r"^(?:forget (?:what you know about|the notes (?:for|on))"
    rf"|oublie (?:ce que tu sais sur|les notes (?:de|sur))) (?P<app>{_APP})$"
)


def understand(text: str) -> Command | None:
    """Return the command that ``text`` is, in English or French, or ``None``."""
    low = " ".join(re.sub(r"[?!]+|(?<!\d)\.(?!\d)", " ", language.fold(text.casefold().replace("\u2019", "'"))).split())
    low = low.replace("'", " ")
    if found := _ADD.match(low):
        app = found["app"] or found["app2"]
        original = re.search(
            re.escape(found["note"]).replace(r"\ ", r"\s+"),
            language.fold(text.replace("\u2019", "'")).replace("'", " "),
            re.I,
        )
        note = text[original.start() : original.end()] if original else found["note"]
        return Command("add", app.strip(), note.strip())
    if found := _LIST.match(low):
        return Command("list", found["app"].strip())
    if found := _CLEAR.match(low):
        return Command("clear", found["app"].strip())
    return None


def resolve_app(name: str, active: str, open_programs: frozenset[str]) -> str:
    """Return the executable that ``name`` means: "this app" is ``active``, else a known name or one open program.

    Raises:
        NotesError: if ``name`` names no program, or more than one.
    """
    folded = " ".join(language.fold(name.casefold()).split())
    if folded in _THIS_APP:
        if not active:
            raise NotesError("I do not know which program is in front.")
        return active.casefold()
    if folded in KNOWN_NAMES:
        return KNOWN_NAMES[folded]
    stem = folded.replace(" ", "")
    matches = sorted(exe for exe in open_programs if exe.removesuffix(".exe") == stem)
    if not matches:
        matches = sorted(exe for exe in open_programs if stem and stem in exe.removesuffix(".exe"))
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise NotesError(
            f'I do not know a program called "{clean(name, 40)}". Open it, or say "this app" with it in front.'
        )
    raise NotesError(f"Which one: {', '.join(matches[:4])}?")


def answer(command: Command, store: AppMemoryStore, active: str, open_programs: frozenset[str]) -> str:
    """Carry out ``command`` and return what to say. Errors come back as their own message."""
    try:
        exe = resolve_app(command.app, active, open_programs)
        label = exe.removesuffix(".exe")
        if command.kind == "add":
            store.add(exe, command.note)
            return f"Okay, I will remember that for {label}."
        if command.kind == "clear":
            removed = store.clear_app(exe)
            return (
                f"Forgot {removed} note{'s' if removed != 1 else ''} for {label}."
                if removed
                else f"I had no notes for {label}."
            )
        notes = store.notes(exe)
        return f"Notes for {label}: " + "; ".join(notes) + "." if notes else f"I have no notes for {label}."
    except NotesError as exc:
        return str(exc)
