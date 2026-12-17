"""Observes the desktop and carries out one planner action at a time: resolve, judge, confirm, act, verify.

Every side effect goes through :meth:`Desktop.perform`. It returns what visibly happened, in words the planner can use,
and never reports success for an action that changed nothing.
"""

from __future__ import annotations

import contextlib
import logging
import os
import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeVar

from openskydive import apps, screens, windows
from openskydive.composer import Composer, ComposerError
from openskydive.config import SPEED_PROFILES, SpeedProfile
from openskydive.decider import Decider, DeciderError
from openskydive.drawing import DrawSpecError, parse_shapes
from openskydive.errands import Mail
from openskydive.geometry import Point, Rect
from openskydive.grounder import Grounder, GrounderError
from openskydive.guard import Guard, Interrupted
from openskydive.inputs import InputError, Inputs
from openskydive.keys import UnknownKeyError, parse
from openskydive.memory import MemoryStore
from openskydive.pages import (
    BROWSERS,
    ComposeForm,
    Page,
    Site,
    compose_form,
    compose_url,
    suggestions,
    wants_sign_in,
)
from openskydive.policy import CALCULATORS, OUTWARD, RUN, Policy, Tier, Verdict
from openskydive.recent import Recent, worth_a_number
from openskydive.sketch import Figure, arrange, find_drawing, free_area, is_house_part, unknown_things
from openskydive.state import Element, Snapshot, Window, clean, show_breaks, words
from openskydive.tools import Call
from openskydive.uia import MAX_VALUE, Uia, UiaError, UiaTimeout

log = logging.getLogger(__name__)
T = TypeVar("T")

SETTLE_MAX_S = 2.0
APP_START_S = 12.0
SCROLL_NOTCHES, SCROLL_ALL_NOTCHES = 5, 60
# Below this, the decision model thinks the marked spot is not what was described, and the click is not made.
MATCH_MIN = 0.5
PIXELS_CHANGED = 0.002
# So much of the planned lines must really be on the sheet. Not all of it: a brush rounds off corners.
DRAWN_MIN = 0.9
# A new drawing needs this much of the sheet's height and width, or nobody could recognise it.
ROOM_MIN = 0.2
# How often the user may take the mouse during one drawing before it is given up.
MAX_PAUSES = 5
PAUSE_QUIET_S = 1.5
# Paint needs a moment to take the brush and to remove the frame of a selection.
BRUSH_READY_S = 0.15
_PENS = frozenset({"Brushes", "Pencil"})
# What Paint calls the pen colours; its yellow is hard to see on white.
_PAINT_COLOURS = {
    "black": "Black", "grey": "Gray", "brown": "Brown", "red": "Red", "orange": "Orange", "yellow": "Gold",
    "green": "Green", "blue": "Turquoise", "purple": "Purple", "pink": "Rose",
}  # fmt: skip
SPOT_PX, SPOT_CHANGED = 120, 0.01
PAGE_LOAD_S, REACTION_S = 25.0, 5.0
# A page with less text than this is still loading.
MIN_PIECES = 8
# Actions after which numbers on the screen still fit.
_LEAVES_SCREEN_ALONE = frozenset({"show_numbers", "look", "wait", "remember"})
# How closely a planned stroke is checked for windows lying over it.
STROKE_CHECK_PX = 24

# "declined" means that the user said no.
Status = Literal["ok", "unverified", "failed", "declined"]


@dataclass(frozen=True)
class Outcome:
    """What an action led to."""

    status: Status
    text: str
    # Something the user must hear even if the planner does not mention it.
    note: str = ""

    def __str__(self) -> str:
        return f"FAILED: {self.text}" if self.status in {"failed", "declined"} else self.text


@dataclass(frozen=True)
class Question:
    """A confirmation for the user. ``crop`` shows the spot when the target was found by sight."""

    text: str
    why: str
    strict: bool
    target: Rect | None = None
    crop: Any = None


