"""Turns a description or recorded requests into a draft of a macro, which the user then reviews.

The local model only lists the steps. What repeats and how often is read from the user's words by code, and so is
everything else that must be right: the inputs for rows and sheets, addresses as inputs, names of columns as the sheet
spells them, and placeholders that the model forgot to declare. Nothing runs or is saved without the user's yes.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import httpx

from openskydive.agent import Step as Done
from openskydive.chat import BIG, ChatError, Route, as_route
from openskydive.macro_edit import columns, tidy, with_limits
from openskydive.macro_words import Repetition, plain_step, repetition, skip_condition, without_settled
from openskydive.macros import (
    FIRST_ROW,
    PAGE_VALUES,
    Download,
    Fill,
    If,
    Loop,
    Macro,
    MacroError,
    Step,
    macro_name,
    make,
    placeholders,
)
from openskydive.pages import public_address
from openskydive.sheets import Table, find_sheet, heading
from openskydive.state import clean, words

log = logging.getLogger(__name__)

Data = dict[str, Any]

MAX_COLUMNS = 30
_PLACE = re.compile(r"\{([^{}]*)\}")
_URL = re.compile(r"https?://[^\s\"'<>]+")
_LIMITS = frozenset({"rows", "times", "first_row", "sheet", "index", "row"})

_RULES = """You write down a repetitive computer task as a list of steps. Reply with JSON.

Steps, in the order in which they happen:
- open_page: open a web address and wait until it has loaded. address: the address, or a placeholder.
- click_result: click a link on a web page. name: the name of the link; empty for the first result or first link.
- wait: wait until a text appears. text: that text; empty to wait until the page is still.
- write: put text into a field. field: the name of the field. text: what to write.
- set_cell: write into a column of the current row of the sheet. column: its name. value: what to write.
%NEWER%- if: do something only under a condition. value, test, than: the condition. then: steps. otherwise: steps.
- request: everything else, as one short command in plain words, such as "open Notepad", "press ctrl+s" or "scroll \
down".

Placeholders, for everything that changes from run to run or from row to row:
- {row.NAME}: what the current row has in the column NAME.
- {index}: the number of the repetition: 1, 2, 3 and so on.
- {page.text}, {page.title}, {page.address}: the page that is open now.
- {NAME}: an input that the user gives for each run. List it under inputs; value is what the user said it usually is, \
or empty.

"Repeats" in the question says what is repeated. Opening the sheet, going through the rows, counting, checking \
whether a row is to be skipped, and moving on to the next one are done already; never list them as steps.
before and after: steps done only once, before and after the repetition.
skip: the condition under which a row is left out. For "already marked" or "already done" the test is "is not empty".
Use only steps that the user described, each once. Never invent steps, texts or conditions.

Repeats: for every row of the sheet.
"For every row in my sheet with customers, open the link in the column Profile, write the note from the column Remark \
into the field Comment, and put sent into the column State. Leave out those that have something in State."
{"name": "comment on profiles", "description": "Writes the remark of each customer into their profile", "inputs": [], \
"before": [], "steps": [{"do": "open_page", "address": "{row.Profile}"}, {"do": "write", "field": "Comment", "text": \
"{row.Remark}"}, {"do": "set_cell", "column": "State", "value": "sent"}], "after": [], "skip": {"value": \
"{row.State}", "test": "is not empty", "than": ""}}

Repeats: for every row of the sheet.
"Loop over the rows and keep a counter. Visit each address, wait for the page, and if it says discontinued put gone \
into the column Info, otherwise click the link Details. Write the counter into No. At the end open Paint."
{"name": "check discontinued items", "description": "Notes which items are discontinued", "inputs": [], "before": [], \
"steps": [{"do": "open_page", "address": "{row.Address}"}, {"do": "if", "value": "{page.text}", "test": "contains", \
"than": "discontinued", "then": [{"do": "set_cell", "column": "Info", "value": "gone"}], "otherwise": [{"do": \
"click_result", "name": "Details"}]}, {"do": "set_cell", "column": "No", "value": "{index}"}], "after": [{"do": \
"request", "text": "open Paint"}]}

Repeats: nothing.
"Search Wikipedia for a topic that I tell you, usually jazz, open the first article and save the page as a PDF."
{"name": "save wikipedia article", "description": "Saves the first Wikipedia article about a topic as a PDF", \
"inputs": [{"name": "topic", "description": "what to search for", "value": "jazz"}], "steps": [{"do": "open_page", \
"address": "https://en.wikipedia.org/w/index.php?fulltext=1&search={topic}"}, {"do": "click_result", "name": ""}, \
{"do": "request", "text": "save the page as a PDF"}]}

