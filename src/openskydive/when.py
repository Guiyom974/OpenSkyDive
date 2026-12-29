"""Reads the time out of an English or French sentence: how long, at what time, on which day, how often.

:func:`take_moment` takes "tomorrow at half past six", "tonight", "every weekday at 7" or "in ten minutes" out of what
was said and returns the :class:`Moment` together with the words that are left. :func:`parse_duration` and
:func:`read_clock` read one length of time or one time of day. :func:`format_clock`, :func:`spoken_duration` and
:func:`spoken_day` say times back the way people do.

A time that is not certain is never made up without saying so: every answer that uses a :class:`Moment` reads
``spoken`` back, and :class:`NotClear` carries the question if there is no time at all. A length of time ends at an
instant; a time of day is kept as local time, so that it moves with the clock.
"""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Sequence
from dataclasses import dataclass

from openskydive import language

MAX_AHEAD = dt.timedelta(days=366)
# The shortest time between two alerts of one reminder: anything below would only be a nuisance.
SHORTEST_EVERY_S = 300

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
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
_MONTHS = (
    "january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
    "december",
)  # fmt: skip
_MOIS = (
    "janvier", "fevrier", "mars", "avril", "mai", "juin", "juillet", "aout", "septembre", "octobre", "novembre",
    "decembre",
)  # fmt: skip
_MOIS_WRITTEN = (
    "janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre",
    "décembre",
)  # fmt: skip
_ORDINALS = {
    word: value
    for value, word in enumerate(
        "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth thirteenth fourteenth "
        "fifteenth sixteenth seventeenth eighteenth nineteenth twentieth".split(),
        1,
    )
} | {"thirtieth": 30, "premier": 1}
_SPECIAL = (
    (r"\b(?:three|3|trois) (?:quarters of an hour|quarts d heure)\b", 2700),
    (r"\b(?:a )?quarter of an hour\b|\bun quart d heure\b", 900),
    (r"\bhalf an hour\b|\bhalf hour\b|\bune demi heure\b|\bdemi heure\b|\bune demie heure\b", 1800),
    (r"\bhalf a minute\b|\bhalf minute\b|\b(?:une )?demie? minute\b", 30),
)
_HOURS = r"(\S+) (?:hours?|heures?|h)"
# "An hour and a half", "2 heures et quart": the part of the unit that was named.
_AND_A_PART = (
    (rf"{_HOURS} (?:and a half|et demie?)\b", r"\1 h 30 m"),
    (rf"{_HOURS} (?:and three quarters|and 3 quarters|(?:et )?(?:trois|3) quarts)\b", r"\1 h 45 m"),
    (r"(\S+) and (?:three|3) quarters? hours?\b", r"\1 h 45 m"),
    (rf"{_HOURS} (?:and a quarter|et (?:un )?quart)\b", r"\1 h 15 m"),
    (r"(\S+) (?:minutes?|mins?) (?:and a half|et demie?)\b", r"\1 m 30 s"),
    (r"(\S+) and a half hours?\b", r"\1 h 30 m"),
    (r"(\S+) and a quarter hours?\b", r"\1 h 15 m"),
    (r"(\S+) and a half (?:minutes?|mins?)\b", r"\1 m 30 s"),
)
_ONE = frozenset({"a", "an", "un", "une"})
_NOON, _MIDNIGHT = frozenset({"noon", "midday", "midi"}), frozenset({"midnight", "minuit"})


class NotClear(ValueError):
    """The words cannot become a time; the message is the answer or the question to the person."""


def fold(text: str) -> str:
    """Return ``text`` in small letters without accents, apostrophes and sentence marks; decimals and "a.m." stay."""
    low = language.fold(text.casefold().replace("\u2019", "'").replace("'", " ").replace("-", " "))
    low = " ".join(re.sub(r"(?<!\d)\.|\.(?!\d)|[!?;]+", " ", low).split())
    return re.sub(r"\b([ap]) m\b", r"\1m", low)


def _french_numbers() -> dict[str, int]:
    return next((pack.numbers for pack in language.packs() if pack.code == "fr"), {})


def _read_number(tokens: Sequence[str], index: int) -> tuple[float | None, int]:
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


# --- lengths of time ---------------------------------------------------------------------------------------------


def parse_duration(text: str) -> float | None:
    """Return the seconds that ``text`` says ("ten minutes", "an hour and a half", "1 h 30", "5 minutes 30").

    ``None`` means that it says none, or that a number right behind the minutes cannot be seconds.
    """
    folded = fold(text)
    folded = re.sub(r"(\d)h(\d)", r"\1 h \2", folded)
    folded = re.sub(r"(\d)(h|min|m|s)\b", r"\1 \2", folded)
    for pattern, seconds in _SPECIAL:
        folded = re.sub(pattern, f" {seconds} s ", folded)
    for pattern, meaning in _AND_A_PART:
        folded = re.sub(pattern, meaning, folded)
    tokens = folded.split()
    total, index, last_unit, found, behind = 0.0, 0, "", False, -1
    while index < len(tokens):
        number, after = _read_number(tokens, index)
        unit = _UNIT_WORDS.get(tokens[after]) if number is not None and after < len(tokens) else None
        if number is not None and unit is not None:
            total += number * _SECONDS_PER[unit]
            index, last_unit, found = after + 1, unit, True
            behind = index if unit == "m" else -1
        elif number is not None and index == behind and tokens[index] not in _ONE:
            # "5 minutes 30": the last number counts seconds. "5 minutes 90" is no length anybody means.
            if after < len(tokens) or not number.is_integer() or not 0 < number < 60:
                return None
            total += number
            index = after
        elif number is not None and last_unit == "h" and found and tokens[index] not in _ONE:
            # "1 h 30": a bare number after hours counts minutes; an article is no number there.
            total += number * 60
            index, last_unit = after, "m"
        else:
            index += 1
    return total if found and total > 0 else None


