"""Pause, takeover classification and the pause controls (round 3, R12).

An interruption is classified by what the owner actually did: incidental movement only waits for quiet and looks
again; input in the target, a changed window in front, four seconds or more, or incomplete facts pause the task for
"continue"; an unknown effect needs the review stop instead of "continue". A pause nobody answers ends the task after
ten minutes with a message that says so. The bar's Continue and Stop controls never count as answers to a question.
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from conftest import TWO_SCREENS, element, snapshot, window
from openskydive.agent import Agent
from openskydive.desktop import Desktop, EffectStatus, Outcome
from openskydive.geometry import Point
from openskydive.guard import GuardDead, Interrupted
from openskydive.hud import Bar, Display
from openskydive.inbox import PAUSE_TIMEOUT_S, Pause, TaskControl
from openskydive.policy import Policy
from openskydive.state import Snapshot
from openskydive.takeover import Interruption, Response, classify
from openskydive.theme import DAY
from openskydive.tools import Call
from test_agent import DONE, OK, CalmWatch, ScriptedPlanner, click


class _Planner(ScriptedPlanner):
    """A scripted planner that also accepts the cancellation check a controlled request passes."""

    def next_action(self, situation, **_kwargs):
        return super().next_action(situation)


@pytest.mark.parametrize(
    ("event", "expected"),
    [
        (Interruption(), Response.REOBSERVE),
        (Interruption(duration_s=3.9), Response.REOBSERVE),
        (Interruption(explicit_pause=True), Response.CONTINUE),
        (Interruption(foreground_changed=True), Response.CONTINUE),
        (Interruption(target_input=True), Response.CONTINUE),
        (Interruption(duration_s=4.0), Response.CONTINUE),
        (Interruption(evidence_complete=False), Response.CONTINUE),
        (Interruption(effect_unknown=True), Response.REVIEW),
        (Interruption(effect_unknown=True, target_input=True, explicit_pause=True), Response.REVIEW),
    ],
)
def test_classify_chooses_the_conservative_recovery(event: Interruption, expected: Response) -> None:
    assert classify(event) is expected


class _Hands:
    """Hands that are interrupted once, before the call is carried out, and report no facts about it."""

    def __init__(self, *outcomes: Outcome | Exception) -> None:
        self.outcomes = list(outcomes) or [Interrupted("the user is using the mouse or keyboard")]
        self.performed: list[Call] = []
        self.reset = 0
        self.looked = 0

    def observe(self, _goal: str) -> Snapshot:
        self.looked += 1
        return snapshot(element(id=1))

    def is_app(self, _name: str) -> bool:
        return False

    def reset_bg_since(self) -> None:
        self.reset += 1

    def perform(self, call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        self.performed.append(call)
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return OK


class _WithFacts(_Hands):
    """Hands whose interruption carries the facts of a chosen kind (round 3, R12)."""

    def __init__(self, event: Interruption, *outcomes: Outcome | Exception) -> None:
        super().__init__(*outcomes)
        self.event = event

    def interruption(self, _seen: Snapshot, _since: float) -> Interruption:
        return self.event


def test_a_takeover_pauses_the_task_and_goes_on_after_continue() -> None:
    control = TaskControl()
    paused: list[Pause] = []
    resumed: list[bool] = []

    def on_pause(pause: Pause) -> None:
        paused.append(pause)
        # The owner says "continue": only this exact pause resumes the task.
        resumed.append(control.resume(pause))

    hands = _WithFacts(Interruption(target_input=True))
    planner = _Planner(click(1), click(1), DONE)
    result = Agent(planner, hands, CalmWatch(), control=control, on_pause=on_pause).run("save the file")  # type: ignore[arg-type]
    assert result.end == "done"
    assert [(p.reason, p.task_id) for p in paused] == [("You took over", control.task_id)]
    assert resumed == [True] and control.pause_state is None
    assert hands.reset == 1 and hands.performed == [click(1), click(1)]
    assert [s.outcome.status for s in result.steps] == ["failed", "ok"]
    assert result.steps[0].outcome.effect is EffectStatus.NOT_DISPATCHED
    assert "intervened before the operation" in planner.situations[1].history[0].casefold()


def test_incomplete_takeover_evidence_without_a_control_stops_the_task() -> None:
    hands = _Hands()
    result = Agent(_Planner(click(1), DONE), hands, CalmWatch()).run("save the file")  # type: ignore[arg-type]
    assert result.end == "stopped"
    assert hands.performed == [click(1)] and hands.reset == 0


def test_an_unknown_effect_needs_a_review_not_just_continue() -> None:
    reviews: list[str] = []
    control = TaskControl()
    hands = _WithFacts(Interruption(effect_unknown=True, target_input=True))
    result = Agent(
        _Planner(click(1), DONE),
        hands,
        CalmWatch(),
        control=control,
        on_review=reviews.append,  # type: ignore[arg-type]
    ).run("save the file")
    assert result.end == "fail" and result.requires_review
    assert "check" in result.message.casefold()
    assert result.steps[-1].outcome.effect is EffectStatus.UNKNOWN
    assert reviews and control.pause_state is None and control.latest_change() is None


def test_a_pause_that_nobody_answers_ends_the_task_with_the_timeout_explained() -> None:
    class _Clock:
        now = 1000.0

        def __call__(self) -> float:
            return self.now

    clock = _Clock()
    control = TaskControl(clock=clock)
    paused: list[Pause] = []

    def on_pause(pause: Pause) -> None:
        paused.append(pause)
        clock.now += PAUSE_TIMEOUT_S  # ten minutes pass with no answer

    hands = _WithFacts(Interruption(foreground_changed=True))
    result = Agent(
        _Planner(click(1), DONE),
        hands,
        CalmWatch(),
        control=control,
        on_pause=on_pause,  # type: ignore[arg-type]
    ).run("save the file")
    assert len(paused) == 1
    assert result.end == "stopped" and "waited too long" in result.message
    assert hands.performed == [click(1)]


def test_the_desktop_reports_what_kind_of_intervention_happened(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import windows

    active = window("Notes - Notepad", "notepad.exe", hwnd=100)
    seen = Snapshot(TWO_SCREENS, (active,), active, (element(id=1, hwnd=100),), 1)
    now = time.perf_counter()
    last = [0.0, 0.0]
    guard = SimpleNamespace(last_input_times=lambda: (last[0], last[1], Point(10, 10)))
    desk = Desktop(guard, SimpleNamespace(), Policy(""), SimpleNamespace(), [])  # type: ignore[arg-type]
    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): active.hwnd)
    monkeypatch.setattr(windows, "root_at", lambda _point: active.hwnd)

    quiet = desk.interruption(seen, now - 1.0)
    assert quiet == Interruption() and classify(quiet) is Response.REOBSERVE

    last[0] = now
    typed = desk.interruption(seen, now - 1.0)
    assert typed.target_input and not typed.foreground_changed and typed.duration_s > 0.0
    assert typed.evidence_complete and classify(typed) is Response.CONTINUE

    last[0] = 0.0
    last[1] = now
    clicked = desk.interruption(seen, now - 1.0)
    assert clicked.target_input

    monkeypatch.setattr(windows, "foreground", lambda _own=frozenset(): 999)
    last[1] = 0.0
    moved = desk.interruption(seen, now - 1.0)
    assert moved.foreground_changed and not moved.target_input
    assert classify(moved) is Response.CONTINUE

    guard.last_input_times = lambda: (_ for _ in ()).throw(GuardDead("gone"))  # type: ignore[assignment]
    assert desk.interruption(seen, now - 1.0).evidence_complete is False


def _app_with_request():
    from test_work_request import _idle_app, _requests

    app, _stops, submitted, shown = _idle_app()
    app._request("write to Anna, draft only")
    (request,) = _requests(submitted)
    assert app._running == 1 and app._active_request is request
    return app, request, submitted, shown


def test_wait_pauses_the_running_task_and_go_on_resumes_that_exact_pause() -> None:
    app, request, submitted, shown = _app_with_request()
    app._request("wait")
    pause = request.control.pause_state
    assert pause is not None and pause.reason and pause.task_id == request.control.task_id
    assert shown[-1].mode == "paused" and "Continue" in shown[-1].detail
    assert len(submitted) == 1, "a pause word was submitted as a new request"
    # A stale pause (an older one of the same task) resumes nothing; the current pause does.
    stale = Pause(pause.task_id, pause.number - 1, "older", pause.deadline)
    app._continue_task(stale)
    assert request.control.pause_state == pause
    app._request("go on")
    assert request.control.pause_state is None
    assert shown[-1].mode == "thinking"


def test_the_worker_tells_the_app_of_the_pause_and_the_bar_controls_resume_only_what_it_showed() -> None:
    app, request, _submitted, shown = _app_with_request()
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=lambda call: call()))  # type: ignore[assignment]
    pause = request.control.pause()
    app.task_paused(pause)
    assert shown[-1].mode == "paused" and app._pause_shown == pause
    # The bar's Continue resumes the pause it showed; a second click finds nothing to resume.
    app._continue_clicked()
    assert request.control.pause_state is None and app._pause_shown is None
    app._continue_clicked()
    assert request.control.pause_state is None
    # Stop ends the paused task at once.
    second = request.control.pause()
    app.task_paused(second)
    app._stop_clicked()
    assert request.control.pause_state == second  # the control's stop wakes the worker; the pause is left to it
    assert app._pause_shown is None


def test_a_pause_of_another_task_is_never_shown_or_continued() -> None:
    app, request, _submitted, shown = _app_with_request()
    before = len(shown)
    other = TaskControl().pause()
    app._show_pause(other)
    app._continue_task(other)
    assert len(shown) == before
    assert request.control.pause_state is None


def test_the_bar_shows_continue_and_stop_while_paused_and_never_as_answers() -> None:
    from PySide6.QtWidgets import QApplication

    qt = QApplication.instance() or QApplication([])
    assert qt is not None
    bar = Bar(DAY)
    answers: list[bool] = []
    resumed: list[bool] = []
    stopped: list[bool] = []
    bar.answered.connect(answers.append)
    bar.resumed.connect(lambda: resumed.append(True))
    bar.stop_wanted.connect(lambda: stopped.append(True))

    bar.show_display(Display("paused", "Paused", 'Say "continue" or click Continue to go on.'))
    qt.processEvents()
    assert not bar.continue_.isHidden() and not bar.stop.isHidden()
    assert bar.yes.isHidden() and bar.no.isHidden()
    bar.continue_.click()
    bar.stop.click()
    assert resumed == [True] and stopped == [True] and answers == []

    bar.show_display(Display("confirm", "Click Save?", "say yes or no"))
    qt.processEvents()
    assert not bar.yes.isHidden() and bar.continue_.isHidden() and bar.stop.isHidden()
