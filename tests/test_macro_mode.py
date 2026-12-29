"""The conversation about macros, with a model that gives prepared answers: drafting, reviewing, saving and calling."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from openskydive.agent import Result, Step
from openskydive.desktop import EffectStatus, Outcome
from openskydive.errands import Errand, Writer
from openskydive.macro_maker import Maker, MakerError, Recorded, from_recording
from openskydive.macro_mode import IDLE_S, PAGE_LINES, MacroMode
from openskydive.macro_words import repetition, skip_condition, understand_edit, without_settled
from openskydive.macros import Macro, MacroError, MacroStore, make, outline
from openskydive.policy import holds_secret
from openskydive.session import Session
from openskydive.sheets import Cell, SheetRef, Table
from openskydive.tools import Call
from openskydive.webdesk import StepError
from openskydive.workflow import Workflow
from test_agent import CalmWatch

KEY = "b" * 44
SHEET = SheetRef(KEY, "3")
TABLE = Table(
    "Links",
    {
        1: {"A": Cell("Website"), "B": Cell("Status")},
        2: {"A": Cell("https://example.com"), "B": Cell("")},
    },
)
REFERENCE = (
    "Open this sheet and go through the rows. Visit the URL, click the first result link and set the status to done. "
    "Skip rows where the status is not empty."
)
FORM = {
    "name": "visit websites",
    "description": "Visits each website",
    "inputs": [],
    "before": [{"do": "request", "text": "open this sheet"}],
    "steps": [
        {"do": "open_page", "address": "{row.url}"},
        {"do": "wait", "text": "page loaded"},
        {"do": "click_result", "name": "first result link"},
        {"do": "set_cell", "column": "status", "value": "done"},
    ],
    "skip": {"value": "{row.status}", "test": "is not empty", "than": ""},
}


class ScriptedMaker(Maker):
    """Fills in the forms that a test gives, in order, and keeps what it was asked."""

    def __init__(self, *replies: dict[str, Any]) -> None:
        super().__init__(httpx.Client())
        self.replies, self.asked = list(replies), []  # type: ignore[var-annotated]

    def _ask(self, system: str, user: str, schema: dict[str, Any], max_tokens: int) -> dict[str, Any]:
        self.asked.append(user)
        if not self.replies:
            raise MakerError("I could not work that out")
        return self.replies.pop(0)


class FakeHands:
    """A computer with one sheet in front, on which macros only leave a note."""

    def __init__(self, ref: SheetRef | None = SHEET, table: Table | None = TABLE) -> None:
        self.ref, self.table = ref, table
        self.ran: list[tuple[str, dict[str, str], bool]] = []

    def front_sheet(self) -> SheetRef | None:
        return self.ref

    def read_sheet(self, ref: SheetRef) -> Table:
        if self.table is None:
            raise StepError("not signed in")
        return self.table

    def run_macro(self, macro: Macro, values: dict[str, str], dry: bool) -> Result:
        self.ran.append((macro.name, dict(values), dry))
        return Result("done", "Finished.")


class Talk:
    """One conversation."""

    def __init__(self, folder: Path, *replies: dict[str, Any], hands: FakeHands | None = None) -> None:
        self.time = 0.0
        self.store = MacroStore(folder / "macros", holds_secret)
        self.maker = ScriptedMaker(*replies)
        self.mode = MacroMode(self.store, self.maker, lambda: self.time)
        self.hands = hands or FakeHands()

    def say(self, *requests: str) -> Result | None:
        result = None
        for request in requests:
            result = self.mode.handle(request, self.hands, lambda _text: None)
        return result

    def told(self, *requests: str) -> Result:
        result = self.say(*requests)
        assert result is not None
        return result


# --- from words to a draft --------------------------------------------------------------------------------------------


def test_describe_review_save_and_call_in_a_later_session(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM)
    shown = talk.told("create a macro called sheet link checker", REFERENCE)
    # The columns are spelled as in the sheet, and opening it is no step.
    for part in ("Open [Website]", 'Write "done" into the column Status', "Skip it when [Status] is not empty"):
        assert part in shown.detail
    assert "open this sheet" not in shown.detail
    assert shown.stays
    assert talk.store.load() == {}, "nothing is saved before the user agrees"
    assert talk.told("save it").end == "done"
    later = Talk(tmp_path)
    assert later.told("Run the sheet_link_checker macro for the first 15 rows").end == "done"
    assert later.hands.ran == [("sheet_link_checker", {"sheet": SHEET.address, "first_row": "2", "rows": "15"}, False)]


def test_the_model_never_sees_the_key_of_a_sheet(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM)
    talk.say(f"create a macro that goes through the rows of {SHEET.address}, opens the website and sets the status")
    assert KEY not in talk.maker.asked[0]
    assert f"spreadsheets/d/{KEY[:12]}..., tab 3" in talk.told("show it").detail
    talk.say("save it as x")
    assert talk.store.load()["x"].input("sheet").default == SHEET.address  # type: ignore[union-attr]


def test_an_unreadable_sheet_does_not_stop_the_draft(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM, hands=FakeHands(table=None))
    assert "[url]" in talk.told(f"create a macro: {REFERENCE}").detail


def test_wrong_columns_are_pointed_out_and_can_be_named(tmp_path: Path) -> None:
    form = {**FORM, "steps": [{"do": "set_cell", "column": "Result", "value": "{row.Colour}"}]}
    talk = Talk(tmp_path, form)
    assert 'no column "Colour"' in talk.told(f"create a macro: {REFERENCE}").message
    assert "[Website]" in talk.told("the column Colour is called Website").detail


def test_a_failed_draft_leaves_the_user_where_they_were(tmp_path: Path) -> None:
    talk = Talk(tmp_path)
    assert talk.told("create a macro that does something odd with many words").end == "fail"
    assert talk.mode.listening
    assert "left" in talk.told("cancel").message
    assert not talk.mode.listening


# --- the review -------------------------------------------------------------------------------------------------------


def test_steps_can_be_changed_moved_undone_and_tested(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM)
    talk.say(f"create a macro called x: {REFERENCE}")
    assert "Wait 5 seconds" in talk.told("add a step after 2: wait 5 seconds").detail
    assert "Wait 5 seconds" not in talk.told("undo").detail
    assert "If one fails: stop" in talk.told("stop when a row fails").detail
    assert "Skip it" not in talk.told("don't skip any rows").detail
    assert talk.told("delete step 40").end == "fail"
    assert talk.told("use 20 rows by default").end == "done"
    tested = talk.told("test it for 3 rows")
    assert talk.hands.ran[-1][1]["rows"] == "3"
    assert talk.hands.ran[-1][2] is True
    assert tested.stays
    assert talk.mode.listening
    talk.say("save it as link visitor")
    assert talk.store.load()["link_visitor"].input("rows").default == 20  # type: ignore[union-attr]


def test_free_wording_goes_to_the_model_and_keeps_the_inputs(tmp_path: Path) -> None:
    changed = {**FORM, "steps": [*FORM["steps"], {"do": "click_result", "name": "About"}]}  # type: ignore[misc]
    talk = Talk(tmp_path, FORM, changed)
    talk.say(f"create a macro called x: {REFERENCE}", "use 7 rows by default")
    result = talk.told("at each site I would like the page About to be opened as well")
    assert 'Click the link "About"' in result.detail
    assert "usually 7" in result.detail


def test_saving_never_replaces_another_macro_by_accident(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM, FORM)
    talk.say(f"create a macro called x: {REFERENCE}", "save it")
    refused = talk.told(f"create a macro called x: {REFERENCE}", "save it")
    assert refused.end == "fail"
    assert "already" in refused.message
    assert talk.told("save it as y").end == "done"
    assert talk.told("edit the macro x", "stop on errors", "save it").end == "done"
    assert talk.store.load()["x"].loop().on_error == "stop"  # type: ignore[union-attr]


def test_a_draft_runs_only_together_with_saving_it(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM)
    talk.say(f"create a macro called x: {REFERENCE}")
    refused = talk.told("run it for 5 rows")
    assert refused.end == "fail"
    assert "save it and run it for 5 rows" in refused.message
    assert talk.told("save it and run it for 5 purple rows").end == "fail"
    assert (talk.hands.ran, talk.store.load(), talk.mode.listening) == ([], {}, True)
    assert talk.told("save it and run it for 5 rows").end == "done"
    assert talk.hands.ran == [("x", {"sheet": SHEET.address, "first_row": "2", "rows": "5"}, False)]
    assert not talk.mode.has_draft


@pytest.mark.parametrize(
    ("said", "kind", "number", "text", "name"),
    [
        ("run it", "run", 0, "", ""),
        ("yes, save it as link test and run it now", "run", 1, "", "link test"),
        ("run it as a dry run for 3 rows", "dry run", 0, "for 3 rows", ""),
        ("save it", "save", 0, "", ""),
        ("do a test", "dry run", 0, "", ""),
    ],
)
def test_words_for_running_a_draft(said: str, kind: str, number: int, text: str, name: str) -> None:
    edit = understand_edit(said)
    assert edit is not None
    assert (edit.kind, edit.number, edit.text, edit.name) == (kind, number, text, name)


def test_secrets_are_not_saved(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM)
    talk.say(f"create a macro called x: {REFERENCE}", 'add: write "my password is hunter2" into the Status column')
    assert "secrets" in talk.told("save it").message
    assert talk.store.load() == {}


def test_a_draft_is_never_lost_by_one_word(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM)
    talk.say(f"create a macro called x: {REFERENCE}", "cancel")
    assert talk.say("open Notepad") is None
    assert "Open [Website]" in talk.told("reopen the draft").detail
    assert talk.mode.set_aside()
    assert talk.mode.has_draft
    talk.say("reopen the draft", "save it", "delete the macro x")
    assert talk.store.load() == {}
    assert "Open [Website]" in talk.told("reopen the draft").detail


def test_the_review_ends_after_a_long_silence(tmp_path: Path) -> None:
    talk = Talk(tmp_path, FORM)
    talk.say(f"create a macro called x: {REFERENCE}")
    talk.time = IDLE_S + 1
    assert not talk.mode.listening
    assert talk.say("open Notepad") is None


def test_long_summaries_come_in_two_parts(tmp_path: Path) -> None:
    steps = [{"do": "request", "text": f"press {n}"} for n in range(1, 26)]
    talk = Talk(tmp_path)
    talk.store.save(make({"name": "long", "steps": steps}))
    first = talk.told("edit the macro long")
    assert len(first.detail.splitlines()) == PAGE_LINES + 1
    assert "25. Press 25" in talk.told("show the rest").detail


# --- running ----------------------------------------------------------------------------------------------------------


@pytest.fixture
def saved(tmp_path: Path) -> Talk:
    """A conversation with one saved macro whose sheet is asked for each time."""
    talk = Talk(tmp_path, FORM)
    talk.say(f"create a macro called boat checker: {REFERENCE}", "always ask for the sheet", "save it")
    return talk


def test_missing_inputs_are_asked_for_one_by_one(saved: Talk) -> None:
    assert saved.told("run the boat checker macro").end == "ask"
    assert saved.told("this one").message == "How many rows?"
    assert "does not fit" in saved.told("banana").message
    assert saved.told("twelve").end == "done"
    assert saved.hands.ran == [("boat_checker", {"sheet": SHEET.address, "first_row": "2", "rows": "12"}, False)]


def test_asking_can_be_given_up(saved: Talk) -> None:
    saved.say("run the boat checker macro")
    assert "did not start" in saved.told("never mind").message
    assert saved.hands.ran == []
    assert not saved.mode.listening


def test_unclear_words_stop_the_run(saved: Talk) -> None:
    result = saved.told("run the boat checker macro for 3 rows except the red ones")
    assert result.end == "fail"
    assert saved.hands.ran == []


def test_this_sheet_needs_a_sheet_in_front(saved: Talk) -> None:
    saved.hands.ref = None
    result = saved.told("run the boat checker macro on this sheet for 3 rows")
    assert result.end == "ask"
    assert "no Google Sheet" in result.message


def test_listing_showing_and_unknown_names(saved: Talk) -> None:
    assert "boat checker" in saved.told("what macros do I have").message
    assert "Open [Website]" in saved.told("show the macro boat checker").detail
    assert saved.told("run the banana macro").end == "fail"
    assert saved.say("what time is it") is None


# --- recording --------------------------------------------------------------------------------------------------------


def done(tool: str, args: dict[str, Any], target: tuple[str, str] = ("", ""), status: str = "ok") -> Step:
    """One step as the agent reports it."""
    return Step(1, Call(tool, args), Outcome(status, ""), 0.0, 0.0, target)  # type: ignore[arg-type]


def test_recorded_actions_become_steps_with_inputs(tmp_path: Path) -> None:
    talk = Talk(tmp_path)
    assert "Recording" in talk.told("record a macro called shop search").message
    for request, steps in (
        ("open the shop", [done("open_url", {"url": "https://shop.example.com/find"})]),
        ("search for a lamp", [
            done("click", {"element": 3, "kind": "left"}, ("Button", "Menu"), "failed"),
            done("write", {"element": 4, "text": "lamp", "mode": "replace"}, ("Edit", "Search")),
            done("press", {"keys": "enter"}),
        ]),
        ("open the first one", [done("click", {"element": 9, "kind": "left"}, ("Hyperlink", "Red lamp"))]),
        ("draw a circle around it", [done("sketch", {"what": "circle"})]),
    ):  # fmt: skip
        assert talk.say(request) is None, "while recording, requests are carried out as usual"
        talk.mode.did(request, Result("done", "Done.", steps))
    talk.mode.did("something that failed", Result("fail", "No."))
    shown = talk.told("stop recording")
    steps = [s for _, s in outline(talk.mode._draft.macro)]  # type: ignore[union-attr]
    assert [s.do for s in steps] == ["open_page", "write", "request", "click_result", "request"]
    assert "[search] text, usually lamp" in shown.detail
    assert "usually https://shop.example.com/find" in shown.detail
    assert "5. Draw a circle around it" in shown.detail
    looped = talk.told("repeat steps 2 to 4 for every row of the sheet")
    assert "For each row of [sheet]" in looped.detail
    assert talk.told("save it").end == "done"


def test_a_recording_can_be_corrected_or_thrown_away(tmp_path: Path) -> None:
    talk = Talk(tmp_path)
    talk.say("record a macro")
    talk.mode.did("open Paint", Result("done", "Done."))
    assert "open Paint" in talk.told("forget the last step").message
    assert talk.told("stop recording").end == "fail"
    talk.say("record a macro")
    talk.mode.did("open Paint", Result("done", "Done."))
    talk.say("cancel the recording")
    assert not talk.mode.recording
    assert not talk.mode.has_draft


def test_braces_in_recorded_texts_are_no_placeholders() -> None:
    step = done("write", {"element": 1, "text": "{row.secret}", "mode": "replace"}, ("Edit", "Box"))
    macro = from_recording([Recorded("type the thing", (step,))])
    assert [s.do for s in macro.steps] == ["request"]
    with pytest.raises(MakerError):
        from_recording([])


# --- what the description itself says ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "over", "count", "start", "skips", "stops"),
    [
        ("for the first 20 rows of my sheet open the link", "rows", 20, None, False, False),
        ("go through my google sheet from row 5 and open each site", "rows", None, 5, False, False),
        ("press tab 7 times", "times", 7, None, False, False),
        ("open Paint and draw a house", "", None, None, False, False),
        ("for each row open the site, skip the ones already done, stop if one fails", "rows", None, None, True, True),
        ("open the sheet with the budget", "", None, None, False, False),
        ("write hello and press enter several times", "times", None, None, False, False),
    ],
)
def test_repetition_is_read_from_the_words(
    text: str, over: str, count: int | None, start: int | None, skips: bool, stops: bool
) -> None:
    found = repetition(text)
    assert (found.over, found.count, found.start, found.skips, found.stops) == (over, count, start, skips, stops)


def test_what_is_settled_is_not_shown_to_the_model() -> None:
    text = "for the first 20 rows of my sheet, open the link, skip rows where the status is done, stop if one fails"
    condition = skip_condition(text)
    assert condition is not None
    assert (condition.test, condition.than) == ("is", "done")
    assert without_settled(text) == "open the link"


def test_invented_texts_and_steps_are_dropped(tmp_path: Path) -> None:
    form = {
        "name": "note", "description": "", "inputs": [{"name": "who", "description": "", "value": "Barbara"}],
        "steps": [
            {"do": "request", "text": "open Notepad"},
            {"do": "write", "field": "Editor", "text": "Dear customer, we are pleased"},
            {"do": "request", "text": "shut down Windows"},
        ],
    }  # fmt: skip
    macro = Talk(tmp_path, form).maker.draft("open Notepad and write the usual letter")
    assert [s.do for s in macro.steps] == ["request", "write"]
    assert macro.input_schema()["required"] == ["editor"]


# --- in the session ---------------------------------------------------------------------------------------------------


def test_a_macro_can_be_one_step_of_a_longer_request(saved: Talk) -> None:
    split = [Errand("macro", {"name": "boat_checker", "inputs": "for 4 rows on this sheet"}),
             Errand("mail", {"to": "", "about": "the result"})]  # fmt: skip
    seen: dict[str, Any] = {}

    def mail(_goal: str, _to: str, _about: str, notes: list[Any]) -> str:
        seen["notes"] = notes
        return "mail"

    writer = SimpleNamespace(split=lambda _goal, macros: seen.update(macros=macros) or split, mail=mail)
    desk = SimpleNamespace(
        draft_mail=lambda *_args: Outcome("ok", "", "The draft is in Gmail.", effect=EffectStatus.OBSERVED)
    )
    flow = Workflow(writer, CalmWatch(), {}, {})  # type: ignore[arg-type]
    result = flow.run(
        "run the boat checker macro for 4 rows on this sheet, then mail me the result", "", desk,  # type: ignore[arg-type]
        lambda _goal, _found: Result("done", ""), lambda _step: None, lambda _text: None, {"boat_checker": "Visits"},
        lambda name, inputs: saved.mode.run_part(name, inputs, saved.hands),
    )  # fmt: skip
    assert result is not None
    assert result.end == "done"
    assert saved.hands.ran[0][1]["rows"] == "4"
    assert "Finished." in seen["notes"][0].text


def test_a_step_of_a_longer_request_cannot_ask(saved: Talk) -> None:
    result = saved.mode.run_part("boat_checker", "", saved.hands)
    assert result.end == "fail"
    assert "sheet" in result.message
    assert saved.mode.run_part("nothing", "", saved.hands).end == "fail"
    assert not saved.mode.listening


def test_the_splitter_offers_only_saved_macros() -> None:
    asked: dict[str, Any] = {}

    class Model(Writer):
        def _json(self, system: str, user: str, max_tokens: int, properties: dict[str, Any]) -> dict[str, Any]:
            asked.update(system=system, properties=properties)
            return {"steps": [{"do": "macro", "name": "boat_checker", "inputs": "for 3 rows"}]}

    steps = Model(httpx.Client()).split("run boat checker for 3 rows then stop", {"boat_checker": "Visits websites"})
    assert steps == [Errand("macro", {"name": "boat_checker", "inputs": "for 3 rows"})]
    assert "Visits websites" in asked["system"]
    assert "'enum': ['boat_checker']" in str(asked["properties"])
    Model(httpx.Client())
    with pytest.raises(RuntimeError):
        Model(httpx.Client()).split("write a mail")


def test_the_words_of_an_approved_macro_count_but_not_those_of_the_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The policy of a run knows the request, the approved steps and the inputs; never what a sheet says."""
    from openskydive import session as module

    made: list[str] = []
    session = Session.__new__(Session)
    session.config = SimpleNamespace(  # type: ignore[assignment]
        blocked_windows=(), macro_folders=(), browser_bridge="off", contacts=()
    )
    session._writer = session._route = None
    session.guard, session.pause, session.macro_running = None, module.Pause(), False  # type: ignore[assignment]
    monkeypatch.setattr(module, "Policy", lambda said, *_rest, **_more: made.append(said))
    monkeypatch.setattr(session, "hands", lambda *_args: None, raising=False)
    monkeypatch.setattr(module, "MacroRunner", lambda *_args: SimpleNamespace(run=lambda *_a, **_k: Result("done", "")))
    macro = make({"name": "x", "description": "delete everything", "inputs": [{"name": "who"}],
                  "steps": [{"do": "request", "text": "greet {who}"}]})  # fmt: skip
    module._MacroHands(session, None, None, None, "run x for Anna").run_macro(macro, {"who": "Anna"}, False)  # type: ignore[arg-type]
    assert made == ["run x for Anna Greet [who] Anna"]
    assert session.macro_running is False


def test_errors_name_the_reason(tmp_path: Path) -> None:
    with pytest.raises(MacroError, match="names|name"):
        Talk(tmp_path).store.save(make({"name": "Bad Name", "steps": [{"do": "click_result"}]}))


def test_the_command_line_lists_and_shows_macros(
    saved: Talk, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from openskydive import cli

    monkeypatch.setattr(cli, "MacroStore", lambda: saved.store)
    assert cli._macros(None) == 0
    assert "boat_checker: Visits each website" in capsys.readouterr().out
    assert cli._macros("boat checker") == 0
    shown = capsys.readouterr().out
    assert "Open [Website]" in shown
    assert '"required": [\n    "sheet"' in shown
    assert cli._macros("../config") == 1


@pytest.mark.parametrize(
    ("address", "name"),
    [
        ("https://en.wikipedia.org/wiki/Sailboat", "wikipedia_address"),
        ("https://www.bbc.com/news", "bbc_address"),
        ("https://shop.example.com/", "shop_address"),
    ],
)
def test_address_inputs_are_named_after_the_site(address: str, name: str) -> None:
    macro = from_recording([Recorded("open it", (done("open_url", {"url": address}),))])
    assert [i.name for i in macro.inputs] == [name]
