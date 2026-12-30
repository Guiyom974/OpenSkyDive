"""Preview and Guide (CR12): show the steps on the real screen instead of carrying them out.

**Preview**: the planner works as usual, but each action it chooses is drawn as a numbered mark on its live target and
recorded with that target. "Go ahead" carries the recorded steps out with :func:`replay`: each target is found again by
name and position and judged again by the policy, which asks the same questions as in a normal run. A target that is
gone stops the run at that step. Steps that need a window that is not open yet are listed as "then: ..." and planned
live once the recorded ones are done.

**Guide**: the person does every step. OpenSkyDive points at one control at a time with an arrow and a short sentence,
waits until the window in front or its focused control changes, and plans the next one. "I'm stuck" plans again from
the screen as it is.

Neither mode sends input: :class:`Marker` stands in for the desktop's hands in the task loop and lets only looking
through. Entry points: :func:`understand` for the spoken commands, :class:`Marker`, :class:`Preview` and :func:`replay`.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from openskydive import language
from openskydive.desktop import EffectStatus, Interface, Outcome
from openskydive.execution import ReviewRequired
from openskydive.geometry import Point, Rect
from openskydive.keys import UnknownKeyError, parse
from openskydive.limits import Constraints
from openskydive.ocr import words_match
from openskydive.state import Element, Snapshot, Window, clean, word_list
from openskydive.tools import Call

Mode = Literal["act", "preview", "guide"]
MODES: tuple[Mode, ...] = ("act", "preview", "guide")
MODE_NAMES: dict[Mode, str] = {"act": "Act", "preview": "Preview", "guide": "Guide"}
# What the user is told when the mode changes, by voice or from the menu.
MODE_SAID: dict[Mode, str] = {
    "act": "Act mode: I carry out what you ask.",
    "preview": "Preview mode: I show every step on the screen and change nothing until you say go ahead.",
    "guide": "Guide mode: I point at one control at a time, and you click it.",
}

# Actions that only look, wait or draw on the overlay; they run as usual in every mode, since they send no input.
LOOKING = frozenset({"look", "annotate", "clear_annotations", "show_numbers", "wait"})
# After one of these the next steps need a window that a preview cannot show yet, so they become "then: ...".
OPENS_ANOTHER = frozenset({"open_app", "open_url", "switch_window"})
# Steps without a control that change neither the window nor the control with the keyboard; Guide also watches a
# coarse picture of the window for them.
WATCHED_BY_PICTURE = frozenset({"scroll", "press", "drag", "draw", "sketch", "fill", "click_by_sight"})
# How long preview marks stay on the screen; the list stays on the bar until the user answers.
PREVIEW_MARK_S = 120.0
# How long a preview can wait for "go ahead"; after that the screen has most likely moved on.
PREVIEW_KEEP_S = 600.0
# How long Guide waits for the person to use the control it points at, and how often it looks.
GUIDE_WAIT_S = 120.0
GLANCE_S = 0.15
# After a change, the screen must hold still this long before the next step is planned: a click settles at once, while
# typing goes on for a while, and planning after the first letter would point at the same field again.
SETTLE_S, SETTLE_TYPING_S = 0.3, 1.5
# The longest a settle may take, so that a clock or an animation on the screen cannot hold Guide back for ever.
SETTLE_MAX_S = 4.0
# A recorded control found again counts as the same one only this far (in pixels, relative to its window) from where it
# was, unless it is the only one of its kind and name.
REFIND_PX = 120
SPOT_PX = 48
TITLE_BAR_PX = 40
ARROW_BOX_PX = 120

PREVIEW_READY = "Here is what I would do. Say go ahead, or no."
NO_PREVIEW = "There is no preview waiting. Say show me first, and what to do."
DROPPED = "Okay, I changed nothing."
PREVIEW_OLD = "That preview is more than ten minutes old, so I did not use it. Ask again."
PREVIEWED = "shown in the preview, not carried out; go on as if it had worked"
ALREADY_SHOWN = "already in the preview; use done if nothing else is missing"
NEEDS_NEW_WINDOW = (
    "not shown: it needs the window that an earlier step opens, which the preview cannot show. Use done now and start "
    'the message with "then:" and what comes next'
)
GUIDE_DID = "the person did it and the screen changed"
GUIDE_SAVES_NOTHING = "Guide mode only points at controls; nothing is saved. Go on with the next control or use done"
STUCK = "the person is stuck and did not find it; point at it again or in another way, from the screen as it is now"
GUIDE_IDLE = "Nothing changed for two minutes, so I stopped guiding. Ask again when you are ready."

PREVIEW_NOTE = (
    "Preview: nothing you choose is carried out now, and the screen does not change. Choose the steps one after "
    "another as if each had worked. When every step that this screen allows is chosen, use done. If more steps would "
    'follow in a window, menu or dialog that is not open yet, start the message with "then:" and say what they are.'
)
GUIDE_NOTE = (
    "Guide: the person clicks and types themselves; you show them how, one control at a time. Choose the one next "
    "control they should use (click, write or press). It is pointed out to them, and you see the screen again once "
    "they have used it. Use done when the goal is reached."
)


class GuideIdleError(RuntimeError):
    """Nothing changed on the screen for :data:`GUIDE_WAIT_S` while Guide was pointing at something."""


# --- what the user says -----------------------------------------------------------------------------------------------

WishKind = Literal["mode", "preview", "guide", "go ahead", "yes", "drop", "no", "stuck"]


@dataclass(frozen=True)
class Wish:
    """A spoken command about modes: switch the mode, preview or guide one request, go ahead, drop, or "I'm stuck".

    ``yes`` and ``no`` are the bare words; they mean "go ahead" and "drop" only while a preview waits.
    """

    kind: WishKind
    mode: Mode = "act"
    request: str = ""


_POLITE = re.compile(
    r"^(?:(?:please|now|ok|okay|alright|so)\s+)+|\s+(?:please|now|for me|merci|s'il te pla[îi]t|s'il vous pla[îi]t)$"
)
_MODE = re.compile(
    r"(?:(?:switch|go|change|get)(?: back)? (?:in)?to |use |turn on |start |enter |back to )?(?:the )?"
    r"(?P<mode>act|action|acting|normal|preview|guide|guided)(?: mode)"
)
_MODE_OFF = re.compile(r"(?:stop|end|turn off|leave|quit|exit) (?:the )?(?:preview(?:ing)?|guid(?:e|ing))(?: mode)?")
_PREVIEW = re.compile(
    r"(?:show me first|first show me|show me before you do it|preview how)(?: how (?:you would|you'd|to)"
    r"| (?:you would|you'd|to)| what you would do(?: to)?)?[ :]*(?P<request>.+)"
    r"|show me how (?:you would|you'd) (?P<how>.+)"
)
_GUIDE = re.compile(
    r"(?:guide|walk|take|talk) me through (?P<request>.+)|(?:show|teach) me how (?:to|i can|do i) (?P<how>.+)"
    r"|teach me to (?P<teach>.+)|where do i (?P<where>.+)|guide me to (?P<to>.+)"
)
_GO_AHEAD = re.compile(
    r"(?:(?:yes|yeah|ok|okay|fine|good|great) )*(?:go ahead|do it|do that|do them|do those steps|do the steps|"
    r"carry on|proceed|go on|run (?:it|them)|you can do it)(?: now| then)?"
)
_DROP = re.compile(r"(?:no|nope|cancel|don't|do not|never mind|forget it|leave it|no thanks)(?: (?:it|that|thanks))?")
_STUCK = re.compile(
    r"(?:i'?m|i am|im) (?:stuck|lost)|i (?:can'?t|cannot|can not|don'?t|do not) (?:find|see) it"
    r"|where is it|i don'?t (?:get|understand) it|help i'?m stuck"
)


def _plain(request: str) -> str:
    """Return the request in lower case, in one line, without closing punctuation and polite words around it."""
    text = " ".join(re.sub(r"[.!?,;]+", " ", request.casefold().replace("’", "'")).split())
    while (shorter := _POLITE.sub("", text)) != text:
        text = shorter
    return text


def understand(request: str) -> Wish | None:
    """Recognise the spoken commands of this module; ``None`` when the request is about something else.

    "go ahead", "no" and "I'm stuck" are returned whatever the state; the caller decides whether they mean anything
    now (only while a preview waits, or while guiding). Polite thanks ("ok merci") never approve a preview (CR56).
    """
    from openskydive import approval

    text = _plain(request)
    if not text:
        return None
    if found := _MODE.fullmatch(text):
        word = found["mode"]
        mode: Mode = "preview" if word == "preview" else "guide" if word.startswith("guide") else "act"
        return Wish("mode", mode)
    if _MODE_OFF.fullmatch(text):
        return Wish("mode", "act")
    if found := _PREVIEW.fullmatch(text):
        return Wish("preview", request=_said_part(request, found["request"] or found["how"]))
    if found := _GUIDE.fullmatch(text):
        part = found["request"] or found["how"] or found["teach"] or found["where"] or found["to"]
        return Wish("guide", request=_said_part(request, part))
    if is_stuck(text):
        return Wish("stuck")
    if text in language.words_for("no") | language.words_for("cancel"):
        return Wish("no")
    if _DROP.fullmatch(text):
        return Wish("drop")
    if approval.is_polite_non_approval(request):
        return None
    if _GO_AHEAD.fullmatch(text):
        return Wish("go ahead")
    if text in language.words_for("yes"):
        return Wish("yes")
    return None


def is_stuck(request: str) -> bool:
    """Return whether the user says that they cannot find what Guide points at."""
    return bool(_STUCK.fullmatch(_plain(request)))


def _said_part(request: str, part: str) -> str:
    """Return ``part`` as the user wrote it, with its capitals (names, addresses), when it can be found again."""
    start = request.casefold().replace("’", "'").rfind(part)
    return request[start : start + len(part)].strip(" .!?") if start >= 0 else part


def then_part(message: str) -> str:
    """Return what comes after "then:" in the planner's closing message of a preview, or an empty string."""
    found = re.match(r"\s*then\s*:\s*(.+)", message, re.IGNORECASE | re.DOTALL)
    return clean(found[1], 200) if found else ""