_JOINTS = frozenset("a an and of d et half quarter quarters demi demie quart quarts".split())
_WITH_UNIT = re.compile(r"\d+(?:[.,]\d+)?(?:h\d{0,2}|min|mins|m|s|sec|hrs?)")


def _is_time_word(token: str) -> bool:
    if token in _JOINTS or token in _UNIT_WORDS or token in _UNITS or token in _TENS or _WITH_UNIT.fullmatch(token):
        return True
    return bool(re.fullmatch(r"\d+(?:[.,]\d+)?", token)) or token in _number_words()


def _number_words() -> frozenset[str]:
    return frozenset(word for words in _french_numbers() for word in words.replace("-", " ").split())


# "A 5 minutes 30 timer": what may follow a length without taking its last number.
_AFTER_A_LENGTH = frozenset("timer timers minuteur minuteurs alarm countdown please from and et s".split())


def _end_of_length(tokens: Sequence[str], start: int, end: int) -> int:
    """Return where the length in ``tokens[start:end]`` ends: "20 minutes 2 eggs" is not 20 minutes and 2 seconds."""
    if end == len(tokens) or tokens[end] in _AFTER_A_LENGTH:
        return end
    minutes = next((i for i in range(end - 1, start, -1) if _UNIT_WORDS.get(tokens[i]) == "m"), None)
    if minutes is None or minutes + 1 == end:
        return end
    number, after = _read_number(tokens[: end + 1], minutes + 1)
    return minutes + 1 if number is not None and after == end else end


def split_duration(text: str) -> tuple[str, float, str] | None:
    """Return the words before the first length of time in folded ``text``, its seconds and the words after it."""
    tokens = text.split()
    for start in range(len(tokens)):
        # "and 5 minutes" and "of 5 minutes" begin one word later.
        if not _is_time_word(tokens[start]) or tokens[start] in {"and", "et", "of", "d"}:
            continue
        end = start
        while end < len(tokens) and _is_time_word(tokens[end]):
            end += 1
        while end > start and tokens[end - 1] in {"and", "et", "of", "d", "a", "an"}:
            end -= 1
        end = _end_of_length(tokens, start, end)
        span = tokens[start:end]
        if any(t in _UNIT_WORDS or _WITH_UNIT.fullmatch(t) for t in span) and (total := parse_duration(" ".join(span))):
            return " ".join(tokens[:start]), total, " ".join(tokens[end:])
    return None


def spoken_duration(seconds: float, french: bool) -> str:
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


# --- times of day ------------------------------------------------------------------------------------------------


def _with_ampm(hour: int, minute: int, ampm: str | None) -> tuple[int, int, bool] | None:
    """Return ``(hour, minute, settled)``; ``settled`` means the hour needs no guess between morning and evening."""
    if hour > 24 or (ampm and not 1 <= hour <= 12):
        return None
    if ampm == "pm":
        return (hour % 12) + 12, minute, True
    if ampm == "am":
        return hour % 12, minute, True
    return hour % 24, minute, hour == 0 or hour > 12


def read_clock(text: str) -> tuple[int, int, bool] | None:
    """Read a time of day from ``text``: hour, minute and whether the hour is settled; ``None`` if there is none."""
    folded = fold(text)
    if not (_NOON | _MIDNIGHT).isdisjoint(folded.split()):
        named = _find_clock(folded.split(), False, alarm=False)
        return (named.hour, named.minute, named.settled) if named else None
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


@dataclass(frozen=True)
class _Clock:
    """A time of day found in a sentence, and which of its words said it."""

    hour: int
    minute: int
    settled: bool
    start: int
    end: int


def _named_hour(tokens: Sequence[str], at: int) -> tuple[int | None, int]:
    """Read the hour after "half past" or "ten to" and return it with the index after it: 1 to 12, noon or midnight."""
    word = tokens[at] if at < len(tokens) else ""
    if word in _NOON or word in _MIDNIGHT:
        return 12 if word in _NOON else 0, at + 1
    number, after = _read_number(tokens, at)
    if number is None or not number.is_integer() or not 1 <= number <= 12 or word in _ONE:
        return None, at
    return int(number), after


