"""Macros: saved procedures with inputs, steps, loops and conditions, as data that code can check and describe.

A macro is one JSON file in ``data/macros``. It holds no code and no screen positions, only steps of the few kinds
below. Text in a step may contain placeholders: ``{rows}`` for an input, ``{index}`` for the counter of a loop,
``{row}`` for the number of the current row, ``{row.website}`` for what this row has in the column "Website", and
``{page.title}``, ``{page.address}`` or ``{page.text}`` for the page that is open then.

Entry points: :class:`Macro` (validates), :func:`describe` (the summary that the user approves), :func:`fill` and
:class:`Condition` (used while running) and :class:`MacroStore`.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from openskydive.language import fold
from openskydive.paths import MACROS_DIR
from openskydive.sheets import find_sheet, heading
from openskydive.state import word_list

log = logging.getLogger(__name__)

MAX_MACROS = 100
MAX_STEPS = 25
MAX_TURNS = 500
MAX_NAME_WORDS = 6
FIRST_ROW = 2

_PLACEHOLDER = re.compile(r"\{([^{}]*)\}")
PAGE_VALUES = frozenset({"page.title", "page.address", "page.text"})
# Values that steps of a turn produce: what ``extract`` found and the name that ``download`` gave a file. Both come from
# a page, so they are treated like the text of a page: conditions and columns only.
FOUND_VALUES = frozenset({"found", "download.name"})
_COUNTERS = frozenset({"index", "row"})
# These words answer questions or steer a running task, and must keep doing so.
_RESERVED = frozenset(
    {"yes", "no", "ok", "okay", "stop", "pause", "continue", "resume", "cancel", "macro", "macros", "it"}
)

Short = Annotated[str, Field(min_length=1, max_length=300)]
Long = Annotated[str, Field(min_length=1, max_length=2000)]
InputName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,30}$")]
Test = Literal["is empty", "is not empty", "is", "is not", "contains", "does not contain"]


class MacroError(ValueError):
    """A macro is not valid or cannot be saved; the message says why, for the user."""


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Input(_Part):
    """Something that may differ from run to run. Without a default the user is asked for it."""

    name: InputName
    type: Literal["text", "number", "address", "sheet"] = "text"
    description: str = Field(default="", max_length=200)
    default: str | int | None = None

    @model_validator(mode="after")
    def _fitting_default(self) -> Input:
        if self.default is not None and (self.type == "number") != isinstance(self.default, int):
            raise ValueError(f"the usual value of {self.name} must be a {self.type}")
        return self


class Condition(_Part):
    """A comparison of two texts. Upper and lower case and extra spaces do not count."""

    value: Short
    test: Test
    than: str = Field(default="", max_length=200)

    def holds(self, fill_in: Callable[[str], str]) -> bool:
        """Return whether the condition is met, with ``fill_in`` replacing the placeholders."""
        one, other = (" ".join(fill_in(text).casefold().split()) for text in (self.value, self.than))
        results = {
            "is empty": not one,
            "is not empty": bool(one),
            "is": one == other,
            "is not": one != other,
            "contains": bool(other) and other in one,
            "does not contain": other not in one,
        }
        return results[self.test]

    def text(self) -> str:
        """Describe the condition."""
        return f"{_shown(self.value)} {self.test}" + (f' "{self.than}"' if "empty" not in self.test else "")


class OpenPage(_Part):
    """Open a web address and wait until the page has loaded, optionally verifying host/text (CR57)."""

    do: Literal["open_page"] = "open_page"
    address: Short
    expect_host: str = Field(default="", max_length=200)
    expect_text: str = Field(default="", max_length=200)


class ClickResult(_Part):
    """Click a link on the page: the one called ``name``, or the first result if empty; optional host/text check."""

    do: Literal["click_result"] = "click_result"
    name: str = Field(default="", max_length=200)
    expect_host: str = Field(default="", max_length=200)
    expect_text: str = Field(default="", max_length=200)


class Wait(_Part):
    """Wait some seconds, until a text appears, or until the page has stopped changing if neither is given."""

    do: Literal["wait"] = "wait"
    seconds: int = Field(default=0, ge=0, le=120)
    text: str = Field(default="", max_length=200)


class WriteField(_Part):
    """Put a text into the field with this name."""

    do: Literal["write"] = "write"
    field: Short
    text: Long
    mode: Literal["replace", "add"] = "replace"


class SetCell(_Part):
    """Write into a column of the current row of the sheet."""

    do: Literal["set_cell"] = "set_cell"
    column: Short
    value: str = Field(max_length=500)


class Request(_Part):
    """Anything else, in plain words, carried out as if the user had just said it."""

    do: Literal["request"] = "request"
    text: Annotated[str, Field(min_length=1, max_length=600)]


ValueKind = Literal["text", "number", "money", "date", "email", "phone", "url"]


class Extract(_Part):
    """Copy one value from the page in front into a column of the current row (CR3).

    Code finds the candidates; a model may only pick one of them by number, and the value must stand on the page word
    for word. Later steps of the same turn can use it as ``{found}``, but only in conditions and columns.
    """

    do: Literal["extract"] = "extract"
    what: Short
    column: Short
    kind: ValueKind = "text"
    # A label on the page next to the value, such as "Price".
    near: str = Field(default="", max_length=80)


class Fill(_Part):
    """Type values into the fields of a web form, by the fields' names (CR4). One question covers the whole run."""

    do: Literal["fill"] = "fill"
    fields: dict[Short, Short] = Field(min_length=1, max_length=12)


