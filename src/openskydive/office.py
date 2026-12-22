"""Drive running Excel, Word and PowerPoint documents through a fixed COM allow-list (CR20).

Attaches only to an already running Office instance via ``GetActiveObject``; never starts Office hidden, never opens
files, and exposes only the typed operations in :data:`OFFICE_OPS`. Formulas are built strictly from templates
(``SUM``, ``AVERAGE``, ``COUNT``) over validated ranges resolved from header names, never from arbitrary model or web
text. Operations are UI-language independent (numeric COM constants and invariant ``Range.Formula``).

Undo: Word (``UndoRecord``) and PowerPoint (``StartNewUndoEntry``) wrap each operation as one native Ctrl+Z step;
Excel falls back to copying the saved workbook beside itself as ``name.backup-YYYYMMDD-HHMMSS.xlsx`` (CR7 rule)
unless the backend reports native undo support.

Safety: no VBA, no macros, no ``Application.Run``, no add-ins, no external links, no ``SendMail``, no
``ExportAsFixedFormat``, and no saving through Office. Destructive operations (:data:`DESTRUCTIVE_OPS`) are judged
as lasting confirmation questions in :mod:`openskydive.policy`.

Entry points: :data:`OFFICE_OPS`, :data:`OP_APP`, :data:`DESTRUCTIVE_OPS`, :func:`parse_and_validate`,
:func:`resolve_column`, :func:`resolve_data_range`, :func:`build_formula`, :func:`execute`, :func:`detect_installed`,
:class:`ComOfficeBackend`.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime as dt
import logging
import queue
import re
import shutil
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol, TypeVar

from openskydive import language
from openskydive.sheets import heading
from openskydive.state import clean

log = logging.getLogger(__name__)
T = TypeVar("T")

OfficeApp = Literal["excel", "word", "powerpoint"]
UndoMode = Literal["native", "backup", "none"]

OFFICE_PROGIDS: dict[OfficeApp, str] = {
    "excel": "Excel.Application",
    "word": "Word.Application",
    "powerpoint": "PowerPoint.Application",
}
OFFICE_EXES: dict[str, OfficeApp] = {
    "excel.exe": "excel",
    "winword.exe": "word",
    "powerpnt.exe": "powerpoint",
}
APP_DISPLAY: dict[str, str] = {
    "excel": "Excel",
    "word": "Word",
    "powerpoint": "PowerPoint",
}

OFFICE_OPS: tuple[str, ...] = (
    # Excel
    "sort",
    "filter",
    "freeze",
    "format_cells",
    "formula",
    "chart",
    "delete_rows",
    "delete_sheet",
    # Word
    "find_replace",
    "style",
    "page_numbers",
    # PowerPoint
    "add_slide",
    "paste_chart",
    "delete_slide",
)

OP_APP: dict[str, OfficeApp] = {
    "sort": "excel",
    "filter": "excel",
    "freeze": "excel",
    "format_cells": "excel",
    "formula": "excel",
    "chart": "excel",
    "delete_rows": "excel",
    "delete_sheet": "excel",
    "find_replace": "word",
    "style": "word",
    "page_numbers": "word",
    "add_slide": "powerpoint",
    "paste_chart": "powerpoint",
    "delete_slide": "powerpoint",
}

# Operations that may destroy or globally alter document content; always lasting confirmation questions.
DESTRUCTIVE_OPS: frozenset[str] = frozenset({"find_replace", "delete_rows", "delete_sheet", "delete_slide"})

# Numeric COM constants keep operations independent of Office's UI language.
CHART_TYPES: dict[str, int] = {
    "column": 51,  # xlColumnClustered
    "bar": 57,  # xlBarClustered
    "line": 4,  # xlLine
    "pie": 5,  # xlPie
}
_XL_ALIGN: dict[str, int] = {
    "left": -4131,  # xlHAlignLeft
    "center": -4108,  # xlHAlignCenter
    "right": -4152,  # xlHAlignRight
}
_WD_ALIGN: dict[str, int] = {
    "left": 0,  # wdAlignParagraphLeft
    "center": 1,  # wdAlignParagraphCenter
    "right": 2,  # wdAlignParagraphRight
}
_WD_BUILTIN_STYLES: dict[str, int] = {
    "normal": -1,  # wdStyleNormal
    "heading 1": -2,  # wdStyleHeading1
    "heading 2": -3,  # wdStyleHeading2
    "heading 3": -4,  # wdStyleHeading3
    "title": -63,  # wdStyleTitle
    "subtitle": -75,  # wdStyleSubtitle
}
_WD_PAGE_ALIGN: dict[str, int] = {
    "left": 0,  # wdAlignPageNumberLeft
    "center": 1,  # wdAlignPageNumberCenter
    "right": 2,  # wdAlignPageNumberRight
}
_SORT_ASC = 1  # xlAscending
_SORT_DESC = 2  # xlDescending
_XL_YES = 1  # xlYes
_PP_LAYOUT_TEXT = 2  # ppLayoutText
_PP_LAYOUT_TITLE_ONLY = 11  # ppLayoutTitleOnly
_WD_REPLACE_ALL = 2  # wdReplaceAll
_WD_HEADER_FOOTER_PRIMARY = 1  # wdHeaderFooterPrimary

FORMULA_TEMPLATES: dict[str, str] = {
    "SUM": "=SUM({range})",
    "AVERAGE": "=AVERAGE({range})",
    "COUNT": "=COUNT({range})",
}
_SAFE_NUMBER_FORMATS = frozenset({"General", "0", "0.00", "#,##0", "#,##0.00", "0%", "0.0%", "yyyy-mm-dd", "$#,##0.00"})

MAX_ARG_JSON = 4000
MAX_ARG_STR = 300
MAX_ROWS = 10_000
MAX_COLS = 100
MAX_FREEZE = 50
MAX_SLIDE_INDEX = 500
COM_TIMEOUT_S = 8.0

_A1_CELL_RE = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}$")
_A1_RANGE_RE = re.compile(r"^[A-Z]{1,3}[1-9][0-9]{0,6}(?::[A-Z]{1,3}[1-9][0-9]{0,6})?$")
_MAX_EXCEL_COL = 16_384  # XFD
_MAX_EXCEL_ROW = 1_048_576
_COL_LETTER_RE = re.compile(r"^[A-Za-z]{1,3}$")
_ROW_SPEC_RE = re.compile(r"^([1-9][0-9]{0,4})(?::([1-9][0-9]{0,4}))?$")
_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
_NUMERIC_LITERAL_RE = re.compile(r"^[+-]?\d+(?:\.\d+)?$")
_INVISIBLE_PREFIX_CHARS = "\ufeff\u200b\u200c\u200d\u2060"
_FORMULA_PREFIXES = ("=", "+", "-", "@")
_FORBIDDEN_TEXT_RE = re.compile(
    r"\b(?:vbproject|executeexcel4macro|application\.run|sendmail|exportasfixedformat|createobject|wscript\.shell)\b",
    re.IGNORECASE,
)


class OfficeError(RuntimeError):
    """An Office COM operation failed; the message is safe to show the user."""


class OfficeRefusedError(OfficeError):
    """The attached Office document is blocked or sensitive and must not be operated."""


class OfficeUnavailableError(OfficeError):
    """Office is not installed, not running, or has no document open in front."""


class OfficeValidationError(ValueError):
    """An Office tool call named an unknown operation or invalid/unsafe arguments."""


@dataclass(frozen=True)
class OfficeResult:
    """Result of executing one allow-listed Office operation."""

    ok: bool
    message: str
    backup: Path | None = None
    undo_mode: UndoMode = "none"
    note: str = ""

    @property
    def backup_note(self) -> str:
        """Return a short user-facing undo/backup or clipboard note suitable for ``Outcome.note``."""
        parts: list[str] = []
        if self.backup is not None:
            parts.append(f"Backup saved as {self.backup.name}.")
        if self.note:
            parts.append(self.note)
        return " ".join(parts)


class ExcelHandle(Protocol):
    """Minimal Excel workbook interface used by :func:`execute` (implemented by COM and fakes)."""

    name: str
    path: Path | None
    sheet_names: list[str]
    active_sheet: str

    def headers(self, sheet: str = "") -> list[str]:
        """Return row 1 header texts for ``sheet`` (or the active sheet)."""

    def row_count(self, sheet: str = "") -> int:
        """Return the last used row number on ``sheet`` (or the active sheet)."""

    def begin_undo(self, label: str) -> bool:
        """Start a single native undo step; return ``False`` when backup copy is needed instead."""

    def end_undo(self) -> None:
        """Close the native undo step started by :meth:`begin_undo`."""

    def sort(self, sheet: str, col_index: int, descending: bool) -> None:
        """Sort the used table on ``sheet`` by 1-based ``col_index``."""

    def filter(self, sheet: str, col_index: int | None, value: str, clear: bool) -> None:
        """Apply or clear an AutoFilter on ``sheet``."""

    def freeze(self, sheet: str, rows: int, cols: int) -> None:
        """Freeze the top ``rows`` rows and leftmost ``cols`` columns on ``sheet``."""

    def format_cells(self, sheet: str, cell_range: str, style: Mapping[str, Any]) -> None:
        """Apply validated formatting options to ``cell_range`` on ``sheet``."""

    def formula(self, sheet: str, destination: str, formula: str) -> None:
        """Write a template-built invariant English ``formula`` to ``destination`` on ``sheet``."""

    def chart(self, sheet: str, chart_type: int, data_range: str, title: str) -> None:
        """Create an embedded chart on ``sheet`` using numeric ``chart_type`` and ``data_range``."""

    def delete_rows(self, sheet: str, start_row: int, end_row: int) -> None:
        """Delete rows ``start_row..end_row`` inclusive on ``sheet``."""

    def delete_sheet(self, sheet: str) -> None:
        """Delete the named worksheet ``sheet``."""

    def copy_chart(self, chart_title: str = "", sheet: str = "") -> str:
        """Copy the matching chart (or first chart) to the clipboard; return its name/title."""


class WordHandle(Protocol):
    """Minimal Word document interface used by :func:`execute`."""

    name: str
    path: Path | None

    def begin_undo(self, label: str) -> bool:
        """Start one native Ctrl+Z undo record; return ``False`` if unavailable."""

    def end_undo(self) -> None:
        """End the active undo record."""

    def find_replace(self, find: str, replace: str, match_case: bool, whole_word: bool) -> int:
        """Replace occurrences across the document body; return count, or ``-1`` when only a boolean hit is known."""

    def style(self, target: str, style: Mapping[str, Any]) -> None:
        """Apply validated formatting/style options to ``target``."""

    def page_numbers(self, position: str, align: int) -> None:
        """Insert page numbers in the primary footer or header using numeric ``align``."""


class PowerPointHandle(Protocol):
    """Minimal PowerPoint presentation interface used by :func:`execute`."""

    name: str
    path: Path | None
    slide_count: int
    active_slide_index: int

    def begin_undo(self, label: str) -> bool:
        """Start one native Ctrl+Z undo entry; return ``False`` if unavailable."""

    def end_undo(self) -> None:
        """Close the active undo entry."""

    def add_slide(self, title: str, position: str, body: str) -> int:
        """Insert a slide and return its 1-based slide index."""

    def paste_chart(self, slide_index: int | None) -> int:
        """Paste the copied chart onto ``slide_index`` (or active slide) and return the index."""

    def delete_slide(self, slide_index: int) -> None:
        """Delete the 1-based slide ``slide_index``."""


class OfficeBackend(Protocol):
    """Attaches to running Office instances and reports installed Office versions."""

    def attach(self, app: OfficeApp) -> Any:
        """Return a live handle for ``app`` or raise :class:`OfficeUnavailableError`."""

    def detect_installed(self) -> dict[OfficeApp, str]:
        """Return installed Office apps mapped to their versioned ProgID."""


# --- pure helpers: column/range resolution, formulas, backups ------------------------------------------------------


def column_letter(index: int) -> str:
    """Return the Excel column letter for a 1-based ``index`` (1 -> ``A``, 27 -> ``AA``)."""
    if index < 1 or index > 16_384:
        raise OfficeValidationError(f"column index {index} is out of range")
    letters = ""
    while index:
        index, rest = divmod(index - 1, 26)
        letters = chr(65 + rest) + letters
    return letters


def column_index(letter: str) -> int:
    """Return the 1-based column index for an Excel column letter (``A`` -> 1, ``AA`` -> 27)."""
    cleaned = letter.strip().upper()
    if not _COL_LETTER_RE.fullmatch(cleaned):
        raise OfficeValidationError(f'"{clean(letter, 20)}" is not a valid column letter')
    number = 0
    for char in cleaned:
        number = number * 26 + ord(char) - 64
    return number


def _parse_a1_cell(cell: str, label: str = "cell") -> tuple[int, int]:
    """Parse an uppercase A1 cell reference into ``(col_index, row_index)`` within Excel bounds."""
    if not _A1_CELL_RE.fullmatch(cell):
        raise OfficeValidationError(f'"{clean(cell, 20)}" is not a valid A1 {label}')
    split = next(i for i, ch in enumerate(cell) if ch.isdigit())
    col = column_index(cell[:split])
    row = int(cell[split:])
    if not 1 <= col <= _MAX_EXCEL_COL or not 1 <= row <= _MAX_EXCEL_ROW:
        raise OfficeValidationError(f"{label} {cell} is outside Excel bounds")
    return col, row


def _validate_a1_range(raw: str, label: str = "range") -> str:
    """Validate an A1 cell or range for bounds, ordering, and maximum row span."""
    upper = raw.strip().upper()
    if not _A1_RANGE_RE.fullmatch(upper):
        raise OfficeValidationError(f'"{clean(raw, 40)}" is not a valid A1 {label}')
    parts = upper.split(":", 1)
    start_col, start_row = _parse_a1_cell(parts[0], label)
    end_col, end_row = _parse_a1_cell(parts[1], label) if len(parts) == 2 else (start_col, start_row)
    if end_col < start_col or end_row < start_row:
        raise OfficeValidationError(f"{label} {upper} must be ordered from top-left to bottom-right")
    if (end_row - start_row + 1) > MAX_ROWS:
        raise OfficeValidationError(f"{label} cannot span more than {MAX_ROWS} rows")
    return upper


def _fold_heading(text: str) -> str:
    """Normalise a header name for accent- and case-insensitive matching."""
    return language.fold(heading(text))


def resolve_column(headers: Sequence[str], target: str) -> tuple[int, str, str]:
    """Resolve a column name or letter against row-1 ``headers``.

    Exact header match runs first, then column-letter matching (so ``"D"`` picks column D rather than
    substring-matching ``"Date"``), and finally partial substring matching.

    Returns:
        Tuple of ``(1_based_index, column_letter, header_label)``.

    Raises:
        OfficeValidationError: when the column does not exist or matches multiple headers.
    """
    wanted_raw = target.strip()
    if not wanted_raw:
        raise OfficeValidationError("column name cannot be empty")
    wanted = _fold_heading(wanted_raw)
    if wanted:
        exact = [
            (i, column_letter(i), h.strip())
            for i, h in enumerate(headers, 1)
            if h.strip() and _fold_heading(h) == wanted
        ]
        if len(exact) == 1:
            return exact[0]
        if len(exact) > 1:
            names = ", ".join(f'"{name}"' for _, _, name in exact[:4])
            raise OfficeValidationError(f'column "{clean(target, 60)}" is ambiguous: {names}')
    if _COL_LETTER_RE.fullmatch(wanted_raw):
        idx = column_index(wanted_raw)
        if not headers or 1 <= idx <= len(headers):
            label = headers[idx - 1].strip() if 1 <= idx <= len(headers) else wanted_raw.upper()
            return idx, column_letter(idx), label or column_letter(idx)
        # Never let a single letter like "D" substring-match "Date" on a 3-column sheet.
        if len(wanted_raw) == 1:
            raise OfficeValidationError(f'no column named "{clean(target, 60)}" in this sheet')
    if wanted:
        partial = [
            (i, column_letter(i), h.strip())
            for i, h in enumerate(headers, 1)
            if h.strip() and wanted in _fold_heading(h)
        ]
        if len(partial) == 1:
            return partial[0]
        if len(partial) > 1:
            names = ", ".join(f'"{name}"' for _, _, name in partial[:4])
            raise OfficeValidationError(f'column "{clean(target, 60)}" is ambiguous: {names}')
    raise OfficeValidationError(f'no column named "{clean(target, 60)}" in this sheet')


def resolve_data_range(
    headers: Sequence[str], row_count: int, target: str, *, include_header: bool = False
) -> tuple[str, int, int]:
    """Resolve a named column or explicit A1 range into ``(a1_range, col_index, last_row)``."""
    stripped = target.strip()
    upper = stripped.upper()
    if _A1_RANGE_RE.fullmatch(upper):
        validated = _validate_a1_range(upper)
        parts = validated.split(":", 1)
        start_col, start_row = _parse_a1_cell(parts[0])
        _end_col, end_row = _parse_a1_cell(parts[1]) if len(parts) == 2 else (start_col, start_row)
        return validated, start_col, end_row
    idx, letter, _label = resolve_column(headers, stripped)
    last_row = max(row_count, 2 if not include_header else 1)
    start_row = 1 if include_header else 2
    if start_row > last_row:
        start_row = last_row
    return f"{letter}{start_row}:{letter}{last_row}", idx, last_row


def parse_row_spec(spec: str, row_count: int | None = None) -> tuple[int, int]:
    """Parse ``"3"`` or ``"2:5"`` into ``(start_row, end_row)`` with strict bounds."""
    match = _ROW_SPEC_RE.fullmatch(spec.strip())
    if not match:
        raise OfficeValidationError('rows must be a row number like "3" or range like "2:5"')
    start = int(match[1])
    end = int(match[2] or match[1])
    if start < 1 or end < start or (end - start + 1) > MAX_ROWS:
        raise OfficeValidationError(f"row range must be increasing and at most {MAX_ROWS} rows")
    if row_count is not None and end > max(row_count, 1):
        raise OfficeValidationError(f"row {end} is past the end of the sheet ({row_count} rows)")
    return start, end


def is_formula_like(text: str, *, allow_numeric_sign: bool = False) -> bool:
    """Return whether ``text`` starts like a spreadsheet formula (formula-injection guard).

    Strips all Unicode whitespace plus BOM and zero-width characters before checking ``=``, ``+``, ``-``,
    and ``@``. When ``allow_numeric_sign`` is true, plain signed numbers such as ``"-5"`` or ``"-10.5"``
    are accepted for filter comparisons.
    """
    stripped = text.lstrip()
    while stripped and (stripped[0].isspace() or stripped[0] in _INVISIBLE_PREFIX_CHARS):
        stripped = stripped[1:]
    if not stripped:
        return False
    if allow_numeric_sign and _NUMERIC_LITERAL_RE.fullmatch(stripped):
        return False
    return stripped.startswith(_FORMULA_PREFIXES)


def build_formula(template: str, cell_range: str) -> str:
    """Build an Excel formula strictly from :data:`FORMULA_TEMPLATES` and a validated A1 range."""
    key = template.strip().upper()
    if key not in FORMULA_TEMPLATES:
        allowed = ", ".join(sorted(FORMULA_TEMPLATES))
        raise OfficeValidationError(f"formula template must be one of: {allowed}")
    upper_range = _validate_a1_range(cell_range, "cell range")
    return FORMULA_TEMPLATES[key].format(range=upper_range)


def backup_document(path: Path) -> Path:
    """Copy a saved document beside itself using CR7's ``name.backup-YYYYMMDD-HHMMSS.ext`` naming."""
    try:
        if path.is_symlink() or not path.is_file():
            raise OfficeError(f'cannot back up "{clean(path.name, 80)}"')
        stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = path.with_name(f"{path.stem}.backup-{stamp}{path.suffix}")
        counter = 1
        while backup.exists():
            backup = path.with_name(f"{path.stem}.backup-{stamp}-{counter}{path.suffix}")
            counter += 1
        shutil.copy2(path, backup)
    except OSError as exc:
        raise OfficeError(f'cannot create backup copy of "{clean(path.name, 80)}"') from exc
    return backup


