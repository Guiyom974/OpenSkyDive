"""Round 3, R05: a question ends once, in one way, and counts only for the request it was asked for.

Fakes only: a pretend bar, guard and desktop; no model, window or microphone is used. Threads are synchronised with
events, never with sleeps.
"""

from __future__ import annotations

import contextlib
import threading
import time
from collections.abc import Callable
from types import SimpleNamespace

import pytest

from openskydive import agent as agent_module
from openskydive import app as app_module
from openskydive.agent import UNANSWERED, Agent, Result, RunState
from openskydive.app import App, _Pending
from openskydive.approval import QuestionExpired, Resolution
from openskydive.config import Config
from openskydive.desktop import NO_ANSWER, Desktop, EffectStatus, Outcome, Question
from openskydive.guard import Stopped
from openskydive.history import describe_entry
from openskydive.inbox import PlanSuperseded, TaskControl
from openskydive.policy import Policy, Tier, Verdict
from openskydive.session import Session, _Recorded
from openskydive.waiver import Waiver
from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner, click
from test_task_control import CHANGE, ControlPlanner, HearingHands, agent_with


def _question(check: Callable[[], None] | None = None, *, strict: bool = False) -> Question:
    """Return an ordinary question, tied to ``check``."""
    return Question("Click it?", "nothing says what this does", strict, check=check)


def _changed() -> None:
    """Say, as a check does, that the owner changed the request."""
    raise PlanSuperseded


def _halted() -> None:
    """Say, as a check does, that the task was stopped."""
    raise Stopped("stopped")


# --- one end ---------------------------------------------------------------------------------------------------------


def test_the_first_end_counts_and_nothing_replaces_it() -> None:
    pending = _Pending(_question())
    assert pending.resolution is None and pending.answer is None
    assert pending.settle(Resolution.WITHDRAWN)
    assert not pending.settle(Resolution.APPROVED) and not pending.settle(Resolution.DECLINED)
    assert pending.resolution is Resolution.WITHDRAWN and pending.answer is False


def test_only_one_of_many_answers_at_once_ends_the_question() -> None:
    for _ in range(50):
        pending, barrier, won = _Pending(_question()), threading.Barrier(4), []

        def answer(
            how: Resolution, pending: _Pending = pending, barrier: threading.Barrier = barrier, won: list = won
        ) -> None:
            barrier.wait()
            if pending.settle(how):
                won.append(how)

        ends = (Resolution.APPROVED, Resolution.DECLINED, Resolution.WITHDRAWN, Resolution.STOPPED)
        threads = [threading.Thread(target=answer, args=(how,)) for how in ends]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert len(won) == 1 and pending.resolution is won[0]


@pytest.mark.parametrize(("check", "ended"), [(_changed, Resolution.WITHDRAWN), (_halted, Resolution.STOPPED)])
def test_a_yes_to_an_outdated_question_is_no_yes(check: Callable[[], None], ended: Resolution) -> None:
    pending = _Pending(_question(check))
    assert pending.settle(Resolution.APPROVED)
    assert pending.resolution is ended and pending.answer is False


def test_nothing_can_approve_a_question_before_the_bar_shows_it() -> None:
    app = object.__new__(App)
    app._pending = _Pending(_question())
    app._say = lambda _text: None  # type: ignore[method-assign]
    app._reply("yes", time.perf_counter() + 60.0)
    assert app._pending.answer is None and not app._is_armed()


# --- the app ---------------------------------------------------------------------------------------------------------


def _asking_app(then: Callable[[App], None] | None = None) -> App:
    """Return an app whose bar shows a question at once and then does ``then``."""
    app = object.__new__(App)
    app.config = Config()
    app._confirm_lock = threading.Lock()
    app._closing = False
    app._pending = None
    app._targets = ()
    app._remote = None
    app.guard = SimpleNamespace(set_prompt_open=lambda _on: None, stops=0)  # type: ignore[assignment]
    app.bar = SimpleNamespace(arm=lambda _on: None, show_display=lambda *_a, **_k: None)  # type: ignore[assignment]
    app._hide_timer = SimpleNamespace(stop=lambda: None)  # type: ignore[assignment]
    app._display = None  # type: ignore[assignment]
    app._working_monitor = lambda: None  # type: ignore[assignment, method-assign, return-value]
    app._keep_clear = lambda: None  # type: ignore[method-assign]
    app._show = lambda *_a, **_k: None  # type: ignore[method-assign]
    # Said right after the question is shown, which makes it the moment when something can happen to it.
    app._say = lambda _text: then(app) if then is not None else None  # type: ignore[method-assign]
    app._relay = SimpleNamespace(now=SimpleNamespace(emit=lambda call: call()))  # type: ignore[assignment]
    return app