def _hour_and_minutes(tokens: Sequence[str], at: int) -> tuple[int, int, bool, int] | None:
    """Read a time of day that begins at ``tokens[at]``.

    Returns:
        The hour, the minutes (negative for "quarter to"), whether the words can only be a time of day ("6:30",
        "7 o'clock", "sept heures"), and the index after them.
    """
    word = tokens[at]
    if word in _NOON or word in _MIDNIGHT:
        hour, tail = 12 if word in _NOON else 0, list(tokens[at + 1 : at + 4])
        if tail == ["moins", "le", "quart"]:
            return hour, -15, True, at + 4
        minutes = 30 if tail[:2] in (["et", "demie"], ["et", "demi"]) else 15 if tail[:2] == ["et", "quart"] else 0
        return hour, minutes, True, at + (3 if minutes else 1)
    if word in {"half", "quarter"}:
        past = tokens[at + 1] if at + 1 < len(tokens) else ""
        # "Half six" is half past six in Britain.
        skip = 2 if past in {"past", "to", "after"} else 1
        named, after = _named_hour(tokens, at + skip)
        if named is None or (word == "quarter" and skip == 1):
            return None
        if after < len(tokens) and tokens[after] in _UNIT_WORDS:
            return None
        minutes = 30 if word == "half" else -15 if past == "to" else 15
        return named, minutes, True, after
    if found := re.fullmatch(r"(\d{1,2}):(\d{2})", word):
        return (int(found[1]), int(found[2]), True, at + 1) if int(found[2]) <= 59 else None
    number, after = _read_number(tokens, at)
    if number is None or not number.is_integer() or not 0 <= number <= 59 or word in {"a", "an", "un"}:
        return None
    following = tokens[after] if after < len(tokens) else ""
    if following in {"past", "to", "after"} or (
        following in {"minutes", "minute"} and tokens[after + 1 : after + 2] in (["past"], ["to"], ["after"])
    ):
        side = after if following in {"past", "to", "after"} else after + 1
        named, end = _named_hour(tokens, side + 1)
        # "Open from 9 to midnight" says two times.
        if named is not None and (at == 0 or tokens[at - 1] not in {"from", "between"}):
            return named, int(-number if tokens[side] == "to" else number), True, end
    if number > 24:
        return None
    if following in {"heure", "heures", "h"}:
        tail = list(tokens[after + 1 : after + 4])
        for words, minutes in ((["et", "demie"], 30), (["et", "demi"], 30), (["et", "quart"], 15)):
            if tail[:2] == words:
                return int(number), minutes, True, after + 3
        if tail == ["moins", "le", "quart"]:
            return int(number), -15, True, after + 4
        less = tail[:1] == ["moins"]
        minute, end = _read_number(tokens, after + 1 + less)
        if minute is not None and 1 <= minute <= 59 and tokens[after + 1 + less] not in {"a", "un", "une"}:
            return int(number), int(-minute if less else minute), True, end
        return int(number), 0, True, after + 1
    if tokens[after : after + 2] == ["o", "clock"]:
        return int(number), 0, True, after + 2
    zero = following in {"oh", "o", "zero"}
    minute, end = _read_number(tokens, after + zero)
    if minute is not None and tokens[after + zero] not in {"a", "an", "un", "une"} and minute.is_integer():
        unit = tokens[end] if end < len(tokens) else ""
        if (1 <= minute <= 9 if zero else 10 <= minute <= 59) and unit not in _UNIT_WORDS:
            return int(number), int(minute), False, end
    return int(number), 0, False, after


_AFTER_A_TIME = frozenset(
    "to that about of de d que pour for on in tomorrow today tonight every each and et please this ce demain du at a "
    "called named tous toutes chaque le next".split()
) | set(DAYS) | set(JOURS)  # fmt: skip
_NO_TIME = frozenset(
    "minute minutes min mins second seconds seconde secondes euro euros dollar dollars percent pourcent people "
    "personnes days day weeks week jours jour semaines semaine months mois years ans times fois pages km miles".split()
) | {"%"}


def _find_clock(tokens: Sequence[str], french: bool, *, alarm: bool) -> _Clock | None:
    """Find the time of day in a sentence; the likeliest if several words could be one.

    "At 5" is a time wherever it stands, "5 pm" may belong to "the 5 pm meeting", and "for 5" is mostly an amount.
    """
    best: tuple[int, _Clock] | None = None
    for at in range(len(tokens)):
        read = _hour_and_minutes(tokens, at)
        if read is None:
            continue
        hour, minute, evident, end = read
        ampm = tokens[end] if end < len(tokens) and tokens[end] in {"am", "pm"} else None
        if ampm:
            evident, end = True, end + 1
        if minute < 0:
            hour, minute = (hour - 1) % 24 or (12 if hour == 1 else 0), 60 + minute
        by_name = not (_NOON | _MIDNIGHT).isdisjoint(tokens[at:end])
        settled = (hour, minute, True) if by_name else _with_ampm(hour, minute, ampm)
        following = tokens[end] if end < len(tokens) else ""
        if settled is None or (not evident and following in _NO_TIME):
            continue
        before = tokens[at - 1] if at else ""
        if before in {"at", "around", "vers", "by"} or (before == "a" and french):
            free = not following or following in _AFTER_A_TIME
            if not evident and before == "a" and not tokens[at].isdigit():
                continue  # French "a" is also the verb: "il a six ans"
            rank = 0 if evident or free else 3
            rank += before == "by"
        elif evident:
            rank = 1 if before in {"for", "pour", "before", "avant", ""} else 2
        elif before in {"for", "pour"} and (not following or following in _AFTER_A_TIME):
            rank = 3
        elif alarm:
            rank = 4
        else:
            continue
        start = at
        while start and tokens[start - 1] in {"at", "around", "about", "vers", "by", "for", "pour", "before", "avant"}:
            start -= 1
        if start and start == at and before == "a" and french:
            start -= 1
        clock = _Clock(*settled, start, end)
        if best is None or rank < best[0]:
            best = rank, clock
    return best[1] if best else None


def format_clock(moment: dt.datetime, french: bool) -> str:
    """Say a time of day as people do: "5 pm", "5:45 pm", "17 h 45"."""
    if french:
        return f"{moment.hour} h {moment.minute:02d}" if moment.minute else f"{moment.hour} h"
    hour, suffix = moment.hour % 12 or 12, "pm" if moment.hour >= 12 else "am"
    return f"{hour}:{moment.minute:02d} {suffix}" if moment.minute else f"{hour} {suffix}"


# --- days, parts of the day and repeating ------------------------------------------------------------------------