# --- strict argument validation ------------------------------------------------------------------------------------


def _reject_constant(value: str) -> Any:
    raise OfficeValidationError(f"non-standard JSON constant {value!r} is not allowed")


def _clean_str(
    data: Mapping[str, Any],
    key: str,
    *,
    required: bool = False,
    default: str = "",
    max_len: int = MAX_ARG_STR,
    forbid_formula: bool = True,
    allow_numeric_sign: bool = False,
) -> str:
    if key not in data:
        if required:
            raise OfficeValidationError(f'missing required argument "{key}"')
        return default
    raw = data[key]
    if not isinstance(raw, str):
        raise OfficeValidationError(f'"{key}" must be text')
    if "\x00" in raw or len(raw) > max_len:
        raise OfficeValidationError(f'"{key}" has invalid length or characters')
    if required and not raw.strip():
        raise OfficeValidationError(f'"{key}" cannot be empty')
    if _FORBIDDEN_TEXT_RE.search(raw):
        raise OfficeValidationError(f'"{key}" contains a disallowed Office command')
    if forbid_formula and is_formula_like(raw, allow_numeric_sign=allow_numeric_sign):
        raise OfficeValidationError(f'"{key}" cannot start with a formula prefix ("=", "+", "-", "@")')
    return raw


def _clean_bool(data: Mapping[str, Any], key: str, *, default: bool | None = None) -> bool | None:
    if key not in data:
        return default
    raw = data[key]
    if not isinstance(raw, bool):
        raise OfficeValidationError(f'"{key}" must be true or false')
    return raw


