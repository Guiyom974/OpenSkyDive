"""Google Sheets as plain data: addresses, cells and columns. No Windows calls.

The Sheets editor paints its cells as a picture, which accessibility cannot read. Google's own HTML view of the same
sheet is a real table, with column letters and row numbers, so rows are read there and written in the editor
(:mod:`openskydive.webdesk`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from urllib.parse import parse_qs, urlsplit

from openskydive.state import word_list

_SHEET = re.compile(
    r"(?:https?://)?docs\.google\.com/spreadsheets/(?:u/\d+/)?d/(?P<key>[\w-]{20,120})(?P<rest>\S*)", re.I
)
_TAB = re.compile(r"[#?&]gid=(\d{1,12})")
_HOST = "https://docs.google.com/spreadsheets/d"


@dataclass(frozen=True)
class SheetRef:
    """One tab of one spreadsheet. Both parts are checked, so addresses made from them hold nothing else."""

    key: str
    tab: str = "0"

    @property
    def address(self) -> str:
        """The address of the sheet, as a person would open it."""
        return f"{_HOST}/{self.key}/edit?gid={self.tab}#gid={self.tab}"

    @property
    def table_address(self) -> str:
        """The address of Google's HTML view, with column letters."""
        return f"{_HOST}/{self.key}/htmlview/sheet?headers=true&gid={self.tab}"

    def cell_address(self, cell: str) -> str:
        """Return the address that selects ``cell``, such as ``C5``, in the editor."""
        return f"{self.address}&range={cell}"


def find_sheet(text: str) -> SheetRef | None:
    """Return the sheet whose address occurs in ``text``, or ``None``."""
    found = _SHEET.search(text)
    if found is None:
        return None
    tab = _TAB.search(found["rest"])
    return SheetRef(found["key"], tab[1] if tab else "0")


@dataclass(frozen=True)
class Cell:
    """What a cell shows, and where it links to if it does."""

    text: str = ""
    link: str = ""


def heading(text: str) -> str:
    """Return a column name in the form in which names are compared: lower-case words."""
    return " ".join(word_list(text.replace("_", " ")))


@dataclass(frozen=True)
class Table:
    """The used part of a sheet: cells by row number and column letter. Row 1 holds the column names."""

    title: str = ""
    cells: dict[int, dict[str, Cell]] = field(default_factory=dict)

    @property
    def last_row(self) -> int:
        """The number of the last row with something in it; 0 for an empty sheet."""
        return max((n for n, row in self.cells.items() if any(c.text.strip() for c in row.values())), default=0)

    def names(self) -> list[str]:
        """Return the column names of row 1 as the sheet shows them."""
        return [c.text.strip() for c in self.cells.get(1, {}).values() if c.text.strip()]

    def letter(self, column: str) -> str | None:
        """Return the letter of a column given by its name or its letter, or ``None`` if there is none or several.

        Names come first: a column called "B" is meant before the second column.
        """
        wanted = heading(column)
        fitting = [letter for letter, cell in self.cells.get(1, {}).items() if wanted and heading(cell.text) == wanted]
        if fitting:
            return fitting[0] if len(fitting) == 1 else None
        letter = column.strip().upper()
        letters = {name for row in self.cells.values() for name in row}
        return letter if letter in letters else None

    def cell(self, row: int, letter: str) -> Cell:
        """Return a cell; outside the used part it is empty."""
        return self.cells.get(row, {}).get(letter, Cell())

    def is_blank(self, row: int) -> bool:
        """Return whether nothing is in ``row``."""
        return not any(c.text.strip() for c in self.cells.get(row, {}).values())


def table_from_grid(title: str, grid: Iterable[tuple[int, int, str, str]]) -> Table | None:
    """Build a table from the HTML view.

    Args:
        title: Title of the page.
        grid: For every cell its place in the HTML table (row, column), its text and its link. The first row of the
            HTML table holds the column letters and its first column the row numbers; thin extra rows stand for frozen
            lines. Reading both from the page keeps numbers right when rows or columns are hidden.

    Returns:
        The table, or ``None`` if this is not such a view.
    """
    placed = {(row, column): (text.strip(), link) for row, column, text, link in grid}
    letters = {c: text for (r, c), (text, _) in placed.items() if r == 0 and re.fullmatch(r"[A-Z]{1,3}", text)}
    numbers = {r: int(text) for (r, c), (text, _) in placed.items() if c == 0 and re.fullmatch(r"\d{1,7}", text)}
    if not letters or not numbers:
        return None
    cells: dict[int, dict[str, Cell]] = {}
    for (r, c), (text, link) in sorted(placed.items()):
        if r in numbers and c in letters:
            cells.setdefault(numbers[r], {})[letters[c]] = Cell(text, _target(link))
    return Table(title, cells)


def _target(link: str) -> str:
    """Return where a link in the HTML view leads; Google wraps it in an address of its own."""
    parts = urlsplit(link)
    if parts.netloc.casefold() == "www.google.com" and parts.path == "/url":
        return parse_qs(parts.query).get("q", [""])[0]
    return link
