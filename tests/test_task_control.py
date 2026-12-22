"""CR29: a correction reaches a running task, keeps what it has done, and makes the plan in progress obsolete.

Fakes only: a scripted planner, a pretend desktop and a policy; no model, window or microphone is used. Threads are
synchronised with events and barriers, never with sleeps.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from conftest import element, window
from openskydive.agent import Agent
from openskydive.desktop import Outcome
from openskydive.guard import Stopped
from openskydive.inbox import CAPACITY, Change, PlanSuperseded, TaskControl
from openskydive.limits import Constraints
from openskydive.policy import Policy, Tier
from openskydive.tools import Call
from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner, click

NEVER_SEND = Constraints(frozenset({"send"}))
CHANGE = Change("write to Anna (the user said: no, don't send it)", "write to Anna", "no, don't send it", NEVER_SEND)


# --- the control -----------------------------------------------------------------------------------------------------


def test_a_control_takes_changes_only_while_the_task_listens() -> None:
    control = TaskControl()
    assert not control.change(CHANGE)  # not attached yet
    control.attach()
    assert control.change(CHANGE) and control.has_changes()
    version, taken = control.take_turn()
    assert taken == (CHANGE,) and not control.has_changes()
    assert version.revision == 1 and control.latest_change() == CHANGE
    assert control.detach() == ()
    assert not control.change(CHANGE)  # too late for the loop: the caller restarts the task as before


def test_a_change_makes_the_plan_in_progress_obsolete_and_stop_beats_it() -> None:
    control = TaskControl()
    control.attach()
    version, _ = control.take_turn()
    control.check(version)
    control.change(CHANGE)
    assert control.superseded(version)
    with pytest.raises(PlanSuperseded):
        control.check(version)
    control.stop()
    with pytest.raises(Stopped):
        control.check(version)
    with pytest.raises(Stopped):
        control.take_turn()
    assert not control.change(CHANGE)


def test_a_full_inbox_refuses_instead_of_dropping_and_a_stop_never_needs_room() -> None:
    control = TaskControl()
    control.attach()
    assert all(control.change(Change(f"g{i}", f"s{i}", f"t{i}")) for i in range(CAPACITY))
    assert not control.change(CHANGE)
    control.stop()
    with pytest.raises(Stopped):
        control.check(control.version)


def test_changes_are_taken_in_the_order_they_were_said_and_none_is_lost_under_threads() -> None:
    control = TaskControl(capacity=1000)
    control.attach()
    barrier = threading.Barrier(5)
    taken: list[Change] = []

    def say(number: int) -> None:
        barrier.wait()
        for index in range(100):
            control.change(Change("g", "s", f"{number}-{index}"))

    threads = [threading.Thread(target=say, args=(n,)) for n in range(4)]
    for thread in threads:
        thread.start()
    barrier.wait()
    for thread in threads:
        thread.join()
    taken += control.take_turn()[1]
    assert len(taken) == 400 and len({c.text for c in taken}) == 400
    for number in range(4):
        mine = [c.text for c in taken if c.text.startswith(f"{number}-")]
        assert mine == [f"{number}-{i}" for i in range(100)]


# --- the policy ------------------------------------------------------------------------------------------------------


def test_the_policy_forgets_its_approvals_and_reads_the_new_words() -> None:
    policy = Policy("write to Anna and send it")
    win = window("Inbox - Outlook", "outlook.exe")
    send = element("Button", "Send")
    assert policy.limits == frozenset() and policy.click(send, win).tier is Tier.ASK_STRICT
    policy.allow_texts(frozenset({"hello Anna"}))
    policy.heard("write to Anna", NEVER_SEND)
    assert policy.limits == {"send"} and policy.click(send, win).tier is Tier.REFUSE
    assert policy.write(element("Edit", "Message"), win, "hello Anna", "replace").tier is Tier.ASK_STRICT
    with pytest.raises(ValueError, match="never the owner's"):
        Policy.for_agent("x").heard("anything")


# --- the loop --------------------------------------------------------------------------------------------------------


class HearingHands(PretendHands):
    """A pretend desktop that records the words it was told, and runs a hook while it carries out a step."""

    def __init__(self, *outcomes: Outcome, during=None) -> None:
        super().__init__(*outcomes)
        self.heard: list[str] = []
        self.restrictions: list[object] = []
        self.during = during

    def hear(self, said: str, constraints: object = None) -> None:
        self.heard.append(said)
        self.restrictions.append(constraints)

    def perform(self, call, seen, goal):
        outcome = super().perform(call, seen, goal)
        if self.during is not None:
            self.during()
        return outcome


class ControlPlanner(ScriptedPlanner):
    """The scripted planner, with the check that the real planner takes while a reply is written."""

    def next_action(self, situation, *, check=None) -> Call:
        return super().next_action(situation)


def agent_with(planner, hands, control) -> Agent:
    return Agent(planner, hands, CalmWatch(), control=control)


def test_a_correction_during_a_step_keeps_the_history_and_changes_the_goal() -> None:
    control = TaskControl()
    planner = ControlPlanner(click(1), click(2), DONE)
    sent = {"done": False}

    def correct() -> None:
        if not sent["done"]:
            sent["done"] = True
            assert control.change(CHANGE)

    hands = HearingHands(during=correct)
    result = agent_with(planner, hands, control).run("write to Anna and send it")
    assert result.end == "done" and len(hands.performed) == 2
    first, second = planner.situations[0], planner.situations[1]
    assert first.goal == "write to Anna and send it"
    assert second.goal == CHANGE.goal and any("no, don't send it" in line for line in second.history)
    assert any("click" in line for line in second.history)  # the first step is still remembered
    assert hands.heard == [CHANGE.said]


def test_a_plan_made_for_the_old_request_is_never_carried_out() -> None:
    control = TaskControl()
    seen_checks: list[bool] = []

    class Planner(ScriptedPlanner):
        def next_action(self, situation, *, check=None):
            self.situations.append(situation)
            if len(self.situations) == 1:
                # The owner speaks while the planner is still writing its reply: the check ends the reply.
                assert control.change(CHANGE)
                assert check is not None
                try:
                    check()
                except PlanSuperseded:
                    seen_checks.append(True)
                    raise
            return DONE

    planner = Planner(DONE)
    hands = HearingHands()
    result = agent_with(planner, hands, control).run("write to Anna and send it")
    assert seen_checks == [True] and hands.performed == []
    assert planner.situations[1].goal == CHANGE.goal and result.end == "done"


def test_a_question_withdrawn_by_a_correction_is_not_counted_as_a_no() -> None:
    control = TaskControl()
    state = {"asked": 0}

    def withdrawn() -> None:
        # The owner changes the request while each of the first two questions is open.
        state["asked"] += 1
        if state["asked"] <= 2:
            control.change(CHANGE)
            raise PlanSuperseded

    hands = HearingHands(during=withdrawn)
    planner = ControlPlanner(click(1), click(2), click(1), DONE)
    result = agent_with(planner, hands, control).run("write to Anna and send it")
    assert result.end == "done"  # two real declines would have ended it with "Okay, I left it."
    assert not any(s.outcome.status == "declined" for s in result.steps)


def test_a_correction_that_arrives_as_the_loop_ends_is_not_lost() -> None:
    control = TaskControl()
    sent = {"done": False}

    class Hands(HearingHands):
        def observe(self, goal):
            # Called once before the loop and once after a step; the correction lands after the last planner call.
            if len(planner.situations) == 1 and not sent["done"]:
                sent["done"] = True
                control.change(CHANGE)
            return super().observe(goal)

    class Planner(ScriptedPlanner):
        def next_action(self, situation, *, check=None):
            self.situations.append(situation)
            return click(1) if len(self.situations) == 1 else DONE

    planner = Planner(DONE)
    hands = Hands()
    agent_with(planner, hands, control).run("write to Anna and send it")
    assert any(s.goal == CHANGE.goal for s in planner.situations)
    assert hands.heard == [CHANGE.said]


def test_a_stop_ends_the_task_and_is_not_a_failure_to_plan() -> None:
    control = TaskControl()
    planner = ControlPlanner(click(1), DONE)
    hands = HearingHands(during=control.stop)
    result = agent_with(planner, hands, control).run("do it")
    assert result.end == "stopped"


def test_a_task_without_a_control_behaves_as_before() -> None:
    planner = ScriptedPlanner(click(1), DONE)
    hands = HearingHands()
    assert Agent(planner, hands, CalmWatch()).run("do it").end == "done"


# --- the app ---------------------------------------------------------------------------------------------------------


def _app():
    from openskydive.app import App, _Pending
    from openskydive.config import Config
    from openskydive.desktop import Question
    from openskydive.hud import Display
    from openskydive.session import RequestQueue
    from openskydive.steering import Earlier

    app = object.__new__(App)
    stops: list[int] = []
    submitted: list[tuple] = []
    shown: list[Display] = []
    app.config = Config()
    app.session = SimpleNamespace(  # type: ignore[assignment]
        macro_running=False,
        macros=None,
        guiding=False,
        is_mode_command=lambda _t: False,
        drop_preview=lambda _ui: False,
        queue=RequestQueue(),
    )
    app.guard = SimpleNamespace(request_stop=lambda: stops.append(1), stops=0)  # type: ignore[assignment]
    app._tasks = SimpleNamespace(submit=lambda *args, **kw: submitted.append((args, kw)))  # type: ignore[assignment]
    app._display = Display("acting", "Write to Anna", "Working", step=1)
    app._show = lambda display, **_kw: shown.append(display)  # type: ignore[method-assign]
    app._mark_screen = lambda: None  # type: ignore[method-assign]
    app._update_queue = lambda: None  # type: ignore[method-assign]
    app._notify_queue = lambda _title, _detail="": None  # type: ignore[method-assign]
    app._set_hands_free = lambda _on: None  # type: ignore[method-assign]
    app._running = 1
    app._keep_queue_on_stop = 0
    app._open_question = None
    app._earlier = Earlier("write to Anna and send it", "write to Anna and send it", "running")
    app._earlier_ended = 0.0
    app._language = ""
    # A question of the task that takes corrections: it is tied to the request (round 3, R05).
    app._pending = _Pending(Question("Click Send?", "this can send something out", True, check=lambda: None))
    app._pending_listen_window = False
    return app, stops, submitted, shown


def test_the_app_hands_a_correction_to_the_running_task_instead_of_restarting_it() -> None:
    app, stops, submitted, _shown = _app()
    app._control = TaskControl()
    app._control.attach()
    pending = app._pending
    app._request("no, don't send it")
    assert stops == [] and submitted == []  # nothing was stopped or started again
    version, changes = app._control.take_turn()
    assert len(changes) == 1 and "don't send it" in changes[0].text
    assert changes[0].constraints is not None and changes[0].constraints.denied == {"send"}
    assert pending.answer is False  # the open question was withdrawn
    assert app._earlier.goal == changes[0].goal and app._earlier.state == "running"


def test_the_app_restarts_as_before_when_the_task_cannot_take_the_correction() -> None:
    app, stops, submitted, _shown = _app()
    app._control = TaskControl()  # not attached: a macro, a routine or a quick command is running
    app._request("no, don't send it")
    assert stops == [1] and len(submitted) == 1


def test_a_bare_prohibition_said_during_a_question_is_a_correction_not_a_yes_or_no() -> None:
    app, stops, submitted, _shown = _app()
    app._control = TaskControl()
    app._control.attach()
    app._heard("don't send it")
    assert app._control.has_changes() and stops == [] and submitted == []
    assert app._pending.answer is False


def test_a_made_up_outcome_does_not_inherit_the_timings_of_the_step_before() -> None:
    hands = PretendHands()
    hands.last_react_ms = 400.0  # type: ignore[attr-defined]
    hands.last_step_background = True  # type: ignore[attr-defined]
    opening = Call("open_url", {"url": "https://example.org"})
    result = Agent(ScriptedPlanner(opening, opening, DONE), hands, CalmWatch()).run("do it")
    real, made_up = result.steps[0], result.steps[1]
    assert made_up.outcome.text.startswith("already done") and len(hands.performed) == 1
    assert real.react_ms > 0 and real.background
    assert made_up.react_ms == 0.0 and not made_up.background


@pytest.mark.parametrize(
    "said",
    [
        "What are you doing?",
        "what are you doing right now",
        "How far are you?",
        "Are you stuck",
        "Que fais-tu ?",
        "Où en es-tu",
    ],
)
def test_what_are_you_doing_is_answered_from_the_bar_while_the_task_goes_on(said: str) -> None:
    from openskydive.app import is_status_question

    assert is_status_question(said)
    app, stops, submitted, shown = _app()
    said_aloud: list[str] = []
    app._say = said_aloud.append  # type: ignore[method-assign]
    app._control = TaskControl()
    app._control.attach()
    app._request(said)
    assert stops == [] and submitted == [] and not app._control.has_changes()
    expected = (
        "Je travaille sur : Write to Anna. En ce moment : Working."
        if said.startswith(("Que", "Où"))
        else "I am working on: Write to Anna. Right now: Working."
    )
    assert said_aloud == [expected]


@pytest.mark.parametrize("said", ["What are you doing with my files", "open the calculator", "no, don't send it", ""])
def test_other_sentences_are_not_status_questions(said: str) -> None:
    from openskydive.app import is_status_question

    assert not is_status_question(said)