Repeats: a number of times.
"Open Word and start Spotify. Then press the down key and wait until Ready appears, 7 times."
{"name": "press down", "description": "Presses the down key again and again", "inputs": [], "before": [{"do": \
"request", "text": "open Word"}, {"do": "request", "text": "start Spotify"}], "steps": [{"do": "request", "text": \
"press down"}, {"do": "wait", "text": "Ready"}], "after": []}"""

# The steps of CR3 to CR5. Only the bigger local model is told about them: Holo's 8K context drafted worse with them
# (dev set 8 of 10 instead of 10 of 10, 17 December 2026), while the brain stayed at 10 of 10 and 8 of 8.
_NEWER_RULES = """- extract: find a value on the page, such as a price or a date, and write it into a column. what: \
what to find. column: the column. kind: text, number, money, date, email, phone or url. near: a label next to it, \
or empty.
- fill: fill in a form. fields: for each field its name and what goes in, usually a column such as {row.Name}.
- draft_mail: write a mail as a draft, never sent. to: the address, usually {row.Email}. about: what it is about. \
facts: what it must mention, such as {row.Amount}.
- download: click a link or button that downloads a file and save it. click: its name. name: the new file name \
without ending. folder: such as Documents/Invoices. type: the kind of file.
"""
_NEWER = frozenset({"extract", "fill", "draft_mail", "download"})


def _rules(rich: bool) -> str:
    """Return the drafting rules, with the newer steps only for a model that has room for them."""
    return _RULES.replace("%NEWER%", _NEWER_RULES if rich else "")


_REPEATS = {
    "": "Repeats: nothing.",
    "rows": "Repeats: for every row of the sheet.",
    "times": "Repeats: a number of times.",
}


# Names that only mean "the first result", and texts that only mean "until the page is there"; English and French.
_FIRST = words(
    "the first top search result results link hit on page webpage website site "
    "le la les premier première résultat résultats lien de recherche sur page site web"
)
_LOADED = words(
    "the page website site results result content is are has have been fully loaded loads load ready "
    "la le les page site résultats résultat contenu est sont a ont été complètement chargée chargé charge prête prêt "
    "là affichée affiché existe"
)
_SMALL = words("the a an and then it to in on of for with this that my")
_COUNTER_WORDS = words("round rounds turn turns counter count index repetition iteration tour tours compteur itération")


class MakerError(RuntimeError):
    """No usable draft came out; the message is for the user."""


@dataclass(frozen=True)
class Recorded:
    """One request of a recording and what was done for it."""

    request: str
    steps: tuple[Done, ...] = ()


def _object(properties: Data) -> Data:
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def _text(most: int, least: int = 0) -> Data:
    return {"type": "string", "minLength": least, "maxLength": most}


_CONDITION: Data = {
    "value": _text(120, 1),
    "test": {"enum": ["is empty", "is not empty", "is", "is not", "contains", "does not contain"]},
    "than": _text(120),
}
_STEPS: Data = {
    "open_page": {"address": _text(300, 1)},
    "click_result": {"name": _text(120)},
    "wait": {"text": _text(120)},
    "write": {"field": _text(120, 1), "text": _text(600, 1)},
    "set_cell": {"column": _text(80, 1), "value": _text(300)},
    "request": {"text": _text(400, 1)},
    "extract": {
        "what": _text(80, 1),
        "column": _text(80, 1),
        "kind": {"enum": ["text", "number", "money", "date", "email", "phone", "url"]},
        "near": _text(60),
    },
    "fill": {
        "fields": {
            "type": "array",
            "items": _object({"field": _text(80, 1), "value": _text(200, 1)}),
            "minItems": 1,
            "maxItems": 8,
        }
    },
    "draft_mail": {
        "to": _text(120, 1),
        "about": _text(200, 1),
        "facts": {"type": "array", "items": _text(120, 1), "maxItems": 4},
    },
    "download": {
        "click": _text(120, 1),
        "name": _text(120, 1),
        "folder": _text(120, 1),
        "type": {"enum": ["pdf", "csv", "xlsx", "docx", "zip", "png", "jpg", "txt"]},
    },
}
# Steps that write into the current row, so only offered when rows repeat.
_IN_ROWS = frozenset({"set_cell", "extract"})


def _simple(in_rows: bool = True, rich: bool = False) -> list[Data]:
    return [
        _object({"do": {"const": kind}, **args})
        for kind, args in _STEPS.items()
        if (in_rows or kind not in _IN_ROWS) and (rich or kind not in _NEWER)
    ]


def _any_step(in_rows: bool, rich: bool = False) -> list[Data]:
    few: Data = {"type": "array", "items": {"anyOf": _simple(in_rows, rich)}, "maxItems": 4}
    return [
        *_simple(in_rows, rich),
        _object({"do": {"const": "if"}, **_CONDITION, "then": {**few, "minItems": 1}, "otherwise": few}),
    ]


def _least(said: str, frame: Repetition) -> int:
    """Count what the description asks for, so that the answer cannot end before all of it is there."""
    if frame.over == "times":
        return 1  # some of it may come before the repetition
    acts = re.findall(
        r"\b(?:open|visit|go to|click|write|put|(?<!press )enter|type|press|scroll|set|save|copy)\b"
        r"(?! (?:\w+ ){0,4}(?:spread)?sheet\b)|"
        r"\b(?:ouvre|visite|va sur|clique|écris|mets|saisis|tape|appuie|fais défiler|note|enregistre|copie)\b"
        r"(?! (?:\w+ ){0,4}feuille\b)",
        said,
        re.IGNORECASE,
    )
    return min(max(len(acts) - len(re.findall(r"\b(?:otherwise|else)\b", said, re.IGNORECASE)), 1), 8)


def _form(frame: Repetition, least: int = 1, rich: bool = False) -> Data:
    """Return the schema of the answer. It only leaves room for what the description can mean."""
    once = {"type": "array", "items": {"anyOf": _simple(False, rich)}, "maxItems": 5}
    steps = {"type": "array", "items": {"anyOf": _any_step(frame.over == "rows", rich)}, "minItems": least,
             "maxItems": 12}  # fmt: skip
    entry = _object({"name": _text(30, 1), "description": _text(120), "value": _text(200)})
    return _object(
        {
            "name": _text(50, 1),
            "description": _text(160, 1),
            "inputs": {"type": "array", "items": entry, "maxItems": 6},
            **({"before": once} if frame.over else {}),
            "steps": steps,
            **({"after": once} if frame.over and frame.ends else {}),
            **({"skip": _object(_CONDITION)} if frame.over == "rows" and frame.skips else {}),
        }
    )


class Maker:
    """Client for the local model in its role as drafter."""

    def __init__(self, client: httpx.Client | Route, slot: int = -1) -> None:
        """Create a maker.

        Args:
            client: Loopback client of the model server, or a route that picks the server per request.
            slot: Server slot for a plain client, so that the planner's cached prompt stays.
        """
        self._route = as_route(client, slot, "draft")
        # Called while a reply comes in; raising ends it.
        self.check: Callable[[], None] = lambda: None

    @property
    def _rich(self) -> bool:
        """Whether the model that drafts now has room for the newer steps (the brain does, Holo does not)."""
        return self._route.budget.prompt >= BIG.prompt

    def draft(self, description: str, name: str = "", table: Table | None = None) -> Macro:
        """Draft a macro from a description.

        Args:
            description: The user's words.
            name: The name that the user chose, already valid; empty leaves it to the model.
            table: The sheet that it is about, if it could be read, for the names of its columns.

        Raises:
            MakerError: if the model gives nothing usable.
        """
        frame = repetition(description)
        wanted = without_settled(_without_addresses(description))
        task = f'{_about_columns(table)}{_REPEATS[frame.over]}\n"{wanted}"'
        schema = _form(frame, _least(wanted, frame), self._rich)
        macro = build(self._ask(_rules(self._rich), task, schema, 1600), description, frame, name, table)
        if forgotten := _called_columns(description) - columns(macro):
            log.info("asking again for %d columns", len(forgotten))
            task += f"\nThe steps must also use: {', '.join(f'column {name}' for name in sorted(forgotten))}."
            with contextlib.suppress(MakerError):
                again = build(self._ask(_rules(self._rich), task, schema, 1600), description, frame, name, table)
                if len(_called_columns(description) - columns(again)) < len(forgotten):
                    return again
        return macro

    def revise(self, macro: Macro, wish: str, table: Table | None = None) -> Macro:
        """Change a draft as the user wishes, in their own words.

        Raises:
            MakerError: if the macro is too special for the form, or the model gives nothing usable.
        """
        frame, form = to_form(macro)
        wished = repetition(wish)
        frame = Repetition(
            frame.over or wished.over,
            wished.count,
            wished.start,
            frame.skips or wished.skips,
            frame.stops or wished.stops,
            ends=True,
        )
        text = json.dumps(form, ensure_ascii=False)
        about = f"{_about_columns(table)}{_REPEATS[frame.over]}"
        task = f'{about}\nSo far:\n{text}\n\nChange only this, keep the rest: "{wish}"'
        changed = build(
            self._ask(_rules(self._rich), task, _form(frame, rich=self._rich), 1600),
            f"{text} {wish}",
            frame,
            macro.name,
            table,
        )
        # The model sees no usual values of rows and sheets, so those that the user has set are put back.
        data = changed.model_dump()
        for item in data["inputs"]:
            if (old := macro.input(item["name"])) and (item["default"] is None or item["name"] == "first_row"):
                item.update(old.model_dump())
        return make({**data, "description": macro.description or changed.description})

    def step(self, text: str, macro: Macro, table: Table | None = None) -> Step:
        """Turn the description of one step into that step.

        Raises:
            MakerError: if the model gives nothing usable.
        """
        if plain := plain_step(text):
            return plain
        known = ", ".join(f"{{{i.name}}}" for i in macro.inputs if i.name not in _LIMITS) or "none"
        frame, form = to_form(macro)
        so_far = json.dumps(form, ensure_ascii=False)
        task = (
            f"{_about_columns(table)}{_REPEATS[frame.over]}\nInputs: {known}\nSo far:\n{so_far}\n\n"
            f'Reply with one new step only, for this: "{text}"'
        )
        reply = self._ask(
            _rules(self._rich), task, _object({"step": {"anyOf": _any_step(frame.over == "rows", self._rich)}}), 400
        )
        loop = macro.loop()
        fixed = _Fixer(table, {i.name for i in macro.inputs}, bool(loop and loop.sheet)).step(reply["step"])
        try:
            # A macro around the step, because only whole macros are checked.
            probe = {**macro.model_dump(), "steps": [_around(fixed, loop)]}
            made = make(probe).steps[0]
        except MacroError as exc:
            raise MakerError(f"I could not turn that into a step: {exc}") from exc
        return made.steps[0] if isinstance(made, Loop) else made

    def _ask(self, system: str, user: str, schema: Data, max_tokens: int) -> Data:
        body: Data = {
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "temperature": 0,
            "max_tokens": max_tokens,
            "cache_prompt": True,
            "chat_template_kwargs": {"enable_thinking": False},
            "response_format": {"type": "json_schema", "json_schema": {"name": "form", "schema": schema}},
        }
        try:
            reply = json.loads(self._route.chat(body, self.check, accept=_is_object))
        except (ChatError, json.JSONDecodeError) as exc:
            log.warning("no draft: %s", exc)
            raise MakerError("I could not work that out. Try again in other words, or record the steps") from exc
        if not isinstance(reply, dict):
            raise MakerError("I could not work that out. Try again in other words, or record the steps")
        return reply


def _is_object(text: str) -> bool:
    """Return whether ``text`` is a JSON object, so that a broken reply can go to the fallback model."""
    try:
        return isinstance(json.loads(text), dict)
    except json.JSONDecodeError:
        return False


def _around(step: Data, loop: Loop | None) -> Data:
    return step if loop is None else {**loop.model_dump(), "skip_when": None, "steps": [step]}


def _called_columns(said: str) -> set[str]:
    """Return the columns that the user named, such as "the column Status" or "the status column"."""
    found = re.findall(r"\bcolumn (?:called |named )?\"?([\w-]+)", said, re.IGNORECASE)
    found += re.findall(r"\b([\w-]+) column\b", said, re.IGNORECASE)
    return {heading(name) for name in found if len(name) > 1} - words(
        "the a this that each every which is of for in and"
    )


def _about_columns(table: Table | None) -> str:
    if table is None or not table.names():
        return ""
    names = ", ".join(clean(name, 40) for name in table.names()[:MAX_COLUMNS])
    links = address_column(table)
    return f"The sheet has these columns: {names}.{f' The addresses are in {links}.' if links else ''}\n"


def _without_addresses(text: str) -> str:
    """Shorten the address of a sheet to a word; its long key would only tempt the model to copy it wrongly."""
    return " ".join("my sheet" if find_sheet(part) else part for part in text.split())


def address_column(table: Table) -> str | None:
    """Return the name of the only column that holds web addresses, or ``None``."""
    found = []
    for letter, head in table.cells.get(1, {}).items():
        cells = [table.cell(n, letter) for n in table.cells if n > 1]
        filled = [c for c in cells if c.text.strip()]
        if filled and sum(bool(c.link or public_address(c.text)) for c in filled) * 2 > len(filled):
            found.append(head.text.strip() or letter)
    return found[0] if len(found) == 1 else None


# --- from the form to a macro -----------------------------------------------------------------------------------------


class _Fixer:
    """Corrects the placeholders of a draft."""

    def __init__(self, table: Table | None, inputs: set[str], in_rows: bool, said: str = "") -> None:
        self._inputs, self._in_rows, self._heard = inputs, in_rows, words(said)
        # Columns that the user called so, for when the sheet itself is not known yet.
        self._called = _called_columns(said) - {""}
        self._names = {heading(name): name for name in table.names()} if table else {}
        self._links = address_column(table) if table else None
        # Placeholders that nothing declares; they become inputs.
        self.missing: list[str] = []

    def step(self, step: Data, *, in_rows: bool | None = None) -> Data:
        """Return ``step`` in the form of a macro, with its placeholders corrected."""
        rows = self._in_rows if in_rows is None else in_rows
        kind = step["do"]
        if kind == "if":
            return {
                "do": "if",
                "when": self.condition(step),
                "then": [self.step(s, in_rows=rows) for s in step["then"]],
                "otherwise": [self.step(s, in_rows=rows) for s in step["otherwise"]],
            }
        step = self._grounded(step)
        kind = step["do"]
        if kind in {"fill", "draft_mail", "download", "extract"}:
            return self._newer(step, rows)
        fixed = {k: v if k == "do" else self._text(v, rows, kind == "open_page") for k, v in step.items()}
        if kind == "set_cell":
            fixed["column"] = self._column(_PLACE.sub(lambda m: m[1].removeprefix("row."), step["column"]))
        return fixed

    def _newer(self, step: Data, rows: bool) -> Data:
        """Turn the form's shape of the steps extract, fill, draft_mail and download into the macro's."""
        kind = step["do"]
        if kind == "fill":
            pairs = {item["field"].strip(): self._text(item["value"], rows) for item in step["fields"]}
            return {"do": "fill", "fields": pairs}
        if kind == "draft_mail":
            facts = [self._text(fact, rows) for fact in step["facts"]]
            return {"do": "draft_mail", "to": self._text(step["to"], rows), "about": step["about"], "facts": facts}
        if kind == "download":
            # The folder comes from the user's words; a row may only name the file.
            return {
                "do": "download",
                "click": self._text(step["click"], rows),
                "name": self._text(step["name"], rows),
                "folder": step["folder"],
                "types": [step["type"]],
            }
        column = self._column(_PLACE.sub(lambda m: m[1].removeprefix("row."), step["column"]))
        return {"do": "extract", "what": step["what"], "column": column, "kind": step["kind"], "near": step["near"]}

    def _grounded(self, step: Data) -> Data:
        """Take out what the model has added to the user's words."""
        kind = step["do"]
        if kind == "click_result" and (words(step["name"]) <= _FIRST or not self._is_said(step["name"])):
            return {**step, "name": ""}
        if kind == "wait" and (words(step["text"]) <= _LOADED and len(words(step["text"])) > 1):
            return {**step, "text": ""}
        if kind == "write" and not self._is_said(step["text"]):
            # An invented text would be typed word for word, so the user gives it instead.
            return {**step, "text": f"{{{step['field']}}}"}
        if kind == "extract" and words(step["what"]) & _COUNTER_WORDS:
            # "The number of the round" is the loop's counter, not something on the page.
            return {"do": "set_cell", "column": step["column"], "value": "{index}"}
        return step

    def _is_said(self, text: str) -> bool:
        return not self._heard or "{" in text or words(text) <= self._heard

    def about_row(self, step: Data) -> bool:
        """Return whether a step uses a column, so that it can only belong to the repeated ones."""
        names = {heading(re.sub(r"^row[.]", "", name)) for name in _PLACE.findall(json.dumps(step))}
        return bool(names & {*self._names, *self._called}) or '"{row.' in json.dumps(step)

    def invented(self, step: Data) -> bool:
        """Return whether a step has nothing to do with what the user said."""
        if step["do"] == "wait" and step["text"]:
            return not self._is_said(step["text"])
        if step["do"] == "wait":
            return not self._heard & words("wait moment pause second seconds still loaded")
        if step["do"] == "set_cell" and step["value"].strip() in {"{index}", "{row}"} and self._heard:
            # Small models like to write the counter somewhere "to track it"; only where the user said so.
            return not words(re.sub(r"^\{?row[.]|\}$", "", step["column"])) <= self._heard
        return step["do"] == "request" and "{" not in step["text"] and not words(step["text"]) & (self._heard - _SMALL)

    def condition(self, parts: Data) -> Data:
        value = parts["value"]
        if self._in_rows and "{" not in value:
            # The model sometimes gives just the name of the column.
            value = f"{{row.{value}}}"
        than = "" if "empty" in parts["test"] else self._text(parts["than"], self._in_rows)
        return {"value": self._text(value, self._in_rows), "test": parts["test"], "than": than}

    def _text(self, text: str, in_rows: bool, address: bool = False) -> str:
        return _PLACE.sub(lambda m: self._place(m[1].strip(), in_rows, address), text)

    def _place(self, name: str, in_rows: bool, address: bool) -> str:
        bare = re.sub(r"^(?:row|column|inputs?)[._ ]", "", name, flags=re.IGNORECASE)
        plain = "_".join(re.findall(r"[a-z0-9]+", bare.casefold()))
        if name in {"index", "row"} or name in PAGE_VALUES:
            return f"{{{name}}}"
        if in_rows and heading(bare) in {*self._names, *self._called}:
            return f"{{row.{self._column(bare, address)}}}"
        if plain in self._inputs and not re.match(r"(?:row|column)[._ ]", name, re.IGNORECASE):
            return f"{{{plain}}}"
        if in_rows and (
            re.match(r"(?:row|column)[._ ]", name, re.IGNORECASE) or heading(bare) in self._names or not self._names
        ):
            return f"{{row.{self._column(bare, address)}}}"
        plain = re.sub(r"^[^a-z]+", "", plain)[:30] or "text"
        if plain not in self.missing:
            self.missing.append(plain)
        return f"{{{plain}}}"

    def _column(self, name: str, address: bool = False) -> str:
        """Return the column as the sheet spells it. What cannot be settled stays, and the dry run will tell."""
        wanted = heading(name)
        if wanted in self._names or not self._names:
            return self._names.get(wanted, name.strip())
        if address and self._links:
            return self._links
        near = [real for known, real in self._names.items() if set(wanted.split()) & set(known.split())]
        return near[0] if len(near) == 1 else name.strip()