class DraftMail(_Part):
    """Write a mail and leave it as a draft in Gmail; it is never sent (CR4)."""

    do: Literal["draft_mail"] = "draft_mail"
    to: Short
    about: Short
    facts: list[Short] = Field(default_factory=list, max_length=6)


# Programs, scripts, installers and links are never filed, whatever a macro says (CR5), nor found by name.
BLOCKED_TYPES = frozenset(
    {
        "exe",
        "msi",
        "bat",
        "cmd",
        "com",
        "ps1",
        "psm1",
        "vbs",
        "vbe",
        "js",
        "jse",
        "wsf",
        "wsh",
        "scr",
        "lnk",
        "dll",
        "reg",
        "hta",
        "cpl",
        "jar",
        "msix",
        "appx",
        "iso",
        "img",
        "vhd",
        "vhdx",
        "pif",
        "url",
        "website",
        "msc",
        "msp",
        "mst",
        "application",
        "appref-ms",
        "appinstaller",
        "msixbundle",
        "appxbundle",
        "chm",
        "jnlp",
        "ws",
        "wsc",
        "sct",
        "scf",
        "gadget",
        "settingcontent-ms",
        "library-ms",
        "search-ms",
        "searchconnector-ms",
        "diagcab",
        "xll",
        "inf",
        "sys",
        "ocx",
    }
)


class Download(_Part):
    """Click a link or button, wait for the file it downloads, name it and put it into a folder (CR5)."""

    do: Literal["download"] = "download"
    click: Short
    # The new name without its ending, such as "invoice-{row.Month}".
    name: Short
    # Inside Documents, Downloads, Desktop or a folder listed in the settings, such as "Documents/Invoices".
    folder: Short
    types: list[Annotated[str, Field(pattern=r"^[a-z0-9]{1,8}$")]] = Field(
        default_factory=lambda: ["pdf"], min_length=1, max_length=8
    )
    max_mb: int = Field(default=50, ge=1, le=500)

    @model_validator(mode="after")
    def _no_programs(self) -> Download:
        if blocked := sorted(set(self.types) & BLOCKED_TYPES):
            raise ValueError(f"files of the type {blocked[0]} are never downloaded by a macro")
        return self


Simple = Annotated[
    OpenPage | ClickResult | Wait | WriteField | SetCell | Request | Extract | Fill | DraftMail | Download,
    Field(discriminator="do"),
]


class If(_Part):
    """Do some steps only if a condition is met, and others if not."""

    do: Literal["if"] = "if"
    when: Condition
    then: list[Simple] = Field(min_length=1, max_length=MAX_STEPS)
    otherwise: list[Simple] = Field(default_factory=list, max_length=MAX_STEPS)


class Loop(_Part):
    """Repeat steps, for every row of a sheet or a number of times.

    Turn number ``index`` runs from 1 to ``count``; ``row`` is ``start + index - 1``.
    """

    do: Literal["loop"] = "loop"
    # An address or a placeholder for one; empty for a plain repetition.
    sheet: str = Field(default="", max_length=300)
    start: Short = "1"
    count: Short
    skip_when: Condition | None = None
    on_error: Literal["continue", "stop"] = "continue"
    steps: list[
        Annotated[
            OpenPage | ClickResult | Wait | WriteField | SetCell | Request | Extract | Fill | DraftMail | Download | If,
            Field(discriminator="do"),
        ]
    ]

    @model_validator(mode="after")
    def _not_empty(self) -> Loop:
        if not self.steps:
            raise ValueError("there is nothing to repeat")
        return self


