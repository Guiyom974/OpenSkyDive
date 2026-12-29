"""The operation contract on all fourteen execution routes (round 3, R10).

Each route is driven through its real entry point with the fake services used across the suite: the real session, agent,
desktop and policy, over a pretend screen, a Board instead of the person, and a stand-in only for the native input
that sends a click. The recorder of :mod:`operation_contract` wraps the route's policy, interface and native input
objects, so the records it collects are made by the route's own decision, question and dispatch code.

The coverage gate ``test_every_route_has_a_trace`` fails when a route of the review's 5.1 matrix has no trace here.
"""

from __future__ import annotations

import datetime as dt
import threading
from collections import deque
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import TWO_SCREENS, element, window
from openskydive import screens, windows
from openskydive import session as session_module
from openskydive.audit import Audit
from openskydive.config import Config
from openskydive.desktop import Desktop, EffectStatus
from openskydive.experience import ExperienceStore, StoredStep, Way, normalise
from openskydive.geometry import Point, Rect
from openskydive.inbox import TaskControl, Version
from openskydive.limits import Constraints
from openskydive.macro_mode import MacroMode
from openskydive.macro_run import MacroTools
from openskydive.macros import MacroStore, make
from openskydive.policy import Tier
from openskydive.recent import Recent
from openskydive.session import Pause, RequestQueue, Session
from openskydive.state import Element
from openskydive.tools import Call
from openskydive.waiver import Waiver
from operation_contract import ROUTES, Contract, Operation, Recorder
from test_background import NOTEPAD as BG_NOTEPAD
from test_background import SETTINGS as BG_SETTINGS
from test_background import FakeGuard, FakeUi, FakeUia
from test_modes import (
    DELETE,
    INSTALLED,
    NAME,
    SAVE,
    Board,
    Calm,
    ScriptedPlanner,
    acting_desktop,
    click,
    done,
    still_desktop,
)


def _traced(route: str, **kwargs: Any) -> tuple[Contract, Recorder]:
    """Open a contract and a recorder for one route."""
    contract = Contract()
    return contract, Recorder(contract, route, **kwargs)


def _complete(contract: Contract, *, least: int = 1) -> list[Any]:
    """Assert the contract holds for every record and return the admitted ones."""
    contract.assert_complete()
    assert len(contract.records) >= least, "the route carried out no operation the recorder saw"
    admitted = [r for r in contract.records if r.admitted]
    assert admitted, "the route dispatched nothing that was recorded as an operation"
    return admitted