_DAY_NAMES = "|".join((*DAYS, *JOURS))
_PARTS = {
    "morning": "morning", "matin": "morning", "matinee": "morning",
    "afternoon": "afternoon", "apres midi": "afternoon", "aprem": "afternoon",
    "evening": "evening", "night": "evening", "soir": "evening", "soiree": "evening",
}  # fmt: skip
_PART = "|".join(_PARTS)
# When a part of the day begins if no hour is said, and when it is over.
_PART_HOURS = {"morning": (9, 12), "afternoon": (15, 18), "evening": (20, 24)}
_NOT_OF = r"(?<!\bthe )(?<!\bmy )(?<!\ba )(?<!\bour )(?<!\bher )(?<!\bhis )(?<!\bla )(?<!\bdu )(?<!\bde )(?<!\byour )"
_IN_PART = rf"(?: (?:in the |at |au |dans la )?(?P<part>{_PART}))?"
_DAY = re.compile(
    rf"{_NOT_OF}\b(?:(?:for|pour|by|before|avant) )?(?:(?:on|this|next|le|ce) )?"
    r"(?:(?P<after>(?:the )?day after tomorrow|apres demain)|(?P<tomorrow>tomorrow|demain)|(?P<today>today|aujourd hui)"
    rf"|(?P<name>{_DAY_NAMES}))\b(?! s\b)(?: prochain| next)?{_IN_PART}"
)
_THIS_PART = re.compile(
    rf"\b(?:(?:for|pour) )?(?:(?P<tonight>tonight)|(?:this|ce|cet|cette) (?P<part>{_PART}))\b(?! s\b)"
)
_SOME_PART = re.compile(
    rf"\b(?:in the|at|du|de l|le|l|dans la|dans l|au|on the) (?P<part>{_PART})\b(?! (?:shift|routine|class|show|"
    rf"pills?))"
)
_ORDINAL_DAY = r"(?:(?P<day{n}>\d{{1,2}})(?:st|nd|rd|th|er)?|(?P<word{n}>{words}))"
_ORDINAL_WORDS = "|".join(
    (*_ORDINALS, *(f"{tens} {word}" for tens in ("twenty", "thirty") for word in list(_ORDINALS)[:9]))
)
_MONTH_NAMES = "|".join((*_MONTHS, *_MOIS))
_DATE = re.compile(
    r"\b(?:(?:for|pour|by) )?(?:(?:on|le) )?(?:the )?(?:"
    + _ORDINAL_DAY.format(n=1, words=_ORDINAL_WORDS)
    + rf"(?: of)? (?P<month1>{_MONTH_NAMES})|(?P<month2>{_MONTH_NAMES}) (?:the )?"
    + _ORDINAL_DAY.format(n=2, words=_ORDINAL_WORDS)
    + r")\b(?!:)"
)
_DAY_OF_MONTH = re.compile(rf"\b(?:for |on )the (?:(?P<day>\d{{1,2}})(?:st|nd|rd|th)|(?P<word>{_ORDINAL_WORDS}))\b")
_IN_DAYS = re.compile(r"\b(?:in|dans) (?P<number>.+?) (?P<unit>days?|weeks?|jours?|semaines?)\b")

# Times people name by what they do then; the answer says the hour that was taken.
_NAMED_TIMES = (
    (r"(?:at|around|a l heure du) (?:lunch(?: ?time)?|dejeuner)|a l heure du dejeuner", "noon"),
    (r"(?:after|apres) (?:work|le travail|le boulot)", "18:00"),
    (r"(?:at|around) dinner(?: ?time)?|a l heure du diner", "19:00"),
    (
        r"(?:at|around) bed ?time|before (?:bed|i go to (?:bed|sleep))|avant (?:de (?:me coucher|dormir)|"
        r"d aller au lit)",
        "22:00",
    ),
)
_NEXT_WEEK = re.compile(r"\b(?:for )?(?:sometime )?next week\b|\b(?:pour )?la semaine prochaine\b")
_THIS_WEEKEND = re.compile(
    r"\b(?:for )?(?:(?:this|on the|at the|over the|next) weekend|(?:pour )?(?:ce|le) week ?end)\b"
)

_EVERY = r"(?:every(?: single)?|each|chaque|tous les|toutes les)"
_JOIN = r"(?: ?, ?(?:and |et )?| and | et )(?:on |every |each |tous les |chaque |les |le )?"
_EVERY_WEEKDAY = re.compile(
    r"\b(?:(?:every|each|on)(?: single)? (?:week ?days?|work(?:ing)? ?days?)|weekdays|(?:from )?monday (?:to|through) "
    r"friday|(?:du )?lundi au vendredi|(?:tous les jours|chaque jour) (?:de (?:la )?semaine|ouvres?|ouvrables?|"
    r"en semaine)|en semaine)\b"
)
_EVERY_WEEKEND = re.compile(
    r"\b(?:(?:every|each) weekend|(?:(?:on|at|during) )?(?:the )?weekends|(?:tous les|chaque|les) week ?ends?)\b"
)
_EVERY_PART = re.compile(
    rf"\b(?:{_EVERY} (?:days?|jours?|(?P<part>mornings?|afternoons?|evenings?|nights?|matins?|apres midis?|soirs?))"
    r"|everyday|daily|quotidiennement)\b"
)
_EVERY_NAMED = re.compile(
    rf"\b(?:(?:every|each|chaque|tous les) (?:{_DAY_NAMES})s?|(?:on |les )?(?:{_DAY_NAMES})s)\b"
    rf"(?:{_JOIN}(?:{_DAY_NAMES})s?\b)*(?: (?P<part>{_PART})s?\b)?"
)
_EVERY_SO_OFTEN = re.compile(
    rf"\b(?:hourly|{_EVERY} (?:(?P<number>half an|half|demi|(?:[\w.,]+ ){{0,2}}?[\w.,]+) )?"
    r"(?P<unit>hours?|heures?|minutes?|mins?|seconds?|secondes?))\b"
)
_EVERY_ELSE = re.compile(
    rf"\b(?:{_EVERY} (?:(?:other|second|two|three|deux|trois|\d+) (?:days?|jours?|{_DAY_NAMES})"
    r"|(?:other |second |first |last |two |deux |premiers? |derniers? |\d+ )*"
    rf"(?:months?|years?|weeks?|quarters?|days|mois|ans?|annees?|semaines?|trimestres?|{_DAY_NAMES}))"
    r"|monthly|yearly|annually|weekly|tous les \w+ du mois)\b"
)


