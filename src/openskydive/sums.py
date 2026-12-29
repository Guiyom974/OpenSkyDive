"""Answers sums, unit conversions, dates and "what time is it in Tokyo" at once, without a model or the internet.

:func:`answer` takes a whole question in English or French and returns what to say, or ``None`` when the question is
about anything else. Every pattern has to cover the whole sentence, so "scroll down 3 times" is never a sum. Sums are
read by a small parser of its own; nothing is ever evaluated as code, and the size of numbers and exponents is limited.

Money is not converted, because the rates are not known here.
"""

from __future__ import annotations

import datetime as dt
import functools
import re
import zoneinfo
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal, DivisionByZero, InvalidOperation, localcontext

from openskydive import asides
from openskydive.language import fold
from openskydive.numerals import in_digits
from openskydive.when import format_clock, parse_duration, read_clock, spoken_duration

MAX_CHARS = 200
_MAX_DIGITS, _MAX_POWER = 18, 200


@dataclass(frozen=True)
class Answer:
    """What to say, and what to show below it: the sum as it was understood."""

    text: str
    detail: str = ""
    french: bool = False


@dataclass(frozen=True)
class _Asked:
    """A question in small letters without accents and politeness; ``plain`` has no commas either."""

    text: str
    plain: str
    raw: str
    french: bool
    now: dt.datetime


_FRENCH = re.compile(
    r"\b(?:combien|font|fait|ca|fois|quel|quelle|heure|heures|jour|jours|dans|avant|apres|le|la|les|du|des|est[- ]il|"
    r"entre|par|degres|convertis|convertir|additionne|divise|multiplie|soustrais|moitie|tiers|quart|racine|carree?|"
    r"pour cent|calcule|en (?:celsius|fahrenheit|degres)|litres? en|moyenne|somme|date sera|c'est|quand|moins)\b"
)
_LEAD = re.compile(
    r"^(?:(?!(?:tell me the time|di(?:s|t|tes)[- ]moi l'heure)\b)(?:oh la la|please|hey|ok(?:ay)?|quick(?:ly)?|"
    r"quick question|listen|right|oh|vite|dis|so|um+|uh+|euh|alors|"
    r"bon|and|kindly|"
    r"et|now|can you|could you|would you|can i know|tell me|"
    r"do you know|i want to know|i need to know|tu peux(?: me dire)?|peux[- ]tu(?: me dire)?|di(?:s|t|tes)[- ]moi|"
    r"est[- ]ce que|"
    r"tu sais|je voudrais savoir|s'il te plait|stp)[ ,]+)+"
)
_TAIL = re.compile(
    r"(?:(?<!from)[ ,]+(?:please|for me|exactly|s'il te plait|s'il vous plait|stp|exactement|"
    r"deja|right now|now|thanks))+$"
)


def answer(text: str, now: dt.datetime) -> Answer | None:
    """Answer ``text`` if it is a sum, a conversion or a question about a date or the time.

    Args:
        text: The question as it was said or typed.
        now: The current local time, with its time zone.
    """
    if len(text) > MAX_CHARS:
        return None
    raw = " ".join(text.replace("’", "'").split())
    said = _TAIL.sub("", _LEAD.sub("", asides.uncalled(fold(raw).casefold().strip(" .!?;:")))).strip(" .!?;:,")
    said = " ".join(re.sub(r"[?!;]|(?<!\d)[.:]|[.:](?!\d)", " ", said).split())
    if not said:
        return None
    asked = _Asked(said, " ".join(said.replace(",", " ").split()), raw, bool(_FRENCH.search(said)), now)
    ways: tuple[Callable[[_Asked], Answer | None], ...] = (_time, _today, _dates, _hours, _units, _bill, _sum)
    for way in ways:
        try:
            if found := way(asked):
                return found
        except (InvalidOperation, OverflowError, ValueError):
            continue  # a number or date that cannot be; perhaps it is about something else
    return None


def asked(text: str, now: dt.datetime) -> Answer | None:
    """Answer like :func:`answer`, also with an aside around the question: "I forgot my watch, what time is it"."""
    return answer(text, now) or asides.core(text, lambda part: answer(part, now))


# --- the time --------------------------------------------------------------------------------------------------------

_NOW_WORDS = r"(?: (?:right now|now|currently|there|at the moment|today|la|maintenant|actuellement|en ce moment))*"
_ASKS_TIME = re.compile(
    r"(?:(?:what(?:'s| is|s)? (?:the )?(?:current |local )?time(?: is it| it is)?|what time is it|time|the time|"
    r"how late is it|"
    r"what (?:does|do) (?:the|my) (?:clock|watch) say|what(?:'s| is) the clock say|"
    r"(?:do you have|have you got|got|give me|let me know|tell me|show me|say) the time|is it (?:already |"
    r"still )?(?:late|early|night|day|morning|"
    r"evening|dark))"
    rf"{_NOW_WORDS}(?: (?:in|at|over in) (?P<place>.+?))?{_NOW_WORDS}"
    r"(?: what(?:'s the)? time (?:is it|have they got|do they have))?"
    rf"{_NOW_WORDS}"
    r"|(?:quelle heure (?:est[- ]il|il est|est[- ]ce(?: qu'il est)?|fait[- ]il)|il est quelle heure|c'est quelle heure|"
    r"(?:t'as|tu as|as[- ]tu|vous avez|avez[- ]vous|donne[- ]moi|t'aurais(?: pas)?|tu aurais(?: pas)?|vous auriez|"
    r"me donner|me dire) l'heure|quelle heure|"
    r"(?:dis|dit|dites|donnez?|indiquez?|montrez?|affichez?)[- ]moi l'heure|"
    r"l'heure|"
    r"(?:il|il fait|est[- ]il)(?: est)? (?:deja |encore )?(?:tard|tot|nuit|jour))"
    rf"{_NOW_WORDS}(?: (?:a|au|en|aux) (?P<lieu>.+?))?{_NOW_WORDS}"
    rf"|(?:a|au|en|aux) (?P<lieu2>.+?){_NOW_WORDS} (?:il est quelle heure|quelle heure (?:est[- ]il|il est))"
    rf"{_NOW_WORDS})"
)
# Asked alone these are too short to be a question.
_TOO_SHORT = re.compile(r"(?:the )?time|l'heure|quelle heure|(?:is it|il|est[- ]il) (?!est quelle).*")
_PLACES = {
    "Africa/Algiers": "algeria algerie alger",
    "Africa/Cairo": "egypt egypte le_caire",
    "Africa/Casablanca": "morocco maroc rabat marrakech",
    "Africa/Dakar": "senegal",
    "Africa/Johannesburg": "south_africa afrique_du_sud cape_town pretoria le_cap",
    "Africa/Lagos": "nigeria",
    "Africa/Nairobi": "kenya",
    "Africa/Tunis": "tunisia tunisie",
    "America/Argentina/Buenos_Aires": "argentina argentine buenos_aires",
    "America/Bogota": "colombia colombie",
    "America/Chicago": "dallas houston austin new_orleans minneapolis central_time texas la_nouvelle_orleans",
    "America/Denver": "salt_lake_city mountain_time colorado",
    "America/Lima": "peru perou",
    "America/Los_Angeles": "san_francisco seattle las_vegas san_diego california californie portland pacific_time",
    "America/Mexico_City": "mexico mexique",
    "America/New_York": "washington boston miami philadelphia atlanta florida floride eastern_time new_york_city nyc",
    "America/Santiago": "chile chili",
    "America/Sao_Paulo": "brazil bresil rio rio_de_janeiro brasilia",
    "America/Toronto": "montreal ottawa quebec",
    "Asia/Bangkok": "thailand thailande",
    "Asia/Dubai": "abu_dhabi emirates les_emirats",
    "Asia/Ho_Chi_Minh": "vietnam hanoi saigon ho_chi_minh_city",
    "Asia/Hong_Kong": "hongkong",
    "Asia/Jakarta": "bali java",
    "Asia/Jerusalem": "israel tel_aviv",
    "Asia/Karachi": "pakistan islamabad",
    "Asia/Kolkata": "india inde delhi new_delhi mumbai bombay bangalore chennai calcutta",
    "Asia/Manila": "philippines les_philippines manille",
    "Asia/Riyadh": "saudi_arabia arabie_saoudite riyad",
    "Asia/Seoul": "south_korea korea coree coree_du_sud",
    "Asia/Shanghai": "china chine beijing pekin shenzhen",
    "Asia/Singapore": "singapour",
    "Asia/Tokyo": "japan japon osaka kyoto",
    "Australia/Brisbane": "queensland",
    "Australia/Sydney": "canberra",
    "Europe/Amsterdam": "netherlands holland pays-bas les_pays-bas hollande rotterdam",
    "Europe/Athens": "greece grece athenes",
    "Europe/Berlin": "germany allemagne munich hamburg frankfurt cologne hambourg francfort",
    "Europe/Brussels": "belgium belgique bruxelles",
    "Europe/Bucharest": "romania roumanie bucarest",
    "Europe/Budapest": "hungary hongrie",
    "Europe/Copenhagen": "denmark danemark copenhague",
    "Europe/Dublin": "ireland irlande",
    "Europe/Helsinki": "finland finlande",
    "Europe/Istanbul": "turkey turquie ankara",
    "Europe/Kyiv": "ukraine kiev",
    "Europe/Lisbon": "portugal lisbonne porto",
    "Europe/London": "england uk united_kingdom britain scotland londres angleterre royaume-uni manchester edinburgh",
    "Europe/Madrid": "spain espagne barcelona barcelone",
    "Europe/Moscow": "moscou",
    "Europe/Oslo": "norway norvege",
    "Europe/Paris": "france lyon marseille nice bordeaux toulouse",
    "Europe/Prague": "czech_republic republique_tcheque",
    "Europe/Rome": "italy italie milan venice venise naples florence",
    "Europe/Stockholm": "sweden suede",
    "Europe/Vienna": "austria autriche vienne",
    "Europe/Warsaw": "poland pologne varsovie",
    "Europe/Zurich": "switzerland suisse geneva geneve lausanne basel bern berne",
    "Pacific/Auckland": "new_zealand nouvelle-zelande wellington",
    "Pacific/Honolulu": "hawaii",
    "UTC": "utc gmt universal_time",
}