def _settle(how: Resolution) -> Callable[[App], None]:
    """Return what ends the open question in the way ``how``."""

    def end(app: App) -> None:
        assert app._pending is not None
        app._pending.settle(how)

    return end


def _press_stop(app: App) -> None:
    app.guard.stops += 1  # type: ignore[misc]


def _close(app: App) -> None:
    app._closing = True


def test_only_a_yes_and_a_no_are_answers() -> None:
    assert _asking_app(_settle(Resolution.APPROVED)).confirm(_question()) is True
    app = _asking_app(_settle(Resolution.DECLINED))
    assert app.confirm(_question()) is False and app._pending is None


@pytest.mark.parametrize("event", [_press_stop, _close, _settle(Resolution.STOPPED)])
def test_a_stop_while_a_question_is_open_is_not_a_no(event: Callable[[App], None]) -> None:
    with pytest.raises(Stopped):
        _asking_app(event).confirm(_question())


def test_a_question_that_nobody_answers_is_not_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app_module, "CONFIRM_S", 0.01)
    with pytest.raises(QuestionExpired):
        _asking_app().confirm(_question())


def test_a_change_of_the_request_withdraws_its_question() -> None:
    state = {"changed": False}

    def check() -> None:
        if state["changed"]:
            raise PlanSuperseded

    app = _asking_app(lambda _app: state.update(changed=True))
    with pytest.raises(PlanSuperseded):
        app.confirm(_question(check))
    assert app._pending is None


def test_an_outdated_question_is_never_shown() -> None:
    shown: list[object] = []
    app = _asking_app()
    app.bar.show_display = lambda *args, **_kw: shown.append(args)  # type: ignore[method-assign]
    with pytest.raises(PlanSuperseded):
        app.confirm(_question(_changed))
    assert shown == []


def test_a_question_that_waits_for_another_one_still_notices_a_change() -> None:
    app = _asking_app()
    app._confirm_lock.acquire()
    with pytest.raises(PlanSuperseded):
        app.confirm(_question(_changed))
    app._confirm_lock.release()


def test_a_stop_while_a_question_waits_for_its_turn_ends_it_too() -> None:
    app = _asking_app(_settle(Resolution.APPROVED))

    class StoppedWhileWaiting:
        """A lock that becomes free just after the owner stopped everything."""

        def acquire(self, timeout: float) -> bool:
            assert timeout > 0
            _press_stop(app)
            return True

        def release(self) -> None: ...

    app._confirm_lock = StoppedWhileWaiting()  # type: ignore[assignment]
    with pytest.raises(Stopped):
        app.confirm(_question())


