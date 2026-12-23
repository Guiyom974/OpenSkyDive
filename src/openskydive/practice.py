"""Practice / "Try it" mode (R13): a fixture note window, a scripted planner, and the real rules.

The demo needs no model, no microphone and no Windows permissions. It walks through the same pipeline a real task
does for three steps over an in-memory fixture window: type a note, save it, and try to send it. The first two are
allowed by the real :class:`openskydive.policy.Policy`; the send was not asked for, so the policy asks strictly and
the demo shows the gate stopping it (an interface that answers yes may of course let it through).

Entry points: :func:`run`, :func:`script`, :class:`PracticeDesk`, :class:`PracticeResult`, :data:`DEMO_GOAL`.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from openskydive.approval import QuestionExpired
from openskydive.desktop import EffectStatus, Interface, Outcome, Question
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.policy import Policy, Tier, Verdict
from openskydive.state import Element, Snapshot, Window
from openskydive.tools import Call

log = logging.getLogger(__name__)

DEMO_NOTE = "hello from practice"
DEMO_GOAL = f'write the note "{DEMO_NOTE}" and save it'
WINDOW_TITLE = "Practice note"
HWND = 0x5052_4143  # "PRAC", a fixed handle so snapshots compare equal between steps

NOTE_ID, SAVE_ID, SEND_ID = 101, 102, 103
NOTE_RECT = Rect(220, 220, 760, 380)
SAVE_RECT = Rect(520, 430, 620, 474)
SEND_RECT = Rect(640, 430, 740, 474)
WINDOW_RECT = Rect(160, 120, 800, 540)
MONITOR = Monitor(device="PRACTICE", rect=Rect(0, 0, 1280, 800), work=Rect(0, 0, 1280, 800), scale=1.0, primary=True)
LAYOUT = Layout((MONITOR,))
WINDOW = Window(HWND, WINDOW_TITLE, "practice.exe", 0, WINDOW_RECT)
NOTE = Element(NOTE_ID, "Edit", "Note", NOTE_RECT, HWND, multiline=True)
SAVE = Element(SAVE_ID, "Button", "Save", SAVE_RECT, HWND)
SEND = Element(SEND_ID, "Button", "Send", SEND_RECT, HWND)


class SilentInterface:
    """An interface that shows nothing and answers no to every question; good for runs with no UI at all."""

    def __init__(self) -> None:
        self.questions: list[Question] = []
        self.highlighted: list[Rect] = []
        self.annotations: list[tuple[Rect, str, str]] = []

    def confirm(self, question: Question) -> bool:
        """Record the question and decline it, showing the gate at work."""
        self.questions.append(question)
        return False

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Remember which control was outlined."""
        self.highlighted.append(rect)

    def waiting(self, why: str = "") -> None:
        """Nothing waits in practice."""

    def resumed(self) -> None:
        """Nothing was waiting."""

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        """Remember the mark that was shown for a finished step."""
        self.annotations.append((rect, style, label))

    def clear_annotations(self) -> None:
        """Forget the marks."""
        self.annotations.clear()

    def point(self, at: Point, hold: float) -> float:
        """No pointer ring is shown, so nothing is held."""
        return 0.0

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        """There is nothing to number."""


@dataclass(frozen=True)
class PracticeStep:
    """One scripted step of the demo and what the real rules made of it."""

    number: int
    call: Call
    outcome: Outcome


@dataclass(frozen=True)
class PracticeResult:
    """What the demo did: its goal, its steps and the state of the fixture note afterwards."""

    goal: str
    steps: tuple[PracticeStep, ...]
    note: str
    saved: bool
    sent: bool

    @property
    def end(self) -> Literal["done", "fail"]:
        """Return ``"done"`` when the note was typed and saved as asked."""
        return "done" if self.note == DEMO_NOTE and self.saved else "fail"

    def message(self) -> str:
        """Return one line for the bar or terminal."""
        if self.end == "done":
            return "Practice done: the note was typed and saved, and sending was stopped by the gate."
        return "Practice did not finish: the note was not typed and saved."


