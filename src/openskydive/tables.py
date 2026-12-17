"""Excel and CSV files on this computer as tables for macros (CR7), next to Google Sheets.

A macro's sheet input may name a local file such as ``Documents/links.xlsx`` (or ``links.xlsx#Links`` for one tab).
Rows are read and written here, without the browser. Before the first write of a run a backup is kept beside the
file; a file that Excel has open is not touched; a file that changes during the run stops it. Formulas in other cells
are kept; ``.xlsm`` (macros) and old ``.xls`` files are refused.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from openskydive.downloads import DownloadError, target_folder
from openskydive.sheets import Cell, Table

log = logging.getLogger(__name__)

MAX_ROWS = 5000
MAX_COLUMNS = 60
MAX_FILE_MB = 20
_LOCAL = re.compile(r"^(?P<path>.+?\.(?P<kind>xlsx|csv))(?:\s*(?:#|,\s*(?:sheet|tab)\s+)(?P<sheet>[^#]{1,60}))?$", re.I)


class TableError(RuntimeError):
    """The file cannot be read or written; the message is for the user."""


@dataclass(frozen=True)
class FileRef:
    """A table in a file on this computer: its path and, for Excel, the tab (empty for the first)."""

    path: Path
    sheet: str = ""

    @property
    def kind(self) -> str:
        """Return ``xlsx`` or ``csv``."""
        return self.path.suffix.lower().lstrip(".")


def local_ref(text: str, roots: list[Path]) -> FileRef | None:
    """Return the file that ``text`` names, if it is an ``.xlsx`` or ``.csv`` inside the allowed folders.

    Raises:
        TableError: if it names such a file outside the allowed folders, or one that does not exist.
    """
    match = _LOCAL.match(text.strip().strip('"'))
    if not match:
        if re.search(r"\.(?:xlsm|xls|xlsb)\b", text, re.I):
            raise TableError("only .xlsx and .csv files work; files with macros (.xlsm) and old .xls are not opened")
        return None
    raw = match["path"].strip()
    try:
        folder = target_folder(str(Path(raw).parent) if Path(raw).parent != Path() else "Documents", roots)
    except DownloadError as exc:
        raise TableError(str(exc).replace("folders that macros may save into", "folders that macros may read")) from exc
    path = folder / Path(raw).name
    if not path.is_file():
        raise TableError(f'there is no file "{Path(raw).name}" in {folder.name}')
    return FileRef(path, (match["sheet"] or "").strip())


def _letter(index: int) -> str:
    """Return the column letter of a 1-based index: 1 is A, 27 is AA."""
    letters = ""
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def _index(letter: str) -> int:
    number = 0
    for char in letter.upper():
        number = number * 26 + ord(char) - 64
    return number


def _text(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, dt.datetime):
        return value.date().isoformat() if value.time() == dt.time() else value.isoformat(sep=" ", timespec="minutes")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _from_rows(title: str, rows: list[list[str]]) -> Table:
    cells: dict[int, dict[str, Cell]] = {}
    for number, row in enumerate(rows[:MAX_ROWS], 1):
        cells[number] = {_letter(i): Cell(text) for i, text in enumerate(row[:MAX_COLUMNS], 1) if text != ""}
    return Table(title, cells)


@dataclass
class _Csv:
    """How a CSV file was written, so that it is written back the same way."""

    encoding: str
    delimiter: str
    rows: list[list[str]]


def _read_csv(path: Path) -> _Csv:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 decodes nearly everything
        raise TableError("the file is in an unknown text encoding")
    try:
        delimiter = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|").delimiter
    except csv.Error:
        delimiter = ","
    rows = list(csv.reader(io.StringIO(text), delimiter=delimiter))
    return _Csv(encoding if raw.startswith(b"\xef\xbb\xbf") or encoding != "utf-8-sig" else "utf-8", delimiter, rows)


def _excel_open(path: Path) -> bool:
    """Return whether Excel (or another program) has the file open: its lock file exists or it cannot be opened."""
    if (path.parent / f"~${path.name}").exists():
        return True
    try:
        with path.open("r+b"):
            return False
    except PermissionError:
        return True


@dataclass
class LocalFiles:
    """Reads and writes tables in files for one macro run; keeps the backups and notices outside changes."""

    backups: dict[Path, Path] = field(default_factory=dict)
    _stamps: dict[Path, tuple[int, int]] = field(default_factory=dict)

    def read(self, ref: FileRef) -> Table:
        """Return the table in the file.

        Raises:
            TableError: if the file is too big, is open in Excel, or cannot be read.
        """
        if ref.path.stat().st_size > MAX_FILE_MB * 2**20:
            raise TableError(f"{ref.path.name} is bigger than {MAX_FILE_MB} MB")
        try:
            table = _from_rows(ref.path.stem, _read_csv(ref.path).rows) if ref.kind == "csv" else self._read_xlsx(ref)
        except (OSError, ValueError, KeyError) as exc:
            raise TableError(f"I could not read {ref.path.name}: {type(exc).__name__}") from exc
        self._stamp(ref.path)
        return table

    def _read_xlsx(self, ref: FileRef) -> Table:
        from openpyxl import load_workbook  # noqa: PLC0415 - only needed for Excel files

        book = load_workbook(ref.path, read_only=True, data_only=True)
        try:
            sheet = book[ref.sheet] if ref.sheet else book.worksheets[0]
            rows = [[_text(v) for v in row] for row in sheet.iter_rows(max_row=MAX_ROWS, values_only=True)]
            return _from_rows(sheet.title, rows)
        finally:
            book.close()

    def write(self, ref: FileRef, row: int, letter: str, text: str) -> None:
        """Write ``text`` into one cell, after a backup and only if nobody else changed the file meanwhile.

        Raises:
            TableError: if the file is open in Excel, changed since it was read, or cannot be written.
        """
        if _excel_open(ref.path):
            raise TableError(f"{ref.path.name} is open in another program; close it first")
        if self._stamps.get(ref.path) != _stamp_of(ref.path):
            raise TableError(f"{ref.path.name} changed while the macro ran, so I stopped writing")
        if ref.path not in self.backups:
            stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = ref.path.with_name(f"{ref.path.stem}.backup-{stamp}{ref.path.suffix}")
            shutil.copy2(ref.path, backup)
            self.backups[ref.path] = backup
        try:
            if ref.kind == "csv":
                self._write_csv(ref, row, letter, text)
            else:
                self._write_xlsx(ref, row, letter, text)
        except (OSError, ValueError, KeyError) as exc:
            raise TableError(f"I could not write into {ref.path.name}: {type(exc).__name__}") from exc
        self._stamp(ref.path)

    @staticmethod
    def _write_csv(ref: FileRef, row: int, letter: str, text: str) -> None:
        old = _read_csv(ref.path)
        rows = old.rows + [[] for _ in range(max(0, row - len(old.rows)))]
        column = _index(letter)
        line = rows[row - 1] + [""] * max(0, column - len(rows[row - 1]))
        line[column - 1] = text
        rows[row - 1] = line
        out = io.StringIO()
        csv.writer(out, delimiter=old.delimiter, lineterminator="\r\n").writerows(rows)
        ref.path.write_bytes(out.getvalue().encode(old.encoding))

    @staticmethod
    def _write_xlsx(ref: FileRef, row: int, letter: str, text: str) -> None:
        from openpyxl import load_workbook  # noqa: PLC0415 - only needed for Excel files

        book = load_workbook(ref.path)
        sheet = book[ref.sheet] if ref.sheet else book.worksheets[0]
        sheet[f"{letter}{row}"] = text
        book.save(ref.path)

    def _stamp(self, path: Path) -> None:
        self._stamps[path] = _stamp_of(path)


def _stamp_of(path: Path) -> tuple[int, int]:
    info = path.stat()
    return info.st_mtime_ns, info.st_size