def _clean_int(
    data: Mapping[str, Any], key: str, *, required: bool = False, default: int = 0, min_val: int = 0, max_val: int = 100
) -> int:
    if key not in data:
        if required:
            raise OfficeValidationError(f'missing required argument "{key}"')
        return default
    raw = data[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise OfficeValidationError(f'"{key}" must be an integer')
    if not min_val <= raw <= max_val:
        raise OfficeValidationError(f'"{key}" must be between {min_val} and {max_val}')
    return raw


def _clean_enum(data: Mapping[str, Any], key: str, allowed: Sequence[str], *, default: str = "") -> str:
    if key not in data:
        if default:
            return default
        raise OfficeValidationError(f'missing required argument "{key}"')
    raw = data[key]
    if not isinstance(raw, str):
        raise OfficeValidationError(f'"{key}" must be one of: {", ".join(allowed)}')
    folded = raw.strip().casefold()
    if folded not in {item.casefold() for item in allowed}:
        raise OfficeValidationError(f'"{key}" must be one of: {", ".join(allowed)}')
    return folded


def _check_keys(data: Mapping[str, Any], allowed: set[str], op: str) -> None:
    extra = sorted(set(data) - allowed)
    if extra:
        raise OfficeValidationError(f"{op}: unexpected argument(s): {', '.join(extra)}")


def parse_and_validate(op: str, raw_args: str | Mapping[str, Any]) -> tuple[str, dict[str, Any]]:
    """Validate an Office ``op`` name and its JSON arguments against the fixed allow-list.

    Raises:
        OfficeValidationError: if ``op`` is disallowed, JSON is malformed, or any argument is invalid or unsafe.
    """
    if not isinstance(op, str) or op not in OP_APP:
        raise OfficeValidationError(f'unknown or disallowed Office operation "{clean(str(op), 40)}"')
    if isinstance(raw_args, str):
        if len(raw_args) > MAX_ARG_JSON:
            raise OfficeValidationError("office arguments are too long")
        try:
            from openskydive.tools import InvalidCallError, strict_json  # tools imports this module at load time

            parsed = strict_json(raw_args)
        except InvalidCallError as exc:
            raise OfficeValidationError(f"office arguments must be valid JSON: {exc}") from exc
    elif isinstance(raw_args, Mapping):
        parsed = dict(raw_args)
    else:
        raise OfficeValidationError("office arguments must be a JSON object")
    if not isinstance(parsed, dict):
        raise OfficeValidationError("office arguments must be a JSON object")
    return op, _VALIDATORS[op](parsed)


def _val_sort(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"column", "order", "sheet"}, "sort")
    return {
        "column": _clean_str(data, "column", required=True, max_len=120),
        "order": _clean_enum(data, "order", ("asc", "desc"), default="asc"),
        "sheet": _clean_str(data, "sheet", max_len=120),
    }