class _Audit:
    """Audit stand-in that keeps no files."""

    def begin(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def result(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def step(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def confirmation(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def save_picture(self, *_args: Any, **_kwargs: Any) -> str | None:
        return None


class _Planner(ScriptedPlanner):
    """A scripted planner that also accepts the task's cancellation check, as a controlled request passes it."""

    def next_action(self, situation: Any, check: Any = None) -> Call:
        return super().next_action(situation)


class _Judge:
    """A decider with a fixed opinion that a task is finished."""

    def __init__(self, finished: float = 0.9) -> None:
        self.opinion = finished

    def route(self, _goal: str, _titles: list[str]) -> Any:
        return SimpleNamespace(option="act", probability=0.95)

    def finished(self, *_args: Any) -> float:
        return self.opinion


def _session(
    recorder: Recorder,
    make_desk: Any,
    planner: Any,
    *,
    routines: dict[str, list[str]] | None = None,
    macros: Any = None,
    workflow: Any = None,
    experience: Any = None,
    decider: Any = None,
) -> Session:
    """Build the real Session over stand-ins for the services it was started with."""
    session = object.__new__(Session)
    session.config = Config(browser_bridge="off")
    session.guard = Calm()
    session.audit = _Audit()
    session.waiver = Waiver()
    session.recent = Recent()
    session.memory = SimpleNamespace(prompt_text=lambda: "")
    session.app_memory = None
    session.routines = SimpleNamespace(load=lambda: dict(routines or {}))
    if macros is None:
        macros = SimpleNamespace(
            store=SimpleNamespace(load=dict),
            handle=lambda *_a: None,
            did=lambda *_a: None,
            listening=False,
            expects=lambda _r: False,
        )
    session.macros = macros
    session._workflow = workflow or SimpleNamespace(run=lambda *_a: None)
    session._planner = planner
    session._decider = decider
    session._installed = INSTALLED
    session.stuck = threading.Event()
    session.pause = Pause()
    session.macro_running = False
    session.mode = "act"
    session.last_mode = "act"
    session.scope = None
    session.guiding = False
    session.background = False
    session.experience = experience
    session.coding_agents = None
    session.notifications = None
    session.queue = RequestQueue()
    session._finished = deque(maxlen=10)
    session._current_background = False
    session._control = None
    session.macro_tools = lambda: MacroTools()  # type: ignore[method-assign]
    session.hands = lambda kind, policy, interface: recorder.attach(  # type: ignore[method-assign]
        make_desk(policy, interface, kind)
    )
    return session


def _acting(
    monkeypatch: pytest.MonkeyPatch,
    said: str,
    ui: Any,
    events: list[Any],
    policy: Any,
    *,
    elements: tuple[Element, ...] = (SAVE, NAME, DELETE),
) -> Desktop:
    """The real Desktop over the acting fake world, with the session's own policy."""
    desk = acting_desktop(monkeypatch, said, ui, events, elements=elements)
    desk._policy = policy
    return desk


# --- the fourteen routes ----------------------------------------------------------------------------------------------


def test_the_planned_route_records_its_click(monkeypatch: pytest.MonkeyPatch) -> None:
    contract, recorder = _traced("planned")
    ui, events = Board(), []
    planner = ScriptedPlanner(click(1), done("Saved."))
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        planner,
    )
    result = session.run_task("save the file", ui)
    assert result.end == "done" and ("activate", "Save") in events
    (admitted,) = _complete(contract)
    assert admitted.operation.call.tool == "click" and admitted.tier in {Tier.RUN, Tier.ASK}


def test_the_quick_route_records_its_click_without_a_planner(monkeypatch: pytest.MonkeyPatch) -> None:
    contract, recorder = _traced("quick")
    ui, events = Board(), []
    planner = ScriptedPlanner(done("The planner must not be asked."))
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "click Save", ui, events, policy),
        planner,
    )
    result = session.run_task("click Save", ui)
    assert result.end == "done" and ("activate", "Save") in events
    assert planner.situations == [], "a quick command reached the planner"
    assert len(contract.records) == 1
    _complete(contract)


def test_the_replay_route_records_its_step(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    contract, recorder = _traced("replay")
    ui, events = Board(), []
    store = ExperienceStore(tmp_path / "experience.json")
    today = dt.date.today()
    step = StoredStep(
        tool="click", exe="notepad.exe", window_class="", type="Button", name="Save", args={"kind": "left"}
    )
    store.keep(
        Way(
            request=normalise("save the file"),
            program="notepad.exe",
            worked=True,
            steps=(step,),
            created=today,
            used=today,
        )
    )

    class _NoPlanner:
        def next_action(self, _situation: Any) -> Call:
            raise AssertionError("the planner was called during a replay")

        def answer(self, _question: str) -> str:
            raise AssertionError("the planner was called during a replay")

    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        _NoPlanner(),
        experience=store,
        decider=_Judge(),
    )
    result = session.run_task("save the file", ui)
    assert result.end == "done" and "last time" in result.message.casefold(), result.message
    assert ("activate", "Save") in events
    _complete(contract)


def test_the_repeat_route_records_every_round(monkeypatch: pytest.MonkeyPatch) -> None:
    contract, recorder = _traced("repeat")
    ui, events = Board(), []
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "click Save 2 times", ui, events, policy),
        ScriptedPlanner(done()),
    )
    result = session.run_task("click Save 2 times", ui)
    assert result.end == "done", result.message
    assert events.count(("activate", "Save")) == 2
    assert len(contract.records) == 2
    _complete(contract, least=2)


