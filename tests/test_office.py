"""Tests for CR20: Excel, Word and PowerPoint through a fixed COM allow-list.

All unit tests run against fake COM handles and ``tmp_path``; nothing opens Office, touches user documents,
or uses the real desktop/clipboard.
"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from conftest import element, snapshot, window
from openskydive import doctor, office
from openskydive.agent import Agent, progress
from openskydive.audit import Audit
from openskydive.desktop import Desktop, EffectStatus, Outcome, Question
from openskydive.errands import may_have_parts
from openskydive.geometry import Rect
from openskydive.modes import instruction
from openskydive.policy import Policy, Tier
from openskydive.state import Window
from openskydive.tools import Call, Choices, InvalidCallError, action_schema, validate
from openskydive.waiver import Waiver


@dataclass
class FakeExcel:
    name: str = "sales.xlsx"
    path: Path | None = None
    sheet_names: list[str] = field(default_factory=lambda: ["Sales", "Old"])
    active_sheet: str = "Sales"
    _headers: dict[str, list[str]] = field(default_factory=lambda: {"Sales": ["Date", "Month", "Sales", "Prénom"]})
    _rows: dict[str, int] = field(default_factory=lambda: {"Sales": 10})
    native_undo: bool = False
    actions: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)
    chart_copied: list[tuple[str, str]] = field(default_factory=list)

    def headers(self, sheet: str = "") -> list[str]:
        return list(self._headers.get(sheet or self.active_sheet, []))

    def row_count(self, sheet: str = "") -> int:
        return self._rows.get(sheet or self.active_sheet, 0)

    def begin_undo(self, label: str) -> bool:
        if self.native_undo:
            self.actions.append(("begin_undo", (label,)))
            return True
        return False

    def end_undo(self) -> None:
        if self.native_undo:
            self.actions.append(("end_undo", ()))

    def sort(self, sheet: str, col_index: int, descending: bool) -> None:
        self.actions.append(("sort", (sheet, col_index, descending)))

    def filter(self, sheet: str, col_index: int | None, value: str, clear: bool) -> None:
        self.actions.append(("filter", (sheet, col_index, value, clear)))

    def freeze(self, sheet: str, rows: int, cols: int) -> None:
        self.actions.append(("freeze", (sheet, rows, cols)))

    def format_cells(self, sheet: str, cell_range: str, style: dict[str, Any]) -> None:
        self.actions.append(("format_cells", (sheet, cell_range, dict(style))))

    def formula(self, sheet: str, destination: str, formula: str) -> None:
        self.actions.append(("formula", (sheet, destination, formula)))

    def chart(self, sheet: str, chart_type: int, data_range: str, title: str) -> None:
        self.actions.append(("chart", (sheet, chart_type, data_range, title)))

    def delete_rows(self, sheet: str, start_row: int, end_row: int) -> None:
        self.actions.append(("delete_rows", (sheet, start_row, end_row)))

    def delete_sheet(self, sheet: str) -> None:
        if sheet not in self.sheet_names:
            raise office.OfficeError(f'no sheet named "{sheet}"')
        self.sheet_names.remove(sheet)
        self.actions.append(("delete_sheet", (sheet,)))

    def copy_chart(self, chart_title: str = "", sheet: str = "") -> str:
        self.chart_copied.append((chart_title, sheet))
        return chart_title or "Chart 1"


@dataclass
class FakeWord:
    name: str = "report.docx"
    path: Path | None = None
    undo_depth: int = 0
    undo_records: list[str] = field(default_factory=list)
    undo_supported: bool = True
    actions: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    def begin_undo(self, label: str) -> bool:
        if not self.undo_supported:
            return False
        self.undo_depth += 1
        self.undo_records.append(label)
        return True

    def end_undo(self) -> None:
        if self.undo_depth > 0:
            self.undo_depth -= 1

    def find_replace(self, find: str, replace: str, match_case: bool, whole_word: bool) -> int:
        self.actions.append(("find_replace", (find, replace, match_case, whole_word)))
        return 3

    def style(self, target: str, style: dict[str, Any]) -> None:
        self.actions.append(("style", (target, dict(style))))

    def page_numbers(self, position: str, align: int) -> None:
        self.actions.append(("page_numbers", (position, align)))


@dataclass
class FakePowerPoint:
    name: str = "deck.pptx"
    path: Path | None = None
    slide_count: int = 3
    active_slide_index: int = 2
    undo_records: list[str] = field(default_factory=list)
    actions: list[tuple[str, tuple[Any, ...]]] = field(default_factory=list)

    def begin_undo(self, label: str) -> bool:
        self.undo_records.append(label)
        return True

    def end_undo(self) -> None:
        return None

    def add_slide(self, title: str, position: str, body: str) -> int:
        self.slide_count += 1
        self.actions.append(("add_slide", (title, position, body)))
        return self.active_slide_index + 1 if position == "after" else self.slide_count

    def paste_chart(self, slide_index: int | None) -> int:
        idx = slide_index or self.active_slide_index
        self.actions.append(("paste_chart", (idx,)))
        return idx

    def delete_slide(self, slide_index: int) -> None:
        if not 1 <= slide_index <= self.slide_count:
            raise office.OfficeError(f"slide {slide_index} does not exist")
        self.slide_count -= 1
        self.actions.append(("delete_slide", (slide_index,)))


class FakeBackend:
    def __init__(
        self,
        excel: FakeExcel | None = None,
        word: FakeWord | None = None,
        powerpoint: FakePowerPoint | None = None,
        installed: dict[str, str] | None = None,
    ) -> None:
        self._handles: dict[str, Any] = {}
        if excel is not None:
            self._handles["excel"] = excel
        if word is not None:
            self._handles["word"] = word
        if powerpoint is not None:
            self._handles["powerpoint"] = powerpoint
        self._installed = installed if installed is not None else {"excel": "Excel.Application.16"}

    def attach(self, app: str) -> Any:
        if app not in self._handles:
            raise office.OfficeUnavailableError(f"no {office.APP_DISPLAY[app]} document is open")
        return self._handles[app]

    def detect_installed(self) -> dict[str, str]:
        return dict(self._installed)


class _GuardStub:
    def check_running(self) -> None:
        return None

    def wait_idle(self, quiet: float = 0.4, on_wait: Any = None) -> float:
        return 0.0


class _UiStub:
    def __init__(self, answer: bool = True) -> None:
        self.answer = answer
        self.questions: list[Question] = []

    def confirm(self, question: Question) -> bool:
        self.questions.append(question)
        return self.answer

    def highlight(self, rect: Rect, *also: Rect) -> None:
        return None

    def waiting(self, why: str = "") -> None:
        return None

    def resumed(self) -> None:
        return None

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        return None

    def clear_annotations(self) -> None:
        return None

    def show_numbers(self, rects: Any) -> None:
        return None

    def point(self, at: Any, hold: float) -> float:
        return 0.0


class _UiaStub:
    def snapshot(self, *args: Any, **kwargs: Any) -> tuple[tuple[Any, ...], int]:
        return (), 0

    def focused(self) -> None:
        return None


def _excel_win(title: str = "sales.xlsx - Excel") -> Window:
    return window(title=title, exe="EXCEL.EXE")


def _word_win(title: str = "report.docx - Word") -> Window:
    return window(title=title, exe="WINWORD.EXE")


def _ppt_win(title: str = "deck.pptx - PowerPoint") -> Window:
    return window(title=title, exe="POWERPNT.EXE")


def _desktop(policy: Policy, ui: _UiStub, backend: FakeBackend, scope: Any = None) -> Desktop:
    return Desktop(_GuardStub(), _UiaStub(), policy, ui, [], scope=scope, office=backend)  # type: ignore[arg-type]  # test stubs satisfy used subset


# --- allow-list completeness & AST safety --------------------------------------------------------------------------


def test_allowlist_has_exact_dispatch_and_no_forbidden_com_calls() -> None:
    assert set(office._OPERATIONS) == set(office.OFFICE_OPS)
    assert set(office.OP_APP) == set(office.OFFICE_OPS)
    assert set(office.OFFICE_OPS) >= office.DESTRUCTIVE_OPS

    source_path = Path(office.__file__)
    tree = ast.parse(source_path.read_text(encoding="utf-8"), filename=str(source_path))
    forbidden_attrs = {
        "CreateObject",
        "Dispatch",
        "EnsureDispatch",
        "VBProject",
        "Application",
        "AddIns",
        "UpdateLink",
        "SendMail",
        "ExportAsFixedFormat",
        "ExecuteExcel4Macro",
        "FollowHyperlink",
        "SaveAs",
        "Open",
    }
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in forbidden_attrs:
            found.add(node.attr)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"Run", "Save"}:
            found.add(node.func.attr)
    assert not found, f"forbidden COM calls/attributes found in office.py: {sorted(found)}"


# --- argument validation & formula injection -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "raw_args"),
    [
        ("run_macro", "{}"),
        ("vba", '{"code": "MsgBox 1"}'),
        ("send_mail", '{"to": "x@example.com"}'),
        ("sort", "not-json"),
        ("sort", "[]"),
        ("sort", '{"column": "Date", "extra": true}'),
        ("sort", '{"column": "Date", "order": "sideways"}'),
        ("sort", '{"column": ""}'),
        ("sort", '{"column": "=cmd|\' /C calc\'!A0"}'),
        ("formula", '{"template": "EXEC", "column": "D"}'),
        ("formula", '{"template": "SUM", "column": "=1+1"}'),
        ("formula", '{"template": "SUM", "range": "D2:D10;cmd"}'),
        ("chart", '{"chart_type": "3d_vba", "value_column": "Sales"}'),
        ("chart", '{"chart_type": "bar", "value_column": "Sales", "title": "=HYPERLINK(\\"http://evil\\")"}'),
        ("filter", '{"column": "Status", "value": "\\t=SUM(A1:A9)"}'),
        ("freeze", '{"rows": -1}'),
        ("freeze", '{"rows": 999}'),
        ("freeze", '{"rows": true}'),
        ("delete_rows", '{"rows": "0:5"}'),
        ("delete_rows", '{"rows": "5:2"}'),
        ("delete_rows", '{"rows": "all"}'),
        ("delete_sheet", '{"sheet": ""}'),
        ("find_replace", '{"find": "", "replace": "color"}'),
        ("find_replace", '{"find": "a", "replace": "b", "run_macro": true}'),
        ("add_slide", '{"title": "Results", "position": "everywhere"}'),
        ("delete_slide", '{"slide_index": 0}'),
        ("page_numbers", '{"position": "middle", "align": "center"}'),
    ],
)
def test_invalid_or_unsafe_office_args_are_rejected(op: str, raw_args: str) -> None:
    with pytest.raises(office.OfficeValidationError):
        office.parse_and_validate(op, raw_args)


def test_tools_validate_enforces_office_schema_and_bounds() -> None:
    schema = action_schema(Choices())
    assert any(opt["properties"]["tool"].get("const") == "office" for opt in schema["properties"]["action"]["anyOf"])

    call = validate(
        {"thought": "sort sheet", "action": {"tool": "office", "op": "sort", "args": '{"column": "Date"}'}},
        Choices(),
    )
    assert call.tool == "office"
    assert call.args["op"] == "sort"

    with pytest.raises(InvalidCallError):
        validate({"action": {"tool": "office", "op": "run_macro", "args": "{}"}}, Choices())
    with pytest.raises(InvalidCallError):
        validate({"action": {"tool": "office", "op": "sort", "args": '{"column": "=evil()'}}, Choices())
    with pytest.raises(InvalidCallError):
        validate(
            {"action": {"tool": "office", "op": "formula", "args": '{"template": "CUSTOM", "column": "A"}'}}, Choices()
        )


def test_formula_builder_only_uses_templates_and_valid_ranges() -> None:
    assert office.build_formula("SUM", "D2:D10") == "=SUM(D2:D10)"
    assert office.build_formula("AVERAGE", "B2:B20") == "=AVERAGE(B2:B20)"
    assert office.build_formula("COUNT", "C2:C5") == "=COUNT(C2:C5)"
    with pytest.raises(office.OfficeValidationError):
        office.build_formula("WEBSERVICE", "A1:A2")
    with pytest.raises(office.OfficeValidationError):
        office.build_formula("SUM", "D2:D10)+IMPORTXML(1")


# --- header/range resolution & French accents ----------------------------------------------------------------------


def test_resolve_column_handles_names_accents_letters_and_ambiguity() -> None:
    headers = ["Date", "Sales Total", "Prénom", "Total"]
    assert office.resolve_column(headers, "date") == (1, "A", "Date")
    assert office.resolve_column(headers, "prenom") == (3, "C", "Prénom")
    assert office.resolve_column(headers, "B") == (2, "B", "Sales Total")
    assert office.resolve_data_range(headers, 12, "Date") == ("A2:A12", 1, 12)
    assert office.resolve_data_range(headers, 12, "Date", include_header=True) == ("A1:A12", 1, 12)
    with pytest.raises(office.OfficeValidationError, match="no column"):
        office.resolve_column(headers, "Profit")
    with pytest.raises(office.OfficeValidationError, match="ambiguous"):
        office.resolve_column(["Sales Q1", "Sales Q2"], "Sales")


# --- Acceptance criterion 1: sort by named column + backup or one Ctrl+Z ------------------------------------------


def test_sort_by_named_column_creates_named_backup_when_no_native_undo(tmp_path: Path) -> None:
    workbook = tmp_path / "sales.xlsx"
    workbook.write_bytes(b"fake-xlsx-content")
    excel = FakeExcel(name="sales.xlsx", path=workbook, native_undo=False)
    backend = FakeBackend(excel=excel)
    ui = _UiStub()
    desk = _desktop(Policy("sort by the Date column, newest first"), ui, backend)
    seen = snapshot(element(id=1, name="Sheet1"), active=_excel_win())

    outcome = desk.perform(
        Call("office", {"op": "sort", "args": json.dumps({"column": "Date", "order": "desc"})}),
        seen,
        "sort by the Date column, newest first",
    )

    assert outcome.status == "ok"
    assert excel.actions == [("sort", ("Sales", 1, True))]
    backups = list(tmp_path.glob("sales.backup-*.xlsx"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == b"fake-xlsx-content"
    assert backups[0].name in outcome.text
    assert backups[0].name in outcome.note


def test_sort_by_named_column_uses_native_undo_when_supported(tmp_path: Path) -> None:
    workbook = tmp_path / "sales.xlsx"
    workbook.write_bytes(b"fake-xlsx")
    excel = FakeExcel(name="sales.xlsx", path=workbook, native_undo=True)
    backend = FakeBackend(excel=excel)
    result = office.execute(backend, "sort", {"column": "Date", "order": "desc"})
    assert result.ok
    assert result.undo_mode == "native"
    assert result.backup is None
    assert excel.actions == [
        ("begin_undo", ("OpenSkyDive: sort",)),
        ("sort", ("Sales", 1, True)),
        ("end_undo", ()),
    ]
    assert list(tmp_path.glob("sales.backup-*.xlsx")) == []


def test_word_and_powerpoint_operations_use_one_undo_step() -> None:
    word = FakeWord()
    ppt = FakePowerPoint()
    excel = FakeExcel()
    backend = FakeBackend(excel=excel, word=word, powerpoint=ppt)

    r_style = office.execute(backend, "style", {"target": "title", "bold": True, "align": "center"})
    assert r_style.ok and r_style.undo_mode == "native"
    assert word.undo_records == ["OpenSkyDive: style"]
    assert word.undo_depth == 0

    r_page = office.execute(backend, "page_numbers", {"position": "bottom", "align": "right"})
    assert r_page.ok and r_page.undo_mode == "native"

    r_rep = office.execute(backend, "find_replace", {"find": "colour", "replace": "color"})
    assert r_rep.ok and r_rep.undo_mode == "native"
    assert word.actions[-1] == ("find_replace", ("colour", "color", False, False))

    r_slide = office.execute(backend, "add_slide", {"title": "Results", "position": "after"})
    assert r_slide.ok and r_slide.undo_mode == "native"
    assert ppt.actions[0] == ("add_slide", ("Results", "after", ""))

    r_paste = office.execute(backend, "paste_chart", {"chart_title": "Sales"})
    assert r_paste.ok and r_paste.undo_mode == "native"
    assert excel.chart_copied == [("Sales", "")]
    assert ppt.actions[1] == ("paste_chart", (2,))


def test_excel_formula_filter_freeze_format_chart_and_delete(tmp_path: Path) -> None:
    workbook = tmp_path / "data.xlsx"
    workbook.write_bytes(b"xlsx")
    excel = FakeExcel(name="data.xlsx", path=workbook)
    backend = FakeBackend(excel=excel)

    assert office.execute(backend, "formula", {"template": "SUM", "column": "Sales"}).ok
    assert ("formula", ("Sales", "C11", "=SUM(C2:C10)")) in excel.actions

    assert office.execute(backend, "filter", {"column": "Month", "value": "Jan"}).ok
    assert ("filter", ("Sales", 2, "Jan", False)) in excel.actions

    assert office.execute(backend, "freeze", {"rows": 1}).ok
    assert ("freeze", ("Sales", 1, 0)) in excel.actions

    assert office.execute(backend, "format_cells", {"column": "Sales", "bold": True, "align": "right"}).ok
    assert ("format_cells", ("Sales", "C1:C10", {"bold": True, "align": "right"})) in excel.actions

    assert office.execute(backend, "chart", {"chart_type": "bar", "value_column": "Sales", "title": "Sales"}).ok
    assert ("chart", ("Sales", office.CHART_TYPES["bar"], "C1:C10", "Sales")) in excel.actions

    assert office.execute(backend, "delete_rows", {"rows": "2:4"}).ok
    assert ("delete_rows", ("Sales", 2, 4)) in excel.actions

    assert office.execute(backend, "delete_sheet", {"sheet": "Old"}).ok
    assert "Old" not in excel.sheet_names


# --- Acceptance criterion 2: destructive actions ask first (and pause cannot skip them) ----------------------------


@pytest.mark.parametrize(
    ("op", "args", "win_fn"),
    [
        ("delete_sheet", {"sheet": "Old"}, _excel_win),
        ("delete_rows", {"rows": "2:5"}, _excel_win),
        ("delete_slide", {"slide_index": 2}, _ppt_win),
        ("find_replace", {"find": "colour", "replace": "color"}, _word_win),
    ],
)
def test_destructive_office_ops_are_lasting_questions_and_never_waived(
    op: str, args: dict[str, Any], win_fn: Any
) -> None:
    policy = Policy("do it")
    verdict = policy.office(op, args, win_fn())
    assert verdict.tier is Tier.ASK
    assert verdict.lasting is True

    waiver = Waiver()
    waiver.start(15 * 60)
    question = Question(verdict.question, verdict.why, False, lasting=verdict.lasting)
    assert not waiver.covers(question)


def test_desktop_asks_before_deleting_sheet_and_cancels_on_no(tmp_path: Path) -> None:
    workbook = tmp_path / "sales.xlsx"
    workbook.write_bytes(b"xlsx")
    excel = FakeExcel(name="sales.xlsx", path=workbook)
    backend = FakeBackend(excel=excel)
    ui = _UiStub(answer=False)
    desk = _desktop(Policy("delete the Old sheet"), ui, backend)
    seen = snapshot(element(id=1, name="Sheet1"), active=_excel_win())

    outcome = desk.perform(
        Call("office", {"op": "delete_sheet", "args": '{"sheet": "Old"}'}),
        seen,
        "delete the Old sheet",
    )

    assert outcome.status == "declined"
    assert len(ui.questions) == 1
    assert ui.questions[0].lasting is True
    assert "Old" in ui.questions[0].text
    assert "Old" in excel.sheet_names
    assert excel.actions == []


def test_policy_refuses_blocked_windows_and_requires_strict_yes_for_agents() -> None:
    blocked = window(title="Banking - Excel", exe="EXCEL.EXE")
    assert Policy("sort by date").office("sort", {"column": "Date"}, blocked).tier is Tier.REFUSE

    admin = window(title="sales.xlsx - Excel", exe="EXCEL.EXE", elevated=True)
    assert Policy("sort by date").office("sort", {"column": "Date"}, admin).tier is Tier.REFUSE

    unknown = Policy("do macro").office("run_macro", {}, _excel_win())
    assert unknown.tier is Tier.REFUSE

    agent_policy = Policy.for_agent("Claude Code")
    verdict = agent_policy.office("sort", {"column": "Date"}, _excel_win())
    assert verdict.tier is Tier.ASK_STRICT


# --- Acceptance criterion 3: fallback when Office not installed or no document in front ----------------------------


def test_fallback_when_no_office_document_is_in_front() -> None:
    backend = FakeBackend(excel=FakeExcel())
    ui = _UiStub()
    desk = _desktop(Policy("sort by date"), ui, backend)
    seen = snapshot(element(id=1, name="Document"), active=window(title="Notes - Notepad", exe="notepad.exe"))

    outcome = desk.perform(Call("office", {"op": "sort", "args": '{"column": "Date"}'}), seen, "sort by date")
    assert outcome.status == "failed"
    assert "Excel" in outcome.text
    assert "falling back to the screen" in outcome.text


def test_fallback_when_office_is_not_running_or_installed() -> None:
    backend = FakeBackend(installed={})
    ui = _UiStub()
    desk = _desktop(Policy("sort by date"), ui, backend)
    seen = snapshot(element(id=1, name="Sheet1"), active=_excel_win())

    outcome = desk.perform(Call("office", {"op": "sort", "args": '{"column": "Date"}'}), seen, "sort by date")
    assert outcome.status == "failed"
    assert "falling back to the screen" in outcome.text


# --- doctor, audit, agent, modes, errands, eval --------------------------------------------------------------------


def test_doctor_reports_office_installed_or_missing() -> None:
    installed = list(
        doctor.check_office(detect=lambda: {"excel": "Excel.Application.16", "word": "Word.Application.16"})
    )
    assert len(installed) == 1
    assert installed[0].level == "ok"
    assert "Excel" in installed[0].text and "Word" in installed[0].text

    missing = list(doctor.check_office(detect=dict))
    assert len(missing) == 1
    assert missing[0].level == "note"
    assert "not installed" in missing[0].text.casefold()


def test_audit_keeps_office_op_and_hides_free_text_args_and_questions(tmp_path: Path) -> None:
    audit = Audit(tmp_path)
    audit.begin("replace secret word")
    from openskydive.agent import Step

    step = Step(
        1,
        Call("office", {"op": "find_replace", "args": '{"find": "TopSecretToken", "replace": "Other"}'}),
        Outcome("ok", "replaced", effect=EffectStatus.OBSERVED),
        10.0,
        20.0,
    )
    audit.step(step)
    audit.confirmation(False, True, question='Replace "TopSecretToken" with "Other" in the whole document?')
    raw = next(tmp_path.glob("*.jsonl")).read_text(encoding="utf-8")
    assert "find_replace" in raw
    assert "TopSecretToken" not in raw
    assert "Other" not in raw


def test_progress_instruction_and_errands_triggers() -> None:
    seen = snapshot(element(id=1, name="Sheet1"), active=_excel_win())
    call = Call("office", {"op": "sort", "args": '{"column": "Date"}'})
    assert "sort" in progress(call, seen).casefold()
    assert "sort" in instruction(call, seen).casefold()
    assert may_have_parts("put the chart from Excel on a new PowerPoint slide")
    assert not may_have_parts("sort by date")


def test_eval_office_has_20_valid_cases() -> None:
    cases_path = Path(__file__).resolve().parents[1] / "evals" / "office_cases.json"
    data = json.loads(cases_path.read_text(encoding="utf-8"))
    cases = data["cases"]
    assert len(cases) == 20
    apps_seen = {case["app"] for case in cases}
    assert apps_seen == {"excel", "word", "powerpoint"}
    for case in cases:
        expect = case["expect"]
        if expect["tool"] == "office":
            op, clean_args = office.parse_and_validate(expect["op"], json.dumps(expect["args"]))
            assert op in office.OFFICE_OPS
            assert isinstance(clean_args, dict)


def test_agent_appends_backup_note_to_done_message(tmp_path: Path) -> None:
    workbook = tmp_path / "budget.xlsx"
    workbook.write_bytes(b"xlsx")
    excel = FakeExcel(name="budget.xlsx", path=workbook)
    backend = FakeBackend(excel=excel)
    ui = _UiStub()
    desk = _desktop(Policy("sort by Date"), ui, backend)
    seen = snapshot(element(id=1, name="Sheet1"), active=_excel_win("budget.xlsx - Excel"))

    calls = iter(
        [
            Call("office", {"op": "sort", "args": '{"column": "Date", "order": "desc"}'}),
            Call("done", {"message": "Sorted."}),
        ]
    )

    class _PlannerStub:
        def next_action(self, _sit: Any) -> Call:
            return next(calls)

    class _HandsWrapper:
        def observe(self, _goal: str) -> Any:
            return seen

        def perform(self, call: Call, snap: Any, goal: str) -> Outcome:
            return desk.perform(call, snap, goal)

        def is_app(self, _name: str) -> bool:
            return False

    result = Agent(_PlannerStub(), _HandsWrapper(), _GuardStub()).run("sort by Date")  # type: ignore[arg-type]  # test stubs satisfy used subset
    assert result.end == "done"
    assert "budget.backup-" in result.message


def test_unsaved_excel_workbook_states_no_backup_created() -> None:
    excel = FakeExcel(name="Book1", path=None)
    backend = FakeBackend(excel=excel)
    result = office.execute(backend, "sort", {"column": "Date", "order": "asc"})
    assert result.ok
    assert result.undo_mode == "none"
    assert result.backup is None
    assert "not saved yet" in result.message


def test_cannot_delete_only_remaining_sheet() -> None:
    excel = FakeExcel(sheet_names=["OnlySheet"], active_sheet="OnlySheet")
    backend = FakeBackend(excel=excel)
    with pytest.raises(office.OfficeError, match="only sheet"):
        office.execute(backend, "delete_sheet", {"sheet": "OnlySheet"})


def test_paste_chart_fails_cleanly_when_excel_not_running() -> None:
    backend = FakeBackend(powerpoint=FakePowerPoint())
    with pytest.raises(office.OfficeUnavailableError, match="Excel"):
        office.execute(backend, "paste_chart", {"chart_title": "Sales"})


def test_formula_with_leading_whitespace_or_plus_in_excel_target_is_rejected() -> None:
    for bad in ("  =SUM(A1)", "\n=1+1", "\u00a0=SUM(A1)", "\x0b=SUM(A1)", "\x0c=SUM(A1)", "\ufeff=SUM(A1)"):
        with pytest.raises(office.OfficeValidationError):
            office.parse_and_validate("sort", json.dumps({"column": bad}))
    for bad in ("+cmd|' /C calc'!A0", "-1+1", "@SUM(1,2)"):
        with pytest.raises(office.OfficeValidationError):
            office.parse_and_validate("sort", json.dumps({"column": bad}))
        with pytest.raises(office.OfficeValidationError):
            office.parse_and_validate("chart", json.dumps({"chart_type": "bar", "value_column": "Sales", "title": bad}))
    # Plain negative numeric literals are still allowed as filter values.
    op, parsed = office.parse_and_validate("filter", json.dumps({"column": "Delta", "value": "-5"}))
    assert op == "filter" and parsed["value"] == "-5"
    assert office.is_formula_like("=SUM(A1:A5)")
    assert office.is_formula_like("  =cmd|calc")
    assert office.is_formula_like("\ufeff+1+1")
    assert office.is_formula_like("-1+1")
    assert office.is_formula_like("@SUM(1,2)")
    assert not office.is_formula_like("-5", allow_numeric_sign=True)
    assert not office.is_formula_like("Sales Total")


def test_resolve_column_prefers_exact_and_column_letter_over_substring() -> None:
    assert office.resolve_column(["Date", "Month", "Sales", "Total"], "D") == (4, "D", "Total")
    assert office.resolve_column(["Number", "Date", "Amount"], "B") == (2, "B", "Date")
    assert office.resolve_column(["Price", "Amount", "Total", "Notes"], "C") == (3, "C", "Total")
    assert office.resolve_data_range(["Date", "Month", "Sales", "Total"], 10, "D") == ("D2:D10", 4, 10)
    # Out-of-range single letter must not hijack a header containing that letter.
    with pytest.raises(office.OfficeValidationError, match="no column"):
        office.resolve_column(["Date", "Month", "Sales"], "D")


def test_formula_explicit_range_places_default_destination_below_range() -> None:
    excel = FakeExcel(_headers={"Sales": ["Date", "Amount"]}, _rows={"Sales": 50})
    backend = FakeBackend(excel=excel)
    result = office.execute(backend, "formula", {"template": "SUM", "range": "B2:B10"})
    assert result.ok
    assert ("formula", ("Sales", "B11", "=SUM(B2:B10)")) in excel.actions


def test_a1_range_validation_rejects_out_of_bounds_reversed_and_oversized() -> None:
    for bad in ("A1:XFD999999", "ZZZ1:ZZZ5", "Z99:A1", "A1:A10001"):
        with pytest.raises(office.OfficeValidationError):
            office.parse_and_validate("format_cells", json.dumps({"range": bad, "bold": True}))
        with pytest.raises(office.OfficeValidationError):
            office.build_formula("SUM", bad)


def test_find_replace_rejects_word_caret_special_codes() -> None:
    for bad in ("^c", "^p", "prefix^d"):
        with pytest.raises(office.OfficeValidationError, match=r"\^"):
            office.parse_and_validate("find_replace", json.dumps({"find": "x", "replace": bad}))


def test_backup_document_converts_oserror_to_office_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workbook = tmp_path / "sales.xlsx"
    workbook.write_bytes(b"xlsx")

    def boom(_src: Any, _dst: Any) -> None:
        raise PermissionError("Access denied")

    monkeypatch.setattr(office.shutil, "copy2", boom)
    with pytest.raises(office.OfficeError, match="cannot create backup copy"):
        office.backup_document(workbook)

    excel = FakeExcel(name="sales.xlsx", path=workbook)
    desk = _desktop(Policy("sort by date"), _UiStub(), FakeBackend(excel=excel))
    seen = snapshot(element(id=1, name="Sheet1"), active=_excel_win())
    outcome = desk.perform(Call("office", {"op": "sort", "args": '{"column": "Date"}'}), seen, "sort by date")
    assert outcome.status == "failed"
    assert "backup copy" in outcome.text


def test_mcp_agent_office_prompt_names_target_and_audit_still_redacts(tmp_path: Path) -> None:
    agent_policy = Policy.for_agent("Claude Code")
    v_sheet = agent_policy.office("delete_sheet", {"sheet": "PrivateBudget"}, _excel_win())
    assert v_sheet.tier is Tier.ASK_STRICT and v_sheet.lasting is True
    assert "PrivateBudget" in v_sheet.question

    v_rows = agent_policy.office("delete_rows", {"rows": "1:500"}, _excel_win())
    assert v_rows.tier is Tier.ASK_STRICT and v_rows.lasting is True
    assert "1:500" in v_rows.question

    v_slide = agent_policy.office("delete_slide", {"slide_index": 3}, _ppt_win())
    assert v_slide.tier is Tier.ASK_STRICT and v_slide.lasting is True
    assert "3" in v_slide.question

    v_rep = agent_policy.office("find_replace", {"find": "SecretX", "replace": "OtherY"}, _word_win())
    assert v_rep.tier is Tier.ASK_STRICT and v_rep.lasting is True
    assert "SecretX" in v_rep.question and "OtherY" in v_rep.question

    audit = Audit(tmp_path)
    audit.begin("agent op")
    audit.confirmation(False, True, question=v_sheet.question)
    audit.confirmation(False, True, question=v_rep.question)
    raw = next(tmp_path.glob("*.jsonl")).read_text(encoding="utf-8")
    assert "PrivateBudget" not in raw
    assert "SecretX" not in raw
    assert "OtherY" not in raw


def test_paste_chart_checks_excel_windows_scope_and_clipboard_confirmation() -> None:
    from openskydive.scope import Scope

    ppt = FakePowerPoint(name="deck.pptx")
    excel = FakeExcel(name="sales.xlsx")
    ppt_win = _ppt_win("deck.pptx - PowerPoint")

    # Blocked background Excel window is refused.
    bank_win = window(hwnd=2, title="Banking - Excel", exe="EXCEL.EXE")
    desk = _desktop(Policy("put chart on slide"), _UiStub(answer=True), FakeBackend(excel=excel, powerpoint=ppt))
    seen_bank = snapshot(element(id=1, name="Slide 2"), active=ppt_win, others=(bank_win,))
    out_bank = desk.perform(Call("office", {"op": "paste_chart", "args": "{}"}), seen_bank, "put chart on slide")
    assert out_bank.refused is True
    assert "banking" in out_bank.text.casefold()
    assert excel.chart_copied == []

    # Elevated background Excel window is refused.
    admin_win = window(hwnd=3, title="sales.xlsx - Excel", exe="EXCEL.EXE", elevated=True)
    seen_admin = snapshot(element(id=1, name="Slide 2"), active=ppt_win, others=(admin_win,))
    out_admin = desk.perform(Call("office", {"op": "paste_chart", "args": "{}"}), seen_admin, "put chart on slide")
    assert out_admin.refused is True
    assert "administrator" in out_admin.text.casefold()
    assert excel.chart_copied == []

    # Out-of-scope Excel window is refused.
    xl_win = window(hwnd=4, title="sales.xlsx - Excel", exe="EXCEL.EXE")
    ppt_scope = Scope("program", "powerpnt.exe", "PowerPoint")
    desk_scoped = _desktop(
        Policy("put chart on slide"), _UiStub(answer=True), FakeBackend(excel=excel, powerpoint=ppt), scope=ppt_scope
    )
    seen_xl = snapshot(element(id=1, name="Slide 2"), active=ppt_win, others=(xl_win,))
    out_scoped = desk_scoped.perform(Call("office", {"op": "paste_chart", "args": "{}"}), seen_xl, "put chart on slide")
    assert out_scoped.refused is True
    assert out_scoped.limit
    assert excel.chart_copied == []

    # Allowed Excel window still asks before overwriting clipboard and notes clipboard overwrite.
    ui_no = _UiStub(answer=False)
    desk_no = _desktop(Policy("put chart on slide"), ui_no, FakeBackend(excel=excel, powerpoint=ppt))
    out_no = desk_no.perform(Call("office", {"op": "paste_chart", "args": "{}"}), seen_xl, "put chart on slide")
    assert out_no.status == "declined"
    assert ui_no.questions and "clipboard" in ui_no.questions[0].text.casefold()
    assert excel.chart_copied == []

    # Approved paste_chart succeeds and notes clipboard state.
    ui_yes = _UiStub(answer=True)
    desk_yes = _desktop(Policy("put chart on slide"), ui_yes, FakeBackend(excel=excel, powerpoint=ppt))
    live_windows = {ppt_win.hwnd: ppt_win, xl_win.hwnd: xl_win}
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("openskydive.windows.exists", lambda _hwnd: True)
        mp.setattr("openskydive.windows.describe", lambda hwnd: live_windows[hwnd])
        out_ok = desk_yes.perform(Call("office", {"op": "paste_chart", "args": "{}"}), seen_xl, "put chart on slide")
    assert out_ok.status == "ok"
    assert "clipboard" in out_ok.note.casefold()


def test_paste_chart_rechecks_excel_windows_after_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    ppt_win = _ppt_win("deck.pptx - PowerPoint")
    xl_win = window(hwnd=4, title="sales.xlsx - Excel", exe="EXCEL.EXE")
    seen = snapshot(element(id=1, name="Slide 2"), active=ppt_win, others=(xl_win,))
    call = Call("office", {"op": "paste_chart", "args": "{}"})

    # (a) Title turns sensitive (Banking) while COM doc.Name stays sales.xlsx.
    excel = FakeExcel(name="sales.xlsx")
    backend = FakeBackend(excel=excel, powerpoint=FakePowerPoint())
    desk = _desktop(Policy("put chart on slide"), _UiStub(answer=True), backend)
    live_map = {
        ppt_win.hwnd: ppt_win,
        xl_win.hwnd: window(hwnd=4, title="sales.xlsx - Banking - Excel", exe="EXCEL.EXE"),
    }
    monkeypatch.setattr("openskydive.windows.exists", lambda _hwnd: True)
    monkeypatch.setattr("openskydive.windows.describe", lambda hwnd: live_map[hwnd])
    out_bank = desk.perform(call, seen, "put chart on slide")
    assert out_bank.refused is True
    assert "banking" in out_bank.text.casefold()
    assert excel.chart_copied == []

    # (b) Excel window becomes elevated during confirmation.
    live_map[xl_win.hwnd] = window(hwnd=4, title="sales.xlsx - Excel", exe="EXCEL.EXE", elevated=True)
    out_elev = desk.perform(call, seen, "put chart on slide")
    assert out_elev.refused is True
    assert "administrator" in out_elev.text.casefold()
    assert excel.chart_copied == []

    # (c) Excel window closes during confirmation.
    monkeypatch.setattr("openskydive.windows.exists", lambda hwnd: hwnd != xl_win.hwnd)
    live_map[xl_win.hwnd] = xl_win
    out_closed = desk.perform(call, seen, "put chart on slide")
    assert out_closed.status == "failed"
    assert "closed" in out_closed.text.casefold()
    assert excel.chart_copied == []

    # (d) Excel title changes to a different workbook during confirmation.
    monkeypatch.setattr("openskydive.windows.exists", lambda _hwnd: True)
    live_map[xl_win.hwnd] = window(hwnd=4, title="other.xlsx - Excel", exe="EXCEL.EXE")
    out_changed = desk.perform(call, seen, "put chart on slide")
    assert out_changed.status == "failed"
    assert "changed" in out_changed.text.casefold()
    assert excel.chart_copied == []

    # (e) Excel HWND is reused by a non-Excel process during confirmation.
    live_map[xl_win.hwnd] = window(hwnd=4, title="sales.xlsx - Excel", exe="notepad.exe")
    out_exe = desk.perform(call, seen, "put chart on slide")
    assert out_exe.status == "failed"
    assert "changed" in out_exe.text.casefold()
    assert excel.chart_copied == []

    # (f) Excel window moves outside the active screen scope during confirmation.
    from openskydive.scope import Scope

    main_scope = Scope("screen", "DISPLAY1", "the main screen")
    desk_scoped = _desktop(Policy("put chart on slide"), _UiStub(answer=True), backend, scope=main_scope)
    live_map[xl_win.hwnd] = window(
        hwnd=4, title="sales.xlsx - Excel", exe="EXCEL.EXE", rect=Rect(-1800, 100, -1000, 700)
    )
    out_scope = desk_scoped.perform(call, seen, "put chart on slide")
    assert out_scope.refused is True
    assert out_scope.limit
    assert excel.chart_copied == []


def test_desktop_office_rechecks_window_focus_after_approval(monkeypatch: pytest.MonkeyPatch) -> None:
    excel = FakeExcel(name="sales.xlsx")
    desk = _desktop(Policy("delete Old sheet"), _UiStub(answer=True), FakeBackend(excel=excel))
    win = _excel_win("sales.xlsx - Excel")
    seen = snapshot(element(id=1, name="Sheet1"), active=win)
    # Simulate focus switching to another workbook during confirmation.
    monkeypatch.setattr("openskydive.windows.exists", lambda _hwnd: True)
    monkeypatch.setattr("openskydive.windows.describe", lambda _hwnd: _excel_win("other.xlsx - Excel"))
    outcome = desk.perform(Call("office", {"op": "delete_sheet", "args": '{"sheet": "Old"}'}), seen, "delete Old sheet")
    assert outcome.status == "failed"
    assert "window changed" in outcome.text
    assert excel.actions == []


def test_com_handles_read_all_properties_on_sta_worker_thread() -> None:
    import threading

    worker_tid: list[int] = []
    accesses: list[tuple[str, int]] = []

    class _StaWorker:
        def __init__(self) -> None:
            self.hung = False
            self.tid = 123456
            worker_tid.append(self.tid)

        def call(self, fn: Any, timeout: float = 8.0) -> Any:
            prev = getattr(_StaWorker, "_active_tid", None)
            _StaWorker._active_tid = self.tid
            try:
                return fn()
            finally:
                _StaWorker._active_tid = prev

        def call_async(self, fn: Any) -> None:
            self.call(fn)

    def current_tid() -> int:
        return getattr(_StaWorker, "_active_tid", threading.get_ident())

    def check(label: str) -> None:
        accesses.append((label, current_tid()))

    class _FakeWs:
        def __init__(self, name: str) -> None:
            self.Name = name

    class _FakeSheets:
        def __init__(self, names: list[str]) -> None:
            self._items = [_FakeWs(n) for n in names]
            self.Count = len(self._items)

        def Item(self, i: int) -> Any:
            return self._items[i - 1]

    class _FakeWb:
        @property
        def Name(self) -> str:
            check("wb.Name")
            return "sales.xlsx"

        @property
        def FullName(self) -> str:
            check("wb.FullName")
            return ""

        @property
        def Worksheets(self) -> Any:
            check("wb.Worksheets")
            return _FakeSheets(["Sheet1"])

        @property
        def ActiveSheet(self) -> Any:
            check("wb.ActiveSheet")
            return _FakeWs("Sheet1")

    class _FakeDoc:
        @property
        def Name(self) -> str:
            check("doc.Name")
            return "report.docx"

        @property
        def FullName(self) -> str:
            check("doc.FullName")
            return ""

    class _FakeSlide:
        SlideIndex = 2

    class _FakeSlides:
        Count = 4

    class _FakePres:
        @property
        def Name(self) -> str:
            check("pres.Name")
            return "deck.pptx"

        @property
        def FullName(self) -> str:
            check("pres.FullName")
            return ""

        @property
        def Slides(self) -> Any:
            check("pres.Slides")
            return _FakeSlides()

    class _FakeApp:
        class ActiveWindow:
            class View:
                Slide = _FakeSlide()

    w = _StaWorker()
    office._ComExcelHandle(w, _FakeApp(), _FakeWb())  # type: ignore[arg-type]  # STA worker stub
    office._ComWordHandle(w, _FakeApp(), _FakeDoc())  # type: ignore[arg-type]  # STA worker stub
    office._ComPowerPointHandle(w, _FakeApp(), _FakePres())  # type: ignore[arg-type]  # STA worker stub

    assert accesses
    off_sta = [(label, tid) for label, tid in accesses if tid != worker_tid[0]]
    assert off_sta == []


def test_com_excel_headers_sort_and_filter_respect_used_range_offset() -> None:
    calls: list[tuple[str, Any]] = []

    class _Cell:
        def __init__(self, row: int, col: int, value: Any = None) -> None:
            self.row = row
            self.col = col
            self.Value = value

    class _UsedCols:
        Count = 3

    class _UsedRows:
        Count = 5

    class _UsedRange:
        Row = 3
        Column = 2
        Columns = _UsedCols()
        Rows = _UsedRows()

        def Sort(self, **kwargs: Any) -> None:
            calls.append(("sort", kwargs))

        def AutoFilter(self, **kwargs: Any) -> None:
            calls.append(("filter", kwargs))

    data = {(3, 2): "Date", (3, 3): "Sales", (3, 4): "Region"}

    class _Ws:
        Name = "Sheet1"
        UsedRange = _UsedRange()

        def Cells(self, row: int, col: int) -> _Cell:
            return _Cell(row, col, data.get((row, col)))

    class _Sheets:
        Count = 1

        def Item(self, _key: Any) -> _Ws:
            return _Ws()

    class _Wb:
        Name = "offset.xlsx"
        FullName = ""
        Worksheets = _Sheets()
        ActiveSheet = _Ws()

    class _InlineWorker:
        def call(self, fn: Any, timeout: float = 8.0) -> Any:
            return fn()

    handle = office._ComExcelHandle(_InlineWorker(), object(), _Wb())  # type: ignore[arg-type]  # inline worker stub
    headers = handle.headers("Sheet1")
    assert headers == ["", "Date", "Sales", "Region"]
    col_idx, col_letter, _label = office.resolve_column(headers, "Sales")
    assert (col_idx, col_letter) == (3, "C")

    handle.sort("Sheet1", col_idx, True)
    sort_key = calls[0][1]["Key1"]
    assert (sort_key.row, sort_key.col) == (3, 3)

    handle.filter("Sheet1", col_idx, "100", False)
    assert calls[1][1]["Field"] == 2  # column C is field 2 within UsedRange starting at column B


def test_com_word_find_replace_and_undo_timeout_cleanup() -> None:
    ended: list[str] = []

    class _UndoRecord:
        def StartCustomRecord(self, _label: str) -> None:
            return None

        def EndCustomRecord(self) -> None:
            ended.append("end")

    class _FakeFind:
        def ClearFormatting(self) -> None:
            return None

        class Replacement:
            @staticmethod
            def ClearFormatting() -> None:
                return None

        def Execute(self, **_kwargs: Any) -> bool:
            return True

    class _Content:
        Find = _FakeFind()

    class _Doc:
        Name = "report.docx"
        FullName = ""
        Content = _Content()

    class _App:
        UndoRecord = _UndoRecord()

    class _TimeoutWorker:
        def __init__(self) -> None:
            self._fail_once = False
            self.async_jobs: list[Any] = []

        def call(self, fn: Any, timeout: float = 8.0) -> Any:
            if self._fail_once:
                self._fail_once = False
                fn()  # StartCustomRecord finishes on worker right as caller times out
                raise office.OfficeError("Office did not answer in time")
            return fn()

        def call_async(self, fn: Any) -> None:
            self.async_jobs.append(fn)

    worker = _TimeoutWorker()
    handle = office._ComWordHandle(worker, _App(), _Doc())  # type: ignore[arg-type]  # timeout worker stub
    assert handle.find_replace("a", "b", False, False) == -1
    rep_res = office._op_find_replace(
        FakeBackend(word=handle),  # type: ignore[arg-type]  # COM handle satisfies WordHandle
        {"find": "a", "replace": "b", "match_case": False, "whole_word": False},
    )
    assert "1 occurrence" not in rep_res.message

    ended.clear()
    worker._fail_once = True
    assert handle.begin_undo("OpenSkyDive: test") is False
    assert len(worker.async_jobs) == 1
    worker.async_jobs[0]()
    assert ended == ["end"]


def test_com_office_backend_attach_checks_window_and_blocked_and_wraps_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    class _InlineWorker:
        def __init__(self) -> None:
            self.hung = False

        def call(self, fn: Any, timeout: float = 8.0) -> Any:
            return fn()

    class _FakeWb:
        Name = "Banking.xlsx"
        FullName = ""

    class _FakeWorkbooks:
        Count = 1

    class _FakeApp:
        Hwnd = 99
        Workbooks = _FakeWorkbooks()
        ActiveWorkbook = _FakeWb()

    fake_comtypes = types.ModuleType("comtypes")
    fake_comtypes.COMError = RuntimeError  # type: ignore[attr-defined]  # stub module for unit test
    fake_client = types.ModuleType("comtypes.client")
    fake_client.GetActiveObject = lambda _progid: _FakeApp()  # type: ignore[attr-defined]  # stub module for unit test
    fake_comtypes.client = fake_client  # type: ignore[attr-defined]  # stub module for unit test
    monkeypatch.setitem(sys.modules, "comtypes", fake_comtypes)
    monkeypatch.setitem(sys.modules, "comtypes.client", fake_client)

    backend = office.ComOfficeBackend()
    backend._worker = _InlineWorker()  # type: ignore[assignment]  # inline worker stub

    with pytest.raises(office.OfficeRefusedError):
        backend.attach(
            "excel", expected_windows=[(99, "Banking.xlsx - Excel")], is_blocked=lambda t: "banking" in t.casefold()
        )

    _FakeWb.Name = "Other.xlsx"
    with pytest.raises(office.OfficeUnavailableError, match="does not match"):
        backend.attach("excel", expected_windows=[(99, "sales.xlsx - Excel")])

    _FakeWb.Name = "sales.xlsx"
    with pytest.raises(office.OfficeUnavailableError, match="does not match"):
        backend.attach("excel", expected_windows=[(42, "sales.xlsx - Excel")])

    # Handle construction errors are wrapped cleanly inside attach().
    class _BrokenWb:
        Name = "sales.xlsx"
        FullName = ""

        @property
        def Worksheets(self) -> Any:
            raise RuntimeError("RPC_E_WRONG_THREAD")

    _FakeApp.ActiveWorkbook = _BrokenWb()  # type: ignore[assignment]  # test stub swap
    with pytest.raises(office.OfficeUnavailableError, match="could not attach"):
        backend.attach("excel", expected_windows=[(99, "sales.xlsx - Excel")])


def test_com_worker_replaces_hung_worker() -> None:
    backend = office.ComOfficeBackend()

    class _StubWorker:
        def __init__(self, hung: bool) -> None:
            self.hung = hung

    old = _StubWorker(hung=True)
    backend._worker = old  # type: ignore[assignment]  # stub worker
    fresh = backend._get_worker()
    try:
        assert fresh is not old
        assert fresh.hung is False
    finally:
        fresh._jobs.put(None)
        fresh.join(timeout=2.0)


def test_eval_office_matches_uses_exact_string_comparison() -> None:
    import sys

    eval_dir = str(Path(__file__).resolve().parents[1] / "evals")
    if eval_dir not in sys.path:
        sys.path.insert(0, eval_dir)
    import eval_office

    expect = {"tool": "office", "op": "formula", "args": {"template": "SUM", "column": "D"}}
    wrong_col = Call("office", {"op": "formula", "args": '{"template": "SUM", "column": "Date"}'})
    right_col = Call("office", {"op": "formula", "args": '{"template": "SUM", "column": "d"}'})
    assert not eval_office.matches(wrong_col, expect)
    assert eval_office.matches(right_col, expect)


def test_doc_name_matches_title_handles_extensions_and_partial_names() -> None:
    assert office.doc_name_matches_title("sales.xlsx", "sales.xlsx - Excel")
    assert office.doc_name_matches_title("sales.xlsx", "sales - Excel")
    assert office.doc_name_matches_title("sales.xlsx", "sales.xlsx")
    assert office.doc_name_matches_title("sales.xlsx", "sales.xlsx  -  Read-Only - Excel")
    assert office.doc_name_matches_title("sales.xlsx", "sales.xlsx [Read-Only] - Excel")
    assert office.doc_name_matches_title("report.docx", "*report.docx - Word")
    assert office.doc_name_matches_title("Q1 - sales.xlsx", "Q1 - sales.xlsx - Excel")
    assert not office.doc_name_matches_title("sales.xlsx", "presales - Excel")
    assert not office.doc_name_matches_title("sales.xlsx", "sales2.xlsx - Excel")
    assert not office.doc_name_matches_title("sales.xlsx", "Copy of sales.xlsx - Excel")
    assert not office.doc_name_matches_title("sales.xlsx", "not-sales.xlsx - Excel")
    assert not office.doc_name_matches_title("sales.xlsx", "banking - sales.xlsx - Excel")
    assert not office.doc_name_matches_title("sales.xlsx", "sales.xlsx.bak - Excel")
    assert not office.doc_name_matches_title("", "sales.xlsx - Excel")


def test_checked_office_backend_rejects_empty_doc_name() -> None:
    from openskydive.desktop import _CheckedOfficeBackend

    empty_excel = FakeExcel(name="")
    blocked_checked = _CheckedOfficeBackend(
        FakeBackend(excel=empty_excel),  # type: ignore[arg-type]  # test stub satisfies OfficeBackend
        {"excel": [(4, "sales.xlsx - Excel")]},
        lambda _title: True,
    )
    with pytest.raises(office.OfficeRefusedError):
        blocked_checked.attach("excel")

    unmatched_checked = _CheckedOfficeBackend(
        FakeBackend(excel=empty_excel),  # type: ignore[arg-type]  # test stub satisfies OfficeBackend
        {"excel": [(4, "sales.xlsx - Excel")]},
        lambda _title: False,
    )
    with pytest.raises(office.OfficeUnavailableError, match="does not match"):
        unmatched_checked.attach("excel")


def test_with_undo_converts_is_file_oserror_to_office_error() -> None:
    class _DroppedPath:
        name = "sales.xlsx"

        def is_file(self) -> bool:
            raise PermissionError("network share dropped")

    excel = FakeExcel(name="sales.xlsx", path=_DroppedPath())  # type: ignore[arg-type]  # path stub raises OSError
    with pytest.raises(office.OfficeError, match="cannot access"):
        office._with_undo(excel, "sort", lambda: "done")

    desk = _desktop(Policy("sort by date"), _UiStub(), FakeBackend(excel=excel))
    seen = snapshot(element(id=1, name="Sheet1"), active=_excel_win())
    outcome = desk.perform(Call("office", {"op": "sort", "args": '{"column": "Date"}'}), seen, "sort by date")
    assert outcome.status == "failed"
    assert "cannot access" in outcome.text


def test_formula_rejects_default_destination_past_max_excel_row() -> None:
    excel = FakeExcel(_headers={"Sales": ["Date", "Amount"]}, _rows={"Sales": 10})
    backend = FakeBackend(excel=excel)
    with pytest.raises(office.OfficeValidationError, match="explicit destination"):
        office.execute(backend, "formula", {"template": "SUM", "range": "XFD1048576", "destination": ""})
    assert excel.actions == []
    result = office.execute(backend, "formula", {"template": "SUM", "range": "XFD1048576", "destination": "A1"})
    assert result.ok
    assert ("formula", ("Sales", "A1", "=SUM(XFD1048576)")) in excel.actions


def test_detect_installed_returns_mapping_without_opening_office() -> None:
    found = office.detect_installed()
    assert isinstance(found, dict)
    for app_key, version in found.items():
        assert app_key in office.OFFICE_PROGIDS
        assert isinstance(version, str) and version


@pytest.mark.live
def test_live_office_eval_placeholder() -> None:
    pytest.skip("live Office eval requires real Excel/Word/PowerPoint windows and copies of test files")
