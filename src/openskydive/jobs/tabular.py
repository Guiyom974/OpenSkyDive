"""Reading dates, amounts and headers in tables as people write them, without guessing.

"03/04/2026" is the third of April or the fourth of March, and "1.234" is one thousand or a bit more than one. Each
function here says so instead of picking one: a column gives evidence ("25/04/2026" can only be day first), and without
evidence the job asks or flags the cell.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from openskydive.state import words

Order = Literal["dmy", "mdy"]
Point = Literal[".", ","]

MONTHS: dict[str, int] = {
    name: number
    for number, names in enumerate(
        (
            "january jan janvier janv", "february feb février fevrier févr", "march mar mars", "april apr avril avr",
            "may mai", "june jun juin", "july jul juillet juil", "august aug août aout", "september sep sept septembre",
            "october oct octobre", "november nov novembre", "december dec décembre decembre déc",
        ),
        1,
    )
    for name in names.split()
}  # fmt: skip

_YEAR_FIRST = re.compile(r"(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[T ]\d{1,2}:\d{2}.*)?")
_THREE = re.compile(r"(\d{1,2})[-/. ](\d{1,2})[-/. ](\d{4}|\d{2})(?:[T ]\d{1,2}:\d{2}.*)?")
_DAY_NAME = re.compile(r"(?:\w+,? )?(\d{1,2})(?:st|nd|rd|th|er)?[ .-]+([^\W\d_]+)\.?,?[ -]+(\d{4}|\d{2})")
_NAME_DAY = re.compile(r"(?:\w+, )?([^\W\d_]+)\.? (\d{1,2})(?:st|nd|rd|th)?,? (\d{4})")
_CURRENCY = {
    "€": "EUR", "eur": "EUR", "euro": "EUR", "euros": "EUR", "$": "USD", "usd": "USD", "us$": "USD", "£": "GBP",
    "gbp": "GBP", "chf": "CHF", "zł": "PLN", "pln": "PLN", "¥": "JPY", "jpy": "JPY", "s$": "SGD", "sgd": "SGD",
    "rm": "MYR", "myr": "MYR", "kč": "CZK", "czk": "CZK", "sek": "SEK", "nok": "NOK", "dkk": "DKK", "cad": "CAD",
    "aud": "AUD",
}  # fmt: skip
_NUMBER = re.compile(r"[-+−(]?\s*\d[\d.,'’\s  ]*\)?")


def _year(text: str) -> int:
    number = int(text)
    # Two digits: the usual window, 1970 to 2069.
    return number if len(text) == 4 else number + (1900 if number >= 70 else 2000)


def _date(year: int, month: int, day: int) -> dt.date | None:
    try:
        return dt.date(year, month, day)
    except ValueError:
        return None


def readings(value: object) -> dict[str, dt.date]:
    """Return every date that ``value`` can mean, by order: ``"sure"``, or ``"dmy"`` and ``"mdy"``."""
    if isinstance(value, dt.datetime):
        return {"sure": value.date()}
    if isinstance(value, dt.date):
        return {"sure": value}
    text = " ".join(str(value or "").split())
    found: dt.date | None = None
    if match := _YEAR_FIRST.fullmatch(text):
        found = _date(int(match[1]), int(match[2]), int(match[3]))
    elif match := _DAY_NAME.fullmatch(text):
        found = _date(_year(match[3]), MONTHS.get(match[2].casefold(), 0), int(match[1]))
    elif match := _NAME_DAY.fullmatch(text):
        found = _date(int(match[3]), MONTHS.get(match[1].casefold(), 0), int(match[2]))
    if found is not None:
        return {"sure": found}
    if match := _THREE.fullmatch(text):
        first, second, year = int(match[1]), int(match[2]), _year(match[3])
        both = {"dmy": _date(year, second, first), "mdy": _date(year, first, second)}
        fitting = {order: day for order, day in both.items() if day is not None}
        if len(fitting) == 2 and first == second:
            return {"sure": fitting["dmy"]}
        return fitting
    return {}


def is_ambiguous(value: object) -> bool:
    """Return whether ``value`` can be two different dates, like 03/04/2026."""
    return len(readings(value)) == 2


def date_order(values: Iterable[object]) -> Order | None:
    """Return the order that the unambiguous dates of a column prove; ``None`` without proof or with both orders."""
    proven = {next(iter(found)) for value in values if len(found := readings(value)) == 1}
    orders = proven & {"dmy", "mdy"}
    if orders == {"dmy"}:
        return "dmy"
    return "mdy" if orders == {"mdy"} else None


def read_date(value: object, order: Order | None = None) -> dt.date | None:
    """Return the date, using ``order`` for one that can be read two ways; ``None`` if it stays unclear."""
    found = readings(value)
    if len(found) == 1:
        return next(iter(found.values()))
    return found.get(order) if order else None


def currency(value: object) -> str:
    """Return the currency code written next to a number, or an empty text."""
    text = str(value or "").casefold()
    left = re.sub(r"[\d.,'’\s  ()+−-]+", " ", text).split()
    return next((_CURRENCY[part] for part in left if part in _CURRENCY), "")


def _digits(value: object) -> str | None:
    """Return the number in ``value`` without currency and spaces, or ``None`` if there is anything else in it."""
    text = str(value or "").strip()
    match = _NUMBER.search(text)
    if match is None:
        return None
    around = (text[: match.start()] + " " + text[match.end() :]).casefold().split()
    if any(part not in _CURRENCY for part in around):
        return None
    return re.sub(r"['’\s  ]", "", match[0]).replace("−", "-")


def decimal_point(values: Iterable[object]) -> Point | None:
    """Return the decimal sign that a column proves; ``None`` if every number can be read two ways or they disagree."""
    proven: set[Point] = set()
    unclear = False
    for value in values:
        if isinstance(value, int | float | Decimal):
            continue
        text = (_digits(value) or "").strip("()+-")
        signs = [c for c in text if c in ".,"]
        if not signs:
            continue
        last: Point = "." if signs[-1] == "." else ","
        other: Point = "," if last == "." else "."
        if len(set(signs)) == 2:
            proven.add(last)
        elif len(signs) > 1:
            # 1.234.567: a sign that repeats groups thousands.
            proven.add(other)
        elif len(text) - text.rindex(last) - 1 != 3 or text.split(last)[0] in {"", "0"}:
            proven.add(last)
        else:
            unclear = True
    if len(proven) == 1:
        return proven.pop()
    # Whole numbers only: the decimal sign does not matter.
    return "." if not proven and not unclear else None


def read_amount(value: object, point: Point = ".") -> Decimal | None:
    """Return the number in a cell such as "€ 1.234,50" or "(20.00)", or ``None`` if there is none."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float | Decimal):
        # str() keeps 0.1 as 0.1; Decimal(0.1) would not.
        return Decimal(str(value))
    text = _digits(value)
    if not text:
        return None
    negative = text.startswith("(") or text.startswith("-")
    text = text.strip("()+-").replace("," if point == "." else ".", "").replace(point, ".")
    try:
        amount = Decimal(text)
    except InvalidOperation:
        return None
    return -amount if negative else amount


