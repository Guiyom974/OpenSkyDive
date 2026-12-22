"""Regression tests for the small fixes of the third expert review (R01), each proven against the old behaviour."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from openskydive import schedule
from openskydive.agent import MAX_STEPS, Agent, Result, RunState
from openskydive.chat import chat
from openskydive.desktop import EffectStatus, Outcome
from openskydive.inbox import Change, TaskControl
from openskydive.reminders import Reminders
from openskydive.tools import Call
from test_agent import DONE, FAILED, CalmWatch, PretendHands, ScriptedPlanner

SSE = (
    'data: {"choices":[{"delta":{"content":"Hel"}}]}\n\n'
    'data: {"choices":[{"delta":{"content":"lo"}}]}\n\n'
    "data: [DONE]\n\n"
)


def _stream_client(requests: list[httpx.Request]) -> httpx.Client:
    def serve(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=SSE.encode("utf-8"))

    return httpx.Client(base_url="http://127.0.0.1", transport=httpx.MockTransport(serve))


class _Obsolete(RuntimeError):
    """Raised by a check whose request no longer applies."""


def test_an_obsolete_request_is_not_sent_to_the_model() -> None:
    requests: list[httpx.Request] = []

    def obsolete() -> None:
        raise _Obsolete

    with _stream_client(requests) as client, pytest.raises(_Obsolete):
        chat(client, {"messages": []}, check=obsolete)
    assert requests == []


def test_a_reply_that_became_obsolete_after_its_last_piece_is_not_returned() -> None:
    requests: list[httpx.Request] = []
    calls = {"n": 0}

    def ends_after_the_pieces() -> None:
        # One check before the request, one per piece (two), then the final one fails.
        calls["n"] += 1
        if calls["n"] == 4:
            raise _Obsolete

    with _stream_client(requests) as client, pytest.raises(_Obsolete):
        chat(client, {"messages": []}, check=ends_after_the_pieces)
    assert len(requests) == 1


def test_a_failed_quick_command_stays_in_the_steps_before_the_planner_goes_on() -> None:
    hands = PretendHands(FAILED)
    planner = ScriptedPlanner(DONE)
    result = Agent(planner, hands, CalmWatch()).run("open paint")
    assert hands.performed[0].tool == "open_app"
    assert result.steps and result.steps[0].call.tool == "open_app"
    assert result.steps[0].outcome.status == "failed"
    # The planner was asked after the failed attempt and planned from a fresh look.
    assert planner.situations


class _Learner:
    """Just enough of a learner for a replay that must hand over at once."""

    def __init__(self) -> None:
        self.handed: list[tuple[int, str]] = []

    def handed_over(self, _way: object, number: int, why: str) -> None:
        self.handed.append((number, why))


def test_a_replay_never_goes_past_the_step_budget() -> None:
    hands = PretendHands()
    agent = Agent(ScriptedPlanner(DONE), hands, CalmWatch())
    seen = hands.observe("goal")
    full = [SimpleNamespace() for _ in range(MAX_STEPS)]
    learner = _Learner()
    way = SimpleNamespace(steps=(SimpleNamespace(),))
    history: list[str] = []
    state = RunState(goal="goal", steps=full, history=history, seen=seen, learner=learner, way=way)  # type: ignore[arg-type]
    _seen, finished, result = agent._replay(state)
    assert (finished, result) == (0.0, None)
    assert learner.handed == [(1, "the step budget is used up")]
    assert hands.performed == []


class _BrokenPlanner:
    """A planner with a bug: every plan raises an error that the loop does not handle."""

    def next_action(self, _situation: object, **_kwargs: object) -> Call:
        raise RuntimeError("bug")


def test_an_unexpected_error_still_closes_the_task_to_corrections() -> None:
    control = TaskControl()
    agent = Agent(_BrokenPlanner(), PretendHands(), CalmWatch(), control=control)
    with pytest.raises(RuntimeError):
        agent.run("save the file")
    assert not control.change(Change("other", "other", "other"))


def _reminder_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, locked: list[bool]):
    from openskydive.app import App

    monkeypatch.setattr(schedule, "is_locked", lambda: locked[0])
    app = object.__new__(App)
    app._reminders = Reminders(tmp_path / "reminders.json")
    app._alert = None
    app._reminders_started = False
    app._reminders_since = dt.datetime.now().astimezone()
    app._closing = False
    app._running = 0
    app._pending = None
    app._agents = SimpleNamespace(host=SimpleNamespace(working=False))
    news: list[str] = []
    said: list[str] = []
    app._show = lambda *_a, **_k: None  # type: ignore[method-assign]
    app._say = said.append  # type: ignore[method-assign]
    app._news = news.append  # type: ignore[method-assign]
    return app, news, said


def test_missed_reminders_are_not_read_out_while_the_computer_is_locked_at_startup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = [True]
    app, news, said = _reminder_app(tmp_path, monkeypatch, locked)
    app._reminders.handle("timer 1 minute", dt.datetime.now().astimezone() - dt.timedelta(hours=2))
    app._check_reminders()
    assert news == [] and said == []
    locked[0] = False
    app._check_reminders()
    assert news == ["You missed 1 reminder: timer."]


def test_a_reminder_due_after_startup_is_not_reported_as_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    locked = [True]
    app, news, said = _reminder_app(tmp_path, monkeypatch, locked)
    app._reminders_since = dt.datetime.now().astimezone() - dt.timedelta(minutes=10)
    # Due five minutes ago: after the app started, so an ordinary alert, not a "missed" one.
    app._reminders.handle("Remind me in 1 minute to stretch", dt.datetime.now().astimezone() - dt.timedelta(minutes=6))
    locked[0] = False
    app._check_reminders()
    assert news == []
    assert said == ["Reminder: stretch"]


def _scheduled_app(*, running: int):
    from openskydive.app import App, OpenQuestion
    from openskydive.steering import Earlier

    app = object.__new__(App)
    app._closing = False
    app._running = running
    app._pending = None
    app._agents = SimpleNamespace(host=SimpleNamespace(working=False))
    queued: list[object] = []
    app.session = SimpleNamespace(queue=SimpleNamespace(add=lambda item: queued.append(item) or True))
    app._update_queue = lambda: None  # type: ignore[method-assign]
    requests: list[str] = []
    app._request = lambda text, hear_ms=0.0: requests.append(text)  # type: ignore[method-assign]
    app._earlier = Earlier("old", "old", "stopped")
    app._open_question = OpenQuestion(app._earlier, "q", 0.0)
    return app, queued, requests


def test_an_approved_schedule_is_never_read_as_a_correction_of_a_running_task() -> None:
    app, queued, requests = _scheduled_app(running=1)
    app._start_scheduled("check the prices")
    assert requests == []
    assert [item.text for item in queued] == ["check the prices"]


def test_an_approved_schedule_starts_on_its_own_when_nothing_runs() -> None:
    app, queued, requests = _scheduled_app(running=0)
    app._start_scheduled("check the prices")
    assert requests == ["check the prices"]
    assert queued == []
    assert app._open_question is None and app._earlier is None


@pytest.mark.parametrize("ends_with_error", [False, True])
def test_every_way_out_of_a_request_leaves_no_request_scoped_state(
    monkeypatch: pytest.MonkeyPatch, ends_with_error: bool
) -> None:
    from openskydive.agent import Result
    from openskydive.session import Session

    session = object.__new__(Session)
    session.guard = SimpleNamespace(clear_stop=lambda _n: None, check_running=lambda: None)
    seen: dict[str, object] = {}

    def body(*_args: object) -> Result:
        # While the request runs, its origin, language and control are set...
        seen.update(origin=session._request_origin, lang=session._request_lang, control=session._control)
        session.background_active = True
        if ends_with_error:
            raise RuntimeError("bug")
        return Result("done", "Background mode is on.")

    monkeypatch.setattr(session, "_run_task_body", body)
    control = TaskControl()
    if ends_with_error:
        with pytest.raises(RuntimeError):
            session.run_task("x", None, origin="mcp:agent", lang="fr", control=control)  # type: ignore[arg-type]
    else:
        assert session.run_task("x", None, origin="mcp:agent", lang="fr", control=control).end == "done"  # type: ignore[arg-type]
    assert seen == {"origin": "mcp:agent", "lang": "fr", "control": control}
    # ...and none of it outlives the request.
    assert session._request_origin == "" and session._request_lang == ""
    assert session._control is None and session.background_active is False
    assert session._request_said == "" and session._request_constraints is None


def test_the_relay_runs_its_calls_through_a_real_slot() -> None:
    from openskydive.app import _Relay

    assert not isinstance(_Relay.__dict__["_run"], staticmethod)


def test_the_quick_command_call_is_unchanged_by_the_fix() -> None:
    # The quick path still returns at once when the command works.
    hands = PretendHands(Outcome("ok", "opened", effect=EffectStatus.OBSERVED))
    result = Agent(ScriptedPlanner(Call("fail", {"message": "unused"})), hands, CalmWatch()).run("open paint")
    assert result.end == "done" and len(result.steps) == 1


def test_a_nested_agent_leaves_the_parent_task_control_open_for_corrections() -> None:
    """R11: only the root steerable agent closes the control; a nested part (macro, workflow, routine) does not."""
    correction = Change(goal="also add a title", said="also add a title", text="also add a title")
    hands = PretendHands()
    seen = hands.observe("goal")
    done = Result("done", "ok", [])

    nested_control = TaskControl()
    nested_control.attach()
    nested = Agent(ScriptedPlanner(DONE), hands, CalmWatch(), control=nested_control, steerable=False)
    state = RunState(goal="goal", steps=[], history=[], seen=seen, version=nested_control.version)
    assert nested._settled(state, done) is done
    assert nested_control.change(correction), "a nested agent closed the parent task's control"

    root_control = TaskControl()
    root_control.attach()
    root = Agent(ScriptedPlanner(DONE), hands, CalmWatch(), control=root_control)
    state = RunState(goal="goal", steps=[], history=[], seen=seen, version=root_control.version)
    assert root._settled(state, done) is done
    assert not root_control.change(correction), "the root agent did not close its own control"