@functools.cache
def _zones() -> dict[str, str]:
    """Return the time zone of every city and country that is known, by its name in small letters."""
    regions = ("Africa/", "America/", "Asia/", "Atlantic/", "Australia/", "Europe/", "Indian/", "Pacific/")
    found = {
        name.rpartition("/")[2].replace("_", " ").casefold(): name
        for name in sorted(zoneinfo.available_timezones())
        if name.startswith(regions)
    }
    for zone, names in _PLACES.items():
        found.update((name.replace("_", " "), zone) for name in names.split())
    return found


_LATER = re.compile(
    r"(?:what time (?:will it be|is it)|il sera quelle heure|quelle heure (?:sera[- ]t[- ]il|il sera)) (?:in|dans) (.+)"
)
_DIFFERENCE = re.compile(
    r"(?:what(?:'s| is|s) the |the )?time difference between (?P<a>.+) and (?P<b>.+)"
    r"|(?:(?:c'est quoi|quel est|il y a combien de|combien de) )?(?:le |d'heures de |heures de )?decalage(?: horaire)? "
    r"entre (?P<c>.+) et (?P<d>.+)"
)


def _zone(place: str) -> zoneinfo.ZoneInfo | None:
    name = _zones().get(place.replace("-", " ")) or _zones().get(place)
    return zoneinfo.ZoneInfo(name) if name else None


def _apart(asked: _Asked, first: str, second: str) -> Answer | None:
    """Say how many hours one place is ahead of another."""
    here, there = _zone(first), _zone(second)
    if here is None or there is None:
        return None
    ahead = asked.now.astimezone(there).utcoffset(), asked.now.astimezone(here).utcoffset()
    if ahead[0] is None or ahead[1] is None:
        return None
    seconds = (ahead[0] - ahead[1]).total_seconds()
    one, other = _as_written(asked.raw, first), _as_written(asked.raw, second)
    if not seconds:
        same = "Il y est la même heure." if asked.french else "It is the same time in both."
        return Answer(same, french=asked.french)
    length = spoken_duration(abs(seconds), asked.french)
    if asked.french:
        way = "d'avance" if seconds > 0 else "de retard"
        return Answer(f"{other} a {length} {way} sur {one}.", french=True)
    return Answer(f"{other} is {length} {'ahead of' if seconds > 0 else 'behind'} {one}.")


def _time(asked: _Asked) -> Answer | None:
    if (later := _LATER.fullmatch(asked.plain)) and (seconds := parse_duration(later[1])):
        french = "heure" in later[0].split(" dans ")[0]
        clock = format_clock(asked.now + dt.timedelta(seconds=seconds), french)
        return Answer(f"Il sera {clock}." if french else f"It will be {clock}.", french=french)
    if apart := _DIFFERENCE.fullmatch(asked.plain):
        return _apart(asked, *[part for part in apart.groups() if part])
    found = _ASKS_TIME.fullmatch(asked.plain)
    if found is None:
        return None
    lieu = found["lieu"] or found["lieu2"]
    place = found["place"] or lieu
    french = asked.french or bool(lieu) or "heure" in asked.plain
    if place is None:
        if _TOO_SHORT.fullmatch(asked.plain):
            return None
        clock = format_clock(asked.now, french)
        return Answer(f"Il est {clock}." if french else f"It is {clock}.", french=french)
    zone = _zone(place)
    if zone is None:
        return None
    there = asked.now.astimezone(zone)
    clock, name = format_clock(there, french), _as_written(asked.raw, place)
    other_day = there.date() != asked.now.date()
    if french:
        day = f" {_JOURS[there.weekday()]}" if other_day else ""
        before = _DAY_WORDS_FR.get(place, "à")
        return Answer(f"{before[:1].upper()}{before[1:]} {name}, il est {clock}{day}.", french=True)
    return Answer(f"In {name} it is {clock}{f' on {_DAYS[there.weekday()]}' if other_day else ''}.")


# Countries that do not take "à".
_DAY_WORDS_FR = (
    dict.fromkeys("japon bresil portugal danemark maroc mexique canada chili perou royaume-uni vietnam".split(), "au")
    | dict.fromkeys(("etats-unis", "pays-bas", "philippines"), "aux")
    | dict.fromkeys(
        "france chine inde italie espagne allemagne grece belgique suisse suede norvege finlande pologne autriche "
        "turquie irlande algerie tunisie egypte ukraine hongrie roumanie argentine colombie thailande coree australie "
        "californie floride angleterre nouvelle-zelande".split(),
        "en",
    )
)


def _as_written(raw: str, place: str) -> str:
    """Return ``place`` with the accents and capitals of the question, else with a capital at each word."""
    at = fold(raw).casefold().find(place)
    said = raw[at : at + len(place)] if at >= 0 and len(fold(raw)) == len(raw) else place
    if said != said.lower():
        return said
    return re.sub(r"\b(?!(?:of|du|de|la|le)\b)[^\W\d_]", lambda m: m[0].upper(), said)