class Interface(Protocol):
    """What the executor needs from the user interface."""

    def confirm(self, question: Question) -> bool:
        """Ask the user; return ``True`` only for an explicit, physical yes."""

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Outline the control that is about to be used, and cover neither it nor anything in ``also``."""

    def waiting(self) -> None:
        """Say that the assistant is waiting for the user to let go of mouse and keyboard."""

    def annotate(self, rect: Rect, style: str, label: str) -> None:
        """Show a click-through visual annotation around ``rect``."""

    def clear_annotations(self) -> None:
        """Hide any active visual annotations."""

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        """Put the numbers 1, 2, 3 and so on next to ``rects``, in place of any other annotations."""


class NeedsFreshLookError(RuntimeError):
    """The screen no longer matches what was planned or approved."""


def failed(text: str) -> Outcome:
    """Build an outcome for an action that did not work."""
    return Outcome("failed", text)


class Desktop:
    """Eyes and hands of the assistant for one task."""

    def __init__(
        self,
        guard: Guard,
        uia: Uia,
        policy: Policy,
        interface: Interface,
        installed: list[apps.App],
        grounder: Grounder | None = None,
        decider: Decider | None = None,
        speed: SpeedProfile | None = None,
        memory: MemoryStore | None = None,
        composer: Composer | None = None,
        recent: Recent | None = None,
    ) -> None:
        """Connect the parts; ``grounder`` and ``decider`` may be missing when GPU memory is short."""
        profile = speed or SPEED_PROFILES["balanced"]
        self._guard, self._uia, self._policy, self._ui = guard, uia, policy, interface
        self._inputs = Inputs(guard, profile)
        self._installed = installed
        self._grounder, self._decider = grounder, decider
        self._settle_wait = profile.settle_wait
        self._memory = memory
        self._composer = composer
        self._recent = recent or Recent()
        # Whether a colour of the current picture could not be chosen.
        self._pen_trouble = False
        # Only this process has windows of ours (the bar). Child processes must not be excluded: apps we start are some.
        self._own_pids = frozenset({os.getpid()})
        self._target = 0
        self._opened: set[int] = set()
        self._visited: set[int] = set()
        self._moved: set[int] = set()

    # --- observing ---------------------------------------------------------------------------------------------------

    def observe(self, goal: str, *, beyond: bool = True) -> Snapshot:
        """Read monitors, windows and the controls of the window being worked in.

        ``beyond`` also looks for controls that ``goal`` names and that are scrolled out of view.
        """
        layout = screens.read_layout()
        listed = windows.list_windows(self._own_pids)
        front = windows.foreground(self._own_pids)
        active = next((w for w in listed if w.hwnd == front), None)
        if active is None and front:
            # The front window may be a menu or dialog of a listed window; then that window is the active one.
            active = next((w for w in listed if front in windows.popups_of(w, self._own_pids)), None)
        if active is None:
            active = next((w for w in listed if w.hwnd == self._target and not w.minimized), None)
        elements: tuple[Element, ...] = ()
        total = 0
        if active is not None and not active.elevated:
            self._target = active.hwnd
            self._visited.add(active.hwnd)
            try:
                popups = windows.popups_of(active, self._own_pids)
                elements, total = self._uia.snapshot(active.hwnd, popups, goal, beyond=beyond)
            except UiaError as exc:
                log.info("no elements: %s", exc)
        return Snapshot(layout, tuple(listed), active, elements, total)

    def _settled(self, goal: str, before: Snapshot, wait_for_change: float) -> Snapshot:
        """Observe until two looks agree, giving a slow app ``wait_for_change`` seconds to react at all."""
        start, last = time.perf_counter(), before.signature()
        first_signature = last
        while True:
            self._guard.check_running()
            now = self.observe(goal, beyond=False)
            signature, elapsed = now.signature(), time.perf_counter() - start
            stable = signature == last
            changed = signature != first_signature
            if (stable and (changed or elapsed >= wait_for_change)) or elapsed >= max(SETTLE_MAX_S, wait_for_change):
                return now
            last = signature
            time.sleep(0.08)

    # --- acting ------------------------------------------------------------------------------------------------------

    def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Carry out ``call``, which was planned on ``seen``.

        Raises:
            Stopped, Interrupted, GuardDead: from the guard; the task loop handles them.
        """
        handler: Callable[[Call, Snapshot, str], Outcome] = getattr(self, f"_do_{call.tool}")
        if self._recent.numbers_shown and call.tool not in _LEAVES_SCREEN_ALONE:
            # They would stay where they are while the controls below them move.
            self._recent.hide()
            self._ui.clear_annotations()
        try:
            return handler(call, seen, goal)
        except NeedsFreshLookError as exc:
            return failed(str(exc))
        except InputError as exc:
            return failed(str(exc))
        except UiaTimeout:
            return Outcome("unverified", "the app did not answer in time; look at the current state before going on")
        except UiaError as exc:
            return failed(str(exc))

    def is_app(self, name: str) -> bool:
        """Return whether ``name`` is exactly that of an installed app."""
        return apps.is_exactly(name, self._installed)

    def _active(self, seen: Snapshot) -> Window:
        if seen.active is None:
            raise NeedsFreshLookError("no window is active; switch to one first")
        return seen.active

    def _approve(self, verdict: Verdict, target: Rect | None = None, crop: Any = None) -> Outcome | None:
        """Return ``None`` when the action may run, else the outcome that ends it."""
        if verdict.tier is Tier.REFUSE:
            return failed(f"not allowed: {verdict.why}")
        if verdict.tier is Tier.RUN:
            return None
        question = Question(verdict.question, verdict.why, verdict.tier is Tier.ASK_STRICT, target, crop)
        if not self._ui.confirm(question):
            return Outcome("declined", "the user said no. Do not try this again; use another way or finish")
        self._policy.grant(verdict)
        return None

    def _ready(self, window: Window) -> float:
        """Wait for the user to pause, bring ``window`` to the front, and return the start time for the guard."""
        self._guard.wait_idle(on_wait=self._ui.waiting)
        front = windows.foreground(self._own_pids)
        if (
            front != window.hwnd
            and front not in windows.popups_of(window, self._own_pids)
            and not windows.focus(window.hwnd)
        ):
            raise InputError(f'"{clean(window.title)}" did not come to the front')
        return time.perf_counter()

    def _recheck(self, element: Element) -> Element:
        """Read the control again, scrolling it into view if needed, and make sure it is still the one chosen."""
        if element.offscreen:
            self._uia.scroll_into_view(element)
        now = self._uia.live(element)
        if not now.same_as(element):
            raise NeedsFreshLookError("the screen changed before I could act")
        return now

    def _require_same_window(self, window: Window) -> None:
        if not windows.exists(window.hwnd) or windows.describe(window.hwnd).title != window.title:
            raise NeedsFreshLookError("the window changed before I could act")

    def _do_click(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        chosen = seen.element(call.args["element"])
        assert chosen is not None  # noqa: S101 - the number was checked against this snapshot
        kind = call.args["kind"]
        element = self._recheck(chosen)
        self._ui.highlight(element.rect)
        verdict = self._policy.click(element, window, kind, picked=self._recent.was_picked(chosen))
        if stop := self._approve(verdict, element.rect):
            return stop
        if verdict is not RUN:
            element = self._recheck(chosen)
            self._require_same_window(window)
        since = self._ready(window)
        before = self._pixels(window)
        self._guard.check(since)
        if element.type == "Document" and kind != "right":
            # The middle of a page can be any button or link, so a page gets the keyboard without the mouse.
            self._uia.focus(element)
            return Outcome("ok", f"{element.label()} has the keyboard now; write text or press keys")
        done = self._uia.activate(element) if kind == "left" else None
        if done is None:
            self._click_at(element, window, kind, since)
        outcome = self._verify(seen, goal, before, element)
        if outcome.status == "failed" and self._policy.user_named(element.name):
            # The user asked for exactly this control, so it is done even if the app shows no reaction.
            return Outcome(
                "unverified", "clicked once as asked; the app shows no visible reaction, which can be normal"
            )
        if kind == "left" and window.exe.casefold() == "explorer.exe" and element.type in {"ListItem", "DataItem"}:
            return Outcome(outcome.status, f"{outcome.text}, but not opened; kind=double opens it")
        return outcome

    def _click_at(self, element: Element, window: Window, kind: str, since: float) -> None:
        """Click a control at a point where nothing lies over it, its middle if possible."""
        layout = screens.read_layout()
        for attempt in range(2):
            visible = layout.visible_part(element.rect.intersect(windows.rect_of(element.hwnd)))
            for point in visible.probe_points() if visible else []:
                root = windows.root_at(point)
                if root == element.hwnd and self._uia.hits(element, point):
                    self._require_hit(point, window)
                    self._inputs.click(point, kind, layout, since)
                    return
            if attempt:
                break
            # Rows at the edge of a list are often cut off; scrolling them in makes them clickable. A list that is
            # just opening only needs a moment.
            if not self._uia.scroll_into_view(element):
                time.sleep(0.25)
            element = self._recheck(element)
        raise InputError(f"{element.label()} is covered or outside the visible part of the window")

    def _require_hit(self, point: Point, window: Window) -> None:
        root = windows.root_at(point)
        if root != window.hwnd and root not in windows.popups_of(window, self._own_pids):
            raise InputError("another window covers that spot")

    def _require_free_path(self, stroke: list[Point], window: Window) -> None:
        """Make sure a stroke stays on ``window`` itself.

        Unlike for a click, the window's own dialogs do not count: drawing over an open "Save as" dialog would drag the
        user's files around in it.
        """
        for start, end in zip(stroke, stroke[1:], strict=False):
            parts = max(1, max(abs(end.x - start.x), abs(end.y - start.y)) // STROKE_CHECK_PX)
            for index in range(parts + 1):
                point = Point(
                    start.x + (end.x - start.x) * index // parts,
                    start.y + (end.y - start.y) * index // parts,
                )
                if windows.root_at(point) != window.hwnd:
                    raise InputError("a dialog or another window covers the canvas; close it first")

    def _do_write(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        chosen = seen.element(call.args["element"])
        assert chosen is not None  # noqa: S101 - the number was checked against this snapshot
        text, mode = call.args["text"], call.args["mode"]
        element = self._recheck(chosen)
        if window.exe.casefold() == "explorer.exe" and element.type in {"ListItem", "DataItem"}:
            return self._rename(element, window, text, seen, goal)
        if window.exe.casefold() in CALCULATORS:
            return self._type_sum(text, window, seen, goal)
        if element.type not in {"Edit", "Document", "ComboBox", "Spinner"}:
            return failed(f"{element.label()} is not a text field")
        outward = window.exe.casefold() in OUTWARD
        if not element.multiline or outward:
            # A line break is Enter, and Enter submits one-line fields and sends chat messages.
            text = re.sub(r"\s*\n\s*", " ", text).strip()
        self._ui.highlight(element.rect)
        verdict = self._policy.write(element, window, text, mode)
        if stop := self._approve(verdict, element.rect):
            return stop
        if verdict is not RUN:
            element = self._recheck(chosen)
            self._require_same_window(window)
        since = self._ready(window)
        old = element.value.strip()
        if is_rename_box(element, window):
            text = with_extension(text, old)
        if mode == "add" and old:
            text = text.lstrip()
            text = ("\n" if element.type == "Document" and not outward else " ") + text
        self._guard.check(since)
        whole = element.value + text if mode == "add" else text
        if not (can_set_directly(element, outward, mode) and self._uia.set_value(element, whole)):
            self._type_into(element, window, text, mode, since)
        written = self._written(chosen, text.strip(), old if mode == "add" else "")
        if written.status != "ok" or not is_rename_box(element, window):
            return written
        # File Explorer keeps a new name only once Enter is pressed, and nobody types a name to leave it unconfirmed.
        self._inputs.press(parse("enter"), windows.foreground(self._own_pids), since)
        return self._verify(seen, goal, self._pixels(window), None)

    def _rename(self, row: Element, window: Window, name: str, seen: Snapshot, goal: str) -> Outcome:
        """Give a file or folder in File Explorer a new name, the way a person does it: select, F2, type, Enter."""
        since = self._ready(window)
        self._ui.highlight(row.rect)
        self._click_at(row, window, "left", since)
        self._inputs.press(parse("f2"), windows.foreground(self._own_pids), since)
        box = None
        for _ in range(15):
            self._guard.check_running()
            time.sleep(0.08)
            box = next((e for e in self.observe(goal, beyond=False).elements if is_rename_box(e, window)), None)
            if box:
                break
        if box is None:
            return failed("File Explorer did not let me rename it")
        new = with_extension(clean(name, 200).strip(), box.value)
        before = self._pixels(window)
        if not self._uia.set_value(box, new):
            return failed("File Explorer did not take the new name")
        self._inputs.press(parse("enter"), windows.foreground(self._own_pids), since)
        outcome = self._verify(seen, goal, before, None)
        return Outcome("ok", f'renamed to "{clean(new)}"') if outcome.status == "ok" else outcome

    def _type_sum(self, text: str, window: Window, seen: Snapshot, goal: str) -> Outcome:
        """Type into a calculator. It has no text field but takes keys, which beats hunting for twelve buttons."""
        text = re.sub(r"\s", "", text).translate(str.maketrans("×x÷:−", "**//-"))
        if not re.fullmatch(r"[\d.,+\-*/()%=]+", text):
            return failed("a calculator only takes numbers and + - * / =")
        if not re.search(r"\d[^\d.,]+\d", text):
            return failed('use write once with the whole sum as text, for example text="7*8="')
        since = self._ready(window)
        before = self._pixels(window)
        hwnd = windows.foreground(self._own_pids)
        self._inputs.press(parse("esc"), hwnd, since)  # clears what earlier keys left behind
        self._inputs.type_text(text if text.endswith("=") else f"{text}=", hwnd, since)
        return self._verify(seen, goal, before, None)

    def _type_into(self, element: Element, window: Window, text: str, mode: str, since: float) -> None:
        self._uia.focus(element)
        if not self._uia.has_focus(element):
            if element.type == "Document" and window.exe.casefold() in OUTWARD:
                raise InputError("this page does not take text itself; choose one of its text fields")
            self._click_at(element, window, "left", since)
            if not self._uia.has_focus(element):
                raise InputError(f"{element.label()} did not take the keyboard")
        hwnd = windows.foreground(self._own_pids)
        if element.value.strip():
            # Replacing selects everything first; adding goes to the very end.
            self._inputs.press(parse("ctrl+a" if mode == "replace" else "ctrl+end"), hwnd, since)
        self._inputs.type_text(text, hwnd, since)

    def _written(self, chosen: Element, text: str, kept: str) -> Outcome:
        """Read the field back and compare it with what should be there."""

        def squeeze(value: str) -> str:
            return re.sub(r"\s+", "", value).casefold()

        content = ""
        for _ in range(10):
            self._guard.check_running()
            content = self._uia.live(chosen).value
            if squeeze(text) in squeeze(content) and squeeze(kept) in squeeze(content):
                return Outcome("ok", f'the field now contains "{clean(show_breaks(content), 200)}"')
            time.sleep(0.08)
        if not content:
            return Outcome("unverified", "typed, but this app does not let me read the field back")
        return failed(f'the field contains "{clean(show_breaks(content), 200)}" instead')

    def _do_press(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        try:
            chord = parse(call.args["keys"])
        except UnknownKeyError as exc:
            if window.exe.casefold() in CALCULATORS:
                return self._type_sum(call.args["keys"], window, seen, goal)
            return failed(str(exc))
        if str(chord) in {"ctrl+s", "ctrl+shift+s"} and not self._policy.wants_saving():
            # Small planners like to save when a task is finished, which opens dialogs nobody asked for.
            return Outcome("ok", "skipped: the goal does not ask to save. If nothing else is missing, use done")
        since = self._ready(window)
        focused = self._uia.focused()
        verdict = self._policy.press(chord, focused, window)
        if stop := self._approve(verdict, focused.rect if focused else None):
            return stop
        if verdict is not RUN:
            self._require_same_window(window)
            since = self._ready(window)
            now = self._uia.focused()
            if (now is None) != (focused is None) or (now and focused and not now.same_as(focused)):
                raise NeedsFreshLookError("the keyboard focus changed before I could act")
        before = self._pixels(window)
        self._inputs.press(chord, windows.foreground(self._own_pids), since)
        outcome = self._verify(seen, goal, before, focused)
        if outcome.status == "failed" and str(chord) in {"ctrl+s", "ctrl+c"}:
            return Outcome("unverified", "pressed; saving and copying often change nothing visible")
        if outcome.status == "failed" and self._policy.user_named(str(chord).replace("+", " ")):
            return Outcome(
                "unverified", "pressed once as asked; the app shows no visible reaction, which can be normal"
            )
        return outcome

    def _do_scroll(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        since = self._ready(window)
        layout = screens.read_layout()
        point = layout.click_point(windows.rect_of(window.hwnd))
        if point is None:
            return failed("the window is not visible")
        self._require_hit(point, window)
        before = self._pixels(window)
        direction = call.args["direction"]
        notches = SCROLL_ALL_NOTCHES if direction in {"top", "bottom"} else SCROLL_NOTCHES
        self._inputs.wheel(point, notches if direction in {"up", "top"} else -notches, layout, since)
        outcome = self._verify(seen, goal, before, None)
        return (
            Outcome("ok", "the content moved")
            if outcome.status == "ok"
            else failed("nothing moved; this may be the end")
        )

    def _do_switch_window(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = seen.windows[call.args["window"] - 1]
        if window.hwnd not in self._visited and not self._is_meant(window, seen):
            return failed(f'the user did not mention "{clean(window.title)}"')
        self._guard.wait_idle(on_wait=self._ui.waiting)
        if not windows.focus(window.hwnd):
            return failed(f'"{clean(window.title)}" did not come to the front')
        self._target = window.hwnd
        return Outcome("ok", f'"{clean(window.title)}" is now active')

    def _do_move_window(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = seen.windows[call.args["window"] - 1]
        layout = screens.read_layout()
        monitor = layout.find(call.args["screen"])
        if monitor is None:
            return failed("there is no such screen")
        if not self._is_meant(window, seen):
            return failed(f'the user did not mention "{clean(window.title)}"; open or choose the right window first')
        if layout.monitor_of(window.rect) == monitor and not window.minimized:
            return Outcome("ok", f"the window is already on {layout.name_of(monitor)}")
        if window.hwnd in self._moved:
            # After "put it on the other screen", the first screen is the other one, and a small model moves it back.
            return Outcome("ok", "it was moved already; use done if nothing else is missing")
        self._guard.wait_idle(on_wait=self._ui.waiting)
        if not windows.move_to(window.hwnd, monitor, layout):
            return failed("the window did not move")
        windows.focus(window.hwnd)
        self._target = window.hwnd
        self._moved.add(window.hwnd)
        return Outcome("ok", f"the window is now on {layout.name_of(monitor)}")

    def _do_arrange_window(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window, how = seen.windows[call.args["window"] - 1], call.args["how"]
        if not self._is_meant(window, seen):
            return failed(f'the user did not mention "{clean(window.title)}"')
        if stop := self._approve(self._policy.arrange(window)):
            return stop
        self._guard.wait_idle(on_wait=self._ui.waiting)
        if not windows.arrange(window.hwnd, how, screens.read_layout()):
            if how == "close":
                windows.focus(window.hwnd)
                return Outcome("unverified", "it did not close yet; it may be asking about unsaved changes")
            return failed("the window did not change")
        return Outcome(
            "ok", {"close": "the window is closed", "minimize": "the window is minimized"}.get(how, f"done: {how}")
        )

    def _is_meant(self, window: Window, seen: Snapshot) -> bool:
        """Return whether rearranging ``window`` can be what the user wants.

        True for windows this task opened and windows the user named. The active window counts only when the user
        names no app at all, as in "put this on the other screen".
        """
        if window.hwnd in self._opened or self._policy.user_means(window):
            return True
        is_active = seen.active is not None and seen.active.hwnd == window.hwnd
        return is_active and not any(self._policy.user_means(w) for w in seen.windows) and not self._names_an_app()

    def _names_an_app(self) -> bool:
        return any(self._policy.user_named(app.name) for app in self._installed)

    def _do_open_app(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        wanted = call.args["name"]
        app = apps.match(wanted, self._installed)
        if app is None:
            return failed(f'no installed app matches "{clean(wanted)}"')
        if stop := self._approve(self._policy.open_app(app.name, app.target)):
            return stop
        self._guard.wait_idle(on_wait=self._ui.waiting)
        return self._start(lambda: apps.launch(app), app.name)

    def _do_open_url(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        url = call.args["url"].strip()
        if "://" not in url and not re.match(r"^[a-z][a-z0-9+.-]*:(?!\d)", url, re.IGNORECASE):
            url = f"https://{url}"
        if stop := self._approve(self._policy.open_url(url)):
            return stop
        self._guard.wait_idle(on_wait=self._ui.waiting)
        return self._start(lambda: apps.open_url(url), "the browser")

    def _start(self, launch: Callable[[], None], name: str) -> Outcome:
        """Launch something and wait for its window, new or brought to the front."""
        before = {w.hwnd: w.title for w in windows.list_windows(self._own_pids)}
        front = windows.foreground(self._own_pids)
        try:
            launch()
        except (OSError, ValueError) as exc:
            log.info("launch failed: %s", type(exc).__name__)
            return failed(f"Windows could not start {clean(name)}")
        deadline = time.perf_counter() + APP_START_S
        while time.perf_counter() < deadline:
            self._guard.check_running()
            time.sleep(0.1)
            listed = windows.list_windows(self._own_pids)
            new = [w for w in listed if w.hwnd not in before and w.rect.area > 0]
            now_front = windows.foreground(self._own_pids)
            hit = (
                new[0]
                if new
                else next(
                    (
                        w
                        for w in listed
                        if w.hwnd == now_front and (now_front != front or before.get(w.hwnd) != w.title)
                    ),
                    None,
                )
            )
            if hit:
                self._target = hit.hwnd
                self._opened.add(hit.hwnd)
                windows.focus(hit.hwnd)
                layout = screens.read_layout()
                monitor = layout.monitor_of(windows.rect_of(hit.hwnd))
                where = f" on {layout.name_of(monitor)}" if monitor else ""
                verb = "opened" if new else "is now active"
                return Outcome("ok", f'window "{clean(win_title(hit.hwnd))}" {verb}{where}')
        return Outcome("unverified", f"asked Windows to start {clean(name)}, but no window appeared yet")

    def _do_look(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        if self._grounder is None:
            return failed("the vision model is off because GPU memory is short")
        region = self._visible_region(seen)
        mask = self._sensitive_rects(seen)
        try:
            return Outcome(
                "ok",
                f'"{clean(self._grounder.describe(region, call.args["question"], readable_text(seen), mask), 500)}"',
            )
        except GrounderError as exc:
            return failed(str(exc))

    def _sensitive_rects(self, seen: Snapshot) -> list[Rect]:
        return [w.rect for w in seen.windows if not w.minimized and self._policy.is_sensitive(w)]

    def _visible_region(self, seen: Snapshot) -> Rect:
        """Return the active window's part of its monitor, or the main monitor when no window is active."""
        if seen.active is None:
            return seen.layout.main.rect
        rect = windows.rect_of(seen.active.hwnd)
        monitor = seen.layout.monitor_of(rect)
        return monitor.rect.intersect(rect) if monitor else seen.layout.main.rect

    def _canvas_rect(self, seen: Snapshot, window: Window) -> Rect:
        region = self._visible_region(seen)
        top_limit = region.top + int(region.height * 0.42)
        ribbon = [
            e.rect.bottom
            for e in seen.elements
            if not e.offscreen
            and e.type in {"Button", "TabItem", "MenuItem", "ComboBox", "SplitButton", "RadioButton"}
            and region.top <= e.rect.bottom <= top_limit
        ]
        ribbon_bottom = max(ribbon) + 8 if ribbon else None
        img = screens.mask_rects(screens.capture(region), region, self._sensitive_rects(seen))
        return screens.find_canvas(img, region, ribbon_bottom)

    def _resolve_spot(self, spec: str, seen: Snapshot, region: Rect, mask: list[Rect]) -> Point:
        if coords := re.fullmatch(r"\s*(\d{1,4})\s*,\s*(\d{1,4})\s*", spec):
            nx = min(max(int(coords[1]), 0), 1000)
            ny = min(max(int(coords[2]), 0), 1000)
            return Point(
                min(region.left + round((nx / 1000.0) * max(1, region.width - 1)), region.right - 1),
                min(region.top + round((ny / 1000.0) * max(1, region.height - 1)), region.bottom - 1),
            )
        needle = clean(spec).casefold()
        for element in seen.elements:
            same_key = element.key() == spec
            same_name = bool(needle) and clean(element.name).casefold() == needle
            if not element.offscreen and (same_key or same_name):
                return element.rect.center
        if self._grounder is None:
            raise InputError("the vision model is off; use 0..1000 'x,y' coordinates or a listed element")
        try:
            return self._grounder.find(region, spec, mask)
        except GrounderError as exc:
            raise InputError(str(exc)) from exc

    def _do_draw(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        if stop := self._approve(self._policy.draw(window)):
            return stop
        since = self._ready(window)
        canvas = self._canvas_rect(seen, window)
        try:
            strokes = parse_shapes(call.args["shapes"], canvas)
        except DrawSpecError as exc:
            return failed(str(exc))
        self._ui.highlight(canvas, *self._pen_buttons(window))
        self._take_brush(window, since)
        for stroke in strokes:
            self._require_free_path(stroke, window)
        # Only where something is drawn: against the whole sheet, a small thin shape would count as no change at all.
        touched = bounds_of(strokes, canvas)
        canvas_before = screens.capture(touched)
        layout = screens.read_layout()
        for stroke in strokes:
            self._require_free_path(stroke, window)
            self._inputs.draw_path(stroke, layout, since)
        return _drawn(
            screens.drawn_share(canvas_before, screens.capture(touched), strokes, touched),
            f"drew {len(strokes)} stroke(s) on the canvas",
        )

    def _do_sketch(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Draw things from the library: the model says what and where, the layout is calculated."""
        window = self._active(seen)
        if stop := self._approve(self._policy.draw(window)):
            return stop
        if self._composer is None:
            return failed("the model that plans pictures is off; use draw with simple shapes")
        try:
            scene = self._composer.plan(_picture_request(goal, call.args["what"]))
        except ComposerError as exc:
            return failed(str(exc))
        extra: dict[str, Figure] = {}
        for thing in unknown_things(scene):
            try:
                extra[thing] = self._composer.invent(thing)
            except ComposerError as exc:
                log.info("no drawing: %s", exc)  # the drawing lists it as left out
        since = self._ready(window)
        canvas = self._canvas_rect(seen, window)
        # The status bar itself once lay over the colours, so half a house was drawn and then another one.
        buttons = self._pen_buttons(window)
        self._ui.highlight(canvas, *buttons)
        # Before looking at the sheet: the frame of an old selection disappears, which would count as a drawing.
        self._take_brush(window, since)
        sheet = screens.capture(canvas)
        area = free_area(sheet, canvas)
        if area != canvas and all(is_house_part(item.thing) for item in scene.items):
            return failed("I cannot add parts to something that is already on the sheet; I can draw all of it anew")
        if area.width < canvas.width * ROOM_MIN or area.height < canvas.height * ROOM_MIN:
            return failed("there is no room left on this sheet")
        drawing = arrange(scene, area, extra)
        if not drawing.strokes:
            return failed(f"I do not know how to draw {', '.join(drawing.left_out) or 'that'}")
        touched = bounds_of(drawing.strokes, canvas)
        self._ui.highlight(touched, *buttons)
        for stroke in drawing.strokes:
            self._require_free_path(stroke, window)
        self._pen_trouble = False
        for colour, strokes in drawing.by_colour().items():
            since = self._trace(colour, strokes, window, canvas, since)
        box = (touched.left - canvas.left, touched.top - canvas.top)
        before = sheet.crop((*box, box[0] + touched.width, box[1] + touched.height))
        share = screens.drawn_share(before, screens.capture(touched), drawing.strokes, touched)
        # The picture is finished; the user taking the mouse now must not make it count as interrupted.
        with contextlib.suppress(Interrupted):
            self._take_pen("black", window, since)
        improvised = {find_drawing(thing) or thing.casefold() for thing in extra}
        names = ", ".join(
            f"{name} (improvised, hard to recognise)" if name in improvised else name
            for name in dict.fromkeys(p.name for p in drawing.parts)
        )
        notes = [f"I left out: {clean(', '.join(drawing.left_out), 100)}."] if drawing.left_out else []
        if self._pen_trouble:
            notes.append("I could not choose every colour.")
        if extra:
            notes.append(f"I had no template for {clean(', '.join(extra), 100)}, so that may be hard to recognise.")
        return _drawn(share, f"drew {names}; the picture is finished", " ".join(notes))

    def _trace(self, colour: str, strokes: list[list[Point]], window: Window, canvas: Rect, since: float) -> float:
        """Draw ``strokes`` in ``colour`` and go on after the user had the mouse; return the new start time.

        Planning again instead would put a second, complete picture next to the unfinished one.
        """
        layout = screens.read_layout()
        pauses = 0
        waiting = list(strokes)
        pen_ready = False
        while waiting:
            try:
                if not pen_ready:
                    self._take_pen(colour, window, since)
                    pen_ready = True
                self._require_free_path(waiting[0], window)
                self._inputs.draw_path(waiting[0], layout, since)
                waiting.pop(0)
            except Interrupted:
                pauses += 1
                pen_ready = False  # the user may have picked another one
                if pauses > MAX_PAUSES:
                    raise
                self._guard.wait_idle(PAUSE_QUIET_S, on_wait=self._ui.waiting)
                since = self._ready(window)
                if self._canvas_rect(self.observe("", beyond=False), window) != canvas:
                    raise InputError("the sheet moved while I was drawing, so I stopped") from None
        return since

    def _pen_buttons(self, window: Window) -> list[Rect]:
        """Return where Paint's pens and colours are."""
        if window.exe.casefold() != "mspaint.exe":
            return []
        names = {*_PENS, *_PAINT_COLOURS.values()}
        elements, _ = self._uia.snapshot(window.hwnd, [], " ".join(sorted(names)))
        return [e.rect for e in elements if e.name in names and e.type in {"ListItem", "Button", "RadioButton"}]

    def _take_pen(self, colour: str, window: Window, since: float) -> None:
        """Choose a pen and its colour in Paint. Other apps keep what is selected there.

        A finished picture in the wrong colour beats a half one, so trouble is only noted for the user.
        """
        if window.exe.casefold() != "mspaint.exe":
            return
        try:
            self._choose_pen(colour, window, since)
        except InputError as exc:
            log.warning("the colour %s was not chosen: %s", colour, exc)
            self._pen_trouble = True

    def _take_brush(self, window: Window, since: float) -> None:
        """Make sure that dragging draws in Paint, instead of selecting or erasing. A pencil is left as it is."""
        if window.exe.casefold() != "mspaint.exe":
            return
        elements, _ = self._uia.snapshot(window.hwnd, [], " ".join(sorted(_PENS)))
        pens = sorted((e for e in elements if e.name in _PENS), key=lambda e: e.name)
        if pens and not any(p.on or p.selected for p in pens):
            self._click_at(pens[0], window, "left", since)
            time.sleep(BRUSH_READY_S)

    def _choose_pen(self, colour: str, window: Window, since: float) -> None:
        name = _PAINT_COLOURS[colour]
        elements, _ = self._uia.snapshot(window.hwnd, [], f"brushes pencil color {name}")
        # The pencil draws lines of one pixel, which are hard to see on a large screen, so it is only second choice.
        pen = min((e for e in elements if e.name in _PENS), key=lambda e: e.name, default=None)
        if pen and not (pen.on or pen.selected):
            self._click_at(pen, window, "left", since)
        if any(e.name == f"Color 1: {name}" for e in elements):
            return
        swatch = next((e for e in elements if e.type == "ListItem" and e.name == name), None)
        if swatch is None:
            # Windows in another language names them differently; a drawing in one colour is still a drawing.
            log.info("no colour button for %s", colour)
            self._pen_trouble = True
            return
        self._click_at(swatch, window, "left", since)

    def _do_drag(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        start_spec, end_spec = call.args["start"], call.args["end"]
        verdict = self._policy.drag(start_spec, end_spec, window)
        if stop := self._approve(verdict):
            return stop
        if verdict is not RUN:
            self._require_same_window(window)
        since = self._ready(window)
        region = self._visible_region(seen)
        mask = self._sensitive_rects(seen)
        start_pt = self._resolve_spot(start_spec, seen, region, mask)
        end_pt = self._resolve_spot(end_spec, seen, region, mask)
        self._ui.highlight(
            Rect(
                min(start_pt.x, end_pt.x),
                min(start_pt.y, end_pt.y),
                max(start_pt.x, end_pt.x) + 1,
                max(start_pt.y, end_pt.y) + 1,
            )
        )
        self._require_hit(start_pt, window)
        before = self._pixels(window)
        end_around = region.around(end_pt, SPOT_PX, SPOT_PX)
        end_before = screens.capture(end_around)
        self._inputs.drag(start_pt, end_pt, seen.layout, since)
        outcome = self._verify(seen, goal, before, None)
        if outcome.status == "failed" and (
            screens.changed_fraction(end_before, screens.capture(end_around)) > SPOT_CHANGED
        ):
            return Outcome("ok", "dragged and the screen changed")
        return outcome

    def _do_annotate(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        if stop := self._approve(self._policy.annotate(seen.active)):
            return stop
        target, style, label = call.args["target"], call.args["style"], call.args["label"]
        rect: Rect | None = None
        needle = clean(target).casefold()
        for element in seen.elements:
            if not element.offscreen and (
                element.key() == target or (needle and needle in clean(element.name).casefold())
            ):
                rect = element.rect
                break
        if rect is None:
            if self._grounder is None:
                return failed("the vision model is off because GPU memory is short")
            region = self._visible_region(seen)
            try:
                point = self._grounder.find(region, target, self._sensitive_rects(seen))
            except GrounderError as exc:
                return failed(str(exc))
            rect = region.around(point, 72, 72)
        self._ui.annotate(rect, style, label)
        return Outcome("ok", f'highlighted "{clean(label, 60)}" on screen')

    def _do_clear_annotations(self, _call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        self._ui.clear_annotations()
        return Outcome("ok", "cleared screen annotations")

    def _do_show_numbers(self, _call: Call, seen: Snapshot, _goal: str) -> Outcome:
        """Number what can be clicked. Only a spoken command leads here; the planner does not know this action."""
        if stop := self._approve(self._policy.annotate(seen.active)):
            return stop
        chosen = worth_a_number(seen)
        if not chosen:
            return failed("there is nothing here that I could number")
        self._recent.show(chosen)
        self._ui.show_numbers([e.rect for e in chosen])
        return Outcome("ok", f"numbered {len(chosen)} controls")

    def _do_wait(self, call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        seconds = int(call.args["seconds"])
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            self._guard.check_running()
            time.sleep(min(0.05, max(0.0, deadline - time.perf_counter())))
        return Outcome("ok", f"waited {seconds} s")

    def _do_remember(self, call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        if self._memory is None:
            return failed("memory is unavailable")
        note = call.args["note"]
        if stop := self._approve(self._policy.remember(note)):
            return stop
        try:
            saved = self._memory.add(note)
        except ValueError as exc:
            return failed(str(exc))
        return Outcome("ok", f'remembered "{saved}"')

    def _do_click_by_sight(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        if self._grounder is None:
            return failed("the vision model is off because GPU memory is short")
        window = self._active(seen)
        what = call.args["what"]
        since = self._ready(window)
        region = self._visible_region(seen)
        mask = self._sensitive_rects(seen)
        try:
            point = self._grounder.find(region, what, mask)
        except GrounderError as exc:
            return failed(str(exc))
        crop = screens.marked_crop(point, region, mask=mask)
        if self._decider is not None:
            try:
                if self._decider.matches(what, screens.to_jpeg(screens.enlarged(crop))) < MATCH_MIN:
                    return failed(f'I could not find "{clean(what)}" on the screen')
            except DeciderError as exc:
                log.info("no second opinion: %s", exc)
        element = self._uia.at_point(point, window.hwnd)
        spot = Rect(point.x - 20, point.y - 20, point.x + 20, point.y + 20)
        self._ui.highlight(spot)
        verdict = self._policy.click_by_sight(what, element, window)
        if stop := self._approve(verdict, spot, crop):
            return stop
        if verdict is not RUN:
            self._require_same_window(window)
            since = self._ready(window)
            if screens.changed_fraction(crop, screens.marked_crop(point, region, mask=mask)) > 0.05:
                raise NeedsFreshLookError("the screen changed before I could act")
        before = self._pixels(window)
        around = region.around(point, SPOT_PX, SPOT_PX)
        spot_before = screens.capture(around)
        self._require_hit(point, window)
        self._inputs.click(point, "left", seen.layout, since)
        outcome = self._verify(seen, goal, before, None)
        # Picking a shape may only draw a thin frame around it, which is nothing compared with the whole window.
        if outcome.status == "failed" and screens.changed_fraction(spot_before, screens.capture(around)) > SPOT_CHANGED:
            return Outcome("ok", "the picture changed at that spot")
        return outcome

    # --- whole pages and mails (used by openskydive.workflow) --------------------------------------------------------

    def read_site(self, site: Site, about: str) -> tuple[Outcome, Page | None]:
        """Open the search page of ``site`` for ``about`` in the browser and read it once it has finished loading."""
        if stop := self._approve(self._policy.search(site.name, about)):
            return stop, None
        looks: list[Page] = []

        def complete(window: Window) -> Page | None:
            page = self._uia.page(window.hwnd)
            if page is None or site.mark not in f"{page.title} {window.title}".casefold():
                return None
            looks.append(page)
            # News pages fill up bit by bit; two equal looks in a row mean that nothing more is coming.
            settled = len(looks) > 2 and looks[-1].pieces == looks[-2].pieces
            return page if settled and len(page.pieces) >= MIN_PIECES else None

        page, window = self._open_page(site.url(about), complete)
        if page is None:
            return failed(why_not_open(site.name, window)), None
        return Outcome("ok", f"read {site.name}"), page

    def front_identity(self) -> tuple[str, str]:
        """Return the title and, for a browser, the address of the window in front; empty if it may not be read."""
        window = self._active(self.observe("", beyond=False))
        if self._approve(self._policy.read(window)):
            return "", ""
        try:
            return window.title, self._uia.address(window.hwnd)
        except UiaError:
            return window.title, ""

    def read_front(self) -> tuple[Outcome, Page | None]:
        """Read the page or document in front."""
        window = self._active(self.observe("", beyond=False))
        if stop := self._approve(self._policy.read(window)):
            return stop, None
        try:
            page = self._uia.page(window.hwnd)
        except UiaError as exc:
            return failed(str(exc)), None
        if page is None or not page.gist():
            return failed(f'I cannot read the text in "{clean(window.title)}"'), None
        return Outcome("ok", "read the page"), page

    def draft_mail(self, mail: Mail, to: str, address: str) -> Outcome:
        """Open Gmail with ``mail`` filled in. It is never sent, whatever the user asked for.

        Args:
            mail: Subject and text.
            to: The person as the user named them; may be empty.
            address: Their mail address, if it is known.
        """
        if stop := self._approve(self._policy.draft(mail.subject)):
            return stop
        try:
            url = compose_url(mail.subject, mail.body, address)
        except ValueError:
            return failed("the mail is too long to open it in Gmail")

        def filled(window: Window) -> ComposeForm | None:
            elements, _ = self._uia.snapshot(window.hwnd, [], mail.subject)
            return compose_form(elements, mail.subject, mail.body)

        form, window = self._open_page(url, filled)
        if form is None or window is None:
            return failed(why_not_open("Gmail", window))
        ready = "The draft is open in Gmail. I have not sent it."
        if address:
            return Outcome("ok", "the draft is open in Gmail", ready)
        if not to:
            return Outcome("ok", "the draft is open in Gmail", f"{ready} Please add who it goes to.")
        try:
            return self._choose_recipient(to, form, window, ready)
        except (InputError, UiaError, Interrupted) as exc:
            log.info("recipient not chosen: %s", exc)
            return Outcome("ok", "the draft is open in Gmail", f"{ready} Please add {clean(to, 40)} yourself.")

    def _choose_recipient(self, to: str, form: ComposeForm, window: Window, ready: str) -> Outcome:
        """Type a name into Gmail's recipient field and take the suggestion if only one person fits."""
        since = self._ready(window)
        # Gmail folds the recipients away while the text has the keyboard. Going back from the subject opens them again.
        self._uia.focus(form.subject)
        self._inputs.press(parse("shift+tab"), windows.foreground(self._own_pids), since)
        field = self._soon(lambda: _text_box(self._uia.focused()))
        if field is None:
            raise InputError("the recipient field did not open")
        self._inputs.type_text(to, windows.foreground(self._own_pids), since)
        looks: list[list[str]] = []

        def offered() -> list[Element] | None:
            found = suggestions(self._uia.snapshot(window.hwnd, [], to)[0], to)
            looks.append([e.name for e in found])
            # The list first shows what the browser knows and then what the server adds.
            return found if found and _same_twice(looks) else None

        people = self._soon(offered) or []
        name = clean(to, 40)
        if len(people) != 1:
            many = f"Gmail knows {len(people)} addresses for {name}; please click the right one in the list."
            none = f"Gmail knows nobody called {name}; please enter the address."
            return Outcome("ok", "the draft is open in Gmail", f"{ready} {many if people else none}")
        person = people[0]
        self._click_at(person, window, "left", since)
        left = self._soon(lambda: not suggestions(self._uia.snapshot(window.hwnd, [], to)[0], to) or None)
        if not left:
            raise InputError("the suggestion was not taken")
        return Outcome("ok", "the draft is open in Gmail", f"The draft to {name} is open in Gmail. I have not sent it.")

    def _soon(self, look: Callable[[], T | None]) -> T | None:
        """Return the first result of ``look`` that is not ``None``, or ``None`` after a few seconds."""
        deadline = time.perf_counter() + REACTION_S
        while time.perf_counter() < deadline:
            self._guard.check_running()
            time.sleep(0.25)
            with contextlib.suppress(UiaError):
                if (found := look()) is not None:
                    return found
        return None

    def _open_page(self, url: str, look: Callable[[Window], T | None]) -> tuple[T | None, Window | None]:
        """Open ``url``, already judged, and wait until ``look`` finds what it needs in the browser in front.

        Returns:
            What ``look`` returned, ``None`` after :data:`PAGE_LOAD_S`, and the browser window if one is in front.
        """
        self._guard.wait_idle(on_wait=self._ui.waiting)
        apps.open_url(url)
        deadline = time.perf_counter() + PAGE_LOAD_S
        window: Window | None = None
        while time.perf_counter() < deadline:
            self._guard.check_running()
            time.sleep(0.4)
            front = windows.foreground(self._own_pids)
            shown = windows.visible_instead_of(front, self._own_pids) if front else 0
            if shown != front and not (shown and windows.focus(shown)):
                continue
            described = windows.describe(shown) if shown else None
            if described is None or described.exe.casefold() not in BROWSERS or self._policy.is_sensitive(described):
                continue
            window = described
            with contextlib.suppress(UiaError):
                if (found := look(window)) is not None:
                    self._target = window.hwnd
                    self._opened.add(window.hwnd)
                    return found, window
        return None, window

    def write_note(self, text: str) -> Outcome:
        """Put ``text`` into a new, empty Notepad tab, so that nothing of the user's is changed."""
        app = apps.match("notepad", self._installed)
        if app is None:
            return failed("Notepad is not installed")
        self._guard.wait_idle(on_wait=self._ui.waiting)
        opened = self._start(lambda: apps.launch(app), app.name)
        if opened.status != "ok":
            return opened
        window = self._active(self.observe("", beyond=False))
        if window.exe.casefold() != "notepad.exe":
            return failed("Notepad did not come to the front")

        def empty_page() -> tuple[Snapshot, Element] | None:
            seen = self.observe("", beyond=False)
            page = next((e for e in seen.elements if e.type in {"Document", "Edit"} and e.multiline), None)
            return (seen, page) if page and not page.value.strip() else None

        # Notepad brings back the texts of last time, so a tab of our own is needed.
        self._inputs.press(parse("ctrl+n"), windows.foreground(self._own_pids), self._ready(window))
        found = self._soon(empty_page)
        if found is None:
            return failed("Notepad did not open an empty page")
        seen, page = found
        return self.perform(Call("write", {"element": page.id, "text": text, "mode": "add"}), seen, "")

    def may_send(self, helper: str, place: str, text: str, attached: str) -> Outcome | None:
        """Ask, if needed, whether text may go to another model; ``None`` means that it may."""
        return self._approve(self._policy.send_to_helper(helper, place, text, attached))

    # --- verifying ---------------------------------------------------------------------------------------------------

    def _pixels(self, window: Window) -> tuple[Rect, Any]:
        rect = windows.rect_of(window.hwnd)
        monitor = screens.read_layout().monitor_of(rect)
        region = monitor.rect.intersect(rect) if monitor else Rect(0, 0, 1, 1)
        return region, screens.capture(region)

    def _verify(self, seen: Snapshot, goal: str, pixels: tuple[Rect, Any], element: Element | None) -> Outcome:
        """Compare the desktop with ``seen`` and describe the difference."""
        now = self._settled(goal, seen, self._settle_wait)
        difference = describe_change(seen, now, element)
        if difference:
            return Outcome("ok", difference)
        region, before = pixels
        # Canvas-like apps change only their picture. A blinking cursor is far below this threshold.
        if screens.changed_fraction(before, screens.capture(region)) > PIXELS_CHANGED:
            return Outcome("ok", "the picture in the window changed")
        return failed("nothing changed")


def why_not_open(name: str, window: Window | None) -> str:
    """Explain why a page did not appear."""
    if window is None:
        return f"the browser did not open {name}"
    if wants_sign_in(window.title):
        return f"{name} wants you to sign in or to agree to something in the browser first"
    return f"{name} did not load as expected; please look at the browser"


def _text_box(element: Element | None) -> Element | None:
    return element if element is not None and element.type in {"ComboBox", "Edit"} and not element.value else None


def _same_twice(looks: list[list[str]]) -> bool:
    return len(looks) > 1 and looks[-1] == looks[-2]


def _picture_request(goal: str, what: str) -> str:
    """Choose the words to plan a picture from: the user's own, if they describe this picture.

    Small planners embellish: "a cat next to a Christmas tree" came back with ornaments and a second star. Their version
    is needed when the goal has several steps, and for other languages, because the planner translates.
    """
    said, planned = words(goal), words(what)
    several_steps = said & {"then", "after", "afterwards"}
    return what if several_steps or len(said & planned) < 2 else goal


def _drawn(share: float, text: str, note: str = "") -> Outcome:
    """Judge a drawing by how much of its lines really appeared."""
    if share >= DRAWN_MIN:
        return Outcome("ok", text, note)
    if share < 0.05:
        return failed(
            "nothing changed on the canvas; select a drawing tool such as Brush or Pencil and a colour that shows"
        )
    return failed(f"only {share:.0%} of the lines appeared on the sheet")


def bounds_of(strokes: list[list[Point]], canvas: Rect, margin: int = 12) -> Rect:
    """Return the part of ``canvas`` that ``strokes`` run through, with room for the width of the line."""
    xs = [point.x for stroke in strokes for point in stroke]
    ys = [point.y for stroke in strokes for point in stroke]
    return canvas.intersect(Rect(min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin))


def can_set_directly(element: Element, outward: bool, mode: str) -> bool:
    """Return whether replacing a field's whole content is safe and gives the same result as typing.

    Setting is instant and exact. It is not used to add to something we may not have read completely, or to a rich
    text such as a half-written mail, where it would drop formatting and quoted replies.
    """
    if mode == "replace" or not element.value.strip():
        return True
    return len(element.value) < MAX_VALUE and not (outward and element.multiline)


def with_extension(new: str, old: str) -> str:
    """Keep the file type when the user only said a new name: "bill" for "invoice.txt" becomes "bill.txt"."""
    ending = re.search(r"\.[A-Za-z0-9]{1,5}$", old)
    return new + ending[0] if ending and not re.search(r"\.[A-Za-z0-9]{1,5}$", new) else new


def is_rename_box(element: Element, window: Window) -> bool:
    """Return whether this is the small field in which File Explorer lets the user name a file or folder."""
    is_bar = bool(words(element.name) & {"address", "search", "filter"})
    return window.exe.casefold() == "explorer.exe" and element.type == "Edit" and element.focused and not is_bar


def readable_text(seen: Snapshot, limit: int = 4000) -> str:
    """Collect the text of the visible controls, longest contents cut first, for a question about the window."""
    lines = []
    for element in seen.elements:
        if not element.offscreen:
            value = clean(show_breaks(element.value), 1500)
            lines.append(f"{clean(element.name)}: {value}" if value else clean(element.name))
    return "\n".join(line for line in lines if line.strip())[:limit]


def win_title(hwnd: int) -> str:
    """Return a window's current title."""
    return windows.describe(hwnd).title


def describe_change(before: Snapshot, after: Snapshot, element: Element | None) -> str:
    """Say in a few words what is different, most telling difference first; empty if nothing is."""
    old = {w.hwnd: w for w in before.windows}
    new = {w.hwnd: w for w in after.windows}
    if opened := [w for h, w in new.items() if h not in old]:
        return f'window "{clean(opened[0].title)}" opened'
    if element is not None and after.active and before.active and after.active.hwnd == before.active.hwnd:
        same = [e for e in after.elements if e.type == element.type and e.runtime_id == element.runtime_id]
        if same and (change := _element_change(element, same[0])):
            return change
    if closed := [w for h, w in old.items() if h not in new]:
        return f'window "{clean(closed[0].title)}" closed'
    if after.active and (before.active is None or after.active.hwnd != before.active.hwnd):
        return f'"{clean(after.active.title)}" is now active'
    if before.active and after.active and before.active.title != after.active.title:
        return f'the window title is now "{clean(after.active.title)}"'
    popup_before = {e.label() for e in before.elements if e.in_popup}
    if popup := [e for e in after.elements if e.in_popup and e.label() not in popup_before]:
        return f"a menu or dialog opened with {', '.join(e.label() for e in popup[:4])}"
    labels = {e.label() for e in before.elements}
    if added := [e for e in after.elements if e.label() not in labels and not e.offscreen]:
        return f"new on screen: {', '.join(e.label() for e in added[:4])}"
    if before.signature() != after.signature():
        return "the screen changed"
    return ""


def _element_change(old: Element, new: Element) -> str:
    if old.name != new.name:
        return f'it now says "{clean(new.name)}"'
    if old.on != new.on and new.on is not None:
        return f"it is now {'on' if new.on else 'off'}"
    if old.selected != new.selected and new.selected:
        return "it is now selected"
    if old.expanded != new.expanded and new.expanded is not None:
        return f"it is now {'open' if new.expanded else 'closed'}"
    if old.value != new.value:
        return f'it now contains "{clean(show_breaks(new.value), 200)}"'
    return ""
