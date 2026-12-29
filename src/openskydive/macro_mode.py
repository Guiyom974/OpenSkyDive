"""The conversation about macros: describe or record one, review and change it, save it, and run it later with inputs.

:class:`MacroMode` lives as long as the session and gets every request first. It answers those about macros, takes all
of them while a draft is on the table, and leaves the rest alone. Nothing is saved before the user has approved the
draft as it was shown last.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal, Protocol

from openskydive import macro_edit, macro_words
from openskydive.agent import Result
from openskydive.macro_maker import Maker, MakerError, Recorded, from_recording, unknown_columns
from openskydive.macros import Input, Macro, MacroError, MacroStore, describe, macro_name
from openskydive.pages import public_address
from openskydive.sheets import SheetRef, Table, find_sheet
from openskydive.state import clean
from openskydive.webdesk import StepError

log = logging.getLogger(__name__)

# After this long without a word, a request is meant for the computer again; the draft can be reopened.
IDLE_S = 600.0
MAX_RECORDED = 20
MAX_DESCRIPTION = 1800
KEPT_VERSIONS = 20
# More lines than this do not fit above the taskbar of a small laptop.
PAGE_LINES = 24

State = Literal["idle", "describing", "recording", "reviewing", "asking"]

HOW_TO_REVIEW = (
    'Say "save it", "test it", or a change such as "delete step 3", "skip rows where the status is done" or "undo".'
)
_REOPEN = frozenset(
    {"reopen the draft", "open the draft", "continue the draft", "go on with the draft", "show the draft"}
)


class Hands(Protocol):
    """What the conversation needs from the computer; tests replace it."""

    def front_sheet(self) -> SheetRef | None:
        """Return the Google Sheet in front, if there is one."""

    def read_sheet(self, ref: SheetRef) -> Table:
        """Read a sheet."""

    def run_macro(self, macro: Macro, values: dict[str, str], dry: bool) -> Result:
        """Carry out a macro."""


@dataclass
class _Draft:
    """A macro that is being worked on."""

    macro: Macro
    # Earlier versions, newest last, for "undo".
    before: list[Macro] = field(default_factory=list)
    # The sheet it is about, if it was read, for the names of its columns.
    table: Table | None = None
    # The name it was saved under, if this is a change of a saved one.
    saved_as: str = ""


@dataclass
class _Start:
    """A macro that is about to run and still lacks inputs."""

    macro: Macro
    values: dict[str, str]
    dry: bool
    # Whether it is tested during its review.
    testing: bool = False


class MacroMode:
    """Keeps track of where the conversation is."""

    def __init__(self, store: MacroStore, maker: Maker, clock: Callable[[], float] = time.monotonic) -> None:
        """Connect the saved macros and the model that drafts new ones."""
        self.store, self._maker, self._clock = store, maker, clock
        self._state: State = "idle"
        self._touched = 0.0
        self._name = ""
        self._recorded: list[Recorded] = []
        self._draft: _Draft | None = None
        self._start: _Start | None = None

    @property
    def state(self) -> State:
        """Where the conversation is; a long silence ends it, except a recording."""
        if self._state not in {"idle", "recording"} and self._clock() - self._touched > IDLE_S:
            self._state, self._start = "idle", None
        return self._state

    @property
    def listening(self) -> bool:
        """Whether the next request belongs to a macro and must arrive here word for word."""
        return self.state in {"describing", "reviewing", "asking"}

    @property
    def has_draft(self) -> bool:
        """Whether there is an unsaved macro to come back to."""
        return self._draft is not None

    @property
    def recording(self) -> bool:
        """Whether finished requests are being recorded."""
        return self.state == "recording"

    def expects(self, request: str) -> bool:
        """Return whether ``request`` must arrive here before any other way may take it for its own.

        "Save it" during a review saves the macro and not the document in front, and what describes a macro is not
        done now. While recording, only the words about the recording itself belong here.
        """
        return self.listening or (self.recording and macro_words.while_recording(request) is not None)

    def handle(self, request: str, hands: Hands, tell: Callable[[str], None]) -> Result | None:
        """Answer ``request`` if it is about macros.

        Args:
            request: The user's words.
            hands: Reads sheets and runs macros.
            tell: Called with a short description of what is about to happen.

        Returns:
            The answer, or ``None`` if this is an ordinary request.
        """
        state = self.state
        self._touched = self._clock()
        try:
            if state == "asking":
                return self._answered(request, hands)
            if state == "reviewing":
                return self._review(request, hands, tell)
            if state == "recording":
                return self._while_recording(request)
            if state == "describing":
                return self._described(request, hands, tell)
            return self._command(request, hands, tell)
        except (MacroError, MakerError, StepError) as exc:
            # The state stays as it was, so that the user can try again.
            return Result("fail", f"{str(exc).rstrip('. ')}.", stays=self.listening)

    def did(self, request: str, result: Result) -> None:
        """Record a request that was carried out, if a recording is running and it worked."""
        if self.recording and result.end == "done" and len(self._recorded) < MAX_RECORDED:
            self._recorded.append(Recorded(request, tuple(result.steps)))

    def set_aside(self) -> bool:
        """Leave whatever is being asked or reviewed, and return whether there was anything. The draft is kept."""
        was_listening = self.listening
        if was_listening:
            self._state, self._start = "idle", None
        return was_listening

    def run_part(self, name: str, inputs: str, hands: Hands) -> Result:
        """Run a saved macro as one step of a longer request, where nothing can be asked in between."""
        macro = self.store.load().get(name)
        if macro is None:
            return Result("fail", f'There is no macro "{clean(name, 60)}".')
        found = macro_words.arguments(inputs, macro)
        missing = [i.name for i in macro.inputs if i.default is None and i.name not in found.values]
        if found.unclear or missing:
            what = f'what "{clean(found.unclear, 60)}" means' if found.unclear else missing[0].replace("_", " ")
            return Result("fail", f'For the macro "{macro.title()}" I need to know {what}.')
        result = self._prepare(_Start(macro, found.values, dry=False), hands)
        # A wrong value makes _prepare ask; there is no room for an answer here.
        self._state, self._start = "idle", None
        return Result("fail", result.message) if result.end == "ask" else result

    # --- at any time -------------------------------------------------------------------------------------------------

    def _command(self, request: str, hands: Hands, tell: Callable[[str], None]) -> Result | None:
        if self._draft and " ".join(request.casefold().split()).strip(" .!?") in _REOPEN:
            return self._show("Here is the draft again.")
        saved = self.store.load()
        command = macro_words.understand(request, saved)
        if command is None:
            return None
        if command.kind == "list":
            return _listing(saved)
        if command.kind == "unknown":
            return Result("fail", f'There is no macro "{clean(command.name, 60)}". {_listing(saved).message}')
        if command.kind in {"enter", "create", "record"}:
            return self._begin(command, hands, tell)
        macro = saved[command.name]
        if command.kind == "show":
            return Result("done", f'This is the macro "{macro.title()}".', detail=describe(macro), stays=True)
        if command.kind == "delete":
            self.store.delete(command.name)
            # Kept as a draft, so that a slip of the tongue does not cost the work.
            self._draft = _Draft(macro)
            return Result("done", f'I deleted the macro "{macro.title()}". Say "reopen the draft" to get it back.')
        if command.kind == "edit":
            self._draft = _Draft(macro, saved_as=macro.name)
            return self._show(f'This is the macro "{macro.title()}".')
        found = macro_words.arguments(command.what, macro)
        if found.unclear:
            needs = ", ".join(i.name.replace("_", " ") for i in macro.inputs) or "nothing"
            return Result(
                "fail", f'I did not start, because I do not know what "{clean(found.unclear, 80)}" means here. '
                f"This macro takes: {needs}.",
            )  # fmt: skip
        return self._prepare(_Start(macro, found.values, command.dry), hands)

    def _begin(self, command: macro_words.Command, hands: Hands, tell: Callable[[str], None]) -> Result:
        self._name, self._recorded = command.name, []
        if command.kind == "record":
            self._state = "recording"
            return Result(
                "done", 'Recording. Tell me the steps one after another, and I do each at once. Say "stop recording" '
                "when you are done.",
            )  # fmt: skip
        if command.kind == "create":
            return self._describe(command.what, hands, tell)
        self._state = "describing"
        return Result(
            "done", 'Macro mode. Describe the whole task in one go, or say "record" and show me the steps one by one.',
            stays=True,
        )  # fmt: skip

    # --- making one --------------------------------------------------------------------------------------------------

    def _described(self, request: str, hands: Hands, tell: Callable[[str], None]) -> Result:
        if macro_words.discards(request):
            self._state = "idle"
            return Result("done", "I left macro mode.")
        if macro_words.starts_recording(request):
            return self._begin(macro_words.Command("record", self._name), hands, tell)
        # "Create a macro called X that ..." is fine as well although macro mode is on already.
        command = macro_words.understand(request, ())
        if command and command.kind in {"create", "record", "enter"}:
            return self._begin(command, hands, tell)
        return self._describe(request, hands, tell)

    def _describe(self, text: str, hands: Hands, tell: Callable[[str], None]) -> Result:
        self._state = "describing"
        if len(text) > MAX_DESCRIPTION:
            raise MakerError("That is too long. Describe the main steps first and add the others during the review")
        table = self._look_at_sheet(text, hands, tell)
        tell("Writing down the steps")
        macro = self._maker.draft(text, self._name, table)
        if not find_sheet(text) and macro_words.says_this_sheet(text) and (ref := hands.front_sheet()):
            sheet = next((i for i in macro.inputs if i.type == "sheet"), None)
            macro = macro_edit.set_default(macro, sheet.name, ref.address) if sheet else macro
        self._draft = _Draft(macro, table=table)
        return self._show("This is what I understood. Please check it.")

    def _look_at_sheet(self, text: str, hands: Hands, tell: Callable[[str], None]) -> Table | None:
        """Read the sheet that a description names, because the steps need the real names of its columns."""
        ref = find_sheet(text) or (hands.front_sheet() if macro_words.says_this_sheet(text) else None)
        if ref is None:
            return None
        tell("Reading the sheet")
        try:
            return hands.read_sheet(ref)
        except StepError as exc:
            log.warning("drafting without the sheet: %s", exc)
            return None

    def _while_recording(self, request: str) -> Result | None:
        what = macro_words.while_recording(request)
        if what is None and macro_words.understand(request, self.store.load()):
            raise MacroError('I am recording. Say "stop recording" first; a macro cannot contain another one')
        if what == "discard":
            self._state, self._recorded = "idle", []
            return Result("done", "I threw the recording away.")
        if what == "forget last":
            if not self._recorded:
                return Result("fail", "Nothing is recorded yet.")
            gone = self._recorded.pop()
            return Result("done", f'I left out "{clean(gone.request, 60)}". The screen stays as it is.')
        if what == "end":
            if not self._recorded:
                self._state = "idle"
                return Result("fail", "Nothing was recorded, so there is nothing to save.")
            self._draft = _Draft(from_recording(self._recorded, self._name))
            return self._show(
                'This is what I recorded. To do it for every row of a sheet, say "repeat steps 1 to 3 for every row".'
            )
        return None

    # --- the review --------------------------------------------------------------------------------------------------

    def _show(self, introduction: str, page: int = 0) -> Result:
        """Present the draft and wait for the user's decision."""
        assert self._draft is not None  # noqa: S101 - the caller has just set or used it
        self._state = "reviewing"
        macro = self._draft.macro
        message = f"{introduction} {HOW_TO_REVIEW}"
        if self._draft.table and (missing := unknown_columns(macro, self._draft.table)):
            there = ", ".join(clean(name, 30) for name in self._draft.table.names()[:8])
            message = (
                f'{introduction} The sheet has no column "{clean(missing[0], 40)}", only {there}. Say, for example, '
                f'"the column {clean(missing[0], 40)} is called ...".'
            )
        lines = f'"{macro.title()}"\n{describe(macro)}'.splitlines()
        start = page * PAGE_LINES if page * PAGE_LINES < len(lines) else 0
        shown = lines[start : start + PAGE_LINES]
        if start + PAGE_LINES < len(lines):
            shown.append('... Say "show the rest" for the other steps.')
        return Result("done", message, detail="\n".join(shown), stays=True)

    def _review(self, request: str, hands: Hands, tell: Callable[[str], None]) -> Result:
        draft = self._draft
        assert draft is not None  # noqa: S101 - there is one in this state
        if macro_words.wants_rest(request):
            return self._show("These are the other steps.", page=1)
        edit = macro_words.understand_edit(request)
        if edit is None:
            if find_sheet(request) and len(request.split()) == 1:
                return self._changed(
                    macro_edit.set_default(draft.macro, "sheet", request.strip()), "I noted the sheet."
                )
            tell("Changing the steps")
            return self._changed(self._maker.revise(draft.macro, request, draft.table), "I changed it.")
        if edit.kind == "save":
            return self._save(edit.name)
        if edit.kind == "run":
            return self._save_and_run(edit, hands)
        if edit.kind == "cancel":
            self._state = "idle"
            return Result("done", 'I left it unsaved. Say "reopen the draft" if you want it back.')
        if edit.kind == "show":
            return self._show("Here it is again.")
        if edit.kind == "undo":
            if not draft.before:
                return self._show("There is nothing to undo.")
            draft.macro = draft.before.pop()
            return self._show("I took the last change back.")
        if edit.kind == "dry run":
            return self._prepare(_Start(draft.macro, _values(edit.text, draft.macro), dry=True, testing=True), hands)
        return self._changed(self._apply(edit, draft, tell), "Done.")

    def _changed(self, macro: Macro, introduction: str) -> Result:
        draft = self._draft
        assert draft is not None  # noqa: S101 - called during the review only
        if macro == draft.macro:
            return self._show("Nothing has changed.")
        draft.before = [*draft.before, draft.macro][-KEPT_VERSIONS:]
        draft.macro = macro
        return self._show(introduction)

    def _apply(self, edit: macro_words.Edit, draft: _Draft, tell: Callable[[str], None]) -> Macro:
        """Return the draft with one change."""
        macro = draft.macro
        where: Literal["before", "after"] = "before" if edit.name == "before" else "after"
        if edit.kind in {"change", "add"}:
            tell("Writing down the step")
            step = self._maker.step(edit.text, macro, draft.table)
            if edit.kind == "change":
                return macro_edit.replace_step(macro, edit.number, step)
            return macro_edit.insert_step(macro, step, edit.number, where)
        simple: dict[str, Callable[[], Macro]] = {
            "rename": lambda: macro_edit.rename(macro, macro_name(edit.name)),
            "delete": lambda: macro_edit.delete_step(macro, edit.number),
            "move": lambda: macro_edit.move_step(macro, edit.number, where, edit.other),
            "swap": lambda: macro_edit.swap_steps(macro, edit.number, edit.other),
            "skip": lambda: macro_edit.set_skip(macro, edit.condition),
            "no skip": lambda: macro_edit.set_skip(macro, None),
            "on error": lambda: macro_edit.set_on_error(macro, "stop" if edit.text == "stop" else "continue"),
            "ask each time": lambda: macro_edit.set_default(macro, _input_called(macro, edit.name).name, None),
            "default": lambda: self._set_default(macro, edit),
            "input": lambda: macro_edit.make_input(macro, edit.text, macro_name(edit.name or "text")),
            "repeat": lambda: macro_edit.repeat_steps(
                macro, edit.number, edit.other, edit.text == "rows", int(edit.name) if edit.name else None
            ),
            "column": lambda: macro_edit.rename_column(macro, edit.text, edit.name),
        }
        return simple[edit.kind]()

    @staticmethod
    def _set_default(macro: Macro, edit: macro_words.Edit) -> Macro:
        item = _input_called(macro, edit.name)
        value = macro_words.answer(edit.text, item)
        if value is None or value == macro_words.THIS_SHEET:
            raise MacroError(f'"{clean(edit.text, 60)}" does not fit the input {item.name.replace("_", " ")}')
        return macro_edit.set_default(macro, item.name, int(value) if item.type == "number" else value)

    def _save(self, name: str) -> Result:
        draft = self._draft
        assert draft is not None  # noqa: S101 - called during the review only
        macro = macro_edit.rename(draft.macro, macro_name(name)) if name else draft.macro
        if macro.name != draft.saved_as and macro.name in self.store.load():
            draft.macro = macro
            # One more yes is asked for by giving it a name of its own or deleting the old one.
            raise MacroError(f'There is a macro "{macro.title()}" already. Say "save it as" and another name')
        self.store.save(macro)
        self._state, self._draft = "idle", None
        example = f"run the {macro.title()} macro{' for the first 15 rows' if macro.input('rows') else ''}"
        return Result("done", f'Saved. From now on you can say "{example}".')

    def _save_and_run(self, edit: macro_words.Edit, hands: Hands) -> Result:
        """Save and run in one go. Without the word "save", the draft is not approved yet, so nothing happens."""
        assert self._draft is not None  # noqa: S101 - called during the review only
        if not edit.number:
            again = f"save it and run it {edit.text}".strip()
            raise MacroError(
                f'I only run a macro that you have saved. Say "{clean(again, 80)}", or "test it" for a preview'
            )
        macro = self._draft.macro
        # Before saving, so that a misheard number does not end the review.
        values = _values(edit.text, macro)
        self._save(edit.name)
        return self._prepare(_Start(macro, values, dry=False), hands)

    # --- running one -------------------------------------------------------------------------------------------------

    def _prepare(self, start: _Start, hands: Hands) -> Result:
        """Fill in what is known, ask for what is missing, and run."""
        for item in start.macro.inputs:
            given = start.values.get(item.name)
            if given is None and item.default is not None:
                start.values[item.name] = given = str(item.default)
            if given is None:
                return self._ask(start, item, "")
            checked, problem = _check(item, given, hands)
            if checked is None:
                del start.values[item.name]
                return self._ask(start, item, problem)
            start.values[item.name] = checked
        self._state, self._start = ("reviewing" if start.testing else "idle"), None
        result = hands.run_macro(start.macro, start.values, start.dry)
        if start.testing:
            result.message += ' Say "save it" if that is right, or change a step.'
            result.stays = True
        return result

    def _ask(self, start: _Start, item: Input, problem: str) -> Result:
        self._state, self._start = "asking", start
        questions = {
            "sheet": 'Which Google Sheet? Give me its address, or open it and say "this one".',
            "address": f"Which address for {item.name.replace('_', ' ')}?",
            "number": "How many rows?" if item.name == "rows" else f"How many {item.name.replace('_', ' ')}?",
        }
        question = questions.get(item.type, f"What should I use for {item.name.replace('_', ' ')}?")
        return Result("ask", f"{problem} {question}".strip(), stays=True)

    def _answered(self, request: str, hands: Hands) -> Result:
        start = self._start
        assert start is not None  # noqa: S101 - there is one in this state
        if macro_words.discards(request) or request.casefold().strip(" .!") in {"no", "never mind"}:
            self._state, self._start = ("reviewing" if start.testing else "idle"), None
            return Result("done", "Okay, I did not start it.", stays=start.testing)
        item = next(i for i in start.macro.inputs if i.name not in start.values)
        value = macro_words.answer(request, item)
        if value is None:
            return self._ask(start, item, "That does not fit.")
        start.values[item.name] = value
        return self._prepare(start, hands)