Step = (
    OpenPage | ClickResult | Wait | WriteField | SetCell | Request | Extract | Fill | DraftMail | Download | If | Loop
)


def placeholders(part: BaseModel) -> set[str]:
    """Return the names in braces that occur in ``part`` and everything below it."""

    def texts(value: Any) -> Iterator[str]:
        if isinstance(value, str):
            yield value
        elif isinstance(value, Mapping):
            for inner in value.values():
                yield from texts(inner)
        elif isinstance(value, list):
            for inner in value:
                yield from texts(inner)

    return {name.strip() for text in texts(part.model_dump()) for name in _PLACEHOLDER.findall(text)}


class Macro(_Part):
    """One saved procedure."""

    # The version of this file format, so that a later program can tell old files from new ones.
    format: Literal[1] = 1
    name: Annotated[str, Field(pattern=r"^[a-z0-9]+(_[a-z0-9]+)*$", max_length=60)]
    description: str = Field(default="", max_length=300)
    inputs: list[Input] = Field(default_factory=list, max_length=12)
    steps: list[Annotated[Step, Field(discriminator="do")]] = Field(min_length=1, max_length=MAX_STEPS)

    @model_validator(mode="after")
    def _fits_together(self) -> Macro:
        """Make sure that every placeholder will have a value and that rows are only used where there are some."""
        names = [i.name for i in self.inputs]
        if len(set(names)) < len(names) or set(names) & _COUNTERS:
            raise ValueError("two inputs have the same name, or one is called index or row")
        if len(outline(self)) > MAX_STEPS:
            raise ValueError(f"a macro can have {MAX_STEPS} steps at most")
        for step in self.steps:
            known = set(names) | PAGE_VALUES | FOUND_VALUES
            if isinstance(step, Loop):
                outside = placeholders(Loop(sheet=step.sheet, start=step.start, count=step.count, steps=[Wait()]))
                _require_known(outside, set(names))
                known |= _COUNTERS
            in_rows = isinstance(step, Loop) and bool(step.sheet)
            used = placeholders(step)
            if not in_rows and (any(name.startswith("row.") for name in used) or _writes_cells(step)):
                raise ValueError("columns of a row can only be used inside a loop over a sheet")
            _require_known({name for name in used if not (in_rows and name.startswith("row."))}, known)
        return self

    @model_validator(mode="after")
    def _no_orders_from_pages(self) -> Macro:
        """What a page says may be compared and noted. It must never become a request or decide where to go next."""
        steering = (Request, OpenPage, ClickResult, WriteField, Fill, DraftMail, Download)
        for _, step in outline(self):
            used = placeholders(step) & (PAGE_VALUES | FOUND_VALUES) if isinstance(step, steering) else set()
            if used or (isinstance(step, SetCell) and "page.text" in placeholders(step)):
                raise ValueError(
                    "what a page says can only be used in conditions, and its title, its address or a found value "
                    "in a column"
                )
            if isinstance(step, Download) and any(
                name.startswith("row.") or name in _COUNTERS for name in _PLACEHOLDER.findall(step.folder)
            ):
                raise ValueError("the folder of a download can only come from your inputs, never from a row")
        return self

    def loop(self) -> Loop | None:
        """Return the first loop, whose counter and limits a request such as "for the first 15 rows" means."""
        return next((s for s in self.steps if isinstance(s, Loop)), None)

    def input(self, name: str) -> Input | None:
        """Return the input called ``name``."""
        return next((i for i in self.inputs if i.name == name), None)

    def limit_inputs(self) -> tuple[Input | None, Input | None]:
        """Return the inputs that set the first turn and the number of turns of the loop."""
        loop = self.loop()
        if loop is None:
            return None, None
        one, other = (self.input(text.strip("{} ")) for text in (loop.start, loop.count))
        return one, other

    def title(self) -> str:
        """Return the name as it is spoken."""
        return self.name.replace("_", " ")

    def input_schema(self) -> dict[str, Any]:
        """Return the inputs as a JSON schema, the form in which tools are offered to a model."""
        kinds = {"number": {"type": "integer", "minimum": 1}}
        properties = {
            i.name: {
                **kinds.get(i.type, {"type": "string"}),
                "description": i.description or i.name.replace("_", " "),
                **({} if i.default is None else {"default": i.default}),
            }
            for i in self.inputs
        }
        needed = [i.name for i in self.inputs if i.default is None]
        return {"type": "object", "properties": properties, "required": needed, "additionalProperties": False}


