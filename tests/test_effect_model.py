"""The effect model of the third review (R09): what is known about what a step did, and what an unknown effect stops.

The three behavior tests of Astra's review (its 2.7) and the tests around them. Each unknown effect must stop the task
and reach the review; a step whose effect is known carries on; a field counts as written only on its complete value.
"""

from __future__ import annotations

from typing import Any

import pytest

from conftest import element, snapshot, window
from openskydive.agent import Agent, review_result
from openskydive.desktop import Desktop, EffectStatus, Outcome, Policy
from openskydive.execution import ReviewRequired
from openskydive.modes import Planned, Preview, replay
from openskydive.tools import Call
from test_agent import DONE, CalmWatch, PretendHands, ScriptedPlanner

UNKNOWN = Outcome("ok", "some screen change", effect=EffectStatus.UNKNOWN)


class _Calm:
    """A guard that never stops anything."""

    def check_running(self) -> None:
        return None

    def check(self, _since: float) -> None:
        return None

    def wait_idle(self, _quiet: float = 0.4, _on_wait: Any = None) -> float:
        return 0.0


class _FieldUia:
    """Hands back one field as it stands now; ``None`` in the list means "the field is gone"."""

    def __init__(self, *values: Any) -> None:
        self.values = list(values) or [None]

    def live(self, _chosen: Any) -> Any:
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


class _Ui:
    def confirm(self, _question: Any) -> bool:
        return True

    def highlight(self, *_a: Any, **_k: Any) -> None:
        return None

    def waiting(self, _why: str = "") -> None:
        return None

    def resumed(self) -> None:
        return None

    def annotate(self, *_a: Any, **_k: Any) -> None:
        return None

    def clear_annotations(self) -> None:
        return None

    def show_numbers(self, _rects: Any) -> None:
        return None

    def point(self, _at: Any, _hold: float) -> float:
        return 0.0


def _desk(uia: Any) -> Desktop:
    """A desktop with stubs, as the office tests build one."""
    return Desktop(_Calm(), uia, Policy(""), _Ui(), [])  # type: ignore[arg-type] - stubs satisfy the used subset


def test_loop_unknown_result_records_review_requirement() -> None:
    """Astra 2.7: a step whose effect is unknown stops the task and marks the result for review."""
    reviewed: list[str] = []
    hands = PretendHands(UNKNOWN)
    planner = ScriptedPlanner(Call("click", {"element": 1, "kind": "left"}), DONE)
    result = Agent(planner, hands, CalmWatch(), on_review=reviewed.append).run("click the button")
    assert result.requires_review
    assert result.end == "fail"
    assert result.steps and result.steps[0].outcome.effect is EffectStatus.UNKNOWN
    assert reviewed == ["some screen change"]
    assert "check it" in result.message.casefold()


def test_an_unknown_step_is_not_taught_as_a_way_to_the_learner() -> None:
    """A way whose step has an unknown effect must never be replayed without the planner (its 2.6)."""

    class _Spy:
        def __init__(self) -> None:
            self.seen: list[Any] = []

        def begin(self, _screen: Any) -> None:
            return None

        def way(self) -> None:
            return None

        def examples(self) -> str:
            return ""

        def saw(self, *args: Any, **kwargs: Any) -> None:
            self.seen.append((args, kwargs))

        def finish(self, *args: Any, **kwargs: Any) -> None:
            return None

    spy = _Spy()
    hands = PretendHands(UNKNOWN)
    planner = ScriptedPlanner(Call("click", {"element": 1, "kind": "left"}), DONE)
    Agent(planner, hands, CalmWatch(), learner=spy).run("click the button")  # type: ignore[arg-type]
    assert spy.seen == []


def test_nested_effect_prevents_unsafe_replay() -> None:
    """Astra 2.7: the preview route keeps the flag — a replay with an unknown effect stops at once."""

    class _Desk:
        def __init__(self) -> None:
            self.calls: list[Call] = []

        def observe(self, _goal: str) -> Any:
            return snapshot()

        def perform(self, call: Call, _seen: Any, _goal: str) -> Outcome:
            self.calls.append(call)
            return UNKNOWN

    desk = _Desk()
    planned = Planned(1, Call("wait", {"seconds": "1"}), "wait a moment", None)
    seen_steps: list[Any] = []
    with pytest.raises(ReviewRequired):
        replay(
            Preview("goal", "goal", (planned,), "", 0.0),
            desk,  # type: ignore[arg-type]
            lambda p, c, s, o, ms: seen_steps.append((p, c, o)),
            lambda _text: None,
            lambda: None,
        )
    assert len(desk.calls) == 1
    assert seen_steps and seen_steps[0][2].requires_review


