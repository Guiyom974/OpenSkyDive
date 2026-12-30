"""Code steps: model-written scripts run on the desktop, gated by AST and policy (CR62)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from conftest import element, snapshot, window
from openskydive import code_rules, code_steps, tools
from openskydive.desktop import EffectStatus, Outcome
from openskydive.geometry import Point, Rect
from openskydive.mcp_server import AGENT_ACTIONS
from openskydive.policy import Policy
from openskydive.tools import Call, Choices, InvalidCallError
from test_cr59_typed_undo import FieldUia, prepared
from test_safety_parity import Asker, FixedGrounder, fake_desktop

NOTEPAD = window("Untitled - Notepad", "notepad.exe")


def run_script(source: str, desk: Any, **kw: Any) -> code_steps.CodeResult:
    assert code_rules.check(source) == []
    return code_steps.run(code_rules.program(source), desk, "fill the form", **kw)


class FakeDesk:
    """A tiny desktop behind ``computer``: buttons and fields in a list, actions recorded."""

    def __init__(self, elements: list, act: Any = None) -> None:
        self.elements = list(elements)
        self._act = act
        self.calls: list[Call] = []

    def look(self, goal: str):
        return snapshot(*self.elements, active=NOTEPAD)

    def act(self, call: Call) -> Outcome:
        self.calls.append(call)
        if self._act is not None:
            return self._act(call, self)
        if call.tool == "write":
            self.elements = [
                replace(e, value=call.args["text"]) if e.id == call.args["element"] else e for e in self.elements
            ]
        return Outcome("ok", "done", effect=EffectStatus.VERIFIED)


def default_elements() -> list:
    return [
        element("Edit", "Name", id=1, hwnd=100, value="", runtime_id=(1,)),
        element(
            "Button",
            "Save",
            id=2,
            hwnd=100,
            value="",
            rect=Rect(300, 200, 360, 230),
            runtime_id=(2,),
        ),
    ]


# --- code_rules: the gate over the text -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "source, fragment",
    [
        ("import os\ncomputer.note('x')", "import"),
        ("from time import sleep", "import"),
        ('exec("x = 1")', "exec"),
        ('eval("1")', "eval"),
        ('getattr(computer, "click")', "getattr"),
        ('setattr(computer, "x", 1)', "setattr"),
        ('open("C:/secret.txt")', "file"),
        ("print(computer.controls())", "print"),
        ("type(computer)", "type"),
        ("__import__('os')", "__import__"),
        ("x = ().__class__", "__class__"),
        ("x = computer._desk", "private"),
        ('x = os.system("dir")', "reaches"),
        ("x = __builtins__", "__builtins__"),
        ("class A:\n    pass", "`class`"),
        ("match 1:\n    case _: pass", "`match`"),
        ("@decorator\ndef f():\n    pass", "decorator"),
        ("try:\n    x = 1\nexcept BaseException:\n    pass", "except"),
        ("try:\n    x = 1\nexcept:\n    pass", "bare except"),
        ("x = (y := 3)", "`:=`"),
        ("x = (1).__subclasses__()", "__subclasses__"),
        ('"{}".format(computer)', "format"),
    ],
)
def test_refused_code_is_named_with_its_line_and_fix(source: str, fragment: str) -> None:
    findings = code_rules.check(source)
    assert findings, source
    said = " ".join(f.said() for f in findings)
    assert fragment in said and "line" in said


@pytest.mark.parametrize(
    "source",
    [
        "computer.click('Save')",
        "rows = []\nfor i in range(3):\n    rows.append(str(i))\ncomputer.note(', '.join(rows))",
        "def twice(x):\n    return x * 2\ncomputer.note(str(twice(4)))",
        "try:\n    x = int('bad')\nexcept ValueError:\n    computer.note('not a number')",
        "xs = [x for x in range(10) if x % 2 == 0]\ncomputer.note(str(len(xs)))",
        "while True:\n    pass",
    ],
)
def test_plain_code_passes_the_gate(source: str) -> None:
    assert code_rules.check(source) == []


def test_oversized_code_is_refused() -> None:
    assert code_rules.check("x = 1\n" * 2000)


# --- code_steps: running in a namespace with bounds ------------------------------------------------------------------


def test_a_script_clicks_and_writes_through_the_desk_and_notes() -> None:
    desk = FakeDesk(default_elements())
    result = run_script(
        'if computer.write("Name", "Ada"):\n'
        '    computer.click("Save")\n'
        'computer.note("name is " + computer.read("Name"))',
        desk,
    )
    assert result.outcome.status == "ok", result.outcome.text
    assert [c.tool for c in desk.calls] == ["write", "click"]
    assert desk.elements[0].value == "Ada"
    assert result.notes == ("name is Ada",)


def test_a_refusal_stops_the_script_and_cannot_be_swallowed() -> None:
    def act(call: Call, _desk: FakeDesk) -> Outcome:
        return Outcome("failed", "not allowed: sends to others", refused=True, effect=EffectStatus.NOT_DISPATCHED)

    desk = FakeDesk(default_elements(), act)
    result = run_script(
        'try:\n    computer.click("Save")\n'
        'except Exception:\n    computer.note("swallowed")\n'
        'computer.click("Save")\ncomputer.note("after")',
        desk,
    )
    assert result.outcome.status == "failed" and result.outcome.refused
    assert len(desk.calls) == 1 and "swallowed" not in result.notes and "notes:" not in result.outcome.text


def test_a_no_from_the_owner_stops_the_script_as_declined() -> None:
    desk = FakeDesk(
        default_elements(),
        lambda call, _d: Outcome("declined", "you said no", effect=EffectStatus.NOT_DISPATCHED),
    )
    result = run_script('computer.click("Save")\ncomputer.click("Save")', desk)
    assert result.outcome.status == "declined" and len(desk.calls) == 1


def test_a_missing_or_ambiguous_name_returns_false_and_lets_the_script_branch() -> None:
    box = element("Button", "Same", id=5, hwnd=100)
    box2 = element("Button", "Same", id=6, hwnd=100)
    from openskydive.geometry import Rect

    box2 = replace(box2, rect=Rect(400, 120, 500, 150))
    desk = FakeDesk([box, box2])

    result = run_script(
        'if computer.click("Same") == False:\n    computer.note("ambiguous")\n'
        'if not computer.find("Nothing"):\n    computer.note("nothing")',
        desk,
    )
    assert result.outcome.status == "ok"
    assert result.notes == ("ambiguous", "nothing") and desk.calls == []


def test_a_failed_action_returns_false_without_stopping() -> None:
    desk = FakeDesk(
        default_elements(), lambda call, _d: Outcome("failed", "did not click", effect=EffectStatus.VERIFIED)
    )
    result = run_script('ok = computer.click("Save")\ncomputer.note("ok=" + str(ok))', desk)
    assert result.outcome.status == "ok" and result.notes == ("ok=False",)


def test_action_time_and_line_budgets_hold() -> None:
    desk = FakeDesk(default_elements())
    result = run_script("for i in range(1000):\n    computer.press('a')", desk, max_actions=3)
    # The fourth press is refused by the budget before it reaches the desk.
    assert result.outcome.status == "failed" and len(desk.calls) == 3
    assert result.outcome.effect is EffectStatus.VERIFIED

    result = run_script("while True:\n    x = 1", FakeDesk(default_elements()))
    assert result.outcome.status == "failed" and "lines" in result.outcome.text

    ticks = iter([0.0] + [1000.0] * 5000)
    result = run_script("while True:\n    x = 1", FakeDesk(default_elements()), clock=lambda: next(ticks))
    assert result.outcome.status == "failed" and "seconds" in result.outcome.text


def test_builtins_are_missing_and_secret_fields_are_not_read() -> None:
    result = run_script(
        "try:\n    __name__\nexcept NameError:\n    pass\nimport_free = len([1, 2])", FakeDesk(default_elements())
    )
    assert result.outcome.status == "ok"
    # No 'len' hiding here, but 'range' exists and 'open' does not (open is refused by the gate anyway).
    desk = FakeDesk(
        [
            element("Edit", "Password", id=1, password=True, value="s3cr3t", hwnd=100),
            element("Edit", "Name", id=2, value="Bob", hwnd=100),
        ]
    )
    result = run_script('computer.note(computer.read("Password"))\ncomputer.note(str(computer.controls()))', desk)
    assert result.notes[0] == "" and "Password" not in result.notes[1] and "Name" in result.notes[1]


def test_a_script_mistake_reports_the_line() -> None:
    result = run_script("x = unknown_name + 1\ncomputer.click('Save')", FakeDesk(default_elements()))
    assert result.outcome.status == "failed" and "NameError" in result.outcome.text
    assert "NameError" in result.outcome.text and "(line 1)" in result.outcome.text


# --- through Desktop.perform --------------------------------------------------------------------------------------


class ButtonAndFieldUia(FieldUia):
    def __init__(self, rows: dict) -> None:
        super().__init__(rows)
        self.clicked: list[int] = []


def test_run_code_through_desktop_perform_runs_its_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    box = element("Edit", "Name", id=1, hwnd=100, value="", runtime_id=(7,), automation_id="nameBox")
    save = element(
        "Button",
        "Save",
        id=2,
        hwnd=100,
        rect=Rect(300, 200, 360, 230),
    )
    uia = FieldUia({100: (box, save)})
    seen = snapshot(box, save, active=NOTEPAD)
    hands = prepared(monkeypatch, uia, [NOTEPAD])
    hands._policy = Policy("write Ada in Name")  # type: ignore[attr-defined]
    script = 'computer.write("Name", "Ada")\ncomputer.write("Name", "! ", "add")\ncomputer.note(computer.read("Name"))'
    outcome = hands.perform(Call("run_code", {"code": script, "title": "type Ada"}), seen, "type Ada")  # type: ignore[attr-defined]
    assert outcome.status == "ok", outcome.text
    # Desktop's own add mode joins with one space, just as it would for a planner write step.
    assert [t for _id, t in uia.set] == ["Ada", "Ada !"]
    assert "Ada !" in outcome.text
    # The history description names the title and not the whole script.
    from openskydive.agent import describe_call

    assert describe_call(Call("run_code", {"code": script, "title": "type Ada"}), seen) == 'run_code "type Ada"'


def test_run_code_stops_when_the_owner_declines_an_inner_question(monkeypatch: pytest.MonkeyPatch) -> None:
    box = element("Edit", "Name", id=1, hwnd=100, value="", runtime_id=(7,))
    uia = FieldUia({100: (box,)})
    seen = snapshot(box, active=NOTEPAD)
    asker = Asker(answer=False)
    hands = fake_desktop(Policy("type"), asker, grounder=FixedGrounder(Point(0, 0)), uia=uia)
    prepared(monkeypatch, uia, [NOTEPAD])
    hands._ui = asker  # type: ignore[attr-defined]
    hands._approve = lambda *_a, **_k: Outcome(  # type: ignore[method-assign]
        "declined", "you said no", effect=EffectStatus.NOT_DISPATCHED
    )
    outcome = hands.perform(  # type: ignore[attr-defined]
        Call("run_code", {"code": 'computer.click("Name")\ncomputer.click("Name")', "title": "two clicks"}),
        seen,
        "type",
    )
    assert outcome.status == "declined" and len(uia.set) == 0


def test_bad_code_is_not_run_at_all_and_phone_origin_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    box = element("Edit", "Name", id=1, hwnd=100, value="", runtime_id=(7,))
    uia = FieldUia({100: (box,)})
    seen = snapshot(box, active=NOTEPAD)
    hands = prepared(monkeypatch, uia, [NOTEPAD])
    bad = hands.perform(Call("run_code", {"code": "import os\nos.system('dir')", "title": "bad"}), seen, "bad")  # type: ignore[attr-defined]
    assert bad.status == "failed" and "line 1" in bad.text and uia.set == []

    hands._policy = Policy("do it", origin="phone")  # type: ignore[attr-defined]
    remote = hands.perform(  # type: ignore[attr-defined]
        Call("run_code", {"code": 'computer.click("Name")', "title": "click"}), seen, "do it"
    )
    assert remote.status == "failed" and remote.refused


# --- schema and who may use it ---------------------------------------------------------------------------------------


def test_tool_schema_and_exclusions() -> None:
    call = tools.validate(
        {"action": {"tool": "run_code", "code": "computer.click('Save')", "title": "save"}}, Choices()
    )
    assert call.tool == "run_code"
    with pytest.raises(InvalidCallError):
        tools.validate({"action": {"tool": "run_code", "code": "a" * 5000}}, Choices())
    with pytest.raises(InvalidCallError):
        tools.validate({"action": {"tool": "run_code", "title": "no code"}}, Choices())
    import json

    schema = json.dumps(tools.action_schema(Choices()))
    assert '"run_code"' in schema and '"watch_and_click"' in schema
    assert "run_code" not in AGENT_ACTIONS and "watch_and_click" not in AGENT_ACTIONS

    from openskydive.agent import Agent
    from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner

    for mode, hidden in (("preview", None), ("guide", None), ("act", lambda _w: False)):
        planner = ScriptedPlanner(DONE)
        agent = Agent(  # type: ignore[arg-type]
            planner,
            PretendHands(),
            CalmWatch(),
            mode=mode,
            hidden=hidden,  # type: ignore[arg-type]
        )
        agent.run("do something")
        assert planner.situations[0].excluded_tools >= {"run_code", "watch_and_click"}, (mode, hidden is not None)

    plain = ScriptedPlanner(DONE)
    Agent(plain, PretendHands(), CalmWatch()).run("do something")  # type: ignore[arg-type]
    assert "run_code" not in plain.situations[0].excluded_tools
