"""Runs an approved macro: fills in the inputs, counts the turns of loops, skips, notes errors, pauses and previews.

The order of events is decided here and never by a model. Plain requests inside a macro go to the agent, which plans
them like any other request.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal, Protocol, TypeVar
from urllib.parse import urlsplit

from openskydive.agent import Result, Watch
from openskydive.desktop import NeedsFreshLookError
from openskydive.downloads import (
    DownloadError,
    default_roots,
    downloads_folder,
    file_away,
    snapshot,
    target_folder,
    wait_for_new_file,
)
from openskydive.errands import Mail
from openskydive.extract import Chooser, pick
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.helpers import holds_secret as looks_like_key
from openskydive.inputs import InputError
from openskydive.macros import (
    MAX_TURNS,
    PAGE_VALUES,
    ClickResult,
    Condition,
    Download,
    DraftMail,
    Extract,
    Fill,
    If,
    Loop,
    Macro,
    MacroError,
    OpenPage,
    Request,
    SetCell,
    Wait,
    WriteField,
    fill,
    placeholders,
    step_text,
)
from openskydive.macros import Step as MacroStep
from openskydive.pages import is_address, public_address
from openskydive.policy import holds_secret
from openskydive.sheets import SheetRef, Table, find_sheet, heading
from openskydive.state import clean
from openskydive.tables import FileRef, LocalFiles, TableError, local_ref
from openskydive.uia import UiaError
from openskydive.webdesk import StepError

log = logging.getLogger(__name__)

# So many failures in a row mean that something general is wrong, such as a lost connection.
MAX_FAILURES_IN_A_ROW = 3
# How often the user may take the mouse during one step before the step counts as failed.
MAX_INTERRUPTIONS = 5
RESUME_AFTER_S = 1.5
MAX_LISTED = 8
MAX_CELL = 500
# Rows shown in the one question before typing rows into a form.
PREVIEW_ROWS = 3

State = Literal["done", "skipped", "failed", "planned"]


class Desk(Protocol):
    """The part of :class:`openskydive.webdesk.WebDesk` used here; tests replace it."""

    def open_tabs(self) -> frozenset[tuple[int, ...]]:
        """Return the identities of all browser tabs."""

    def close_new_tabs(self, before: frozenset[tuple[int, ...]]) -> None:
        """Close the tabs opened since."""

    def close_editors(self) -> None:
        """Close the editors of sheets."""

    def allow_addresses(self, addresses: frozenset[str], source: str) -> None:
        """Ask once for all addresses of a run."""

    def open_address(self, url: str) -> str:
        """Open a page and wait until it is there."""

    def click_result(self, name: str = "") -> str:
        """Click a link, or the first result."""

    def page_values(self) -> dict[str, str]:
        """Return title, address and text of the page in front."""

    def settle(self) -> None:
        """Wait until the page is still."""

    def wait_for(self, text: str) -> None:
        """Wait until the window says a text."""

    def write_field(self, name: str, text: str, mode: str) -> bool:
        """Write into a field by its name."""

    def read_sheet(self, ref: SheetRef) -> Table:
        """Read a sheet."""

    def sheet_called(self, title: str) -> SheetRef | None:
        """Find an open sheet by its title."""

    def write_cell(
        self, ref: SheetRef, table: Table, row: int, letter: str, text: str, *, column: str, counted: bool
    ) -> None:
        """Write into one cell."""

    def allow_typing(self, mapping: str, rows: int, source: str, texts: frozenset[str]) -> None:
        """Ask once whether the mapped cells may be typed into a form."""

    def draft_row_mail(self, mail: Mail, address: str) -> None:
        """Leave a mail as a draft in Gmail."""


@dataclass
class MacroTools:
    """What the newer steps need besides the browser (CR3 to CR5). Tests replace all of it."""

    # Picks one of several lines that may hold a value (extract); None writes nothing when it is not clear.
    choose: Chooser | None = None
    # Writes a mail about a matter from a few facts (draft_mail).
    write_mail: Callable[[str, list[str]], Mail] | None = None
    # Where files may be saved, and where the browser puts downloads (download).
    roots: Callable[[], list[Path]] = default_roots
    downloads: Callable[[], Path] = downloads_folder
    wait_download: Callable[[Path, set[str], Callable[[], None]], Path] = wait_for_new_file


class Pause:
    """Lets another thread hold a running macro between two steps and let it go on."""

    def __init__(self) -> None:
        """Start unpaused."""
        self._go = threading.Event()
        self._go.set()

    @property
    def on(self) -> bool:
        """Whether the macro is held, or will be after the current step."""
        return not self._go.is_set()

    def hold(self) -> None:
        """Hold the macro after its current step."""
        self._go.clear()

    def release(self) -> None:
        """Let it go on."""
        self._go.set()

    def wait(self, check: Callable[[], None], tell: Callable[[], None]) -> None:
        """Return once the macro may go on; ``check`` may raise to end it, ``tell`` is called if it has to wait."""
        if self._go.is_set():
            return
        tell()
        while not self._go.wait(0.1):
            check()


@dataclass(frozen=True)
class Turn:
    """What became of one turn of a loop."""

    index: int
    # The row of the sheet; 0 for a plain repetition.
    row: int
    state: State
    note: str = ""

    def place(self) -> str:
        """Name the turn for the user."""
        return f"row {self.row}" if self.row else f"turn {self.index}"


@dataclass
class _Run:
    """The state of one run."""

    macro: Macro
    values: dict[str, str]
    dry: bool
    turns: list[Turn] = field(default_factory=list)
    plan: list[str] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)
    result: Result = field(default_factory=lambda: Result("done", ""))
    why_ended: str = ""
    # What was written, to compare it with the sheet at the end.
    written: dict[tuple[int, str], str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Row:
    """The current row of a loop over a sheet."""

    ref: SheetRef | FileRef
    table: Table
    number: int


T = TypeVar("T")


class MacroRunner:
    """Runs one macro."""

    def __init__(
        self,
        desk: Desk,
        agent: Callable[[str], Result],
        watch: Watch,
        tell: Callable[[str], None],
        pause: Pause | None = None,
        on_turn: Callable[[Turn, float], None] = lambda _turn, _seconds: None,
        tools: MacroTools | None = None,
    ) -> None:
        """Connect the parts.

        Args:
            desk: The browser.
            agent: Carries out one plain request.
            watch: The guard.
            tell: Called with a short description of what is about to happen.
            pause: Lets the user hold the run.
            on_turn: Called after every turn of a loop, for the log.
            tools: What the steps extract, draft_mail and download need.
        """
        self._desk, self._agent, self._watch, self._tell = desk, agent, watch, tell
        self._pause = pause or Pause()
        self._on_turn = on_turn
        self._tools = tools or MacroTools()
        self._files = LocalFiles()

    def run(self, macro: Macro, values: Mapping[str, str], *, dry: bool = False) -> Result:
        """Run ``macro`` with ``values`` for all of its inputs.

        Args:
            macro: The macro.
            values: A text for every input.
            dry: Only say what would be done. A sheet is still read, because the rows decide what that is.

        Returns:
            How it ended. ``detail`` lists the turns, or the plan of a preview.
        """
        run = _Run(macro, dict(values), dry)
        self._files = LocalFiles()
        end: Literal["done", "fail", "stopped"] = "done"
        try:
            for step in macro.steps:
                if isinstance(step, Loop):
                    self._loop(step, run)
                    if run.why_ended:
                        end = "fail"
                        break
                else:
                    self._step(step, run, None)
        except StepError as exc:
            if getattr(exc, "requires_review", False):
                run.result = replace(run.result, requires_review=True)
            end, run.why_ended = "fail", str(exc)
        except MacroError as exc:
            end, run.why_ended = "fail", str(exc)
        except Stopped:
            end, run.why_ended = "stopped", "Stopped"
        except GuardDead as exc:
            end, run.why_ended = "fail", f"I had to stop: {exc}"
        return self._report(run, end)

    # --- loops -------------------------------------------------------------------------------------------------------

    def _loop(self, loop: Loop, run: _Run) -> None:
        start = _whole(fill(loop.start, run.values), "the first row" if loop.sheet else "the start")
        count = _whole(fill(loop.count, run.values), "the number of rows" if loop.sheet else "the number of turns")
        if count > MAX_TURNS:
            raise StepError(f"{count} turns are too many for one run; {MAX_TURNS} is the most")
        ref = table = None
        if loop.sheet:
            ref, table = self._sheet(fill(loop.sheet, run.values))
            _check_columns(loop, table)
            if not run.dry:
                self._ask_for_addresses(loop, run, table, range(start, start + count))
                self._ask_for_typing(loop, run, table, range(start, start + count))
        failures = 0
        for index in range(1, count + 1):
            self._gate(run)
            number = start + index - 1
            if table is not None and number > table.last_row:
                run.messages.append(f"The sheet ends at row {table.last_row}.")
                break
            row = _Row(ref, table, number) if ref is not None and table is not None else None
            started = time.perf_counter()
            turn, fatal = self._turn(loop, run, index, row)
            run.turns.append(turn)
            self._on_turn(turn, time.perf_counter() - started)
            failures = failures + 1 if turn.state == "failed" else 0
            if turn.state == "failed" and (fatal or loop.on_error == "stop"):
                run.why_ended = f"I stopped at {turn.place()}: {turn.note}"
            elif failures == MAX_FAILURES_IN_A_ROW:
                run.why_ended = f"{failures} failures in a row, so I stopped at {turn.place()}. The last: {turn.note}"
            if run.why_ended:
                break
        self._check_written(run, ref)

    def _turn(self, loop: Loop, run: _Run, index: int, row: _Row | None) -> tuple[Turn, bool]:
        """Carry out one turn and say what became of it, and whether going on makes no sense."""
        number = row.number if row else 0
        values = {**run.values, "index": str(index), "row": str(number or _start_of(loop, run) + index - 1)}
        if row:
            values |= _row_values(row)
            if row.table.is_blank(number):
                return Turn(index, number, "skipped", "it is empty"), False
        if loop.skip_when and loop.skip_when.holds(lambda text: fill(text, values)):
            return Turn(index, number, "skipped", _why_skipped(loop, values)), False
        before = frozenset() if run.dry else self._desk.open_tabs()
        planned = len(run.plan)
        scope = _Run(run.macro, values, run.dry, plan=run.plan, written=run.written, result=run.result)
        try:
            for step in loop.steps:
                self._step(step, scope, row)
        except (StepError, MacroError) as exc:
            log.info("turn %d failed", index)
            needs_review = bool(getattr(exc, "requires_review", False) or scope.result.requires_review)
            if needs_review:
                run.result = replace(run.result, requires_review=True)
            return Turn(index, number, "failed", str(exc)), bool(getattr(exc, "fatal", False) or needs_review)
        finally:
            if scope.result.requires_review:
                run.result = replace(run.result, requires_review=True)
            if not run.dry:
                self._close_tabs(before)
        if run.dry:
            return Turn(index, number, "planned", "; ".join(run.plan[planned:])), False
        return Turn(index, number, "done"), False

    def _close_tabs(self, before: frozenset[tuple[int, ...]]) -> None:
        try:
            self._patiently(lambda: self._desk.close_new_tabs(before))
        except StepError as exc:
            # An open tab is untidy but no reason to call the row failed.
            log.warning("tabs stayed open: %s", exc)

    def _sheet(self, text: str) -> tuple[SheetRef | FileRef, Table]:
        try:
            local = local_ref(text, self._tools.roots())
            if local is not None:
                self._tell(f"Reading {local.path.name}")
                return local, self._files.read(local)
        except TableError as exc:
            raise StepError(str(exc)) from exc
        ref = find_sheet(text) or self._patiently(lambda: self._desk.sheet_called(text))
        if ref is None:
            raise StepError(
                f'I need the address of the sheet, or its title while it is open. "{clean(text, 60)}" is none'
            )
        self._tell("Reading the sheet")
        return ref, self._patiently(lambda: self._desk.read_sheet(ref))

    def _ask_for_addresses(self, loop: Loop, run: _Run, table: Table, rows: range) -> None:
        """Collect the addresses that the rows will open and ask for all of them in one question."""
        wanted = {step.address for step in _inner(loop) if isinstance(step, OpenPage) and "{row." in step.address}
        found: set[str] = set()
        for number in rows:
            if number > table.last_row:
                break
            values = {**run.values, "index": "", "row": str(number), **_row_values(_Row(_NO_SHEET, table, number))}
            if loop.skip_when and loop.skip_when.holds(lambda text, v=values: fill(text, v)):  # type: ignore[misc]
                continue
            # What is no usable address fails later, in its own row and with its own message.
            found |= {url for template in wanted if (url := _address(template, values, table, number))}
        if found:
            source = table.title or "the sheet"
            self._patiently(lambda: self._desk.allow_addresses(frozenset(found), source))

    def _ask_for_typing(self, loop: Loop, run: _Run, table: Table, rows: range) -> None:
        """Show which columns go into which fields, with the first rows, and ask once for the whole run (CR4)."""
        forms = [step for step in _inner(loop) if isinstance(step, Fill)]
        if not forms:
            return
        texts: set[str] = set()
        shown: list[str] = []
        counted = 0
        for number in rows:
            if number > table.last_row:
                break
            values = {**run.values, "index": "", "row": str(number), **_row_values(_Row(_NO_SHEET, table, number))}
            if loop.skip_when and loop.skip_when.holds(lambda text, v=values: fill(text, v)):  # type: ignore[misc]
                continue
            counted += 1
            filled = {field: typed(fill(template, values)) for step in forms for field, template in step.fields.items()}
            texts |= set(filled.values())
            if len(shown) < PREVIEW_ROWS:
                shown.append(
                    f"row {number}: " + ", ".join(f"{clean(k, 20)} = {clean(v, 30)}" for k, v in filled.items())
                )
        if not counted:
            return
        fields = "; ".join(f"{clean(k, 20)} <- {clean(v, 30)}" for step in forms for k, v in step.fields.items())
        mapping = f"{fields}. " + " | ".join(shown)
        self._patiently(lambda: self._desk.allow_typing(mapping, counted, table.title or "the sheet", frozenset(texts)))

    def _check_written(self, run: _Run, ref: SheetRef | FileRef | None) -> None:
        """Read the sheet again and compare it with everything that was written."""
        if run.dry or ref is None or not run.written:
            return
        self._tell("Checking the sheet")
        try:
            if isinstance(ref, FileRef):
                now = self._files.read(ref)
                if backup := self._files.backups.get(ref.path):
                    run.messages.append(f"The file as it was before is saved as {backup.name}.")
            else:
                sheet = ref
                now = self._patiently(lambda: self._desk.read_sheet(sheet))
        except (StepError, TableError):
            run.messages.append("I could not read the sheet again to check what I wrote.")
            return
        wrong = [
            f"{letter}{row}"
            for (row, letter), text in run.written.items()
            if now.cell(row, letter).text != text.strip()
        ]
        if wrong:
            run.why_ended = run.why_ended or f"The sheet does not show what I wrote in {', '.join(wrong[:MAX_LISTED])}"
        else:
            count = len(run.written)
            run.messages.append(
                f"I checked the {count} cells that I wrote." if count > 1 else "I checked what I wrote."
            )
            if not isinstance(ref, FileRef):
                self._patiently(self._desk.close_editors)

    # --- single steps ------------------------------------------------------------------------------------------------

    def _gate(self, run: _Run) -> None:
        """Let the user hold or stop the run; called before every step."""
        self._watch.check_running()
        done = f" after {run.turns[-1].place()}" if run.turns else ""
        self._pause.wait(self._watch.check_running, lambda: self._tell(f'Paused{done}. Say "continue" to go on'))

    def _step(self, step: MacroStep, run: _Run, row: _Row | None) -> None:
        self._gate(run)
        values = self._with_page(step, run)
        if isinstance(step, If):
            if run.dry and placeholders(step.when) & PAGE_VALUES:
                # Only the real page can decide, so the preview names both ways.
                run.plan.append(f"{_resolved(step, values)} {_list(step.then, values)}")
                if step.otherwise:
                    run.plan.append(f"Otherwise: {_list(step.otherwise, values)}")
                return
            met = step.when.holds(lambda text: fill(text, values))
            for inner in step.then if met else step.otherwise:
                self._step(inner, run, row)
            return
        place = f"Row {row.number}: " if row else f"{values['index']}: " if "index" in values else ""
        if isinstance(step, OpenPage):
            url = _address(step.address, values, row.table if row else None, row.number if row else 0)
            if url is None:
                raise StepError(f'"{clean(fill(step.address, values), 60)}" is not an address that I may open')
            step = OpenPage(address=url, expect_host=step.expect_host, expect_text=step.expect_text)
        shown = _resolved(step, values)
        if run.dry:
            run.plan.append(shown)
            return
        self._tell(f"{place}{shown}")
        ready = step
        self._patiently(lambda: self._do(ready, run, row, values))

    def _patiently(self, action: Callable[[], T]) -> T:
        """Carry out ``action``, again if the user has taken the mouse for a moment.

        Raises:
            StepError: if the window does not answer, or the user goes on using the computer.
        """
        for _ in range(MAX_INTERRUPTIONS):
            try:
                return action()
            except Interrupted:
                self._watch.wait_idle(RESUME_AFTER_S)
            except UiaError as exc:
                raise StepError("the window did not answer") from exc
            except (InputError, NeedsFreshLookError) as exc:
                raise StepError(str(exc)) from exc
        raise StepError("you used the mouse or keyboard too often during this step")

    def _with_page(self, step: MacroStep, run: _Run) -> dict[str, str]:
        """Return all values for ``step``; those of the page are read only if it uses one."""
        part = step.when if isinstance(step, If) else step
        used = placeholders(part) & PAGE_VALUES
        if not used:
            return run.values
        shown = {name: f"[{name.replace('.', ' ')}]" for name in PAGE_VALUES}
        return {**run.values, **(shown if run.dry else self._patiently(self._desk.page_values))}

    def _check_expectation(self, expect_host: str, expect_text: str, values: dict[str, str]) -> None:
        """Verify optional post-navigation host and text guards so redirects stop instead of filling forms (CR57)."""
        if not expect_host.strip() and not expect_text.strip():
            return
        wanted_host = fill(expect_host, values).strip().rstrip(".").casefold().removeprefix("www.")
        wanted_text = fill(expect_text, values).strip()
        if expect_host.strip() and not wanted_host:
            raise StepError("expected host placeholder expanded to empty; stopping for safety")
        if expect_text.strip() and not wanted_text:
            raise StepError("expected text placeholder expanded to empty; stopping for safety")
        page = self._desk.page_values()
        if wanted_host:
            raw_addr = str(page.get("page.address") or "")
            try:
                parts = urlsplit(raw_addr)
                live_host = (parts.hostname or "").rstrip(".").casefold().removeprefix("www.")
            except ValueError as exc:
                raise StepError(f'expected host "{wanted_host}", but landed on an invalid address') from exc
            if (
                parts.scheme not in {"http", "https"}
                or parts.username
                or parts.password
                or not live_host
                or live_host != wanted_host
            ):
                raise StepError(f'expected host "{wanted_host}", but landed on "{live_host or "unknown"}"')
        if wanted_text:
            haystack = f"{page.get('page.title', '')}\n{page.get('page.text', '')}".casefold()
            if wanted_text.casefold() not in haystack:
                raise StepError(f'expected text "{clean(wanted_text, 60)}" was not found on the page')

    def _do(self, step: MacroStep, run: _Run, row: _Row | None, values: dict[str, str]) -> None:
        if isinstance(step, OpenPage):
            self._desk.open_address(step.address)
            self._check_expectation(step.expect_host, step.expect_text, values)
        elif isinstance(step, ClickResult):
            self._desk.click_result(fill(step.name, values))
            self._check_expectation(step.expect_host, step.expect_text, values)
        elif isinstance(step, Wait):
            self._wait(step, values)
        elif isinstance(step, WriteField):
            name, text = fill(step.field, values), fill(step.text, values)
            if not self._desk.write_field(name, text, step.mode):
                self._ask_agent(f'write "{text}" into the field {name}', run)
        elif isinstance(step, SetCell):
            assert row is not None  # noqa: S101 - the macro was validated: only loops over a sheet write cells
            # The approved macro says which value goes there: a counter, an input, or the title of the page.
            self._write(row, run, step.column, fill(step.value, values), counted="{" in step.value)
        elif isinstance(step, Request):
            self._ask_agent(fill(step.text, values), run)
        elif isinstance(step, Extract):
            assert row is not None  # noqa: S101 - the macro was validated: only loops over a sheet write cells
            self._extract(step, row, run, values)
        elif isinstance(step, Fill):
            for field_name, template in step.fields.items():
                name, text = fill(field_name, values), typed(fill(template, values))
                if not self._desk.write_field(name, text, "replace"):
                    self._ask_agent(f'write "{text}" into the field {name}', run)
        elif isinstance(step, DraftMail):
            self._draft_mail(step, values)
        elif isinstance(step, Download):
            self._download(step, run, values)

    def _write(self, row: _Row, run: _Run, column: str, value: str, *, counted: bool) -> None:
        letter = row.table.letter(column)
        assert letter is not None  # noqa: S101 - checked before the first turn
        text = " ".join(value.split())[:MAX_CELL]
        if text.strip() == row.table.cell(row.number, letter).text.strip():
            return  # it says so already
        if isinstance(row.ref, FileRef):
            try:
                self._files.write(row.ref, row.number, letter, text)
            except TableError as exc:
                # A file that changed or is open elsewhere will not get better in the next row.
                raise StepError(str(exc), fatal=True) from exc
        else:
            self._desk.write_cell(row.ref, row.table, row.number, letter, text, column=column, counted=counted)
        run.written[row.number, letter] = text

    def _extract(self, step: Extract, row: _Row, run: _Run, values: Mapping[str, str]) -> None:
        """Find one value on the page and write it into the column; ``{found}`` holds it for the rest of the turn."""
        what = fill(step.what, values)
        page = self._desk.page_values()["page.text"]
        value = pick(what, page, step.kind, fill(step.near, values), self._tools.choose)
        if value is None:
            raise StepError(f"I did not find {clean(what, 40)} on the page, so I wrote nothing")
        if holds_secret(value) or looks_like_key(value):
            raise StepError(f"{clean(what, 40)} looks like a secret, so I did not write it")
        self._write(row, run, step.column, value, counted=True)
        run.values["found"] = value

    def _draft_mail(self, step: DraftMail, values: Mapping[str, str]) -> None:
        """Write a mail and leave it as a draft in Gmail; never send it."""
        address = fill(step.to, values).strip()
        if not is_address(address):
            raise StepError(f'"{clean(address, 40)}" is not a mail address')
        if self._tools.write_mail is None:
            raise StepError("no model is there to write the mail")
        facts = [clean(fill(fact, values), 200) for fact in step.facts]
        mail = self._tools.write_mail(fill(step.about, values), facts)
        self._desk.draft_row_mail(mail, address)

    def _download(self, step: Download, run: _Run, values: Mapping[str, str]) -> None:
        """Click, wait for the file, and file it under its new name; ``{download.name}`` holds that name."""
        try:
            folder = target_folder(fill(step.folder, values), self._tools.roots())
            inbox = self._tools.downloads()
            before = snapshot(inbox)
            click = fill(step.click, values)
            try:
                self._desk.click_result(click)
            except StepError:
                # A download is often a button, not a link; the agent finds buttons.
                self._ask_agent(f'click "{click}"', run)
            arrived = self._tools.wait_download(inbox, before, self._watch.check_running)
            placed = file_away(arrived, folder, fill(step.name, values), step.types, step.max_mb)
        except DownloadError as exc:
            raise StepError(str(exc)) from exc
        run.values["download.name"] = placed.name

    def _wait(self, step: Wait, values: Mapping[str, str]) -> None:
        if step.text:
            self._desk.wait_for(fill(step.text, values))
            return
        if not step.seconds:
            self._desk.settle()
            return
        deadline = time.perf_counter() + step.seconds
        while time.perf_counter() < deadline:
            self._watch.check_running()
            time.sleep(0.1)

    def _ask_agent(self, request: str, run: _Run) -> None:
        result = self._agent(request)
        run.result.steps += result.steps
        if result.requires_review:
            # A computer step whose effect is unknown stops the macro fatally; the flag travels out (R09, CR52).
            run.result = replace(run.result, requires_review=True)
            raise StepError(result.message.rstrip(". "), fatal=True, requires_review=True)
        if result.end == "stopped":
            raise Stopped("stopped by the user")
        if result.end != "done":
            raise StepError(result.message.rstrip(". "))

    # --- reporting ---------------------------------------------------------------------------------------------------

    def _report(self, run: _Run, end: Literal["done", "fail", "stopped"]) -> Result:
        title = run.macro.title()
        counts = {state: sum(t.state == state for t in run.turns) for state in ("done", "skipped", "failed", "planned")}
        parts = [f"{n} {name}" for name, n in counts.items() if n and name != "planned"]
        if run.dry and end == "done":
            turns = f" for {counts['planned']} of {len(run.turns)} turns" if run.turns else ""
            message = f'This is what "{title}" would do{turns}. Nothing was clicked or written.'
            lines = [f"{t.place().capitalize()}: {t.note}" for t in run.turns] or run.plan
            return Result(
                "done",
                " ".join([message, *run.messages]),
                run.result.steps,
                _short(lines),
                requires_review=run.result.requires_review,
            )
        summary = f"{', '.join(parts)}." if parts else ""
        if end == "done":
            message = f'"{title}" is finished{": " + summary if summary else "."}'
        else:
            message = f"{run.why_ended.rstrip('.')}." + (f" So far: {summary}" if summary else "")
        # A run with failed rows has reached its end, but the user has to hear about them.
        lines = [f"{t.place().capitalize()}: {t.state}{f', {t.note}' if t.note else ''}" for t in run.turns]
        failed = [line for line, turn in zip(lines, run.turns, strict=True) if turn.state == "failed"]
        return Result(
            end,
            " ".join([message, *run.messages]),
            run.result.steps,
            _short(failed or lines),
            requires_review=run.result.requires_review,
        )


_NO_SHEET = SheetRef("-")


def _short(lines: list[str]) -> str:
    more = [f"... and {len(lines) - MAX_LISTED} more"] if len(lines) > MAX_LISTED else []
    return "\n".join([clean(line, 200) for line in lines[:MAX_LISTED]] + more)


def _whole(text: str, what: str) -> int:
    if not text.strip().isdecimal() or int(text) < 1:
        raise StepError(f'{what} must be a number from 1 on, not "{clean(text, 30)}"')
    return int(text)


def _start_of(loop: Loop, run: _Run) -> int:
    return _whole(fill(loop.start, run.values), "the start")


def _inner(loop: Loop) -> list[MacroStep]:
    """Return all steps of a loop, including those below conditions."""
    found: list[MacroStep] = []
    for step in loop.steps:
        found += [*step.then, *step.otherwise] if isinstance(step, If) else [step]
    return found


def _row_values(row: _Row) -> dict[str, str]:
    """Return what the row says, by column name and by letter."""
    values: dict[str, str] = {}
    for letter, cell in row.table.cells.get(1, {}).items():
        text = row.table.cell(row.number, letter).text.strip()
        values[f"row.{letter.casefold()}"] = text
        if name := heading(cell.text):
            values[f"row.{name}"] = text
    return values


def _address(template: str, values: Mapping[str, str], table: Table | None, number: int) -> str | None:
    """Fill in an address. If a whole cell is the address and shows a title instead, its link counts."""
    text = fill(template, values).strip()
    if table is not None and template.startswith("{row.") and template.count("{") == 1 and template.endswith("}"):
        letter = table.letter(template[5:-1])
        link = table.cell(number, letter).link if letter else ""
        if link and public_address(text) is None:
            text = link
    return public_address(text)


def typed(text: str) -> str:
    """Return a cell's text as it may be typed into a form: one line, no control signs, at most 500 characters."""
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text).split())[:MAX_CELL]