def test_exact_write_check_requires_complete_value() -> None:
    """A field counts as written only when its complete value equals the intended text (its 2.4)."""
    chosen = element("Edit", "Name", id=1, hwnd=100, value="hi", value_complete=True)
    same = element("Edit", "Name", id=1, hwnd=100, value="hello", value_complete=True)
    desk = _desk(_FieldUia(same))
    outcome = desk._written(chosen, "hello")  # type: ignore[arg-type]
    assert outcome.effect is EffectStatus.VERIFIED
    assert not outcome.requires_review


def test_an_incomplete_readback_never_counts_as_written() -> None:
    """A cut value cannot prove the field, so the effect is unknown and the owner checks."""
    chosen = element("Edit", "Name", id=1, hwnd=100, value="hi", value_complete=True)
    partial = element("Edit", "Name", id=1, hwnd=100, value="hello w", value_complete=False)
    desk = _desk(_FieldUia(partial))
    outcome = desk._written(chosen, "hello world")  # type: ignore[arg-type]
    assert outcome.effect is EffectStatus.UNKNOWN
    assert outcome.requires_review
    assert outcome.status == "unverified"


def test_a_complete_but_different_value_is_an_established_failure() -> None:
    """A complete read of the wrong text is positive evidence: no review, the step simply did not write."""
    chosen = element("Edit", "Name", id=1, hwnd=100, value="", value_complete=True)
    wrong = element("Edit", "Name", id=1, hwnd=100, value="hell", value_complete=True)
    desk = _desk(_FieldUia(wrong))
    outcome = desk._written(chosen, "hello")  # type: ignore[arg-type]
    assert outcome.effect is EffectStatus.VERIFIED
    assert outcome.status == "failed"
    assert not outcome.requires_review


def test_a_password_field_cannot_be_checked_and_is_unknown() -> None:
    chosen = element("Edit", "Password", id=1, hwnd=100, password=True)
    desk = _desk(_FieldUia(chosen))
    outcome = desk._written(chosen, "hunter2")  # type: ignore[arg-type]
    assert outcome.effect is EffectStatus.UNKNOWN
    assert outcome.requires_review


def test_a_field_already_correct_is_not_a_verified_write() -> None:
    """Its 2.4: the field already holding the exact text is no evidence of a write for batching."""
    field = element("Edit", "Name", id=1, hwnd=100, value="hello", value_complete=True)
    desk = _desk(_FieldUia(field))
    seen = snapshot(field, active=window("Notes - Notepad", "notepad.exe", hwnd=100))
    outcome = desk.perform(Call("write", {"element": 1, "text": "hello", "mode": "replace"}), seen, "write hello")
    assert outcome.text == "the field already contains the requested text"
    assert outcome.effect is EffectStatus.NOT_DISPATCHED


def test_add_mode_refuses_an_incomplete_field_value() -> None:
    """Its 2.4: appending needs the whole existing value before anything is typed."""
    field = element("Edit", "Name", id=1, hwnd=100, value="hello", value_complete=False)
    desk = _desk(_FieldUia(field))
    seen = snapshot(field, active=window("Notes - Notepad", "notepad.exe", hwnd=100))
    outcome = desk.perform(Call("write", {"element": 1, "text": " world", "mode": "add"}), seen, "write world")
    assert outcome.status == "failed"
    assert outcome.text == "the complete existing field value is unavailable"
    assert outcome.effect is EffectStatus.NOT_DISPATCHED


def test_the_verdicts_of_one_repeat_carry_the_childrens_effects() -> None:
    """Its 2.3: one child whose effect is unknown makes the whole repeat unknown."""
    from openskydive.desktop import _together

    assert _together([], "done").effect is EffectStatus.NOT_DISPATCHED
    assert _together([EffectStatus.VERIFIED], "done").effect is EffectStatus.VERIFIED
    assert _together([EffectStatus.VERIFIED, EffectStatus.OBSERVED], "done").effect is EffectStatus.OBSERVED
    joined = _together([EffectStatus.OBSERVED, EffectStatus.UNKNOWN], "done")
    assert joined.effect is EffectStatus.UNKNOWN
    assert joined.requires_review


def test_review_result_keeps_the_steps_and_never_says_failed() -> None:
    """A wrong "it failed" must not be claimed for a step that may have worked (its 2.2)."""
    hands = PretendHands(UNKNOWN)
    planner = ScriptedPlanner(Call("click", {"element": 1, "kind": "left"}))
    result = Agent(planner, hands, CalmWatch()).run("click the button")
    kept = review_result(result.steps)
    assert kept.steps == result.steps
    assert kept.requires_review and kept.stays
    assert kept.end == "fail"
    assert "may have worked" in kept.message
