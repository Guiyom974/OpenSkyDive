"""Job: "clean up this spreadsheet: remove duplicates, fix the dates, sort by client".

The new content is written to a second file, read back and compared with the old rows. Only then does it take the place
of the original, of which a backup stays next to it. Whatever this code would lose or break, such as charts or formulas
that point at single rows, is found first, and then the file is left alone.
"""

from __future__ import annotations

import copy
import datetime as dt
import re
import unicodedata
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openskydive.agent import Result
from openskydive.jobs import tabular
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import candidates, choose_file, front_file, inside, selected
from openskydive.state import clean, words

KINDS = ("xlsx", "xlsm", "csv")
DATE_FORMAT = "yyyy-mm-dd"
MAX_ROWS = 200_000
MAX_ZIP_ENTRIES = 1000
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
# Parts of a workbook that openpyxl does not write back.
_LOST = {
    "xl/charts/": "charts", "xl/pivotTables/": "pivot tables", "xl/media/": "pictures", "xl/slicers/": "slicers",
    "xl/embeddings/": "embedded files", "xl/ctrlProps/": "form controls", "xl/diagrams/": "diagrams",
    "xl/threadedComments/": "comment threads",
}  # fmt: skip


@dataclass
class Row:
    """One row of data: what is compared and sorted, and where it stood."""

    number: int
    values: list[Any]
    cells: list[Any] = field(default_factory=list)


@dataclass(frozen=True)
class Wish:
    """What the request asks for."""

    duplicates: bool
    dates: bool
    sort: str


def understand(goal: str) -> Wish:
    """Read which of the three things are wanted; "clean up" alone means duplicates and dates."""
    text = goal.casefold()
    duplicates = bool(re.search(r"duplicat|double|doublon", text))
    dates = bool(re.search(r"\bdates?\b", text))
    found = re.search(
        r"(?:sort|order|trie\w*)\b.*?\b(?:by|on|par)\s+(?:the\s+|le\s+|la\s+)?([\w ]+?)(?:\s+(?:and|et)\b|[,.;]|$)",
        text,
    )
    if not (duplicates or dates or found):
        duplicates = dates = True
    return Wish(duplicates, dates, found[1].strip() if found else "")


