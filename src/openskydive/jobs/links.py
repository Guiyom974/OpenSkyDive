"""Job: "check these 50 links and mark the broken ones in the sheet".

The links are opened in the browser, not by the app itself, because at runtime the app contacts no other computer (rule
R8). The OpenSkyDive browser reports the real status of a page; without it, only what the page shows can be judged, and
the sheet then says "opened" instead of a number.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openskydive.agent import Result
from openskydive.jobs import cleanup, tabular
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import candidates, choose_file, inside
from openskydive.jobs.world import BrowserError, View
from openskydive.pages import asks_for_human, page_problem, public_address

log = logging.getLogger(__name__)

RESULT = "Link check"
MAX_LINKS = 200
_GONE = re.compile(
    r"\b(?:404|410)\b|(?:page|file|site|article) (?:was |is |could |can)?(?:not|n't) (?:be )?found|"
    r"(?:page|site) (?:no longer|doesn'?t|does not) exists?|page introuvable|seite nicht gefunden",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Verdict:
    """What came of opening one link: ``ok``, ``broken`` or ``unclear``, and the text for the sheet."""

    kind: str
    text: str


def run(job: Job) -> Result:
    """Open every link of a sheet and write its state into a column of its own."""
    path = job.once("file", lambda: cleanup._pick(job))
    if path is None:
        path = choose_file(job, candidates(job, (), cleanup.KINDS), "Which sheet has the links?")
    if not inside(job, path):
        raise JobError(f"{path.name} is outside your folders, so I left it alone")
    cleanup._wait_until_closed(job, path)
    sheet = _open(job, path)
    links = sheet.links()
    if not links:
        raise JobError(f"I found no column with web addresses in {path.name}")
    if len(links) > MAX_LINKS:
        raise JobError(f"{path.name} has {len(links)} links; I check at most {MAX_LINKS} at a time")
    addresses = {row: public_address(text) for row, text in links.items()}
    usable = [a for a in dict.fromkeys(addresses.values()) if a]
    try:
        if usable:
            job.world.browser.allow(usable, path.name)
    except BrowserError as exc:
        raise JobError(f"{exc}. Nothing was changed") from exc
    job.changing()
    backup = job.backup(path)
    found = _check_all(job, usable)
    results = {
        row: found[address] if address else Verdict("broken", "not a public web address")
        for row, address in addresses.items()
    }
    sheet.write({row: verdict.text for row, verdict in results.items()})
    again = _open(job, path).results()
    job.check(
        f"all {len(links)} rows have a result",
        all(again.get(row) == verdict.text for row, verdict in results.items()) and len(results) == len(links),
    )
    broken = [row for row, verdict in results.items() if verdict.kind == "broken"]
    unclear = [row for row, verdict in results.items() if verdict.kind == "unclear"]
    job.note(f"Backup: {backup.name}")
    more = f", {len(unclear)} need a look by you" if unclear else ""
    lines = [f"Row {row}: {results[row].text}" for row in [*broken, *unclear][:15]]
    return job.done(f"I checked {len(links)} links in {path.name}: {len(broken)} are broken{more}.", lines)


def _check_all(job: Job, addresses: Sequence[str]) -> dict[str, Verdict]:
    """Open every address once, and those that failed a second time."""
    found: dict[str, Verdict] = {}
    try:
        for number, address in enumerate(addresses, 1):
            job.tell(f"Checking link {number} of {len(addresses)}")
            found[address] = check(job, address)
        again = [a for a, verdict in found.items() if verdict.kind != "ok"]
        for number, address in enumerate(again, 1):
            job.tell(f"Trying {number} of {len(again)} once more")
            found[address] = check(job, address)
    finally:
        job.world.browser.close_opened()
    return found


def check(job: Job, address: str) -> Verdict:
    """Open one address and say what came of it."""
    try:
        view = job.world.browser.visit(address)
    except BrowserError as exc:
        text = str(exc)
        if "proof that you are" in text:
            return Verdict("unclear", "asks for proof of a human")
        if status := re.search(r"\breturned (\d{3})\b", text):
            return judge(address, int(status[1]), None)
        if re.search(r"tim(?:e|ed) ?out|did not (?:finish )?load|in time", text, re.IGNORECASE):
            return Verdict("broken", "timeout")
        return Verdict("broken", "does not open")
    return judge(address, 0, view)


def judge(address: str, status: int, view: View | None) -> Verdict:
    """Return the verdict for a status, or for what the page shows when there is no status."""
    if status in {401, 403, 429} or status >= 500:
        # The page is there, but does not let this visitor in, or its server has trouble now.
        return Verdict("unclear", f"status {status}")
    if status >= 400:
        return Verdict("broken", f"broken, status {status}")
    if view is None:
        return Verdict("unclear", "no answer")
    if page_problem(view.text, [link.address for link in view.links]):
        return Verdict("broken", "does not open")
    if asks_for_human(view.title, view.text):
        return Verdict("unclear", "asks for proof of a human")
    if _GONE.search(view.title) or (len(view.text) < 1500 and _GONE.search(view.text)):
        return Verdict("broken", "broken, page not found")
    if _place(view.address) != _place(address):
        return Verdict("ok", f"ok, redirects to {view.address[:200]}")
    return Verdict("ok", "ok")


def _place(address: str) -> str:
    """Return an address without what differs between two spellings of the same page."""
    return re.sub(r"^https?://(?:www\.)?|/$|#.*$", "", address.strip().casefold())


def _open(job: Job, path: Path) -> _CsvLinks | _XlsxLinks:
    try:
        return _CsvLinks(path) if path.suffix.lower() == ".csv" else _XlsxLinks(job, path)
    except (OSError, ValueError, KeyError) as exc:
        raise JobError(f"I could not read {path.name}: {exc}. Nothing was changed") from exc


def _is_link(text: str) -> bool:
    return bool(re.match(r"(?:https?://|www\.)\S+$", text.strip(), re.IGNORECASE))


def _link_column(rows: Sequence[Sequence[str]]) -> int | None:
    """Return the column with the most web addresses."""
    width = max((len(r) for r in rows), default=0)
    counts: list[int] = [sum(1 for r in rows if i < len(r) and _is_link(r[i])) for i in range(width)]
    most = max(counts, default=0)
    return counts.index(most) if most else None


class _CsvLinks:
    """The link column of a CSV file and the column for the results."""

    def __init__(self, path: Path) -> None:
        self._path, self._table = path, tabular.read_csv(path)
        rows = self._table.rows
        self._at = _link_column(rows)
        first = next(
            (i for i, r in enumerate(rows) if self._at is not None and _is_link("".join(r[self._at : self._at + 1]))), 0
        )  # noqa: E501
        # The row above the first link holds the names, if there is one.
        self._top = first - 1
        head = rows[self._top] if self._top >= 0 else []
        self._result = head.index(RESULT) if RESULT in head else max((len(r) for r in rows), default=0)

    def links(self) -> dict[int, str]:
        """Return the text of the link in every row that has one, by row number."""
        if self._at is None:
            return {}
        rows = self._table.rows[self._top + 1 :]
        return {
            n: r[self._at].strip()
            for n, r in enumerate(rows, self._top + 2)
            if len(r) > self._at and r[self._at].strip()
        }

    def write(self, results: dict[int, str]) -> None:
        """Write the results next to the links and save the file in one go."""
        for number, row in enumerate(self._table.rows, 1):
            text = RESULT if number == self._top + 1 else results.get(number, "")
            row += [""] * (self._result + 1 - len(row))
            row[self._result] = text
        fresh = self._path.with_name(f".{self._path.stem}.new{self._path.suffix}")
        fresh.write_text(self._table.text(), encoding=self._table.encoding, newline="")
        fresh.replace(self._path)

    def results(self) -> dict[int, str]:
        """Return the results that the file holds, by row number."""
        return {n: r[self._result] for n, r in enumerate(self._table.rows, 1) if len(r) > self._result}


class _XlsxLinks:
    """The same for an Excel workbook; broken links get a red cell."""

    def __init__(self, job: Job, path: Path) -> None:
        from zipfile import ZipFile  # noqa: PLC0415

        import openpyxl  # noqa: PLC0415

        with ZipFile(path) as archive:
            parts = archive.namelist()
        if lost := sorted({w for s, w in cleanup._LOST.items() if any(p.startswith(s) for p in parts)}):
            raise ValueError(f"it has {' and '.join(lost)}, which I would lose when saving it")
        self._path = path
        self._book = openpyxl.load_workbook(path, keep_vba=path.suffix.lower() == ".xlsm")
        best: tuple[int, Any] = (0, None)
        for sheet in self._book.worksheets:
            rows = self._texts(sheet)
            at = _link_column(rows)
            count = sum(1 for r in rows if at is not None and _is_link(r[at]))
            if count > best[0]:
                best = (count, sheet)
        self._sheet = best[1] or self._book.active
        self._rows = self._texts(self._sheet)
        self._at = _link_column(self._rows)
        first = next((i for i, r in enumerate(self._rows) if self._at is not None and _is_link(r[self._at])), 0)
        self._top = first - 1
        head = self._rows[self._top] if self._top >= 0 else []
        self._result = head.index(RESULT) if RESULT in head else len(self._rows[0]) if self._rows else 0

    @staticmethod
    def _texts(sheet: Any) -> list[list[str]]:
        """Return the cells as text; a cell that says "website" and links somewhere counts with its address."""
        return [
            [str((c.hyperlink.target if c.hyperlink and c.hyperlink.target else c.value) or "") for c in row]
            for row in sheet.iter_rows()
        ]

    def links(self) -> dict[int, str]:
        """Return the text of the link in every row that has one, by row number."""
        if self._at is None:
            return {}
        rows = self._rows[self._top + 1 :]
        return {n: r[self._at].strip() for n, r in enumerate(rows, self._top + 2) if r[self._at].strip()}

    def write(self, results: dict[int, str]) -> None:
        """Write the results next to the links and save the workbook in one go."""
        from openpyxl.styles import PatternFill  # noqa: PLC0415

        column = self._result + 1
        if self._top >= 0:
            self._sheet.cell(self._top + 1, column).value = RESULT
        for number, text in results.items():
            cell = self._sheet.cell(number, column)
            cell.value = text
            good = text.startswith("ok")
            cell.fill = PatternFill(None) if good else PatternFill("solid", start_color="F8CBAD", end_color="F8CBAD")
        fresh = self._path.with_name(f".{self._path.stem}.new{self._path.suffix}")
        self._book.save(fresh)
        fresh.replace(self._path)

    def results(self) -> dict[int, str]:
        """Return the results that the workbook holds, by row number."""
        return {n: r[self._result] for n, r in enumerate(self._rows, 1) if len(r) > self._result}