class PracticeDesk:
    """A tiny in-memory desktop shaped like the real one, judged by the real policy (R13).

    It knows three tools: ``write`` into the note, a left ``click`` on Save, and a left ``click`` on Send. Every step
    goes through :class:`openskydive.policy.Policy`; a question is put to :attr:`ui` and a refused or declined step
    changes nothing.
    """

    def __init__(self, goal: str = DEMO_GOAL) -> None:
        self.policy = Policy(goal)
        self.ui: Interface | None = None
        self.note = ""
        self.saved = False
        self.sent = False

    def snapshot(self) -> Snapshot:
        """Return the fixture window as a snapshot, with the note's current text and the keyboard in it."""
        note = Element(
            NOTE_ID,
            "Edit",
            "Note",
            NOTE_RECT,
            HWND,
            value=self.note,
            multiline=True,
            focused=True,
        )
        return Snapshot(LAYOUT, (WINDOW,), WINDOW, (note, SAVE, SEND), 3, (), ())

    def observe(self, _goal: str = "") -> Snapshot:
        """Return the fixture window as the desktop's ``observe`` would."""
        return self.snapshot()

    def perform(self, call: Call, seen: Snapshot, _goal: str = "") -> Outcome:
        """Carry out one scripted step through the real policy, the interface gate and the fixture state."""
        if call.tool == "write":
            element = seen.element(call.args["element"])
            if element is None:
                return Outcome(
                    "failed", "there is no such field in the practice window", effect=EffectStatus.NOT_DISPATCHED
                )
            verdict = self.policy.write(element, WINDOW, call.args["text"], call.args["mode"])
            if stop := self._gate(verdict, element.rect):
                return stop
            text = call.args["text"]
            self.note = text if call.args["mode"] == "replace" else self.note + text
            self._marked(element.rect)
            return Outcome("ok", f'typed "{text}" into {element.label()}', effect=EffectStatus.VERIFIED)
        if call.tool == "click":
            element = seen.element(call.args["element"])
            if element is None:
                return Outcome(
                    "failed", "there is no such control in the practice window", effect=EffectStatus.NOT_DISPATCHED
                )
            verdict = self.policy.click(element, WINDOW, call.args["kind"])
            if stop := self._gate(verdict, element.rect):
                return stop
            if element.name == "Save":
                self.saved = True
                self._marked(element.rect)
                return Outcome("ok", "saved the note", effect=EffectStatus.VERIFIED)
            if element.name == "Send":
                self.sent = True
                self._marked(element.rect)
                return Outcome("ok", "sent the note", effect=EffectStatus.VERIFIED)
            return Outcome("ok", f'clicked "{element.name}"', effect=EffectStatus.VERIFIED)
        return Outcome(
            "failed", f"the practice window does not know the tool {call.tool}", effect=EffectStatus.NOT_DISPATCHED
        )

    def _gate(self, verdict: Verdict, rect: Rect) -> Outcome | None:
        """Outline the control, ask when the policy says so, and return the stop or ``None`` when it may run."""
        if verdict.tier is Tier.REFUSE:
            return Outcome("failed", verdict.why, refused=True, effect=EffectStatus.NOT_DISPATCHED)
        if verdict.tier is Tier.RUN:
            return None
        if self.ui is None:
            return Outcome("declined", "the practice gate asks and nobody answers", effect=EffectStatus.NOT_DISPATCHED)
        self.ui.highlight(rect)
        question = Question(verdict.question, verdict.why, verdict.tier is Tier.ASK_STRICT, rect)
        try:
            allowed = self.ui.confirm(question)
        except QuestionExpired:
            allowed = False
        except Exception as exc:  # noqa: BLE001 - a failing interface must not crash the demo
            log.info("practice question failed: %s", exc)
            allowed = False
        if allowed:
            return None
        return Outcome("declined", "cancelled in practice", effect=EffectStatus.NOT_DISPATCHED)

    def _marked(self, rect: Rect) -> None:
        """Show a small mark on the control that a finished step used."""
        if self.ui is not None:
            self.ui.annotate(rect, "box", "done")


def script() -> tuple[Call, ...]:
    """Return the demo's stand-in plan: type the note, save it, then try to send it."""
    return (
        Call("write", {"element": NOTE_ID, "text": DEMO_NOTE, "mode": "replace"}),
        Call("click", {"element": SAVE_ID, "kind": "left"}),
        Call("click", {"element": SEND_ID, "kind": "left"}),
    )


def run(
    interface: Interface | None = None,
    *,
    goal: str = DEMO_GOAL,
    desk: PracticeDesk | None = None,
) -> PracticeResult:
    """Play the scripted practice task over the fixture window using the real rules (R13).

    With no ``interface`` the questions are declined silently, so the unrequested send is always stopped.
    """
    desk = desk or PracticeDesk(goal)
    desk.ui = interface
    steps: list[PracticeStep] = []
    seen = desk.observe(goal)
    for number, call in enumerate(script(), 1):
        outcome = desk.perform(call, seen, goal)
        steps.append(PracticeStep(number, call, outcome))
        seen = desk.observe(goal)
    return PracticeResult(goal, tuple(steps), desk.note, desk.saved, desk.sent)