# "Every day except Friday": the days that are taken out again.
_EXCEPT = (
    r"(?:(?:but|and|mais|et) )?(?:except(?:ing)?|(?:but )?not|apart from|other than|besides|sauf|excepte|hormis|a part|"
    r"(?:mais )?pas)"
)
_EXCEPT_FILLER = r"(?: (?:for|during|on|at|in|the|pour|pendant|en|le|la|les))*"
_DAYS_LEFT_OUT = re.compile(
    rf"[, ]*\b(?:{_EXCEPT}|but){_EXCEPT_FILLER} (?P<days>week ?ends?|week ?days?|"
    rf"(?:{_DAY_NAMES})s?(?:(?: ?, ?(?:and |or |et |ou )?| and | or | et | ou )(?:on |the |le |les )?"
    rf"(?:{_DAY_NAMES})s?\b)*)\b(?! s\b)"
)
# "Except Monday to Wednesday", "sauf du lundi au mercredi", "except between Friday and Sunday".
_RUN_LEFT_OUT = re.compile(
    rf"[, ]*\b(?:{_EXCEPT}|but){_EXCEPT_FILLER} (?:(?:from |du |de )?(?P<from>{_DAY_NAMES})s? "
    r"(?:to|through|thru|till|until|up to|au|a|jusqu au|jusqu a)|"
    rf"(?:between|entre)(?: le)? (?P<between>{_DAY_NAMES})s? (?:and|et)(?: le)?) (?P<to>{_DAY_NAMES})s?\b(?! s\b)"
)
# What cannot be left out: a sentence with one of these is never kept as if it said nothing.
_LEFT_OUT_ELSE = re.compile(
    rf"\b{_EXCEPT}{_EXCEPT_FILLER} (?:when|if|while|unless|until|every|each|any|public|bank|school|holidays?|"
    r"vacations?|quand|si|lorsque|vacances|jours? feries?|chaque|tous|toutes|\d|"
    rf"{_MONTH_NAMES}|first|last|premier|dernier|"
    r"tomorrow|today|tonight|demain|aujourd hui|(?:day )?after tomorrow|apres demain|"
    rf"(?:next|this|ce|cet|cette) (?:week|month|year|{_PART}|week ?end|semaine|mois|annee|nuit|{_DAY_NAMES})|"
    rf"(?:semaine|mois|annee) prochaine?|nuits?|(?:{_PART})s?|between|entre|from)\b"
)
_NOT_ALWAYS = re.compile(r"\b(?:except(?:ing)?|apart from|other than|but not|unless|sauf|excepte|hormis|mais pas)\b")


@dataclass(frozen=True)
class Moment:
    """When something is due. ``ends`` is an instant, ``at`` a local date and time; exactly one of them is set.

    ``every`` says how it repeats: the days of the week ("024", Monday is 0), a number of seconds ("+3600"), or
    nothing. ``spoken`` is how to say it back.
    """

    spoken: str
    ends: float | None = None
    at: dt.datetime | None = None
    every: str = ""


def spoken_day(day: dt.date, today: dt.date, french: bool) -> str:
    """Say a day as people do: "today", "tomorrow", "Friday", "on January 5"."""
    ahead = (day - today).days
    if ahead in {0, 1}:
        return (("aujourd'hui", "demain") if french else ("today", "tomorrow"))[ahead]
    if 0 < ahead <= 7:
        return JOURS[day.weekday()] if french else DAYS[day.weekday()].title()
    if french:
        return f"le {'1er' if day.day == 1 else day.day} {_MOIS_WRITTEN[day.month - 1]}"
    return f"on {_MONTHS[day.month - 1].title()} {day.day}"


def spoken_every(every: str, french: bool) -> str:
    """Say how something repeats: "every day", "on weekdays", "every Tuesday and Friday", "every 30 minutes"."""
    if every.startswith("+"):
        seconds = int(every[1:])
        length = spoken_duration(seconds, french)
        if seconds == 3600:
            return "toutes les heures" if french else "every hour"
        return f"toutes les {length}" if french else f"every {length}"
    known = {
        "0123456": ("every day", "tous les jours"),
        "01234": ("on weekdays", "en semaine"),
        "56": ("on weekends", "le week-end"),
    }
    if every in known:
        return known[every][french]
    out = [day for day in range(7) if str(day) not in every]
    if len(out) <= 2:
        left_out = [f"le {JOURS[day]}" if french else DAYS[day].title() for day in out]
        joint = " et " if french else " and "
        return f"{known['0123456'][french]} {'sauf' if french else 'except'} {joint.join(left_out)}"
    names = [f"{JOURS[int(d)]}s" if french else DAYS[int(d)].title() for d in every]
    listed = names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {'et' if french else 'and'} {names[-1]}"
    return f"tous les {listed}" if french else f"every {listed}"