def test_the_hold_route_records_its_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    contract, recorder = _traced("hold")
    ui, events = Board(), []
    held: list[tuple[str, float]] = []

    class _Inputs:
        def hold(self, chord: Any, seconds: float, _hwnd: int, _since: float) -> None:
            held.append((str(chord), seconds))

    def make_desk(policy: Any, interface: Any, _kind: Any) -> Desktop:
        desk = _acting(monkeypatch, "hold shift for 2 seconds", ui, events, policy, elements=(SAVE,))
        desk._inputs = _Inputs()
        return desk

    session = _session(recorder, make_desk, ScriptedPlanner(done()))
    result = session.run_task("hold shift for 2 seconds", ui)
    assert result.end == "done", result.message
    assert held and held[0][1] == 2.0
    (admitted,) = _complete(contract)
    assert admitted.operation.call.tool == "hold"


def test_the_preview_route_records_the_step_when_go_ahead_carries_it_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    contract, recorder = _traced("preview")
    ui, events = Board(), []
    made: list[Desktop] = []

    def make_desk(policy: Any, interface: Any, _kind: Any) -> Desktop:
        made.append(None)  # type: ignore[arg-type]
        if len(made) == 1:
            # The preview planning itself only marks the screen; no recorder is attached to it.
            desk, _uia, _world = still_desktop(monkeypatch, ui=interface)
            desk._policy = policy
            return desk
        return _acting(monkeypatch, "save the file", ui, events, policy)

    session = _session(recorder, make_desk, ScriptedPlanner(click(1), done("Saved.")))
    shown = session.run_task("Show me first how you would save the file", ui)
    assert shown.end == "done" and contract.records == [], "planning a preview admitted something"
    carried = session.run_task("go ahead", ui)
    assert carried.end == "done", carried.message
    assert ("activate", "Save") in events
    _complete(contract)


def test_the_background_route_records_its_background_click(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from openskydive import background

    contract, recorder = _traced("background")
    fg = windows.FocusState(
        hwnd=BG_NOTEPAD.hwnd,
        thread_id=1001,
        focus_hwnd=1011,
        caret_hwnd=1011,
        caret_rect=Rect(20, 40, 22, 58),
        cursor=Point(450, 320),
    )
    btn = element("Button", "Apply", id=1, hwnd=BG_SETTINGS.hwnd, patterns=frozenset({"Invoke"}))
    uia = FakeUia({BG_SETTINGS.hwnd: (btn,), BG_NOTEPAD.hwnd: ()})
    monkeypatch.setattr(screens, "read_layout", lambda: TWO_SCREENS)
    monkeypatch.setattr(windows, "list_windows", lambda _own=frozenset(): [BG_NOTEPAD, BG_SETTINGS])
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): fg.hwnd)
    monkeypatch.setattr(windows, "popups_of", lambda _w, _own=frozenset(): [])
    monkeypatch.setattr(windows, "capture_focus", lambda _own=frozenset(): fg)
    monkeypatch.setattr(windows, "focus", lambda _hwnd: True)
    monkeypatch.setattr(windows, "restore_focus", lambda _state, _own=frozenset(): True)
    ui = FakeUi()

    def make_desk(policy: Any, interface: Any, _kind: Any) -> Desktop:
        return Desktop(
            FakeGuard(),  # type: ignore[arg-type] - test stand-in
            uia,  # type: ignore[arg-type] - test stand-in
            policy,
            interface,
            [],
            background=True,
            learned_foreground=background.ForegroundControlStore(tmp_path / "fg.json"),
        )

    session = _session(recorder, make_desk, ScriptedPlanner(click(1), done("Applied.")))
    result = session.run_task("click apply in Settings", ui, background=True)
    assert result.end == "done", result.message
    assert uia.activated == [(1, True)], "the click did not go through the background strategy"
    (admitted,) = _complete(contract)
    assert admitted.operation.call.tool == "click"