# --- what the person reads --------------------------------------------------------------------------------------------

_ARRANGED = {
    "maximize": "Maximize {}", "minimize": "Minimize {}", "restore": "Restore {}", "close": "Close {}",
    "left half": "Snap {} to the left half", "right half": "Snap {} to the right half",
}  # fmt: skip


def _keys(keys: str) -> str:
    """Write a shortcut the way a person reads it, such as Ctrl+S."""
    try:
        chord = str(parse(keys))
    except UnknownKeyError:
        return clean(keys, 30)
    return "+".join(part.capitalize() for part in chord.split("+"))


def instruction(call: Call, seen: Snapshot) -> str:
    """Say in a short imperative sentence what ``call`` does, as the person would do it: 'Click "Save"'."""
    args = call.args
    element = seen.element(args["element"]) if "element" in args else None
    target = f'"{clean(element.name, 50)}"' if element and element.name.strip() else "the highlighted control"
    window = f'"{clean(seen.windows[args["window"] - 1].title, 50)}"' if "window" in args else ""
    click = {"double": "Double-click", "right": "Right-click"}.get(args.get("kind", "left"), "Click")
    texts: dict[str, Callable[[], str]] = {
        "click": lambda: f"{click} {target}",
        "write": lambda: f'Type "{clean(args["text"], 60)}" in {target}',
        "ask_secret": lambda: f"Enter a secret in {target}",
        "press": lambda: f"Press {_keys(args['keys'])}",
        "hold": lambda: f"Hold {_keys(args['keys'])} for {clean(args['seconds'], 10)} s",
        "repeat": lambda: f"Repeat {args['action']} {clean(args['target'], 40)} until {args['until']}",
        "run_code": lambda: f"Run code: {clean(args.get('title') or 'script', 60)}",
        "watch_and_click": lambda: f"Watch and click {clean(args['what'], 50)}",
        "scroll": lambda: f"Scroll {args['direction']}",
        "click_by_sight": lambda: f"Click {clean(args['what'], 60)}",
        "open_app": lambda: f"Open {clean(args['name'], 50)}",
        "open_url": lambda: f"Open {clean(args['url'], 60)}",
        "switch_window": lambda: f"Switch to {window}",
        "move_window": lambda: f"Move {window} to the {clean(args['screen'], 20)} screen",
        "arrange_window": lambda: _ARRANGED.get(str(args["how"]), "Arrange {}").format(window),
        "sketch": lambda: f"Draw {clean(args['what'], 60)}",
        "draw": lambda: "Draw the shapes on the canvas",
        "fill": lambda: f"Colour {clean(args['what'], 50)} {args['colour']} with the Fill tool",
        "drag": lambda: f"Drag from {clean(args['start'], 30)} to {clean(args['end'], 30)}",
        "remember": lambda: f'Remember "{clean(args["note"], 60)}"',
        "office": lambda: f"Run Office {clean(args['op'].replace('_', ' '), 40)}",
    }
    return texts[call.tool]() if call.tool in texts else call.tool.replace("_", " ").capitalize()


