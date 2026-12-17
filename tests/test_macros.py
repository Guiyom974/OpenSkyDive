"""Macros without a model or a browser: the data, what users say about them, changes in the review, and running them."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from openskydive import macro_edit, macro_words
from openskydive.agent import Result
from openskydive.guard import Interrupted, Stopped
from openskydive.macro_run import MacroRunner, Pause
from openskydive.macros import (
    MAX_TURNS,
    Condition,
    Macro,
    MacroError,
    MacroStore,
    Request,
    SetCell,
    describe,
    fill,
    macro_name,
    make,
    outline,
)
from openskydive.policy import holds_secret
from openskydive.sheets import Cell, SheetRef, Table, find_sheet, table_from_grid
from openskydive.webdesk import StepError

KEY = "a" * 44
ADDRESS = f"https://docs.google.com/spreadsheets/d/{KEY}/edit?gid=7#gid=7"


def checker(**changes: Any) -> Macro:
    """The macro of the reference use case."""
    data: dict[str, Any] = {
        "name": "sheet_link_checker",
        "description": "Visits the websites of a sheet",
        "inputs": [
            {"name": "sheet", "type": "sheet", "default": ADDRESS},
            {"name": "rows", "type": "number"},
            {"name": "first_row", "type": "number", "default": 2},
        ],
        "steps": [
            {
                "do": "loop",
                "sheet": "{sheet}",
                "start": "{first_row}",
                "count": "{rows}",
                "skip_when": {"value": "{row.Status}", "test": "is not empty"},
                "steps": [
                    {"do": "open_page", "address": "{row.Website}"},
                    {"do": "click_result"},
                    {"do": "set_cell", "column": "Status", "value": "checked"},
                ],
            }
        ],
    }
    return make({**data, **changes})


def weather() -> Macro:
    """A macro without a loop."""
    return make(
        {
            "name": "weather",
            "inputs": [{"name": "city"}],
            "steps": [{"do": "request", "text": "search the web for the weather in {city}"}],
        }
    )


# --- data -------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"name": "../evil"}, "pattern"),
        ({"steps": []}, "at least 1"),
        ({"steps": [{"do": "request", "text": "open {nowhere}"}]}, "nowhere"),
        ({"steps": [{"do": "open_page", "address": "{row.Website}"}]}, "inside a loop"),
        ({"steps": [{"do": "set_cell", "column": "A", "value": "x"}]}, "inside a loop"),
        ({"steps": [{"do": "loop", "count": "3", "steps": []}]}, "nothing to repeat"),
        ({"steps": [{"do": "run_code", "text": "import os"}]}, "do"),
        ({"steps": [{"do": "request", "text": "x"}] * 26}, "at most 25"),
        ({"inputs": [{"name": "index"}], "steps": [{"do": "request", "text": "x"}]}, "index"),
        ({"inputs": [{"name": "rows", "type": "number", "default": "ten"}]}, "must be a number"),
        ({"extra": 1}, "Extra"),
    ],
)
def test_invalid_macros_are_refused_with_a_reason(change: dict[str, Any], reason: str) -> None:
    with pytest.raises(MacroError, match=reason):
        checker(**change)


def test_loops_cannot_be_nested() -> None:
    inner = {"do": "loop", "count": "2", "steps": [{"do": "request", "text": "x"}]}
    with pytest.raises(MacroError):
        make({"name": "x", "steps": [{"do": "loop", "count": "2", "steps": [inner]}]})


def test_filled_in_text_is_not_searched_for_placeholders_again() -> None:
    assert fill("{row.Web Site} {index}", {"row.web site": "{index}", "index": "3"}) == "{index} 3"
    with pytest.raises(MacroError, match="nothing says"):
        fill("{other}", {})


@pytest.mark.parametrize(
    ("value", "test", "than", "expected"),
    [
        ("  Done ", "is", "done", True),
        ("", "is empty", "", True),
        ("x", "is empty", "", False),
        ("not done yet", "contains", "Done", True),
        ("open", "does not contain", "done", True),
        ("anything", "contains", "", False),
        ("a", "is not", "b", True),
    ],
)
def test_conditions(value: str, test: Any, than: str, expected: bool) -> None:
    assert Condition(value="{v}", test=test, than=than).holds(lambda t: fill(t, {"v": value})) is expected


def test_the_summary_names_inputs_steps_loop_and_condition() -> None:
    text = describe(checker())
    parts = ["[rows] number, asked each time", "1. For each row of [sheet]", "Skip it when [Status] is not empty"]
    parts += ["2. Open [Website]", "3. Click the first result link", '4. Write "checked"', "note it and go on"]
    for part in parts:
        assert part in text


def test_the_schema_lists_what_has_no_usual_value_as_required() -> None:
    schema = checker().input_schema()
    assert schema["required"] == ["rows"]
    assert schema["properties"]["first_row"] == {
        "type": "integer", "minimum": 1, "description": "first row", "default": 2,
    }  # fmt: skip


def test_store_keeps_shows_and_deletes(tmp_path: Path) -> None:
    store = MacroStore(tmp_path / "macros", holds_secret)
    assert store.load() == {}
    assert store.save(checker()) is False
    assert store.save(checker(description="new")) is True
    assert MacroStore(tmp_path / "macros").load()["sheet_link_checker"].description == "new"
    assert store.delete("sheet_link_checker")
    assert not store.delete("../../outside")


def test_store_leaves_out_damaged_and_renamed_files(tmp_path: Path) -> None:
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    (tmp_path / "other.json").write_text(checker().model_dump_json(), encoding="utf-8")
    (tmp_path / "code.json").write_text(json.dumps({"name": "code", "steps": [{"do": "exec"}]}), encoding="utf-8")
    assert MacroStore(tmp_path).load() == {}


def test_store_refuses_secrets(tmp_path: Path) -> None:
    macro = make({"name": "login", "steps": [{"do": "write", "field": "Password", "text": "my password is hunter2"}]})
    with pytest.raises(MacroError, match="secrets"):
        MacroStore(tmp_path, holds_secret).save(macro)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("bad", ["", "stop", "Yes", "one two three four five six seven", "..."])
def test_names_that_would_get_in_the_way(bad: str) -> None:
    with pytest.raises(MacroError):
        macro_name(bad)


def test_the_number_and_the_tab_of_a_sheet_are_read_from_its_address() -> None:
    assert find_sheet(f"check {ADDRESS} please") == SheetRef(KEY, "7")
    assert find_sheet("https://docs.google.com/document/d/" + KEY) is None
    grid = [(0, 1, "A", ""), (0, 2, "C", ""), (1, 0, "1", ""), (1, 1, "Website", ""), (2, 0, "5", ""), (2, 2, "x", "")]
    table = table_from_grid("t", grid)
    assert table is not None
    # Row 5 and column C keep their real names although others are hidden.
    assert table.cell(5, "C").text == "x"
    assert table.letter("website") == "A"
    assert table.letter("nothing") is None


# --- requests ---------------------------------------------------------------------------------------------------------

KNOWN = ["sheet_link_checker", "weather", "report"]


@pytest.mark.parametrize(
    ("said", "kind", "name", "what", "dry"),
    [
        ("Enter macro mode", "enter", "", "", False),
        ("macro mode", "enter", "", "", False),
        ("Create a new macro", "enter", "", "", False),
        ("Enter macro mode and record", "record", "", "", False),
        ("Create a macro called morning pages that opens my three dashboards", "create", "morning_pages",
         "opens my three dashboards", False),
        ("make a macro: open the sheet and stop", "create", "", "open the sheet and stop", False),
        ("record a macro called Weekly Report", "record", "weekly_report", "", False),
        ("What macros do I have?", "list", "", "", False),
        ("show me the weather macro", "show", "weather", "", False),
        ("what does the sheet link checker macro do", "show", "sheet_link_checker", "", False),
        ("delete the macro sheet_link_checker", "delete", "sheet_link_checker", "", False),
        ("edit the sheet link checker macro", "edit", "sheet_link_checker", "", False),
        ("Run the `sheet_link_checker` macro for the first 15 rows", "run", "sheet_link_checker",
         "for the first 15 rows", False),
        ("run sheet link checker", "run", "sheet_link_checker", "", False),
        ('run "sheet link checker" for 2 rows', "run", "sheet_link_checker", "for 2 rows", False),
        ("please run the sheetlink checker for 3 rows.", "run", "sheet_link_checker", "for 3 rows", False),
        ("sheet link checker for rows 5 to 9", "run", "sheet_link_checker", "for rows 5 to 9", False),
        ("dry run the sheet link checker macro for 5 rows", "run", "sheet_link_checker", "for 5 rows", True),
        ("run the weather macro for Paris as a dry run", "run", "weather", "for Paris", True),
        ("what would the sheet link checker do for 4 rows", "run", "sheet_link_checker", "for 4 rows", True),
        ("run the link checker macro for 2 rows", "run", "sheet_link_checker", "for 2 rows", False),
        ("weather", "run", "weather", "", False),
        ("run the invoice macro", "unknown", "invoice", "", False),
    ],
)  # fmt: skip
def test_requests_about_macros(said: str, kind: str, name: str, what: str, dry: bool) -> None:
    command = macro_words.understand(said, KNOWN)
    assert command == macro_words.Command(kind, name, what, dry)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "said",
    [
        "run report designer",
        "report the first error to me",
        "what is the weather in Paris",
        "open the calculator",
        "start the weather app",
        "weather in Paris",
        "open the macro tab in Excel",
        "run the weather macro for Paris and then write a mail to Anna",
        "start recording",
        "",
    ],
)
def test_other_requests_are_left_alone(said: str) -> None:
    command = macro_words.understand(said, KNOWN)
    assert command is None or command.kind == "unknown"


@pytest.mark.parametrize(
    ("said", "values"),
    [
        ("for the first 15 rows", {"rows": "15"}),
        ("for the first fifteen rows", {"rows": "15"}),
        ("for twenty-five rows", {"rows": "25"}),
        ("for rows 5 to 9", {"first_row": "5", "rows": "5"}),
        ("for 10 websites starting at row 30", {"rows": "10", "first_row": "30"}),
        ("from row 4 for 3 rows", {"rows": "3", "first_row": "4"}),
        ("only row 7", {"rows": "1", "first_row": "7"}),
        ("for all rows", {"rows": str(MAX_TURNS)}),
        (f"with {ADDRESS} for 3 rows", {"rows": "3", "sheet": ADDRESS}),
        ("on this sheet for 3 rows", {"rows": "3", "sheet": macro_words.THIS_SHEET}),
        ("for 3 rows in the Client Links sheet", {"rows": "3", "sheet": "Client Links"}),
        ('on the sheet called "Links 2026", first 4 rows', {"rows": "4", "sheet": "Links 2026"}),
        ("with rows = 8", {"rows": "8"}),
        ("", {}),
    ],
)
def test_arguments_of_the_reference_macro(said: str, values: dict[str, str]) -> None:
    found = macro_words.arguments(said, checker())
    assert (found.values, found.unclear) == (values, "")


def test_arguments_by_name_and_by_elimination() -> None:
    assert macro_words.arguments("for New York", weather()).values == {"city": "New York"}
    assert macro_words.arguments("with city = Rome", weather()).values == {"city": "Rome"}
    two = make(
        {
            "name": "note",
            "inputs": [{"name": "title"}, {"name": "first_line"}],
            "steps": [{"do": "request", "text": "write {title} and {first_line}"}],
        }
    )
    said = 'with title "Rows 5 to 9" and first line hello there'
    assert macro_words.arguments(said, two).values == {"title": "Rows 5 to 9", "first_line": "hello there"}


def test_words_that_fit_nowhere_are_reported_and_not_ignored() -> None:
    found = macro_words.arguments("for 3 rows but not the red ones", checker())
    assert "red ones" in found.unclear
    assert macro_words.arguments("https://example.com", checker()).unclear == "https://example.com"


@pytest.mark.parametrize(
    ("text", "name", "expected"),
    [
        ("fifteen please", "rows", "15"),
        ("all of them", "rows", str(MAX_TURNS)),
        ("none", "rows", None),
        ("this one", "sheet", macro_words.THIS_SHEET),
        (ADDRESS, "sheet", ADDRESS),
        ("Client Links", "sheet", "Client Links"),
    ],
)
def test_answers(text: str, name: str, expected: str | None) -> None:
    item = checker().input(name)
    assert item is not None
    assert macro_words.answer(text, item) == expected


# --- the review -------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("said", "expected"),
    [
        ("save it", {"kind": "save"}),
        ("Yes, save it as link check", {"kind": "save", "name": "link check"}),
        ("looks good", {"kind": "save"}),
        ("cancel", {"kind": "cancel"}),
        ("undo that", {"kind": "undo"}),
        ("test it", {"kind": "dry run"}),
        ("dry run for 3 rows", {"kind": "dry run", "text": "for 3 rows"}),
        ("call it site visitor", {"kind": "rename", "name": "site visitor"}),
        ("delete step 3", {"kind": "delete", "number": 3}),
        ("remove step three", {"kind": "delete", "number": 3}),
        ("move step 4 before step 2", {"kind": "move", "number": 4, "other": 2, "name": "before"}),
        ("swap steps 2 and 3", {"kind": "swap", "number": 2, "other": 3}),
        ("change step 3 to click the link About", {"kind": "change", "number": 3, "text": "click the link About"}),
        ("add a step after 2: wait 5 seconds", {"kind": "add", "number": 2, "name": "after", "text": "wait 5 seconds"}),
        ("add: wait 5 seconds", {"kind": "add", "name": "after", "text": "wait 5 seconds"}),
        ("don't skip any rows", {"kind": "no skip"}),
        ("stop when a row fails", {"kind": "on error", "text": "stop"}),
        ("keep going if something goes wrong", {"kind": "on error", "text": "continue"}),
        ("always ask me for the sheet", {"kind": "ask each time", "name": "sheet"}),
        ("use 20 rows by default", {"kind": "default", "name": "rows", "text": "20"}),
        ("set the first row to 3", {"kind": "default", "name": "first row", "text": "3"}),
        ('make "checked" an input called mark', {"kind": "input", "text": "checked", "name": "mark"}),
        ("the column Website is called Link", {"kind": "column", "text": "Website", "name": "Link"}),
        ("use the column Link instead of Website", {"kind": "column", "text": "Website", "name": "Link"}),
        ("repeat steps 2 to 4 for every row of the sheet", {"kind": "repeat", "number": 2, "other": 4, "text": "rows"}),
        ("repeat step 1 five times", {"kind": "repeat", "number": 1, "other": 1, "text": "times", "name": "5"}),
    ],
)  # fmt: skip
def test_edits(said: str, expected: dict[str, Any]) -> None:
    assert macro_words.understand_edit(said) == macro_words.Edit(**expected)


@pytest.mark.parametrize(
    ("said", "value", "test", "than"),
    [
        ("skip rows where the status is done", "{row.status}", "is", "done"),
        ("skip a row if the column Boosted is not empty", "{row.Boosted}", "is not empty", ""),
        ("skip it when the status is already marked", "{row.status}", "is not empty", ""),
        ('skip rows whose status contains "ok"', "{row.status}", "contains", "ok"),
        ("skip rows where the website is empty", "{row.website}", "is empty", ""),
        ("skip rows if the status isn't open", "{row.status}", "is not", "open"),
    ],
)
def test_skip_conditions(said: str, value: str, test: str, than: str) -> None:
    edit = macro_words.understand_edit(said)
    assert edit is not None
    assert edit.condition == Condition(value=value, test=test, than=than)  # type: ignore[arg-type]


def test_what_takes_the_model_is_not_guessed_at() -> None:
    assert macro_words.understand_edit("also write down the title of every page you visit in the notes column") is None


def test_edits_change_the_steps_and_never_the_old_macro() -> None:
    before = checker()
    moved = macro_edit.move_step(before, 4, "before", 2)
    assert [s.do for _, s in outline(moved)] == ["loop", "set_cell", "open_page", "click_result"]
    assert [s.do for _, s in outline(macro_edit.swap_steps(before, 2, 3))][1:3] == ["click_result", "open_page"]
    assert [s.do for _, s in outline(macro_edit.delete_step(before, 3))] == ["loop", "open_page", "set_cell"]
    changed = macro_edit.replace_step(before, 3, Request(text="scroll down"))
    assert outline(changed)[2][1] == Request(text="scroll down")
    assert before == checker()


@pytest.mark.parametrize(
    "change",
    [
        lambda m: macro_edit.delete_step(m, 9),
        lambda m: macro_edit.delete_step(m, 1),
        lambda m: macro_edit.move_step(m, 1, "after", 2),
        lambda m: macro_edit.move_step(m, 2, "before", 1),
        lambda m: macro_edit.swap_steps(m, 1, 2),
        lambda m: macro_edit.repeat_steps(m, 2, 3, over_rows=True),
        lambda m: macro_edit.set_default(m, "nothing", 3),
        lambda m: macro_edit.rename_column(m, "Nothing", "Link"),
        lambda m: macro_edit.make_input(m, "not in there", "x"),
    ],
)
def test_changes_that_make_no_sense_are_refused(change: Callable[[Macro], Macro]) -> None:
    with pytest.raises(MacroError):
        change(checker())


def test_a_step_about_the_row_is_added_inside_the_loop() -> None:
    added = macro_edit.insert_step(checker(), SetCell(column="Note", value="{index}"))
    assert len(added.steps) == 1
    assert len(macro_edit.insert_step(checker(), Request(text="save the report")).steps) == 2


def test_recorded_steps_can_be_repeated_for_every_row() -> None:
    plain = make({"name": "x", "steps": [{"do": "open_page", "address": "https://a.com"}, {"do": "click_result"}]})
    looped = macro_edit.repeat_steps(plain, 1, 2, over_rows=True)
    assert [i.name for i in looped.inputs] == ["sheet", "first_row", "rows"]
    assert looped.input_schema()["required"] == ["sheet", "rows"]
    times = macro_edit.repeat_steps(plain, 2, 2, over_rows=False, count=4)
    assert times.limit_inputs()[1] == times.input("times")


def test_columns_inputs_and_unused_inputs() -> None:
    renamed = macro_edit.rename_column(checker(), "status", "Boosted")
    assert macro_edit.columns(renamed) == {"boosted", "website"}
    assert macro_edit.columns(macro_edit.rename_column(checker(), "", "Link")) == {"status", "link"}
    marked = macro_edit.make_input(checker(), "checked", "mark")
    assert marked.input("mark").default == "checked"  # type: ignore[union-attr]
    assert macro_edit.delete_step(marked, 4).input("mark") is None


def test_steps_said_in_the_usual_way_need_no_model() -> None:
    assert macro_words.plain_step("wait five seconds").seconds == 5  # type: ignore[union-attr]
    assert macro_words.plain_step("write done into the Status column") == SetCell(column="Status", value="done")
    assert macro_words.plain_step("click the first result").do == "click_result"  # type: ignore[union-attr]
    assert macro_words.plain_step("compare the prices") is None


# --- running ----------------------------------------------------------------------------------------------------------


class FakeWatch:
    """A guard that can be told to stop."""

    def __init__(self) -> None:
        self.stop = False

    def check_running(self) -> None:
        if self.stop:
            raise Stopped("stopped")

    def wait_idle(self, quiet: float = 0, on_wait: Callable[[], None] | None = None) -> float:
        return 0.0


class FakeDesk:
    """A browser in which every page opens, except those called "bad"."""

    def __init__(self, rows: list[tuple[str, ...]]) -> None:
        self.rows = [list(row) for row in rows]
        self.did: list[str] = []
        self.allowed: list[frozenset[str]] = []
        self.links: dict[int, str] = {}
        self.fail: dict[str, Exception] = {}
        self.keeps = True

    def open_tabs(self) -> frozenset[tuple[int, ...]]:
        return frozenset()

    def close_new_tabs(self, before: frozenset[tuple[int, ...]]) -> None:
        self.did.append("close")

    def close_editors(self) -> None:
        self.did.append("close editors")

    def allow_addresses(self, addresses: frozenset[str], source: str) -> None:
        self.allowed.append(addresses)

    def open_address(self, url: str) -> str:
        self.did.append(f"open {url}")
        if problem := self.fail.pop(url, None):
            raise problem
        if "bad" in url:
            raise StepError("the page did not load")
        return "title"

    def click_result(self, name: str = "") -> str:
        self.did.append(f"click {name}".strip())
        return name

    def settle(self) -> None:
        self.did.append("settle")

    def page_values(self) -> dict[str, str]:
        last = next(step for step in reversed(self.did) if step.startswith("open "))
        return {"page.title": f"Title of {last[5:]}", "page.address": last[5:], "page.text": "We are sold out today"}

    def wait_for(self, text: str) -> None:
        self.did.append(f"wait for {text}")

    def write_field(self, name: str, text: str, mode: str) -> bool:
        self.did.append(f"write {name}={text}")
        return name != "unknown"

    def read_sheet(self, ref: SheetRef) -> Table:
        self.did.append("read sheet")
        return Table(
            "Links",
            {
                r: {"ABCDE"[c]: Cell(text, self.links.get(r, "") if c == 0 else "") for c, text in enumerate(row)}
                for r, row in enumerate(self.rows, 1)
            },
        )

    def sheet_called(self, title: str) -> SheetRef | None:
        return SheetRef(KEY) if title == "Links" else None

    def write_cell(
        self, ref: SheetRef, table: Table, row: int, letter: str, text: str, *, column: str, counted: bool
    ) -> None:
        self.did.append(f"cell {letter}{row}={text}")
        if self.keeps:
            self.rows[row - 1]["ABCDE".index(letter)] = text


HEAD = ("Website", "Status")


class Bench:
    """Runs macros on a fake desk."""

    def __init__(self, rows: list[tuple[str, ...]]) -> None:
        self.desk, self.watch, self.pause = FakeDesk(rows), FakeWatch(), Pause()
        self.said: list[str] = []
        self.asked: list[str] = []
        self.turns: list[str] = []
        self.answer = Result("done", "Done.")

    def agent(self, request: str) -> Result:
        self.asked.append(request)
        return self.answer

    def run(self, macro: Macro, dry: bool = False, **values: str) -> Result:
        usual = {i.name: str(i.default) for i in macro.inputs if i.default is not None}
        runner = MacroRunner(
            self.desk, self.agent, self.watch, self.said.append, self.pause,
            lambda turn, _seconds: self.turns.append(f"{turn.index}:{turn.row}:{turn.state}"),
        )  # fmt: skip
        return runner.run(macro, {**usual, **values}, dry=dry)


def test_the_reference_use_case() -> None:
    bench = Bench([HEAD, ("a.com", ""), ("b.com", "boosted"), ("bad.com", ""), ("c.com", ""), ("d.com", "")])
    result = bench.run(checker(), rows="4")
    assert bench.turns == ["1:2:done", "2:3:skipped", "3:4:failed", "4:5:done"]
    assert result.end == "done"
    assert "2 done, 1 skipped, 1 failed" in result.message
    assert "checked the 2 cells" in result.message
    assert result.detail == "Row 4: failed, the page did not load"
    assert [row[1] for row in bench.desk.rows[1:]] == ["checked", "boosted", "", "checked", ""]
    # One question for the whole run, and only about the rows that will be visited.
    assert bench.desk.allowed == [frozenset({"https://a.com", "https://bad.com", "https://c.com"})]
    assert "open https://d.com" not in bench.desk.did


def test_the_run_ends_with_the_sheet() -> None:
    bench = Bench([HEAD, ("a.com", "")])
    result = bench.run(checker(), rows="50")
    assert bench.turns == ["1:2:done"]
    assert "ends at row 2" in result.message


def test_a_dry_run_touches_nothing() -> None:
    bench = Bench([HEAD, ("a.com", ""), ("b.com", "x")])
    result = bench.run(checker(), dry=True, rows="2")
    assert bench.desk.did == ["read sheet"]
    assert bench.desk.allowed == []
    assert "Open https://a.com" in result.detail
    assert "skipped" not in result.detail or "Row 3" in result.detail
    assert "Nothing was clicked" in result.message


def test_stop_on_failure_and_three_in_a_row() -> None:
    rows = [HEAD, *[(f"bad{i}.com", "") for i in range(6)]]
    stopping = macro_edit.set_on_error(checker(), "stop")
    bench = Bench(rows)
    assert bench.run(stopping, rows="6").end == "fail"
    assert len(bench.turns) == 1
    bench = Bench(rows)
    result = bench.run(checker(), rows="6")
    assert len(bench.turns) == 3
    assert "3 failures in a row" in result.message


def test_a_fatal_problem_ends_the_run_at_once() -> None:
    bench = Bench([HEAD, ("a.com", ""), ("b.com", "")])
    bench.desk.fail["https://a.com"] = StepError("you did not agree", fatal=True)
    result = bench.run(checker(), rows="2")
    assert result.end == "fail"
    assert len(bench.turns) == 1


def test_a_missing_column_is_reported_before_anything_happens() -> None:
    bench = Bench([("Link", "Status"), ("a.com", "")])
    result = bench.run(checker(), rows="1")
    assert result.end == "fail"
    assert 'no single column "website"' in result.message.casefold()
    assert '"Link"' in result.message
    assert bench.desk.did == ["read sheet"]


@pytest.mark.parametrize(
    "address", ["http://192.168.1.1/reboot", "http://localhost:8080", "file:///c:/x", "", "not one"]
)
def test_addresses_from_a_sheet_cannot_reach_the_own_network(address: str) -> None:
    bench = Bench([HEAD, (address, ""), ("a.com", "")])
    bench.run(macro_edit.set_skip(checker(), None), rows="2")
    assert not any(address and address in step for step in bench.desk.did)
    assert "open https://a.com" in bench.desk.did


def test_a_cell_that_shows_a_title_uses_its_link() -> None:
    bench = Bench([HEAD, ("Our site", "")])
    bench.desk.links[2] = "https://a.com/x"
    assert bench.run(checker(), rows="1").end == "done"
    assert "open https://a.com/x" in bench.desk.did


def test_what_was_written_is_compared_with_the_sheet() -> None:
    bench = Bench([HEAD, ("a.com", "")])
    bench.desk.keeps = False
    result = bench.run(checker(), rows="1")
    assert "does not show what I wrote in B2" in result.message


def test_the_user_may_use_the_mouse_for_a_moment() -> None:
    bench = Bench([HEAD, ("a.com", "")])
    bench.desk.fail["https://a.com"] = Interrupted("the user")
    assert bench.run(checker(), rows="1").end == "done"
    assert bench.desk.did.count("open https://a.com") == 2


def test_cancel_says_how_far_it_got() -> None:
    bench = Bench([HEAD, ("a.com", ""), ("b.com", "")])
    original = bench.desk.click_result

    def click_and_stop(name: str = "") -> str:
        bench.watch.stop = len([s for s in bench.desk.did if s == "click"]) == 1
        return original(name)

    bench.desk.click_result = click_and_stop  # type: ignore[method-assign]
    result = bench.run(checker(), rows="2")
    assert result.end == "stopped"
    assert "1 done" in result.message


def test_pause_holds_between_steps_and_goes_on() -> None:
    bench = Bench([HEAD, ("a.com", ""), ("b.com", "")])
    bench.pause.hold()
    results: list[Result] = []
    worker = threading.Thread(target=lambda: results.append(bench.run(checker(), rows="2")), daemon=True)
    worker.start()
    deadline = time.monotonic() + 5
    while not any("Paused" in text for text in bench.said) and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not any(step.startswith("open") for step in bench.desk.did)
    bench.pause.release()
    worker.join(5)
    assert results[0].end == "done"


def test_a_paused_run_can_still_be_stopped() -> None:
    bench = Bench([HEAD, ("a.com", "")])
    bench.pause.hold()
    bench.watch.stop = True
    assert bench.run(checker(), rows="1").end == "stopped"


def test_branches_counters_and_plain_repetitions() -> None:
    macro = make(
        {
            "name": "count",
            "steps": [
                {
                    "do": "loop",
                    "count": "3",
                    "steps": [
                        {
                            "do": "if",
                            "when": {"value": "{index}", "test": "is", "than": "2"},
                            "then": [{"do": "request", "text": "say two"}],
                            "otherwise": [{"do": "request", "text": "press {index}"}],
                        }
                    ],
                }
            ],
        }
    )
    bench = Bench([])
    assert bench.run(macro).end == "done"
    assert bench.asked == ["press 1", "say two", "press 3"]


def sold_out() -> Macro:
    """A macro that notes what a page says and what it is called."""
    data = checker().model_dump()
    data["steps"][0]["steps"] = [
        {"do": "open_page", "address": "{row.Website}"},
        {
            "do": "if",
            "when": {"value": "{page.text}", "test": "contains", "than": "SOLD OUT"},
            "then": [{"do": "set_cell", "column": "Status", "value": "{page.title}"}],
            "otherwise": [{"do": "click_result"}],
        },
    ]
    return make(data)


def test_conditions_on_the_page_and_its_title_in_a_column() -> None:
    bench = Bench([HEAD, ("a.com", "")])
    assert bench.run(sold_out(), rows="1").end == "done"
    assert bench.desk.rows[1][1] == "Title of https://a.com"
    preview = Bench([HEAD, ("a.com", "")]).run(sold_out(), dry=True, rows="1")
    assert "If [page text] contains 'SOLD OUT'" in preview.detail
    assert "Otherwise: Click the first result link" in preview.detail


@pytest.mark.parametrize(
    "step",
    [
        {"do": "request", "text": "do {page.text}"},
        {"do": "open_page", "address": "{page.text}"},
        {"do": "write", "field": "Comment", "text": "{page.text}"},
        {"do": "loop", "count": "{page.text}", "steps": [{"do": "click_result"}]},
    ],
)
def test_a_page_can_give_no_orders(step: dict[str, Any]) -> None:
    with pytest.raises(MacroError):
        make({"name": "x", "steps": [step]})


def test_a_step_without_a_loop_that_fails_ends_the_macro() -> None:
    bench = Bench([])
    bench.answer = Result("fail", "There is no such button.")
    result = bench.run(weather(), city="Rome")
    assert result.end == "fail"
    assert "There is no such button" in result.message
    assert bench.asked == ["search the web for the weather in Rome"]


def test_unknown_fields_are_left_to_the_planner() -> None:
    bench = Bench([])
    macro = make({"name": "x", "steps": [{"do": "write", "field": "unknown", "text": "hi"}]})
    assert bench.run(macro).end == "done"
    assert bench.asked == ['write "hi" into the field unknown']


@pytest.mark.parametrize("rows", ["0", "-3", "many", "501"])
def test_impossible_limits_are_refused(rows: str) -> None:
    bench = Bench([HEAD, ("a.com", "")])
    assert bench.run(checker(), rows=rows).end == "fail"
    assert bench.turns == []