def _val_filter(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"column", "value", "clear", "sheet"}, "filter")
    clear = bool(_clean_bool(data, "clear", default=False))
    column = _clean_str(data, "column", required=not clear, max_len=120)
    return {
        "column": column,
        "value": _clean_str(data, "value", max_len=200, allow_numeric_sign=True),
        "clear": clear,
        "sheet": _clean_str(data, "sheet", max_len=120),
    }


def _val_freeze(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"rows", "cols", "sheet"}, "freeze")
    return {
        "rows": _clean_int(data, "rows", default=1, min_val=0, max_val=MAX_FREEZE),
        "cols": _clean_int(data, "cols", default=0, min_val=0, max_val=MAX_FREEZE),
        "sheet": _clean_str(data, "sheet", max_len=120),
    }


def _val_format_cells(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(
        data, {"column", "range", "sheet", "bold", "italic", "underline", "align", "number_format", "color"}, "format"
    )
    column = _clean_str(data, "column", max_len=120)
    cell_range = _clean_str(data, "range", max_len=40)
    if not column and not cell_range:
        raise OfficeValidationError("format_cells needs a column or range")
    if cell_range:
        cell_range = _validate_a1_range(cell_range, "format_cells range")
    out: dict[str, Any] = {
        "column": column,
        "range": cell_range,
        "sheet": _clean_str(data, "sheet", max_len=120),
    }
    for flag in ("bold", "italic", "underline"):
        if (val := _clean_bool(data, flag)) is not None:
            out[flag] = val
    if "align" in data:
        out["align"] = _clean_enum(data, "align", tuple(_XL_ALIGN))
    if "number_format" in data:
        fmt = _clean_str(data, "number_format", required=True, max_len=30)
        if fmt not in _SAFE_NUMBER_FORMATS:
            raise OfficeValidationError(f"number_format must be one of: {', '.join(sorted(_SAFE_NUMBER_FORMATS))}")
        out["number_format"] = fmt
    if "color" in data:
        color = _clean_str(data, "color", required=True, max_len=10)
        if not _HEX_COLOR_RE.fullmatch(color):
            raise OfficeValidationError("color must be a #RRGGBB hex value")
        out["color"] = color.upper()
    return out


def _val_formula(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"template", "column", "range", "destination", "sheet"}, "formula")
    template = _clean_enum(data, "template", tuple(FORMULA_TEMPLATES)).upper()
    column = _clean_str(data, "column", max_len=120)
    cell_range = _clean_str(data, "range", max_len=40)
    if not column and not cell_range:
        raise OfficeValidationError("formula needs a column or range")
    if cell_range:
        cell_range = _validate_a1_range(cell_range, "formula range")
    dest = _clean_str(data, "destination", max_len=20).strip().upper()
    if dest:
        _parse_a1_cell(dest, "formula destination")
    return {
        "template": template,
        "column": column,
        "range": cell_range,
        "destination": dest,
        "sheet": _clean_str(data, "sheet", max_len=120),
    }


def _val_chart(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"chart_type", "value_column", "category_column", "range", "title", "sheet"}, "chart")
    chart_type = _clean_enum(data, "chart_type", tuple(CHART_TYPES), default="column")
    value_column = _clean_str(data, "value_column", max_len=120)
    cell_range = _clean_str(data, "range", max_len=40)
    if not value_column and not cell_range:
        raise OfficeValidationError("chart needs a value_column or range")
    if cell_range:
        cell_range = _validate_a1_range(cell_range, "chart range")
    return {
        "chart_type": chart_type,
        "value_column": value_column,
        "category_column": _clean_str(data, "category_column", max_len=120),
        "range": cell_range,
        "title": _clean_str(data, "title", max_len=120),
        "sheet": _clean_str(data, "sheet", max_len=120),
    }


def _val_delete_rows(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"rows", "sheet"}, "delete_rows")
    rows = _clean_str(data, "rows", required=True, max_len=30)
    start, end = parse_row_spec(rows)
    return {"rows": f"{start}:{end}" if start != end else str(start), "sheet": _clean_str(data, "sheet", max_len=120)}


def _val_delete_sheet(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"sheet"}, "delete_sheet")
    return {"sheet": _clean_str(data, "sheet", required=True, max_len=120)}


def _val_find_replace(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"find", "replace", "match_case", "whole_word"}, "find_replace")
    replacement = _clean_str(data, "replace", max_len=200, forbid_formula=False)
    # Word expands ^c (clipboard), ^d, ^g, etc. even with MatchWildcards=False.
    if "^" in replacement:
        raise OfficeValidationError('replace cannot contain "^" special Word codes')
    return {
        "find": _clean_str(data, "find", required=True, max_len=200, forbid_formula=False),
        "replace": replacement,
        "match_case": bool(_clean_bool(data, "match_case", default=False)),
        "whole_word": bool(_clean_bool(data, "whole_word", default=False)),
    }


def _val_style(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"target", "style_name", "bold", "italic", "underline", "align"}, "style")
    out: dict[str, Any] = {"target": _clean_enum(data, "target", ("title", "heading", "selection", "document"))}
    if "style_name" in data:
        out["style_name"] = _clean_enum(data, "style_name", tuple(_WD_BUILTIN_STYLES))
    for flag in ("bold", "italic", "underline"):
        if (val := _clean_bool(data, flag)) is not None:
            out[flag] = val
    if "align" in data:
        out["align"] = _clean_enum(data, "align", tuple(_WD_ALIGN))
    return out