def run(job: Job) -> Result:
    """Remove duplicate rows, unify the dates and sort, after a backup."""
    wish = understand(job.goal)
    path = job.once("file", lambda: _pick(job))
    if path is None:
        path = choose_file(job, candidates(job, (), KINDS), "Which spreadsheet do you mean?")
    if not inside(job, path):
        raise JobError(f"{path.name} is outside your folders, so I left it alone")
    _wait_until_closed(job, path)
    job.tell(f"Reading {path.name}")
    try:
        sheet: _Csv | _Xlsx = _Csv(path) if path.suffix.lower() == ".csv" else _Xlsx(job, path)
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        raise JobError(f"I could not read {path.name}: {exc}. Nothing was changed") from exc
    names, rows = sheet.names, sheet.rows
    if len(rows) < 2:
        raise JobError(f"{path.name} has no rows to clean up")
    sort_at = _sort_column(job, names, wish.sort) if wish.sort else None

    orders = {i: tabular.date_order(r.values[i] for r in rows) for i in range(len(names))}
    date_columns = [i for i in range(len(names)) if _holds_dates([r.values[i] for r in rows])]
    copies = _duplicates(rows, set(date_columns)) if wish.duplicates else {}

    stamp = path.stat().st_mtime_ns
    job.changing()
    kept_all = False
    if copies:
        by_number = {r.number: r for r in rows}
        examples = "; ".join(
            f"row {number} is the same as row {first} ({_shown(by_number[number])})"
            for number, first in list(copies.items())[:3]
        )
        question = f"Delete {len(copies)} duplicate rows from {path.name}? {examples}. A backup is kept"
        if job.forbidden("delete") or not job.approve(question, "this deletes rows"):
            job.note(f"You did not want rows deleted, so the {len(copies)} duplicates are still there.")
            copies, kept_all = {}, True
    before = len(rows)
    keep = [r for r in rows if r.number not in copies]

    fixed, unclear = 0, list[str]()
    if wish.dates:
        for at in date_columns:
            for row in keep:
                changed = _fix(row, at)
                fixed += changed
                if not changed and tabular.is_ambiguous(row.values[at]):
                    likely = tabular.read_date(row.values[at], orders[at])
                    hint = f", probably {likely:%d %B %Y}" if likely else ""
                    unclear.append(f"{names[at]} {clean(str(row.values[at]), 20)} (old row {row.number}{hint})")
                    sheet.flag(row, at, f"This date can be read two ways{hint}.")
    if sort_at is not None:
        keep.sort(key=lambda r: _sort_key(r.values[sort_at]))
    if not copies and not fixed and [r.number for r in keep] == [r.number for r in rows] and not unclear:
        return job.done(f"{path.name} was clean already, so I changed nothing.")

    backup = job.backup(path)
    fresh = path.with_name(f".{path.stem}.new{path.suffix}")
    try:
        sheet.save(fresh, keep)
        # Only now: a formula that moved to another row was translated while saving.
        expected = [list(r.values) for r in keep]
        found = sheet.read_back(fresh)
        job.check(
            f"{before} rows before, minus {len(copies)} deleted, are {len(found)} rows now",
            before - len(copies) == len(found),
        )
        job.check("every row arrived whole", [_plain(r) for r in found] == [_plain(r) for r in expected])
        if not all(ok for _, ok in job.checks):
            raise JobError(f"the cleaned file did not match the original rows, so {path.name} is unchanged")
        if path.stat().st_mtime_ns != stamp:
            raise JobError(f"{path.name} was changed by someone else meanwhile, so I left it alone")
        fresh.replace(path)
    except OSError as exc:
        raise JobError(f"I could not save {path.name}, so it is unchanged") from exc
    finally:
        fresh.unlink(missing_ok=True)

    parts = []
    if wish.duplicates and not kept_all:
        parts.append(f"{len(copies)} duplicates deleted")
    if wish.dates:
        parts.append(f"{fixed} dates written as {DATE_FORMAT}")
    if sort_at is not None:
        parts.append(f"sorted by {names[sort_at]}")
    if unclear:
        parts.append(f"{len(unclear)} dates left for you, because they can be read two ways")
    job.note(f"Backup: {backup.name}")
    return job.done(f"{path.name}: {', '.join(parts)}.", [f"Unclear: {text}" for text in unclear[:15]])


def _pick(job: Job) -> Path | None:
    """Return "this spreadsheet": the one named in the request, selected in Explorer, or in front in Excel."""
    named = [f.path for f in candidates(job, (), KINDS) if f.path.name.casefold() in job.goal.casefold()]
    if len(named) == 1:
        return named[0]
    marked = selected(job, KINDS)
    return marked[0] if len(marked) == 1 else front_file(job, KINDS)


def _wait_until_closed(job: Job, path: Path) -> None:
    question = f"{path.name} is open in another program. Save and close it, then say done."
    for number in range(3):
        if not job.world.windows.in_use(path):
            return
        # Every round needs a question of its own; an answered one is not asked again.
        job.ask(question if number == 0 else f"{path.name} is still open ({number}). Close it, then say done.")
    raise JobError(f"{path.name} is still open, so I changed nothing")


def _sort_column(job: Job, names: list[str], wanted: str) -> int:
    exact = [i for i, name in enumerate(names) if words(name) == words(wanted)]
    found = exact or tabular.column(names, (wanted,))
    # "client" is written "customer" as often.
    also = {"client": ("customer", "company", "name"), "customer": ("client", "company", "name")}
    found = found or tabular.column(names, also.get(wanted, ()))
    if len(found) == 1:
        return found[0]
    options = found or list(range(len(names)))
    return options[job.choose(f"Which column should I sort by for {wanted}?", [names[i] for i in options])]


