"""Round 3, R04: one immutable envelope per request, no stale progress, and stops that reach only the task they mean.

Also the restrictions on their way through the app and the session: a queued, restarted, answered, routine, macro or
previewed request never loses them, and a phone's words never become the owner's. Fakes only: no model, window,
microphone or network is used.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from conftest import element, window, work_request
from openskydive import modes
from openskydive.agent import Result
from openskydive.config import Config
from openskydive.guard import Stopped
from openskydive.inbox import Change, TaskControl
from openskydive.limits import Constraints
from openskydive.policy import Policy, Tier
from openskydive.session import QueuedRequest, Session
from test_agent import ScriptedPlanner
from test_modes import Board, acting_desktop, bare_session, click, done, still_desktop
from test_task_control import _app

OUTLOOK = window("Inbox - Outlook", "outlook.exe")
SEND = element("Button", "Send")
NO_SEND = Constraints(frozenset({"send"}))
MAY_SEND = Constraints(lifted=frozenset({"send"}))


def _idle_app():
    """Return the bare app of the task control tests with nothing running, and what it submitted and showed."""
    app, stops, submitted, shown = _app()
    app._running = 0
    app._earlier = app._pending = None
    app._update_badge = lambda: None  # type: ignore[method-assign]
    app._say = lambda _text: None  # type: ignore[method-assign]
    app._start_listen_window = lambda: None  # type: ignore[method-assign]
    app._clear_overlays = lambda: None  # type: ignore[method-assign]
    app.border = SimpleNamespace(hide=lambda: None)  # type: ignore[assignment]
    app.bar = SimpleNamespace(hide=lambda: None)  # type: ignore[assignment]
    app._active_talk_key = lambda: "f9"  # type: ignore[method-assign]
    app._mouth = None
    app._ready = True
    app._unheard = []
    app._closing = False
    return app, stops, submitted, shown


def _requests(submitted: list[tuple]) -> list:
    """Return the envelopes given to the task worker, in order."""
    return [args[1] for args, _kwargs in submitted]


# --- the envelope ----------------------------------------------------------------------------------------------------


def test_the_envelope_holds_the_whole_request_and_cannot_be_changed() -> None:
    app, _stops, submitted, _shown = _idle_app()
    app.guard.stops = 3
    app._request("write to Anna, draft only", hear_ms=120.0)
    (request,) = _requests(submitted)
    assert (request.goal, request.said, request.origin, request.hear_ms) == (
        "write to Anna, draft only",
        "write to Anna, draft only",
        "",
        120.0,
    )
    assert request.stops_before == 3 and request.constraints.denied == {"send"}
    assert app._active_request is request and app._control is request.control
    with pytest.raises(dataclasses.FrozenInstanceError):
        request.goal = "other"


def test_the_worker_gives_the_session_what_the_envelope_holds() -> None:
    app, _stops, submitted, _shown = _idle_app()
    app._request("write to Anna, draft only", hear_ms=120.0)
    (request,) = _requests(submitted)
    app._language = "fr"  # another request changed the language of the bar meanwhile
    got: dict[str, object] = {}

    def run_task(goal: str, *args: object, **kwargs: object) -> Result:
        got.update(goal=goal, said=args[3], stops=args[4], **kwargs)
        return Result("done", "Done.")

    app.session.run_task = run_task
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=lambda _call: None))
    app._work(request)
    assert got["said"] == request.said and got["stops"] == request.stops_before and got["lang"] == ""
    assert got["control"] is request.control and got["constraints"] is request.constraints


# --- what an older task still reports --------------------------------------------------------------------------------


def _reporting_app(during: Callable[[object, object], None]):
    """Run one request whose plan is reported, then ``during(app, request)``, then deliver the callbacks."""
    app, _stops, submitted, shown = _idle_app()
    app._request("open the budget")
    (request,) = _requests(submitted)
    waiting: list[Callable[[], None]] = []

    def run_task(_goal: str, _ui: object, stepped, plan, *_args: object, **_kwargs: object) -> Result:
        plan("Clicking Budget")
        stepped(None)
        return Result("done", "Done.")

    app.session.run_task = run_task
    app._relay = SimpleNamespace(soon=SimpleNamespace(emit=waiting.append))
    app._work(request)
    during(app, request)
    shown.clear()
    for call in waiting[:-1]:  # the last one ends the task
        call()
    return [display.detail for display in shown]


def test_progress_of_the_current_task_is_shown() -> None:
    assert _reporting_app(lambda _app, _request: None) == ["Clicking Budget", "Checking the result"]


def test_progress_of_a_replaced_task_is_not_shown() -> None:
    def replace(app, _request) -> None:
        app._active_request = work_request("another task")

    assert _reporting_app(replace) == []


def test_progress_from_before_a_correction_is_not_shown() -> None:
    def correct(_app, request) -> None:
        request.control.attach()
        assert request.control.change(Change("new goal", "new goal", "no, the other one"))

    assert _reporting_app(correct) == []


def test_nothing_is_shown_while_the_app_closes() -> None:
    def close(app, _request) -> None:
        app._closing = True

    assert _reporting_app(close) == []


# --- stops -----------------------------------------------------------------------------------------------------------


def _finishing_app():
    """Return the app with one task running and one request in the queue."""
    app, stops, submitted, _shown = _idle_app()
    app._request("open the budget")
    app.session.queue.add(QueuedRequest("open Paint", "open Paint"))
    events: list[tuple[str, float]] = []
    app.guard.next_event = lambda: events.pop(0) if events else None
    app.session.lookout = SimpleNamespace(stop=lambda: 0)
    app._recording = False
    return app, submitted, events


def _press_stop(app, events: list[tuple[str, float]]) -> None:
    """Do what the guard does when the owner presses Esc twice: count the stop and leave an event."""
    app.guard.stops += 1
    events.append(("stop", 0.0))


def test_a_stop_just_before_the_end_of_a_task_does_not_start_the_next_one() -> None:
    app, submitted, events = _finishing_app()
    (request,) = _requests(submitted)
    _press_stop(app, events)
    app._finished(request, Result("done", "Done."))  # the task ended before it noticed the stop
    assert len(submitted) == 1 and app._running == 0
    app._pump()
    assert len(app.session.queue) == 0 and len(submitted) == 1


def test_a_stop_that_was_handled_does_not_hold_up_what_was_asked_after_it() -> None:
    app, submitted, events = _finishing_app()
    (request,) = _requests(submitted)
    _press_stop(app, events)
    app._pump()
    assert len(app.session.queue) == 0
    app.session.queue.add(QueuedRequest("open Excel", "open Excel"))
    app._finished(request, Result("done", "Done."))
    assert [r.goal for r in _requests(submitted)] == ["open the budget", "open Excel"]


def test_a_stop_that_keeps_the_queue_does_not_hold_it_up() -> None:
    app, submitted, events = _finishing_app()
    (request,) = _requests(submitted)
    app._keep_queue_on_stop = 1  # a coding agent stopped its own call
    _press_stop(app, events)
    app._finished(request, Result("done", "Done."))
    assert [r.goal for r in _requests(submitted)] == ["open the budget", "open Paint"]


def test_a_stop_wakes_and_ends_the_task_it_was_meant_for_only() -> None:
    app, submitted, events = _finishing_app()
    (first,) = _requests(submitted)
    _press_stop(app, events)
    # The next request was made after the stop, whose event is handled late.
    app._submit_work("scroll down", "scroll down", "scroll down", "")
    second = _requests(submitted)[-1]
    app._pump()
    second.control.take_turn()  # not stopped
    assert first.control is not second.control
    _press_stop(app, events)
    app._pump()
    with pytest.raises(Stopped):
        second.control.take_turn()


def test_a_restart_stops_the_old_task_and_not_the_new_one() -> None:
    app, stops, submitted, _shown = _idle_app()
    app._request("write to Anna and send it")
    # The control is not attached (a macro, a routine or a quick command runs), so the correction restarts the task.
    app._request("no, don't send it")
    old, new = _requests(submitted)
    assert stops == [1] and app._running == 2
    with pytest.raises(Stopped):
        old.control.take_turn()
    new.control.take_turn()
    assert new.constraints.denied == {"send"} and "don't send it" in new.goal
    app._finished(old, Result("stopped", "Stopped"))
    assert app._active_request is new and app._earlier.state == "running"


# --- the phone -------------------------------------------------------------------------------------------------------


def _phone_app():
    """Return the app while a task runs that a phone asked for."""
    app, stops, submitted, _shown = _idle_app()
    app._relay = SimpleNamespace(now=SimpleNamespace(emit=lambda call: call()))
    app._submit_remote("send the report to Bob", "", "remote:device")
    return app, stops, submitted


def test_a_phones_words_never_become_the_owners_through_a_correction() -> None:
    app, stops, submitted = _phone_app()
    assert app._control is None and app._earlier.said == ""
    app._request("no, also add a title")
    phone, own = _requests(submitted)
    assert stops == [1] and phone.origin == "remote:device" and own.origin == ""
    # A task the phone started is not the basis of the owner's steering (round 3, R10, its 5.2): the owner's own
    # words stand alone and the phone's words are nowhere in them.
    assert own.said == "no, also add a title" and own.goal == "no, also add a title"
    assert "send the report to Bob" not in own.goal
    assert not Policy(own.said, constraints=own.constraints).user_named("Send")


def test_a_phones_words_never_become_the_owners_through_an_answer() -> None:
    app, _stops, submitted = _phone_app()
    (phone,) = _requests(submitted)
    app._finished(phone, Result("ask", "Which report?"))
    app._request("the last one")
    assert _requests(submitted)[-1].said == "the last one"


# --- restrictions on their way ---------------------------------------------------------------------------------------


def test_an_answer_keeps_what_the_request_restricted_and_what_a_correction_lifted() -> None:
    app, _stops, submitted, _shown = _idle_app()
    app._request("write to Anna, draft only")
    (first,) = _requests(submitted)
    app._finished(first, Result("ask", "Which Anna?"))
    app._request("the one from work")
    assert _requests(submitted)[-1].constraints.denied == {"send"}

    app, _stops, submitted, _shown = _idle_app()
    app._request("write to Anna, draft only")
    (first,) = _requests(submitted)
    first.control.attach()
    app._request("actually, send it")
    app._finished(first, Result("ask", "Which Anna?"))
    app._request("the one from work")
    answer = _requests(submitted)[-1]
    assert answer.constraints.denied == frozenset() and "send it" in answer.said


def test_a_queued_request_has_its_own_restrictions_only() -> None:
    app, _stops, submitted, _shown = _idle_app()
    app._request("write to Anna, draft only")
    app.session.queue.add(QueuedRequest("open Paint", "open Paint"))
    app._finished(_requests(submitted)[0], Result("done", "Done."))
    assert _requests(submitted)[-1].constraints.denied == frozenset()


def test_the_stricter_restriction_wins_when_two_are_combined() -> None:
    unresolved = Constraints().update("buy it unless it is over 50 euros")
    both = NO_SEND.combined(MAY_SEND).combined(unresolved)
    assert both.denied == {"send"} and both.lifted == frozenset()
    assert both.unresolved == {"buy"} and both.condition("buy") == unresolved.condition("buy")
    lifted = Constraints(lifted=frozenset({"buy"})).combined(unresolved)
    assert lifted.unresolved == {"buy"} and lifted.lifted == frozenset()
    denied = unresolved.combined(Constraints(frozenset({"buy"})))
    assert denied.denied == {"buy"} and denied.unresolved == frozenset() and denied.conditions == ()


def _session_with(said: str, constraints: Constraints | None = None, control: TaskControl | None = None) -> Session:
    """Return a session in the middle of carrying out ``said``."""
    session = object.__new__(Session)
    session.config = Config()
    session._request_said = said
    session._request_constraints = constraints if constraints is not None else Constraints().update(said)
    session._control = control
    return session


def test_a_part_of_a_request_can_add_a_restriction_but_never_lift_one() -> None:
    session = _session_with("run my routine but don't send anything")
    assert session.policy("send the report to Anna").click(SEND, OUTLOOK).tier is Tier.REFUSE
    assert session.policy("write to Anna, don't delete anything").limits == {"send", "delete"}
    assert session.policy("run the macro", approved='Click "Send"').limits == {"send"}


def test_the_requests_own_words_are_not_read_again_after_a_correction_lifted_a_rule() -> None:
    session = _session_with("write to Anna, draft only", MAY_SEND)
    assert session.policy("write to Anna, draft only").click(SEND, OUTLOOK).tier is Tier.ASK_STRICT


def test_a_part_that_starts_after_a_correction_follows_the_correction() -> None:
    control = TaskControl()
    control.attach()
    session = _session_with("run my routine", control=control)
    assert session.policy("send the report").limits == frozenset()
    assert control.change(Change("run my routine", "run my routine", "don't send it", NO_SEND))
    assert session.policy("send the report").limits == {"send"}


def test_go_ahead_keeps_the_restrictions_of_the_previewed_request(monkeypatch: pytest.MonkeyPatch) -> None:
    ui = Board()
    policies: list[Policy] = []
    desks = iter([still_desktop(monkeypatch, ui=ui)[0], acting_desktop(monkeypatch, "save the file", ui, [])])

    def make_desk(policy: Policy, _interface: object):
        policies.append(policy)
        return next(desks)

    session = bare_session(ScriptedPlanner(click(1), done("Saved.")), make_desk)
    session.run_task("Show me first how you would save the file", ui, constraints=NO_SEND)
    assert session.preview is not None and session.preview.constraints is not None
    assert session.run_task("go ahead", ui).message != modes.NO_PREVIEW
    assert [policy.limits for policy in policies] == [{"send"}, {"send"}]
