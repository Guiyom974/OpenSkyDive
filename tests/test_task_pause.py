"""Round 3, R03: task identity, pauses, an inbox overflow that pauses instead of restarting, and an atomic end of loop.

Fakes only: a scripted planner, a pretend desktop and a fake clock; no model, window or microphone is used. Threads are
synchronised with events, never with sleeps.
"""

from __future__ import annotations

import threading

import pytest

from openskydive.agent import Agent
from openskydive.app import RESTATE
from openskydive.guard import Stopped
from openskydive.inbox import PAUSE_TIMEOUT_S, Change, PlanSuperseded, TaskControl, Version
from test_agent import DONE, CalmWatch, click
from test_task_control import ControlPlanner, HearingHands, _app

ONE = Change("one", "one", "one")
TWO = Change("two", "two", "two")
RESTATED = Change("restated goal", "restated words", "finish the draft")


class Clock:
    """A monotonic clock that only moves when told to."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


# --- the control -----------------------------------------------------------------------------------------------------


def test_a_version_names_its_task() -> None:
    first, second = TaskControl(), TaskControl()
    assert first.version != second.version and first.version.revision == second.version.revision == 0
    assert TaskControl(task_id="abc").version == Version(0, "abc")
    with pytest.raises(ValueError, match="positive"):
        TaskControl(capacity=0)


def test_a_full_inbox_pauses_instead_of_restarting_and_a_restatement_replaces_what_waited() -> None:
    control = TaskControl(capacity=1)
    control.attach()
    assert control.change(ONE)
    assert not control.change(TWO)
    pause = control.pause_state
    assert control.overflowed and control.has_changes() and pause is not None
    assert not control.resume(pause)  # only the owner's restatement ends an overflow
    assert not control.change(Change("three", "three", "three"))
    control.resolve_overflow(RESTATED)
    assert not control.overflowed and control.pause_state is None
    assert control.take_turn()[1] == (RESTATED,) and control.latest_change() == RESTATED


def test_a_restatement_needs_an_overflow_and_a_live_task() -> None:
    control = TaskControl()
    with pytest.raises(ValueError, match="no overflow"):
        control.resolve_overflow(RESTATED)
    control.stop()
    with pytest.raises(Stopped):
        control.resolve_overflow(RESTATED)


def test_only_the_current_pause_can_be_resumed_and_only_before_its_deadline() -> None:
    clock = Clock()
    control = TaskControl(clock=clock)
    first = control.pause()
    second = control.pause()
    assert first.number != second.number and first.task_id == second.task_id == control.task_id
    assert not control.resume(first)
    clock.now += PAUSE_TIMEOUT_S
    assert not control.resume(second)  # too late: the task ends instead
    third = control.pause()
    assert control.resume(third) and control.pause_state is None


def test_a_pause_makes_the_plan_obsolete_and_blocks_the_next_turn() -> None:
    control = TaskControl()
    version, _ = control.take_turn()
    control.pause()
    with pytest.raises(PlanSuperseded):
        control.check(version)
    with pytest.raises(PlanSuperseded):
        control.take_turn()


def test_a_stop_wakes_a_paused_worker_at_once() -> None:
    control = TaskControl()
    control.pause()
    waiting, ended = threading.Event(), threading.Event()
    raised: list[BaseException] = []

    def wait() -> None:
        try:
            control.wait_runnable(waiting.set)
        except Stopped as exc:
            raised.append(exc)
        ended.set()

    worker = threading.Thread(target=wait)
    worker.start()
    assert waiting.wait(5)
    control.stop()
    assert ended.wait(5)
    worker.join(5)
    assert raised and not worker.is_alive()


def test_a_pause_that_nobody_answers_ends_the_task() -> None:
    clock = Clock()
    control = TaskControl(clock=clock)
    control.pause()

    def later() -> None:
        clock.now += PAUSE_TIMEOUT_S

    with pytest.raises(Stopped, match="too long"):
        control.wait_runnable(later)
    with pytest.raises(Stopped):
        control.take_turn()


def test_try_finish_sees_a_correction_and_a_later_loop_can_listen_again() -> None:
    control = TaskControl()
    control.attach()
    version, _ = control.take_turn()
    assert control.change(TWO)
    assert not control.try_finish(version)
    version, changes = control.take_turn()
    assert changes == (TWO,) and control.try_finish(version)
    assert not control.change(ONE)  # the caller handles it as before
    control.attach()  # the next loop of the same request, such as a routine's next step
    assert control.change(ONE)


def test_try_finish_waits_for_a_pause_and_a_stopped_task_always_ends() -> None:
    control = TaskControl()
    control.attach()
    version, _ = control.take_turn()
    pause = control.pause()
    assert not control.try_finish(control.version)
    assert control.resume(pause)
    assert not control.try_finish(version)  # the pause made the old plan obsolete
    control.stop()
    assert control.try_finish(version)


# --- the agent -------------------------------------------------------------------------------------------------------


class ResumingWatch(CalmWatch):
    """A guard that, while the task waits paused, records it and lets ``on_wait`` decide how to go on."""

    def __init__(self, control: TaskControl, on_wait, events: list[str]) -> None:
        super().__init__()
        self.control, self.on_wait, self.events = control, on_wait, events

    def check_running(self) -> None:
        super().check_running()
        if self.control.pause_state is not None:
            self.events.append("waited")
            self.on_wait(self.control)


def test_a_paused_task_waits_between_steps_and_goes_on_after_continue() -> None:
    control = TaskControl()
    events: list[str] = []
    state = {"paused": False}

    def pause_once() -> None:
        if not state["paused"]:
            state["paused"] = True
            control.pause()
            events.append("paused")

    class Planner(ControlPlanner):
        def next_action(self, situation, *, check=None):
            events.append("planned")
            return super().next_action(situation, check=check)

    planner = Planner(click(1), click(2), DONE)
    hands = HearingHands(during=pause_once)
    watch = ResumingWatch(control, lambda c: c.resume(c.pause_state), events)
    result = Agent(planner, hands, watch, control=control).run("write to Anna")
    assert result.end == "done" and len(hands.performed) == 2
    assert events[:4] == ["planned", "paused", "waited", "planned"]


def test_an_overflow_waits_for_the_restatement_and_only_the_restatement_is_applied() -> None:
    control = TaskControl(capacity=1)
    events: list[str] = []
    state = {"sent": False}

    def pile_up() -> None:
        if not state["sent"]:
            state["sent"] = True
            assert control.change(ONE)
            assert not control.change(TWO)

    planner = ControlPlanner(click(1), click(2), DONE)
    hands = HearingHands(during=pile_up)
    watch = ResumingWatch(control, lambda c: c.resolve_overflow(RESTATED), events)
    result = Agent(planner, hands, watch, control=control).run("write to Anna")
    assert result.end == "done" and "waited" in events
    assert hands.heard == [RESTATED.said]
    assert planner.situations[1].goal == RESTATED.goal


# --- the app ---------------------------------------------------------------------------------------------------------


def test_the_app_pauses_and_asks_to_restate_when_corrections_pile_up() -> None:
    app, stops, submitted, shown = _app()
    said_aloud: list[str] = []
    app._say = said_aloud.append  # type: ignore[method-assign]
    app._control = TaskControl(capacity=1)
    app._control.attach()
    pending = app._pending
    app._request("no, don't send it")
    app._request("no, also add a subject")
    assert said_aloud == [RESTATE] and shown[-1].mode == "waiting" and shown[-1].detail == RESTATE
    assert stops == [] and submitted == [] and pending.answer is False
    app._request("finish the draft to Anna")
    assert not app._control.overflowed and stops == [] and submitted == []
    _version, changes = app._control.take_turn()
    assert len(changes) == 1 and changes[0].text == "finish the draft to Anna"
    # The restatement is read against everything said before it, including "don't send it".
    assert changes[0].constraints is not None and changes[0].constraints.denied == {"send"}
    assert app._earlier.constraints == changes[0].constraints


def test_words_after_an_overflow_of_a_task_that_ended_are_handled_as_before() -> None:
    app, _stops, _submitted, _shown = _app()
    app._say = lambda _text: None  # type: ignore[method-assign]
    app._control = TaskControl(capacity=1)
    app._control.attach()
    app._request("no, don't send it")
    app._request("no, also add a subject")
    app._control.stop()
    app._request("finish the draft to Anna")
    assert len(app.session.queue) == 1