def _require_known(used: set[str], known: set[str]) -> None:
    if unknown := sorted(used - known):
        raise ValueError(f"nothing says what {{{unknown[0]}}} is")


def _writes_cells(step: Step) -> bool:
    inner = [*step.then, *step.otherwise] if isinstance(step, If) else step.steps if isinstance(step, Loop) else []
    return isinstance(step, SetCell | Extract) or any(_writes_cells(s) for s in inner)


def make(data: object) -> Macro:
    """Build a macro from plain data.

    Raises:
        MacroError: if it is not valid.
    """
    try:
        return Macro.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        reason = str(first["msg"]).removeprefix("Value error, ")
        where = ".".join(str(part) for part in first["loc"])
        raise MacroError(f"{reason}{f' ({where})' if where else ''}") from exc


def macro_name(text: str) -> str:
    """Turn spoken or typed words into a name such as ``sheet_link_checker``.

    Raises:
        MacroError: if nothing usable is left.
    """
    # Without accents: "vérificateur" must not lose its "é" and become "v_rificateur" (CR10).
    parts = re.findall(r"[a-z0-9]+", " ".join(word_list(fold(text).replace("_", " "))))
    if not parts or len(parts) > MAX_NAME_WORDS or " ".join(parts) in _RESERVED:
        raise MacroError("That name does not work. Choose one to six words, and not a word like stop or yes")
    return "_".join(parts)[:60].strip("_")


def fill(text: str, values: Mapping[str, str]) -> str:
    """Replace the placeholders in ``text``. What is put in is never searched for placeholders again.

    Raises:
        MacroError: if a value is missing.
    """

    def value(found: re.Match[str]) -> str:
        name = found[1].strip()
        if name.startswith("row."):
            name = f"row.{heading(name[4:])}"
        if name not in values:
            raise MacroError(f"nothing says what {{{found[1]}}} is")
        return values[name]

    return _PLACEHOLDER.sub(value, text)


# --- describing -------------------------------------------------------------------------------------------------------

Path_ = tuple[tuple[str, int], ...]


def outline(macro: Macro) -> list[tuple[Path_, Step]]:
    """List all steps in the order in which the summary numbers them, each with its place.

    A place is a chain such as ``(("steps", 0), ("steps", 2))``: the third step inside the first one.
    """
    found: list[tuple[Path_, Step]] = []

    def visit(steps: list[Any], place: Path_, where: str) -> None:
        for number, step in enumerate(steps):
            here = (*place, (where, number))
            found.append((here, step))
            for inner in ("steps", "then", "otherwise"):
                visit(getattr(step, inner, []), here, inner)

    visit(list(macro.steps), (), "steps")
    return found


def _shown(text: str) -> str:
    """Write placeholders the way a person reads them: ``{row.status}`` is the column "status"."""
    return _PLACEHOLDER.sub(lambda m: f"[{re.sub(r'^row[.]', '', m[1]).replace('_', ' ').replace('.', ' ')}]", text)