# --- the date --------------------------------------------------------------------------------------------------------

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_JOURS = ("lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche")
_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November",
    "December",
)  # fmt: skip
_MOIS = (
    "janvier", "février", "mars", "avril", "mai", "juin", "juillet", "août", "septembre", "octobre", "novembre",
    "décembre",
)  # fmt: skip
_MONTH_OF = {name.casefold(): i for i, name in enumerate(_MONTHS, 1)} | {fold(n): i for i, n in enumerate(_MOIS, 1)}
_DAY_OF = {name.casefold(): i for i, name in enumerate(_DAYS)} | {name: i for i, name in enumerate(_JOURS)}
_A_MONTH, _A_DAY = "|".join(_MONTH_OF), "|".join(_DAY_OF)
_FEASTS = {
    (12, 25): r"christmas(?: day)?|xmas|noel",
    (12, 24): r"christmas eve|(?:le |la )?(?:reveillon|veille) de noel",
    (12, 31): r"new year'?s? eve|(?:la )?saint[- ]sylvestre|(?:le )?reveillon(?: du (?:nouvel|jour de l')an)?",
    (1, 1): r"(?:the )?new year(?:'?s)?(?: day)?|(?:le )?(?:nouvel an|jour de l'an)",
    (10, 31): r"halloween",
    (2, 14): r"valentine'?s?(?: day)?|(?:la )?saint[- ]valentin",
    (3, 17): r"(?:st|saint) patrick'?s?(?: day)?",
    (11, 1): r"(?:la )?toussaint",
}
_DATE = re.compile(
    rf"(?:(?:on |the |le |au |du )?(?:{_A_DAY})?,? ?(?:the |le )?)"
    rf"(?:(?P<day>\d{{1,2}})(?:st|nd|rd|th|er|e)? (?:of )?(?P<month>{_A_MONTH})"
    rf"|(?P<month2>{_A_MONTH}) (?:the )?(?P<day2>\d{{1,2}})(?:st|nd|rd|th)?)(?:,? (?P<year>\d{{4}}))?"
)
_UNTIL = re.compile(
    r"(?:how (?:many days|long|much time|many sleeps|many weeks)(?: is it| are there| is there| do we have| "
    r"have we got|"
    r" are left| is left|(?:'s)? left)? (?:until|till|til|to|before)|days? (?:until|till|to)|countdown to) (?P<when>.+)"
    r"|(?:combien (?:de|y a[- ]t[- ]il de|il reste de|reste[- ]t[- ]il de) (?:jours?|temps|semaines?)"
    r"(?: (?:reste[- ]t[- ]il|il reste|y a[- ]t[- ]il|il y a|ca fait))?|il reste combien de (?:jours|temps)|"
    r"dans combien de (?:jours|temps)) "
    r"(?:avant|d'ici|jusqu'(?:a|au)|(?:est|c'est|arrive|tombe)) (?P<quand>.+)"
    r"|(?:c'est )?(?:dans )?combien de (?:jours|temps) (?:avant )?(?P<quand2>.+)"
    r"|(?:c'est )?dans combien de (?:jours|temps) (?P<quand3>.+)"
)
_SINCE = re.compile(
    r"how (?:many days|long)(?: is it| has it been| ago was)?(?: since)? (?P<when>.+)"
    r"|(?:ca fait )?combien de (?:jours|temps)(?: ca fait)? depuis (?P<quand>.+)"
)
_AMOUNT = r"(?P<count>\d+|an?|une?) (?P<unit>days?|weeks?|months?|years?|jours?|semaines?|mois|ans?|annees?)"
_ASKS_DATE = (
    r"(?:what(?:'s| is|s| will be| was)?(?: the)? (?:date|day)(?: (?:is it|will it be|was it|it is|it will be|is))?"
    r"|what (?:date|day) (?:is|will|was) (?:it|that)(?: be)?|what(?:'s| is|s)?|when(?:'s| is|s)?|which (?:date|"
    r"day)(?: is)?)"
)
_IN_DAYS = re.compile(
    rf"(?:{_ASKS_DATE} )?(?:in |dans )?{_AMOUNT}(?: (?P<way>from|after|before|ago|apres|avant|a partir de)"
    r"(?: (?P<start>.+?))?)?(?: (?:ca fait|c'est|ce sera|on sera|ca donne) (?:quelle date|quel jour|le combien))?"
)
_IN_DAYS_FR = re.compile(
    rf"(?:on (?:sera|est|etait) (?:le combien|quel jour|quelle date)|quelle date (?:sera[- ]t[- ]on|on sera|"
    rf"sera[- ]t[- ]il|"
    rf"ce sera)|"
    rf"quel jour (?:on sera|sera[- ]t[- ]on)|ce sera quelle date|ce sera quel jour) (?P<dans>dans |il y a ){_AMOUNT}"
)
_WEEKDAY = re.compile(
    r"what day(?: of the week)? (?:is|was|will|does)(?: it on)? (?P<when>.+?)(?: (?:be|fall on|on|fall))?(?: "
    r"this year)?"
    r"|(?:what|which) weekday (?:is|was) (?P<when2>.+)"
    r"|(?:ca tombe quel jour|c'est quel jour|c'etait quel jour|quel jour (?:est|etait|tombe|tombera|c'est|c'etait))"
    r" (?P<quand>.+)|(?P<quand2>.+?) (?:c'est|c'etait|ca tombe|tombe|tombait|ce sera|ca sera|etait) quel jour(?: de la "
    r"semaine)?(?: cette annee)?"
)
_WHEN_IS = re.compile(
    r"when(?:'s| is|s) (?P<when>.+?)(?: this year| next year)?|(?:c'est |ca tombe )?quand (?:est |tombe |c'est )?"
    r"(?P<quand>.+?)|what(?:'s| is) the date (?:of |on )?(?P<when2>(?:next |this |on )?.+)"
)
_BETWEEN = re.compile(
    r"how (?:many days|long)(?: is it| are there| is there)? (?:between|from) (?P<a>.+?) (?:and|to|until|till) "
    r"(?P<b>.+)"
    r"|combien de jours (?:y a[- ]t[- ]il |il y a )?entre (?P<c>.+?) et (?P<d>.+)"
)


def _date_words(day: dt.date, french: bool, *, weekday: bool = True) -> str:
    """Say a date: "Saturday 25 December 2027", "samedi 25 décembre 2027"."""
    name = (_JOURS if french else _DAYS)[day.weekday()] + " " if weekday else ""
    if french:
        return f"{name}{'1er' if day.day == 1 else day.day} {_MOIS[day.month - 1]} {day.year}"
    return f"{name}{day.day} {_MONTHS[day.month - 1]} {day.year}"