def _holds_dates(values: Sequence[Any]) -> bool:
    filled = [v for v in values if v is not None and str(v).strip()]
    return bool(filled) and sum(1 for v in filled if tabular.readings(v)) >= 0.6 * len(filled)


def _duplicates(rows: Sequence[Row], dates: set[int]) -> dict[int, int]:
    """Return the number of every repeated row with the number of the first one like it.

    Two rows are the same if every cell is; spaces around a text do not count, nor how a clear date is written.
    """
    first: dict[tuple[Any, ...], int] = {}
    copies: dict[int, int] = {}
    for row in rows:
        key = tuple(
            tabular.read_date(v) or _compared(v) if i in dates else _compared(v) for i, v in enumerate(row.values)
        )
        if key in first:
            copies[row.number] = first[key]
        else:
            first[key] = row.number
    return copies


def _compared(value: Any) -> Any:
    if value is None:
        return ""
    return " ".join(value.split()) if isinstance(value, str) else value


def _shown(row: Row) -> str:
    return clean(", ".join(str(v) for v in row.values if v not in (None, ""))[:70], 70)


def _fix(row: Row, at: int) -> bool:
    """Turn a date that can be read only one way into the one format; return whether the cell changed."""
    value = row.values[at]
    if isinstance(value, dt.datetime | dt.date):
        return False  # a real date; its format is set when the row is written
    found = tabular.readings(value)
    if len(found) != 1:
        return False
    day = next(iter(found.values()))
    if re.search(r"\d:\d\d", str(value)) or str(value).strip() == day.isoformat():
        return False  # a time of day would be lost
    row.values[at] = day
    return True


def _sort_key(value: Any) -> tuple[int, Any, str]:
    """Order numbers, then dates, then texts without regard to case and accents; empty cells come last."""
    if value is None or str(value).strip() == "":
        return 3, 0, ""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return 0, value, ""
    if isinstance(value, dt.datetime | dt.date):
        return 1, dt.datetime(value.year, value.month, value.day).toordinal(), str(value)
    plain = unicodedata.normalize("NFKD", str(value).casefold())
    return 2, "".join(c for c in plain if not unicodedata.combining(c)).strip(), str(value)


def _plain(row: Sequence[Any]) -> tuple[str, ...]:
    """Return a row as it is compared after saving: a date reads back as a date with a time of 0:00, "" as nothing."""
    out = []
    for value in row:
        if isinstance(value, dt.datetime) and value.time() == dt.time():
            value = value.date()
        out.append("" if value is None else str(value))
    while out and not out[-1]:
        out.pop()
    return tuple(out)


class _Csv:
    """The rows of a CSV file; it keeps its encoding, delimiter and line ends."""

    def __init__(self, path: Path) -> None:
        self._table = tabular.read_csv(path)
        rows = self._table.rows
        if len(rows) > MAX_ROWS:
            raise ValueError("it has too many rows")
        self._top = tabular.header_row(rows)
        self.names = [cell.strip() for cell in rows[self._top]]
        width = len(self.names)
        if any(len(r) > width and any(c.strip() for c in r[width:]) for r in rows[self._top + 1 :]):
            raise ValueError("some rows have more cells than there are column names")
        self.rows = [
            Row(n, (row + [""] * width)[:width])
            for n, row in enumerate(rows[self._top + 1 :], self._top + 2)
            if any(cell.strip() for cell in row)
        ]

    def flag(self, _row: Row, _at: int, _why: str) -> None:
        """A CSV has no colours or comments; the report names the cell."""

    def save(self, path: Path, rows: Sequence[Row]) -> None:
        """Write the head of the file and ``rows``."""
        table = copy.copy(self._table)
        texts = [[v.isoformat() if isinstance(v, dt.date) else str(v) for v in r.values] for r in rows]
        table.rows = [*self._table.rows[: self._top + 1], *texts]
        path.write_text(table.text(), encoding=table.encoding, newline="")

    def read_back(self, path: Path) -> list[list[Any]]:
        """Return the rows of a saved file."""
        return [list(r) for r in tabular.read_csv(path).rows[self._top + 1 :]]


