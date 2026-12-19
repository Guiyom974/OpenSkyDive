"""Pausing confirmations from the right-click menu: which questions a pause skips, and which still ask."""

from __future__ import annotations

import datetime as dt

import pytest

from conftest import element, window
from openskydive.desktop import Desktop, Question
from openskydive.keys import parse
from openskydive.policy import Policy, Tier, Verdict
from openskydive.session import _Recorded
from openskydive.waiver import MAX_S, Waiver, seconds_of, spoken

NOTEPAD = window()
OUTLOOK = window("Inbox - Outlook", "outlook.exe")
EXPLORER = window("Documents - File Explorer", "explorer.exe", class_name="CabinetWClass")
TERMINAL = window("Windows PowerShell", "windowsterminal.exe")
UNKNOWN_APP = window("Thing", "thing.exe")


class Clock:
    """Seconds that the test moves forward."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_waiver() -> tuple[Waiver, Clock]:
    clock = Clock()
    return Waiver(clock, lambda: dt.datetime(2026, 12, 18, 14, 0, 0)), clock


ORDINARY = Question('Click "Frobnicate" in "Thing"?', "I do not know this button", False)
STRICT = Question('Click "Send" in "Inbox - Outlook"?', "this can send something out", True)
LASTING = Question('Click "Delete" in "Thing"?', "this may not be undone", False, lasting=True)


# --- entering the time ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("parts", "seconds"),
    [((0, 0, 1), 1), ((0, 15, 0), 900), ((1, 30, 15), 5415), ((23, 59, 59), MAX_S)],
)
def test_hours_minutes_and_seconds_make_the_length(parts: tuple[int, int, int], seconds: int) -> None:
    assert seconds_of(*parts) == seconds


@pytest.mark.parametrize("parts", [(0, 0, 0), (24, 0, 0), (0, 60, 0), (0, 0, 60), (-1, 5, 0), (0, -5, 0)])
def test_an_empty_or_impossible_length_is_refused(parts: tuple[int, int, int]) -> None:
    with pytest.raises(ValueError):
        seconds_of(*parts)


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0 s"), (0.2, "1 s"), (40, "40 s"), (900, "15 min"), (3600, "1 h"), (3905, "1 h 5 min 5 s")],
)
def test_lengths_are_worded_shortly(seconds: float, text: str) -> None:
    assert spoken(seconds) == text


# --- the pause itself --------------------------------------------------------------------------------------------


def test_a_pause_skips_ordinary_questions_until_it_runs_out() -> None:
    waiver, clock = make_waiver()
    assert not waiver.covers(ORDINARY)
    waiver.start(600)
    assert waiver.covers(ORDINARY)
    assert waiver.until() == "14:10"
    clock.now += 599
    assert waiver.covers(ORDINARY)
    clock.now += 1
    assert not waiver.active
    assert not waiver.covers(ORDINARY)
    assert waiver.until() == ""


def test_sending_and_destroying_always_ask_during_a_pause() -> None:
    waiver, _ = make_waiver()
    waiver.start(MAX_S)
    assert not waiver.covers(STRICT)
    assert not waiver.covers(LASTING)
    assert not waiver.covers(Question("Send?", "x", True, lasting=True))


def test_resuming_ends_the_pause_at_once() -> None:
    waiver, _ = make_waiver()
    assert waiver.end() is False
    waiver.start(60)
    assert waiver.end() is True
    assert not waiver.covers(ORDINARY)


@pytest.mark.parametrize("seconds", [0, 0.5, -10, MAX_S + 1])
def test_a_pause_out_of_range_is_refused_and_changes_nothing(seconds: float) -> None:
    waiver, _ = make_waiver()
    with pytest.raises(ValueError):
        waiver.start(seconds)
    assert not waiver.active


# --- which policy questions count as destroying ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("verdict", "tier", "lasting"),
    [
        # Ordinary: skipped by a pause.
        (lambda p: p.click(element("Button", "Frobnicate"), UNKNOWN_APP), Tier.ASK, False),
        (lambda p: p.click(element("Button", ""), UNKNOWN_APP), Tier.ASK, False),
        (lambda p: p.draw(UNKNOWN_APP), Tier.ASK, False),
        (lambda p: p.drag("a", "b", UNKNOWN_APP), Tier.ASK, False),
        (lambda p: p.remember("the printer is on floor 2"), Tier.ASK, False),
        (lambda p: p.press(parse("ctrl+q"), None, UNKNOWN_APP), Tier.ASK, False),
        # Destroying, or able to destroy: still ask.
        (lambda p: p.click(element("Button", "Delete"), UNKNOWN_APP), Tier.ASK, True),
        (lambda p: p.click(element("Button", "Don't save"), NOTEPAD), Tier.ASK, True),
        (lambda p: p.click(element("ListItem", "setup.exe"), EXPLORER, "double"), Tier.ASK, True),
        (lambda p: p.click_by_sight("the remove button", None, UNKNOWN_APP), Tier.ASK, True),
        (lambda p: p.press(parse("delete"), element("ListItem", "report.docx"), EXPLORER), Tier.ASK, True),
        (lambda p: p.press(parse("enter"), element("Edit", "Prompt"), TERMINAL), Tier.ASK, True),
        (lambda p: p.write(element("Edit", "Prompt"), TERMINAL, "dir", "append"), Tier.ASK, True),
        (
            lambda p: p.write(element("Document", "Text", value="old text", multiline=True), NOTEPAD, "new", "replace"),
            Tier.ASK,
            True,
        ),
        (lambda p: p.open_app("Windows PowerShell", "powershell.exe"), Tier.ASK, True),
        (lambda p: p.drag("report.docx", "Archive", EXPLORER), Tier.ASK, True),
        # Sending is strict, which a pause never skips either.
        (lambda p: p.click(element("Button", "Send"), OUTLOOK), Tier.ASK_STRICT, False),
    ],
)
def test_the_policy_marks_what_may_destroy_data(verdict, tier: Tier, lasting: bool) -> None:
    found: Verdict = verdict(Policy("do it"))
    assert found.tier is tier
    assert found.lasting is lasting


class Asker:
    """An interface that records the questions it was asked."""

    def __init__(self, answer: bool = False) -> None:
        self.asked: list[Question] = []
        self._answer = answer

    def confirm(self, question: Question) -> bool:
        self.asked.append(question)
        return self._answer

    def highlight(self, *_args: object) -> None: ...
    def waiting(self, why: str = "") -> None: ...
    def resumed(self) -> None: ...
    def annotate(self, *_args: object) -> None: ...
    def clear_annotations(self) -> None: ...
    def show_numbers(self, *_args: object) -> None: ...
    def point(self, *_args: object) -> float:
        return 0.0


class Log:
    """The step log, kept in memory."""

    def __init__(self) -> None:
        self.entries: list[tuple[bool, bool, bool]] = []

    def confirmation(self, strict: bool, approved: bool, *, waived: bool = False) -> None:
        self.entries.append((strict, approved, waived))


def test_the_desktop_passes_on_that_a_question_may_destroy_data() -> None:
    asker = Asker()
    desktop = Desktop(None, None, Policy(""), asker, [])  # type: ignore[arg-type]
    outcome = desktop._approve(Verdict(Tier.ASK, "this may not be undone", 'Click "Delete"?', lasting=True))
    assert outcome is not None and outcome.status == "declined"
    assert asker.asked[0].lasting is True
    assert asker.asked[0].strict is False


def test_a_paused_question_is_answered_yes_without_being_shown_and_is_logged() -> None:
    waiver, _ = make_waiver()
    waiver.start(300)
    asker, log = Asker(), Log()
    recorded = _Recorded(asker, log, waiver)  # type: ignore[arg-type]
    assert recorded.confirm(ORDINARY) is True
    assert asker.asked == []
    assert log.entries == [(False, True, True)]


@pytest.mark.parametrize("question", [STRICT, LASTING])
def test_a_pause_still_shows_sending_and_destroying_questions(question: Question) -> None:
    waiver, _ = make_waiver()
    waiver.start(300)
    asker, log = Asker(answer=False), Log()
    recorded = _Recorded(asker, log, waiver)  # type: ignore[arg-type]
    assert recorded.confirm(question) is False
    assert asker.asked == [question]
    assert log.entries == [(question.strict, False, False)]


def test_without_a_pause_every_question_is_shown() -> None:
    waiver, _ = make_waiver()
    asker, log = Asker(answer=True), Log()
    recorded = _Recorded(asker, log, waiver)  # type: ignore[arg-type]
    assert recorded.confirm(ORDINARY) is True
    assert asker.asked == [ORDINARY]
    assert log.entries == [(False, True, False)]