def _check_columns(loop: Loop, table: Table) -> None:
    """Make sure that every column exists before the first click is made."""
    used = {name[4:].strip() for name in placeholders(loop) if name.startswith("row.")}
    used |= {step.column for step in _inner(loop) if isinstance(step, SetCell | Extract)}
    if table.last_row == 0:
        raise StepError("the sheet is empty")
    if missing := sorted(name for name in used if table.letter(name) is None):
        there = ", ".join(f'"{clean(name, 30)}"' for name in table.names()[:MAX_LISTED]) or "no names in row 1"
        raise StepError(f'the sheet has no single column "{clean(missing[0], 30)}"; it has {there}')


def _why_skipped(loop: Loop, values: Mapping[str, str]) -> str:
    assert loop.skip_when is not None  # noqa: S101 - checked by the caller
    shown = clean(fill(loop.skip_when.value, values), 40)
    return f'{loop.skip_when.text()} ("{shown}")' if shown else loop.skip_when.text()


def _list(steps: Sequence[MacroStep], values: Mapping[str, str]) -> str:
    return ", then ".join(_resolved(step, values) for step in steps)


def _resolved(step: MacroStep, values: Mapping[str, str]) -> str:
    """Describe a step with its placeholders filled in."""
    if isinstance(step, If):
        when = step.when
        return clean(
            f"If {Condition(value=fill(when.value, values), test=when.test, than=fill(when.than, values)).text()}:"
        )
    filled = {
        name: fill(value, values) if isinstance(value, str) and name != "do" else value
        for name, value in step.model_dump().items()
    }
    # Validation is skipped on purpose: a filled-in text may be longer than one that the user may write.
    return clean(step_text(type(step).model_construct(None, **filled)), 160)