def _val_page_numbers(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"position", "align"}, "page_numbers")
    return {
        "position": _clean_enum(data, "position", ("bottom", "top"), default="bottom"),
        "align": _clean_enum(data, "align", tuple(_WD_PAGE_ALIGN), default="center"),
    }


def _val_add_slide(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"title", "position", "body"}, "add_slide")
    return {
        "title": _clean_str(data, "title", required=True, max_len=160),
        "position": _clean_enum(data, "position", ("after", "end", "before"), default="after"),
        "body": _clean_str(data, "body", max_len=1000, forbid_formula=False),
    }


def _val_paste_chart(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"chart_title", "sheet", "slide_index"}, "paste_chart")
    out: dict[str, Any] = {
        "chart_title": _clean_str(data, "chart_title", max_len=120),
        "sheet": _clean_str(data, "sheet", max_len=120),
    }
    if "slide_index" in data:
        out["slide_index"] = _clean_int(data, "slide_index", min_val=1, max_val=MAX_SLIDE_INDEX)
    return out


def _val_delete_slide(data: dict[str, Any]) -> dict[str, Any]:
    _check_keys(data, {"slide_index"}, "delete_slide")
    return {"slide_index": _clean_int(data, "slide_index", required=True, min_val=1, max_val=MAX_SLIDE_INDEX)}


_VALIDATORS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "sort": _val_sort,
    "filter": _val_filter,
    "freeze": _val_freeze,
    "format_cells": _val_format_cells,
    "formula": _val_formula,
    "chart": _val_chart,
    "delete_rows": _val_delete_rows,
    "delete_sheet": _val_delete_sheet,
    "find_replace": _val_find_replace,
    "style": _val_style,
    "page_numbers": _val_page_numbers,
    "add_slide": _val_add_slide,
    "paste_chart": _val_paste_chart,
    "delete_slide": _val_delete_slide,
}


# --- allow-listed operation execution ------------------------------------------------------------------------------


def _with_undo(
    handle: Any,
    label: str,
    fn: Callable[[], str],
    *,
    allow_backup: bool = True,
) -> OfficeResult:
    """Wrap ``fn`` in one native undo record when supported, else copy a saved file backup."""
    if handle.begin_undo(f"OpenSkyDive: {label}"):
        try:
            message = fn()
        finally:
            handle.end_undo()
        return OfficeResult(True, message, undo_mode="native")
    backup: Path | None = None
    doc_path: Path | None = getattr(handle, "path", None)
    if allow_backup and doc_path is not None:
        try:
            is_saved = doc_path.is_file()
        except OSError as exc:
            raise OfficeError(f'cannot access "{clean(doc_path.name, 80)}" to create a backup copy') from exc
        if is_saved:
            backup = backup_document(doc_path)
    message = fn()
    if backup is not None:
        return OfficeResult(True, f"{message} Backup saved as {backup.name}.", backup=backup, undo_mode="backup")
    return OfficeResult(
        True,
        f"{message} No backup file was created because the document is not saved yet.",
        undo_mode="none",
    )


def _excel_sheet(handle: ExcelHandle, args: dict[str, Any]) -> str:
    requested = args.get("sheet", "")
    if not requested:
        return handle.active_sheet
    target = _fold_heading(requested)
    for name in handle.sheet_names:
        if _fold_heading(name) == target:
            return name
    raise OfficeValidationError(f'no sheet named "{clean(requested, 60)}"')