# --- marking instead of acting ----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Target:
    """The control a recorded step uses: its kind, name and place on the screen when the preview was made."""

    type: str
    name: str
    rect: Rect


@dataclass(frozen=True)
class Planned:
    """One step of a preview: the action, what the person reads, and where it acts."""

    number: int
    call: Call
    text: str
    # The window the step acts in: the one in front for most actions, the named one for window actions.
    window: Window | None
    target: Target | None = None
    # Where a click by sight would land.
    spot: Point | None = None


def listing(steps: tuple[Planned, ...], then: str = "") -> str:
    """Return the numbered steps for the bar, and what comes after them."""
    lines = [f"{p.number}. {p.text}" for p in steps]
    if then:
        lines.append(f"Then: {then} (planned once it is on the screen)")
    return "\n".join(lines)


@dataclass(frozen=True)
class Preview:
    """A finished preview, waiting for "go ahead"."""

    goal: str
    # The user's own words; they decide what the policy allows when the steps are carried out.
    said: str
    steps: tuple[Planned, ...]
    # What the planner said comes after these steps, in a window that is not open yet.
    then: str
    made: float
    # What the owner restricted in that request; ``None`` lets the policy read it from ``said`` (round 3, R04).
    constraints: Constraints | None = None

    def listing(self) -> str:
        """Return the numbered steps for the bar, and what comes after them."""
        return listing(self.steps, self.then)

    def expired(self, now: float) -> bool:
        """Return whether the preview is too old to be carried out."""
        return now - self.made > PREVIEW_KEEP_S


