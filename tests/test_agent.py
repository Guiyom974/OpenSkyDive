"""The task loop with a scripted planner and a pretend desktop."""

from __future__ import annotations

import itertools

import pytest

from conftest import element, snapshot, window
from openskydive.agent import CIRCLES_STEPS, MAX_STEPS, Agent, progress
from openskydive.desktop import EffectStatus, Outcome
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.planner import PlannerError
from openskydive.takeover import Interruption
from openskydive.tools import Call

OK, UNVERIFIED = (
    Outcome("ok", "it worked", effect=EffectStatus.OBSERVED),
    Outcome("unverified", "no idea", effect=EffectStatus.OBSERVED),
)
FAILED, DECLINED = (
    Outcome("failed", "it is greyed out", effect=EffectStatus.NOT_DISPATCHED),
    Outcome("declined", "the user said no", effect=EffectStatus.NOT_DISPATCHED),
)
DONE = Call("done", {"message": "Saved."})


def click(number: int = 1) -> Call:
    return Call("click", {"element": number, "kind": "left"})


class ScriptedPlanner:
    """Returns the given calls one after another, then the last one forever."""

    def __init__(self, *calls: Call | Exception) -> None:
        self.calls = itertools.chain(calls, itertools.repeat(calls[-1]))
        self.situations = []

    def next_action(self, situation) -> Call:
        self.situations.append(situation)
        call = next(self.calls)
        if isinstance(call, Exception):
            raise call
        return call

    def answer(self, question: str) -> str:
        return f"answer to {question}"