def _op_sort(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    col_idx, _letter, label = resolve_column(excel.headers(sheet), args["column"])
    descending = args["order"] == "desc"
    order_text = "newest/largest first" if descending else "oldest/smallest first"

    def run() -> str:
        excel.sort(sheet, col_idx, descending)
        return f"Sorted {sheet} by {label} ({order_text})."

    return _with_undo(excel, "sort", run)


def _op_filter(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    if args["clear"]:

        def clear_run() -> str:
            excel.filter(sheet, None, "", True)
            return f"Cleared filters on {sheet}."

        return _with_undo(excel, "filter", clear_run)
    col_idx, _letter, label = resolve_column(excel.headers(sheet), args["column"])
    value = args["value"]
    desc = f'Filtered {sheet} on {label} = "{clean(value, 60)}".' if value else f"Turned on filter for {sheet}."

    def run() -> str:
        excel.filter(sheet, col_idx, value, False)
        return desc

    return _with_undo(excel, "filter", run)


def _op_freeze(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    rows, cols = int(args["rows"]), int(args["cols"])
    desc = (
        f"Unfroze panes on {sheet}." if rows == 0 and cols == 0 else f"Froze {rows} row(s), {cols} col(s) on {sheet}."
    )

    def run() -> str:
        excel.freeze(sheet, rows, cols)
        return desc

    return _with_undo(excel, "freeze", run)


def _op_format_cells(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    target = args["range"] or args["column"]
    cell_range, _col_idx, _last = resolve_data_range(
        excel.headers(sheet), excel.row_count(sheet), target, include_header=True
    )
    style: dict[str, Any] = {
        k: args[k] for k in ("bold", "italic", "underline", "align", "number_format", "color") if k in args
    }

    def run() -> str:
        excel.format_cells(sheet, cell_range, style)
        return f"Formatted {cell_range} on {sheet}."

    return _with_undo(excel, "format_cells", run)


def _op_formula(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    target = args["range"] or args["column"]
    data_range, col_idx, last_row = resolve_data_range(
        excel.headers(sheet), excel.row_count(sheet), target, include_header=False
    )
    formula_text = build_formula(args["template"], data_range)
    if args["destination"]:
        destination = args["destination"]
    else:
        if last_row + 1 > _MAX_EXCEL_ROW:
            raise OfficeValidationError(
                f"formula needs an explicit destination because row {last_row + 1} is past Excel's last row"
            )
        destination = f"{column_letter(col_idx)}{last_row + 1}"

    def run() -> str:
        excel.formula(sheet, destination, formula_text)
        return f"Inserted {formula_text} at {destination} on {sheet}."

    return _with_undo(excel, "formula", run)


def _op_chart(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    headers = excel.headers(sheet)
    rows = max(excel.row_count(sheet), 2)
    if args["range"]:
        data_range = args["range"]
    else:
        _val_idx, val_letter, _val_label = resolve_column(headers, args["value_column"])
        if args["category_column"]:
            _cat_idx, cat_letter, _cat_label = resolve_column(headers, args["category_column"])
            data_range = f"{cat_letter}1:{cat_letter}{rows},{val_letter}1:{val_letter}{rows}"
        else:
            data_range = f"{val_letter}1:{val_letter}{rows}"
    chart_type_id = CHART_TYPES[args["chart_type"]]
    title = args["title"]
    desc = f"Created {args['chart_type']} chart ({data_range}) on {sheet}."

    def run() -> str:
        excel.chart(sheet, chart_type_id, data_range, title)
        return desc

    return _with_undo(excel, "chart", run)


def _op_delete_rows(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    start_row, end_row = parse_row_spec(args["rows"], excel.row_count(sheet))
    label = f"row {start_row}" if start_row == end_row else f"rows {start_row} to {end_row}"

    def run() -> str:
        excel.delete_rows(sheet, start_row, end_row)
        return f"Deleted {label} on {sheet}."

    return _with_undo(excel, "delete_rows", run)


def _op_delete_sheet(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    sheet = _excel_sheet(excel, args)
    if len(excel.sheet_names) <= 1:
        raise OfficeError("cannot delete the only sheet in the workbook")

    def run() -> str:
        excel.delete_sheet(sheet)
        return f'Deleted sheet "{sheet}".'

    return _with_undo(excel, "delete_sheet", run)


def _op_find_replace(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    word: WordHandle = backend.attach("word")
    find_text, replace_text = args["find"], args["replace"]
    match_case, whole_word = bool(args["match_case"]), bool(args["whole_word"])

    def run() -> str:
        count = word.find_replace(find_text, replace_text, match_case, whole_word)
        if count == 0:
            return f"No occurrences found in {word.name}."
        if count < 0:
            return f"Replaced occurrences in {word.name}."
        return f"Replaced {count} occurrence(s) in {word.name}."

    return _with_undo(word, "find_replace", run)


def _op_style(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    word: WordHandle = backend.attach("word")
    target = args["target"]
    style: dict[str, Any] = {k: args[k] for k in ("style_name", "bold", "italic", "underline", "align") if k in args}

    def run() -> str:
        word.style(target, style)
        return f"Updated {target} style in {word.name}."

    return _with_undo(word, "style", run)


def _op_page_numbers(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    word: WordHandle = backend.attach("word")
    position = args["position"]
    align_code = _WD_PAGE_ALIGN[args["align"]]

    def run() -> str:
        word.page_numbers(position, align_code)
        return f"Added page numbers ({position}, {args['align']})."

    return _with_undo(word, "page_numbers", run)


def _op_add_slide(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    ppt: PowerPointHandle = backend.attach("powerpoint")
    title, position, body = args["title"], args["position"], args["body"]

    def run() -> str:
        index = ppt.add_slide(title, position, body)
        return f'Added slide {index} titled "{clean(title, 60)}".'

    return _with_undo(ppt, "add_slide", run)


def _op_paste_chart(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    excel: ExcelHandle = backend.attach("excel")
    ppt: PowerPointHandle = backend.attach("powerpoint")
    copied_name = excel.copy_chart(args["chart_title"], args["sheet"])
    slide_index = args.get("slide_index")

    def run() -> str:
        target = ppt.paste_chart(slide_index)
        return f'Pasted chart "{clean(copied_name, 60)}" onto slide {target}.'

    result = _with_undo(ppt, "paste_chart", run)
    return OfficeResult(
        result.ok,
        result.message,
        backup=result.backup,
        undo_mode=result.undo_mode,
        note="The clipboard now holds the copied chart.",
    )


def _op_delete_slide(backend: OfficeBackend, args: dict[str, Any]) -> OfficeResult:
    ppt: PowerPointHandle = backend.attach("powerpoint")
    slide_index = int(args["slide_index"])

    def run() -> str:
        ppt.delete_slide(slide_index)
        return f"Deleted slide {slide_index}."

    return _with_undo(ppt, "delete_slide", run)


_OPERATIONS: dict[str, Callable[[OfficeBackend, dict[str, Any]], OfficeResult]] = {
    "sort": _op_sort,
    "filter": _op_filter,
    "freeze": _op_freeze,
    "format_cells": _op_format_cells,
    "formula": _op_formula,
    "chart": _op_chart,
    "delete_rows": _op_delete_rows,
    "delete_sheet": _op_delete_sheet,
    "find_replace": _op_find_replace,
    "style": _op_style,
    "page_numbers": _op_page_numbers,
    "add_slide": _op_add_slide,
    "paste_chart": _op_paste_chart,
    "delete_slide": _op_delete_slide,
}


def execute(backend: OfficeBackend, op: str, args: Mapping[str, Any] | str) -> OfficeResult:
    """Validate and execute one allow-listed Office operation through ``backend``."""
    clean_op, clean_args = parse_and_validate(op, args)
    return _OPERATIONS[clean_op](backend, clean_args)


# --- registry detection (read-only) --------------------------------------------------------------------------------


def detect_installed() -> dict[OfficeApp, str]:
    """Return installed Office apps and their versioned ProgID using read-only registry keys."""
    found: dict[OfficeApp, str] = {}
    try:
        import winreg
    except ImportError:
        return found
    for app, progid in OFFICE_PROGIDS.items():
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CLASSES_ROOT):
            subkey = rf"SOFTWARE\Classes\{progid}\CurVer" if hive == winreg.HKEY_LOCAL_MACHINE else rf"{progid}\CurVer"
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _kind = winreg.QueryValueEx(key, "")
                    if isinstance(val, str) and val.strip():
                        found[app] = val.strip()
                        break
            except OSError:
                continue
    return found


# --- real COM backend (STA worker thread, GetActiveObject only) ----------------------------------------------------


def _hex_to_bgr(color: str) -> int:
    red = int(color[1:3], 16)
    green = int(color[3:5], 16)
    blue = int(color[5:7], 16)
    return red + (green << 8) + (blue << 16)


def _saved_path(full_name: str) -> Path | None:
    if not full_name:
        return None
    candidate = Path(full_name)
    return candidate if candidate.is_absolute() and candidate.is_file() else None


_OFFICE_SUFFIXES = frozenset(
    {".xlsx", ".xlsm", ".xls", ".xlsb", ".csv", ".docx", ".doc", ".docm", ".pptx", ".ppt", ".pptm"}
)
_OFFICE_MODE_PATTERN = r"(?:\s+\[(?:read-only|compatibility mode|protected view|group|shared)\])?"


def doc_name_matches_title(doc_name: str, window_title: str) -> bool:
    """Return whether a COM document name matches an Office window title (with or without file extension).

    Matches only at the start of the title (after any unsaved ``*`` marker), optionally followed by a known
    bracketed Office mode tag and ``" - "`` app/status suffixes, so prefixed or suffixed filenames never match.
    """
    doc_clean = doc_name.strip().casefold()
    title_clean = window_title.strip().casefold()
    if not doc_clean or not title_clean:
        return False
    lead = title_clean.lstrip("*").strip()
    stem = Path(doc_clean).stem if Path(doc_clean).suffix in _OFFICE_SUFFIXES else doc_clean
    candidates = (doc_clean, stem) if stem != doc_clean else (doc_clean,)
    return any(
        re.fullmatch(rf"{re.escape(candidate)}{_OFFICE_MODE_PATTERN}(?:\s+-\s+.*)?", lead) is not None
        for candidate in candidates
    )


def _com_window_hwnd(app: OfficeApp, app_obj: Any) -> int:
    """Read the active Office window HWND on the COM STA thread; return ``0`` if unavailable."""
    with contextlib.suppress(Exception):
        if app == "excel":
            return int(app_obj.Hwnd)
        if app == "word":
            return int(app_obj.ActiveWindow.Hwnd)
        return int(app_obj.ActiveWindow.HWND)
    return 0


class _ComWorker(threading.Thread):
    """Runs Office COM calls sequentially in a single-threaded apartment (STA)."""

    def __init__(self) -> None:
        super().__init__(name="office-com", daemon=True)
        self._jobs: queue.SimpleQueue[tuple[Callable[[], Any], concurrent.futures.Future[Any]] | None] = (
            queue.SimpleQueue()
        )
        self.hung = False
        self.start()

    def run(self) -> None:
        import comtypes

        comtypes.CoInitializeEx(comtypes.COINIT_APARTMENTTHREADED)
        try:
            while (job := self._jobs.get()) is not None:
                fn, future = job
                if future.set_running_or_notify_cancel():
                    try:
                        future.set_result(fn())
                    except Exception as exc:  # noqa: BLE001 - forwarded across thread boundary
                        future.set_exception(exc)
        finally:
            with contextlib.suppress(Exception):
                comtypes.CoUninitialize()

    def call_async(self, fn: Callable[[], Any]) -> None:
        """Queue ``fn`` on the STA worker thread without waiting for its result."""
        future: concurrent.futures.Future[Any] = concurrent.futures.Future()
        self._jobs.put((fn, future))

    def call(self, fn: Callable[[], T], timeout: float = COM_TIMEOUT_S) -> T:
        future: concurrent.futures.Future[T] = concurrent.futures.Future()
        self._jobs.put((fn, future))
        try:
            return future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            self.hung = True
            raise OfficeError("Office did not answer in time") from exc


class _ComExcelHandle:
    """Thin COM wrapper around an already-open Excel workbook."""

    def __init__(self, worker: _ComWorker, app_obj: Any, wb: Any) -> None:
        self._w = worker
        self._app = app_obj
        self._wb = wb

        def load_meta() -> tuple[str, Path | None, list[str], str]:
            name = str(wb.Name)
            full_name = str(getattr(wb, "FullName", ""))
            sheets = [str(wb.Worksheets.Item(i).Name) for i in range(1, int(wb.Worksheets.Count) + 1)]
            active = str(wb.ActiveSheet.Name)
            return name, _saved_path(full_name), sheets, active

        self.name, self.path, self.sheet_names, self.active_sheet = self._w.call(load_meta)

    def _ws(self, sheet: str) -> Any:
        name = sheet or self.active_sheet
        return self._wb.Worksheets.Item(name)

    def headers(self, sheet: str = "") -> list[str]:
        def read() -> list[str]:
            ws = self._ws(sheet)
            used = ws.UsedRange
            start_row = int(used.Row)
            start_col = int(used.Column)
            if start_col < 1 or start_col > _MAX_EXCEL_COL:
                raise OfficeError("sheet columns are outside Excel bounds")
            cols = min(int(used.Columns.Count), MAX_COLS)
            leading = [""] * (start_col - 1)
            values = ["" if (v := ws.Cells(start_row, start_col + c).Value) is None else str(v) for c in range(cols)]
            return leading + values

        return self._w.call(read)

    def row_count(self, sheet: str = "") -> int:
        def read() -> int:
            ws = self._ws(sheet)
            used = ws.UsedRange
            return int(used.Row) + int(used.Rows.Count) - 1

        return self._w.call(read)

    def begin_undo(self, label: str) -> bool:
        return False

    def end_undo(self) -> None:
        return None

    def sort(self, sheet: str, col_index: int, descending: bool) -> None:
        def run() -> None:
            ws = self._ws(sheet)
            used = ws.UsedRange
            start_row = int(used.Row)
            order = _SORT_DESC if descending else _SORT_ASC
            used.Sort(Key1=ws.Cells(start_row, col_index), Order1=order, Header=_XL_YES)

        self._w.call(run)

    def filter(self, sheet: str, col_index: int | None, value: str, clear: bool) -> None:
        def run() -> None:
            ws = self._ws(sheet)
            if clear:
                ws.AutoFilterMode = False
                return
            used = ws.UsedRange
            if value:
                start_col = int(used.Column)
                col_count = int(used.Columns.Count)
                if col_index is None:
                    raise OfficeValidationError("filter requires a column when value is set")
                field_index = col_index - start_col + 1
                if not 1 <= field_index <= col_count:
                    raise OfficeValidationError(f"column {col_index} is outside the sheet's used range")
                used.AutoFilter(Field=field_index, Criteria1=value)
            else:
                used.AutoFilter()

        self._w.call(run)

    def freeze(self, sheet: str, rows: int, cols: int) -> None:
        def run() -> None:
            ws = self._ws(sheet)
            ws.Activate()
            win = self._app.ActiveWindow
            win.FreezePanes = False
            win.SplitRow = rows
            win.SplitColumn = cols
            win.FreezePanes = bool(rows or cols)

        self._w.call(run)

    def format_cells(self, sheet: str, cell_range: str, style: Mapping[str, Any]) -> None:
        def run() -> None:
            rng = self._ws(sheet).Range(cell_range)
            if "bold" in style:
                rng.Font.Bold = bool(style["bold"])
            if "italic" in style:
                rng.Font.Italic = bool(style["italic"])
            if "underline" in style:
                rng.Font.Underline = bool(style["underline"])
            if "align" in style:
                rng.HorizontalAlignment = _XL_ALIGN[style["align"]]
            if "number_format" in style:
                rng.NumberFormat = style["number_format"]
            if "color" in style:
                rng.Font.Color = _hex_to_bgr(style["color"])

        self._w.call(run)

    def formula(self, sheet: str, destination: str, formula: str) -> None:
        def run() -> None:
            self._ws(sheet).Range(destination).Formula = formula

        self._w.call(run)

    def chart(self, sheet: str, chart_type: int, data_range: str, title: str) -> None:
        def run() -> None:
            ws = self._ws(sheet)
            shape = ws.Shapes.AddChart2(-1, chart_type)
            chart_obj = shape.Chart
            chart_obj.SetSourceData(ws.Range(data_range))
            chart_obj.HasTitle = bool(title)
            if title:
                chart_obj.ChartTitle.Text = title

        self._w.call(run)

    def delete_rows(self, sheet: str, start_row: int, end_row: int) -> None:
        def run() -> None:
            self._ws(sheet).Rows(f"{start_row}:{end_row}").Delete()

        self._w.call(run)

    def delete_sheet(self, sheet: str) -> None:
        def run() -> None:
            prev = bool(self._app.DisplayAlerts)
            self._app.DisplayAlerts = False
            try:
                self._ws(sheet).Delete()
            finally:
                self._app.DisplayAlerts = prev

        self._w.call(run)

    def copy_chart(self, chart_title: str = "", sheet: str = "") -> str:
        def run() -> str:
            ws = self._ws(sheet)
            objects = ws.ChartObjects()
            count = int(objects.Count)
            if count == 0:
                raise OfficeError("no chart found on the active Excel sheet")
            target = None
            wanted = chart_title.strip().casefold()
            for i in range(1, count + 1):
                item = objects.Item(i)
                name = str(getattr(item, "Name", ""))
                title_text = ""
                with contextlib.suppress(Exception):
                    if item.Chart.HasTitle:
                        title_text = str(item.Chart.ChartTitle.Text)
                if not wanted or wanted in title_text.casefold() or wanted in name.casefold():
                    target = (item, title_text or name)
                    break
            if target is None:
                raise OfficeError(f'no chart matching "{clean(chart_title, 60)}" found')
            target[0].Copy()
            return target[1]

        return self._w.call(run)


class _ComWordHandle:
    """Thin COM wrapper around an already-open Word document."""

    def __init__(self, worker: _ComWorker, app_obj: Any, doc: Any) -> None:
        self._w = worker
        self._app = app_obj
        self._doc = doc

        def load_meta() -> tuple[str, Path | None]:
            return str(doc.Name), _saved_path(str(getattr(doc, "FullName", "")))

        self.name, self.path = self._w.call(load_meta)
        self._undo_open = False

    def _close_undo_if_open(self) -> None:
        if not self._undo_open:
            return
        self._undo_open = False
        with contextlib.suppress(Exception):
            self._app.UndoRecord.EndCustomRecord()

    def begin_undo(self, label: str) -> bool:
        def run() -> bool:
            record = self._app.UndoRecord
            record.StartCustomRecord(label)
            self._undo_open = True
            return True

        try:
            return self._w.call(run)
        except OfficeError:
            # Timeout: StartCustomRecord may finish on the worker after we stop waiting.
            with contextlib.suppress(Exception):
                self._w.call_async(self._close_undo_if_open)
            return False
        except Exception:  # noqa: BLE001 - fall back to file backup when UndoRecord is unavailable
            return False

    def end_undo(self) -> None:
        with contextlib.suppress(Exception):
            self._w.call(self._close_undo_if_open)

    def find_replace(self, find: str, replace: str, match_case: bool, whole_word: bool) -> int:
        def run() -> int:
            finder = self._doc.Content.Find
            finder.ClearFormatting()
            finder.Replacement.ClearFormatting()
            ok = bool(
                finder.Execute(
                    FindText=find,
                    MatchCase=match_case,
                    MatchWholeWord=whole_word,
                    MatchWildcards=False,
                    ReplaceWith=replace,
                    Replace=_WD_REPLACE_ALL,
                )
            )
            # Word's Find.Execute returns only a boolean hit flag, not the number of replacements.
            return -1 if ok else 0

        return self._w.call(run)

    def style(self, target: str, style: Mapping[str, Any]) -> None:
        def run() -> None:
            if target == "document":
                rng = self._doc.Content
            elif target in {"title", "heading"}:
                rng = self._doc.Paragraphs.Item(1).Range
            else:
                rng = self._app.Selection.Range
            if "style_name" in style:
                rng.Style = _WD_BUILTIN_STYLES[style["style_name"]]
            if "bold" in style:
                rng.Font.Bold = bool(style["bold"])
            if "italic" in style:
                rng.Font.Italic = bool(style["italic"])
            if "underline" in style:
                rng.Font.Underline = bool(style["underline"])
            if "align" in style:
                rng.ParagraphFormat.Alignment = _WD_ALIGN[style["align"]]

        self._w.call(run)

    def page_numbers(self, position: str, align: int) -> None:
        def run() -> None:
            section = self._doc.Sections.Item(1)
            container = (
                section.Headers.Item(_WD_HEADER_FOOTER_PRIMARY)
                if position == "top"
                else section.Footers.Item(_WD_HEADER_FOOTER_PRIMARY)
            )
            container.PageNumbers.Add(align, True)

        self._w.call(run)


class _ComPowerPointHandle:
    """Thin COM wrapper around an already-open PowerPoint presentation."""

    def __init__(self, worker: _ComWorker, app_obj: Any, pres: Any) -> None:
        self._w = worker
        self._app = app_obj
        self._pres = pres

        def load_meta() -> tuple[str, Path | None, int, int]:
            name = str(pres.Name)
            full_name = str(getattr(pres, "FullName", ""))
            slides = int(pres.Slides.Count)
            active_idx = int(app_obj.ActiveWindow.View.Slide.SlideIndex)
            return name, _saved_path(full_name), slides, active_idx

        self.name, self.path, self.slide_count, self.active_slide_index = self._w.call(load_meta)

    def begin_undo(self, label: str) -> bool:
        try:
            self._w.call(lambda: self._app.StartNewUndoEntry())
            return True
        except Exception:  # noqa: BLE001 - fall back to file backup when StartNewUndoEntry is unavailable
            return False

    def end_undo(self) -> None:
        return None

    def add_slide(self, title: str, position: str, body: str) -> int:
        def run() -> int:
            count = int(self._pres.Slides.Count)
            if position == "end":
                index = count + 1
            elif position == "before":
                index = max(1, self.active_slide_index)
            else:
                index = min(count + 1, self.active_slide_index + 1)
            layout = _PP_LAYOUT_TEXT if body else _PP_LAYOUT_TITLE_ONLY
            slide = self._pres.Slides.Add(index, layout)
            slide.Shapes.Title.TextFrame.TextRange.Text = title
            if body and int(slide.Shapes.Placeholders.Count) >= 2:
                slide.Shapes.Placeholders.Item(2).TextFrame.TextRange.Text = body
            return int(slide.SlideIndex)

        return self._w.call(run)

    def paste_chart(self, slide_index: int | None) -> int:
        def run() -> int:
            target = slide_index or self.active_slide_index
            slide = self._pres.Slides.Item(target)
            slide.Shapes.Paste()
            return int(slide.SlideIndex)

        return self._w.call(run)

    def delete_slide(self, slide_index: int) -> None:
        def run() -> None:
            self._pres.Slides.Item(slide_index).Delete()

        self._w.call(run)


class ComOfficeBackend:
    """Real Windows COM backend using ``comtypes.client.GetActiveObject`` only."""

    def __init__(self) -> None:
        self._worker: _ComWorker | None = None
        self._lock = threading.Lock()

    def _get_worker(self) -> _ComWorker:
        with self._lock:
            if self._worker is None or self._worker.hung:
                self._worker = _ComWorker()
            return self._worker

    def detect_installed(self) -> dict[OfficeApp, str]:
        """Return installed Office apps and their versioned ProgIDs."""
        return detect_installed()

    def attach(
        self,
        app: OfficeApp,
        *,
        expected_windows: Sequence[tuple[int, str]] | None = None,
        is_blocked: Callable[[str], bool] | None = None,
    ) -> Any:
        """Attach to an already-running Office instance via ``GetActiveObject``.

        When ``expected_windows`` (pairs of ``(hwnd, title)``) or ``is_blocked`` is supplied, the
        attached COM document is verified inside the STA worker thread before any operation runs.
        """
        progid = OFFICE_PROGIDS[app]
        worker = self._get_worker()

        def connect() -> Any:
            import comtypes
            import comtypes.client

            try:
                app_obj = comtypes.client.GetActiveObject(progid)
            except (comtypes.COMError, OSError) as exc:
                raise OfficeUnavailableError(f"{APP_DISPLAY[app]} is not running or not installed") from exc
            if app == "excel":
                if int(app_obj.Workbooks.Count) == 0:
                    raise OfficeUnavailableError("no Excel workbook is open")
                doc = app_obj.ActiveWorkbook
            elif app == "word":
                if int(app_obj.Documents.Count) == 0:
                    raise OfficeUnavailableError("no Word document is open")
                doc = app_obj.ActiveDocument
            else:
                if int(app_obj.Presentations.Count) == 0:
                    raise OfficeUnavailableError("no PowerPoint presentation is open")
                doc = app_obj.ActivePresentation
            if is_blocked is not None or expected_windows is not None:
                doc_name = str(doc.Name)
                if is_blocked is not None and is_blocked(doc_name):
                    raise OfficeRefusedError("I do not operate banking and payment windows")
                if expected_windows is not None:
                    com_hwnd = _com_window_hwnd(app, app_obj)
                    matched = any(
                        (com_hwnd == 0 or exp_hwnd == 0 or com_hwnd == exp_hwnd)
                        and doc_name_matches_title(doc_name, exp_title)
                        for exp_hwnd, exp_title in expected_windows
                    )
                    if not matched:
                        raise OfficeUnavailableError(
                            f"the running {APP_DISPLAY[app]} document does not match the active window"
                        )
            return app_obj, doc

        try:
            app_obj, doc = worker.call(connect)
            if app == "excel":
                return _ComExcelHandle(worker, app_obj, doc)
            if app == "word":
                return _ComWordHandle(worker, app_obj, doc)
            return _ComPowerPointHandle(worker, app_obj, doc)
        except (OfficeUnavailableError, OfficeRefusedError, OfficeError):
            raise
        except Exception as exc:  # noqa: BLE001 - wrap COM faults in plain user error
            log.warning("Office COM attach failed for %s: %s", app, type(exc).__name__)
            raise OfficeUnavailableError(f"could not attach to {APP_DISPLAY[app]}") from exc