def next_time(at: dt.datetime, every: str, now: dt.datetime) -> dt.datetime:
    """Return the next local time after ``now`` on one of the days of ``every``, at the time of day of ``at``."""
    now = now.replace(tzinfo=None)
    for ahead in range(8):
        moment = dt.datetime.combine(now.date() + dt.timedelta(days=ahead), at.time())
        if moment > now and str(moment.weekday()) in every:
            return moment
    raise ValueError(f"{every!r} names no day of the week")


def _cut(text: str, found: re.Match[str]) -> str:
    return " ".join(f"{text[: found.start()]} {text[found.end() :]}".split())


def _part_of(found: re.Match[str]) -> str:
    """Return which part of the day a match names, or an empty text."""
    part = found.groupdict().get("part") or ""
    return _PARTS.get(part) or _PARTS.get(part.removesuffix("s"), "")


def _take_every(text: str, french: bool) -> tuple[str, str, str]:
    """Take "every weekday" out of ``text``; return how it repeats, the part of the day it names, and the rest."""
    if found := _EVERY_WEEKDAY.search(text):
        return "01234", "", _cut(text, found)
    if found := _EVERY_WEEKEND.search(text):
        return "56", "", _cut(text, found)
    if found := _EVERY_PART.search(text):
        return "0123456", _part_of(found), _cut(text, found)
    if found := _EVERY_SO_OFTEN.search(text):
        said = (found["number"] or "one").removesuffix(" an")
        if said in {"half", "demi"}:
            seconds: float | None = 1800
        else:
            seconds = parse_duration(f"{said} {found['unit']}") if found["unit"] else 3600
        if seconds is not None:
            if seconds < SHORTEST_EVERY_S:
                raise NotClear("Pas plus souvent que toutes les cinq minutes." if french else
                               "Every five minutes is the shortest.")  # fmt: skip
            if seconds > 24 * 3600:
                raise NotClear(_cannot_repeat(french))
            return f"+{round(seconds)}", "", _cut(text, found)
    if found := _EVERY_NAMED.search(text):
        days = {(*DAYS, *JOURS).index(name) % 7 for name in re.findall(rf"\b({_DAY_NAMES})s?\b", found[0])}
        return "".join(str(day) for day in sorted(days)), _part_of(found), _cut(text, found)
    if _EVERY_ELSE.search(text):
        raise NotClear(_cannot_repeat(french))
    return "", "", text


def _take_days_left_out(text: str) -> tuple[frozenset[str], str]:
    """Take "except on Friday" out of ``text``; return the days as :attr:`Moment.every` writes them, and the rest."""
    if (run := _RUN_LEFT_OUT.search(text)) is not None:
        first, last = ((*DAYS, *JOURS).index(name) % 7 for name in (run["from"] or run["between"], run["to"]))
        # "Friday to Monday" goes over the end of the week.
        return frozenset(str((first + ahead) % 7) for ahead in range((last - first) % 7 + 1)), _cut(text, run)
    found = _DAYS_LEFT_OUT.search(text)
    if found is None:
        return frozenset(), text
    said = found["days"].replace("week ", "week")
    if said.startswith("week"):
        return frozenset("56" if "end" in said else "01234"), _cut(text, found)
    names = re.findall(rf"\b({_DAY_NAMES})s?\b", said)
    return frozenset(str((*DAYS, *JOURS).index(name) % 7) for name in names), _cut(text, found)


def _without_days(every: str, out: frozenset[str], text: str, today: dt.date, french: bool) -> str:
    """Return the days of ``every`` without ``out``; no days at all means every day.

    Raises:
        NotClear: nothing is left, or the days cannot be taken out of what was said ("every hour except on Sunday").
    """
    once = not every and (_take_relative(text) is not None or _take_day(text, today)[0] is not None)
    left = "".join(day for day in every or "0123456" if day not in out)
    if once or every.startswith("+") or not left:
        raise NotClear(_cannot_leave_out(french))
    return left


def _cannot_leave_out(french: bool) -> str:
    if french:
        return "Je peux seulement laisser de côté des jours de la semaine, comme « tous les jours sauf le vendredi »."
    return 'I can only leave out days of the week, such as "every day except Friday".'


def _cannot_repeat(french: bool) -> str:
    if french:
        return "Je peux le répéter tous les jours, certains jours de la semaine ou après un nombre d'heures."
    return "I can repeat it every day, on days of the week or after a number of hours."


def _ordinal(digits: str | None, word: str | None) -> int:
    if digits:
        return int(digits)
    first, _, second = (word or "").partition(" ")
    return {"twenty": 20, "thirty": 30}[first] + _ORDINALS[second] if second else _ORDINALS[first]


def _take_day(text: str, today: dt.date) -> tuple[dt.date | None, str, str]:
    """Take the day out of ``text``; return it, the part of the day that belongs to it, and the rest."""
    if found := _THIS_PART.search(text):
        return today, "evening" if found["tonight"] else _part_of(found), _cut(text, found)
    if found := _DATE.search(text):
        names = (*_MONTHS, *_MOIS)
        month = names.index(found["month1"] or found["month2"]) % 12 + 1
        number = _ordinal(found["day1"] or found["day2"], found["word1"] or found["word2"])
        for year in (today.year, today.year + 1):
            try:
                day = dt.date(year, month, number)
            except ValueError:
                continue
            if day >= today:
                return day, "", _cut(text, found)
    if found := _DAY_OF_MONTH.search(text):
        number = _ordinal(found["day"], found["word"])
        for ahead in range(62):
            day = today + dt.timedelta(days=ahead)
            if day.day == number and ahead:
                return day, "", _cut(text, found)
    if found := _NEXT_WEEK.search(text):
        monday, text = today + dt.timedelta(days=7 - today.weekday()), _cut(text, found)
        named = _DAY.search(text)
        if named is None or not named["name"]:
            return monday, "", text
        ahead = (*DAYS, *JOURS).index(named["name"]) % 7
        return monday + dt.timedelta(days=ahead), _part_of(named), _cut(text, named)
    if found := _THIS_WEEKEND.search(text):
        return today + dt.timedelta(days=(5 - today.weekday()) % 7 or 7), "", _cut(text, found)
    if found := _DAY.search(text):
        ahead = (
            2 if found["after"] else 1 if found["tomorrow"] else 0 if found["today"]
            else ((*DAYS, *JOURS).index(found["name"]) % 7 - today.weekday()) % 7 or 7
        )  # fmt: skip
        return today + dt.timedelta(days=ahead), _part_of(found), _cut(text, found)
    return None, "", text