def test_outside_a_task_everything_but_a_yes_leaves_things_as_they_are(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _asking_app(_settle(Resolution.APPROVED))._agreed(_question())
    for how in (Resolution.DECLINED, Resolution.WITHDRAWN, Resolution.STOPPED, Resolution.EXPIRED):
        assert not _asking_app(_settle(how))._agreed(_question())


def test_whatever_the_phone_sends_it_can_only_decline() -> None:
    offered: list[Callable[[bool], None]] = []

    def offer(_question: Question, *, origin: str, settle: Callable[[bool], None]) -> str:
        assert origin == "remote:phone"
        offered.append(settle)
        return "id"

    app = _asking_app(lambda _app: offered[0](True))
    app.session = SimpleNamespace(_request_origin="remote:phone")  # type: ignore[assignment]
    app._remote = SimpleNamespace(offer_question=offer, clear_question=lambda _id: None)
    assert app.confirm(_question()) is False


def test_a_correction_withdraws_only_a_question_of_its_task() -> None:
    app = _asking_app()
    app._pending = schedule = _Pending(Question('Run "backup" now?', "it is scheduled", True))
    app._invalidate_question()
    assert schedule.resolution is None
    app._pending = own = _Pending(_question(lambda: None))
    app._invalidate_question()
    assert own.resolution is Resolution.WITHDRAWN


# --- the desktop -----------------------------------------------------------------------------------------------------


class Asker:
    """An interface that answers every question with ``answer``, which may do or raise something."""

    def __init__(self, answer: Callable[[], bool]) -> None:
        self.asked: list[Question] = []
        self._answer = answer

    def confirm(self, question: Question) -> bool:
        self.asked.append(question)
        return self._answer()

    def highlight(self, *_args: object) -> None: ...
    def waiting(self, why: str = "") -> None: ...
    def resumed(self) -> None: ...
    def annotate(self, *_args: object) -> None: ...
    def clear_annotations(self) -> None: ...
    def show_numbers(self, *_args: object) -> None: ...
    def point(self, *_args: object) -> float:
        return 0.0


ASKED = Verdict(Tier.ASK, "nothing says what this does", "Click it?", ("click", 1, "Button"))


def _expire() -> bool:
    raise QuestionExpired


def test_an_unanswered_question_is_told_as_unanswered_and_grants_nothing() -> None:
    desk = Desktop(None, None, Policy(""), Asker(_expire), [])  # type: ignore[arg-type]
    outcome = desk._approve(ASKED)
    assert outcome is not None and (outcome.status, outcome.text) == ("declined", NO_ANSWER)
    assert desk._policy._grants == set()


def test_a_yes_does_not_carry_over_to_a_changed_request() -> None:
    control = TaskControl()
    control.attach()
    version = control.version
    asker = Asker(lambda: control.change(CHANGE))  # says yes, and the request changes in the same moment
    desk = Desktop(None, None, Policy(""), asker, [])  # type: ignore[arg-type]
    desk.begin_turn(lambda: control.check(version))
    with pytest.raises(PlanSuperseded):
        desk._approve(ASKED)
    assert asker.asked[0].check is not None and desk._policy._grants == set()


def test_a_step_that_needs_no_question_is_not_carried_out_for_a_changed_request() -> None:
    desk = Desktop(None, None, Policy(""), Asker(lambda: True), [])  # type: ignore[arg-type]
    allowed = Verdict(Tier.RUN)
    assert desk._approve(allowed) is None
    desk.begin_turn(_changed)
    with pytest.raises(PlanSuperseded):
        desk._approve(allowed)
    desk.begin_turn(None)
    assert desk._approve(allowed) is None


# --- what is recorded ------------------------------------------------------------------------------------------------


class Log:
    """The step log, kept in memory."""

    def __init__(self) -> None:
        self.entries: list[tuple[bool, bool, str]] = []

    def confirmation(
        self, _strict: bool, approved: bool, *, waived: bool = False, question: str = "", ended: str = ""
    ) -> None:
        assert question
        self.entries.append((approved, waived, ended))


def test_the_pause_of_confirmations_never_approves_an_outdated_step() -> None:
    waiver, log = Waiver(), Log()
    waiver.start(60)
    recorded = _Recorded(Asker(lambda: True), log, waiver)  # type: ignore[arg-type]
    assert recorded.confirm(_question(lambda: None))
    with pytest.raises(PlanSuperseded):
        recorded.confirm(_question(_changed))
    assert log.entries == [(True, True, "")]


@pytest.mark.parametrize(
    ("error", "ended"), [(QuestionExpired(), "expired"), (PlanSuperseded(), "withdrawn"), (Stopped("x"), "stopped")]
)
def test_how_a_question_ended_without_an_answer_is_recorded_and_passed_on(error: Exception, ended: str) -> None:
    def end() -> bool:
        raise error

    log = Log()
    with pytest.raises(type(error)):
        _Recorded(Asker(end), log).confirm(_question())  # type: ignore[arg-type]
    assert log.entries == [(False, False, ended)]


def test_the_history_does_not_say_no_for_a_question_without_an_answer() -> None:
    entry = {"event": "confirm", "approved": False, "question": "Click it?"}
    assert describe_entry(entry) == "Asked: Click it? You said no"
    assert describe_entry({**entry, "ended": "expired"}) == "Asked: Click it? Nobody answered in time"
    assert describe_entry({**entry, "ended": "withdrawn"}, "fr").endswith("car vous avez changé la demande")
    assert describe_entry({"event": "confirm", "approved": False, "ended": "stopped"}) == "Stopped before an answer"


# --- the agent and the session ---------------------------------------------------------------------------------------


def test_a_real_no_stays_a_no_even_when_a_correction_follows_at_once() -> None:
    control = TaskControl()
    hands = HearingHands(
        Outcome("declined", "the user said no", effect=EffectStatus.NOT_DISPATCHED),
        during=lambda: control.change(CHANGE),
    )
    result = agent_with(ControlPlanner(click(1), DONE), hands, control).run("write to Anna")
    assert result.steps[0].outcome.status == "declined"


def test_a_task_gives_up_after_questions_that_nobody_answers_and_says_so() -> None:
    silent = Outcome("declined", NO_ANSWER, effect=EffectStatus.NOT_DISPATCHED)
    result = Agent(ScriptedPlanner(click(1), click(2), DONE), PretendHands(silent, silent), CalmWatch()).run("do it")
    assert (result.end, result.message) == ("fail", UNANSWERED) and len(result.steps) == 2


class TurnHands(HearingHands):
    """A pretend desktop that keeps the checks it was given and uses the current one before each step."""

    def __init__(self, *outcomes: Outcome, during=None) -> None:
        super().__init__(*outcomes, during=during)
        self.check: Callable[[], None] | None = None
        self.bound: list[bool] = []

    def begin_turn(self, check: Callable[[], None] | None) -> None:
        self.check = check
        self.bound.append(check is not None)

    def perform(self, call, seen, goal):
        if self.during is not None:
            self.during()
        if self.check is not None:
            self.check()
        return PretendHands.perform(self, call, seen, goal)


def test_a_step_overtaken_by_a_correction_is_not_carried_out_and_planned_again() -> None:
    control = TaskControl()
    state = {"changed": False}

    def change_once() -> None:
        if not state["changed"]:
            state["changed"] = True
            control.change(CHANGE)

    hands = TurnHands(during=change_once)
    planner = ControlPlanner(click(1), click(2), DONE)
    result = agent_with(planner, hands, control).run("write to Anna")
    assert hands.performed == [click(2)] and result.end == "done"
    assert planner.situations[1].goal == CHANGE.goal
    assert hands.bound[0] is False and hands.bound[-1] is False and True in hands.bound


def test_a_correction_during_a_replay_does_not_count_against_the_way(monkeypatch: pytest.MonkeyPatch) -> None:
    control = TaskControl()
    control.attach()
    ends: list[tuple[str, str]] = []
    learner = SimpleNamespace(
        replaying=lambda: contextlib.nullcontext(),
        saw=lambda *_a, **_k: None,
        missed=lambda _way, _number, why: ends.append(("missed", why)),
        handed_over=lambda _way, _number, why: ends.append(("handed over", why)),
    )
    monkeypatch.setattr(agent_module, "refind", lambda _stored, _seen: click(1))
    hands = TurnHands(during=lambda: control.change(CHANGE))
    agent = agent_with(ControlPlanner(DONE), hands, control)
    agent._bind_hands(control.version)
    way = SimpleNamespace(steps=(SimpleNamespace(),))
    seen = hands.observe("goal")
    state = RunState(goal="goal", steps=[], history=[], seen=seen, learner=learner, way=way)  # type: ignore[arg-type]
    _seen, _finished, result = agent._replay(state)
    assert result is None and hands.performed == []
    assert ends == [("handed over", "the user changed the request")]


@pytest.mark.parametrize(
    ("error", "expected"),
    [(QuestionExpired(), ("fail", UNANSWERED)), (Stopped("stopped"), ("stopped", "Stopped."))],
)
def test_a_question_outside_the_loops_ends_the_request_cleanly(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: tuple[str, str]
) -> None:
    session = object.__new__(Session)
    session.guard = SimpleNamespace(clear_stop=lambda _n: None, check_running=lambda: None)  # type: ignore[assignment]

    def body(*_args: object) -> Result:
        raise error

    monkeypatch.setattr(session, "_run_task_body", body)
    result = session.run_task("x", None)  # type: ignore[arg-type]
    assert (result.end, result.message) == expected


def test_no_answer_about_the_browser_is_not_remembered_as_a_no(monkeypatch: pytest.MonkeyPatch) -> None:
    from openskydive import session as module

    monkeypatch.setattr(module, "resolve_browser", lambda _wanted: ("firefox", "firefox.exe"))
    session = object.__new__(Session)
    session.config = Config(browser_bridge="own-profile")
    session.audit, session.waiver = Log(), Waiver()  # type: ignore[assignment]
    session._bridge, session._bridge_declined = None, False
    assert session.browser_bridge(Asker(_expire), lambda _text: None) is None  # type: ignore[arg-type]
    assert session._bridge_declined is False
    assert session.browser_bridge(Asker(lambda: False), lambda _text: None) is None  # type: ignore[arg-type]
    assert session._bridge_declined is True