def build(form: Data, said: str, frame: Repetition, name: str = "", table: Table | None = None) -> Macro:
    """Make a checked macro from the filled-in form.

    Args:
        form: What the model has filled in.
        said: The user's words; a usual value that does not occur there was made up and is dropped.
        frame: What repeats, and how often.
        name: The name that the user chose; empty takes the one of the form.
        table: The sheet, if it could be read.

    Raises:
        MakerError: if that does not make a macro.
    """
    try:
        return _build(form, said, frame, name, table)
    except (KeyError, TypeError, AttributeError, MacroError) as exc:
        log.warning("the draft is not valid: %s", exc)
        reason = f": {exc}" if isinstance(exc, MacroError) else ""
        raise MakerError(f"I could not turn that into a macro{reason}. Try it in other words") from exc


def _build(form: Data, said: str, frame: Repetition, name: str, table: Table | None) -> Macro:
    sheet = find_sheet(said)
    data: Data = {"name": name or _free_name(form["name"]), "description": form["description"], "inputs": []}
    heard = words(said)
    for item in form["inputs"]:
        plain = re.sub(r"^[^a-z]+", "", "_".join(re.findall(r"[a-z0-9]+", item["name"].casefold())))[:30].strip("_")
        if not plain or plain in _LIMITS or plain in {i["name"] for i in data["inputs"]}:
            continue
        value = item["value"].strip()
        usual = value if value and words(value) <= heard else None
        data["inputs"].append({"name": plain, "description": item["description"], "default": usual})
    fixer = _Fixer(table, {i["name"] for i in data["inputs"]}, frame.over == "rows", said)

    if frame.over == "rows":
        misplaced = [s for s in form.get("after", []) if fixer.about_row(s)]
        form = {**form, "steps": [*form["steps"], *misplaced]}
        form["after"] = [s for s in form.get("after", []) if s not in misplaced]

    def fixed(where: str, in_rows: bool) -> list[Data]:
        kept = [fixer.step(s, in_rows=in_rows) for s in form.get(where, []) if not fixer.invented(s)]
        return _without_waits(_last_write_wins(kept) if in_rows else kept)

    once = {where: fixed(where, False) for where in ("before", "after")}
    steps = fixed("steps", frame.over == "rows")
    if not frame.over:
        data["steps"] = steps
    else:
        loop: Data = {"do": "loop", "steps": _once(steps)}
        if frame.over == "rows":
            loop["sheet"] = "{sheet}"
            usual = sheet.address if sheet else None
            data["inputs"].append(
                {"name": "sheet", "type": "sheet", "description": "the Google Sheet", "default": usual}
            )
            if frame.skips:
                clear = skip_condition(said)
                loop["skip_when"] = fixer.condition(clear.model_dump() if clear else form["skip"])
        loop |= with_limits(data, frame.over, frame.count, frame.start or FIRST_ROW)
        loop["on_error"] = "stop" if frame.stops else "continue"
        # The sheet itself needs no step of its own; small models like to add one.
        before = [s for s in once["before"] if not (frame.over == "rows" and _opens_the_sheet(s))]
        data["steps"] = [*before, loop, *once["after"]]
    data["inputs"] += [{"name": name} for name in fixer.missing]
    lift_addresses(data)
    return tidy(make(data))


