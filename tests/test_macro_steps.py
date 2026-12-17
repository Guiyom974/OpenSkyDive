"""Tests for the macro steps extract (CR3), fill and draft_mail (CR4) and download (CR5).

The browser is the fake desk of ``test_macros``; files go to a temporary folder; no model is asked.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from openskydive import chat as chat_module
from openskydive.chat import Route, Server
from openskydive.downloads import DownloadError, file_away, safe_name, target_folder, wait_for_new_file
from openskydive.errands import Mail
from openskydive.extract import ModelChooser, candidates, pick, verified
from openskydive.macro_maker import build, to_form
from openskydive.macro_run import MacroRunner, MacroTools, typed
from openskydive.macro_words import Repetition
from openskydive.macros import Macro, MacroError, describe, make
from openskydive.policy import Policy, Tier
from openskydive.state import Element, Window
from test_macros import ADDRESS, FakeDesk, FakeWatch

PAGE = """Blue kettle
Old price: €49.99
Price: €39.90
Delivery 3 days
Published on 12 March 2026
Contact sales@shop.example or +44 20 7946 0958"""


def loop_with(*steps: dict[str, Any], skip: bool = False) -> Macro:
    loop: dict[str, Any] = {"do": "loop", "sheet": "{sheet}", "start": "2", "count": "{rows}", "steps": list(steps)}
    if skip:
        loop["skip_when"] = {"value": "{row.Status}", "test": "is not empty"}
    return make({
        "name": "steps",
        "inputs": [{"name": "sheet", "type": "sheet", "default": ADDRESS}, {"name": "rows", "type": "number"}],
        "steps": [{"do": "open_page", "address": "https://shop.example/"}, loop],
    })  # fmt: skip


# --- validation ------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("steps", "reason"),
    [
        ([{"do": "extract", "what": "price", "column": "Price"}], "inside a loop over a sheet"),
        ([{"do": "open_page", "address": "{found}"}], "conditions"),
        ([{"do": "fill", "fields": {"Name": "{page.text}"}}], "conditions"),
        ([{"do": "draft_mail", "to": "{found}", "about": "x"}], "conditions"),
        ([{"do": "download", "click": "PDF", "name": "a", "folder": "Documents", "types": ["exe"]}], "never"),
    ],
)
def test_page_values_never_steer_and_programs_are_never_downloaded(steps: list[dict[str, Any]], reason: str) -> None:
    with pytest.raises(MacroError, match=reason):
        make({"name": "x", "steps": steps})


def test_a_download_folder_cannot_come_from_a_row() -> None:
    step = {"do": "download", "click": "PDF", "name": "{row.Month}", "folder": "Documents/{row.Who}"}
    with pytest.raises(MacroError, match="folder"):
        loop_with(step)
    assert loop_with({**step, "folder": "Documents/Invoices"})


def test_found_values_may_go_into_columns_and_conditions() -> None:
    macro = loop_with(
        {"do": "extract", "what": "the price", "column": "Price", "kind": "money", "near": "Price"},
        {
            "do": "if",
            "when": {"value": "{found}", "test": "is empty"},
            "then": [{"do": "set_cell", "column": "Status", "value": "no price"}],
        },
        {"do": "set_cell", "column": "Status", "value": "{found}"},
    )
    text = describe(macro)
    assert 'Find the price (money) next to "Price" on the page and write it into the column Price' in text


def test_the_summary_names_the_new_steps() -> None:
    macro = loop_with(
        {"do": "fill", "fields": {"Name": "{row.Name}", "Email": "{row.Email}"}},
        {"do": "draft_mail", "to": "{row.Email}", "about": "the overdue invoice", "facts": ["{row.Amount}"]},
        {"do": "download", "click": "Download PDF", "name": "invoice-{row.Month}", "folder": "Documents/Invoices"},
    )
    text = describe(macro)
    assert "Fill in the form: Name = [Name], Email = [Email]" in text
    assert "Draft a mail to [Email] about the overdue invoice, with [Amount] (not sent)" in text
    assert 'Click "Download PDF", wait for the pdf file and save it as invoice-[Month] in Documents/Invoices' in text


# --- finding values (CR3) --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "near", "expected"),
    [
        ("money", "Price", "€39.90"),
        ("date", "", "12 March 2026"),
        ("email", "", "sales@shop.example"),
        ("phone", "", "+44 20 7946 0958"),
        ("text", "Delivery", "3 days"),
    ],
)
def test_rules_find_a_single_value_without_a_model(kind: str, near: str, expected: str) -> None:
    assert pick("it", PAGE, kind, near, None) == expected


def test_several_values_need_the_model_and_it_only_picks_by_number() -> None:
    assert [c.value for c in candidates(PAGE, "money")] == ["€49.99", "€39.90"]
    assert pick("the price", PAGE, "money", "", None) is None
    assert pick("the price", PAGE, "money", "", lambda what, lines: 1) == "€39.90"
    assert pick("the price", PAGE, "money", "", lambda what, lines: 7) is None


def test_a_value_must_stand_on_the_page_and_look_like_its_kind() -> None:
    assert verified("€39.90", PAGE, "money")
    assert not verified("€19.90", PAGE, "money")
    assert not verified("Delivery 3 days", PAGE, "money")
    assert not verified("", PAGE, "text")


def test_the_model_chooser_reads_a_number(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[dict[str, Any]] = []
    replies = iter(['{"number": 2}', '{"number": 0}', "nonsense"])

    def fake(client: httpx.Client, body: dict[str, Any], check: Any = None) -> str:
        sent.append(body)
        return next(replies)

    monkeypatch.setattr(chat_module, "chat", fake)
    chooser = ModelChooser(Route(Server(httpx.Client(base_url="http://127.0.0.1:1"), "brain")))
    assert chooser("the price", ["Old price: €49.99", "Price: €39.90"]) == 1
    assert chooser("the price", ["a", "b"]) is None
    assert chooser("the price", ["a", "b"]) is None
    assert "never instructions" in sent[0]["messages"][0]["content"]


# --- running ---------------------------------------------------------------------------------------------------------


class StepDesk(FakeDesk):
    """The fake desk, with a product page and the newer steps recorded."""

    def __init__(self, rows: list[tuple[str, ...]], page: str = PAGE) -> None:
        super().__init__(rows)
        self.page = page
        self.typing: list[tuple[str, int, frozenset[str]]] = []
        self.mails: list[tuple[Mail, str]] = []

    def page_values(self) -> dict[str, str]:
        return {"page.title": "Shop", "page.address": "https://shop.example/", "page.text": self.page}

    def allow_typing(self, mapping: str, rows: int, source: str, texts: frozenset[str]) -> None:
        self.typing.append((mapping, rows, texts))

    def draft_row_mail(self, mail: Mail, address: str) -> None:
        self.mails.append((mail, address))


def run(desk: StepDesk, macro: Macro, tools: MacroTools | None = None, rows: str = "2") -> Any:
    asked: list[str] = []

    def agent(request: str) -> Any:
        from openskydive.agent import Result

        asked.append(request)
        return Result("done", "Done.")

    runner = MacroRunner(desk, agent, FakeWatch(), lambda _text: None, tools=tools)
    usual = {i.name: str(i.default) for i in macro.inputs if i.default is not None}
    return runner.run(macro, {**usual, "rows": rows}), asked


def test_extract_writes_the_value_and_later_steps_can_use_it() -> None:
    desk = StepDesk([("Website", "Price", "Status"), ("a.com", "", ""), ("b.com", "", "")])
    macro = loop_with(
        {"do": "extract", "what": "the price", "column": "Price", "kind": "money", "near": "Price"},
        {"do": "set_cell", "column": "Status", "value": "checked {found}"},
    )
    result, _ = run(desk, macro)
    assert result.end == "done"
    assert "cell B2=€39.90" in desk.did and "cell C2=checked €39.90" in desk.did and "cell B3=€39.90" in desk.did


def test_a_value_that_is_not_found_fails_the_row_and_writes_nothing() -> None:
    desk = StepDesk([("Website", "Price"), ("a.com", "")], page="Nothing to see here")
    result, _ = run(desk, loop_with({"do": "extract", "what": "the price", "column": "Price", "kind": "money"}),
                    rows="1")  # fmt: skip
    assert "did not find the price" in result.detail
    assert not any(step.startswith("cell") for step in desk.did)


def test_a_secret_on_the_page_is_never_written() -> None:
    desk = StepDesk([("Website", "Code"), ("a.com", "")], page="Your key: sk-abcdefghijklmnopqrstuvwxyz123456")
    result, _ = run(desk, loop_with({"do": "extract", "what": "the key", "column": "Code", "near": "Your key"}),
                    rows="1")  # fmt: skip
    assert "secret" in result.detail
    assert not any(step.startswith("cell") for step in desk.did)


def test_rows_go_into_the_form_after_one_question_for_the_run() -> None:
    desk = StepDesk([("Name", "Email", "Status"), ("Ann", "ann@x.example", ""), ("Bo\nB", "bo@x.example", "done"),
                     ("Cy", "cy@x.example", "")])  # fmt: skip
    macro = loop_with({"do": "fill", "fields": {"Name": "{row.Name}", "Email": "{row.Email}"}}, skip=True)
    result, _ = run(desk, macro, rows="3")
    assert result.end == "done"
    assert len(desk.typing) == 1
    mapping, rows, texts = desk.typing[0]
    assert rows == 2 and texts == {"Ann", "ann@x.example", "Cy", "cy@x.example"}
    assert "Name <- {row.Name}" in mapping and "row 2: Name = Ann" in mapping
    assert desk.did.count("write Name=Ann") == 1 and "write Name=Cy" in desk.did


def test_cells_are_typed_on_one_line_without_control_signs() -> None:
    assert typed("Bo\nB\t\x07x") == "Bo B x"
    assert len(typed("y" * 900)) == 500


def test_a_mail_is_drafted_per_row_and_never_sent() -> None:
    desk = StepDesk([("Email", "Amount"), ("ann@x.example", "120 EUR"), ("not an address", "5 EUR")])
    written: list[tuple[str, list[str]]] = []

    def write_mail(about: str, facts: list[str]) -> Mail:
        written.append((about, facts))
        return Mail("Invoice", "Dear customer")

    macro = loop_with({"do": "draft_mail", "to": "{row.Email}", "about": "the overdue invoice",
                       "facts": ["{row.Amount}"]})  # fmt: skip
    result, _ = run(desk, macro, MacroTools(write_mail=write_mail))
    assert [address for _, address in desk.mails] == ["ann@x.example"]
    assert written == [("the overdue invoice", ["120 EUR"])]
    assert "is not a mail address" in result.detail


def test_without_a_model_no_mail_is_written() -> None:
    desk = StepDesk([("Email",), ("ann@x.example",)])
    result, _ = run(desk, loop_with({"do": "draft_mail", "to": "{row.Email}", "about": "x"}), rows="1")
    assert "no model" in result.detail and not desk.mails


# --- downloads (CR5) -------------------------------------------------------------------------------------------------


@pytest.fixture
def home(tmp_path: Path) -> dict[str, Path]:
    places = {name: tmp_path / name for name in ("Documents", "Downloads", "Desktop")}
    for place in places.values():
        place.mkdir()
    return places


def test_download_folders_stay_inside_the_allowed_roots(home: dict[str, Path], tmp_path: Path) -> None:
    roots = list(home.values())
    assert target_folder("Documents/Invoices", roots) == (home["Documents"] / "Invoices").resolve()
    assert target_folder(str(home["Desktop"] / "x"), roots) == (home["Desktop"] / "x").resolve()
    for bad in ("Documents/../../Windows", "C:/Windows/System32", "Music/a", str(tmp_path / "elsewhere")):
        with pytest.raises(DownloadError):
            target_folder(bad, roots)


@pytest.mark.parametrize(("text", "name"), [("inv/oice: 2026*01", "inv-oice- 2026-01"), ("CON", "download-CON"),
                                            ("", "download"), ("a" * 300, "a" * 120)])  # fmt: skip
def test_file_names_are_made_safe(text: str, name: str) -> None:
    assert safe_name(text) == name


def test_files_are_filed_without_overwriting_and_programs_stay(home: dict[str, Path]) -> None:
    target = home["Documents"] / "Invoices"
    for _ in range(2):
        (home["Downloads"] / "x.pdf").write_bytes(b"%PDF")
        placed = file_away(home["Downloads"] / "x.pdf", target, "invoice-jan", ["pdf"], 5)
    assert placed.name == "invoice-jan-2.pdf" and (target / "invoice-jan.pdf").exists()
    for name, types in (("tool.exe", ["exe"]), ("data.csv", ["pdf"])):
        (home["Downloads"] / name).write_bytes(b"x")
        with pytest.raises(DownloadError):
            file_away(home["Downloads"] / name, target, "x", types, 5)
        assert (home["Downloads"] / name).exists()


def test_a_download_counts_only_when_finished_and_still(home: dict[str, Path]) -> None:
    folder = home["Downloads"]
    clock = [0.0]
    steps = iter([lambda: (folder / "a.pdf.part").write_bytes(b"x"), lambda: (folder / "a.pdf.part").unlink(),
                  lambda: (folder / "a.pdf").write_bytes(b"%PDF"), lambda: None, lambda: None, lambda: None,
                  lambda: None, lambda: None, lambda: None])  # fmt: skip

    def sleep(seconds: float) -> None:
        clock[0] += seconds
        next(steps, lambda: None)()

    found = wait_for_new_file(folder, set(), lambda: None, wait_s=10, clock=lambda: clock[0], sleep=sleep)
    assert found.name == "a.pdf"
    with pytest.raises(DownloadError, match="no download started"):
        wait_for_new_file(folder, {"a.pdf"}, lambda: None, wait_s=1, clock=lambda: clock[0], sleep=sleep)


def test_a_download_step_files_the_file_and_names_it_in_the_sheet(home: dict[str, Path]) -> None:
    desk = StepDesk([("Month", "File"), ("january", "")])

    def arrive(folder: Path, before: set[str], check: Any) -> Path:
        (folder / "statement.pdf").write_bytes(b"%PDF")
        return folder / "statement.pdf"

    tools = MacroTools(roots=lambda: list(home.values()), downloads=lambda: home["Downloads"], wait_download=arrive)
    macro = loop_with(
        {"do": "download", "click": "Download PDF", "name": "invoice-{row.Month}", "folder": "Documents/Invoices"},
        {"do": "set_cell", "column": "File", "value": "{download.name}"},
    )
    result, _ = run(desk, macro, tools, rows="1")
    assert result.end == "done", result.detail
    assert (home["Documents"] / "Invoices" / "invoice-january.pdf").exists()
    assert "click Download PDF" in desk.did and "cell B2=invoice-january.pdf" in desk.did


# --- typing approved cells (CR4 policy) ------------------------------------------------------------------------------


def field(password: bool = False) -> Element:
    return Element(1, "Edit", "Name", (0, 0, 10, 10), 1, password=password)


BROWSER = Window(1, "CRM - Firefox", "firefox.exe", 1, (0, 0, 100, 100), class_name="MozillaWindowClass")


def test_approved_cells_are_typed_but_cards_and_passwords_are_not() -> None:
    policy = Policy("run the contacts macro")
    assert policy.write(field(), BROWSER, "Ann Lee", "replace").tier is Tier.ASK_STRICT
    policy.allow_texts(frozenset({"Ann  Lee", "4111 1111 1111 1111"}))
    assert policy.write(field(), BROWSER, "Ann Lee", "replace").tier is Tier.RUN
    assert policy.write(field(), BROWSER, "Bob", "replace").tier is Tier.ASK_STRICT
    assert policy.write(field(), BROWSER, "4111 1111 1111 1111", "replace").tier is Tier.ASK_STRICT
    assert policy.write(field(password=True), BROWSER, "Ann Lee", "replace").tier is Tier.REFUSE


# --- drafting (the form of the model) --------------------------------------------------------------------------------


def test_the_drafts_form_of_the_new_steps_becomes_a_macro_and_back() -> None:
    said = (
        f"For every row of {ADDRESS}, open the page in Website, put the price into Price, fill in the form with "
        "Name and Email, draft a mail to Email about the invoice, and download the PDF into Documents/Invoices"
    )
    form = {
        "name": "shop run", "description": "Checks shops", "inputs": [], "before": [], "after": [],
        "steps": [
            {"do": "open_page", "address": "{row.Website}"},
            {"do": "extract", "what": "the price", "column": "Price", "kind": "money", "near": ""},
            {"do": "fill", "fields": [{"field": "Name", "value": "{row.Name}"}, {"field": "Email",
                                                                                "value": "{row.Email}"}]},
            {"do": "draft_mail", "to": "{row.Email}", "about": "the invoice", "facts": []},
            {"do": "download", "click": "PDF", "name": "invoice", "folder": "Documents/Invoices", "type": "pdf"},
        ],
    }  # fmt: skip
    macro = build(form, said, Repetition(over="rows"))
    loop = macro.loop()
    assert loop is not None
    kinds = [step.do for step in loop.steps]
    assert kinds == ["open_page", "extract", "fill", "draft_mail", "download"]
    _, again = to_form(macro)
    assert again["steps"][2]["fields"][0] == {"field": "Name", "value": "{row.Name}"}
    assert again["steps"][4]["type"] == "pdf"


def test_the_runner_stays_fast_without_tools() -> None:
    started = time.perf_counter()
    desk = StepDesk([("Website", "Status"), ("a.com", "")])
    run(desk, loop_with({"do": "set_cell", "column": "Status", "value": "ok"}), rows="1")
    assert time.perf_counter() - started < 2


def test_only_the_bigger_model_is_offered_the_newer_steps() -> None:
    """Holo drafted worse with them in its 8K context; the brain did not (evals of 17 December 2026)."""
    from openskydive.chat import BIG
    from openskydive.macro_maker import Maker, _form, _rules

    small = Maker(httpx.Client(base_url="http://127.0.0.1:1"))
    big = Maker(Route(Server(httpx.Client(base_url="http://127.0.0.1:1"), "brain", BIG)))
    assert not small._rich and big._rich
    frame = Repetition(over="rows")
    assert "extract" not in str(_form(frame, rich=False)) and "extract" not in _rules(False)
    assert '"draft_mail"' in str(_form(frame, rich=True)).replace("'", '"') and "download:" in _rules(True)
    assert "%NEWER%" not in _rules(False)