def _values(text: str, macro: Macro) -> dict[str, str]:
    """Read the inputs for a draft from what was said after "test it" or "run it"."""
    found = macro_words.arguments(text, macro)
    if found.unclear:
        raise MacroError(f'I do not know what "{clean(found.unclear, 80)}" means for this macro')
    return found.values


def _check(item: Input, value: str, hands: Hands) -> tuple[str | None, str]:
    """Return the value in the form in which it is used, or ``None`` and what is wrong with it."""
    if item.type == "number":
        return (value, "") if value.isdecimal() and int(value) > 0 else (None, "That is not a number from 1 on.")
    if item.type == "address":
        address = public_address(value)
        return (address, "") if address else (None, f'"{clean(value, 60)}" is not a web address that I may open.')
    if item.type == "sheet" and value == macro_words.THIS_SHEET:
        ref = hands.front_sheet()
        return (ref.address, "") if ref else (None, "The window in front shows no Google Sheet.")
    return value, ""


def _input_called(macro: Macro, name: str) -> Input:
    """Find an input by the words that the user said, such as "first row" or "the number of rows"."""
    wanted = "_".join(name.casefold().removeprefix("the ").replace("number of ", "").split())
    if found := macro.input(wanted):
        return found
    names = ", ".join(i.name.replace("_", " ") for i in macro.inputs) or "none"
    raise MacroError(f'There is no input "{clean(name, 40)}". The inputs are: {names}')


def _listing(saved: dict[str, Macro]) -> Result:
    if not saved:
        return Result("done", 'You have no macros yet. Say "enter macro mode" to make one.')
    lines = []
    for macro in saved.values():
        takes = ", ".join(i.name.replace("_", " ") for i in macro.inputs)
        lines.append(f"{macro.title()}: {clean(macro.description, 120)}{f' (takes {takes})' if takes else ''}")
    names = ", ".join(macro.title() for macro in saved.values())
    return Result(
        "done", f"You have {len(saved)} macro{'s' if len(saved) > 1 else ''}: {names}.", detail="\n".join(lines)
    )
