"""Job: "every Friday at 4, make the weekly report from these three files".

The first run is the recording: it builds the report from the files of now and remembers them by the pattern of their
names, so that "sales 2026-12-18.csv" becomes "sales, with the newest date". Later runs take the files of that week. A
file that is missing or was used before is reported; an old one never takes its place.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

from openskydive.agent import Result
from openskydive.jobs import tabular
from openskydive.jobs.base import Job, JobError, digest, write_whole
from openskydive.jobs.reading import inside
from openskydive.state import clean, words

log = logging.getLogger(__name__)

KINDS = ("csv", "xlsx")
MAX_FILES = 10
MAX_ROWS = 50_000
_NUMBERS = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6}
# Dates in file names, and "week 51" or "W51". A date without separators must look like one of this century.
_DATED = re.compile(
    r"\d{4}[-_.]\d{1,2}[-_.]\d{1,2}|\d{1,2}[-_.]\d{1,2}[-_.]\d{4}|(?<!\d)20\d{6}(?!\d)|"
    r"(?<![a-z])(?:week|kw|w|semaine|s)[ _-]?\d{1,2}(?!\d)",
    re.IGNORECASE,
)
_ID = re.compile(r"\b(?:id|no|nr|number|code|zip|postcode|phone|year|week|numéro)\b", re.IGNORECASE)


@dataclass
class Source:
    """One of the files: its folder, the pattern of its name, how its numbers are written, and what was used last."""

    folder: Path
    pattern: str
    shown: str
    point: tabular.Point
    used: str = ""
    used_name: str = ""

    def files(self) -> list[Path]:
        """Return the files that have the pattern, newest first."""
        name = re.compile(self.pattern, re.IGNORECASE)
        found = [p for p in self.folder.iterdir() if p.is_file() and name.fullmatch(p.name)]
        return sorted(found, key=lambda p: (_week_of(p), p.stat().st_mtime), reverse=True)


@dataclass(frozen=True)
class Totals:
    """What one file adds to the report."""

    name: str
    rows: list[list[Any]]
    names: list[str]
    sums: dict[str, Decimal]


def _store(job: Job) -> Path:
    return job.world.data / "reports.json"


def load(path: Path) -> dict[str, list[Source]]:
    """Return the saved reports by name; a damaged file counts as none, and the log says so."""
    try:
        read = json.loads(path.read_text(encoding="utf-8"))
        return {
            str(name): [Source(Path(s["folder"]), s["pattern"], s["shown"], s["point"], s["used"], s["used_name"])
                        for s in sources]
            for name, sources in read.items()
        }  # fmt: skip
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        log.warning("the saved reports could not be read")
        return {}


def save(path: Path, reports: dict[str, list[Source]]) -> None:
    """Write the saved reports."""
    shown = {name: [{**vars(s), "folder": str(s.folder)} for s in sources] for name, sources in reports.items()}
    write_whole(path, json.dumps(shown, ensure_ascii=False, indent=1))


def names(data: Path) -> list[str]:
    """Return the names of the saved reports."""
    return list(load(data / "reports.json"))


def report_name(goal: str) -> str:
    """Return how the report is called in the request, such as "weekly report"."""
    found = re.search(
        r"\b(?:make|build|create|prepare|run|do)\s+(?:the\s+|my\s+|a\s+)?((?:[\w-]+ ){0,3}?report)\b", goal, re.I
    )
    return found[1].casefold() if found else "weekly report"


def when_said(goal: str) -> str:
    """Return the words about the time, such as "every Friday at 4 pm"; an hour of 1 to 7 means the afternoon."""
    found = re.search(r"\bevery\s+[\w ,]+?\s+at\s+(\d{1,2})(?::(\d{2}))?\s*([ap]\.?m\.?)?(?!\w)", goal, re.IGNORECASE)
    if not found:
        return ""
    if found[3] or found[2] or not 1 <= int(found[1]) <= 7:
        return found[0].strip()
    return f"{found[0].strip()} pm"


def setup(job: Job) -> Result:
    """Build the report once from the files of now, test it on older ones, and save it with its schedule."""
    name, when = report_name(job.goal), when_said(job.goal)
    paths = _chosen(job)
    sources = [_source(job, path) for path in paths]
    job.tell("Building the report once")
    parts = [_totals(path, source.point) for path, source in zip(paths, sources, strict=True)]
    older = [next((p for p in s.files() if _week_of(p) < _week_of(path) and p != path), None)
             for s, path in zip(sources, paths, strict=True)]  # fmt: skip
    if all(older):
        tested = [_totals(p, s.point) for p, s in zip(older, sources, strict=True) if p]
        same = all(set(a.sums) == set(b.sums) for a, b in zip(parts, tested, strict=True))
        job.check("it also works on the files of an earlier week", same)
    else:
        job.note("There were no files of an earlier week to test it with.")
    target = job.output(f"{name.capitalize()} {job.world.now():%Y-%m-%d}", "xlsx")
    job.changing()
    write(target, name, parts, job.world.now())
    _verify(job, target, paths, sources)
    for source, path in zip(sources, paths, strict=True):
        source.used, source.used_name = digest(path), path.name
    job.world.open_file(target)
    listed = "; ".join(s.shown for s in sources)
    question = f"Save this as the {name}{f' and offer it {when}' if when else ''}? It takes the newest {listed}"
    if not all(ok for _, ok in job.checks) or not job.approve(question, "it will use new files each time"):
        return job.done(f"The report is in {target.name}. I saved no schedule.")
    reports = load(_store(job))
    reports[name] = sources
    save(_store(job), reports)
    planned = ""
    if when:
        try:
            planned = job.world.schedule(f"make the {name}", when)
        except ValueError as exc:
            job.note(f"The report is saved, but not its schedule: {exc}.")
            job.check("the schedule was saved", ok=False)
    more = f" I will ask you {planned} whether to make it." if planned else f' Say "make the {name}" to make it again.'
    return job.done(f"The first {name} is in {target.name}.{more}", [f"Uses: {s.shown}" for s in sources])


def make(job: Job) -> Result:
    """Build a saved report from the files that are new since the last time."""
    reports = load(_store(job))
    name = report_name(job.goal)
    if name not in reports:
        raise JobError(f"I know no {name}")
    sources = reports[name]
    paths, missing = list[Path](), list[str]()
    for source in sources:
        found = source.files() if source.folder.is_dir() else []
        newest = found[0] if found else None
        if newest is None or not inside(job, newest):
            missing.append(f"{source.shown} is missing")
        elif digest(newest) == source.used:
            missing.append(f"{source.shown}: the newest is still {newest.name} from the last report")
        elif source.used_name and _week_of(newest) < _week_of(Path(source.used_name)):
            missing.append(f"{source.shown}: the newest is older than the one in the last report")
        elif _age(newest, job.world.now()) > 8:
            missing.append(f"{source.shown}: the newest, {newest.name}, is more than a week old")
        else:
            paths.append(newest)
    if missing:
        raise JobError(f"I made no {name}, because {len(missing)} of {len(sources)} files are not there: "
                       f"{'; '.join(missing)}")  # fmt: skip
    job.tell(f"Reading {len(paths)} files")
    parts = [_totals(path, source.point) for path, source in zip(paths, sources, strict=True)]
    target = job.output(f"{name.capitalize()} {job.world.now():%Y-%m-%d}", "xlsx")
    job.changing()
    write(target, name, parts, job.world.now())
    if _verify(job, target, paths, sources):
        for source, path in zip(sources, paths, strict=True):
            source.used, source.used_name = digest(path), path.name
        save(_store(job), reports)
    job.world.open_file(target)
    lines = [f"{p.name}: {len(p.rows)} rows" for p in parts]
    return job.done(f"The {name} is in {target.name}.", lines)


def _chosen(job: Job) -> list[Path]:
    """Return the files selected in File Explorer, as many as the request says."""
    said = re.search(r"\bthese (\w+) (?:files|spreadsheets|sheets)\b", job.goal, re.IGNORECASE)
    wanted = _NUMBERS.get(said[1].casefold()) if said else None
    count = str(wanted) if wanted else "the"
    for number in range(3):
        try:
            marked = job.world.windows.selected_files()
        except OSError:
            marked = []
        paths = [p for p in marked if p.suffix.lower().lstrip(".") in KINDS and inside(job, p)]
        if paths and len(paths) <= MAX_FILES and (wanted is None or len(paths) == wanted):
            return sorted(paths, key=lambda p: p.name.casefold())
        again = "" if number == 0 else f" I see {len(paths)} now ({number})."
        job.ask(f"Select {count} CSV or Excel files for the report in File Explorer, then say done.{again}")
    raise JobError("I still do not see the files for the report, so I saved nothing")


def _source(job: Job, path: Path) -> Source:
    """Turn a file into the pattern of its name and find out how it writes its numbers."""
    names_, rows = _table(path)
    texts = [v for row in rows for v in row if isinstance(v, str)]
    numbers = [t for t in texts if tabular._digits(t) and not tabular.readings(t)]
    point = tabular.decimal_point(numbers)
    if point is None:
        example = next(t for t in numbers if re.search(r"[.,]\d{3}$", t.strip()))
        points: list[tabular.Point] = [".", ","]
        shown = [tabular.money(tabular.read_amount(example, p) or Decimal()) for p in points]
        point = points[job.choose(f"How much is {clean(example, 20)} in {path.name}?", shown)]
    pieces = _DATED.split(path.stem)
    found = _DATED.findall(path.stem)
    pattern, label = re.escape(pieces[0]), pieces[0]
    for piece, date in zip(pieces[1:], found, strict=True):
        # The same way of writing the date, with any digits.
        pattern += re.sub(r"\d+", lambda _m: r"\d+", re.sub(r"([.\- ])", r"\\\1", date)) + re.escape(piece)
        label += f"(date){piece}"
    if not found:
        job.note(f"{path.name} has no date in its name, so I tell a new one by its content.")
    return Source(path.parent, pattern + re.escape(path.suffix), f"{label}{path.suffix}", point)


def _week_of(path: Path) -> int:
    """Return a number that grows with the date in a file name; 0 without one."""
    found = _DATED.search(path.stem)
    if found is None:
        return 0
    text = found[0].replace("_", "-").replace(".", "-")
    if re.fullmatch(r"20\d{6}", text):
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    day = tabular.read_date(text, "dmy")
    if day:
        return day.toordinal()
    week = re.search(r"\d+$", text)
    # Weeks carry no year; the time of the file puts week 1 after week 52.
    year = dt.date.fromtimestamp(path.stat().st_mtime).year if path.is_file() else 0
    return (year * 53 + int(week[0])) if week else 0


def _age(path: Path, now: dt.datetime) -> float:
    return (now.timestamp() - path.stat().st_mtime) / 86_400


def _table(path: Path) -> tuple[list[str], list[list[Any]]]:
    try:
        if path.suffix.lower() == ".csv":
            grid: list[list[Any]] = [list(r) for r in tabular.read_csv(path).rows]
        else:
            import openpyxl  # noqa: PLC0415 - loading it takes a moment that other jobs do not need

            book = openpyxl.load_workbook(path, read_only=True, data_only=True)
            try:
                grid = [list(r) for r in book.worksheets[0].iter_rows(values_only=True)]
            finally:
                book.close()
        top = tabular.header_row(grid)
    except Exception as exc:
        if isinstance(exc, OSError | ValueError | KeyError):
            raise JobError(f"I could not read {path.name}: {exc}") from exc
        raise
    rows = [r for r in grid[top + 1 :] if any(v is not None and str(v).strip() for v in r)]
    rows = [r for r in rows if not any(words(str(v or "")) & {"total", "totals", "somme"} for v in r)]
    if len(rows) > MAX_ROWS:
        raise JobError(f"{path.name} has more than {MAX_ROWS} rows")
    heads = [str(n if n is not None else f"column {i}").strip() for i, n in enumerate(grid[top], 1)]
    return heads, [[*r, *[None] * (len(heads) - len(r))][: len(heads)] for r in rows]


def _totals(path: Path, point: tabular.Point) -> Totals:
    """Add up every column of a file that holds numbers; numbers that are names, such as an ID, are left out."""
    heads, rows = _table(path)
    sums: dict[str, Decimal] = {}
    for at, head in enumerate(heads):
        cells = [r[at] for r in rows if r[at] is not None and str(r[at]).strip()]
        amounts = [None if tabular.readings(c) else tabular.read_amount(c, point) for c in cells]
        if cells and not _ID.search(re.sub(r"[_-]+", " ", head)) and sum(a is not None for a in amounts) == len(cells):
            sums[head] = sum((a for a in amounts if a is not None), Decimal())
    return Totals(path.name, rows, heads, sums)


def write(path: Path, name: str, parts: Sequence[Totals], now: dt.datetime) -> None:
    """Save the report: a page of totals first, then the rows of each file on a page of its own."""
    import openpyxl  # noqa: PLC0415
    from openpyxl.styles import Font  # noqa: PLC0415

    book = openpyxl.Workbook()
    front = book.active
    front.title = "Summary"
    front.append([name.capitalize(), f"{now:%d %B %Y}"])
    front.append([])
    front.append(["File", "Rows", "Column", "Total"])
    for part in parts:
        for i, (column, total) in enumerate(part.sums.items() or [("(no numbers)", None)]):
            front.append([part.name if i == 0 else None, len(part.rows) if i == 0 else None, _safe(column),
                          float(total) if total is not None else None])  # fmt: skip
            front.cell(front.max_row, 4).number_format = "#,##0.00"
    front["A1"].font = Font(bold=True, size=14)
    for cell in front[3]:
        cell.font = Font(bold=True)
    for letter, width in zip("ABCD", (44, 10, 30, 18), strict=True):
        front.column_dimensions[letter].width = width
    for number, part in enumerate(parts, 1):
        title = re.sub(r"[\[\]:*?/\\']", " ", Path(part.name).stem)[:26].strip()
        page = book.create_sheet(f"{number} {title}")
        page.append([_safe(n) for n in part.names])
        for row in part.rows:
            page.append([_safe(v) for v in row])
        for cell in page[1]:
            cell.font = Font(bold=True)
        page.freeze_panes = "A2"
    book.save(path)


def _safe(value: Any) -> Any:
    """Keep a text from a file a text; Excel would run one that begins with "=" as a formula."""
    return f"'{value}" if isinstance(value, str) and value[:1] in "=+-@" and not tabular._digits(value) else value


def _verify(job: Job, target: Path, paths: Sequence[Path], sources: Sequence[Source]) -> bool:
    """Read the saved report and compare its totals with the files, which are read once more."""
    import openpyxl  # noqa: PLC0415

    front = openpyxl.load_workbook(target)["Summary"]
    listed = [(r[2], r[3]) for r in front.iter_rows(min_row=4, values_only=True) if r[3] is not None]
    expected = [
        (_safe(c), float(t)) for p, s in zip(paths, sources, strict=True) for c, t in _totals(p, s.point).sums.items()
    ]
    return job.check(
        f"the {len(expected)} totals in the report equal those of the {len(paths)} files", listed == expected
    )
