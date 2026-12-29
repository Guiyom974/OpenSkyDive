"""A planner that says done right after the window of its last action closed is told so, once (CR61).

Seen in a competitor's recording: asked to write three lines in Notepad, the model closed the window it had just
opened and answered that it had written them. Its answer rested on nothing seen.
"""

from __future__ import annotations

from conftest import TWO_SCREENS, element, snapshot
from openskydive.agent import CLOSED_WINDOW_NOTE, Agent
from openskydive.state import Snapshot
from openskydive.tools import Call
from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner, click

GOAL = "write three lines in notepad"


class ClosingHands(PretendHands):
    """Every step closes the window it was carried out in; the controls are listed with no window."""

    def observe(self, goal: str) -> Snapshot:
        seen = super().observe(goal)
        if self.performed:
            return Snapshot(TWO_SCREENS, (), None, seen.elements, seen.total)
        return seen


def histories(planner: ScriptedPlanner) -> list[list[str]]:
    """What the planner was told of the past at each of its turns."""
    return [list(situation.history) for situation in planner.situations]


def test_done_after_the_window_closed_is_rejected_once_and_then_accepted() -> None:
    planner = ScriptedPlanner(click(1), DONE, DONE)
    hands = ClosingHands()
    result = Agent(planner, hands, CalmWatch()).run(GOAL)  # type: ignore[arg-type]
    assert result.end == "done" and result.message == "Saved."
    # The click, the rejected done, the accepted done.
    assert len(planner.situations) == 3
    assert CLOSED_WINDOW_NOTE not in planner.situations[1].history
    assert planner.situations[2].history[-1] == CLOSED_WINDOW_NOTE
    assert len(hands.performed) == 1


def test_done_is_accepted_at_once_while_the_window_is_still_listed() -> None:
    planner = ScriptedPlanner(click(1), DONE)
    result = Agent(planner, PretendHands(), CalmWatch()).run(GOAL)  # type: ignore[arg-type]
    assert result.end == "done"
    assert len(planner.situations) == 2
    assert all(CLOSED_WINDOW_NOTE not in history for history in histories(planner))


def test_a_request_that_asks_to_close_the_window_is_not_questioned() -> None:
    for goal in (
        "open notepad, write three lines, then close it",
        "write three lines in notepad and quit the program",
        "ecrire trois lignes dans le bloc-notes puis fermer la fenetre",
    ):
        planner = ScriptedPlanner(click(1), DONE)
        result = Agent(planner, ClosingHands(), CalmWatch()).run(goal)  # type: ignore[arg-type]
        assert result.end == "done" and len(planner.situations) == 2, goal


def test_a_look_since_the_step_is_a_look_and_the_answer_may_rest_on_it() -> None:
    look = Call("look", {"question": "which windows are open"})
    planner = ScriptedPlanner(click(1), look, DONE)
    hands = ClosingHands()
    result = Agent(planner, hands, CalmWatch()).run(GOAL)  # type: ignore[arg-type]
    assert result.end == "done"
    assert [call.tool for call in hands.performed] == ["click", "look"]
    assert len(planner.situations) == 3
    assert all(CLOSED_WINDOW_NOTE not in history for history in histories(planner))


def test_nothing_is_said_when_no_step_was_carried_out() -> None:
    planner = ScriptedPlanner(DONE, DONE)
    result = Agent(planner, ClosingHands(), CalmWatch()).run(GOAL)  # type: ignore[arg-type]
    assert result.end == "done"
    assert len(planner.situations) == 1 and planner.situations[0].history == []
    assert snapshot(element("Edit", "Name", id=1)).active is not None