def test_the_watch_route_records_its_trigger(monkeypatch: pytest.MonkeyPatch) -> None:
    contract, recorder = _traced("watch", origin="watch")
    skip = element("Button", "Skip ad", id=1, hwnd=100, rect=Rect(700, 120, 800, 150))
    win = window("Video - Google Chrome", "chrome.exe", hwnd=100)

    class _WatchUia:
        def __init__(self) -> None:
            self.activated: list[tuple[int, bool]] = []

        def live(self, el: Element) -> Element:
            return el

        def activate(self, el: Element, *, background: bool = False) -> str:
            self.activated.append((el.id, background))
            return "Invoke"

    uia = _WatchUia()
    session = object.__new__(Session)
    session.config = Config()
    session.guard = Calm()
    session.waiver = Waiver()
    session.scope = None
    session.audit = _Audit()
    session._request_origin = "watch"
    session._watching_uia = recorder.wrap_uia(uia)
    monkeypatch.setattr(session_module, "Policy", recorder.policy_factory())
    monkeypatch.setattr(windows, "describe", lambda _hwnd: win)
    outcome = recorder.run(
        Call("click", {"element": skip.key(), "kind": "left"}),
        lambda: session._act_watch_control(skip.hwnd, skip, "skip ad", Constraints()),
    )
    assert outcome.status == "ok" and uia.activated == [(1, True)]
    (admitted,) = _complete(contract)
    assert admitted.origin == "watch" and admitted.admitted


def test_the_macro_route_records_the_agents_click(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from openskydive.policy import holds_secret

    contract, recorder = _traced("macro")
    ui, events = Board(), []
    store = MacroStore(tmp_path / "macros", holds_secret)
    store.save(make({"name": "save_file", "steps": [{"do": "request", "text": "save the file"}]}))
    mode = MacroMode(store, object())  # type: ignore[arg-type] - the maker is never asked
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        ScriptedPlanner(click(1), done("Saved.")),
        macros=mode,
    )
    result = session.run_task("run the save_file macro", ui)
    assert result.end == "done", result.message
    assert ("activate", "Save") in events
    _complete(contract)


def test_the_routine_route_records_its_step(monkeypatch: pytest.MonkeyPatch) -> None:
    contract, recorder = _traced("routine")
    ui, events = Board(), []
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        ScriptedPlanner(click(1), done("Saved.")),
        routines={"morning": ["save the file"]},
    )
    result = session.run_task("run the routine morning", ui)
    assert result.end == "done", result.message
    assert ("activate", "Save") in events
    _complete(contract)


def test_the_workflow_route_records_its_computer_step(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive.errands import Errand
    from openskydive.workflow import Workflow

    contract, recorder = _traced("workflow")
    ui, events = Board(), []

    class _Splitter:
        def split(self, _goal: str, _macros: Any) -> list[Errand]:
            return [
                Errand("ask", {"helper": "local", "question": "what next"}),
                Errand("computer", {"goal": "save the file"}),
            ]

    class _Helper:
        name, place = "local", "this computer"

        def new_task(self) -> None:
            return None

        def problem(self) -> str:
            return ""

        def ask(self, _question: str, _check: Any) -> str:
            return "all set"

    workflow = Workflow(_Splitter(), Calm(), {}, {"local": _Helper()})  # type: ignore[arg-type]
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        ScriptedPlanner(click(1), done("Saved.")),
        workflow=workflow,
    )
    result = session.run_task("ask the local model, then save the file", ui)
    assert result.end == "done", result.message
    assert ("activate", "Save") in events
    _complete(contract)


def test_the_mcp_route_records_the_agents_click(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive.session import _Recorded
    from test_mcp import SEND, _outlook_desktop
    from test_mcp import Board as McpBoard

    contract, recorder = _traced("mcp")
    monkeypatch.setattr(session_module, "Policy", recorder.policy_factory())
    board = McpBoard(answer=True)
    events: list[Any] = []

    def make_desk(policy: Any, interface: Any, _kind: Any) -> Desktop:
        return _outlook_desktop(monkeypatch, policy, interface, events)

    session = object.__new__(Session)
    session.config = Config()
    session.mode = "act"
    session.guard = Calm()
    session.audit = Audit(tmp_path / "log")
    session.waiver = Waiver()
    session.hands = lambda _kind, policy, interface: recorder.attach(  # type: ignore[method-assign]
        make_desk(policy, _Recorded(interface, session.audit, session.waiver), _kind)
    )
    text = session.agent_act(
        "Codex", "click", {"element": SEND.key(), "kind": "left"}, board, lambda _t: None, lambda _p: None
    )
    assert "Send" in text or "window changed" in text
    assert events == [("activate", "Send")]
    (admitted,) = _complete(contract)
    assert admitted.origin == "mcp:Codex"


def test_the_phone_route_records_its_click_with_its_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    contract, recorder = _traced("phone", origin="remote:phone")
    ui, events = Board(), []
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        ScriptedPlanner(click(1), done("Saved.")),
    )
    result = session.run_task(
        "save the file",
        ui,
        said="save the file",
        origin="remote:phone",
        constraints=Constraints().update("save the file"),
    )
    assert result.end == "done", result.message
    assert ("activate", "Save") in events
    (admitted,) = _complete(contract)
    assert admitted.origin == "remote:phone"