def _take_relative(text: str) -> tuple[float, str] | None:
    """Take "in ten minutes" or "dans dix minutes" out of ``text``; return the seconds and the rest."""
    for found in re.finditer(r"\b(?:in|dans|after|apres)\s+", text):
        split = split_duration(text[found.end() :])
        if split is not None and not split[0]:
            return split[1], " ".join(f"{text[: found.start()]} {split[2]}".split())
    return None


def _settle(clock: _Clock, part: str) -> tuple[int, int, bool]:
    """Return the hour and minute of ``clock``, with "in the evening" telling 7 from 19."""
    hour, minute, settled = clock.hour, clock.minute, clock.settled
    if settled or not part:
        return hour, minute, settled
    if part == "afternoon" and hour < 12:
        hour += 12
    elif part == "evening":
        # "Three at night" is three in the morning, "twelve at night" is midnight.
        hour = 0 if hour == 12 else hour + 12 if hour >= 4 else hour
    return hour, minute, True


def take_moment(rest: str, now: dt.datetime, french: bool, *, alarm: bool = False) -> tuple[Moment, str]:
    """Take the time out of ``rest`` and return it with the words that are left.

    Args:
        rest: What was said, folded by :func:`fold`, without "remind me" or "wake me up".
        now: The time now, with its zone.
        french: Whether to answer in French.
        alarm: Whether it is to wake somebody: then "7" is the morning, and an hour has to be said.

    Raises:
        NotClear: there is no time, it has passed, it is too far ahead, or it cannot repeat like that.
    """
    naive = now.replace(tzinfo=None, microsecond=0)
    text = re.sub(r"(\d) ?: ?(?=\d\d\b)", r"\1:", rest)
    # "At 6.30" is a time, "6.30 euros" is not.
    text = re.sub(
        r"\b(at|for|by|a|pour|vers) (\d{1,2})\.([0-5]\d)\b(?! ?(?:euros?|dollars?|%|percent))", r"\1 \2:\3", text
    )
    for words, clock_words in _NAMED_TIMES:
        text = re.sub(rf"\b(?:{words})\b", f"at {clock_words}", text)
    text = re.sub(r"\b(\d{1,2})h(\d{2})?\b", r"\1 h \2", text)
    text = " ".join(re.sub(r"(\d)(am|pm)\b", r"\1 \2", text).split())
    out, text = _take_days_left_out(text)
    every, part, text = _take_every(text, french)
    if out:
        every = _without_days(every, out, text, naive.date(), french)
    if (alarm and _NOT_ALWAYS.search(text)) or ((every or out) and _LEFT_OUT_ELSE.search(text)):
        raise NotClear(_cannot_leave_out(french))
    if every.startswith("+"):
        return Moment(spoken_every(every, french), ends=now.timestamp() + int(every[1:]), every=every), text
    if not every and (relative := _take_relative(text)) is not None:
        seconds, text = relative
        if seconds > MAX_AHEAD.total_seconds():
            raise NotClear(_too_far(french))
        spoken = spoken_duration(seconds, french)
        return Moment(f"dans {spoken}" if french else f"in {spoken}", ends=now.timestamp() + seconds), text
    day: dt.date | None = None
    same_time = False
    if not every:
        day, day_part, text = _take_day(text, naive.date())
        part = part or day_part
        if day is None and (found := _IN_DAYS.search(text)) is not None:
            number, after = _read_number(found["number"].split(), 0)
            if number is not None and after == len(found["number"].split()):
                days = number * (7 if found["unit"].startswith(("week", "semaine")) else 1)
                if days > MAX_AHEAD.days:
                    raise NotClear(_too_far(french))
                day, same_time, text = naive.date() + dt.timedelta(days=days), True, _cut(text, found)
    tokens = text.split()
    clock = _find_clock(tokens, french, alarm=alarm)
    if clock is not None:
        text = " ".join([*tokens[: clock.start], *tokens[clock.end :]])
    if not part and (found := _SOME_PART.search(text)) is not None:
        part, text = _part_of(found), _cut(text, found)
    if clock is None and (alarm or (day is None and not part and not every)):
        if alarm:
            raise NotClear("Pour quelle heure ?" if french else "For what time?")
        raise NotClear("Quand ?" if french else "When?")
    if clock is None and same_time and not part:
        chosen = dt.datetime.combine(day or naive.date(), naive.time())
    elif clock is None:
        chosen = _at_no_hour(naive, day, part, every, french)
    else:
        hour, minute, sure = _settle(clock, part)
        if part == "evening" and hour <= 3:
            day, every = _after_midnight(naive, day, dt.time(hour, minute), every)
        chosen = _at_hour(naive, day, (hour, minute, sure), every, french, alarm=alarm)
    if chosen - naive > MAX_AHEAD:
        raise NotClear(_too_far(french))
    said_clock = format_clock(chosen, french)
    if every:
        said_day = spoken_every(every, french)
    elif day is None and not alarm and chosen.date() == naive.date() and not part:
        said_day = ""
    else:
        said_day = spoken_day(chosen.date(), naive.date(), french)
    spoken = f"{said_day} {'à' if french else 'at'} {said_clock}".strip()
    return Moment(spoken, at=chosen, every=every), text