def _easter(year: int) -> dt.date:
    """Return the date of Western Easter by the anonymous Gregorian computus."""
    a, (b, c) = year % 19, divmod(year, 100)
    d, e = divmod(b, 4)
    h = (19 * a + b - d - (b - (b + 8) // 25 + 1) // 3 + 15) % 30
    i, k = divmod(c, 4)
    last = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * last) // 451
    month, day = divmod(h + last - 7 * m + 114, 31)
    return dt.date(year, month, day + 1)


def _read_date(text: str, today: dt.date, *, past: bool = False) -> dt.date | None:
    """Read a date or a feast; without a year it is the next one, or the last one if ``past``."""
    said = text.strip(" ,")
    said = re.sub(r"^(?:on|the date of|la date de|le jour de) ", "", said)
    if said in {"today", "now", "aujourd'hui", "maintenant"}:
        return today
    if said in {"tomorrow", "demain"}:
        return today + dt.timedelta(days=1)
    if said in {"yesterday", "hier"}:
        return today - dt.timedelta(days=1)
    if found := re.fullmatch(rf"(?:next |this |last |on )?(?P<day>{_A_DAY})(?: prochain| dernier)?", said):
        back = past or said.startswith("last ") or said.endswith(" dernier")
        ahead = (_DAY_OF[found["day"]] - today.weekday()) % 7 or 7
        return today + dt.timedelta(days=ahead - 7 if back and ahead < 7 else -7 if back else ahead)

    def year_of(at: Callable[[int], dt.date]) -> dt.date:
        this = at(today.year)
        if past:
            return this if this <= today else at(today.year - 1)
        return this if this >= today else at(today.year + 1)

    if re.fullmatch(r"easter(?: sunday| day)?|(?:le dimanche de |le jour de )?paques", said):
        return year_of(_easter)
    for (month, day), names in _FEASTS.items():
        if re.fullmatch(names, said):
            return year_of(functools.partial(dt.date, month=month, day=day))
    found = _DATE.fullmatch(said)
    if found is None:
        return None
    month, day = _MONTH_OF[found["month"] or found["month2"]], int(found["day"] or found["day2"])
    if found["year"]:
        return dt.date(int(found["year"]), month, day)
    if (month, day) == (2, 29):
        year = next(y for y in range(today.year, today.year + 9) if y % 4 == 0 and (y % 100 or y % 400 == 0))
        return dt.date(year, month, day)
    return year_of(functools.partial(dt.date, month=month, day=day))


_OTHER_DAY = re.compile(
    r"what(?:'s| is|s)? (?:the )?(?:date|day)(?: (?:is|was|will)(?: it)?(?: be)?)? (?:tomorrow|yesterday)|"
    r"what(?:'s| is|s| was)? (?:tomorrow|yesterday)'?s date|what(?:'s| is|s) tomorrow|"
    r"(?:on (?:sera|est|etait)|c'est) (?:le combien|quel jour) (?:demain|hier)|"
    r"(?:demain|hier) (?:on (?:sera|est|etait)|c'est|c'etait) (?:le combien|quel jour)"
)


def _today(asked: _Asked) -> Answer | None:
    french = bool(
        re.fullmatch(
            r"(?:on est|nous sommes|c'est) (?:le combien|quel jour|quelle date)(?: aujourd'hui| la)?|"
            r"(?:quel jour|quelle date) (?:on est|sommes[- ]nous|est[- ]on|est[- ]ce)(?: aujourd'hui)?|"
            r"(?:quelle est |donne[- ]moi )?la date (?:du jour|d'aujourd'hui|aujourd'hui)|quelle est la date|"
            r"(?:aujourd'hui )?on est quel jour(?: aujourd'hui)?",
            asked.plain,
        )
    )
    english = re.fullmatch(
        r"what(?:'s| is|s)?(?: the)? (?:date|day)(?: (?:is it|it is|is today|of the month))?(?: today| now)?|"
        r"what(?:'s| is|s) today'?s? ?(?:date)?|today'?s date|what (?:date|day)(?: of the week)? is (?:it|"
        r"today)(?: today)?|"
        r"which day is it(?: today)?",
        asked.plain,
    )
    if french or english:
        words = _date_words(asked.now.date(), french)
        return Answer(f"On est le {words}." if french else f"Today is {words}.", french=french)
    if _OTHER_DAY.fullmatch(asked.plain):
        tomorrow = bool(re.search("tomorrow|demain", asked.plain))
        day = asked.now.date() + dt.timedelta(days=1 if tomorrow else -1)
        if re.search("demain|hier", asked.plain):
            words = _date_words(day, True)
            return Answer(f"Demain, on sera le {words}." if tomorrow else f"Hier, on était le {words}.", french=True)
        return Answer(f"{'Tomorrow is' if tomorrow else 'Yesterday was'} {_date_words(day, False)}.")
    if re.fullmatch(r"what(?:'s| is)?(?: the)? week(?: number)?(?: is it| is this| it is)?(?: now)?", asked.plain):
        return Answer(f"It is week {asked.now.isocalendar().week}.")
    if re.fullmatch(r"(?:on est|c'est|nous sommes) (?:en |la )?quelle semaine|quel(?:le)?(?: est le)? numero de "
                    r"semaine.*",
                    asked.plain):  # fmt: skip
        return Answer(f"On est en semaine {asked.now.isocalendar().week}.", french=True)
    return None


_ORDINALS = (
    "first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth", "eleventh",
    "twelfth",
    "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth", "eighteenth", "nineteenth", "twentieth",
)  # fmt: skip
_AN_ORDINAL = rf"(?:(?P<tens>20|30|twenty|thirty)[- ])?(?P<ones>{'|'.join(_ORDINALS)}|thirtieth)"


def _with_ordinals(said: str) -> str:
    """Write "march the fourteenth" and "the twenty first of may" with digits; other ordinals stay as they are."""

    def digits(found: re.Match[str]) -> str:
        ones = 30 if found["ones"] == "thirtieth" else _ORDINALS.index(found["ones"]) + 1
        tens = {"20": 20, "twenty": 20, "30": 30, "thirty": 30}.get(found["tens"] or "", 0)
        return f"{tens + ones}th"

    said = re.sub(rf"(?<=\b)(?:{_A_MONTH}) (?:the )?{_AN_ORDINAL}\b",
                  lambda m: re.sub(_AN_ORDINAL + r"$", digits, m[0]), said)  # fmt: skip
    return re.sub(rf"\b{_AN_ORDINAL}(?= (?:of )?(?:{_A_MONTH})\b)", digits, said)


def _dates(asked: _Asked) -> Answer | None:
    said, today = _with_ordinals(in_digits(asked.plain)), asked.now.date()
    for way in (_span, _moved, _until, _weekday):
        if found := way(said, today, asked.french):
            return found
    return None


def _until(said: str, today: dt.date, french: bool) -> Answer | None:
    if (found := _SINCE.fullmatch(said)) and ("since" in said or "depuis" in said or "ago" in said):
        day = _read_date(found["when"] or found["quand"], today, past=True)
        if day is None or day > today:
            return None
        count = (today - day).days
        if french:
            return Answer(f"{_count(count, 'jour')} depuis le {_date_words(day, True)}.", french=True)
        return Answer(f"{_count(count, 'day')} since {_date_words(day, False)}.")
    if (found := _UNTIL.fullmatch(said)) is None:
        return None
    text = next(part for part in found.groups() if part)
    day = _read_date(re.sub(r"^(?:le |la |a |au )(?=\D)", "", text), today)
    if day is None or day < today:
        return None
    count = (day - today).days
    if count == 0:
        return Answer("C'est aujourd'hui." if french else "That is today.", french=french)
    if french:
        return Answer(f"{_count(count, 'jour')}, jusqu'au {_date_words(day, True)}.", french=True)
    return Answer(f"{_count(count, 'day')}, until {_date_words(day, False)}.")


def _count(number: int, unit: str) -> str:
    return f"{number:,} {unit}{'' if number == 1 else 's'}"


def _shift(day: dt.date, count: int, unit: str) -> dt.date:
    """Move ``day`` by ``count`` days, weeks, months or years; the 31st becomes the last day of a shorter month."""
    if unit.startswith(("day", "jour")):
        return day + dt.timedelta(days=count)
    if unit.startswith(("week", "semaine")):
        return day + dt.timedelta(weeks=count)
    months = day.year * 12 + day.month - 1 + count * (1 if unit.startswith(("month", "mois")) else 12)
    year, month = divmod(months, 12)
    for last in (day.day, 30, 29, 28):
        try:
            return dt.date(year, month + 1, last)
        except ValueError:
            continue
    raise ValueError("no such date")


def _moved(said: str, today: dt.date, french: bool) -> Answer | None:
    found = _IN_DAYS_FR.fullmatch(said)
    if found is None and re.match(rf"{_ASKS_DATE}|\d+ \S+ (?:from|after|apres)", said) is None:
        return None
    found = found or _IN_DAYS.fullmatch(said)
    if found is None:
        return None
    parts = found.groupdict()
    count = int(parts["count"]) if parts["count"].isdigit() else 1
    way, unit = parts.get("way") or "", parts["unit"]
    without = said.replace(unit, "", 1)
    asks_a_date = way in {"from", "after", "apres"} or re.search("date|day|jour|combien|when", without)
    if count > 40_000 or not asks_a_date:
        return None
    back = way in {"ago", "before", "avant"} or parts.get("dans") == "il y a "
    start = today
    if text := parts.get("start"):
        read = _read_date(re.sub(r"^le (?=\D)", "", text), today)
        if read is None and text not in {"now", "today", "aujourd'hui"}:
            return None
        start = read or today
    elif way in {"from", "after", "before", "apres", "avant"} or (
        not way and not re.search(r"\b(?:in|dans|il y a)\b", said)
    ):
        return None
    day = _shift(start, -count if back else count, unit)
    amount = f"{count} {unit}"
    if start != today or parts.get("start"):
        words = _date_words(day, french)
        return Answer(f"Ça fait le {words}." if french else f"That is {words}.", french=french)
    if french:
        words = _date_words(day, True)
        said_as = f"Il y a {amount}, on était le {words}." if back else f"Dans {amount}, on sera le {words}."
        return Answer(said_as, french=True)
    return Answer(f"{amount} ago it was {_date_words(day, False)}." if back
                  else f"In {amount} it will be {_date_words(day, False)}.")  # fmt: skip


def _span(said: str, today: dt.date, french: bool) -> Answer | None:
    found = _BETWEEN.fullmatch(said)
    if found is None:
        return None
    first, last = _read_date(found["a"] or found["c"], today), _read_date(found["b"] or found["d"], today)
    if first is None or last is None:
        return None
    if last < first:
        last = _read_date(found["b"] or found["d"], first) or last
    count = abs((last - first).days)
    return Answer(f"{_count(count, 'jour' if french else 'day')}.", french=french)


def _weekday(said: str, today: dt.date, french: bool) -> Answer | None:
    if found := _WEEKDAY.fullmatch(said):
        text = next(part for part in found.groups() if part)
        day = _read_date(text, today)
        if day is None:
            return None
        if french:
            tense = "était" if day < today else "est"
            words = _date_words(day, True, weekday=False)
            return Answer(f"Le {words} {tense} un {_JOURS[day.weekday()]}.", french=True)
        tense = "was" if day < today else "is"
        return Answer(f"{_date_words(day, False, weekday=False)} {tense} a {_DAYS[day.weekday()]}.")
    if found := _WHEN_IS.fullmatch(said):
        text = next(part for part in found.groups() if part)
        day = _read_date(re.sub(r"^le (?=\D)", "", text), today)
        if day is None:
            return None
        if re.search(_A_DAY, text) or text[:1].isdigit():
            return Answer(f"C'est le {_date_words(day, True)}." if french else f"That is {_date_words(day, False)}.",
                          french=french)  # fmt: skip
        name = f"{text[:1].upper()}{text[1:]}"
        if french:
            return Answer(f"C'est le {_date_words(day, True)}.", french=True)
        return Answer(f"{name} is on {_date_words(day, False)}.")
    return None


_CLOCK = (
    r"\d{1,2}(?:(?::| ?h ?)\d{2}| ?h(?:eures?)?|(?: \d{2})?)(?: ?(?:am|pm|a m|p m))?|noon|midday|midnight|midi|minuit"
)
_FROM_TO = re.compile(
    rf"(?:how (?:long|many hours|much time)(?: is it| is that| is there| did i work| do i work| have i worked| "
    rf"are there|"
    rf" was that)?|combien d'heures|combien de temps)? ?(?:from |between |de |entre )?(?P<start>{_CLOCK}) "
    rf"(?:to|until|till|and|a|et|jusqu'a) (?P<end>{_CLOCK})"
    r"(?: (?:(?:ca|cela) fait combien(?: d'heures| de temps| de temps)?|is how (?:long|many hours)))?"
)


def _hours(asked: _Asked) -> Answer | None:
    """Say how long it is from one time of day to another: "how long is it from 9:20 to 5:45"."""
    said = in_digits(asked.plain)
    found = _FROM_TO.fullmatch(said)
    if found is None or not re.search(r"how|combien", said):
        return None

    def read(text: str) -> tuple[int, int, bool] | None:
        text = re.sub(r"^midday$", "noon", re.sub(r"(\d) (?=\d)", r"\1:", text))
        text = re.sub(r"^(\d+)(?: ?h(?:eures?)?)?$", r"\1:00", text)
        return read_clock(text)

    first, last = read(found["start"]), read(found["end"])
    if first is None or last is None:
        return None
    minutes = last[0] * 60 + last[1] - first[0] * 60 - first[1]
    # "9:20 to 5:45" is over the day, so the end is in the afternoon; "22:00 to 6:00" is over the night.
    if minutes <= 0:
        minutes += 720 if not last[2] and minutes + 720 > 0 and first[0] <= 12 else 1440
    spoken = spoken_duration(minutes * 60, asked.french)
    joint = " et " if asked.french else " and "
    return Answer(re.sub(r"(?<=[a-z]) (?=\d)", joint, spoken) + ".", french=asked.french)


# --- units -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Unit:
    """A unit: its kind, how much of the base unit it is, and its names in the singular and the plural."""

    kind: str
    size: Decimal
    names: tuple[str, str]
    noms: tuple[str, str]


def _unit_table() -> dict[str, _Unit]:
    rows = """
    length|0.001|millimetre,millimetres|millimètre,millimètres|mm,millimeter,millimeters
    length|0.01|centimetre,centimetres|centimètre,centimètres|cm,centimeter,centimeters
    length|0.1|decimetre,decimetres|décimètre,décimètres|dm,decimeter,decimeters
    length|1|metre,metres|mètre,mètres|m,meter,meters
    length|1000|kilometre,kilometres|kilomètre,kilomètres|km,kms,kilometer,kilometers
    length|0.0254|inch,inches|pouce,pouces|
    length|0.3048|foot,feet|pied,pieds|ft
    length|0.9144|yard,yards|yard,yards|yd,yds
    length|1609.344|mile,miles|mile,miles|mi
    length|1852|nautical mile,nautical miles|mille marin,milles marins|
    weight|0.001|milligram,milligrams|milligramme,milligrammes|mg
    weight|1|gram,grams|gramme,grammes|g,gr
    weight|1000|kilogram,kilograms|kilogramme,kilogrammes|kg,kgs,kilo,kilos
    weight|1000000|tonne,tonnes|tonne,tonnes|ton,tons
    weight|28.349523125|ounce,ounces|once,onces|oz
    weight|453.59237|pound,pounds|livre,livres|lb,lbs
    weight|6350.29318|stone,stone|stone,stones|stones
    volume|0.001|millilitre,millilitres|millilitre,millilitres|ml,milliliter,milliliters
    volume|0.01|centilitre,centilitres|centilitre,centilitres|cl,centiliter,centiliters
    volume|0.1|decilitre,decilitres|décilitre,décilitres|dl,deciliter,deciliters
    volume|1|litre,litres|litre,litres|l,liter,liters
    volume|3.785411784|US gallon,US gallons|gallon américain,gallons américains|gallon,gallons,gallon americain
    volume|0.473176473|US pint,US pints|pinte américaine,pintes américaines|pint,pints,pinte,pintes
    volume|0.2365882365|cup,cups|tasse,tasses|
    volume|0.01478676478125|tablespoon,tablespoons|cuillère à soupe,cuillères à soupe|tbsp
    volume|0.00492892159375|teaspoon,teaspoons|cuillère à café,cuillères à café|tsp
    volume|0.0295735295625|fluid ounce,fluid ounces|once liquide,onces liquides|fl oz
    time|1|second,seconds|seconde,secondes|sec,secs
    time|60|minute,minutes|minute,minutes|min,mins
    time|3600|hour,hours|heure,heures|hr,hrs
    time|86400|day,days|jour,jours|
    time|604800|week,weeks|semaine,semaines|
    speed|0.2777777777777778|kilometre per hour,kilometres per hour|kilomètre-heure,kilomètres-heure|km/h,kmh,kph,\
kilometer per hour,kilometers per hour,kilometres a l'heure,kilometres heure,kilometre heure,kilometres par heure
    speed|0.44704|mile per hour,miles per hour|mile à l'heure,miles à l'heure|mph,miles par heure,miles a l'heure
    speed|1|metre per second,metres per second|mètre par seconde,mètres par seconde|m/s,meters per second
    speed|0.5144444444444444|knot,knots|nœud,nœuds|noeud,noeuds
    data|0.001|kilobyte,kilobytes|kilooctet,kilooctets|kb,ko
    data|1|megabyte,megabytes|mégaoctet,mégaoctets|mb,mo,meg,megs
    data|1000|gigabyte,gigabytes|gigaoctet,gigaoctets|gb,go,gig,gigs
    data|1000000|terabyte,terabytes|téraoctet,téraoctets|tb,to,tera
    area|1|square metre,square metres|mètre carré,mètres carrés|m2,square meter,square meters
    area|0.09290304|square foot,square feet|pied carré,pieds carrés|sq ft
    area|10000|hectare,hectares|hectare,hectares|ha
    area|4046.8564224|acre,acres|acre,acres|
    """
    table: dict[str, _Unit] = {}
    for row in rows.strip().splitlines():
        kind, size, names, noms, more = row.strip().split("|")
        one, many = names.split(",")
        un, des = noms.split(",")
        unit = _Unit(kind, Decimal(size), (one, many), (un, des))
        for name in (one, many, un, des, *filter(None, more.split(","))):
            table.setdefault(fold(name).casefold(), unit)
    return table


_UNITS = _unit_table()
_DEGREES = {
    "C": r"(?:degrees? |degres? |° ?)?(?:celsius|centigrade|c)",
    "F": r"(?:degrees? |degres? |° ?)?(?:fahrenheit|f)",
    "K": r"(?:degrees? |degres? )?(?:kelvins?|k)",
    "?": r"degrees?|degres?|°",
}
_DEGREE_NAMES = {
    "C": ("degrees Celsius", "degrés Celsius"),
    "F": ("degrees Fahrenheit", "degrés Fahrenheit"),
    "K": ("kelvins", "kelvins"),
}
_A_UNIT = "|".join(re.escape(name) for name in sorted(_UNITS, key=len, reverse=True))
_A_DEGREE = "|".join(_DEGREES[key] for key in "CFK?")
_NUMBER = r"(?:(?:minus|moins) |-)?(?:\d[\d.,]*(?: \d{3})*|an?|une?)"


def _measure(which: int) -> str:
    """Return the pattern of "10 miles" or "5 foot 9" with groups numbered ``which``."""
    inches = rf"(?: (?:and )?(?P<m{which}>\d+)(?: ?(?:inch(?:es)?|in)\b)?)?"
    return rf"(?P<n{which}>{_NUMBER}) ?(?P<u{which}>{_A_DEGREE}|{_A_UNIT}){inches}"


_CONVERT = re.compile(
    r"(?:(?:the|my|this|la|le|mon|ma|cette|ce) \w+ (?:says|is|shows|reads|dit|indique|affiche|fait) (?:at |a )?)?"
    rf"(?:convert |convertis |convertir |what(?:'s| is|s) |how (?:much|hot|cold|long|far|heavy|many|tall|big|"
    rf"fast) (?:is |are )|"
    rf"combien (?:font|fait|valent) |c'est combien )?{_measure(1)},? "
    rf"(?:(?:is |are |makes? |(?:what(?:'s| is)|how much is) (?:that|it) |(?:c'est|ca fait) combien )?"
    rf"(?:in|to|into|as|en) |(?:ca )?(?:fait|font|donne|c'est) combien (?:de |d'|en )?|= )"
    rf"(?P<t1>{_A_DEGREE}|{_A_UNIT})(?: (?:ca fait combien|c'est combien))?"
    rf"|how many (?P<t2>{_A_UNIT}|{_A_DEGREE})(?: (?:is|are|in|to|make|does|do|equals?|there|make up)){{1,3}} "
    rf"{_measure(2)}"
    rf"(?: (?:make|have|has|equal))?"
    rf"|combien (?:de |d')(?P<t3>{_A_UNIT}) (?:dans|font|fait|pour|il y a dans|y a[- ]t[- ]il dans) " + _measure(3)
)


def _degree(name: str) -> str:
    return next((key for key in "CFK?" if re.fullmatch(_DEGREES[key], name)), "")


def _units(asked: _Asked) -> Answer | None:
    said = in_digits(asked.text.replace("' ", " ").replace("’", "'"))
    said = re.sub(r"(?<=\d)'(?=\d)", " foot ", said)
    # An oven is set to "three fifty".
    said = re.sub(r"(?<![\d.,])([1-9]) (\d0) (?=(?:degrees? )?(?:fahrenheit|f)\b)", r"\1\2 ", said)
    found = _CONVERT.fullmatch(re.sub(r" (?:chez nous|over here)$", "", said))
    if found is None:
        return None
    which = "1" if found["n1"] else "2" if found["n2"] else "3"
    number, source, more = found[f"n{which}"], found[f"u{which}"], found[f"m{which}"]
    target, french = found[f"t{which}"], asked.french
    value = Decimal(1) if number in {"a", "an", "un", "une"} else _read(number, french)
    if value is None:
        return None
    if _degree(source) or _degree(target):
        return _temperature(value, _degree(source), _degree(target), french)
    first, second = _UNITS[source], _UNITS[target]
    if first.kind != second.kind or first is second:
        return None
    small = first is _UNITS["foot"] and more
    metres = value * first.size + (Decimal(more) * _UNITS["inch"].size if small else 0)
    names = [(unit.noms if french else unit.names) for unit in (first, second)]
    before = f"{_write(value, french)} {names[0][abs(value) != 1]}"
    if small:
        inches = _UNITS["inch"].noms if french else _UNITS["inch"].names
        before += f" {more} {inches[more != '1']}"
    elif more:
        return None
    result = _rounded(metres / second.size)
    after = f"{_write(result, french)} {names[1][abs(result) != 1]}"
    return Answer(f"{before}, ça fait {after}." if french else f"{before} is {after}.", french=french)


def _temperature(value: Decimal, source: str, target: str, french: bool) -> Answer | None:
    if french and source == "F" and target == "?":
        target = "C"  # "en degrés" alone is Celsius to someone who speaks French
    if not source or not target or target == "?" or source == target:
        return None
    if source == "?":
        source = "F" if target == "C" else "C"
    kelvin = {
        "C": value + Decimal("273.15"),
        "F": (value + Decimal("459.67")) * 5 / 9,
        "K": value,
    }[source]
    if kelvin < 0:
        return None
    result = {
        "C": kelvin - Decimal("273.15"),
        "F": kelvin * 9 / 5 - Decimal("459.67"),
        "K": kelvin,
    }[target].quantize(Decimal("0.1"))
    before = f"{_write(value, french)} {_DEGREE_NAMES[source][french]}"
    after = f"{_write(result, french)} {_DEGREE_NAMES[target][french]}"
    return Answer(f"{before}, ça fait {after}." if french else f"{before} is {after}.", french=french)


def _rounded(value: Decimal) -> Decimal:
    """Round to four digits that count, but never away the digits before the point."""
    if value == value.to_integral_value():
        return value
    places = max(4 - value.adjusted() - 1, 0)
    return value.quantize(Decimal(1).scaleb(-places))


# --- sums ------------------------------------------------------------------------------------------------------------

_MONEY = r"(?:euros?|dollars?|bucks|quid|pounds?|francs?|yens?|livres?|centimes|cents|€|\$|£)"
_MONEY_NAMES = {"€": "euros", "$": "dollars", "£": "pounds", "bucks": "dollars", "quid": "pounds"}
_ASKS = re.compile(
    r"^(?:what(?:'s| is|s| are| does| do)?(?: the (?:answer (?:to|of)|result of|value of))?|how much(?: is| are|"
    r" does| do)?|"
    r"calculate|compute|work out|combien (?:font|fait|ca fait|est[- ]ce que (?:font|ca fait))|c'est combien|"
    r"ca fait combien|c'est quoi|calcule(?:[- ]moi)?|quel est le (?:resultat|total) de|combien)\s+"
)
_ASKS_LAST = re.compile(
    r"\s*,?\s*(?:equals?(?: what)?|is(?: what| how much)?|makes?(?: what)?|=|(?:ca |cela )?(?:fait|font|"
    r"donne)(?: combien)?|"
    r"c'est combien|egale?(?: combien)?|come to|en tout|in total|altogether)$"
)
_LIST = re.compile(
    r"(?:add(?: up| together)?|sum(?: up)?|(?:the )?(?P<kind>sum|total|average|mean) of|additionne|ajoute|(?:la )?"
    r"(?P<genre>somme|moyenne) (?:de|des|entre)) (?P<items>\d[\d., ]*(?:(?:and|et|plus) \d[\d., ]*)*)(?: "
    r"together| ensemble)?"
)
_SPLIT = re.compile(
    rf"(?:split|divide|share|partage|divise|repartis) (?:a bill of |the bill of |une addition de )?(?P<sum>\d[\d., ]*?)"
    rf"(?: ?(?P<money>{_MONEY}))? (?:between|among|by|into|for|entre|par|en|pour) (?P<count>\d+)"
    r"(?: of us)? ?(?P<people>people|persons?|friends|ways|personnes|amis|gens|parts)?"
)
_SHARE = re.compile(
    r"(?:what (?:percent(?:age)?|percent) (?:is|of) (?P<a>[\d.,]+) (?:of|out of|is) (?P<b>[\d.,]+))"
    r"|(?P<c>[\d.,]+) is what (?:percent(?:age)?) of (?P<d>[\d.,]+)"
    r"|(?:quel pourcentage (?:represente|represente nt|fait) |quel pourcentage est )?(?P<e>[\d.,]+) (?:sur|de) "
    r"(?P<f>[\d.,]+)(?: (?:ca fait |c'est )?(?:quel pourcentage|combien (?:de|en) (?:pour cent|pourcentage)))"
)
_TOKENS = re.compile(r"\s*(\d[\d.,]*|\*\*|[-+*/^()%]|sqrt)")
_SAID_SIGNS = (
    (rf"(?<=\d) ?{_MONEY}\b|[€$£]", " "),
    (r"(?:percent|per cent|pour cent|pourcents?)", "%"),
    # "80 with 20 percent off", "250 plus 20 percent VAT", "a 15 percent tip on 60".
    (r"(?:with|less|at|avec|et) (?:an? |une? )?(?:discount of |remise de |reduction de )?([\d.,]+) ?% ?"
     r"(?:off|discount|de remise|de reduction|de moins|less)", r" - \1 %"),
    (r"^(?:an? |une? )?([\d.,]+) ?% ?(?:tip|vat|tax|discount|pourboire|de pourboire|tva|de tva|remise|de remise) "
     r"(?:on|of|sur|de) ", r"\1 % * "),
    (r"(?<=%) (?:vat|tax|sales tax|tip|service|interest|tva|de tva|de pourboire|more|en plus)\b", ""),
    (r"(?:ht|hors taxe|hors tva|without vat)\b.*?(?:ttc|with vat) (?:a|at) ([\d.,]+) ?%", r" + \1 %"),
    (r"(?<=%) ?(?:of|de|d'|du|des|on|sur) ", " * "),
    (r"(?:the )?square root of |(?:la )?racine carree (?:de |d')", " sqrt "),
    (r"(?:half of|half|(?:la )?moitie de) (?=\d)", " 0.5 * "),
    (r"(?:an? |one )?(?:quarter|fourth) of (?=\d)|(?:le |un )?quart de (?=\d)", " 0.25 * "),
    (r"(?:an? |one )?third of ([\d.,]+)|(?:le |un )?tiers de ([\d.,]+)", r" \1\2 / 3"),
    (r"(?:twice|double(?: of)?|(?:le )?double de) (?=\d)", " 2 * "),
    (r"(?<=\d) ?(?:squared|au carre)", " ^ 2"),
    (r"(?<=\d) ?(?:cubed|au cube)", " ^ 3"),
    (r"(?:to the (?:power of )?|raised to (?:the )?|(?:a la )?puissance )(\d+)(?:st|nd|rd|th)?(?: power)?", r" ^ \1"),
    (r"(?:multiplied by|times|multiplie par|fois|×|\bx\b|(?<=\d)x(?=\d))", " * "),
    (r"^(?:divide|divise) ([\d.,]+) (?:by|par) ", r"\1 / "),
    (r"^(?:multiply|multiplie) ([\d.,]+) (?:by|par) ", r"\1 * "),
    (r"(?:divided by|over|divise par|÷)", " / "),
    (r"\b(?:plus|added to)\b", " + "),
    (r"\b(?:minus|moins|take away|less)\b", " - "),
    (r"−|–", "-"),
    (r"\bone\b|\bun\b|\bune\b", "1"),
)  # fmt: skip


_SIGNS = {"**": "^"}


class _NoSumError(ValueError):
    """The text is no sum."""


def _read(text: str, french: bool) -> Decimal | None:
    """Read a number as people write it in English or French; ``None`` if it has too many digits."""
    said = re.sub(r"^(?:minus|moins) ", "-", text).replace(" ", "").strip(",").rstrip(".")
    if said.count(",") == 1 and "." not in said:
        whole, _, rest = said.partition(",")
        # "1,250" has thousands in English, "3,5" is three and a half everywhere.
        said = whole + rest if len(rest) == 3 and not french and whole.lstrip("-") != "0" else f"{whole}.{rest}"
    said = said.replace(",", "")
    if len(said) > _MAX_DIGITS or not re.fullmatch(r"-?\d+(?:\.\d+)?", said):
        return None
    return Decimal(said)


def _write(value: Decimal, french: bool, *, cents: bool = False) -> str:
    """Write a number as people read it: "1,234.5" in English, "1 234,5" in French."""
    if cents and value != value.to_integral_value():
        text = f"{value.quantize(Decimal('0.01')):,.2f}"
    else:
        text = f"{value.normalize():,f}"
        if "." in text:
            text = text.rstrip("0").rstrip(".")
    return text.replace(",", "\u202f").replace(".", ",") if french else text


class _Reader:
    """Reads a sum by the usual rules: brackets, then powers and roots, then times and divided, then plus and minus."""

    def __init__(self, text: str, french: bool) -> None:
        """Split ``text`` into numbers and signs."""
        self.items: list[Decimal | str] = []
        self.signs, at = 0, 0
        while at < len(text.rstrip()):
            found = _TOKENS.match(text, at)
            if found is None or len(self.items) > 60:
                raise _NoSumError
            piece, at = found[1], found.end()
            if piece[0].isdigit():
                value = _read(piece, french)
                if value is None:
                    raise _NoSumError
                self.items.append(value)
            else:
                self.items.append(_SIGNS.get(piece, piece))
                self.signs += piece not in "()"
        self.at = 0

    def _peek(self) -> Decimal | str | None:
        return self.items[self.at] if self.at < len(self.items) else None

    def _take(self) -> Decimal | str | None:
        item = self._peek()
        self.at += 1
        return item

    def value(self) -> Decimal:
        """Return the result of the whole sum."""
        result = self._sum()
        if self._peek() is not None:
            raise _NoSumError
        return result

    def _sum(self) -> Decimal:
        left = self._product()
        while (sign := self._peek()) in ("+", "-"):
            self._take()
            before = self.at
            right = self._product()
            # "80 - 20 %" takes off a fifth of 80, as every pocket calculator does.
            if self.items[self.at - 1] == "%" and self.at - before == 2:
                right *= left
            left = left + right if sign == "+" else left - right
        return left

    def _product(self) -> Decimal:
        left = self._power()
        while (sign := self._peek()) in ("*", "/"):
            self._take()
            right = self._power()
            left = left * right if sign == "*" else left / right
        return left

    def _power(self) -> Decimal:
        base = self._one()
        if self._peek() == "^":
            self._take()
            power = self._power()
            if abs(power) > _MAX_POWER or power != power.to_integral_value():
                raise _NoSumError
            return Decimal(base ** int(power))
        return base

    def _one(self) -> Decimal:
        item = self._take()
        if item == "-":
            return -self._one()
        if item == "sqrt":
            value = self._one()
            if value < 0:
                raise _NoSumError
            return value.sqrt()
        if item == "(":
            value = self._sum()
            if self._take() != ")":
                raise _NoSumError
        elif isinstance(item, Decimal):
            value = item
        else:
            raise _NoSumError
        if self._peek() == "%":
            self._take()
            value /= 100
        return value


_HEADS = r"(?:people|of us|persons?|friends|personnes|amis)"
_BILL = re.compile(
    rf"(?:(?:(?:the|our|my) )?(?:bill|total|check|meal|dinner|lunch) ?(?:'?s|is|was|comes to|came to|adds up to) "
    rf"(?P<a>\d[\d.,]*) ?(?P<m1>{_MONEY})?|(?:l'addition|la note|le total|le repas|le resto|ca) (?:fait|est de|"
    rf"fait en tout|"
    rf"etait de) (?P<b>\d[\d.,]*) ?(?P<m2>{_MONEY})?)"
)
_HOW_MANY = re.compile(
    rf"(?:there(?:'?s| is| are|'re) |we(?:'re| are) |for |with |(?:split|divided|shared) (?:between |by |among )?)"
    rf"(?P<a>\d+)(?: {_HEADS}| ways)?|(?:on est|nous sommes|"
    rf"on etait) (?:a )?"
    r"(?P<b>\d+)|(?:a|pour) (?P<c>\d+)(?: personnes)?"
)
_EACH = re.compile(
    r"\b(?:how much (?:is that |is it |do we |does (?:everyone|everybody|each person|each) )?(?:each|per person|"
    r"per head|pay|owe)"
    r"(?: each)?|what(?:'s| is) (?:that|it) (?:each|per person)|what (?:does|do) (?:everyone|everybody|we each|"
    r"each person|we) "
    r"(?:pay|owe)(?: each)?|(?:ca fait |c'est |on doit |on paie )?combien (?:chacun|par personne|par tete|"
    r"on doit chacun|"
    r"chacun doit)|combien chacun)$"
)


def _spoken_price(said: str) -> str:
    """Write "86 50", as people say a price, as "86.50"."""
    return re.sub(rf"(?<![\d.,])(\d{{1,3}}) (\d{{2}})(?![\d.,]| ?(?:{_HEADS}|ways|{_MONEY}))", r"\1.\2", said)


def _bill(asked: _Asked) -> Answer | None:
    """Share a bill: "the bill is 86 dollars and there's four of us, how much each"."""
    said = _spoken_price(in_digits(asked.plain))
    each, bill = _EACH.search(said), _BILL.search(said)
    if each is None or bill is None:
        return None
    rest = f"{said[: bill.start()]} | {said[bill.end() : each.start()]}"
    heads = _HOW_MANY.search(rest)
    # Everything has to be understood, or the sum may be about something else.
    if heads is None or re.sub(r"\b(?:and|et|so|so then|then|alors|donc)\b|[| ]", "", rest.replace(heads[0], "", 1)):
        return None
    total = _read(bill["a"] or bill["b"], asked.french)
    count = int(heads["a"] or heads["b"] or heads["c"])
    if total is None or not 2 <= count <= 1000:
        return None
    share = (total / count).quantize(Decimal("0.01"), ROUND_HALF_UP)
    if share == share.to_integral_value():
        share = share.to_integral_value()
    money = bill["m1"] or bill["m2"] or ""
    money = f" {_MONEY_NAMES.get(money, money)}" if money else ""
    whole, part = (_write_money(amount, asked.french) for amount in (total, share))
    if asked.french:
        return Answer(f"{whole}{money} à {count}, ça fait {part}{money} chacun.", french=True)
    return Answer(f"{whole}{money} between {count} is {part}{money} each.")


def _write_money(amount: Decimal, french: bool) -> str:
    """Write 21.5 as "21.50" and 30 as "30"."""
    if amount == amount.to_integral_value():
        return _write(amount, french)
    whole, _, cents = f"{amount:.2f}".partition(".")
    return f"{_write(Decimal(whole), french)}{',' if french else '.'}{cents}"


def _sum(asked: _Asked) -> Answer | None:
    french = asked.french
    said = in_digits(asked.text)
    if found := _several(said, french):
        return found
    wanted = _ASKS.search(said) is not None or _ASKS_LAST.search(said) is not None
    said = _ASKS_LAST.sub("", _ASKS.sub("", said, count=1)).strip(" ,")
    money = re.search(_MONEY, said)
    for pattern, sign in _SAID_SIGNS:
        said = re.sub(pattern, sign, said)
    try:
        reader = _Reader(re.sub(r"\s+", " ", said).strip(" ,"), french)
        with localcontext() as context:
            context.prec = 30
            result = reader.value() if reader.signs else None
    except _NoSumError:
        return None
    except (DivisionByZero, ZeroDivisionError, InvalidOperation):
        zero = "On ne peut pas diviser par zéro." if french else "Nothing can be divided by zero."
        return Answer(zero, french=french)
    # "1/2" and "2026-12-29" are read as dates and fractions; they are sums only when somebody asks for the result.
    wanted = wanted or re.search(r"[a-z%×*^]| [-/] |\+", asked.text) is not None
    if result is None or not wanted or abs(result) >= Decimal(10) ** 15:
        return None
    return _say(result, french, money[0] if money else "", _show(reader.items, french))


def _show(items: list[Decimal | str], french: bool) -> str:
    """Write the sum as it was understood."""
    signs = {"*": "×", "/": "÷", "-": "−", "sqrt": "√", "^": "^"}
    text = " ".join(_write(item, french) if isinstance(item, Decimal) else signs.get(item, item) for item in items)
    return text.replace(" %", "%").replace("( ", "(").replace(" )", ")").replace("√ ", "√").replace(" ^ ", "^")


def _say(result: Decimal, french: bool, money: str, shown: str, after: str = "") -> Answer:
    exact = result.quantize(Decimal("0.0001")) if result != result.to_integral_value() else result
    about = "" if abs(result - exact) < Decimal("1e-12") else ("environ " if french else "about ")
    number = _write(exact, french, cents=bool(money))
    unit = f" {_MONEY_NAMES.get(money, money)}" if money else ""
    if money and about and abs(result - result.quantize(Decimal("0.01"))) < Decimal("0.005"):
        about = ""
    text = f"Ça fait {about}{number}{unit}{after}." if french else f"That is {about}{number}{unit}{after}."
    return Answer(text, f"{shown} = {number}", french)


def _several(said: str, french: bool) -> Answer | None:
    """Add up a list, take its average, share a bill, or say what percentage one number is of another."""
    said = _ASKS.sub("", said, count=1) if not said.startswith("what perc") else said
    if found := _LIST.fullmatch(said):
        parts = re.split(r"\s*,\s+|\s+(?:and|et|plus)\s+|\s*,\s*(?:and|et)\s+", found["items"].strip(" ,"))
        numbers = [_read(part, french) for part in parts if part]
        if len(numbers) < 2 or any(number is None for number in numbers):
            return None
        values = [number for number in numbers if number is not None]
        total = sum(values, Decimal(0))
        if (found["kind"] or found["genre"]) in {"average", "mean", "moyenne"}:
            shown = f"({' + '.join(_write(v, french) for v in values)}) ÷ {len(values)}"
            return _say(total / len(values), french, "", shown)
        return _say(total, french, "", " + ".join(_write(v, french) for v in values))
    if (found := _SPLIT.fullmatch(said)) and (found["people"] or found["money"]):
        amount, count = _read(found["sum"], french), int(found["count"])
        if amount is None or not 0 < count < 10_000:
            return None
        each = " par personne" if french else " each"
        return _say(amount / count, french, found["money"] or "", f"{_write(amount, french)} ÷ {count}", each)
    if found := _SHARE.fullmatch(said):
        pair = [part for part in found.groups() if part]
        part, whole = (_read(text, french) for text in pair)
        if part is None or not whole:
            return None
        percent = _rounded(part / whole * 100)
        text = _write(percent, french)
        return Answer(f"Ça fait {text} pour cent." if french else f"That is {text} percent.",
                      f"{_write(part, french)} ÷ {_write(whole, french)} = {text}%", french)  # fmt: skip
    return None
