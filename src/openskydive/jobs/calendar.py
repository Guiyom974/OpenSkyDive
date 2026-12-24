"""Reading and filling in Google Calendar in the user's browser, and the job "find a slot next week for a call".

Google Calendar names every event for screen readers with its times, title and date, and that is what is read here.
Something that looks like an event but cannot be read is reported, never counted as free time.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from urllib.parse import urlencode

from openskydive.agent import Result
from openskydive.jobs import tabular
from openskydive.jobs.base import Job, JobError, picked
from openskydive.jobs.reading import says, until
from openskydive.jobs.world import BrowserError, View
from openskydive.pages import is_address, wants_sign_in
from openskydive.state import clean, words

WEEKDAYS = "monday tuesday wednesday thursday friday saturday sunday".split()
# Nothing in the settings says when the user works; the report names these hours, so a wrong guess is seen.
WORK_START, WORK_END = dt.time(9), dt.time(17, 30)
STEP = dt.timedelta(minutes=30)
SLOTS = 3
MEET = "Add Google Meet video conferencing"

_TIME = r"(\d{1,2})(?:[:h.](\d{2})?)?\s*([ap]\.?m\.?)?"
_RANGE = re.compile(rf"(?<![\d:]){_TIME}\s*(?:to|until|à|-|–|—)\s*{_TIME}(?![\d:])", re.IGNORECASE)
_DAY = r"(?:(\d{1,2})(?:er)? ([^\W\d_]{3,})\.?,? (\d{4})|([^\W\d_]{3,}) (\d{1,2}),? (\d{4}))"
_ALL_DAY = re.compile(r"^\s*(?:all day|toute la journée)\b", re.IGNORECASE)
_DECLINED = re.compile(r",\s*(?:declined|refusé)\b", re.IGNORECASE)
_KINDS = frozenset({"Button", "ListItem", "DataItem", "Custom", "Group", "Hyperlink"})


@dataclass(frozen=True)
class Event:
    """One entry of the calendar in local time."""

    start: dt.datetime
    end: dt.datetime
    title: str
    all_day: bool = False


def clock(hour: str, minute: str | None, half: str | None) -> dt.time | None:
    """Return a time of day from its parts, or ``None`` if there is no such time."""
    number, more = int(hour), int(minute or 0)
    if half:
        if not 1 <= number <= 12:
            return None
        number = number % 12 + (12 if half.casefold().startswith("p") else 0)
    return dt.time(number, more) if number < 24 and more < 60 else None


def day_in(text: str) -> dt.date | None:
    """Return the last full date in ``text``, such as "December 28, 2026"."""
    found = None
    for match in re.finditer(_DAY, text):
        day, month, year = (match[1], match[2], match[3]) if match[1] else (match[5], match[4], match[6])
        number = tabular.MONTHS.get(month.casefold())
        if number:
            try:
                found = dt.date(int(year), number, int(day))
            except ValueError:
                continue
    return found


def read_event(label: str) -> Event | None:
    """Read the name that Google Calendar gives an event, such as "10am to 11am, Standup, ..., December 28, 2026"."""
    day = day_in(label)
    if day is None:
        return None
    if _ALL_DAY.match(label):
        title = label.split(",")[1].strip() if "," in label else ""
        start = dt.datetime.combine(day, dt.time())
        return Event(start, start + dt.timedelta(days=1), title, all_day=True)
    match = _RANGE.search(label)
    if match is None:
        return None
    # "10 to 11am": the half of the day stands only once.
    first, last = clock(match[1], match[2], match[3] or match[6]), clock(match[4], match[5], match[6])
    if first is not None and last is not None and match[6] and not match[3] and first > last:
        first = clock(match[1], match[2], "am")
    if first is None or last is None:
        return None
    start, end = dt.datetime.combine(day, first), dt.datetime.combine(day, last)
    if end <= start:
        end += dt.timedelta(days=1)
    title = next((p.strip() for p in label[match.end() :].split(",") if p.strip()), "")
    return Event(start, end, title)


def open_view(job: Job, address: str) -> View:
    """Open a page of Google Calendar.

    Raises:
        JobError: if it does not open or wants a sign-in.
    """
    try:
        view = job.world.browser.open(address)
    except BrowserError as exc:
        raise JobError(f"I could not open your calendar: {exc}") from exc
    if wants_sign_in(view.title) or "accounts.google." in view.address:
        raise JobError("Google Calendar asks you to sign in. Do that in the browser and ask again")
    return view


def _names_a(months: set[str]) -> Callable[[View], bool]:
    """Return a test for a page that shows one of the months, and so has loaded its week."""
    return lambda view: bool(words(f"{view.title} {view.text}") & months)


def events(job: Job, first: dt.date, last: dt.date) -> list[Event]:
    """Return the events from ``first`` to ``last``, sorted by their start; those the user declined are left out.

    Raises:
        JobError: if the calendar cannot be read; then nothing counts as free.
    """
    found: dict[Event, None] = {}
    monday = first - dt.timedelta(days=first.weekday())
    while monday <= last:
        job.world.check()
        view = open_view(job, f"https://calendar.google.com/calendar/r/week/{monday.year}/{monday.month}/{monday.day}")
        months = {name for name, n in tabular.MONTHS.items() if n in {monday.month, (monday + dt.timedelta(6)).month}}
        shown = _names_a(months)
        view = until(job, view, shown)
        if not shown(view):
            raise JobError("I could not read your calendar, so I cannot tell when you are free")
        for kind, name in view.pieces:
            if kind not in _KINDS or _DECLINED.search(name):
                continue
            event = read_event(name)
            if event is not None:
                found[event] = None
            elif _RANGE.search(name) and "," in name and len(name) > 15 and day_in(name) is None:
                raise JobError(f"I could not read the calendar entry '{clean(name, 60)}', so I cannot tell when you "
                               "are free")  # fmt: skip
        monday += dt.timedelta(days=7)
    start, end = dt.datetime.combine(first, dt.time()), dt.datetime.combine(last + dt.timedelta(1), dt.time())
    return sorted((e for e in found if e.start < end and e.end > start), key=lambda e: e.start)


def conflicts(listed: Sequence[Event], start: dt.datetime, end: dt.datetime) -> list[Event]:
    """Return the events that overlap a time; one that ends when it starts does not."""
    return [e for e in listed if not e.all_day and e.start < end and e.end > start]


def free_slots(listed: Sequence[Event], days: Sequence[dt.date], length: dt.timedelta, after: dt.datetime) -> list[
    dt.datetime
]:  # fmt: skip
    """Return up to three free starts within the working hours, on different days as far as there are any."""
    by_day: list[list[dt.datetime]] = []
    for day in days:
        start, end = dt.datetime.combine(day, WORK_START), dt.datetime.combine(day, WORK_END)
        fitting = []
        while day.weekday() < 5 and start + length <= end:
            if start > after and not conflicts(listed, start, start + length):
                fitting.append(start)
            start += STEP
        if fitting:
            by_day.append(fitting)
    chosen: list[dt.datetime] = []
    while len(chosen) < SLOTS and any(by_day):
        for fitting in by_day:
            if fitting and len(chosen) < SLOTS:
                chosen.append(fitting.pop(0))
                # Two slots of one day should be two real choices, not 9:00 and 9:30.
                fitting[:] = [s for s in fitting if s >= chosen[-1] + length]
    return sorted(chosen)


def template(title: str, start: dt.datetime, end: dt.datetime, zone: str, *, guest: str = "", details: str = "") -> str:
    """Return the address of a filled-in new event; opening it saves nothing."""
    form = "%Y%m%dT%H%M%S"
    fields = {"action": "TEMPLATE", "text": title, "dates": f"{start:{form}}/{end:{form}}"}
    fields |= {k: v for k, v in (("ctz", zone), ("add", guest), ("details", details)) if v}
    return f"https://calendar.google.com/calendar/render?{urlencode(fields)}"


def create(job: Job, title: str, start: dt.datetime, end: dt.datetime) -> None:
    """Save an event without guests, and read it back from the calendar."""
    view = open_view(job, template(title, start, end, job.world.zone))

    def filled(page: View) -> bool:
        return says(f"{page.title} {page.text} {' '.join(n for _, n in page.pieces)}", title)

    if not filled(until(job, view, filled)):
        job.check("the new event was filled in", ok=False)
        return
    try:
        job.world.browser.click("Save")
    except BrowserError as exc:
        job.note(f"The event is filled in but not saved: {exc}.")
        job.check("the event was saved", ok=False)
        return
    saved = [e for e in events(job, start.date(), start.date()) if e.start == start and e.end == end]
    zone = job.world.zone or "your local time"
    job.check(
        f"the calendar shows '{title}' on {start:%A %d %B %Y}, {start:%H:%M} to {end:%H:%M} ({zone})",
        any(words(title) & words(e.title) for e in saved),
    )


# --- the job ----------------------------------------------------------------------------------------------------------


def spoken_address(text: str) -> str | None:
    """Return the mail address in an answer, also when it was dictated as "anna at example dot com"."""
    text = text.strip().rstrip(".").casefold()
    if " at " in text:
        text = re.sub(r"\s+dot\s+", ".", re.sub(r"\s+at\s+", "@", text))
    found = re.search(r"[^\s<>\"']+@[^\s<>\"']+", text)
    return found[0] if found and is_address(found[0]) else None


def person(goal: str) -> str:
    """Return the name after "with" in a request."""
    found = re.search(r"\b(?:with|avec) ((?:[A-Z][\w'’-]+)(?: [A-Z][\w'’-]+)?)", goal)
    return found[1] if found else ""


def length_of(goal: str) -> dt.timedelta:
    """Return how long the call should be; an hour if the request does not say."""
    text = " ".join(goal.casefold().replace("-", " ").split())
    if found := re.search(r"(\d+) ?(?:min|minutes?)\b", text):
        return dt.timedelta(minutes=max(10, min(480, int(found[1]))))
    if re.search(r"half (?:an )?hour|demi heure", text):
        return dt.timedelta(minutes=30)
    numbers = {"two": 2, "three": 3, "deux": 2}
    found = re.search(r"\b(\d|two|three|deux) ?(?:hours?|h|heures?)\b", text)
    return dt.timedelta(hours=numbers.get(found[1], 0) or int(found[1])) if found else dt.timedelta(hours=1)


def find_slot(job: Job) -> Result:
    """Offer three free slots of next week and fill in the invitation for one, without sending it."""
    name = person(job.goal) or job.ask("Who is the call with?")
    length = length_of(job.goal)
    now = job.world.now().replace(tzinfo=None)
    monday = now.date() + dt.timedelta(days=7 - now.weekday())
    days = [monday + dt.timedelta(days=i) for i in range(5)]
    job.tell("Reading next week in your calendar")
    listed = job.once("events", lambda: events(job, days[0], days[-1]))
    slots = free_slots(listed, days, length, now)
    minutes = int(length.total_seconds() // 60)
    if not slots:
        raise JobError(f"next week has no free {minutes} minutes between {WORK_START:%H:%M} and {WORK_END:%H:%M}")
    shown = [f"{s:%A %d %B}, {s:%H:%M} to {s + length:%H:%M}" for s in slots]
    whole = [f"All day: {clean(e.title, 50)} on {e.start:%A}" for e in listed if e.all_day]
    options = "\n".join([*(f"{i}. {text}" for i, text in enumerate(shown, 1)), *whole])
    zone = job.world.zone or "your local time"
    start = slots[job.understand(f"Which slot for the call with {name}? Times are in {zone}.",
                                 lambda answer: _picked(answer, slots, shown), options)]  # fmt: skip
    known = {k.casefold(): v for k, v in job.world.contacts.items()}
    address = known.get(name.casefold()) or known.get(name.split()[0].casefold())
    if not address:
        address = job.understand(f"What is the mail address of {name}?", spoken_address)

    job.changing()
    title = f"Call with {name}"
    view = open_view(job, template(title, start, start + length, job.world.zone, guest=address))
    try:
        view = job.world.browser.click(MEET, starts=True)
        linked = "meet.google.com" in view.text or any("meet.google.com" in p for _, p in view.pieces)
        job.check("the invitation has a call link", linked)
    except BrowserError:
        job.note("Google Calendar offered no Meet link here, so please add the call link yourself.")
    page = " ".join([view.title, view.text, *(name for _, name in view.pieces)])
    job.check(f"the invitation is for {address}", address.casefold() in page.casefold())
    job.note("It is not saved and not sent. I checked your calendar only, not theirs.")
    return job.done(f"The invitation to {name} for {shown[slots.index(start)]} is open in the browser for you to send.")


def _picked(answer: str, slots: Sequence[dt.datetime], shown: Sequence[str]) -> int | None:
    """Return the slot an answer means; "Tuesday" is enough when only one slot is on that day."""
    days = [i for i, s in enumerate(slots) if WEEKDAYS[s.weekday()] in answer.casefold()]
    return days[0] if len(days) == 1 else picked(answer, shown)