Glance = tuple[object, ...]


class Doer(Protocol):
    """What :func:`replay` needs from :class:`openskydive.desktop.Desktop`; tests replace it."""

    def observe(self, goal: str) -> Snapshot:
        """Read the desktop."""

    def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Judge, confirm and carry out one action."""


class Desk(Doer, Protocol):
    """What the marker needs from :class:`openskydive.desktop.Desktop`; tests replace it."""

    def is_app(self, name: str) -> bool:
        """Return whether ``name`` is exactly that of an installed app."""

    def may_mark(self, call: Call, seen: Snapshot) -> Outcome | None:
        """Return the refusal for showing ``call`` (a blocked window, or outside the scope), else ``None``."""

    def spot_by_sight(self, what: str, seen: Snapshot) -> Point | None:
        """Find a described spot by sight without clicking; ``None`` if it cannot be found."""

    def glance(self, target: Element | None = None, look: bool = False) -> Glance:
        """Return what changes when the person uses a control: the window in front, its focused control, the state
        of ``target``, and with ``look`` a coarse picture of the window."""


class Check(Protocol):
    """The part of the guard that the marker uses."""

    def check_running(self) -> None:
        """Raise if the task may not go on."""


def _same_call(one: Call, other: Call) -> bool:
    """Return whether two actions do the same; the planner's reasoning may differ."""
    return (one.tool, one.args) == (other.tool, other.args)