class _Xlsx:
    """The rows of the sheet in front of a workbook, with their formats, links, comments and formulas."""

    def __init__(self, job: Job, path: Path) -> None:
        import openpyxl  # noqa: PLC0415 - loading it takes a moment that other jobs do not need

        with zipfile.ZipFile(path) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRIES:
                raise ValueError("the workbook archive has too many entries to open safely")
            if sum(info.file_size for info in infos) > MAX_ZIP_UNCOMPRESSED_BYTES:
                raise ValueError("the workbook expands past the 50 MB safety limit")
            parts = [info.filename for info in infos]
        if lost := sorted({what for start, what in _LOST.items() if any(p.startswith(start) for p in parts)}):
            raise ValueError(f"it has {' and '.join(lost)}, which I would lose when saving it")
        self._book = openpyxl.load_workbook(path, keep_vba=path.suffix.lower() == ".xlsm")
        filled = [s for s in self._book.worksheets if s.max_row > 1 and s.sheet_state == "visible"]
        if not filled:
            raise ValueError("it has no sheet with a table")
        sheet = self._book.active if self._book.active in filled else filled[0]
        if len(filled) > 1 and not any(s.title.casefold() in job.goal.casefold() for s in filled):
            sheet = filled[job.choose("Which sheet should I clean up?", [s.title for s in filled])]
        self._sheet = next((s for s in filled if s.title.casefold() in job.goal.casefold()), sheet)
        self._range()
        self._check_formulas()

    def _range(self) -> None:
        """Find the table: from its column names to the last row before an empty row or a total."""
        sheet = self._sheet
        if sheet.max_row > MAX_ROWS:
            raise ValueError("it has too many rows")
        grid = [[c.value for c in row] for row in sheet.iter_rows()]
        top = tabular.header_row(grid)
        filled = [i for i, v in enumerate(grid[top]) if v is not None and str(v).strip()]
        self._left, right = filled[0], filled[-1]
        self.names = [str(v if v is not None else f"column {i + 1}").strip()
                      for i, v in enumerate(grid[top][self._left : right + 1], self._left)]  # fmt: skip
        self._width = right - self._left + 1
        end = top
        for number in range(top + 1, len(grid)):
            cells = grid[number][self._left : right + 1]
            if not any(v is not None and str(v).strip() for v in cells):
                break
            if words(str(cells[0] or "")) & {"total", "totals", "sum", "somme"}:
                break
            end = number
        self._first, self._last = top + 2, end + 1
        self.rows = []
        for number in range(self._first, self._last + 1):
            cells = [sheet.cell(number, self._left + 1 + i) for i in range(self._width)]
            self.rows.append(Row(number, [c.value for c in cells], [_Kept(c) for c in cells]))
        for merged in sheet.merged_cells.ranges:
            if merged.min_row <= self._last and merged.max_row >= self._first:
                raise ValueError(f"cells {merged.coord} are merged, so the rows cannot be moved")
        beyond = [v for r in grid[self._first - 1 : self._last] for v in (*r[: self._left], *r[right + 1 :])]
        if any(v is not None and str(v).strip() for v in beyond):
            raise ValueError("there are values next to the table without a column name, which would lose their row")

    def _check_formulas(self) -> None:
        """Refuse when a formula points at single rows of the table: after sorting it would mean another row."""
        from openpyxl.formula import Tokenizer  # noqa: PLC0415
        from openpyxl.utils.cell import range_boundaries  # noqa: PLC0415

        own = self._sheet.title
        for sheet in self._book.worksheets:
            for line in sheet.iter_rows():
                for cell in line:
                    if not isinstance(cell.value, str) or not cell.value.startswith("="):
                        if cell.data_type == "f":
                            raise ValueError(f"cell {cell.coordinate} has an array formula, which I would break")
                        continue
                    in_table = sheet.title == own and self._first <= cell.row <= self._last
                    for token in Tokenizer(cell.value).items:
                        if token.type != "OPERAND" or token.subtype != "RANGE":
                            continue
                        place, _, ref = token.value.rpartition("!")
                        if (place.strip("'") or sheet.title) != own:
                            continue
                        try:
                            _, low, _, high = range_boundaries(ref.replace("$", ""))
                        except (ValueError, TypeError):
                            continue  # a name or a table column, which means the whole table
                        low, high = low or 1, high or 1_048_576
                        if high < self._first or low > self._last:
                            continue
                        whole = low <= self._first and high >= self._last
                        same_row = in_table and low == high == cell.row and "$" not in re.sub(r"\$(?=[A-Z])", "", ref)
                        if not whole and not same_row:
                            raise ValueError(f"the formula in {sheet.title} {cell.coordinate} points at single rows")

    def flag(self, row: Row, at: int, why: str) -> None:
        """Mark an unclear date in yellow, with a comment that says what is unclear."""
        row.cells[at].flag = why

    def save(self, path: Path, rows: Sequence[Row]) -> None:
        """Write ``rows`` from the top of the table on and empty what is left below, so that ranges stay valid."""
        from openpyxl.comments import Comment  # noqa: PLC0415
        from openpyxl.formula.translate import Translator  # noqa: PLC0415
        from openpyxl.styles import PatternFill  # noqa: PLC0415

        sheet = self._sheet
        heights = {r.number: sheet.row_dimensions[r.number].height for r in self.rows}
        for target in range(self._first, self._last + 1):
            row = rows[target - self._first] if target - self._first < len(rows) else None
            sheet.row_dimensions[target].height = heights.get(row.number) if row else None
            for i in range(self._width):
                cell = sheet.cell(target, self._left + 1 + i)
                cell.hyperlink = None
                cell.comment = None
                if row is None:
                    cell.value = None
                    continue
                kept, value = row.cells[i], row.values[i]
                if isinstance(value, str) and value.startswith("="):
                    value = Translator(value, origin=kept.place).translate_formula(cell.coordinate)
                    row.values[i] = value
                cell.value = value
                cell._style = copy.copy(kept.style)
                if isinstance(value, dt.datetime | dt.date):
                    timed = isinstance(value, dt.datetime) and value.time() != dt.time()
                    cell.number_format = f"{DATE_FORMAT} hh:mm" if timed else DATE_FORMAT
                if kept.link is not None:
                    link = copy.copy(kept.link)
                    link.ref = cell.coordinate
                    cell.hyperlink = link
                if kept.comment:
                    cell.comment = Comment(*kept.comment)
                if kept.flag:
                    cell.fill = PatternFill("solid", start_color="FFF2CC", end_color="FFF2CC")
                    cell.comment = cell.comment or Comment(kept.flag, "OpenSkyDive")
        self._book.save(path)
        self._count = len(rows)

    def read_back(self, path: Path) -> list[list[Any]]:
        """Return the rows of a saved workbook, down to the first empty one."""
        import openpyxl  # noqa: PLC0415

        sheet = openpyxl.load_workbook(path)[self._sheet.title]
        found = []
        for number in range(self._first, self._last + 1):
            values = [sheet.cell(number, self._left + 1 + i).value for i in range(self._width)]
            if any(v is not None for v in values):
                found.append(values)
        return found


class _Kept:
    """What belongs to a cell besides its value; it moves with the row."""

    def __init__(self, cell: Any) -> None:
        self.place = cell.coordinate
        self.style = copy.copy(cell._style)
        self.link = copy.copy(cell.hyperlink)
        self.comment = (cell.comment.text, cell.comment.author) if cell.comment else None
        self.flag = ""