class PretendHands:
    """Gives the prepared outcomes; every step makes the screen look different unless ``frozen``."""

    def __init__(self, *outcomes: Outcome | Exception, frozen: bool = False, screens: tuple[str, ...] = ()) -> None:
        self.outcomes = itertools.chain(outcomes, itertools.repeat(OK))
        self.frozen, self.screens, self.looks, self.performed = frozen, screens, 0, []

    def observe(self, _goal: str):
        name = (
            self.screens[self.looks % len(self.screens)] if self.screens else f"Row {0 if self.frozen else self.looks}"
        )
        self.looks += 1
        return snapshot(element(id=1), element(id=2, name="Open"), element("Text", name, id=3))

    def is_app(self, name: str) -> bool:
        return name == "paint"

    def perform(self, call: Call, _seen, _goal: str) -> Outcome:
        self.performed.append(call)
        outcome = next(self.outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class InterruptingHands(PretendHands):
    """Hands whose interruption carries its facts (round 3, R12)."""

    def __init__(self, event: Interruption, *outcomes: Outcome | Exception) -> None:
        super().__init__(*outcomes)
        self.event = event

    def interruption(self, _seen, _since: float) -> Interruption:
        return self.event


class CalmWatch:
    """A guard that never objects, unless given something to raise."""

    def __init__(self, error: Exception | None = None, after: int = 0) -> None:
        self.error, self.left, self.waits = error, after, 0

    def check_running(self) -> None:
        self.left -= 1
        if self.error and self.left < 0:
            raise self.error

    def wait_idle(self, quiet: float = 0, on_wait=None) -> float:
        self.waits += 1
        return 0.0


class OpinionatedDecider:
    """Always sorts a request the same way and has a fixed opinion on whether it is finished."""

    def __init__(self, option: str = "act", finished: float = 0.5) -> None:
        self.option, self.opinion = option, finished

    def route(self, _goal: str, _titles: list[str]):
        return type("Choice", (), {"option": self.option, "probability": 0.95})()

    def finished(self, *_args) -> float:
        return self.opinion


def run(planner, hands, watch=None, decider=None):
    return Agent(planner, hands, watch or CalmWatch(), decider).run("save the file")


@pytest.mark.parametrize(
    ("outcome", "end", "message"),
    [
        (OK, "done", "Saved."),
        (UNVERIFIED, "done", "Saved. I could not check the last step."),
        (FAILED, "fail", "The last step did not work: it is greyed out."),
        (DECLINED, "fail", "Okay, I left it."),
    ],
)
def test_success_is_claimed_only_as_far_as_it_was_checked(outcome, end, message) -> None:
    result = run(ScriptedPlanner(click(), DONE), PretendHands(outcome))
    assert (result.end, result.message) == (end, message)


def test_a_second_no_ends_the_task() -> None:
    hands = PretendHands(DECLINED, DECLINED)
    result = run(ScriptedPlanner(click(1), click(2), click(1)), hands)
    assert (result.end, result.message, len(hands.performed)) == ("fail", "Okay, I left it.", 2)


def test_repeating_a_useless_step_is_noticed() -> None:
    hands = PretendHands(FAILED, FAILED, FAILED, frozen=True)
    result = run(ScriptedPlanner(click()), hands)
    assert result.end == "fail"
    assert "stuck" in result.message
    assert len(hands.performed) == 1  # the repeats never reached the desktop


def test_going_back_and_forth_is_noticed() -> None:
    hands = PretendHands(
        *[Outcome("ok", f"change {i}", effect=EffectStatus.OBSERVED) for i in range(20)], screens=("A", "B")
    )
    result = run(ScriptedPlanner(*(click(1 + i % 2) for i in range(20))), hands)
    assert result.end == "fail"
    assert len(hands.performed) < MAX_STEPS


def test_the_number_of_steps_is_limited() -> None:
    hands = PretendHands()
    result = run(ScriptedPlanner(*(click(1 + i % 2) for i in range(50))), hands)
    assert result.end == "fail"
    assert len(result.steps) == MAX_STEPS


def test_varied_steps_on_an_unchanged_screen_stop_as_circles() -> None:
    """Eight steps in a row on the same screen end the task even when the calls differ (R1)."""
    hands = PretendHands(frozen=True)
    varied = itertools.cycle(
        [
            click(1),
            click(2),
            Call("press", {"keys": "a"}),
            Call("press", {"keys": "b"}),
            Call("scroll", {"direction": "down"}),
            Call("scroll", {"direction": "up"}),
        ]
    )
    result = run(ScriptedPlanner(*itertools.islice(varied, 40)), hands)
    assert result.end == "fail"
    assert "did not really change" in result.message
    assert len(result.steps) == CIRCLES_STEPS + 1


def test_stop_guard_failure_and_planner_failure_end_the_task() -> None:
    assert run(ScriptedPlanner(click()), PretendHands(), CalmWatch(Stopped(), after=2)).end == "stopped"
    dead = run(ScriptedPlanner(click()), PretendHands(GuardDead("the guard died")))
    assert (dead.end, "the guard died" in dead.message) == ("fail", True)
    broken = run(ScriptedPlanner(PlannerError("no answer")), PretendHands())
    assert (broken.end, "no answer" in broken.message) == ("fail", True)


def test_after_a_takeover_it_waits_and_looks_again() -> None:
    # Incidental movement (no input in the target, same window in front, under four seconds) only waits and looks.
    watch, planner = CalmWatch(), ScriptedPlanner(click(), click(), DONE)
    result = run(planner, InterruptingHands(Interruption(), Interrupted()), watch)
    assert watch.waits == 1
    assert "intervened before the operation" in planner.situations[1].history[0]
    assert result.end == "done"


def test_done_is_doubted_once_when_the_judge_disagrees() -> None:
    planner = ScriptedPlanner(click(), DONE, DONE)
    result = run(planner, PretendHands(), decider=OpinionatedDecider(finished=0.01))
    assert len(planner.situations) == 3
    assert "NOT ACCEPTED" in planner.situations[2].history[-1]
    assert result.end == "done"


def test_plain_questions_skip_the_desktop() -> None:
    hands = PretendHands()
    result = run(ScriptedPlanner(DONE), hands, decider=OpinionatedDecider("answer"))
    assert (result.end, result.message, hands.performed) == ("done", "answer to save the file", [])


def test_looking_is_a_single_step_and_falls_back_to_planning() -> None:
    decider = OpinionatedDecider("look")
    assert (
        run(
            ScriptedPlanner(DONE),
            PretendHands(Outcome("ok", '"A cat."', effect=EffectStatus.OBSERVED)),
            decider=decider,
        ).message
        == "A cat."
    )
    planner = ScriptedPlanner(click(), DONE)
    assert run(planner, PretendHands(FAILED), decider=decider).end == "done"
    assert len(planner.situations) == 2


def test_a_question_goes_to_the_user() -> None:
    result = run(ScriptedPlanner(Call("ask", {"question": "Which file?"})), PretendHands())
    assert (result.end, result.message) == ("ask", "Which file?")


def test_progress_is_said_in_plain_words() -> None:
    seen = snapshot(element(id=1), element("Edit", "", id=2), active=window("Notes\u202e - Notepad"))
    assert progress(click(), seen) == "Clicking Save"
    assert progress(Call("write", {"element": 2, "text": "secret", "mode": "add"}), seen) == "Writing in a edit"
    moved = progress(Call("move_window", {"window": 1, "screen": "left"}), seen)
    assert moved.endswith("to the left screen")
    assert "\u202e" not in moved
    assert progress(Call("draw", {"shapes": "rect 0,0 100,100"}), seen) == "Drawing on the canvas"
    assert progress(Call("drag", {"start": "100,100", "end": "500,500"}), seen) == "Dragging to 500,500"
    assert (
        progress(Call("annotate", {"target": "Save", "style": "circle", "label": "Click here"}), seen)
        == "Highlighting Click here"
    )
    assert progress(Call("clear_annotations", {}), seen) == "Clearing highlights"
    assert progress(Call("wait", {"seconds": "2"}), seen) == "Waiting 2 s"
    assert progress(Call("remember", {"note": "prefer dark mode"}), seen) == "Remembering prefer dark mode"


def test_agent_passes_live_memory_to_planner() -> None:
    planner = ScriptedPlanner(DONE)
    result = Agent(planner, PretendHands(), CalmWatch(), memory=lambda: "- Open Chrome on left").run("open browser")
    assert result.end == "done"
    assert "Remembered user preferences:\n- Open Chrome on left" in planner.situations[0].prompt()