def _opens_the_sheet(step: Data) -> bool:
    text = step.get("address") or (step.get("text", "") if step["do"] == "request" else "")
    return bool(find_sheet(text) or re.search(r"(?:\b|_)(?:spread)?sheets?(?:\b|_)", text, re.IGNORECASE))


def _last_write_wins(steps: list[Data]) -> list[Data]:
    """Keep only the last plain write into each column: within one turn an earlier one would be overwritten anyway."""
    last = {step["column"]: i for i, step in enumerate(steps) if step["do"] in {"set_cell", "extract"}}
    return [s for i, s in enumerate(steps) if s["do"] not in {"set_cell", "extract"} or last[s["column"]] == i]


def _without_waits(steps: list[Data]) -> list[Data]:
    """Leave out waiting for nothing in particular after a step that waits anyway."""
    kept: list[Data] = []
    for step in steps:
        waits = bool(kept) and kept[-1]["do"] in {"open_page", "click_result"}
        if not (step["do"] == "wait" and not step.get("text") and not step.get("seconds") and waits):
            kept.append(step)
    return kept or steps


def _once(steps: list[Data]) -> list[Data]:
    """Undo a repetition that the model has written out: "scroll, wait, scroll, wait" is "scroll, wait"."""
    for length in range(1, len(steps) // 2 + 1):
        if len(steps) % length == 0 and steps == steps[:length] * (len(steps) // length):
            return steps[:length]
    return steps


def _free_name(text: str) -> str:
    try:
        return macro_name(" ".join(text.replace("_", " ").split()[:6]))
    except MacroError:
        return "my_macro"


def lift_addresses(data: Data) -> None:
    """Turn fixed web addresses of the steps into inputs, which keep them as their usual values."""
    taken = {item["name"] for item in data["inputs"]}

    def visit(steps: list[Data]) -> None:
        for step in steps:
            for inner in ("steps", "then", "otherwise"):
                visit(step.get(inner, []))
            address = step.get("address", "")
            if step["do"] != "open_page" or "{" in address or not address:
                continue
            same = next((i["name"] for i in data["inputs"] if i.get("default") == address), None)
            if same is None:
                parts = (urlsplit(address).hostname or "").split(".")[:-1] or [""]
                # "en.wikipedia.org" is known as wikipedia; short first parts are languages or "www".
                host = next((part for part in parts if len(part) > 3), parts[-1])
                base = re.sub(r"[^a-z0-9]+", "_", host.casefold()).strip("_")
                same = f"{base}_address"[:30] if base[:1].isalpha() else "address"
                while same in taken:
                    same = f"{same[:27]}_2" if not same[-1].isdigit() else f"{same[:-1]}{int(same[-1]) + 1}"
                taken.add(same)
                data["inputs"].append(
                    {"name": same, "type": "address", "description": "page to open", "default": address}
                )
            step["address"] = f"{{{same}}}"

    visit(data["steps"])


def to_form(macro: Macro) -> tuple[Repetition, Data]:
    """Write a macro as the form that the model knows, and what of it repeats.

    Raises:
        MakerError: if it does not fit, for example because it has two loops.
    """
    loops = [i for i, step in enumerate(macro.steps) if isinstance(step, Loop)]
    if len(loops) > 1:
        raise MakerError("This macro has two loops, so please change its steps one by one")

    def plain(step: Step) -> Data:
        if isinstance(step, If):
            return {
                "do": "if",
                **step.when.model_dump(),
                "then": [plain(s) for s in step.then],
                "otherwise": [plain(s) for s in step.otherwise],
            }
        if isinstance(step, Fill):
            return {"do": "fill", "fields": [{"field": k, "value": v} for k, v in step.fields.items()]}
        if isinstance(step, Download):
            return {
                "do": "download",
                "click": step.click,
                "name": step.name,
                "folder": step.folder,
                "type": step.types[0],
            }
        return {"do": step.do, **{k: v for k, v in step.model_dump().items() if k in _STEPS[step.do]}}

    inputs = [
        {"name": i.name, "description": i.description, "value": "" if i.default is None else str(i.default)}
        for i in macro.inputs
        if i.name not in _LIMITS
    ]
    form: Data = {"name": macro.title(), "description": macro.description, "inputs": inputs}
    if not loops:
        return Repetition(), {**form, "steps": [plain(s) for s in macro.steps]}
    at = loops[0]
    loop = macro.steps[at]
    assert isinstance(loop, Loop)  # noqa: S101 - chosen for that above
    form["before"] = [plain(s) for s in macro.steps[:at]]
    form["steps"] = [plain(s) for s in loop.steps]
    form["after"] = [plain(s) for s in macro.steps[at + 1 :]]
    if loop.skip_when:
        form["skip"] = loop.skip_when.model_dump()
    over: Literal["rows", "times"] = "rows" if loop.sheet else "times"
    return Repetition(over, skips=loop.skip_when is not None, stops=loop.on_error == "stop", ends=True), form


# --- from a recording -------------------------------------------------------------------------------------------------


def from_recording(recorded: Sequence[Recorded], name: str = "") -> Macro:
    """Make a draft from what was done while recording, without a model.

    What was opened, clicked and written is kept by name. Where that is not possible, the request itself becomes the
    step and is planned again in each run. Addresses and written texts become inputs with what was used as usual value.

    Raises:
        MakerError: if nothing was recorded.
    """
    data: Data = {"name": name or "recorded_macro", "description": "", "inputs": [], "steps": []}
    for item in recorded:
        data["steps"] += _recorded_steps(item) or [{"do": "request", "text": item.request[:600]}]
    if not data["steps"]:
        raise MakerError("There is nothing to save yet")
    for step in data["steps"]:
        if step["do"] == "write" and "{" not in step["text"]:
            _lift_text(step, data)
    lift_addresses(data)
    if not name:
        data["name"] = _free_name(recorded[0].request)
    data["description"] = clean(", then ".join(item.request for item in recorded), 280)
    try:
        return make(data)
    except MacroError as exc:
        raise MakerError(f"I could not make a macro of that: {exc}") from exc


def _lift_text(step: Data, data: Data) -> None:
    base = "_".join(re.findall(r"[a-z0-9]+", step["field"].casefold()))[:25]
    name = base if base[:1].isalpha() and base not in _LIMITS else "text"
    taken = {item["name"] for item in data["inputs"]}
    while name in taken:
        name = f"{name}_2" if not name[-1].isdigit() else f"{name[:-1]}{int(name[-1]) + 1}"
    data["inputs"].append({"name": name, "description": f"text for {step['field']}"[:200], "default": step["text"]})
    step["text"] = f"{{{name}}}"


def _recorded_steps(item: Recorded) -> list[Data]:
    """Write the steps of one request so that they work on another day; empty if one of them cannot be."""
    found: list[Data] = []
    for done in item.steps:
        if done.outcome.status in {"failed", "declined"}:
            continue
        step = _recorded_step(done)
        if step is None:
            return []
        found.append(step)
    return found


def _recorded_step(done: Done) -> Data | None:
    args, (kind, name) = done.call.args, done.target
    name = clean(name, 100)
    if any("{" in str(value) or "}" in str(value) for value in (*args.values(), name)):
        return None  # braces would be taken for placeholders
    tool = done.call.tool
    if tool == "open_url" and public_address(args["url"]):
        return {"do": "open_page", "address": public_address(args["url"])}
    if tool == "open_app":
        return {"do": "request", "text": f"open {args['name']}"}
    if tool == "click" and name and args.get("kind", "left") == "left":
        return (
            {"do": "click_result", "name": name} if kind == "Hyperlink" else {"do": "request", "text": f"click {name}"}
        )
    if tool == "write" and name and args["text"]:
        return {"do": "write", "field": name, "text": args["text"], "mode": args.get("mode", "replace")}
    if tool == "press":
        return {"do": "request", "text": f"press {args['keys']}"}
    if tool == "scroll":
        return {"do": "request", "text": f"scroll {args['direction']}"}
    if tool == "wait":
        return {"do": "wait", "seconds": min(int(args["seconds"]), 120)}
    return None


def unknown_columns(macro: Macro, table: Table) -> list[str]:
    """Return the columns that the macro uses and the sheet does not have."""
    used = sorted({name[4:].strip() for name in placeholders(macro) if name.startswith("row.")})
    return [name for name in used if table.letter(name) is None]