def step_text(step: Step) -> str:
    """Describe one step in a line."""
    if isinstance(step, OpenPage):
        return f"Open {_shown(step.address)} and wait until it has loaded"
    if isinstance(step, ClickResult):
        return f'Click the link "{_shown(step.name)}"' if step.name else "Click the first result link"
    if isinstance(step, Wait):
        if step.text:
            return f'Wait until the page says "{_shown(step.text)}"'
        if step.seconds:
            return f"Wait {step.seconds} second{'s' if step.seconds > 1 else ''}"
        return "Wait until the page is still"
    if isinstance(step, WriteField):
        how = "Add" if step.mode == "add" else "Write"
        return f'{how} "{_shown(step.text)}" in the field {_shown(step.field)}'
    if isinstance(step, SetCell):
        return f'Write "{_shown(step.value)}" into the column {_shown(step.column)} of this row'
    if isinstance(step, Request):
        text = _shown(step.text)
        return text[:1].upper() + text[1:]
    if isinstance(step, Extract):
        near = f' next to "{_shown(step.near)}"' if step.near else ""
        kind = "" if step.kind == "text" else f" ({step.kind})"
        return f"Find {_shown(step.what)}{kind}{near} on the page and write it into the column {_shown(step.column)}"
    if isinstance(step, Fill):
        pairs = ", ".join(f"{_shown(field)} = {_shown(value)}" for field, value in step.fields.items())
        return f"Fill in the form: {pairs}"
    if isinstance(step, DraftMail):
        facts = f", with {', '.join(_shown(f) for f in step.facts)}" if step.facts else ""
        return f"Draft a mail to {_shown(step.to)} about {_shown(step.about)}{facts} (not sent)"
    if isinstance(step, Download):
        types = "/".join(step.types)
        where = f"save it as {_shown(step.name)} in {_shown(step.folder)}"
        return f'Click "{_shown(step.click)}", wait for the {types} file and {where}'
    if isinstance(step, If):
        return f"If {step.when.text()}:"
    if step.sheet:
        return f"For each row of {_shown(step.sheet)}, from row {_shown(step.start)}, {_shown(step.count)} rows:"
    return f"Repeat {_shown(step.count)} times, counting from {_shown(step.start)}:"


def _short(usual: str | int) -> str:
    """Show enough of the address of a sheet to recognise it; the whole one fills two lines of the bar."""
    ref = find_sheet(usual) if isinstance(usual, str) else None
    return f"docs.google.com/spreadsheets/d/{ref.key[:12]}..., tab {ref.tab}" if ref else str(usual)


def describe(macro: Macro) -> str:
    """Return the summary that the user reviews: inputs, numbered steps, conditions and loops."""
    lines = [macro.description] if macro.description else []
    if macro.inputs:
        lines.append("Inputs:")
        for item in macro.inputs:
            usual = "asked each time" if item.default is None else f"usually {_short(item.default)}"
            lines.append(f"  [{item.name.replace('_', ' ')}] {item.type}, {usual}")
    lines.append("Steps:")
    for number, (place, step) in enumerate(outline(macro), 1):
        indent = "    " * (len(place) - 1)
        # Only the first of them needs the word; the others follow from the indentation.
        otherwise = "Otherwise: " if place[-1] == ("otherwise", 0) else ""
        lines.append(f"  {indent}{number}. {otherwise}{step_text(step)}")
        if isinstance(step, Loop):
            if step.skip_when:
                lines.append(f"  {indent}    Skip it when {step.skip_when.text()}")
            how = "note it and go on" if step.on_error == "continue" else "stop"
            lines.append(f"  {indent}    If one fails: {how}")
    return "\n".join(lines)


# --- keeping ----------------------------------------------------------------------------------------------------------


class MacroStore:
    """The saved macros, one readable file each, so that they can be shared, compared and edited."""

    def __init__(self, folder: Path = MACROS_DIR, is_secret: Callable[[str], bool] = lambda _text: False) -> None:
        """Use ``folder``; macros that contain a text for which ``is_secret`` is true are not saved."""
        self._folder, self._is_secret = folder, is_secret

    def load(self) -> dict[str, Macro]:
        """Return all macros by name. A damaged or renamed file is left out, and the log says so."""
        found: dict[str, Macro] = {}
        for path in sorted(self._folder.glob("*.json"))[:MAX_MACROS]:
            try:
                macro = make(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError) as exc:
                log.warning("the macro in %s cannot be used: %s", path.name, exc)
                continue
            if macro.name != path.stem:
                log.warning("the macro in %s has another name than its file", path.name)
                continue
            found[macro.name] = macro
        return found

    def save(self, macro: Macro) -> bool:
        """Save an approved macro and return whether an older one was replaced.

        Raises:
            MacroError: if it holds a secret or there are too many.
        """
        if self._is_secret(macro.model_dump_json()):
            raise MacroError("I do not save passwords, payment details or secrets")
        path = self._folder / f"{macro.name}.json"
        replaced = path.exists()
        if not replaced and len(list(self._folder.glob("*.json"))) >= MAX_MACROS:
            raise MacroError(f"There are {MAX_MACROS} macros already. Delete one first")
        self._folder.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(macro.model_dump_json(indent=2) + "\n", encoding="utf-8")
        temporary.replace(path)
        return replaced

    def delete(self, name: str) -> bool:
        """Delete a macro and return whether there was one."""
        if name not in self.load():
            return False
        (self._folder / f"{name}.json").unlink(missing_ok=True)
        return True