def test_the_schedule_route_records_the_fresh_run_it_starts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from test_work_request import _idle_app

    contract, recorder = _traced("schedule")
    ui, events = Board(), []
    planner = _Planner(click(1), done("Saved."))
    session = _session(
        recorder,
        lambda policy, interface, _kind: _acting(monkeypatch, "save the file", ui, events, policy),
        planner,
    )
    session.queue = RequestQueue()
    app, stops, submitted, shown = _idle_app()
    app.session = session  # the real session carries out the scheduled request
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=lambda call: call()))  # type: ignore[assignment]
    # The interface the session shows its steps on is the app; its drawing methods are not part of the contract.
    for name in ("highlight", "waiting", "resumed", "annotate", "clear_annotations", "show_numbers", "point"):
        setattr(app, name, lambda *_a, **_k: None)
    app._start_scheduled("save the file")
    assert len(submitted) == 1, "the approved schedule did not submit a fresh request"
    fn, request = submitted[0][0]
    fn(request)
    assert ("activate", "Save") in events
    assert request.origin == "" and request.control is not None
    _complete(contract)


def test_a_watch_trigger_keeps_the_restrictions_of_the_request_that_made_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """R10 (its 5.2): the restrictions under which a watch was made judge its trigger, not the watch's own words."""
    contract, recorder = _traced("watch", origin="watch")
    skip = element("Button", "Skip ad", id=1, hwnd=100, rect=Rect(700, 120, 800, 150))
    win = window("Video - Google Chrome", "chrome.exe", hwnd=100)

    class _WatchUia:
        def __init__(self) -> None:
            self.activated: list[tuple[int, bool]] = []

        def live(self, el: Element) -> Element:
            return el

        def activate(self, el: Element, *, background: bool = False) -> str:
            self.activated.append((el.id, background))
            return "Invoke"

    uia = _WatchUia()
    session = object.__new__(Session)
    session.config = Config()
    session.guard = Calm()
    session.waiver = Waiver()
    session.scope = None
    session.audit = _Audit()
    session._request_origin = "watch"
    session._watching_uia = recorder.wrap_uia(uia)
    monkeypatch.setattr(windows, "describe", lambda _hwnd: win)
    held = Constraints(frozenset({"send"}))
    made: list[Any] = []
    built = recorder.policy_factory()

    def factory(*args: Any, **kwargs: Any) -> Any:
        made.append(kwargs.get("constraints"))
        return built(*args, **kwargs)

    monkeypatch_policy = factory
    original = session_module.Policy
    try:
        session_module.Policy = monkeypatch_policy  # type: ignore[misc]
        outcome = recorder.run(
            Call("click", {"element": skip.key(), "kind": "left"}),
            lambda: session._act_watch_control(skip.hwnd, skip, "skip ad", held),
        )
    finally:
        session_module.Policy = original  # type: ignore[misc]
    assert outcome.status == "ok" and uia.activated == [(1, True)]
    assert [c for c in made if c is not None] == [held, held], (
        "the watch decision did not get the request's restrictions"
    )
    _complete(contract)


#: One trace per route of the 5.1 matrix. The gate below fails if the two sets drift apart.
TRACES: dict[str, Any] = {
    "planned": test_the_planned_route_records_its_click,
    "quick": test_the_quick_route_records_its_click_without_a_planner,
    "replay": test_the_replay_route_records_its_step,
    "repeat": test_the_repeat_route_records_every_round,
    "hold": test_the_hold_route_records_its_hold,
    "preview": test_the_preview_route_records_the_step_when_go_ahead_carries_it_out,
    "background": test_the_background_route_records_its_background_click,
    "watch": test_the_watch_route_records_its_trigger,
    "macro": test_the_macro_route_records_the_agents_click,
    "routine": test_the_routine_route_records_its_step,
    "workflow": test_the_workflow_route_records_its_computer_step,
    "mcp": test_the_mcp_route_records_the_agents_click,
    "phone": test_the_phone_route_records_its_click_with_its_origin,
    "schedule": test_the_schedule_route_records_the_fresh_run_it_starts,
}


