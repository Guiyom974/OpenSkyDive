"""Timers and reminders that need no model and no other program (CR34).

"Set a timer for ten minutes", "pasta timer, 8 minutes", "remind me at 5 pm to call Anna", "what are my reminders",
"five more minutes", and their French twins are understood by code. Items are kept in ``data/reminders.json``. A
reminder only ever shows and says its own words: it never starts anything, so a text on the list can never become an
action.

Entry points: :class:`Reminders` (``handle`` for a spoken or typed command, ``due`` for what has come due,
``missed`` for what fell due while the app was closed) and :func:`parse_duration`.

Timers and relative reminders ("in half an hour") end at an instant, so a change of the clock does not stretch them.
Reminders at a time of day ("at 9") use the local clock, so they move with it.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

from openskydive import language
from openskydive.paths import DATA_DIR
from openskydive.policy import holds_secret
from openskydive.state import clean

log = logging.getLogger(__name__)

REMINDERS_PATH = DATA_DIR / "reminders.json"
MAX_ITEMS = 50
MAX_TEXT = 200
MAX_AHEAD = dt.timedelta(days=366)
SNOOZE_S = 300.0
# How long after an alert "done" and "five more minutes" still mean that alert.
ALERT_WINDOW_S = 600.0

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16,
    "seventeen": 17, "eighteen": 18, "nineteen": 19,
}  # fmt: skip
_TENS = {"twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90}
_SECONDS_PER = {"h": 3600, "m": 60, "s": 1}
_UNIT_WORDS = {
    **dict.fromkeys(("hour", "hours", "hr", "hrs", "h", "heure", "heures"), "h"),
    **dict.fromkeys(("minute", "minutes", "min", "mins", "m"), "m"),
    **dict.fromkeys(("second", "seconds", "sec", "secs", "s", "seconde", "secondes"), "s"),
}
_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
_FRENCH = re.compile(
    r"\b(?:minuteur|rappelle|rappeler|dans|demain|aujourd|heures?|secondes?|annule|supprime|efface|encore|combien"
    r"|quels?|mes|rappels?)\b"
)
_SPECIAL = (
    (r"\b(?:a )?quarter of an hour\b|\bun quart d heure\b", 900),
    (r"\bhalf an hour\b|\bhalf hour\b|\bune demi heure\b|\bdemi heure\b|\bune demie heure\b", 1800),
)
_NAME_NOISE = frozenset("a an the my me of for un une le la les mon ma de du d pour called named".split())
_LINKS = r"(?:to|de|d|that|que|about|pour)"
_DONE_WORDS = frozenset(
    {"done", "dismiss", "ok", "okay", "thanks", "thank you", "merci", "fait", "c est fait", "ok merci", "stop"}
)


class RemindersError(ValueError):
    """The text cannot become a timer or reminder; the message is the answer to the person."""


@dataclass(frozen=True)
class Item:
    """One timer or reminder. A timer or relative reminder has ``ends`` (an instant), another reminder has ``at``."""

    id: str
    kind: str  # "timer" or "reminder"
    text: str  # a timer's name, or a reminder's words
    ends: float | None = None  # seconds since 1970 (UTC)
    at: str = ""  # local date and time, "2026-12-21T17:00:00"
    told: bool = False  # the person was already told that it is due
    made: float = 0.0

    def left(self, now: dt.datetime) -> float:
        """Return the seconds until it is due; zero or negative once it is."""
        if self.ends is not None:
            return self.ends - now.timestamp()
        return (dt.datetime.fromisoformat(self.at) - now.replace(tzinfo=None)).total_seconds()


def _fold(text: str) -> str:
    """Lower case, no accents, apostrophes and sentence marks as spaces (but decimals kept), single spaces."""
    low = language.fold(text.casefold().replace("\u2019", "'").replace("'", " ").replace("-", " "))
    return " ".join(re.sub(r"(?<!\d)\.|\.(?!\d)|[!?;]+", " ", low).split())


def _french_numbers() -> dict[str, int]:
    return next((pack.numbers for pack in language.packs() if pack.code == "fr"), {})


def _read_number(tokens: list[str], index: int) -> tuple[float | None, int]:
    """Read a number starting at ``tokens[index]``; return it and the index after it."""
    if index >= len(tokens):
        return None, index
    token = tokens[index]
    if re.fullmatch(r"\d+(?:[.,]\d+)?", token):
        return float(token.replace(",", ".")), index + 1
    if token in _TENS:
        following = _UNITS.get(tokens[index + 1]) if index + 1 < len(tokens) else None
        if following is not None and 1 <= following <= 9:
            return float(_TENS[token] + following), index + 2
        return float(_TENS[token]), index + 1
    if token in _UNITS:
        return float(_UNITS[token]), index + 1
    if token in {"a", "an", "un", "une"}:
        return 1.0, index + 1
    numbers = _french_numbers()
    for length in (4, 3, 2, 1):
        if index + length > len(tokens):
            continue
        value = language.read_number(" ".join(tokens[index : index + length]), numbers)
        if value is not None:
            return float(value), index + length
    return None, index


def parse_duration(text: str) -> float | None:
    """Return the seconds that ``text`` says ("ten minutes", "an hour and a half", "1 h 30"), or ``None``."""
    folded = _fold(text)
    folded = re.sub(r"(\d)h(\d)", r"\1 h \2", folded)
    folded = re.sub(r"(\d)(h|min|m|s)\b", r"\1 \2", folded)
    for pattern, seconds in _SPECIAL:
        folded = re.sub(pattern, f" {seconds} s ", folded)
    # "an hour and a half", "2 heures et demie": the half of the unit that was named.
    folded = re.sub(r"(\S+) (?:hours?|heures?) (?:and a half|et demie?)\b", r"\1 h 30 m", folded)
    folded = re.sub(r"(\S+) (?:minutes?|mins?) (?:and a half|et demie?)\b", r"\1 m 30 s", folded)
    tokens = folded.split()
    total, index, last_unit, found = 0.0, 0, "", False
    while index < len(tokens):
        number, after = _read_number(tokens, index)
        unit = _UNIT_WORDS.get(tokens[after]) if number is not None and after < len(tokens) else None
        if number is not None and unit is not None:
            total += number * _SECONDS_PER[unit]
            index, last_unit, found = after + 1, unit, True
        elif number is not None and last_unit == "h" and found:
            # "1 h 30": a bare number after hours counts minutes.
            total += number * 60
            index, last_unit = after, "m"
        else:
            index += 1
    return total if found and total > 0 else None


def _with_ampm(hour: int, minute: int, ampm: str | None) -> tuple[int, int, bool] | None:
    """Return ``(hour, minute, settled)``; ``settled`` means the hour needs no guess between morning and evening."""
    if hour > 24 or (ampm and not 1 <= hour <= 12):
        return None
    if ampm == "pm":
        return (hour % 12) + 12, minute, True
    if ampm == "am":
        return hour % 12, minute, True
    return hour % 24, minute, hour == 0 or hour > 12


def _clock(text: str) -> tuple[int, int, bool] | None:
    """Read a time of day from ``text``: hour, minute and whether the hour is settled; ``None`` if there is none."""
    folded = _fold(text)
    if re.search(r"\b(?:noon|midi)\b", folded):
        return 12, 0, True
    if re.search(r"\b(?:midnight|minuit)\b", folded):
        return 0, 0, True
    found = re.search(r"\b(\d{1,2})(?:: ?| h ?| ?h ?)(\d{2})\b(?: ?(am|pm)\b)?", folded)
    if found and int(found[1]) <= 23 and int(found[2]) <= 59:
        return _with_ampm(int(found[1]), int(found[2]), found[3])
    found = re.search(r"\b(\d{1,2}) ?(am|pm)\b", folded)
    if found:
        return _with_ampm(int(found[1]), 0, found[2])
    tokens = folded.split()
    for index, token in enumerate(tokens):
        if token not in {"at", "a"}:
            continue
        rest = tokens[index + 1 :]
        half, quarter = rest[:2] == ["half", "past"], rest[:2] in (["quarter", "past"], ["quarter", "to"])
        offset = 2 if half or quarter else 0
        number, after = _read_number(rest, offset)
        if number is None or not number.is_integer() or not 0 <= number <= 24:
            continue
        hour, minute, tail = int(number), 0, rest[after:]
        if half:
            minute = 30
        elif quarter:
            minute = 15 if rest[1] == "past" else -15
        elif tail[:1] in (["heure"], ["heures"], ["h"]):
            tail = tail[1:]
            if tail[:2] in (["et", "demie"], ["et", "demi"]):
                minute = 30
            elif tail[:2] == ["et", "quart"]:
                minute = 15
            elif tail[:3] == ["moins", "le", "quart"]:
                minute = -15
        elif token == "a" and not rest[offset].isdigit():  # noqa: S105 - "token" is a word of the sentence
            # French "a" is also the verb; a number word counts only with "heures".
            continue
        if minute < 0:
            hour, minute = hour - 1, 60 + minute
        return _with_ampm(hour, minute, next((t for t in tail[:2] if t in {"am", "pm"}), None))
    return None


def _day_of(text: str, now: dt.datetime) -> tuple[dt.date | None, str]:
    """Return the day named in ``text`` ("tomorrow", "on Monday", "demain", "lundi") and how to say it."""
    folded = _fold(text)
    if re.search(r"\b(?:tomorrow|demain)\b", folded):
        return now.date() + dt.timedelta(days=1), "tomorrow"
    if re.search(r"\b(?:today|tonight|aujourd hui|ce soir)\b", folded):
        return now.date(), "today"
    for index, (english, french) in enumerate(zip(_DAYS, _JOURS, strict=True)):
        if re.search(rf"\b(?:{english}|{french})\b", folded):
            ahead = (index - now.weekday()) % 7 or 7
            return now.date() + dt.timedelta(days=ahead), english.title()
    return None, ""


def _format_clock(moment: dt.datetime, french: bool) -> str:
    if french:
        return f"{moment.hour} h {moment.minute:02d}" if moment.minute else f"{moment.hour} h"
    hour, suffix = moment.hour % 12 or 12, "pm" if moment.hour >= 12 else "am"
    return f"{hour}:{moment.minute:02d} {suffix}" if moment.minute else f"{hour} {suffix}"


def _spoken_duration(seconds: float, french: bool) -> str:
    """Say a length of time as people do: "10 minutes", "1 hour 30 minutes", "45 seconds"."""
    hours, rest = divmod(max(0, round(seconds)), 3600)
    minutes, secs = divmod(rest, 60)
    names = (
        (("heure", "heures"), ("minute", "minutes"), ("seconde", "secondes"))
        if french
        else (("hour", "hours"), ("minute", "minutes"), ("second", "seconds"))
    )
    values = (hours, minutes, 0 if hours else secs)
    parts = [f"{value} {name[value != 1]}" for value, name in zip(values, names, strict=True) if value]
    return " ".join(parts) or f"0 {names[2][1]}"


def _relative(rest: str) -> tuple[re.Match[str], float] | None:
    """Find "in ten minutes" or "dans dix minutes" in ``rest`` and return the match and its seconds."""
    for found in re.finditer(rf"\b(?:in|dans)\s+(.+?)(?=\s+{_LINKS}\b|$)", rest):
        if (seconds := parse_duration(found[1])) is not None:
            return found, seconds
    return None


class Reminders:
    """The list of timers and reminders, and the commands that change it."""

    def __init__(self, path: Path = REMINDERS_PATH) -> None:
        """Keep the items in ``path``."""
        self._path = path
        self.damaged = False
        self._cache_stat: tuple[int, int] | None = None
        self._cache_items: list[Item] = []

    # --- the file ---

    def load(self) -> list[Item]:
        """Return the items. A damaged file is set aside and reported once through :attr:`damaged`."""
        try:
            st = self._path.stat()
        except OSError:
            self._cache_stat = None
            self._cache_items = []
            return []
        stat_key = (st.st_mtime_ns, st.st_size)
        if self._cache_stat == stat_key:
            return list(self._cache_items)
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
            items = [Item(**entry) for entry in data["items"]]
            self._cache_stat = stat_key
            self._cache_items = list(items)
            return items
        except (OSError, ValueError, KeyError, TypeError) as exc:
            aside = self._path.with_suffix(f".damaged-{int(dt.datetime.now().timestamp())}")
            try:
                self._path.replace(aside)
            except OSError:
                log.warning("the reminders file cannot be set aside: %s", type(exc).__name__)
            self._cache_stat = None
            self._cache_items = []
            self.damaged = True
            return []

    def _save(self, items: list[Item]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        body = {"version": 1, "items": [asdict(item) for item in items]}
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        temporary.replace(self._path)
        try:
            st = self._path.stat()
            self._cache_stat = (st.st_mtime_ns, st.st_size)
            self._cache_items = list(items)
        except OSError:
            self._cache_stat = None
            self._cache_items = []

    def _add(self, item: Item) -> None:
        items = self.load()
        if len(items) >= MAX_ITEMS:
            raise RemindersError("The list is full (50 items). Cancel one first.")
        self._save([*items, item])

    def clear(self) -> int:
        """Delete everything and return how many items were removed (used by "wipe my data")."""
        count = len(self.load())
        self._path.unlink(missing_ok=True)
        self._cache_stat = None
        self._cache_items = []
        return count

    # --- what is due ---

    def has_due(self, now: dt.datetime) -> bool:
        """Return whether any untold item is due at ``now`` using the stat-validated cache (CR54)."""
        return any(not i.told and i.left(now) <= 0 for i in self.load())

    def due(self, now: dt.datetime) -> list[Item]:
        """Return the items that are due and were not told yet, and mark them told."""
        items = self.load()
        late = [i for i in items if not i.told and i.left(now) <= 0]
        if late:
            ids = {i.id for i in late}
            self._save([Item(**{**asdict(i), "told": True}) if i.id in ids else i for i in items])
        return late

    def forget(self, item_id: str) -> None:
        """Remove one item once it was shown."""
        self._save([i for i in self.load() if i.id != item_id])

    def missed(self, now: dt.datetime) -> list[Item]:
        """Return and remove the items that fell due while the app was closed (called once at start)."""
        items = self.load()
        late = [i for i in items if i.left(now) <= 0]
        if late:
            ids = {i.id for i in late}
            self._save([i for i in items if i.id not in ids])
        return late

    # --- commands ---

    def handle(self, text: str, now: dt.datetime, *, alerting: Item | None = None) -> str | None:
        """Carry out a command about timers or reminders and return the answer; ``None`` if ``text`` is none.

        ``alerting`` is the item that was shown a moment ago, which "done" and "five more minutes" refer to.
        """
        folded = _fold(text)
        if not folded:
            return None
        french = bool(_FRENCH.search(folded))
        try:
            if (answer := self._answer_alert(folded, now, french, alerting)) is not None:
                return answer
            for handler in (self._set_timer, self._remind, self._cancel, self._list):
                if (answer := handler(folded, text, now, french)) is not None:
                    return answer
        except RemindersError as exc:
            return str(exc)
        return None

    def _answer_alert(self, folded: str, now: dt.datetime, french: bool, alerting: Item | None) -> str | None:
        """Understand "done" and "five more minutes" said right after an alert."""
        if alerting is None:
            return None
        if folded in _DONE_WORDS:
            self.forget(alerting.id)
            return "D'accord." if french else "Okay."
        if re.fullmatch(
            r"(?:snooze|remind me again|rappelle moi encore|[a-z0-9 ]+ more minutes?|encore [a-z0-9 ]+ minutes?)",
            folded,
        ):
            seconds = parse_duration(re.sub(r"\b(?:more|encore)\b", " ", folded)) or SNOOZE_S
            if seconds > 3600:
                return None
            self.forget(alerting.id)
            moved = Item(uuid.uuid4().hex[:8], alerting.kind, alerting.text, ends=now.timestamp() + seconds)
            self._add(moved)
            spoken = _spoken_duration(seconds, french)
            return f"D'accord, encore {spoken}." if french else f"Okay, {spoken} more."
        return None

    def _set_timer(self, folded: str, _text: str, now: dt.datetime, french: bool) -> str | None:
        found = re.search(r"\b(?:timer|minuteur)\b", folded)
        if not found or re.match(
            r"(?:cancel|delete|remove|stop|annule|supprime|efface|how|what|quel|combien|list)", folded
        ):
            return None
        before = re.sub(
            r"^(?:please |s il te plait )?(?:set|start|make|put|create|mets|met|lance|fais|programme)?(?: up)? ?",
            "",
            folded[: found.start()],
        )
        after_text = folded[found.end() :]
        called = re.search(r"\b(?:called|named|appele|nomme)\s+(.+)$", after_text)
        if called:
            after_text = after_text[: called.start()]
        after = after_text.split()
        total = parse_duration(after_text) or parse_duration(before)
        if total is None:
            # "open the timer app" is not a request for a timer; "set a timer" is one without a length.
            if re.match(r"(?:please |s il te plait )?(?:set|start|make|create|mets|met|lance|programme)\b", folded):
                raise RemindersError("Pour combien de temps ?" if french else "For how long?")
            return None
        if total > MAX_AHEAD.total_seconds():
            raise RemindersError("C'est trop long pour un minuteur." if french else "That is too long for a timer.")
        # The name is what stands before the length of time: "pasta timer 8 minutes", "timer pates 8 minutes".
        start = max(
            (k for k in range(len(after) + 1) if parse_duration(" ".join(after[k:])) == total), default=len(after)
        )
        named = called[1].split() if called else []
        words = [w for w in [*before.split(), *after[:start], *named] if w not in _NAME_NOISE]
        name = clean(" ".join(words), 40) if parse_duration(before) is None else ""
        self._add(Item(uuid.uuid4().hex[:8], "timer", name, ends=now.timestamp() + total, made=now.timestamp()))
        spoken = _spoken_duration(total, french)
        if french:
            return f"Minuteur{' ' + name if name else ''} : {spoken}."
        return f"{name.title() + ' timer' if name else 'Timer'} set for {spoken}."

    def _remind(self, folded: str, text: str, now: dt.datetime, french: bool) -> str | None:
        found = re.match(r"(?:please |s il te plait )?(?:remind me|rappelle moi|rappeler moi)\b ?(.*)", folded)
        if not found:
            return None
        rest = found[1]
        if re.search(r"\b(?:every|each|tous les|chaque)\b", rest):
            raise RemindersError(
                "Je ne sais pas encore répéter un rappel." if french else "I cannot repeat a reminder yet."
            )
        due, spoken_when = self._when(rest, now, french)
        words = self._what(rest)
        if not words:
            raise RemindersError("De quoi dois-je te rappeler ?" if french else "What should I remind you of?")
        if holds_secret(words):
            raise RemindersError(
                "Je ne garde pas de mots de passe ni de secrets." if french else "I do not keep passwords or secrets."
            )
        shown = clean(self._with_capitals(text, words), MAX_TEXT)
        made = now.timestamp()
        if isinstance(due, float):
            self._add(Item(uuid.uuid4().hex[:8], "reminder", shown, ends=due, made=made))
        else:
            self._add(Item(uuid.uuid4().hex[:8], "reminder", shown, at=due.isoformat(timespec="seconds"), made=made))
        if french:
            return f"Je te le rappellerai {spoken_when} : {shown}."
        return f"I will remind you {spoken_when}: {shown}."

    @staticmethod
    def _with_capitals(text: str, folded_words: str) -> str:
        """Return the reminder's words as they were said, with capitals and accents, if they can be found again."""
        pattern = r"\W+".join(re.escape(w) for w in folded_words.split())
        found = re.search(pattern, language.fold(text.replace("\u2019", "'")), flags=re.IGNORECASE)
        return text.replace("\u2019", "'")[found.start() : found.end()] if found else folded_words

    def _when(self, rest: str, now: dt.datetime, french: bool) -> tuple[float | dt.datetime, str]:
        """Work out when ``rest`` says: an instant for "in ...", else a local date and time."""
        if relative := _relative(rest):
            seconds = relative[1]
            if seconds > MAX_AHEAD.total_seconds():
                raise RemindersError("C'est trop loin." if french else "That is too far ahead.")
            spoken = _spoken_duration(seconds, french)
            return now.timestamp() + seconds, f"dans {spoken}" if french else f"in {spoken}"
        clock = _clock(rest)
        day, day_name = _day_of(rest, now)
        if clock is None and day is None:
            raise RemindersError("Quand ?" if french else "When?")
        hour, minute, settled = clock if clock else (9, 0, True)
        naive_now = now.replace(tzinfo=None)
        today = day or now.date()
        # Without am or pm the next time that fits is taken; a day that is not today needs a guess: 7 to 12 is morning.
        guess = hour if settled or hour >= 7 else hour + 12
        candidates = [hour] if settled or day is not None else ([hour, hour + 12] if hour < 12 else [hour])
        if day is not None and not settled:
            candidates = [guess]
        chosen = next(
            (m for h in candidates if (m := dt.datetime.combine(today, dt.time(h % 24, minute))) > naive_now), None
        )
        said_day = day_name
        if chosen is None and day is None:
            chosen = dt.datetime.combine(today + dt.timedelta(days=1), dt.time(guess % 24, minute))
            said_day = "tomorrow"
        elif chosen is None:
            raise RemindersError("Cette heure est déjà passée." if french else "That time has already passed.")
        if chosen - naive_now > MAX_AHEAD:
            raise RemindersError("C'est trop loin." if french else "That is too far ahead.")
        spoken_clock = _format_clock(chosen, french)
        if french:
            words = {"tomorrow": "demain", "today": "aujourd'hui"}.get(said_day, said_day.lower())
            return chosen, f"{words + ' ' if words else ''}à {spoken_clock}"
        return chosen, f"{said_day + ' ' if said_day else ''}at {spoken_clock}"

    @staticmethod
    def _what(rest: str) -> str:
        """Return what to be reminded of: the words that are left once the time and the "to" are taken out."""
        text = rest
        if relative := _relative(rest):
            text = rest[: relative[0].start()] + " " + rest[relative[0].end() :]
        text = re.sub(
            r"\b(?:tomorrow|today|tonight|demain|aujourd hui|ce soir|on (?:"
            + "|".join(_DAYS)
            + ")|"
            + "|".join(_JOURS)
            + r")\b",
            " ",
            text,
        )
        text = re.sub(
            r"\b(?:at|a)\s+(?:half past |quarter (?:past|to) )?(?:\d{1,2}(?:: ?\d{2}| ?h ?\d{0,2}| ?(?:am|pm))?"
            r"|noon|midi|midnight|minuit|[a-z]+(?: [a-z]+)? heures?(?: et demie?| et quart| moins le quart)?"
            r"|(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)(?: ?(?:am|pm))?)\b",
            " ",
            text,
            count=1,
        )
        text = " ".join(text.split())
        return re.sub(rf"^{_LINKS}\s+", "", text).strip()

    def _cancel(self, folded: str, _text: str, _now: dt.datetime, french: bool) -> str | None:
        found = re.match(r"(?:cancel|delete|remove|stop|annule|supprime|efface)\b\s*(.*)", folded)
        if not found or not re.search(r"\b(?:timers?|reminders?|minuteurs?|rappels?)\b", found[1]):
            return None
        kind = "timer" if re.search(r"\b(?:timers?|minuteurs?)\b", found[1]) else "reminder"
        nouns = {"timer", "timers", "reminder", "reminders", "minuteur", "minuteurs", "rappel", "rappels"}
        filler = {"the", "my", "a", "an", "le", "la", "les", "mon", "ma", "mes", "about", "on", "sur", "de", "du", "au"}
        everything = bool(re.search(r"\b(?:all|every|tous|toutes)\b", found[1]))
        wanted = {w for w in found[1].split() if w not in nouns | filler | {"all", "every", "tous", "toutes"}}
        items = [i for i in self.load() if i.kind == kind]
        chosen = (
            items
            if everything and not wanted
            else [i for i in items if wanted and wanted <= set(_fold(i.text).split())]
        )
        if not chosen and not wanted and len(items) == 1:
            chosen = items
        if not chosen:
            return "Je n'ai rien trouvé à annuler." if french else "I found nothing to cancel."
        ids = {i.id for i in chosen}
        self._save([i for i in self.load() if i.id not in ids])
        if len(chosen) > 1:
            return f"{len(chosen)} éléments annulés." if french else f"Cancelled {len(chosen)} items."
        label = chosen[0].text
        if french:
            return f"Annulé : {label or 'minuteur'}."
        if kind == "reminder":
            return f"Cancelled the reminder: {label}." if label else "Cancelled the reminder."
        return f"Cancelled the {label + ' ' if label else ''}timer."

    def _list(self, folded: str, _text: str, now: dt.datetime, french: bool) -> str | None:
        asks = re.search(
            r"\b(?:what|which|list|show|how long|how much time|combien|quels?|liste)\b.*\b(?:timers?|reminders?|left|"
            r"minuteurs?|rappels?|reste)\b|\b(?:timers?|reminders?) do i have\b|\bmy (?:timers?|reminders?)\b",
            folded,
        )
        if not asks:
            return None
        want_timers = bool(re.search(r"\b(?:timers?|minuteurs?|left|reste)\b", folded))
        want_reminders = bool(re.search(r"\b(?:reminders?|rappels?)\b", folded))
        items = [
            i
            for i in sorted(self.load(), key=lambda i: i.left(now))
            if (i.kind == "timer" and (want_timers or not want_reminders))
            or (i.kind == "reminder" and (want_reminders or not want_timers))
        ]
        said = set(folded.split())
        if named := [i for i in items if i.text and set(_fold(i.text).split()) <= said]:
            items = named
        if not items:
            if french:
                return f"Aucun {'rappel' if want_reminders else 'minuteur'} en cours."
            return f"There is no {'reminder' if want_reminders else 'timer'} running."
        lines = [
            f"{item.text or ('minuteur' if french else 'timer')} ({_spoken_duration(max(item.left(now), 0), french)})"
            for item in items[:5]
        ]
        more = f" (+{len(items) - 5})" if len(items) > 5 else ""
        return ("Voici : " if french else "You have: ") + "; ".join(lines) + more + "."
