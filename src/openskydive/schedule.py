"""Saved macros and routines that start at a time or on an event, and ask first (CR6).

"Every Monday at 9, run the price checker macro" or "when I unlock the computer, run the routine good morning". A
schedule holds the user's own request, which must name a saved macro or routine; when it is due and the user has been
idle for a few seconds, the bar asks, and only a physical yes starts it, exactly as if the user had just said it.
Nothing runs unattended, a run missed while the app was closed is only reported, and schedules expire.

Entry points: :func:`understand` (spoken commands), :class:`ScheduleStore`, :func:`next_due`, :class:`Scheduler`.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime as dt
import json
import logging
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from openskydive.paths import DATA_DIR
from openskydive.state import words

log = logging.getLogger(__name__)

SCHEDULE_PATH = DATA_DIR / "schedule.json"
MAX_SCHEDULES = 30
KEEP_DAYS = 182
# A laptop that slept through 9:00 and wakes at 9:40 still runs the 9:00 schedule; at 10:30 it only reports it.
GRACE = dt.timedelta(hours=1)
IDLE_BEFORE_ASKING_S = 5.0
CHECK_EVERY_S = 5.0
# Flush ``last_seen`` to disk at most this often while idle so schedule.json is not rewritten every 5 seconds (CR54).
LAST_SEEN_FLUSH_S = 120.0

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
Every = Literal["day", "weekday", "week", "month"]
FileType = Literal["pdf", "csv", "xlsx", "docx", "txt", "png", "jpg", "zip"]


class ScheduleError(ValueError):
    """A schedule is not valid or cannot be saved; the message is for the user."""


class When(BaseModel):
    """A time (``every`` and ``at``) or an event (``event``)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    every: Every | None = None
    at: str = Field(default="", pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$|^$")
    days: tuple[Literal["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"], ...] = ()
    day: int = Field(default=0, ge=0, le=28)
    event: Literal["unlock", "file_in"] | None = None
    folder: str = Field(default="", max_length=200)
    types: tuple[FileType, ...] = ()

    @model_validator(mode="after")
    def _one_kind(self) -> When:
        if (self.every is None) == (self.event is None):
            raise ValueError("a schedule needs either a time or an event")
        if self.every and not self.at:
            raise ValueError("a time needs an hour")
        if self.every == "week" and not self.days:
            raise ValueError("a weekly schedule needs its days")
        if self.every == "month" and not self.day:
            raise ValueError("a monthly schedule needs its day")
        if self.event == "file_in" and not self.folder:
            raise ValueError("watching for files needs a folder")
        return self

    def text(self) -> str:
        """Describe when, for the list and the question."""
        if self.event == "unlock":
            return "when you unlock the computer"
        if self.event == "file_in":
            kinds = "/".join(self.types) or "any"
            return f"when a {kinds} file arrives in {self.folder}"
        days = {
            "day": "every day",
            "weekday": "every weekday",
            "week": "every " + ", ".join(d.title() for d in self.days),
            "month": f"on day {self.day} of every month",
        }
        return f"{days[self.every or 'day']} at {self.at}"


class Schedule(BaseModel):
    """One schedule: the user's request, when, and how long it lasts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str = Field(min_length=1, max_length=60)
    request: str = Field(min_length=3, max_length=300)
    when: When
    mode: Literal["ask", "notify"] = "ask"
    expires: dt.date
    paused: bool = False


# --- spoken commands ----------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Command:
    """What the user asked about schedules."""

    kind: Literal["add", "list", "pause", "resume", "delete", "renew"]
    request: str = ""
    when: When | None = None
    name: str = ""


_TIME = r"(?:at\s+)?(\d{1,2})(?:[:h.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?"
_DAY_WORDS = "|".join(DAYS) + r"|mondays|tuesdays|wednesdays|thursdays|fridays|saturdays|sundays"
_ADD_TIME = re.compile(
    rf"^(?:every|each)\s+(?P<every>day|weekday|working day|morning|evening|(?:(?:{_DAY_WORDS})(?:\s*(?:,|and)\s*)?)+)"
    rf"\s*,?\s*{_TIME}\s*,?\s*(?:please\s+)?(?P<request>(?:run|start|do)\b.+)$",
    re.IGNORECASE,
)
_ADD_MONTH = re.compile(
    rf"^on\s+the\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?(?:every|each)\s+month\s*,?\s*{_TIME}\s*,?\s*"
    r"(?P<request>(?:run|start|do)\b.+)$",
    re.IGNORECASE,
)
_ADD_UNLOCK = re.compile(
    r"^(?:when(?:ever)?|each time|every time)\s+i\s+unlock\s+(?:the|my)\s+(?:computer|pc|laptop)\s*,?\s*"
    r"(?P<request>(?:run|start|do)\b.+)$",
    re.IGNORECASE,
)
_ADD_FILE = re.compile(
    r"^(?:when(?:ever)?|each time|every time)\s+an?\s+(?P<type>pdf|csv|xlsx|excel|docx|word|txt|png|jpg|zip)?\s*"
    r"(?:file\s+)?(?:lands|arrives|appears|is saved)\s+in\s+(?:my\s+|the\s+)?(?P<folder>downloads|documents|desktop)"
    r"(?:\s+folder)?\s*,?\s*(?P<request>(?:run|start|do)\b.+)$",
    re.IGNORECASE,
)
_LIST = re.compile(r"^(?:list|show|what are)\s+(?:all\s+)?(?:my|the)\s+schedules?\b", re.IGNORECASE)
_PAUSE = re.compile(r"^(pause|stop|resume|restart|continue)\s+(?:all\s+)?(?:my\s+|the\s+)?schedules?\s*$", re.I)
_DELETE = re.compile(r"^(?:delete|remove|cancel)\s+(?:the\s+|my\s+)?schedule\s+(?:called\s+)?(?P<name>.+)$", re.I)
_RENEW = re.compile(r"^(?:renew|extend|keep)\s+(?:the\s+|my\s+)?schedule\s+(?:called\s+)?(?P<name>.+)$", re.I)
_TYPES = {"excel": "xlsx", "word": "docx"}


def _clock(hour: str, minute: str | None, half: str | None) -> str:
    h, m = int(hour), int(minute or 0)
    marker = (half or "").replace(".", "").casefold()
    if marker == "pm" and h < 12:
        h += 12
    if marker == "am" and h == 12:
        h = 0
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ScheduleError("that is not a time of day")
    return f"{h:02d}:{m:02d}"


def understand(text: str) -> Command | None:
    """Return what ``text`` asks about schedules, or ``None`` if nothing.

    Raises:
        ScheduleError: if it is about a schedule but cannot be one, such as "at 25:00".
    """
    said = " ".join(text.strip().rstrip(".!?").split())
    if _LIST.match(said):
        return Command("list")
    if match := _PAUSE.match(said):
        return Command("pause" if match[1].casefold() in {"pause", "stop"} else "resume")
    if match := _DELETE.match(said):
        return Command("delete", name=match["name"])
    if match := _RENEW.match(said):
        return Command("renew", name=match["name"])
    if match := _ADD_TIME.match(said):
        every_text = match["every"].casefold()
        time = _clock(match[2], match[3], match[4])
        if every_text in {"day", "morning", "evening"}:
            when = When(every="day", at=time)
        elif every_text in {"weekday", "working day"}:
            when = When(every="weekday", at=time)
        else:
            days = tuple(d for d in DAYS if d in every_text)
            when = When(every="week", at=time, days=days)  # type: ignore[arg-type]
        return Command("add", match["request"], when)
    if match := _ADD_MONTH.match(said):
        day = int(match["day"])
        if not 1 <= day <= 28:
            raise ScheduleError("a monthly schedule can run on day 1 to 28, so that every month has it")
        return Command("add", match["request"], When(every="month", day=day, at=_clock(match[2], match[3], match[4])))
    if match := _ADD_UNLOCK.match(said):
        return Command("add", match["request"], When(event="unlock"))
    if match := _ADD_FILE.match(said):
        kind = (match["type"] or "").casefold()
        types = (_TYPES.get(kind, kind),) if kind else ()
        when = When(event="file_in", folder=match["folder"].title(), types=types)  # type: ignore[arg-type]
        return Command("add", match["request"], when)
    return None


# --- keeping ------------------------------------------------------------------------------------------------------


class ScheduleStore:
    """The schedules in one readable file, plus when the app last looked, to tell missed runs."""

    def __init__(self, path: Path = SCHEDULE_PATH) -> None:
        """Use ``path``."""
        self._path = path
        self._lock = threading.Lock()
        self._cache_stat: tuple[int, int] | None = None
        self._cache_data: tuple[list[Schedule], dt.datetime | None] = ([], None)

    def load(self) -> list[Schedule]:
        """Return the schedules; a damaged file counts as none, and the log says so."""
        return self._read()[0]

    def last_seen(self) -> dt.datetime | None:
        """Return when the app last checked the schedules."""
        return self._read()[1]

    def _read(self) -> tuple[list[Schedule], dt.datetime | None]:
        with self._lock:
            try:
                st = self._path.stat()
            except OSError:
                self._cache_stat = None
                self._cache_data = ([], None)
                return [], None
            stat_key = (st.st_mtime_ns, st.st_size)
            if self._cache_stat == stat_key:
                return list(self._cache_data[0]), self._cache_data[1]
            try:
                data = json.loads(self._path.read_text(encoding="utf-8"))
                found = [Schedule.model_validate(item) for item in data.get("schedules", [])][:MAX_SCHEDULES]
                seen = data.get("last_seen")
                seen_dt = dt.datetime.fromisoformat(seen) if seen else None
                self._cache_stat = stat_key
                self._cache_data = (list(found), seen_dt)
                return found, seen_dt
            except (OSError, ValueError, ValidationError) as exc:
                log.warning("the schedules cannot be read: %s", exc)
                self._cache_stat = None
                self._cache_data = ([], None)
                return [], None

    def save(self, schedules: list[Schedule], last_seen: dt.datetime | None = None) -> None:
        """Write all schedules at once."""
        if len(schedules) > MAX_SCHEDULES:
            raise ScheduleError(f"There are {MAX_SCHEDULES} schedules already. Delete one first")
        seen = last_seen if last_seen is not None else self.last_seen()
        seen_iso = seen.isoformat(timespec="seconds") if seen else None
        data = {
            "schedules": [s.model_dump(mode="json") for s in schedules],
            "last_seen": seen_iso,
        }
        with self._lock:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self._path.with_suffix(".tmp")
            temporary.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            temporary.replace(self._path)
            try:
                st = self._path.stat()
                self._cache_stat = (st.st_mtime_ns, st.st_size)
                self._cache_data = (list(schedules), dt.datetime.fromisoformat(seen_iso) if seen_iso else None)
            except OSError:
                self._cache_stat = None

    def add(self, request: str, when: When, today: dt.date) -> Schedule:
        """Add a schedule for ``request`` and return it; one with the same request and time replaces the old one."""
        name = " ".join(re.sub(r"^(?:run|start|do)\s+(?:the\s+)?", "", request, flags=re.I).split()[:6])[:60]
        made = Schedule(name=name or "schedule", request=request, when=when,
                        expires=today + dt.timedelta(days=KEEP_DAYS))  # fmt: skip
        kept = [s for s in self.load() if not (s.request == request and s.when == when)]
        self.save([*kept, made])
        return made

    def find(self, name: str) -> Schedule | None:
        """Return the schedule whose name holds all the given words, if exactly one does."""
        wanted = words(name) - {"the", "a", "my", "schedule"}
        fitting = [s for s in self.load() if wanted and wanted <= words(s.name)]
        return fitting[0] if len(fitting) == 1 else None


# --- timing -------------------------------------------------------------------------------------------------------


def _occurs_on(when: When, day: dt.date) -> bool:
    if when.every == "day":
        return True
    if when.every == "weekday":
        return day.weekday() < 5
    if when.every == "week":
        return DAYS[day.weekday()] in when.days
    return day.day == when.day


def next_due(when: When, after: dt.datetime) -> dt.datetime | None:
    """Return the first time after ``after`` at which a timed schedule is due; ``None`` for an event."""
    if when.every is None:
        return None
    hour, minute = (int(part) for part in when.at.split(":"))
    for offset in range(0, 62):
        day = after.date() + dt.timedelta(days=offset)
        moment = dt.datetime.combine(day, dt.time(hour, minute), tzinfo=after.tzinfo)
        if moment > after and _occurs_on(when, day):
            return moment
    return None


def missed(schedules: list[Schedule], since: dt.datetime | None, now: dt.datetime) -> list[Schedule]:
    """Return the timed schedules that fell due between ``since`` and ``now - GRACE`` while nobody looked."""
    if since is None:
        return []
    late = []
    for schedule in schedules:
        due = next_due(schedule.when, since)
        if due is not None and due <= now - GRACE and not schedule.paused:
            late.append(schedule)
    return late


# --- the background part ------------------------------------------------------------------------------------------


def idle_seconds() -> float:
    """Return the seconds since the last keyboard or mouse input."""

    class LastInput(ctypes.Structure):
        _fields_ = [("cbSize", wt.UINT), ("dwTime", wt.DWORD)]

    info = LastInput()
    info.cbSize = ctypes.sizeof(LastInput)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
        return 0.0
    return max(0.0, (ctypes.windll.kernel32.GetTickCount() - info.dwTime) / 1000.0)


def is_locked() -> bool:
    """Return whether the computer is locked: then the input desktop cannot be switched to."""
    user32 = ctypes.windll.user32
    desk = user32.OpenInputDesktop(0, False, 0x0100)  # DESKTOP_SWITCHDESKTOP
    if not desk:
        return True
    try:
        return not user32.SwitchDesktop(desk)
    finally:
        user32.CloseDesktop(desk)


@dataclass(frozen=True)
class Due:
    """A schedule that wants to run now, and why."""

    schedule: Schedule
    reason: str


class Scheduler:
    """Checks the schedules every few seconds and hands due ones to ``on_due``; asks nobody by itself.

    ``on_due`` returns whether it took the schedule (the app is idle and asks the user); if not, it is offered again on
    the next check, so a busy user is never interrupted.
    """

    def __init__(
        self,
        store: ScheduleStore,
        on_due: Callable[[Due], bool],
        tell: Callable[[str], None],
        *,
        now: Callable[[], dt.datetime] = lambda: dt.datetime.now().astimezone(),
        idle: Callable[[], float] = idle_seconds,
        locked: Callable[[], bool] = is_locked,
        folders: Callable[[str], Path | None] | None = None,
    ) -> None:
        """Connect the parts; the defaults read Windows, tests give their own."""
        self._store, self._on_due, self._tell = store, on_due, tell
        self._now, self._idle, self._locked, self._folders = now, idle, locked, folders or (lambda _name: None)
        self._pending: dict[str, Due] = {}
        self._next: dict[str, dt.datetime] = {}
        self._was_locked = False
        self._seen_files: dict[str, set[str]] = {}
        self._expired_told: set[str] = set()
        self._last_saved_at: dt.datetime | None = None
        self._pending_seen: dt.datetime | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def begin(self) -> list[Schedule]:
        """Report runs missed while the app was closed and set the next times; return the missed schedules."""
        now = self._now()
        schedules = self._store.load()
        seen = self._store.last_seen()
        late = missed(schedules, seen, now)
        for schedule in late:
            self._tell(f'I missed "{schedule.name}" while I was closed; say "{schedule.request}" to run it now.')
        # A time that fell due after the last look but within the grace period is still offered.
        since = max(seen, now - GRACE) if seen else now
        for schedule in schedules:
            if due := next_due(schedule.when, since):
                self._next[f"{schedule.name}|{schedule.when.text()}"] = due
        if schedules:
            self._store.save(schedules, now)
            self._last_saved_at = now
        return late

    def check(self) -> None:
        """Look once: what is due, which events happened, which schedules expired."""
        all_schedules = self._store.load()
        schedules = [s for s in all_schedules if not s.paused]
        if not schedules and not self._pending:
            return
        now = self._now()
        locked = self._locked()
        unlocked, self._was_locked = self._was_locked and not locked, locked
        for schedule in schedules:
            key = f"{schedule.name}|{schedule.when.text()}"
            if schedule.expires < now.date():
                if key not in self._expired_told:
                    self._expired_told.add(key)
                    self._tell(f'The schedule "{schedule.name}" has expired; say "renew schedule {schedule.name}".')
                continue
            reason = self._reason(schedule, key, now, unlocked)
            if reason:
                self._pending[key] = Due(schedule, reason)
        if self._pending and not locked and self._idle() >= IDLE_BEFORE_ASKING_S:
            key, due = next(iter(self._pending.items()))
            if self._on_due(due):
                del self._pending[key]
        self._pending_seen = now
        if self._last_saved_at is None or abs((now - self._last_saved_at).total_seconds()) >= LAST_SEEN_FLUSH_S:
            # Reload (stat-cached) so schedules added/edited while _on_due ran are never clobbered.
            self._store.save(self._store.load(), now)
            self._last_saved_at = now
            self._pending_seen = None

    def _reason(self, schedule: Schedule, key: str, now: dt.datetime, unlocked: bool) -> str:
        when = schedule.when
        if when.event == "unlock":
            return "you unlocked the computer" if unlocked else ""
        if when.event == "file_in":
            folder = self._folders(when.folder)
            if folder is None:
                return ""
            names = {p.name for p in folder.iterdir() if p.is_file()} if folder.is_dir() else set()
            before = self._seen_files.setdefault(key, names)
            fresh = {n for n in names - before if not when.types or n.lower().rsplit(".", 1)[-1] in when.types}
            self._seen_files[key] = names
            return f"{sorted(fresh)[0]} arrived in {when.folder}" if fresh else ""
        due = self._next.setdefault(key, next_due(when, now - dt.timedelta(seconds=1)) or now)
        if now < due:
            return ""
        self._next[key] = next_due(when, now) or now
        return "it is time" if now - due <= GRACE else ""

    def start(self) -> None:
        """Check in the background until :meth:`stop`."""
        self.begin()
        self._thread = threading.Thread(target=self._loop, name="scheduler", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """End the checks and flush any throttled ``last_seen`` timestamp."""
        self._stop.set()
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.0)
        if self._pending_seen is not None:
            try:
                all_schedules = self._store.load()
                if all_schedules:
                    self._store.save(all_schedules, self._pending_seen)
                    self._last_saved_at = self._pending_seen
            except (OSError, ValueError) as exc:
                log.debug("could not flush schedule last_seen on stop: %s", exc)
            self._pending_seen = None

    def _loop(self) -> None:
        while not self._stop.wait(CHECK_EVERY_S):
            try:
                self.check()
            except (OSError, ValueError) as exc:
                log.warning("the schedules were not checked: %s", exc)