def test_every_route_has_a_trace() -> None:
    assert set(TRACES) == set(ROUTES)
    assert len(ROUTES) == len(set(ROUTES)) == 14


# --- the contract fixture itself, on Astra's own cases ---------------------------------------------------------------


def _proposal(control: TaskControl, number: int = 0) -> tuple[Operation, Version]:
    version, _changes = control.take_turn()
    return Operation(Call("wait", {"seconds": "1"}), version, number), version


def test_the_contract_admits_a_run_after_a_refusal_has_no_admission() -> None:
    control = TaskControl()
    control.attach()
    version, _ = control.take_turn()
    contract = Contract()
    run = Operation(Call("click", {"element": 1, "kind": "left"}), version, 1)
    refused = Operation(Call("click", {"element": 2, "kind": "left"}), version, 2)
    record = contract.decision(
        run, "planned", Tier.RUN, policy_revision=version.revision, constraints_revision=version.revision
    )
    contract.admit(record, version.revision)
    contract.finish(record, EffectStatus.OBSERVED)
    no = contract.decision(
        refused, "planned", Tier.REFUSE, policy_revision=version.revision, constraints_revision=version.revision
    )
    contract.finish(no, EffectStatus.NOT_DISPATCHED)
    contract.assert_complete()
    with pytest.raises(AssertionError):
        contract.admit(no, version.revision)


def test_an_unknown_effect_prevent_automatic_continuation() -> None:
    control = TaskControl()
    control.attach()
    version, _ = control.take_turn()
    contract = Contract()
    first = Operation(Call("click", {"element": 1, "kind": "left"}), version, 1)
    record = contract.decision(
        first, "planned", Tier.RUN, policy_revision=version.revision, constraints_revision=version.revision
    )
    contract.admit(record, version.revision)
    contract.finish(record, EffectStatus.UNKNOWN)
    assert contract.review
    second = Operation(Call("click", {"element": 2, "kind": "left"}), version, 2)
    later = contract.decision(
        second, "planned", Tier.RUN, policy_revision=version.revision, constraints_revision=version.revision
    )
    with pytest.raises(AssertionError):
        contract.admit(later, version.revision)


def test_an_obsolete_proposal_is_not_admitted() -> None:
    control = TaskControl()
    control.attach()
    old, old_version = _proposal(control)
    contract = Contract()
    record = contract.decision(
        old, "planned", Tier.RUN, policy_revision=old_version.revision, constraints_revision=old_version.revision
    )
    control.change(
        SimpleNamespace(text="do something else", goal="do something else", said="do something else", constraints=None)
    )
    newer, _ = _proposal(control)
    contract.current = newer.version
    with pytest.raises(AssertionError):
        contract.admit(record, old_version.revision)


def test_a_strict_question_needs_the_owners_physical_yes() -> None:
    control = TaskControl()
    control.attach()
    version, _ = control.take_turn()
    contract = Contract()
    op = Operation(Call("click", {"element": 1, "kind": "left"}), version, 1)
    record = contract.decision(
        op, "planned", Tier.ASK_STRICT, policy_revision=version.revision, constraints_revision=version.revision
    )
    contract.approve(record, op, physical=False)
    with pytest.raises(AssertionError):
        contract.admit(record, version.revision)
    contract2 = Contract()
    op2 = Operation(Call("click", {"element": 1, "kind": "left"}), version, 1)
    record2 = contract2.decision(
        op2, "planned", Tier.ASK_STRICT, policy_revision=version.revision, constraints_revision=version.revision
    )
    contract2.approve(record2, op2, physical=True)
    contract2.admit(record2, version.revision)
    contract2.finish(record2, EffectStatus.OBSERVED)
    contract2.assert_complete()