@dataclass(frozen=True)
class When:
    """Which times are meant: a day, a part of the day, a time of day, or any of them together; nothing means all."""

    day: dt.date | None = None
    part: str = ""
    clock: tuple[int, int, bool] | None = None

    def __bool__(self) -> bool:
        """Whether any time was named."""
        return self.day is not None or bool(self.part) or self.clock is not None

    def fits(self, moment: dt.datetime, every: str = "") -> bool:
        """Return whether something due at ``moment``, and then on the days of ``every``, is meant."""
        if self.day is not None and moment.date() != self.day and str(self.day.weekday()) not in every:
            return False
        if self.clock is not None:
            hour, minute, settled = self.clock
            return moment.minute == minute and (moment.hour == hour or (not settled and moment.hour % 12 == hour % 12))
        start, end = {"morning": (3, 12), "afternoon": (12, 18), "evening": (17, 27)}.get(self.part, (0, 24))
        return start <= moment.hour < end or moment.hour + 24 < end

    def spoken(self, now: dt.datetime, french: bool) -> str:
        """Say the times: " for tomorrow at 7 am"."""
        words = ""
        if self.day is not None:
            words += f" {'pour' if french else 'for'} {spoken_day(self.day, now.date(), french)}"
        if self.clock is not None:
            clock = format_clock(dt.datetime.combine(now.date(), dt.time(*self.clock[:2])), french)
            words += f" {'à' if french else 'at'} {clock}"
        return words.replace(" for on ", " for ")


def read_when(text: str, now: dt.datetime, french: bool) -> tuple[When, str]:
    """Take the times out of ``text``, folded, that tell which item of a list is meant; return them and the rest."""
    for words, clock_words in _NAMED_TIMES:
        text = re.sub(rf"\b(?:{words})\b", f"at {clock_words}", text)
    # "Une alarme" is no time, "à une heure" is.
    text = re.sub(r"\bune?\b(?! (?:heure|h)\b)", " ", re.sub(r"\b(\d{1,2})h(\d{2})?\b", r"\1 h \2", text))
    day, part, text = _take_day(" ".join(re.sub(r"(\d)(am|pm)\b", r"\1 \2", text).split()), now.date())
    tokens = text.split()
    clock = _find_clock(tokens, french, alarm=True)
    if clock is not None:
        text = " ".join([*tokens[: clock.start], *tokens[clock.end :]])
    if not part and (found := _SOME_PART.search(text)) is not None:
        part, text = _part_of(found), _cut(text, found)
    return When(day, part, _settle(clock, part) if clock is not None else None), text


def _too_far(french: bool) -> str:
    return "C'est trop loin." if french else "That is too far ahead."


def _at_no_hour(naive: dt.datetime, day: dt.date | None, part: str, every: str, french: bool) -> dt.datetime:
    """Return when "tonight", "tomorrow" or "every Monday" is, if no hour was said."""
    start, end = _PART_HOURS.get(part, (9, 24))
    usual = dt.datetime.combine(day or naive.date(), dt.time(start))
    if every:
        return next_time(usual, every, naive)
    if usual > naive:
        return usual
    if day is None:
        return usual + dt.timedelta(days=1)
    # "This evening" said in the evening: an hour from now, as long as it is still evening then.
    later = naive.replace(second=0) + dt.timedelta(hours=1)
    if later.date() == day and later.hour < end:
        return later
    raise NotClear("Quand ?" if french else "When?")


def _after_midnight(naive: dt.datetime, day: dt.date | None, at: dt.time, every: str) -> tuple[dt.date | None, str]:
    """Return the date of "tonight at midnight" and "every Friday night at one": by the calendar it is a day later."""
    if every:
        return day, "".join(sorted(str((int(one) + 1) % 7) for one in every))
    # Said after midnight, "tonight at one" is still ahead today.
    if day is None or (day == naive.date() and dt.datetime.combine(day, at) > naive):
        return day, every
    return day + dt.timedelta(days=1), every


def _at_hour(
    naive: dt.datetime, day: dt.date | None, clock: tuple[int, int, bool], every: str, french: bool, *, alarm: bool
) -> dt.datetime:
    """Return the next time that ``clock`` can mean, on ``day`` or one of the days of ``every`` if they were named."""
    hour, minute, settled = clock
    early = alarm and 5 <= hour < 12
    if every or (day is not None and day != naive.date()):
        # On another day it needs a guess: 7 to 12 is the morning, and nobody asks to be woken in the afternoon.
        guess = hour if settled or hour >= 7 or alarm else hour + 12
        moment = dt.datetime.combine(day or naive.date(), dt.time(guess % 24, minute))
        return next_time(moment, every, naive) if every else moment
    hours = [hour] if settled or early or hour >= 12 else [hour, hour + 12]
    today = naive.date()
    for one in hours:
        if (moment := dt.datetime.combine(today, dt.time(one % 24, minute))) > naive:
            return moment
    if day is not None:
        raise NotClear("Cette heure est déjà passée." if french else "That time has already passed.")
    guess = hour if settled or hour >= 7 or alarm else hour + 12
    return dt.datetime.combine(today + dt.timedelta(days=1), dt.time(guess % 24, minute))