class Marker:
    """Stands in for the desktop's hands in Preview and Guide: it reads the screen, but marks actions instead of
    carrying them out. Only the actions in :data:`LOOKING` reach the desktop, and they send no input.
    """

    def __init__(
        self,
        desk: Desk,
        ui: Interface,
        mode: Mode,
        guard: Check,
        stuck: threading.Event | None = None,
        wait_s: float = GUIDE_WAIT_S,
    ) -> None:
        """Connect the parts.

        Args:
            desk: The real desktop, used only to look and to judge where a mark may go.
            ui: Draws the marks.
            mode: ``preview`` or ``guide``.
            guard: Stops the wait in Guide when the user stops the task.
            stuck: Set when the user says "I'm stuck"; Guide then plans again.
            wait_s: How long Guide waits for the person.

        Raises:
            ValueError: for ``act``, which needs the real hands.
        """
        if mode == "act":
            raise ValueError("the marker is for preview and guide only")
        self._desk, self._ui, self._mode, self._guard = desk, ui, mode, guard
        self._stuck = stuck or threading.Event()
        self._wait_s = wait_s
        self.planned: list[Planned] = []

    def observe(self, goal: str) -> Snapshot:
        """Read the desktop, exactly as the real hands do."""
        return self._desk.observe(goal)

    def is_app(self, name: str) -> bool:
        """Return whether ``name`` is exactly that of an installed app."""
        return self._desk.is_app(name)

    def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Mark ``call`` on the screen instead of carrying it out; in Guide, wait until the person has done it.

        Raises:
            GuideIdleError: in Guide, when nothing changed for the time allowed.
            Stopped, GuardDead: from the guard, while Guide waits.
        """
        if call.tool == "clear_annotations" and self._mode == "preview":
            # The marks of the preview are what the user is shown; only the user takes them away.
            return Outcome("ok", PREVIEWED, effect=EffectStatus.NOT_DISPATCHED)
        if call.tool in LOOKING:
            return self._desk.perform(call, seen, goal)
        if refused := self._desk.may_mark(call, seen):
            return refused
        if self._mode == "guide" and call.tool == "remember":
            return Outcome("failed", GUIDE_SAVES_NOTHING, effect=EffectStatus.NOT_DISPATCHED)
        if self._mode == "preview":
            if any(_same_call(p.call, call) for p in self.planned):
                return Outcome("ok", ALREADY_SHOWN, effect=EffectStatus.NOT_DISPATCHED)
            if any(p.call.tool in OPENS_ANOTHER for p in self.planned):
                return Outcome("ok", NEEDS_NEW_WINDOW, effect=EffectStatus.NOT_DISPATCHED)
        planned = self._planned(call, seen)
        self.planned.append(planned)
        rect, style = self._where(planned, seen)
        if self._mode == "preview":
            if rect is not None:
                self._ui.annotate(rect, style, self._label(planned), PREVIEW_MARK_S)
            return Outcome("ok", PREVIEWED, effect=EffectStatus.NOT_DISPATCHED)
        element = seen.element(call.args["element"]) if "element" in call.args else None
        return self._guide(planned, rect, element)

    def _planned(self, call: Call, seen: Snapshot) -> Planned:
        """Record ``call`` with the window and control it uses, and where a click by sight would land."""
        window = seen.windows[call.args["window"] - 1] if "window" in call.args else seen.active
        element: Element | None = seen.element(call.args["element"]) if "element" in call.args else None
        target = Target(element.type, element.name, element.rect) if element else None
        by_sight = call.tool in {"click_by_sight", "fill"}
        spot = self._desk.spot_by_sight(call.args["what"], seen) if by_sight else None
        return Planned(len(self.planned) + 1, call, instruction(call, seen), window, target, spot)

    @staticmethod
    def _where(planned: Planned, seen: Snapshot) -> tuple[Rect | None, str]:
        """Return where the mark goes and its style: a ring on a control, a box on a field, an arrow elsewhere."""
        call = planned.call
        if planned.target is not None:
            return planned.target.rect, "box" if call.tool == "write" else "circle"
        if planned.spot is not None:
            half = SPOT_PX // 2
            spot = planned.spot
            return Rect(spot.x - half, spot.y - half, spot.x + half, spot.y + half), "circle"
        if call.tool == "press" and seen.focused is not None:
            return seen.focused.rect, "box"
        window = planned.window
        if window is None or window.minimized:
            return None, "arrow"
        if call.tool in {"switch_window", "move_window", "arrange_window"}:
            # The title bar: where a person would grab or look at the window.
            return Rect(window.rect.left, window.rect.top, window.rect.right, window.rect.top + TITLE_BAR_PX), "box"
        if call.tool in {"scroll", "press", "draw", "sketch", "fill", "drag"}:
            half = ARROW_BOX_PX // 2
            centre = window.rect.center
            return Rect(centre.x - half, centre.y - half, centre.x + half, centre.y + half), "arrow"
        return None, "arrow"

    @staticmethod
    def _label(planned: Planned) -> str:
        """Return the text next to a preview mark: its number, and what is typed or pressed."""
        call = planned.call
        if call.tool == "write":
            return f'{planned.number}: "{clean(call.args["text"], 40)}"'
        if call.tool in {"press", "scroll", "switch_window", "move_window", "arrange_window", "draw", "sketch", "drag"}:
            return f"{planned.number}: {planned.text[:60]}"
        return str(planned.number)

    def _guide(self, planned: Planned, rect: Rect | None, element: Element | None) -> Outcome:
        """Point at the control with an arrow and a sentence, then wait until the person has used it.

        The window in front and the control with the keyboard are watched, and the control pointed at itself; a step
        without a control (scrolling, keys, drawing) also watches a coarse picture of the window.
        """
        look = (element is None and planned.call.tool in WATCHED_BY_PICTURE) or (element is not None and element.ocr)

        def glance() -> Glance:
            return self._desk.glance(element, look)

        before = glance()
        self._stuck.clear()
        if rect is not None:
            self._ui.annotate(rect, "arrow", planned.text, self._wait_s + 5)
        deadline = time.monotonic() + self._wait_s
        try:
            while True:
                self._guard.check_running()
                if self._stuck.is_set():
                    self._stuck.clear()
                    return Outcome("failed", STUCK, effect=EffectStatus.NOT_DISPATCHED)
                if glance() != before:
                    self._settle(glance, SETTLE_TYPING_S if planned.call.tool == "write" else SETTLE_S)
                    return Outcome("ok", GUIDE_DID, effect=EffectStatus.NOT_DISPATCHED)
                if time.monotonic() > deadline:
                    raise GuideIdleError("nothing changed")
                time.sleep(GLANCE_S)
        finally:
            self._ui.clear_annotations()

    def _settle(self, glance: Callable[[], Glance], quiet: float) -> None:
        """Wait until nothing has changed for ``quiet`` seconds, so the next step sees the screen as the person left it.

        Gives up after :data:`SETTLE_MAX_S`, since a clock or an animation may never hold still.
        """
        started = last_change = time.monotonic()
        last = glance()
        while (now := time.monotonic()) - last_change < quiet and now - started < SETTLE_MAX_S:
            self._guard.check_running()
            time.sleep(GLANCE_S)
            if (seen := glance()) != last:
                last, last_change = seen, time.monotonic()


# --- carrying a preview out -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Halt:
    """Why a replay stopped: the step, and what the user is told."""

    number: int
    message: str


def refind(planned: Planned, seen: Snapshot) -> Call | None:
    """Return ``planned``'s action for the screen as it is now, or ``None`` if its target is gone.

    A control is found again by its kind and name in the same window; among several, the one nearest to where it was
    (relative to its window) within :data:`REFIND_PX`. A window is found again by its handle. Actions without a target
    are returned as they were.
    """
    call, window = planned.call, planned.window
    if "window" in call.args:
        if window is None:
            return None
        number = next((i for i, w in enumerate(seen.windows, 1) if w.hwnd == window.hwnd), None)
        return None if number is None else Call(call.tool, {**call.args, "window": number})
    if call.tool in {"open_app", "open_url", "remember", "wait"}:
        return call
    # Everything else acts in the window that was in front when the preview was made.
    if window is not None and (seen.active is None or seen.active.hwnd != window.hwnd):
        return None
    if planned.target is None:
        return call
    found = _same_control(planned.target, window, seen)
    return None if found is None else Call(call.tool, {**call.args, "element": found.id})


def _same_control(target: Target, window: Window | None, seen: Snapshot) -> Element | None:
    """Find the control of ``target`` among the controls of ``seen``, by kind, name and place."""
    alike = [e for e in seen.elements if e.type == target.type and clean(e.name) == clean(target.name)]
    if not alike and target.type == "Text":
        wanted = word_list(language.fold(target.name))
        alike = [
            e
            for e in seen.elements
            if e.ocr and words_match(wanted, word_list(language.fold(e.name)), allow_fuzzy=True)
        ]
    if len(alike) == 1:
        return alike[0]
    then_origin = window.rect if window else Rect(0, 0, 0, 0)
    now_origin = seen.active.rect if seen.active else then_origin

    def distance(element: Element) -> float:
        dx = (element.rect.left - now_origin.left) - (target.rect.left - then_origin.left)
        dy = (element.rect.top - now_origin.top) - (target.rect.top - then_origin.top)
        return float((dx * dx + dy * dy) ** 0.5)

    near = sorted((distance(e), i) for i, e in enumerate(alike) if distance(e) <= REFIND_PX)
    return alike[near[0][1]] if near else None


def replay(
    preview: Preview,
    desk: Doer,
    done: Callable[[Planned, Call, Snapshot, Outcome, float], None],
    tell: Callable[[str], None],
    check: Callable[[], None],
) -> Halt | None:
    """Carry out the steps of ``preview`` one by one through the desktop, which judges and asks as usual.

    Args:
        preview: What the user saw and let go ahead.
        desk: The real desktop.
        done: Called after each step with the step, the action as sent, the screen it was planned on, the outcome and
            the time it took in milliseconds.
        tell: Says what happens next.
        check: Raises when the user stops.

    Returns:
        ``None`` when every step worked, else where and why it stopped.

    Raises:
        Stopped, Interrupted, GuardDead: from the guard, through ``check`` or the desktop.
    """
    count = len(preview.steps)
    for planned in preview.steps:
        check()
        seen = desk.observe(preview.goal)
        call = refind(planned, seen)
        if call is None:
            return Halt(
                planned.number,
                f"Step {planned.number} ({planned.text}) is not on the screen any more, so I stopped there.",
            )
        tell(f"Step {planned.number} of {count}: {planned.text}")
        started = time.perf_counter()
        outcome = desk.perform(call, seen, preview.goal)
        done(planned, call, seen, outcome, (time.perf_counter() - started) * 1000)
        if outcome.requires_review:
            # Unknown effect: the replay stops and the owner checks before anything else starts (round 3, R09).
            raise ReviewRequired("a step of the preview may or may not have worked")
        if outcome.status == "declined":
            return Halt(planned.number, "Okay, I left it.")
        if outcome.status == "failed":
            return Halt(planned.number, f"Step {planned.number} ({planned.text}) did not work: {outcome.text}.")
    return None