@dataclass
class Csv:
    """A CSV file as it was written, so that it can be saved in the same way."""

    path: Path
    encoding: str
    delimiter: str
    newline: str
    rows: list[list[str]]

    def text(self) -> str:
        """Return the content of the file for the rows as they are now."""
        out = io.StringIO(newline="")
        csv.writer(out, delimiter=self.delimiter, lineterminator=self.newline).writerows(self.rows)
        return out.getvalue()


def read_csv(path: Path) -> Csv:
    """Read a CSV file, finding out its encoding and delimiter.

    Raises:
        OSError: if it cannot be read.
        ValueError: if it is empty or no table.
    """
    raw = path.read_bytes()
    if not raw.strip():
        raise ValueError("the file is empty")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif raw.startswith(b"\xef\xbb\xbf"):
        encoding = "utf-8-sig"
    else:
        try:
            raw.decode("utf-8")
            encoding = "utf-8"
        except UnicodeDecodeError:
            encoding = "cp1252"
    text = raw.decode(encoding)
    delimiter = _delimiter(text)
    rows = list(csv.reader(io.StringIO(text, newline=""), delimiter=delimiter))
    return Csv(path, encoding, delimiter, "\r\n" if "\r\n" in text else "\n", rows)


def _delimiter(text: str) -> str:
    """Return the sign that splits the first lines into the same number of columns, the most columns first.

    csv.Sniffer takes the comma in "12,50" for the delimiter when a file uses semicolons.
    """
    best, most = ",", 1
    for sign in ";\t|,":
        counts = [len(row) for row in csv.reader(io.StringIO(text[:20_000]), delimiter=sign) if row][:20]
        # The cut at 20,000 characters may have split the last line.
        counts = counts[:-1] if len(text) > 20_000 and len(counts) > 1 else counts
        usual = max(set(counts), key=counts.count) if counts else 0
        if usual > most and counts.count(usual) >= 0.8 * len(counts):
            best, most = sign, usual
    return best


def header_row(rows: Sequence[Sequence[object]]) -> int:
    """Return the index of the row with the column names: the first with only distinct texts and data like it below.

    Raises:
        ValueError: if there is none.
    """
    for number, row in enumerate(rows[:20]):
        names = [str(cell).strip() for cell in row if cell is not None and str(cell).strip()]
        if len(names) < 2 or len({n.casefold() for n in names}) < len(names):
            continue
        if any(readings(name) or _digits(name) for name in names):
            continue
        below = [r for r in rows[number + 1 : number + 6] if any(str(c or "").strip() for c in r)]
        if below and max(sum(1 for c in r if str(c or "").strip()) for r in below) >= max(2, len(names) // 2):
            return number
    raise ValueError("I cannot tell which row holds the column names")


def column(names: Sequence[object], wanted: Iterable[str]) -> list[int]:
    """Return the columns whose name has one of the ``wanted`` words, those with fewer other words first."""
    targets = [words(w) for w in wanted]
    found = []
    for index, name in enumerate(names):
        said = words(re.sub(r"[_.-]+", " ", str(name or "")))
        if any(target and target <= said for target in targets):
            found.append((len(said), index))
    return [index for _, index in sorted(found)]


def month_before(day: dt.date) -> tuple[dt.date, dt.date]:
    """Return the first and the last day of the month before ``day``."""
    last = day.replace(day=1) - dt.timedelta(days=1)
    return last.replace(day=1), last


def money(amount: Decimal, code: str = "") -> str:
    """Return an amount for people: two decimals and thousands separated."""
    return f"{amount:,.2f}{f' {code}' if code else ''}"
