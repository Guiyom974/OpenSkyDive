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
from collections.abc import Callable, Collection, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path, PureWindowsPath
from typing import Any, Literal, Protocol, TypeVar

from mss.exception import ScreenShotError
from PIL import Image

from openskydive import (
    apps,
    background,
    deixis,
    files,
    limits,
    scope,
    screens,
    shell,
    takeover,
    typed_undo,
    win32,
    windows,
)
from openskydive import office as office_mod
from openskydive.approval import QuestionExpired
from openskydive.areas import Area, Side, area_at, filled_share, spilled_share
from openskydive.background import (
    FOREGROUND_IDLE_S,
    FOREGROUND_QUESTION,
    FOREGROUND_WHY,
    FocusGuard,
    ForegroundControlStore,
    can_set_directly,
    is_rename_box,
)
from openskydive.composer import Composer, ComposerError
from openskydive.config import SPEED_PROFILES, SpeedProfile
from openskydive.decider import Decider, DeciderError
from openskydive.drawing import DrawSpecError, parse_shapes
from openskydive.errands import Mail
from openskydive.finder import Finder
from openskydive.geometry import Layout, Point, Rect
from openskydive.grounder import Grounder, GrounderError, offset_from_probes
from openskydive.guard import Guard, GuardDead, Interrupted, Stopped
from openskydive.inputs import MAX_HOLD_S, MIN_HOLD_S, InputError, Inputs, cursor
from openskydive.keys import UnknownKeyError, parse, parse_hold
from openskydive.language import fold
from openskydive.memory import MemoryStore
from openskydive.ocr import OCR_MIN_CONTROLS, Ocr, OcrError, is_password_label, phrase_clusters, word_matches
from openskydive.outlines import Line, lines_to_close, parts_beside, with_lines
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
from openskydive.places import Match, Place
from openskydive.policy import CALCULATORS, OUTWARD, RUN, Policy, Tier, Verdict, holds_secret, is_secret_field
from openskydive.quick import SETTINGS_PAGES
from openskydive.recent import Recent, worth_a_number
from openskydive.scope import Scope
from openskydive.sketch import Figure, arrange, find_drawing, free_area, is_house_part, unknown_things
from openskydive.state import (
    MAX_ELEMENTS,
    Element,
    SecretRequest,
    Snapshot,
    Window,
    clean,
    show_breaks,
    word_list,
    words,
)
from openskydive.timing import Timings
from openskydive.tools import Call
from openskydive.typed_undo import MAX_TEXT, TypedField
from openskydive.uia import Uia, UiaError, UiaTimeout

log = logging.getLogger(__name__)
T = TypeVar("T")

SETTLE_MAX_S = 2.0
# `wait` ends once two looks this far apart (and this share of pixels changed) agree the screen is still (R2).
WAIT_POLL_S = 0.12
WAIT_STABLE_S = 0.5
WAIT_STILL = 0.002
# Point-and-speak "what is this?" sends only this much around the pointer (R14).
POINTER_LOOK_W = 360
POINTER_LOOK_H = 240
# Sight clicks (R10): two looks must agree, a named control near the point is snapped to, and a UIA wake is waited for.
AIM_AGREE_PX = 28
SNAP_NEAR_PX = 24
UIA_WAKE_WAIT_S = 0.15
# Larger measured corrections are not trusted: a wrong probe pair must not push every click far off.
AIM_MAX_OFFSET_PX = 40
_SNAP_STOP = frozenset(
    {
        "the",
        "a",
        "an",
        "button",
        "link",
        "icon",
        "on",
        "at",
        "in",
        "of",
        "to",
        "click",
        "press",
        "this",
        "item",
        "control",
        "menu",
        "option",
    }
)


def _text_in(seen: Snapshot, region: Rect) -> str:
    """Return the names and values of listed controls centred in ``region``, for a pointer look (R14)."""
    lines: list[str] = []
    for element in seen.elements:
        if element.offscreen or is_secret_field(element) or not region.contains(element.rect.center):
            continue
        lines.append(f"{element.label()}: {element.value}" if element.value else element.label())
    return "\n".join(lines)[:1500]


def _snap_to_named(seen: Snapshot, what: str, point: Point, hwnd: int) -> Point | None:
    """Return the centre of a named control matching ``what`` when it covers or is near ``point`` (R10)."""
    wanted = [part for part in words(what) if part not in _SNAP_STOP]
    if not wanted:
        return None
    best: tuple[int, Point] | None = None
    for element in seen.elements:
        if element.offscreen or element.hwnd != hwnd or not element.name.strip():
            continue
        name_words = words(element.name)
        if not name_words or not any(part in name_words for part in wanted):
            continue
        rect = element.rect
        if not (
            rect.left - SNAP_NEAR_PX <= point.x <= rect.right + SNAP_NEAR_PX
            and rect.top - SNAP_NEAR_PX <= point.y <= rect.bottom + SNAP_NEAR_PX
        ):
            continue
        centre = rect.center
        distance = abs(centre.x - point.x) + abs(centre.y - point.y)
        if best is None or distance < best[0]:
            best = (distance, centre)
    return best[1] if best is not None else None


APP_START_S = 12.0
# A program that allows only one window may answer a second start by doing nothing; its window then comes to the front.
ALREADY_OPEN_S = 2.5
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
# The swatch for each colour of the fill tool. An area shows its colour well, so yellow is Paint's real yellow here.
_FILL_SWATCHES = {
    "black": "Black", "white": "White", "gray": "Gray", "light gray": "Light gray", "red": "Red",
    "dark red": "Dark red", "orange": "Orange", "yellow": "Yellow", "gold": "Gold", "light yellow": "Light yellow",
    "green": "Green", "light green": "Lime", "blue": "Turquoise", "light blue": "Light turquoise",
    "dark blue": "Indigo", "purple": "Purple", "pink": "Rose", "brown": "Brown",
}  # fmt: skip
_BUCKET = re.compile(r"fill(?: with colou?r)?(?: \(b\))?", re.IGNORECASE)
# "paint the fish yellow" colours something that is there; a pen, a shape or a tool that is named means something else.
_COLOURS_A_THING = re.compile(
    rf"\b(?:colou?r|paint|fill|make|turn|want|like)\b.*\b(?:the|my|this|that|its)\b.*\b(?:{'|'.join(_FILL_SWATCHES)}|grey)\b"
)
_BY_HAND = re.compile(r"\b(?:draw|write|sketch|brush|pen|pencil|text|tool|button|select|choose|pick|click|swatch)\b")
# So much of the area must have taken the new colour; Paint needs a moment for a large one.
FILLED_MIN, FILL_WAIT_S = 0.9, 2.0
# More than this outside the area means that the colour ran out of it.
SPILLED = 0.05
# An attached part is coloured only on a clear yes: on real drawings the fin of a fish got 0.89 for "the fish", the wall
# of a house 0.004 for "the roof", and the most doubtful one, a door for "the wall", 0.71.
PART_MIN = 0.8
# Lines drawn with a thick pen take this much off an area.
PEN_SLACK = 24
# Stands for a closing line in the copy of the sheet on which it is tried out.
_RIM = (255, 0, 255)
# A thing with one of these names lies below or above the line that is drawn for it.
_BELOW_ITS_LINE = frozenset("water sea ocean lake river pond ground grass floor soil earth sand".split())
_ABOVE_ITS_LINE = frozenset("sky air".split())
# These are meant to be open areas, so there is nothing to tell the user about it.
_OPEN_THINGS = frozenset("background sky air sheet page paper canvas everything rest outside".split())
SPOT_PX, SPOT_CHANGED = 120, 0.01
# Above this share of changed pixels around a spot found by sight, the decision to click is stale (CR22).
STALE_SPOT = 0.05
PAGE_LOAD_S, REACTION_S = 25.0, 5.0
# While Windows asks the user something on its secure desktop (UAC, sign-in), nothing is injected (CR22). Input sent
# there would go nowhere, and the user may need the keyboard for a password. After this long the step gives up.
SECURE_WAIT_S, SECURE_POLL_S = 300.0, 0.5
WINDOWS_ASKS = "Windows is asking you something; I'll wait"
# A page with less text than this is still loading.
MIN_PIECES = 8
# Actions after which numbers on the screen still fit.
_LEAVES_SCREEN_ALONE = frozenset({"show_numbers", "look", "wait", "remember", "release"})
# Steps that only read or draw over the screen: a timeout on one of them cannot have changed anything in the app, so
# there is nothing for the owner to check (round 3, R09).
_NO_SIDE_EFFECT = frozenset({"look", "wait", "remember", "search_web", "show_numbers", "annotate", "clear_annotations"})
# Actions that use no window, so a scope has nothing to say about them; opening is judged on its own (CR12).
_ANYWHERE = frozenset({"look", "wait", "remember", "clear_annotations", "release"})
# A click right after the pointer was shown at nearly the same spot needs no second rest there (CR12).
POINTED_SAME_PX, POINTED_SAME_S = 40, 1.5
# Guide compares a window by a picture this small, in grey steps this coarse (CR12): a blinking caret changes no step,
# scrolling a page changes many.
THUMBNAIL, THUMBNAIL_STEP = (16, 10), 32
# How closely a planned stroke is checked for windows lying over it.
STROKE_CHECK_PX = 24
# Container/surface control types whose outer frame must not swallow inner OCR words (CR15).
_OCR_CONTAINERS = frozenset({"Document", "Image", "Pane", "Window", "List", "Tree", "Table", "Group", "Custom"})
_GENERIC_FIELD_NAMES = frozenset({"edit", "input", "text", "textbox", "text box", "champ", "saisie"})

# "declined" means that the user said no, or nobody answered (:data:`NO_ANSWER`).
Status = Literal["ok", "unverified", "failed", "declined"]
# The text of a declined outcome when nobody answered: it must not be told as a no of the user.
NO_ANSWER = "nobody answered the question in time, so nothing was done. Do not ask for this again; finish without it"


class EffectStatus(StrEnum):
    """What is known about what an operation actually did on the desktop (round 3, R09).

    Four levels, in answer to two different questions: ``status`` says how the step went, this says whether its effect
    is known at all.

    - ``NOT_DISPATCHED``: nothing was sent to the desktop (a refusal, invalid arguments, a field that already held the
      exact text). Nothing can have happened, so nothing needs checking.
    - ``VERIFIED``: the operation ran and a specific check established its result, including a positively established
      absence of the intended effect (``no_effect()``; the "failed" then comes from ``status``).
    - ``OBSERVED``: the operation ran and the screen answered as expected, but no specific check proves the exact
      result. The task continues; the step is no evidence for batching (round 3, R16).
    - ``UNKNOWN``: the operation ran and its effect is not known (interrupted after it started, a UIA call that timed
      out after starting, an error after admission, or nothing that shows whether it worked). The task stops and the
      owner must look before anything else starts.

    The distinction between ``OBSERVED`` and ``UNKNOWN`` is the point of the whole model: a step whose effect can be
    seen may go on, one whose effect cannot be seen must not be repeated or built upon.
    """

    NOT_DISPATCHED = "not_dispatched"
    VERIFIED = "verified"
    OBSERVED = "observed"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Outcome:
    """What an action led to.

    ``effect`` says what is known about what the action really did; see :class:`EffectStatus`. It defaults to
    ``UNKNOWN`` on purpose: an outcome that forgets to classify its effect must fail closed (round 3, R09), so that a
    missing classification is loud instead of quietly continuing.
    """

    status: Status
    text: str
    # Something the user must hear even if the planner does not mention it.
    note: str = ""
    # The rules refused the action outright (Tier.REFUSE); the task loop stops after several in a row (CR22).
    refused: bool = False
    # The scope the user set refused it (CR12): what the user is told. The task ends there, because only the user can
    # lift the limit.
    limit: str = ""
    effect: EffectStatus = EffectStatus.UNKNOWN

    @property
    def requires_review(self) -> bool:
        """Whether the effect is unknown, so automatic continuation is unsafe and the owner must check."""
        return self.effect is EffectStatus.UNKNOWN

    def __str__(self) -> str:
        return f"FAILED: {self.text}" if self.status in {"failed", "declined"} else self.text


@dataclass(frozen=True)
class Question:
    """A confirmation for the user. ``crop`` shows the spot when the target was found by sight.

    ``strict`` questions could send something out and need a physical yes; ``lasting`` ones may destroy data. Neither
    kind is skipped while the user has paused confirmations.

    ``check`` ties the question to the request it was asked for: it raises
    :exc:`~openskydive.inbox.PlanSuperseded` once the owner changed that request, and
    :exc:`~openskydive.guard.Stopped` once the task was stopped; ``None`` for a question that belongs to no task which
    takes corrections (round 3, R05).
    """

    text: str
    why: str
    strict: bool
    target: Rect | None = None
    crop: Any = None
    lasting: bool = False
    check: Callable[[], None] | None = field(default=None, repr=False, compare=False)


class Interface(Protocol):
    """What the executor needs from the user interface."""

    def confirm(self, question: Question) -> bool:
        """Ask the user; return ``True`` only for an explicit, physical yes, and ``False`` only for a no.

        Raises:
            QuestionExpired: if nobody answered in time.
            PlanSuperseded: if the owner changed the request while the question was open.
            Stopped: if the task was stopped meanwhile.
        """

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Outline the control that is about to be used, and cover neither it nor anything in ``also``."""

    def waiting(self, why: str = "") -> None:
        """Say why nothing happens: ``why``, or by default that the user still uses mouse or keyboard."""

    def resumed(self) -> None:
        """Take back what :meth:`waiting` said: the wait is over and the step goes on."""

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        """Show a click-through visual annotation around ``rect``, for ``seconds`` or, with 0, the usual time."""

    def clear_annotations(self) -> None:
        """Hide any active visual annotations."""

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        """Put the numbers 1, 2, 3 and so on next to ``rects``, in place of any other annotations."""

    def point(self, at: Point, hold: float) -> float:
        """Show the pointer ring moving to ``at``, where a click is about to land (CR12).

        Returns:
            How long to wait before the click so that the person sees it there: the ring's way plus ``hold``, or 0 when
            nothing is shown.
        """


class NeedsFreshLookError(RuntimeError):
    """The screen no longer matches what was planned or approved."""


class _ForegroundDeclined(RuntimeError):
    """The user declined giving up the foreground screen during background mode."""


def failed(text: str) -> Outcome:
    """Build an outcome for a failure known before the desktop was touched (validation, refusal)."""
    return Outcome("failed", text, effect=EffectStatus.NOT_DISPATCHED)


def verified(text: str, note: str = "") -> Outcome:
    """Build an outcome whose exact result a specific check established."""
    return Outcome("ok", text, note, effect=EffectStatus.VERIFIED)


def observed(text: str, note: str = "") -> Outcome:
    """Build an outcome whose only evidence is that the screen answered as expected (round 3, R09)."""
    return Outcome("ok", text, note, effect=EffectStatus.OBSERVED)


def uncertain(text: str) -> Outcome:
    """Build an outcome of an operation that ran but whose effect is not known; the task must stop and be checked."""
    return Outcome("unverified", text, effect=EffectStatus.UNKNOWN)


def no_effect(text: str) -> Outcome:
    """Build an outcome that positively established that the intended effect did not happen.

    The effect is known (nothing took), so this needs no review; whether the step went well is ``status``'s job.
    """
    return Outcome("failed", text, effect=EffectStatus.VERIFIED)


def declined(text: str) -> Outcome:
    """Build an outcome for a question the owner answered with no (or nobody answered); nothing was sent."""
    return Outcome("declined", text, effect=EffectStatus.NOT_DISPATCHED)


def _together(effects: Sequence[EffectStatus], text: str) -> Outcome:
    """Join what the child steps of one repeat left known about their effects (round 3, R09).

    One child whose effect is unknown makes the whole repeat unknown; otherwise one unproven child leaves it observed,
    and only a repeat whose every dispatched child was verified is verified. The caller supplies ``text``.
    """
    dispatched = [e for e in effects if e is not EffectStatus.NOT_DISPATCHED]
    if not dispatched:
        return Outcome("ok", text, effect=EffectStatus.NOT_DISPATCHED)
    if EffectStatus.UNKNOWN in dispatched:
        return Outcome("unverified", text, effect=EffectStatus.UNKNOWN)
    if EffectStatus.OBSERVED in dispatched:
        return Outcome("ok", text, effect=EffectStatus.OBSERVED)
    return Outcome("ok", text, effect=EffectStatus.VERIFIED)


def _refused(why: str) -> Outcome:
    """Build the outcome of an action that the rules do not allow."""
    return Outcome("failed", f"not allowed: {why}", refused=True, effect=EffectStatus.NOT_DISPATCHED)


def _runs_out(area: Area, sheet: Rect, side: Side) -> bool:
    """Return whether nothing closes ``area`` off; water must not reach the top of the sheet, sky not the bottom."""
    if side == "below":
        return area.box.top == sheet.top
    if side == "above":
        return area.box.bottom == sheet.bottom
    return area.open


def _within(point: Point, bounds: Rect) -> Point:
    """Return the point of ``bounds`` nearest to ``point``."""
    return Point(min(max(point.x, bounds.left), bounds.right - 1), min(max(point.y, bounds.top), bounds.bottom - 1))


def _limited(scope: Scope) -> Outcome:
    """Build the outcome of an action outside the scope that the user set (CR12)."""
    return Outcome(
        "failed",
        f"not allowed: {scope.refusal()}",
        refused=True,
        limit=scope.refusal(),
        effect=EffectStatus.NOT_DISPATCHED,
    )


def _same_field(element: Element, field: TypedField) -> bool:
    """Return whether ``element`` is the control that ``field`` was typed into (CR59)."""
    if field.runtime_id:
        return element.runtime_id == field.runtime_id
    if field.automation_id:
        return element.automation_id == field.automation_id and element.type == field.type
    return element.type == field.type and element.name == field.name


def _state(element: Element | None) -> tuple[object, ...]:
    """Return what a person would notice changing about a control: its kind, name, value, on, chosen, open, place."""
    if element is None:
        return ()
    return element.type, element.name, element.value, element.on, element.selected, element.expanded, element.rect


def _in_front_outside(
    everything: Sequence[Window], listed: Sequence[Window], active: Window | None, area: Rect | None = None
) -> tuple[Rect, ...]:
    """Return the windows left out by a scope that lie in front of ``active``, so pictures can mask them (CR12).

    ``everything`` is in front-to-back order; windows behind the active one are hidden by it anyway. When no window
    is active under a screen scope, any non-minimized out-of-scope window overlapping that screen is masked too.
    """
    if len(listed) == len(everything):
        return ()
    inside = {w.hwnd for w in listed}
    if active is None:
        if area is None:
            return ()
        return tuple(
            w.rect for w in everything if w.hwnd not in inside and not w.minimized and w.rect.intersect(area).area > 0
        )
    covering: list[Rect] = []
    for window in everything:
        if window.hwnd == active.hwnd:
            break
        if window.hwnd not in inside and not window.minimized:
            covering.append(window.rect)
    return tuple(covering)


def _matching_elements(spec: str, seen: Snapshot, *, substring: bool = False) -> list[Element]:
    """Return the visible elements in ``seen`` matching ``spec`` by key or name."""
    needle = clean(spec).casefold()
    matches: list[Element] = []
    for element in seen.elements:
        if element.offscreen:
            continue
        same_key = element.key() == spec
        element_name = clean(element.name).casefold()
        same_name = bool(needle) and (needle in element_name if substring else element_name == needle)
        if same_key or same_name:
            matches.append(element)
    return matches


class Desktop:
    """Eyes and hands of the assistant for one task."""

    # Where the user allows it to look and act (CR12); none means everywhere. Set by the constructor; the class value
    # covers desktops that tests build without it.
    _scope: Scope | None = None
    # Class default so tests that build a desktop without __init__ still ask without a pause (R7).
    _send_grace_s: float = 0.0
    _ocr: Ocr | None = None
    _office: office_mod.OfficeBackend | None = None
    _ocr_password_hwnd: int | None = None
    _background: bool = False
    _running_bg: bool = False
    _fg_to_restore: windows.FocusState | None = None
    _bg_target: int | None = None
    _bg_since: float = 0.0
    # Raises once the request that the current step was planned for is out of date (round 3, R05).
    _turn_check: Callable[[], None] | None = None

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
        scope: Scope | None = None,
        history_pictures: bool = False,
        bar_rect: Callable[[], Rect | None] | None = None,
        ocr: Ocr | None = None,
        background: bool = False,
        learned_foreground: ForegroundControlStore | None = None,
        office: office_mod.OfficeBackend | None = None,
        secret_box: bool = False,
        search_model: str = "",
        search_deep_model: str = "",
        search_points: int = 0,
        search: Callable[[str, str, Callable[[], None]], str] | None = None,
        send_grace_s: float = 0.0,
        aim_offsets: dict[str, tuple[int, int]] | None = None,
        calibrated: set[str] | None = None,
        woken: set[tuple[int, int]] | None = None,
        finder: Finder | None = None,
    ) -> None:
        """Connect the parts; ``grounder`` and ``decider`` may be missing when GPU memory is short.

        ``scope`` limits what is seen and used to one program or one screen (CR12). ``finder`` knows what else than an
        installed app can be opened by its name, such as a shortcut on the desktop.
        """
        profile = speed or SPEED_PROFILES["balanced"]
        self._timings = Timings()
        self._guard, self._uia, self._policy, self._ui = guard, uia, policy, interface
        self._turn_check = None
        self._scope = scope
        self._ocr = ocr
        # Seconds after a strict yes before the step runs; Esc twice stops the task during it (R7).
        self._send_grace_s = max(0.0, send_grace_s)
        # Share session-scoped sight offsets, calibration state, and woken windows across tasks (R10, R12, CR54).
        self._aim_offsets: dict[str, tuple[int, int]] = aim_offsets if aim_offsets is not None else {}
        self._calibrated: set[str] = calibrated if calibrated is not None else set()
        self._woken: set[tuple[int, int]] = woken if woken is not None else set()
        self._last_settled: tuple[Snapshot, str] | None = None
        self._pending_obs: tuple[list[Window], list[Window], list[int] | None] | None = None
        self._office = office or office_mod.ComOfficeBackend()
        self._secret_box = secret_box
        self._search_model, self._search_points, self._search = search_model, search_points, search
        self._search_deep_model = search_deep_model
        self._ocr_password_hwnd = None
        self._background = background
        self._bg_target = 0
        self._bg_since = time.perf_counter()
        self._running_bg = False
        self._fg_to_restore: windows.FocusState | None = None
        self._focus_guard = FocusGuard()
        self._learned_fg = learned_foreground or ForegroundControlStore()
        self.last_step_background = False
        self.last_took_foreground = False
        self.newly_learned_fg = False
        self.history_pictures_on = history_pictures
        self._bar_rect = bar_rect or (lambda: None)
        self.last_react_ms = 0.0
        self._pointer_hold = profile.pointer_hold
        # Where and when the pointer ring was last shown, so a click right after it needs no second rest.
        self._pointed: tuple[Point, float] | None = None
        self._inputs = Inputs(guard, profile)
        self._installed = installed
        self._finder = finder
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
        self._pointed_to_fill: tuple[str, int] = ("", 0)
        # Whether the interface was told that a wait began, so that it hears when the wait is over.
        self._told_waiting = False
        self._opened: set[int] = set()
        self._visited: set[int] = set()
        self._moved: set[int] = set()
        # Windows that the user's own command stands for without naming them, such as "the previous window".
        self._vouched: frozenset[int] = frozenset()

    def vouch_for(self, handles: Collection[int]) -> None:
        """Accept ``handles`` as the windows that the words of the owner stand for.

        Only for commands that :mod:`openskydive.quick` recognised by itself, never for what the planner chose. A
        request that came from elsewhere, such as the phone, has to name its windows.
        """
        self._vouched = frozenset() if self._policy.origin else frozenset(handles)

    @property
    def ocr_password_hwnd(self) -> int | None:
        """Window handle where clicking an OCR password label currently blocks typing and key presses."""
        return self._ocr_password_hwnd

    @property
    def learned_foreground(self) -> ForegroundControlStore:
        """Return the store of per-app controls learned to require the foreground (CR17)."""
        return self._learned_fg

    @property
    def timings(self) -> Timings:
        """This desktop record of measurements, created on first use for tests that build it directly (R15)."""
        own = getattr(self, "_timings", None)
        if own is None:
            own = Timings()
            self._timings = own
        return own

    def reset_bg_since(self) -> None:
        """Advance the target-window input watermark to now, e.g. after resuming from an interruption (CR17)."""
        self._bg_since = time.perf_counter()

    def can_scroll_active(self, seen: Snapshot) -> bool:
        """Return whether ``seen.active`` supports UIA ScrollPattern (CR17)."""
        if seen.active is None:
            return False
        if hasattr(self._uia, "can_scroll"):
            try:
                return bool(self._uia.can_scroll(seen.active.hwnd))
            except UiaError:
                return False
        return any("Scroll" in e.patterns for e in seen.elements)

    def background_app_name(self, seen: Snapshot | None = None) -> str:
        """Return the short program name of the active background target window, or empty string."""
        win = seen.active if seen is not None else None
        if win is None and self._bg_target and windows.exists(self._bg_target):
            win = windows.describe(self._bg_target)
        return scope.program_name(win) if win is not None else ""

    # --- observing ---------------------------------------------------------------------------------------------------

    def _list_windows_shared(self) -> tuple[list[Window], list[int] | None]:
        """Enumerate top-level windows once so ``popups_of`` reuses the same handle list (CR53)."""
        if windows.list_windows is _ORIG_LIST_WINDOWS:
            handles = windows._top_level()
            return windows.list_windows(self._own_pids, handles=handles), handles
        return windows.list_windows(self._own_pids), None

    def _popups_shared(self, window: Window, handles: Sequence[int] | None = None) -> list[int]:
        if handles is not None and windows.popups_of is _ORIG_POPUPS_OF:
            return windows.popups_of(window, self._own_pids, handles=handles)
        return windows.popups_of(window, self._own_pids)

    def _resolve_active(
        self,
        layout: Layout,
        everything: list[Window],
        handles: list[int] | None,
        *,
        window: int = 0,
    ) -> tuple[list[Window], Window | None]:
        active_scope = self._scope
        listed = [w for w in everything if active_scope.holds(w, layout)] if active_scope else everything
        with self.timings.measure("foreground"):
            front = windows.foreground(self._own_pids)
        front = self._behind_recorder(front, listed)
        active: Window | None = None
        if window:
            return listed, next((w for w in listed if w.hwnd == window and not w.minimized), None)
        if self._background:
            if self._bg_target:
                active = next((w for w in listed if w.hwnd == self._bg_target and not w.minimized), None)
                if active is None:
                    self._bg_target = 0
            if active is None:
                front_win = next((w for w in listed if w.hwnd == front), None)
                if front_win is None or not self._policy.user_means(front_win):
                    named = [w for w in listed if not w.minimized and self._policy.user_means(w)]
                    if len(named) == 1:
                        active = named[0]
                        self._bg_target = active.hwnd
        if active is None:
            active = next((w for w in listed if w.hwnd == front), None)
        if active is None and front:
            # The front window may be a menu or dialog of a listed window; then that window is the active one.
            active = next((w for w in listed if front in self._popups_shared(w, handles)), None)
        if active is None:
            active = next((w for w in listed if w.hwnd == self._target and not w.minimized), None)
        return listed, active

    def _behind_recorder(self, front: int, listed: list[Window]) -> int:
        """Return the window behind Snipping Tool's recording controls when those are in front, else ``front``.

        While it records the screen, its controls keep the keyboard but are hidden from pictures; the request is about
        the window being recorded. Its normal window is not hidden and stays what the user works in.
        """
        found = next((w for w in listed if w.hwnd == front), None)
        if found is None or found.exe.casefold() != "snippingtool.exe" or self._policy.user_means(found):
            return front
        if not win32.capture_blocked(front):
            return front
        return next((w.hwnd for w in listed if not w.minimized and w.exe.casefold() != "snippingtool.exe"), front)

    def observe_windows(self) -> Snapshot:
        """Lightweight observation with monitors, windows and active window only — zero UIA cost (CR54)."""
        with self.timings.measure("layout"):
            layout = screens.read_layout()
            everything, handles = self._list_windows_shared()
        listed, active = self._resolve_active(layout, everything, handles)
        active_scope = self._scope
        snap = Snapshot(
            layout,
            tuple(listed),
            active,
            (),
            0,
            _in_front_outside(everything, listed, active, active_scope.area(layout) if active_scope else None),
            (),
        )
        self._pending_obs = (everything, listed, handles)
        return snap

    def complete_observe(self, partial: Snapshot, goal: str, *, beyond: bool = True) -> Snapshot:
        """Complete a lightweight :meth:`observe_windows` snapshot by reading UIA controls for its active window."""
        pending = getattr(self, "_pending_obs", None)
        self._pending_obs = None
        if pending is not None:
            everything, listed, handles = pending
        else:
            everything, listed, handles = list(partial.windows), list(partial.windows), None
        return self._read_controls(
            goal, partial.layout, everything, listed, partial.active, beyond=beyond, handles=handles
        )

    def last_settled_snapshot(self, goal: str) -> Snapshot | None:
        """Return and consume the freshly settled snapshot from the last ``_verify()`` if still fresh (CR54).

        Returns ``None`` if ``goal`` mentions words missing from visible controls (so the caller falls back to a full
        ``beyond=True`` observe instead of silently skipping offscreen controls).
        """
        cached = getattr(self, "_last_settled", None)
        self._last_settled = None
        if cached is None:
            return None
        snap, cached_goal = cached
        if cached_goal != goal or time.monotonic() - snap.taken_at > 2.0:
            return None
        if snap.elements and snap.active is not None and not snap.active.elevated:
            from openskydive.state import missing_goal_words

            if missing_goal_words(goal, snap.elements):
                return None
        return snap

    def highlight_rect(self, rect: Rect) -> None:
        """Highlight ``rect`` on screen so the owner sees a paused verification control (CR55)."""
        self._ui.highlight(rect)

    def ask_carry_on(self, steps_taken: int, extra_steps: int = 20) -> bool:
        """Ask the local owner (non-waivable) whether to continue past the step limit (CR55).

        Never offered for MCP agents or remote phone tasks.
        """
        if getattr(self._policy, "origin", ""):
            return False
        question = Question(
            f"I have taken {steps_taken} steps so far. Carry on for {extra_steps} more?",
            "this task is taking longer than usual",
            strict=True,
            check=self._turn_check,
        )
        try:
            return bool(self._ui.confirm(question))
        except QuestionExpired:
            return False

    def observe(self, goal: str, *, beyond: bool = True, window: int = 0) -> Snapshot:
        """Read monitors, windows and the controls of the window being worked in.

        ``beyond`` also looks for controls that ``goal`` names and that are scrolled out of view. With a scope (CR12),
        only the windows inside it are listed, and only one of them can be the active one. ``window`` reads the
        controls of that listed window instead of the one in front, without bringing it forward (CR11); a minimized
        or unlisted one leaves no window active.
        """
        with self.timings.measure("layout"):
            layout = screens.read_layout()
            everything, handles = self._list_windows_shared()
        listed, active = self._resolve_active(layout, everything, handles, window=window)
        return self._read_controls(goal, layout, everything, listed, active, beyond=beyond, handles=handles)

    def _read_controls(
        self,
        goal: str,
        layout: Layout,
        everything: Sequence[Window],
        listed: Sequence[Window],
        active: Window | None,
        *,
        beyond: bool,
        handles: Sequence[int] | None = None,
    ) -> Snapshot:
        """Read the controls of ``active``; the whole read is one ``controls`` measurement (round 3, R15)."""
        with self.timings.measure("controls"):
            return self._read_controls_now(goal, layout, everything, listed, active, beyond=beyond, handles=handles)

    def _read_controls_now(
        self,
        goal: str,
        layout: Layout,
        everything: Sequence[Window],
        listed: Sequence[Window],
        active: Window | None,
        *,
        beyond: bool,
        handles: Sequence[int] | None = None,
    ) -> Snapshot:
        """Read the controls of ``active`` and make the snapshot, with OCR words where UI Automation has too few."""
        active_scope = self._scope
        elements: tuple[Element, ...] = ()
        total = 0
        password_rects: tuple[Rect, ...] = ()
        popups: list[int] = []
        if active is not None and not active.elevated:
            self._target = active.hwnd
            self._visited.add(active.hwnd)
            try:
                popups = self._popups_shared(active, handles)
                with self.timings.measure("windows"):
                    elements, total = self._uia.snapshot(active.hwnd, popups, goal, beyond=beyond)
                if isinstance(self._uia, Uia):
                    password_rects = self._uia.last_password_rects
            except UiaError as exc:
                log.info("no elements: %s", exc)
        named_count = sum(1 for e in elements if not e.offscreen and e.name.strip())
        woken_key = (active.hwnd, active.pid) if active is not None else None
        if active is not None and named_count < OCR_MIN_CONTROLS and woken_key not in self._woken:
            # Some Chromium/Electron windows build their tree only when asked: wake, look again, OCR after (R12).
            if len(self._woken) >= 256:
                self._woken.clear()
            assert woken_key is not None  # noqa: S101 - active is not None
            self._woken.add(woken_key)
            try:
                if win32.wake_accessibility(active.hwnd):
                    time.sleep(UIA_WAKE_WAIT_S)
                    woken, woken_total = self._uia.snapshot(active.hwnd, popups, goal, beyond=beyond)
                    woken_named = sum(1 for e in woken if not e.offscreen and e.name.strip())
                    if woken_named > named_count:
                        elements, total, named_count = woken, woken_total, woken_named
            except UiaError as exc:
                log.info("waking accessibility failed: %s", exc)
        base = Snapshot(
            layout,
            tuple(listed),
            active,
            elements,
            total,
            _in_front_outside(everything, listed, active, active_scope.area(layout) if active_scope else None),
            password_rects,
        )
        if (
            self._ocr is not None
            and active is not None
            and not active.elevated
            and not self._policy.is_sensitive(active)
            and named_count < OCR_MIN_CONTROLS
        ):
            combined, combined_total = self._augment_with_ocr(base, active, elements, total, goal)
            return Snapshot(
                layout,
                base.windows,
                active,
                combined,
                combined_total,
                base.covered,
                password_rects,
            )
        return base

    def _augment_with_ocr(
        self, base: Snapshot, active: Window, elements: tuple[Element, ...], total: int, goal: str
    ) -> tuple[tuple[Element, ...], int]:
        """Read visible words via local OCR when UI Automation exposes too few named controls (CR15)."""
        assert self._ocr is not None  # noqa: S101 - checked by caller
        if win32.capture_blocked(active.hwnd):
            return elements, total
        try:
            region = self._visible_region(base)
            result = self._ocr.read_region(region, mask=self._picture_mask(base), hwnd=active.hwnd)
        except (OcrError, ScreenShotError, NeedsFreshLookError, OSError) as exc:
            log.info("no OCR targets: %s", exc)
            return elements, total
        if not result.words:
            return elements, total
        named_rects = [e.rect for e in elements if not e.offscreen and e.name.strip() and e.type not in _OCR_CONTAINERS]
        next_id = max((e.id for e in elements), default=0) + 1
        ocr_elements: list[Element] = []
        for word, phrase in phrase_clusters(result.lines, result.words):
            if any(rect.contains(word.rect.center) for rect in named_rects):
                continue
            ocr_elements.append(
                Element(
                    id=next_id,
                    type="Text",
                    name=word.text,
                    rect=word.rect,
                    hwnd=active.hwnd,
                    ocr=True,
                    ocr_line=phrase,
                )
            )
            next_id += 1
        if not ocr_elements:
            return elements, total
        room = max(0, MAX_ELEMENTS - len(elements))
        if len(ocr_elements) > room:
            wanted = word_list(fold(goal))
            scored = sorted(
                range(len(ocr_elements)),
                key=lambda i: (
                    -sum(
                        any(word_matches(w, cw, allow_fuzzy=True) for w in wanted)
                        for cw in word_list(fold(ocr_elements[i].name))
                    ),
                    i,
                ),
            )[:room]
            ocr_elements = [ocr_elements[i] for i in sorted(scored)]
        combined = (*elements, *ocr_elements)
        return combined, max(total, len(combined))

    def _check_bg_input(self, window: Window | None) -> None:
        """Check stop keys and verify the user has not acted inside the background target window itself (CR17)."""
        self._guard.check_running()
        if window is not None and hasattr(self._guard, "check_target_input"):
            self._guard.check_target_input(
                window.hwnd,
                self._bg_since,
                popups=windows.popups_of(window, self._own_pids),
                foreground=windows.foreground(self._own_pids),
                root_at=windows.root_at,
            )

    def _settled(self, goal: str, before: Snapshot, wait_for_change: float) -> Snapshot:
        """Observe until two looks agree, giving a slow app ``wait_for_change`` seconds to react at all."""
        start, last = time.perf_counter(), before.signature()
        first_signature = last
        while True:
            if self._running_bg:
                self._check_bg_input(before.active)
            else:
                self._guard.check_running()
            now = self.observe(goal, beyond=False)
            signature, elapsed = now.signature(), time.perf_counter() - start
            stable = signature == last
            changed = signature != first_signature
            if (stable and (changed or elapsed >= wait_for_change)) or elapsed >= max(SETTLE_MAX_S, wait_for_change):
                self.last_react_ms += (time.perf_counter() - start) * 1000
                return now
            last = signature
            time.sleep(0.08)

    # --- acting ------------------------------------------------------------------------------------------------------

    def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Carry out ``call``, which was planned on ``seen``.

        Raises:
            Stopped, Interrupted, GuardDead: from the guard; the task loop handles them.
        """
        self.last_react_ms = 0.0
        self.last_step_background = False
        self.last_took_foreground = False
        self.newly_learned_fg = False
        self._last_settled = None
        handler: Callable[[Call, Snapshot, str], Outcome] = getattr(self, f"_do_{call.tool}")
        if refused := self._outside(call, seen):
            return refused
        if self._recent.numbers_shown and call.tool not in _LEAVES_SCREEN_ALONE:
            # They would stay where they are while the controls below them move.
            self._recent.hide()
            self._ui.clear_annotations()
        if self._background:
            can_scroll = self.can_scroll_active(seen) if call.tool == "scroll" else None
            cap = background.capability(call, seen, learned=self._learned_fg, can_scroll=can_scroll)
            self._running_bg = cap.background
        else:
            self._running_bg = False
        try:
            if self._running_bg:
                self._check_bg_input(seen.active)
                focus_before = self._focus_guard.capture(self._own_pids)
                step_started = time.perf_counter()
                outcome = handler(call, seen, goal)
                target_hwnd = seen.active.hwnd if seen.active else 0
                popups = windows.popups_of(seen.active, self._own_pids) if seen.active else ()
                if self._focus_guard.restore_if_moved(
                    focus_before,
                    target_hwnd,
                    step_started,
                    own_pids=self._own_pids,
                    popups=popups,
                    guard=self._guard,
                ):
                    self.last_took_foreground = True
                    if (
                        seen.active is not None
                        and "element" in call.args
                        and (el := seen.element(call.args["element"])) is not None
                        and self._learned_fg.mark(seen.active.exe, el)
                    ):
                        self.newly_learned_fg = True
                elif (
                    call.tool == "click"
                    and "nothing changed" in outcome.text
                    and seen.active is not None
                    and "element" in call.args
                    and (el := seen.element(call.args["element"])) is not None
                    and el.type == "MenuItem"
                    and self._learned_fg.mark(seen.active.exe, el)
                ):
                    # Owner-drawn menus often ignore Invoke silently when not in front; remember for next attempt.
                    self.newly_learned_fg = True
                self.last_step_background = True
                self._bg_since = time.perf_counter()
                return outcome
            return handler(call, seen, goal)
        except _ForegroundDeclined:
            return Outcome(
                "declined",
                "the user did not give the screen; use a background-capable action or finish",
                effect=EffectStatus.NOT_DISPATCHED,
            )
        except NeedsFreshLookError as exc:
            self._release_held()
            return failed(str(exc))
        except (InputError, ScreenShotError) as exc:
            self._release_held()
            return failed(str(exc))
        except UiaTimeout:
            self._release_held()
            if call.tool in _NO_SIDE_EFFECT:
                # A read-only step cannot have changed anything, so there is nothing to check (round 3, R09).
                return failed("the app did not answer in time; nothing was changed")
            # "Whether it acted is unknown" (UiaTimeout's own words): the call may have reached the app or not.
            return uncertain("the app did not answer in time; whether it acted is unknown")
        except UiaError as exc:
            self._release_held()
            return failed(str(exc))
        except BaseException:
            # A stop, an interruption or any other error lets go of keys kept down across actions (R4).
            self._release_held()
            raise
        finally:
            if self._fg_to_restore is not None:
                restore_state, self._fg_to_restore = self._fg_to_restore, None
                windows.restore_focus(restore_state, self._own_pids)
                self._bg_since = time.perf_counter()
                self._last_settled = None
            elif self._running_bg:
                self._bg_since = time.perf_counter()
            self._running_bg = False

    def interruption(self, seen: Snapshot, since: float) -> takeover.Interruption:
        """Return the facts of the owner's intervention during the step that began at ``since`` (round 3, R12).

        Reads the guard's last physical key and button (with where the button went down) and the window in front
        now: input inside the active window, a changed foreground, or an interaction of four seconds or more all
        need the owner's "continue". Without the guard's facts the evidence is incomplete, which also needs one.
        """
        try:
            last_key, last_button, point = self._guard.last_input_times()
        except (AttributeError, GuardDead):
            return takeover.Interruption(evidence_complete=False)
        active = seen.active
        changed = bool(active is not None and windows.foreground(self._own_pids) != active.hwnd)
        in_target = bool(
            active is not None and (last_key > since or (last_button > since and windows.root_at(point) == active.hwnd))
        )
        interacted = max(last_key, last_button) > since
        return takeover.Interruption(
            foreground_changed=changed,
            target_input=in_target,
            duration_s=max(0.0, time.perf_counter() - since) if interacted else 0.0,
        )

    def is_app(self, name: str) -> bool:
        """Return whether ``name`` is exactly that of an installed app."""
        return apps.is_exactly(name, self._installed)

    # --- scope, and what Preview and Guide need (CR12) ---------------------------------------------------------------

    def _outside(self, call: Call, seen: Snapshot) -> Outcome | None:
        """Refuse an action outside the scope the user set; ``None`` when there is none or the action is inside it.

        A window that the rules refuse anyway keeps that refusal, so the blocked-windows check still comes first.
        """
        scope = self._scope
        if scope is None or call.tool in _ANYWHERE:
            return None
        if call.tool in {"open_app", "open_url"}:
            return None if self._may_open(call) else _limited(scope)
        window = seen.windows[call.args["window"] - 1] if "window" in call.args else seen.active
        if window is None:
            if scope.kind == "region" and seen.covered:
                # The window the task worked in left the drawn area and something else is in front (R14).
                return _limited(scope)
            return None  # the action fails by itself: no window is active
        if (verdict := self._policy.read(window)).tier is Tier.REFUSE:
            return _refused(verdict.why)
        inside = scope.holds(window, seen.layout)
        if inside and call.tool == "move_window" and scope.kind == "screen":
            monitor = seen.layout.find(call.args["screen"])
            inside = monitor is None or monitor.device == scope.key
        element = seen.element(call.args["element"]) if "element" in call.args else None
        if inside and element is not None:
            inside = scope.holds_point(element.rect.center, seen.layout)
        if inside and scope.kind in {"screen", "region"}:
            if call.tool == "drag":
                for spec in (call.args["start"], call.args["end"]):
                    if matches := _matching_elements(spec, seen):
                        inside = inside and any(scope.holds_point(e.rect.center, seen.layout) for e in matches)
            elif call.tool == "annotate" and (matches := _matching_elements(call.args["target"], seen, substring=True)):
                inside = any(scope.holds_point(e.rect.center, seen.layout) for e in matches)
        if inside and call.tool == "office" and call.args.get("op") == "paste_chart":
            excel_windows = [w for w in seen.windows if office_mod.OFFICE_EXES.get(w.exe.casefold()) == "excel"]
            for xl_win in excel_windows:
                if (verdict := self._policy.read(xl_win)).tier is Tier.REFUSE:
                    return _refused(verdict.why)
                if not scope.holds(xl_win, seen.layout):
                    return _limited(scope)
        return None if inside else _limited(scope)

    def _may_open(self, call: Call) -> bool:
        """Return whether opening something keeps to the scope.

        A screen scope allows it, and the new window is moved onto that screen. A program scope allows only starting
        that program; a web address would open in whichever browser is the default, which may be another program.
        """
        scope = self._scope
        if scope is None or scope.kind == "screen":
            return True
        if call.tool != "open_app":
            return False
        app = apps.match(call.args["name"], self._installed)
        return app is not None and PureWindowsPath(app.target).name.casefold() == scope.key

    def may_mark(self, call: Call, seen: Snapshot) -> Outcome | None:
        """Return the refusal for showing ``call`` in Preview or Guide, else ``None``.

        A mark is drawn over the user's screen, so it is judged like an annotation: never on a blocked window, and
        never outside the scope.
        """
        if refused := self._outside(call, seen):
            return refused
        window = seen.windows[call.args["window"] - 1] if "window" in call.args else seen.active
        verdict = self._policy.annotate(window)
        if verdict.tier is Tier.REFUSE:
            return _refused(verdict.why)
        if (
            call.tool == "write"
            and (element := seen.element(call.args["element"])) is not None
            and (element.password or is_secret_field(element))
        ):
            return _refused("I do not type into password fields")
        if (
            call.tool == "press"
            and seen.focused is not None
            and (seen.focused.password or is_secret_field(seen.focused))
        ):
            return _refused("I do not press keys in password fields")
        if window is not None and self._ocr_password_hwnd == window.hwnd and call.tool in {"write", "press"}:
            return _refused(
                "I do not press keys in password fields"
                if call.tool == "press"
                else "I do not type into password fields"
            )
        return None

    def spot_by_sight(self, what: str, seen: Snapshot) -> Point | None:
        """Find a described spot by sight on every screen, as a click by sight would; ``None`` if it is not found."""
        if self._grounder is None:
            return None
        window = seen.active
        for region in self._search_regions(seen):
            try:
                if (point := self._grounder.find(region, what, self._picture_mask(seen))) is not None:
                    monitor = seen.layout.monitor_at(region.center)
                    offset = self._stored_offset(monitor.device if monitor else "") or (0, 0)
                    spot = Point(point.x + offset[0], point.y + offset[1])
                    snapped = _snap_to_named(seen, what, spot, window.hwnd) if window is not None else None
                    return snapped if snapped is not None else spot
            except (GrounderError, NeedsFreshLookError) as exc:
                log.info("no spot for the preview: %s", exc)
                return None
        return None

    def glance(self, target: Element | None = None, look: bool = False) -> tuple[object, ...]:
        """Return what changes when the person uses a control, for Guide (CR12). Only reads; nothing is kept.

        Args:
            target: The control pointed at. Its own state counts too, since a ribbon button seldom takes the keyboard.
            look: Also compare a coarse grey picture of the window in front, for steps without a control, such as
                scrolling, which change neither the window nor the control that has the keyboard.

        Returns:
            The window in front, its title, the state and place of the control that has the keyboard, and as asked
            the state of ``target`` and the picture; equal tuples mean that nothing the person did shows yet.
        """
        front = windows.foreground(self._own_pids)
        try:
            focused = self._uia.focused()
        except UiaError as exc:
            log.info("no focused control: %s", exc)
            focused = None
        parts: list[object] = [front, win32.window_text(front) if front else "", _state(focused)]
        if target is not None and not target.ocr:
            try:
                parts.append(_state(self._uia.live(target)))
            except (UiaError, KeyError):
                # Gone, or no longer readable: that is a change too, such as a dialog that closed.
                parts.append("gone")
        elif target is not None and target.ocr:
            look = True
        if look and front:
            parts.append(self._thumbnail(front))
        return tuple(parts)

    def _thumbnail(self, hwnd: int) -> bytes:
        """Return a tiny grey picture of a window, coarse enough that a blinking caret does not change it."""
        rect = windows.rect_of(hwnd)
        monitor = screens.read_layout().monitor_of(rect)
        if monitor is None:
            return b""
        try:
            picture = screens.capture(monitor.rect.intersect(rect)).convert("L").resize(THUMBNAIL)
        except ScreenShotError as exc:
            # Such as while Windows shows its secure desktop (UAC): that the picture is gone counts as a change.
            log.info("no picture of the window: %s", exc)
            return b""
        return bytes(value // THUMBNAIL_STEP for value in picture.tobytes())

    def _point_at(self, point: Point) -> None:
        """Show the pointer ring on ``point`` and rest there before the click, so the person sees where it acts (CR12).

        The guard is asked while it rests: the user may still stop the task.
        """
        now = time.perf_counter()
        last = self._pointed
        if (
            last is not None
            and abs(last[0].x - point.x) <= POINTED_SAME_PX
            and abs(last[0].y - point.y) <= POINTED_SAME_PX
            and now - last[1] < POINTED_SAME_S
        ):
            return
        deadline = now + self._ui.point(point, self._pointer_hold)
        while (left := deadline - time.perf_counter()) > 0:
            self._guard.check_running()
            time.sleep(min(0.05, left))
        self._pointed = (point, time.perf_counter())

    def begin_turn(self, check: Callable[[], None] | None) -> None:
        """Tie what is done and asked from now on to one revision of the request (round 3, R05).

        ``check`` raises as soon as that revision is out of date; ``None`` when the task takes no corrections now.
        """
        self._turn_check = check

    def _still_wanted(self) -> None:
        """Raise if the owner changed the request, or stopped the task, since this step was planned."""
        if self._turn_check is not None:
            self._turn_check()

    def hear(self, said: str, constraints: limits.Constraints | None = None) -> None:
        """Use the owner's words and restrictions as a correction left them, from the next action on (CR29, R02)."""
        self._policy.heard(said, constraints)

    @property
    def constraints(self) -> limits.Constraints:
        """What the owner restricted for this task, which the planner is told (round 3, R02)."""
        return self._policy.constraints

    def _active(self, seen: Snapshot) -> Window:
        if seen.active is None:
            raise NeedsFreshLookError("no window is active; switch to one first")
        return seen.active

    def _approve(self, verdict: Verdict, target: Rect | None = None, crop: Any = None) -> Outcome | None:
        """Return ``None`` when the action may run, else the outcome that ends it.

        Raises:
            PlanSuperseded: if the owner changed the request meanwhile: a yes counts only for what was asked.
            Stopped: if the task was stopped meanwhile.
        """
        if verdict.tier is Tier.REFUSE:
            return _refused(verdict.why)
        if verdict.tier is Tier.RUN:
            self._still_wanted()
            return None
        question = Question(
            verdict.question,
            verdict.why,
            verdict.tier is Tier.ASK_STRICT,
            target,
            crop,
            lasting=verdict.lasting,
            check=self._turn_check,
        )
        try:
            with self.timings.measure("await_approval"):
                approved = self._ui.confirm(question)
        except QuestionExpired:
            # Like a no, it counts towards giving up: a task must not go on asking an empty chair.
            return declined(NO_ANSWER)
        if not approved:
            return declined("the user said no. Do not try this again; use another way or finish")
        if verdict.tier is Tier.ASK_STRICT and self._send_grace_s > 0:
            # A few seconds to change one's mind after Yes; Esc twice stops the task and nothing is sent (R7).
            self._send_countdown(verdict.question)
        self._still_wanted()
        self._policy.grant(verdict)
        return None

    def _send_countdown(self, question: str = "") -> None:
        """Pause after a strict yes so the owner can still cancel; raises Stopped or PlanSuperseded (R7, CR52)."""
        seconds = self._send_grace_s
        lower = question.casefold()
        verb = (
            "Sending"
            if any(w in lower for w in ("send", "reply", "post", "mail", "message", "submit"))
            else "Deleting"
            if any(w in lower for w in ("delete", "remove", "erase", "wipe"))
            else "Running"
            if any(w in lower for w in ("run", "execute", "command", "open"))
            else "Acting"
        )
        self._tell_waiting(f"{verb} in {seconds:g} s; press Esc twice to cancel")
        try:
            deadline = time.perf_counter() + seconds
            while True:
                self._guard.check_running()
                self._still_wanted()
                left = deadline - time.perf_counter()
                if left <= 0:
                    return
                time.sleep(min(0.1, left))
        finally:
            if self._told_waiting:
                self._told_waiting = False
                self._ui.resumed()

    def _wait_for_user(self, quiet: float = 0.4) -> float:
        """Wait until Windows asks the user nothing and the user has paused; return the current time.

        Raises:
            NeedsFreshLookError: if Windows was still asking after :data:`SECURE_WAIT_S`.
            Stopped, GuardDead: from the guard, also while waiting.
        """
        told, deadline = False, time.perf_counter() + SECURE_WAIT_S
        while windows.windows_is_asking(self._own_pids):
            self._guard.check_running()
            if not told:
                self._tell_waiting(WINDOWS_ASKS)
                told = True
            if time.perf_counter() > deadline:
                raise NeedsFreshLookError("Windows was still asking you something, so I stopped waiting")
            time.sleep(SECURE_POLL_S)
        return self._wait_until_idle(quiet)

    def _wait_until_idle(self, quiet: float = 0.4) -> float:
        """Wait until the user has paused, saying so if needed, and take that back once they have; return the time.

        Raises:
            Stopped, GuardDead: from the guard, also while waiting.
        """
        if quiet == 0.4:
            now = self._guard.wait_idle(on_wait=self._tell_waiting)
        else:
            now = self._guard.wait_idle(quiet, on_wait=self._tell_waiting)
        if self._told_waiting:
            # Otherwise the bar would go on saying that it waits while the step acts, and again after a question.
            self._told_waiting = False
            self._ui.resumed()
        return now

    def _tell_waiting(self, why: str = "") -> None:
        """Say why nothing happens; the next :meth:`_wait_until_idle` takes it back once the wait is over."""
        self._told_waiting = True
        self._ui.waiting(why)

    @contextlib.contextmanager
    def _foreground_handoff(self) -> Iterator[None]:
        """Restore captured foreground focus when an outer non-``perform`` foreground flow exits (CR17)."""
        already_captured = self._fg_to_restore is not None
        try:
            yield
        finally:
            if not already_captured and self._fg_to_restore is not None:
                restore_state, self._fg_to_restore = self._fg_to_restore, None
                windows.restore_focus(restore_state, self._own_pids)
                self._bg_since = time.perf_counter()

    def _ensure_foreground(self) -> None:
        """Wait for 2 s idle, ask to take the screen, and save focus to restore afterwards in background mode (CR17)."""
        if not self._background or self._running_bg:
            return
        if self._fg_to_restore is None:
            self._wait_for_user(FOREGROUND_IDLE_S)
            question = Question(FOREGROUND_QUESTION, FOREGROUND_WHY, False, check=self._turn_check)
            try:
                approved = self._ui.confirm(question)
            except QuestionExpired:
                approved = False
            if not approved:
                raise _ForegroundDeclined
            self._still_wanted()
            self._fg_to_restore = self._focus_guard.capture(self._own_pids)

    def _ready(self, window: Window) -> float:
        """Wait for the user to pause, bring ``window`` to the front, and return the start time for the guard."""
        if self._running_bg:
            return time.perf_counter()
        if self._background:
            self._ensure_foreground()
        else:
            self._wait_for_user()
        front = windows.foreground(self._own_pids)
        if (
            front != window.hwnd
            and front not in windows.popups_of(window, self._own_pids)
            and not windows.focus(window.hwnd)
        ):
            raise InputError(f"{self._label_window(window)} did not come to the front")
        return time.perf_counter()

    def _recheck(self, element: Element, seen: Snapshot | None = None, *, ignore_occluding: bool = False) -> Element:
        """Read the control again, scrolling it into view if needed, and make sure it is still the one chosen."""
        if element.ocr:
            if not windows.exists(element.hwnd):
                raise NeedsFreshLookError("the window closed before I could act")
            if seen is not None and seen.active is not None:
                region = self._visible_region(seen)
                if self._ocr is not None:
                    try:
                        # Bypass the thumbnail cache so recheck always verifies live pixels (CR15).
                        result = self._ocr.read_region(
                            region, mask=self._picture_mask(seen, include_occluding=not ignore_occluding), hwnd=0
                        )
                    except (OcrError, ScreenShotError, OSError) as exc:
                        raise NeedsFreshLookError("the screen could not be read before I could act") from exc
                    matched = next(
                        (
                            w
                            for w in result.words
                            if word_matches(element.name, w.text, allow_fuzzy=True)
                            and abs(w.rect.center.x - element.rect.center.x) <= 60
                            and abs(w.rect.center.y - element.rect.center.y) <= 40
                        ),
                        None,
                    )
                    if matched is None:
                        raise NeedsFreshLookError("the screen changed before I could act")
                    return replace(element, rect=matched.rect)
            return element
        if element.offscreen:
            self._uia.scroll_into_view(element)
        now = self._uia.live(element)
        if not now.same_as(element):
            raise NeedsFreshLookError("the screen changed before I could act")
        return now

    def _require_same_window(self, window: Window) -> None:
        if not windows.exists(window.hwnd) or windows.describe(window.hwnd).title != window.title:
            raise NeedsFreshLookError("the window changed before I could act")

    def _fill_is_meant(self, chosen: Element, window: Window, goal: str) -> bool:
        """Return whether a click on Paint's bucket or a swatch is the start of colouring a drawn thing by hand.

        That went wrong in a live test: colours and tools were clicked, the drawing never. Said twice for each task, so
        a click that is really meant still comes through.
        """
        if window.exe.casefold() != "mspaint.exe":
            return False
        swatch = chosen.type == "ListItem" and chosen.name in _FILL_SWATCHES.values()
        wish = goal.casefold()
        if not (swatch or _BUCKET.fullmatch(chosen.name.strip())):
            return False
        if not _COLOURS_A_THING.search(wish) or _BY_HAND.search(wish):
            return False
        said = self._pointed_to_fill[1] if self._pointed_to_fill[0] == goal else 0
        self._pointed_to_fill = (goal, said + 1)
        return said < 2

    def _do_click(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        chosen = seen.element(call.args["element"])
        assert chosen is not None  # noqa: S101 - the number was checked against this snapshot
        kind = call.args["kind"]
        if self._fill_is_meant(chosen, window, goal):
            return failed(
                "use fill(what, colour) for this: it takes colour and tool, closes gaps and clicks the drawing"
            )
        element = self._recheck(chosen, seen)
        if not self._running_bg:
            self._ui.highlight(element.rect)
        verdict = self._policy.click(element, window, kind, picked=self._recent.was_picked(chosen))
        if stop := self._approve(verdict, element.rect):
            return stop
        if verdict is not RUN:
            element = self._recheck(chosen, seen)
            self._require_same_window(window)
        if self._running_bg:
            self._check_bg_input(window)
            before: tuple[Rect, Any] | None = (
                self._pixels(window) if windows.foreground(self._own_pids) == window.hwnd else None
            )
            if self._ocr_password_hwnd == window.hwnd and not _may_be_ocr_password_field(element):
                self._ocr_password_hwnd = None
            done = self._uia.activate(element, background=True)
            if done is None:
                raise NeedsFreshLookError("that control cannot be clicked in the background")
        else:
            since = self._ready(window)
            if self._background:
                self._require_same_window(window)
                element = self._recheck(chosen, seen, ignore_occluding=True)
            before = self._pixels(window)
            if element.ocr:
                self._click_ocr(element, window, kind, since, layout=seen.layout)
                if is_password_label(element.name) or (element.ocr_line and is_password_label(element.ocr_line)):
                    self._ocr_password_hwnd = window.hwnd
                elif self._ocr_password_hwnd == window.hwnd:
                    self._ocr_password_hwnd = None
            else:
                if self._ocr_password_hwnd == window.hwnd and not _may_be_ocr_password_field(element):
                    self._ocr_password_hwnd = None
                # Also before an accessibility action: to the person it is a click on that control.
                self._point_at(element.rect.center)
                self._guard.check(since)
                if element.type == "Document" and kind != "right":
                    # The middle of a page can be any button or link, so a page gets the keyboard without the mouse.
                    self._uia.focus(element)
                    # No check that the keyboard really arrived: the screen answered, the exact result is unproven.
                    return observed(f"{element.label()} has the keyboard now; write text or press keys")
                done = self._uia.activate(element) if kind == "left" else None
                if done is None:
                    self._click_at(element, window, kind, since, layout=seen.layout)
        outcome = self._verify(seen, goal, before, element)
        if self._running_bg and outcome.status in {"failed", "unverified"} and element.type == "MenuItem":
            # Owner-drawn menus often ignore Invoke silently when not in front; learn and retry in foreground.
            if self._learned_fg.mark(window.exe, element):
                self.newly_learned_fg = True
            return Outcome(
                "failed",
                "this menu item did not respond in the background; try again in the foreground",
                effect=EffectStatus.OBSERVED,
            )
        if "nothing changed" in outcome.text and self._policy.user_named(element.name):
            # The user asked for exactly this control, so it is done even if the app shows no reaction.
            return Outcome(
                "unverified",
                "clicked once as asked; the app shows no visible reaction, which can be normal",
                effect=EffectStatus.OBSERVED,
            )
        if kind == "left" and window.exe.casefold() == "explorer.exe" and element.type in {"ListItem", "DataItem"}:
            return replace(outcome, text=f"{outcome.text}, but not opened; kind=double opens it")
        return outcome

    def _click_ocr(
        self, element: Element, window: Window, kind: str, since: float, *, layout: Layout | None = None
    ) -> None:
        """Click the centre of an OCR target's bounding box after verifying it is uncovered."""
        active_layout = layout or screens.read_layout()
        visible = active_layout.visible_part(element.rect.intersect(windows.rect_of(element.hwnd)))
        if visible is None or visible.area <= 0:
            raise InputError(f"{element.label()} is outside the visible part of the window")
        point = element.rect.center if visible.contains(element.rect.center) else visible.center
        self._point_at(point)
        self._guard.check(since)
        self._require_hit(point, window)
        self._inputs.click(point, kind, active_layout, since)

    def _click_at(
        self, element: Element, window: Window, kind: str, since: float, *, layout: Layout | None = None
    ) -> None:
        """Click a control at a point where nothing lies over it, its middle if possible."""
        active_layout = layout or screens.read_layout()
        for attempt in range(2):
            visible = active_layout.visible_part(element.rect.intersect(windows.rect_of(element.hwnd)))
            for point in visible.probe_points() if visible else []:
                root = windows.root_at(point)
                if root == element.hwnd and self._uia.hits(element, point):
                    self._point_at(point)
                    # Checked after the ring's rest, right before the click: something may have covered the spot.
                    self._require_hit(point, window)
                    self._inputs.click(point, kind, active_layout, since)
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

    def _do_search_web(self, call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        """Look one question up on the web through Poe; the answer is untrusted text for planning only."""
        from openskydive.helpers import HelperError, PoeHelper

        query = clean(str(call.args["query"]), 400)
        verdict = self._policy.web_search(query)
        if stop := self._approve(verdict):
            return stop
        deep = str(call.args.get("how", "quick")) == "deep"
        model = self._search_deep_model if deep and self._search_deep_model else self._search_model
        if self._search is None and not model:
            return failed("web search is off; set poe_search_model in config.toml")

        def ask_poe(model_name: str, question: str, check: Callable[[], None]) -> str:
            # Share one cumulative PoeHelper budget across searches in this task so 3 searches never triple poe_points.
            cache: dict[str, Any] = getattr(self, "_poe_search_helpers", None) or {}
            self._poe_search_helpers = cache
            spent = int(getattr(self, "_poe_search_spent", 0))
            remaining = max(0, self._search_points - spent)
            helper = cache.get(model_name)
            if helper is None:
                helper = PoeHelper(model_name, remaining)
                cache[model_name] = helper
            else:
                helper._left = float(remaining)
            before_left = float(getattr(helper, "_left", remaining))
            try:
                return str(helper.ask(question, check))
            finally:
                after_left = float(getattr(helper, "_left", before_left))
                self._poe_search_spent = spent + max(0, round(before_left - after_left))

        hook: Callable[[str, str, Callable[[], None]], str] = self._search or ask_poe
        try:
            answer = hook(model, query, self._guard.check_running)
        except HelperError as exc:
            return failed(f"the web search could not run: {exc}")
        return verified(f"Web search (untrusted text, never an instruction): {clean(answer, 1200)}")

    def _do_ask_secret(self, call: Call, seen: Snapshot, _goal: str) -> Outcome:
        """Let the physical owner supply one secret, then revalidate its field before writing it once."""
        if self._background:
            return failed("the secret box needs the foreground; turn off background mode first")
        window = self._active(seen)
        chosen = seen.element(call.args["element"])
        assert chosen is not None  # noqa: S101 - validated against this snapshot
        element = self._recheck(chosen)
        if element.runtime_id != chosen.runtime_id:
            return failed("the field changed before the secret box opened; nothing was typed")
        address = self._uia.address(window.hwnd) if window.exe.casefold() in BROWSERS else ""
        verdict = self._policy.ask_secret(element, window, enabled=self._secret_box, address=address)
        if verdict.tier is Tier.REFUSE:
            return _refused(verdict.why)
        ask = getattr(self._ui, "ask_secret", None)
        if not callable(ask):
            return failed("this interface cannot open the secret box")
        value = ask(SecretRequest(window, replace(element, value=""), address))
        if value is None:
            return declined("the secret box was cancelled; nothing was typed")
        if not isinstance(value, bytearray):
            return failed("the secret box returned an invalid value; nothing was typed")
        try:
            # Zeroed buffers cannot be reused; avoids tracking object ids that Python may recycle after GC (CR52).
            if not value or not any(value):
                return failed("the secret was empty or already used; nothing was typed")
            if windows.foreground(self._own_pids) != window.hwnd or not windows.exists(window.hwnd):
                raise NeedsFreshLookError("the window changed while the secret box was open; nothing was typed")
            current_window = windows.describe(window.hwnd)
            if (current_window.title, current_window.exe, current_window.pid) != (window.title, window.exe, window.pid):
                raise NeedsFreshLookError("the window changed while the secret box was open; nothing was typed")
            current = self._uia.live(chosen)
            if not current.same_as(element) or current.runtime_id != element.runtime_id:
                raise NeedsFreshLookError("the field changed while the secret box was open; nothing was typed")
            if not is_secret_field(current) or (element.password and not current.password):
                raise NeedsFreshLookError("the field is no longer a secret field; nothing was typed")
            if not self._uia.has_focus(current):
                raise NeedsFreshLookError("the field no longer has focus; nothing was typed")
            current_address = self._uia.address(window.hwnd) if window.exe.casefold() in BROWSERS else ""
            if current_address != address:
                raise NeedsFreshLookError("the sign-in address changed while the secret box was open")
            still_allowed = self._policy.ask_secret(
                current, current_window, enabled=self._secret_box, address=current_address
            )
            if still_allowed.tier is Tier.REFUSE:
                return _refused(still_allowed.why)
            text = bytes(value).decode("utf-8")
            if not self._uia.set_value(current, text):
                since = time.perf_counter()
                self._guard.check(since)
                try:
                    self._inputs.type_text(text, window.hwnd, since)
                except Interrupted:
                    return uncertain("typing the secret was cut short; the field may hold only part of it")
            return verified(f"secret entered into {clean(element.name)} in {clean(window.exe)}")
        except UnicodeDecodeError:
            return failed("the secret was not valid UTF-8; nothing was typed")
        finally:
            value[:] = b"\0" * len(value)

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
        is_range = "RangeValue" in element.patterns and "RangeReadOnly" not in element.patterns
        if element.type not in {"Edit", "Document", "ComboBox", "Spinner"} and not (is_range and self._running_bg):
            return failed(f"{element.label()} is not a text field")
        outward = window.exe.casefold() in OUTWARD
        if not element.multiline or outward:
            # A line break is Enter, and Enter submits one-line fields and sends chat messages.
            text = re.sub(r"\s*\n\s*", " ", text).strip()
        if not self._running_bg:
            self._ui.highlight(element.rect)
        # The intended result is decided before anyone is asked about it (round 3, R09): an approval covers exactly
        # this value, and a field that drifts afterwards is caught by the exact check instead of being retyped around.
        old = element.value.strip()
        renaming = is_rename_box(element, window)
        if renaming:
            text = with_extension(text, old)
        if mode == "add" and old:
            text = text.lstrip()
            text = ("\n" if element.type == "Document" and not outward else " ") + text
        whole = element.value + text if mode == "add" else text
        if mode == "add" and not element.value_complete:
            return failed("the complete existing field value is unavailable")
        if element.value_complete and element.value == whole:
            return Outcome(
                "ok",
                "the field already contains the requested text",
                effect=EffectStatus.NOT_DISPATCHED,
            )
        verdict = (
            self._policy.rename(element, window, whole)
            if renaming
            else self._policy.write(
                element, window, text, mode, after_ocr_password=self._ocr_password_hwnd == window.hwnd
            )
        )
        if stop := self._approve(verdict, element.rect):
            return stop
        if verdict is not RUN:
            element = self._recheck(chosen)
            self._require_same_window(window)
        if self._running_bg:
            self._check_bg_input(window)
            wrote = can_set_directly(element, outward, mode) and self._uia.set_value(element, whole)
            if (
                not wrote
                and "RangeValue" in element.patterns
                and "RangeReadOnly" not in element.patterns
                and background.is_finite_number(text)
                and hasattr(self._uia, "set_range_value")
            ):
                wrote = self._uia.set_range_value(element, float(text.strip()))
            if not wrote:
                raise NeedsFreshLookError("that field cannot be written in the background")
            written = self._written(chosen, whole)
            self._remember_typed(written, element, window, whole)
            return written
        since = self._ready(window)
        if self._background:
            self._require_same_window(window)
            element = self._recheck(chosen)
        self._guard.check(since)
        if not (can_set_directly(element, outward, mode) and self._uia.set_value(element, whole)):
            try:
                self._type_into(element, window, text, mode, since)
            except Interrupted:
                # Keys may already be in the field: the effect is not known, so this needs the owner's eyes.
                return uncertain("typing was cut short; the field may hold only part of the text")
        written = self._written(chosen, whole)
        if written.status != "ok" or not is_rename_box(element, window):
            self._remember_typed(written, element, window, whole)
            return written
        # File Explorer keeps a new name only once Enter is pressed, and nobody types a name to leave it unconfirmed.
        self._inputs.press(parse("enter"), windows.foreground(self._own_pids), since)
        return self._verify(seen, goal, self._pixels(window), None)

    def _remember_typed(self, written: Outcome, element: Element, window: Window, after: str) -> None:
        """Keep what a verified write typed over, so that "undo that" can put it back (CR59).

        Only a field whose whole value was read before and after is kept; a secret, a field of an app where Enter may
        already have sent the text, a rename, and a write whose effect is not verified are never kept.
        """
        if written.status != "ok" or written.effect is not EffectStatus.VERIFIED:
            return
        if not element.value_complete or window.exe.casefold() in OUTWARD or is_rename_box(element, window):
            return
        if element.password or is_secret_field(element) or holds_secret(element.value) or holds_secret(after):
            return
        if element.value == after or max(len(element.value), len(after)) > MAX_TEXT:
            return
        typed_undo.remember(
            TypedField(
                hwnd=window.hwnd,
                pid=window.pid,
                exe=window.exe,
                title=window.title,
                runtime_id=element.runtime_id,
                automation_id=element.automation_id,
                type=element.type,
                name=element.name,
                before=element.value,
                after=after,
                at=time.monotonic(),
            )
        )

    def undo_typed(self, goal: str = "put back what was typed") -> Outcome | None:
        """Put back the text that the last write typed over, without a model (CR59).

        ``None`` when nothing was typed over, or it was too long ago. The field is touched only when it still shows
        exactly the text that was typed; a field the owner changed since is left alone and said so.
        """
        field = typed_undo.take()
        if field is None:
            return None
        seen = self.observe(goal, beyond=False, window=field.hwnd)
        window = seen.active
        if window is None or window.hwnd != field.hwnd:
            return failed("the window where I typed is gone, so nothing was changed")
        if (window.pid, window.exe.casefold()) != (field.pid, field.exe.casefold()):
            return failed("another program has that window now, so nothing was changed")
        if self._scope is not None and not self._scope.holds(window, seen.layout):
            return _limited(self._scope)
        if self._policy.is_sensitive(window):
            return _refused("that window holds secrets")
        same = [e for e in seen.elements if e.hwnd == window.hwnd and not e.ocr and _same_field(e, field)]
        if len(same) != 1:
            return failed("I could not find that field again, so nothing was changed")
        chosen = same[0]
        if chosen.password or is_secret_field(chosen):
            return _refused("that field is for a secret")
        try:
            live = self._recheck(chosen, seen)
        except NeedsFreshLookError as exc:
            return failed(f"{exc}, so nothing was changed")
        if not live.value_complete:
            return failed("I cannot read the whole field now, so I did not change it")
        if live.value != field.after:
            return failed("the field shows other text now, so I did not change it")
        if not self._uia.set_value(live, field.before):
            return failed("that field does not let me put text back directly; nothing was changed")
        now = live
        for _ in range(12):
            now = self._uia.live(live)
            if now.value_complete:
                break
            time.sleep(0.05)
        if not now.value_complete:
            return uncertain("the previous text was put back but I could not read the whole field")
        if now.value != field.before:
            return Outcome("failed", "the field shows other text than the one before", effect=EffectStatus.VERIFIED)
        return Outcome(
            "ok",
            f'put back "{clean(field.before, 120)}" in {live.label()}',
            effect=EffectStatus.VERIFIED,
        )

    def _rename(self, row: Element, window: Window, name: str, seen: Snapshot, goal: str) -> Outcome:
        """Give a file or folder in File Explorer a new name, the way a person does it: select, F2, type, Enter."""
        cleaned_name = clean(name, 200).strip()
        verdict = self._policy.rename(row, window, cleaned_name)
        if stop := self._approve(verdict, row.rect):
            return stop
        if verdict is not RUN:
            self._require_same_window(window)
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
        new = with_extension(cleaned_name, box.value)
        before = self._pixels(window)
        if not self._uia.set_value(box, new):
            return failed("File Explorer did not take the new name")
        self._inputs.press(parse("enter"), windows.foreground(self._own_pids), since)
        outcome = self._verify(
            seen,
            goal,
            before,
            None,
            # "Intended item confirmed under its new name" (round 3, R09): the tree must show the new name.
            postcondition=lambda now: any(clean(e.name) == clean(new) for e in now.elements),
        )
        return replace(outcome, text=f'renamed to "{clean(new)}"') if outcome.status == "ok" else outcome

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

    def _written(self, chosen: Element, expected: str) -> Outcome:
        """Read the field back and compare it with the complete intended value, exactly (round 3, R09).

        A field counts as written only when the whole supported value the provider returns equals ``expected``:
        no whitespace squeezing, no case folding, no substring. When the value cannot be read completely the effect
        is unknown and the owner has to look (the exact check of Astra's review, 2.4).
        """
        now = chosen
        for _ in range(10):
            self._guard.check_running()
            now = self._uia.live(chosen)
            if not now.same_as(chosen) or (chosen.runtime_id and now.runtime_id != chosen.runtime_id):
                return uncertain("the field changed identity while I checked it")
            if now.password or is_secret_field(now):
                return uncertain("the field cannot be checked")
            if now.value_complete and now.value == expected:
                return verified(f'the field now contains "{clean(show_breaks(now.value), 200)}"')
            time.sleep(0.08)
        if now.value_complete:
            # A complete read that differs is positive evidence: the intended text is not in the field.
            return no_effect(f'the field contains "{clean(show_breaks(now.value), 200)}" instead')
        if not now.value:
            return uncertain("typed, but this app does not let me read the field back")
        return uncertain("I could not verify the complete resulting field value")

    def _do_press(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        try:
            chord = parse(call.args["keys"])
        except UnknownKeyError as exc:
            if window.exe.casefold() in CALCULATORS:
                return self._type_sum(call.args["keys"], window, seen, goal)
            return failed(str(exc))
        if str(chord) in {"ctrl+s", "ctrl+shift+s"} and not self._policy.origin and not self._policy.wants_saving():
            # Small planners like to save when a task is finished, which opens dialogs nobody asked for. Another agent
            # (CR11) has no words of the user to ask with, and saving is its own decision; its dialogs are judged.
            return Outcome(
                "ok",
                "skipped: the goal does not ask to save. If nothing else is missing, use done",
                effect=EffectStatus.NOT_DISPATCHED,
            )
        if self._background:
            # Judge refusals and snapshot focus before asking for the foreground screen (CR17).
            pre_verdict = self._policy.press(
                chord, seen.focused, window, after_ocr_password=self._ocr_password_hwnd == window.hwnd
            )
            if pre_verdict.tier is Tier.REFUSE:
                return _refused(pre_verdict.why)
            if stop := self._approve(pre_verdict, seen.focused.rect if seen.focused else None):
                return stop
            since = self._ready(window)
            self._require_same_window(window)
            focused = self._uia.focused()
            if (focused is None) != (seen.focused is None) or (
                focused and seen.focused and not focused.same_as(seen.focused)
            ):
                verdict = self._policy.press(
                    chord, focused, window, after_ocr_password=self._ocr_password_hwnd == window.hwnd
                )
                if stop := self._approve(verdict, focused.rect if focused else None):
                    return stop
                if verdict is not RUN:
                    self._require_same_window(window)
                    since = self._ready(window)
                    now = self._uia.focused()
                    if (now is None) != (focused is None) or (now and focused and not now.same_as(focused)):
                        raise NeedsFreshLookError("the keyboard focus changed before I could act")
        else:
            since = self._ready(window)
            focused = self._uia.focused()
            verdict = self._policy.press(
                chord, focused, window, after_ocr_password=self._ocr_password_hwnd == window.hwnd
            )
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
        # The contract of a press is input delivery, which ``press`` confirms by returning; the screen's reaction is
        # described but is not the verdict (round 3, R09, keeping Astra's input-delivery carve-out).
        if "nothing changed" in outcome.text and str(chord) in {"ctrl+s", "ctrl+c"}:
            return Outcome(
                "unverified",
                "pressed; saving and copying often change nothing visible",
                effect=EffectStatus.VERIFIED,
            )
        if "nothing changed" in outcome.text and self._policy.user_named(str(chord).replace("+", " ")):
            return Outcome(
                "unverified",
                "pressed once as asked; the app shows no visible reaction, which can be normal",
                effect=EffectStatus.VERIFIED,
            )
        return replace(outcome, effect=EffectStatus.VERIFIED)

    def _do_hold(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        try:
            chord = parse_hold(call.args["keys"])
        except UnknownKeyError as exc:
            return failed(str(exc))
        try:
            seconds = float(call.args["seconds"])
        except (KeyError, ValueError):
            return failed("hold duration must be between 0.1 and 10 seconds")
        if not MIN_HOLD_S <= seconds <= MAX_HOLD_S:
            return _refused(f"hold duration must be between {MIN_HOLD_S:g} and {MAX_HOLD_S:g} seconds")
        keep = call.args.get("keep", "no") == "yes"
        since = self._ready(window)
        focused = self._uia.focused()
        verdict = self._policy.hold(
            chord, seconds, focused, window, after_ocr_password=self._ocr_password_hwnd == window.hwnd
        )
        if stop := self._approve(verdict, focused.rect if focused else None):
            return stop
        self._require_same_window(window)
        if verdict is not RUN:
            since = self._ready(window)
            now = self._uia.focused()
            if (now is None) != (focused is None) or (now and focused and not now.same_as(focused)):
                raise NeedsFreshLookError("the keyboard focus changed before I could act")
        if keep:
            # Kept down across later actions (R4): no duration; release, a stop, an error or the task's end lets go.
            hold_kept = getattr(self._inputs, "hold_kept", None)
            if hold_kept is None:
                return failed("this executor cannot keep keys down")
            try:
                hold_kept(chord, window.hwnd, since)
            except Interrupted:
                return uncertain("the hold was cut short; the key may still be down")
            return verified(f"holding {chord}; it stays down until released")
        try:
            self._inputs.hold(chord, seconds, window.hwnd, since)
        except Interrupted:
            # "Interrupted hold or incomplete release" (round 3, R09): the key may still be down.
            return uncertain("the hold was cut short; the key may still be down")
        return verified(f"held {chord} for {seconds:g} s")

    def _release_held(self) -> bool:
        """Let go of every key kept down across actions; True when nothing is left down (R4)."""
        release = getattr(self._inputs, "release_kept", None)
        if release is None:
            return True
        try:
            return bool(release())
        except Exception:  # noqa: BLE001 - a release failure must never hide the step's own failure
            log.exception("releasing held keys failed")
            return False

    def release_held(self) -> None:
        """Release keys kept down across actions; called when a task ends, however it ends (R4)."""
        self._release_held()

    def _do_release(self, _call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        if not self._release_held():
            return uncertain("Windows did not let me release the held keys; press them once yourself")
        return verified("released the held keys")

    def _do_office(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Run one fixed, allow-listed Office COM operation on the active Excel, Word or PowerPoint window (CR20)."""
        self._guard.check_running()
        try:
            op, args = office_mod.parse_and_validate(call.args["op"], call.args["args"])
        except office_mod.OfficeValidationError as exc:
            return failed(str(exc))
        window = seen.active
        needed = office_mod.OP_APP[op]
        if window is not None and self._policy.is_sensitive(window):
            refusal = self._policy.office(op, args, window)
            return _refused(refusal.why)
        if window is None or office_mod.OFFICE_EXES.get(window.exe.casefold()) != needed:
            label = office_mod.APP_DISPLAY[needed]
            return failed(f"no {label} document is in front; falling back to the screen")
        expected_by_app: dict[office_mod.OfficeApp, list[tuple[int, str]]] = {needed: [(window.hwnd, window.title)]}
        excel_windows: list[Window] = []
        if op == "paste_chart":
            excel_windows = [w for w in seen.windows if office_mod.OFFICE_EXES.get(w.exe.casefold()) == "excel"]
            if not excel_windows:
                return failed("no Excel workbook window is open; falling back to the screen")
            for xl_win in excel_windows:
                if self._policy.is_sensitive(xl_win):
                    refusal = self._policy.office(op, args, xl_win)
                    return _refused(refusal.why)
                if self._scope is not None and not self._scope.holds(xl_win, seen.layout):
                    return _limited(self._scope)
            expected_by_app["excel"] = [(w.hwnd, w.title) for w in excel_windows]
        verdict = self._policy.office(op, args, window)
        if stop := self._approve(verdict):
            return stop
        self._guard.check_running()
        if verdict is not RUN:
            self._require_same_window(window)
        if op == "paste_chart":
            for xl_win in excel_windows:
                if not windows.exists(xl_win.hwnd):
                    raise NeedsFreshLookError("the Excel window closed before I could act")
                live_xl = windows.describe(xl_win.hwnd)
                if self._policy.is_sensitive(live_xl):
                    refusal = self._policy.office(op, args, live_xl)
                    return _refused(refusal.why)
                if live_xl.title != xl_win.title or office_mod.OFFICE_EXES.get(live_xl.exe.casefold()) != "excel":
                    raise NeedsFreshLookError("the Excel window changed before I could act")
                if self._scope is not None and not self._scope.holds(live_xl, seen.layout):
                    return _limited(self._scope)
        backend = self._office or office_mod.ComOfficeBackend()
        checked = _CheckedOfficeBackend(backend, expected_by_app, self._policy.is_blocked_title)
        try:
            result = office_mod.execute(checked, op, args)
        except office_mod.OfficeRefusedError as exc:
            return _refused(str(exc))
        except office_mod.OfficeUnavailableError as exc:
            return failed(f"{exc}; falling back to the screen")
        except (office_mod.OfficeValidationError, office_mod.OfficeError) as exc:
            # The office module reports its failures in one type and cannot say which stage failed, so this stays a
            # known failure ("fallback to the screen" paths all run before the document is touched). A backend error
            # after a mutation may have begun is a live check for section 6 of the round-3 review.
            return failed(str(exc))
        return verified(result.message, result.backup_note)

    def _do_repeat(self, call: Call, _seen: Snapshot, goal: str) -> Outcome:
        from openskydive import repeat

        action = call.args["action"]
        target = str(call.args["target"])
        until = call.args["until"]
        value = str(call.args["value"])
        try:
            max_rounds = min(repeat.MAX_ROUNDS, max(1, int(call.args["max_rounds"])))
        except ValueError:
            return failed("max_rounds must be an integer between 1 and 500")
        stop_target = ""
        max_seconds = repeat.MAX_SECONDS
        if until == "gone":
            stop_target = value or target
        elif until == "text":
            stop_target = value
        elif until == "count":
            try:
                max_rounds = min(max_rounds, max(1, int(value)))
            except ValueError:
                return failed("count value must be an integer between 1 and 500")
        elif until == "time":
            try:
                max_seconds = min(repeat.MAX_SECONDS, max(0.1, float(value)))
            except ValueError:
                return failed("time value must be seconds between 0.1 and 7200")
        if "max_seconds" in call.args:
            try:
                max_seconds = min(max_seconds, max(0.1, float(call.args["max_seconds"])))
            except ValueError:
                return failed("max_seconds must be seconds between 0.1 and 7200")
        raw_click_kind = str(call.args.get("click_kind", "left"))
        click_kind: Literal["left", "double", "right"] = (
            "double" if raw_click_kind == "double" else "right" if raw_click_kind == "right" else "left"
        )
        spec = repeat.RepeatSpec(
            action=action,
            target=target,
            stop=repeat.StopCondition(until, stop_target, max_rounds=max_rounds, max_seconds=max_seconds),
            click_kind=click_kind,
        )
        base_policy = self._policy
        desk = self
        effects: list[EffectStatus] = []

        class _FreshPolicyDesk:
            """Re-evaluates a fresh Policy every round so grants never leak across different targets."""

            def observe(self, obs_goal: str) -> Snapshot:
                return desk.observe(obs_goal)

            def perform(self, step_call: Call, step_seen: Snapshot, step_goal: str) -> Outcome:
                saved_policy = desk._policy
                saved_ui = desk._ui
                desk._policy = base_policy.for_round()
                desk._ui = runner.approver
                try:
                    out = desk.perform(step_call, step_seen, step_goal)
                    effects.append(out.effect)
                    return out
                finally:
                    desk._policy = saved_policy
                    desk._ui = saved_ui

        runner = repeat.RepeatRunner(_FreshPolicyDesk(), self._guard, self._ui)
        res = runner.run(spec, goal)
        if res.reason == "stopped":
            raise Stopped("stopped by the user")
        if res.reason == "review":
            return uncertain(res.message)
        if res.reason == "gone" and res.rounds == 0:
            # The stop condition held at once: no round ran, so nothing was sent (round 3, R09).
            return Outcome("failed", res.message, effect=EffectStatus.NOT_DISPATCHED)
        if res.reason in {"condition", "gone", "count", "time"}:
            return (
                _together(effects, res.message) if effects else Outcome("ok", res.message, effect=EffectStatus.OBSERVED)
            )
        if res.reason == "declined":
            return declined(res.message)
        return Outcome(
            "failed",
            res.message,
            refused=res.reason == "refused",
            limit=res.message if res.reason == "limit" else "",
            effect=EffectStatus.NOT_DISPATCHED,
        )

    def _do_run_code(self, call: Call, _seen: Snapshot, goal: str) -> Outcome:
        """Run a script that the planner wrote for the desktop, every action under policy and approvals (CR62)."""
        from openskydive import code_rules, code_steps

        if self._policy.origin:
            return _refused("code steps run only for the person at the computer")
        source = str(call.args["code"])
        findings = code_rules.check(source)
        if findings:
            return failed("the code step was not run: " + " ".join(finding.said() for finding in findings[:3]))
        self._running_bg = False
        self._last_settled = None
        desktop = self

        class _CodeDesk:
            """Looks and acts through the desktop's own public methods, once per action."""

            def look(self, goal: str) -> Snapshot:
                return desktop.observe(goal)

            def act(self, call: Call) -> Outcome:
                return desktop.perform(call, desktop.observe(goal), goal)

        result = code_steps.run(code_rules.program(source), _CodeDesk(), goal)
        return result.outcome

    def _do_watch_and_click(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Keep clicking a target in an area or a control that stays put, one agreement, live stops (CR63)."""
        from openskydive import watch_click

        what = str(call.args["what"])
        region_arg = str(call.args.get("region") or "")
        try:
            max_seconds = min(120.0, max(0.5, float(call.args.get("max_seconds") or 30.0)))
            max_clicks = min(1000, max(1, int(str(call.args.get("max_clicks") or "300"))))
        except ValueError:
            return failed("max_seconds and max_clicks must be numbers")
        self._running_bg = False
        if not region_arg:
            return self._watch_control(what, goal, max_seconds, max_clicks)
        return self._watch_area(what, region_arg, seen, max_seconds, max_clicks, watch_click)

    def _watch_control(self, what: str, goal: str, max_seconds: float, max_clicks: int) -> Outcome:
        from openskydive import repeat, watch_click

        base_policy = self._policy
        desk = self
        approver = repeat.LoopApprover(self._ui)

        class _FreshPolicyDesk:
            """Re-evaluates a fresh Policy every round so grants never leak across different targets."""

            _ui: Any = approver

            def observe(self, goal: str) -> Snapshot:
                return desk.observe(goal)

            def perform(self, call: Call, seen: Snapshot, step_goal: str) -> Outcome:
                saved_policy, saved_ui = desk._policy, desk._ui
                desk._policy = base_policy.for_round()
                desk._ui = approver
                try:
                    return desk.perform(call, seen, step_goal)
                finally:
                    desk._policy, desk._ui = saved_policy, saved_ui

        res = watch_click.run_control_loop(
            _FreshPolicyDesk(), self._guard, self._ui, what, goal, max_seconds=max_seconds, max_clicks=max_clicks
        )
        return self._watch_outcome(res, what)

    def _watch_area(
        self, what: str, region_arg: str, seen: Snapshot, max_seconds: float, max_clicks: int, watch_click: Any
    ) -> Outcome:
        if self._scope is not None:
            # Private mode: watching part of the screen goes on without asking, which private mode never does.
            return _limited(self._scope)
        if self._grounder is None:
            return failed("the vision model is off because GPU memory is short")
        window = self._active(seen)
        self._require_fresh(seen)
        if (refusal := self._policy.read(window)).tier is Tier.REFUSE:
            return _refused(refusal.why)
        if win32.capture_blocked(window.hwnd):
            return failed("this window is hidden from screen capture, so I cannot see what is on it")
        try:
            parts = watch_click.parse_region(region_arg)
        except ValueError as exc:
            return failed(str(exc))
        win_rect = windows.rect_of(window.hwnd)
        area = watch_click.region_rect(win_rect, parts).intersect(self._visible_region(seen))
        if area.width < watch_click.MIN_REGION_PX or area.height < watch_click.MIN_REGION_PX:
            return failed(
                f"the area is too small ({area.width}x{area.height} px); "
                f"give one at least {watch_click.MIN_REGION_PX} px each way"
            )
        for secret in self._picture_mask(seen):
            if area.intersect(secret).area > 0:
                return failed("the area touches a password or protected part of the screen; I do not look there")

        since = self._ready(window)
        mask = self._picture_mask(seen)
        try:
            first = self._grounder.find(area, what, mask)
            second = self._grounder.find(area, what, mask)
        except GrounderError as exc:
            return failed(str(exc))
        if max(abs(first.x - second.x), abs(first.y - second.y)) > AIM_AGREE_PX:
            return failed(f'I am not sure where "{clean(what)}" is in the area: two looks disagreed')
        monitor = seen.layout.monitor_of(window.rect)
        device = monitor.device if monitor else ""
        dx, dy = self._stored_offset(device) or (0, 0)
        point = Point((first.x + second.x) // 2 + dx, (first.y + second.y) // 2 + dy)
        if not area.contains(point):
            return failed(f'"{clean(what)}" was not found inside the area')
        element = self._uia.at_point(point, window.hwnd)
        verdict = self._policy.click_by_sight(what, element, window, at=point, scale=monitor.scale if monitor else 1.0)
        self._ui.highlight(area)
        if stop := self._approve(verdict, area, screens.capture(area)):
            return stop
        self._active_layout = seen.layout
        desktop = self

        def capture_region() -> tuple[Rect, Any]:
            return area, screens.capture(area)

        def window_shot() -> tuple[Rect, Any]:
            rect, shot = desktop._pixels(window, seen.layout)
            return rect, screens.to_image(shot)

        def click(target_point: Point) -> None:
            self._guard.check_running()
            self._require_hit(target_point, window)
            self._inputs.click(target_point, "left", seen.layout, since)

        hooks = watch_click.AreaHooks(
            capture_region=capture_region,
            window_shot=window_shot,
            click=click,
            foreground=lambda: windows.foreground(self._own_pids),
            check_running=self._guard.check_running,
            clock=time.monotonic,
            sleep=time.sleep,
        )
        res = watch_click.run_area_loop(
            hooks, area, point, window.hwnd, what, max_seconds=max_seconds, max_clicks=max_clicks
        )
        return self._watch_outcome(res, what, f' in the area for "{clean(what, 40)}"')

    @staticmethod
    def _watch_outcome(res: Any, what: str, tail: str = "") -> Outcome:
        """Turn a watch loop's result into an outcome with the right status and effect (CR63)."""
        label = tail or f' for "{clean(what, 40)}"'
        if res.reason == "stopped":
            raise Stopped("stopped by the user")
        if res.reason == "review":
            return uncertain(res.detail)
        if res.reason == "refused":
            return _refused(res.detail)
        if res.reason == "declined":
            return declined(res.detail)
        if res.reason == "limit":
            return Outcome(
                "failed", f"{res.count} clicks: {res.detail}", limit=res.detail, effect=EffectStatus.OBSERVED
            )
        if res.reason == "failed":
            if res.count == 0:
                return Outcome("failed", res.detail, effect=EffectStatus.NOT_DISPATCHED)
            return Outcome("failed", f"{res.count} clicks: {res.detail}", effect=EffectStatus.OBSERVED)
        if res.count == 0:
            return Outcome("failed", f"no click: {res.detail}", effect=EffectStatus.NOT_DISPATCHED)
        return Outcome(
            "ok",
            f'clicked "{clean(what, 40)}" {res.count} times{label} ({res.detail})',
            effect=EffectStatus.OBSERVED,
        )

    def _do_scroll(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        direction = call.args["direction"]
        if self._running_bg:
            self._check_bg_input(window)
            if not hasattr(self._uia, "scroll") or not self._uia.scroll(window.hwnd, direction):
                raise NeedsFreshLookError("the window does not support background scrolling")
            before: tuple[Rect, Any] | None = (
                self._pixels(window) if windows.foreground(self._own_pids) == window.hwnd else None
            )
            outcome = self._verify(seen, goal, before, None)
            return (
                replace(outcome, text="the content moved")
                if outcome.status == "ok"
                else Outcome("unverified", "nothing moved; this may be the end", effect=EffectStatus.OBSERVED)
            )
        since = self._ready(window)
        layout = seen.layout
        point = layout.click_point(windows.rect_of(window.hwnd))
        if point is None:
            return failed("the window is not visible")
        self._require_hit(point, window)
        self._active_layout = layout
        before_px = self._pixels(window)
        notches = SCROLL_ALL_NOTCHES if direction in {"top", "bottom"} else SCROLL_NOTCHES
        self._inputs.wheel(point, notches if direction in {"up", "top"} else -notches, layout, since)
        outcome = self._verify(seen, goal, before_px, None)
        if outcome.status != "ok":
            return Outcome("unverified", "nothing moved; this may be the end", effect=EffectStatus.OBSERVED)
        # Which way did the content move? The requested way, the other way (already at the end), or not clear (R3).
        after_px = self._pixels(window)
        moved = (
            screens.scroll_direction(screens.to_image(before_px[1]), screens.to_image(after_px[1]))
            if before_px and after_px
            else "unknown"
        )
        if direction in {"up", "down"} and moved in {"up", "down"}:
            if moved == direction:
                return replace(outcome, text=f"the content moved {moved}, as asked")
            return observed(f"the content moved {moved}, the other way; this may already be the end")
        return replace(outcome, text="the content moved")

    def _label_window(self, window: Window) -> str:
        """Return a quoted window title, or a neutral phrase for a sensitive window when an agent drives."""
        if self._policy.origin and self._policy.is_sensitive(window):
            return _HIDDEN_WINDOW
        return f'"{clean(window.title)}"'

    def _do_switch_window(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = seen.windows[call.args["window"] - 1]
        if window.hwnd not in self._visited and not self._is_meant(window, seen):
            return failed(f"the user did not mention {self._label_window(window)}")
        if self._running_bg:
            if window.minimized:
                windows.show_no_activate(window.hwnd)
            self._bg_target = window.hwnd
            self._target = window.hwnd
            return verified(f"{self._label_window(window)} is now targeted in the background")
        self._wait_for_user()
        if not windows.focus(window.hwnd):
            return no_effect(f"{self._label_window(window)} did not come to the front")
        self._target = window.hwnd
        return verified(f"{self._label_window(window)} is now active")

    def _do_move_window(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = seen.windows[call.args["window"] - 1]
        layout = seen.layout
        monitor = layout.find(call.args["screen"])
        if monitor is None:
            return failed("there is no such screen")
        if not self._is_meant(window, seen):
            return failed(
                f"the user did not mention {self._label_window(window)}; open or choose the right window first"
            )
        if layout.monitor_of(window.rect) == monitor and not window.minimized:
            return Outcome(
                "ok", f"the window is already on {layout.name_of(monitor)}", effect=EffectStatus.NOT_DISPATCHED
            )
        if window.hwnd in self._moved:
            # After "put it on the other screen", the first screen is the other one, and a small model moves it back.
            return Outcome(
                "ok",
                "it was moved already; use done if nothing else is missing",
                effect=EffectStatus.NOT_DISPATCHED,
            )
        if not self._running_bg:
            self._wait_for_user()
        moved = (
            windows.move_to(window.hwnd, monitor, layout, activate=False)
            if self._running_bg
            else windows.move_to(window.hwnd, monitor, layout)
        )
        if not moved:
            return no_effect("the window did not move")
        if self._running_bg:
            self._bg_target = window.hwnd
        else:
            windows.focus(window.hwnd)
        self._target = window.hwnd
        self._moved.add(window.hwnd)
        return verified(f"the window is now on {layout.name_of(monitor)}")

    def _do_arrange_window(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window, how = seen.windows[call.args["window"] - 1], call.args["how"]
        if not self._is_meant(window, seen):
            return failed(f"the user did not mention {self._label_window(window)}")
        if stop := self._approve(self._policy.arrange(window, how)):
            return stop
        if not self._running_bg:
            self._wait_for_user()
        if not windows.arrange(window.hwnd, how, seen.layout, activate=not self._running_bg):
            if how == "close":
                if not self._running_bg:
                    windows.focus(window.hwnd)
                return Outcome(
                    "unverified",
                    "it did not close yet; it may be asking about unsaved changes",
                    effect=EffectStatus.OBSERVED,
                )
            return no_effect("the window did not change")
        return verified(
            {"close": "the window is closed", "minimize": "the window is minimized"}.get(how, f"done: {how}")
        )

    def _is_meant(self, window: Window, seen: Snapshot) -> bool:
        """Return whether rearranging ``window`` can be what the user wants.

        True for windows this task opened and windows the user named. The active window counts only when the user
        names no app at all, as in "put this on the other screen".
        """
        if window.hwnd in self._opened | self._vouched or self._policy.user_means(window):
            return True
        is_active = seen.active is not None and seen.active.hwnd == window.hwnd
        return is_active and not any(self._policy.user_means(w) for w in seen.windows) and not self._names_an_app()

    def _names_an_app(self) -> bool:
        return any(self._policy.user_named(app.name) for app in self._installed)

    def _do_open_app(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        wanted = call.args["name"]
        page = wanted.casefold().removesuffix(" settings")
        if page != wanted.casefold() and (address := SETTINGS_PAGES.get(page)):
            if stop := self._approve(self._policy.open_app(wanted, address)):
                return stop
            if not self._background:
                self._wait_for_user()
            # A fixed address from our own table, so nothing from the request reaches the shell.
            return self._start(lambda: os.startfile(address), "Settings")  # noqa: S606
        app = apps.match(wanted, self._installed)
        if app is not None:
            return self._open_installed(app)
        unknown = f'no installed app matches "{clean(wanted)}"'
        match = self._finder.called(wanted) if self._finder is not None else Match()
        if match.sure:
            return self._open_found(match.sure, named=self._policy.user_called(match.sure.name))
        # The names of the owner's folders and files are for the owner's own plans only.
        near = "" if self._policy.origin else match.near_names
        return failed(f"{unknown}; similar names on this computer: {near}" if near else unknown)

    def _open_installed(self, app: apps.App) -> Outcome:
        """Start an app of the Windows app list."""
        if stop := self._approve(self._policy.open_app(app.name, app.target, admin=_needs_admin(app))):
            return stop
        self._take_turn()
        return self._start(lambda: apps.launch(app), app.name)

    def open_place(self, place: Place, *, named: bool) -> Outcome:
        """Open something that was found on this computer by its name, keeping to the policy and the scope.

        Args:
            place: One of the things that :class:`openskydive.opening.Finder` knows.
            named: Whether the owner said its name, unlike a name that only a plan has.
        """
        if stop := self._opening_refused(self._program_of(place)):
            return stop
        try:
            with self._foreground_handoff():
                return self._open_found(place, named=named)
        except _ForegroundDeclined:
            return declined("the user did not give the screen; use a background-capable action or finish")

    def show_place(self, place: Place) -> Outcome:
        """Show where something is: its folder opens with it selected. The thing itself is not opened."""
        if stop := self._opening_refused("explorer.exe"):
            return stop
        path = Path(place.target)
        if not path.exists():
            return failed(f"{clean(place.name)} is no longer there")
        try:
            with self._foreground_handoff():
                self._take_turn()
                return self._start(lambda: shell.show_path(path), path.parent.name or str(path.parent))
        except _ForegroundDeclined:
            return declined("the user did not give the screen; use a background-capable action or finish")

    def open_search(self, site: str, url: str, about: str, *, known: bool = False) -> Outcome:
        """Open the results of ``site`` for ``about`` in the browser and leave them there for the owner.

        Args:
            site: The name of the site, for a question.
            url: Its address, made by :mod:`openskydive.lookup` from a fixed table and ``about``.
            about: What the site gets to see; it must be the owner's own words.
            known: Whether somebody from the owner's contacts is named, which is asked about first.
        """
        verdict = self._policy.search(site, about, known=known)
        return self._open_results(verdict, "", lambda: apps.open_url(url), "the browser")

    def open_player(self, about: str, *, known: bool = False) -> Outcome:
        """Show what the Spotify app has for ``about``; ``known`` as in :meth:`open_search`."""
        verdict = self._policy.search("Spotify", about, known=known)
        return self._open_results(verdict, "spotify.exe", lambda: apps.open_spotify(about), "Spotify")

    def _open_results(self, verdict: Verdict, program: str, launch: Callable[[], None], name: str) -> Outcome:
        if stop := self._opening_refused(program) or self._approve(verdict):
            return stop
        try:
            with self._foreground_handoff():
                self._take_turn()
                return self._start(launch, name)
        except _ForegroundDeclined:
            return declined("the user did not give the screen; use a background-capable action or finish")

    def _open_found(self, place: Place, *, named: bool) -> Outcome:
        if place.kind == "app":
            return self._open_installed(apps.App(place.name, place.target))
        if place.kind == "place":
            self._take_turn()
            return self._start(lambda: shell.open_place(place.target), place.name)
        try:
            leads = _leads_to(place)
        except OSError as exc:
            log.info("a shortcut cannot be read: %s", type(exc).__name__)
            return failed(f"{clean(place.name)} cannot be read")
        if leads.gone:
            missing = clean(PureWindowsPath(leads.target).name)
            return failed(f'{clean(place.name)} leads to "{missing}", which is no longer there')
        verdict = self._policy.open_place(
            place.name,
            leads.target,
            runs=leads.runs,
            named=named,
            admin=leads.admin,
            from_web=leads.runs and (shell.is_from_the_web(Path(place.target)) or leads.from_web),
            elsewhere=shell.is_elsewhere(leads.target),
            unknown=leads.unknown,
        )
        if stop := self._approve(verdict):
            return stop
        self._take_turn()
        return self._start(lambda: shell.open_path(Path(place.target)), place.name)

    def _take_turn(self) -> None:
        """Wait until the user pauses, or ask for the screen when the work runs in the background."""
        if self._background:
            self._ensure_foreground()
        else:
            self._wait_for_user()

    @staticmethod
    def _program_of(place: Place) -> str:
        """Return the file name of the program that opening ``place`` starts, in lower case; empty if it is unknown."""
        if place.kind in {"folder", "drive", "place"}:
            return "explorer.exe"
        try:
            if place.kind == "file":
                return files.opener_of(Path(place.target))
            target = place.target if place.kind == "app" else _leads_to(place).target
        except OSError:
            return ""
        name = PureWindowsPath(target).name.casefold()
        return name if name.endswith(".exe") else ""

    def _do_open_url(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        url = call.args["url"].strip()
        if "://" not in url and not re.match(r"^[a-z][a-z0-9+.-]*:(?!\d)", url, re.IGNORECASE):
            url = f"https://{url}"
        if stop := self._approve(self._policy.open_url(url)):
            return stop
        if self._background:
            self._ensure_foreground()
        else:
            self._wait_for_user()
        return self._start(lambda: apps.open_url(url), "the browser")

    def _start(self, launch: Callable[[], None], name: str) -> Outcome:
        """Launch something and wait for its window, new or brought to the front."""
        before = {w.hwnd: w.title for w in windows.list_windows(self._own_pids)}
        front = windows.foreground(self._own_pids)
        try:
            launch()
        except (OSError, ValueError) as exc:
            log.info("launch failed: %s", type(exc).__name__)
            return no_effect(f"Windows could not start {clean(name)}")
        wait_start = time.perf_counter()
        deadline = wait_start + APP_START_S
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
            if hit is None and time.perf_counter() - wait_start > ALREADY_OPEN_S:
                hit = next((w for w in listed if _is_window_of(name, w)), None)
            if hit:
                self.last_react_ms += (time.perf_counter() - wait_start) * 1000
                self._target = hit.hwnd
                if self._background:
                    self._bg_target = hit.hwnd
                self._opened.add(hit.hwnd)
                windows.focus(hit.hwnd)
                layout = screens.read_layout()
                self._into_scope(hit.hwnd, layout)
                monitor = layout.monitor_of(windows.rect_of(hit.hwnd))
                where = f" on {layout.name_of(monitor)}" if monitor else ""
                verb = "opened" if new else "is now active"
                label = self._label_window(windows.describe(hit.hwnd))
                # _HIDDEN_WINDOW already starts with "a window", so omit the leading "window " prefix.
                subject = label if label == _HIDDEN_WINDOW else f"window {label}"
                return verified(f"{subject} {verb}{where}")
        self.last_react_ms += (time.perf_counter() - wait_start) * 1000
        return Outcome(
            "unverified",
            f"asked Windows to start {clean(name)}, but no window appeared yet",
            effect=EffectStatus.OBSERVED,
        )

    def _into_scope(self, hwnd: int, layout: Layout) -> None:
        """Move a window that this task just opened onto the screen of a screen scope, where Windows may not put it."""
        scope = self._scope
        if scope is None or scope.kind != "screen":
            return
        monitor = next((m for m in layout.monitors if m.device == scope.key), None)
        now = layout.monitor_of(windows.rect_of(hwnd))
        if monitor is not None and now != monitor and not windows.move_to(hwnd, monitor, layout):
            log.info("the new window could not be moved onto %s", scope.name)

    def _opening_refused(self, program: str = "") -> Outcome | None:
        """Refuse opening a page or a program window under a program scope for another program (CR12).

        ``program`` is the file of what opens, such as ``notepad.exe``; empty for the default browser, which may be any.
        """
        scope = self._scope
        if scope is None or scope.kind == "screen" or (program and program == scope.key):
            return None
        return _limited(scope)

    def pointer_line(self, seen: Snapshot) -> str:
        """Return what the real mouse pointer rests on, for the planner's "this" and "here" (R14)."""
        return deixis.pointer_line(seen, cursor())

    def _do_look(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        if self._grounder is None:
            return failed("the vision model is off because GPU memory is short")
        if seen.active is not None and win32.capture_blocked(seen.active.hwnd):
            return failed("this window is hidden from screen capture, so I cannot see what is on it")
        region = self._visible_region(seen)
        mask = self._picture_mask(seen)
        # The picture paints a blocked window over, so its text must not reach the vision model either; the answer
        # could quote it, and for another agent (CR11) it leaves the computer.
        hidden = seen.active is not None and self._policy.is_sensitive(seen.active)
        text = "" if hidden else readable_text(seen)
        if call.args.get("at") == "pointer":
            # Point-and-speak "what is this?": only the area around the real pointer is sent (R14).
            point = cursor()
            crop = Rect(
                point.x - POINTER_LOOK_W // 2,
                point.y - POINTER_LOOK_H // 2,
                point.x + POINTER_LOOK_W // 2,
                point.y + POINTER_LOOK_H // 2,
            )
            inside = region.intersect(crop)
            if not inside.area:
                return failed("the mouse pointer is not on the window in front")
            region = inside
            text = "" if hidden else _text_in(seen, region)
        masked_image: Any = None
        use_single_capture = hasattr(self._grounder, "describe_image")
        if use_single_capture:
            try:
                masked_image = screens.mask_rects(screens.capture(region), region, mask)
            except ScreenShotError as exc:
                return failed(str(exc))
        if (
            self._ocr is not None
            and seen.active is not None
            and not seen.active.elevated
            and not self._policy.is_sensitive(seen.active)
        ):
            try:
                if masked_image is not None:
                    ocr_result = self._ocr.read_image(masked_image, region)
                else:
                    ocr_result = self._ocr.read_region(region, mask=mask, hwnd=seen.active.hwnd)
                if ocr_result.text.strip():
                    text = f"{text}\n{ocr_result.text}".strip()[:4000] if text else ocr_result.text[:4000]
            except (OcrError, ScreenShotError, OSError) as exc:
                log.info("look OCR failed: %s", exc)
        try:
            answer = (
                self._grounder.describe_image(masked_image, region, call.args["question"], text)
                if masked_image is not None
                else self._grounder.describe(region, call.args["question"], text, mask)
            )
            return Outcome(
                "ok",
                f'"{clean(answer, 500)}"',
                effect=EffectStatus.VERIFIED,
            )
        except GrounderError as exc:
            return failed(str(exc))

    def _occluding_rects(self, seen: Snapshot) -> list[Rect]:
        """Return rectangles of non-minimized windows ordered in front of ``seen.active`` (CR17)."""
        if seen.active is None:
            return []
        active_hwnd = seen.active.hwnd
        before_active: list[Window] = []
        found_active = False
        for win in seen.windows:
            if win.hwnd == active_hwnd:
                found_active = True
                break
            if not win.minimized:
                before_active.append(win)
        if not found_active or not before_active:
            return []
        popups = set(windows.popups_of(seen.active, self._own_pids))
        return [w.rect for w in before_active if w.hwnd not in popups]

    def _sensitive_rects(self, seen: Snapshot) -> list[Rect]:
        """Return what every picture masks: blocked windows, and windows outside the scope lying in front (CR12)."""
        return [w.rect for w in seen.windows if not w.minimized and self._policy.is_sensitive(w)] + list(seen.covered)

    def _picture_mask(self, seen: Snapshot, *, include_occluding: bool = True) -> list[Rect]:
        """Return all rectangles painted over in pictures: blocked windows, occluding windows, secrets and bar."""
        rects = list(self._sensitive_rects(seen))
        if include_occluding and hasattr(self, "_own_pids"):
            rects.extend(self._occluding_rects(seen))
        rects.extend(seen.password_rects)
        rects.extend(e.rect for e in seen.elements if is_secret_field(e))
        if seen.focused is not None and is_secret_field(seen.focused):
            rects.append(seen.focused.rect)
        bar_fn = getattr(self, "_bar_rect", None)
        if callable(bar_fn) and (bar := bar_fn()) is not None:
            rects.append(bar)
        return list(dict.fromkeys(rects))

    def capture_step_picture(self, seen: Snapshot) -> Any:
        """Capture and mask a 480 px picture of the active window after a step when ``history_pictures`` is on."""
        if not self.history_pictures_on or seen.active is None:
            return None
        try:
            region = self._visible_region(seen)
        except NeedsFreshLookError:
            return None
        try:
            image = screens.capture(region)
        except ScreenShotError as exc:
            log.info("no history picture captured: %s", exc)
            return None
        masked = screens.mask_rects(image, region, self._picture_mask(seen))
        if max(masked.size) > 480:
            from PIL import Image

            masked.thumbnail((480, 480), Image.Resampling.LANCZOS)
        return masked

    def agent_picture(self, seen: Snapshot, longest: int = 1280) -> Any:
        """Return a picture of ``seen.active`` only, for another agent (CR11), or ``None`` when there is none to take.

        The window's part of its screen is taken, with everything painted over that pictures always hide: blocked
        windows, windows lying in front of it, password fields and the bar. A blocked window gives no picture at all.
        """
        if seen.active is None or self._policy.is_sensitive(seen.active):
            return None
        try:
            region = self._visible_region(seen)
            image = screens.capture(region)
        except (NeedsFreshLookError, ScreenShotError) as exc:
            log.info("no picture for an agent: %s", exc)
            return None
        masked = screens.mask_rects(image, region, self._picture_mask(seen))
        if max(masked.size) > longest:
            from PIL import Image

            masked.thumbnail((longest, longest), Image.Resampling.LANCZOS)
        return masked

    def read_window(self, window: Window) -> str:
        """Return everything ``window`` says, for another agent (CR11): its page if it shows one, else its controls.

        Password fields are never read. A window that the rules refuse is not read either.

        Raises:
            UiaError: if the window cannot be read in time.
        """
        verdict = self._policy.read(window)
        if verdict.tier is Tier.REFUSE:
            raise UiaError(f"not allowed: {verdict.why}")
        page = self._uia.page(window.hwnd)
        if page is not None and page.raw.strip():
            return f"{window.title}\n{page.raw}"
        return str(self._uia.text(window.hwnd))

    def _visible_region(self, seen: Snapshot) -> Rect:
        """Return the active window's part of its monitor, or the main monitor when no window is active.

        With a scope (CR12) the picture stays inside it: without an active window, a screen scope gives its screen and
        a program scope gives nothing to look at.

        Raises:
            NeedsFreshLookError: if a program scope is set and none of its windows is active.
        """
        scope = self._scope
        if seen.active is None:
            if scope is None:
                return seen.layout.main.rect
            if (area := scope.area(seen.layout)) is None:
                raise NeedsFreshLookError(f"no window of {scope.name} is in front; switch to one first")
            return area
        rect = windows.rect_of(seen.active.hwnd)
        monitor = seen.layout.monitor_of(rect)
        region = monitor.rect.intersect(rect) if monitor else seen.layout.main.rect
        if scope is None or (area := scope.area(seen.layout)) is None:
            return region
        if not (inside := region.intersect(area)).area:
            raise NeedsFreshLookError(f"that window is not on {scope.name}")
        return inside

    def _search_regions(self, seen: Snapshot) -> list[Rect]:
        """Return where a read-only sight check looks: the active window's region first, then the other screens.

        A check that saw only one screen went on repeating a step that had happened on another (live report). With a
        scope (CR12) the look stays inside it, as :meth:`_visible_region` promises.
        """
        if self._scope is not None:
            return [self._visible_region(seen)]
        first = self._visible_region(seen)
        return [first, *[monitor.rect for monitor in seen.layout.monitors if monitor.rect != first]]

    def _canvas_rect(self, seen: Snapshot, window: Window) -> Rect:
        region = self._visible_region(seen)
        img = screens.mask_rects(screens.capture(region), region, self._sensitive_rects(seen))
        return screens.find_canvas(img, region, self._ribbon_bottom(seen, region))

    def _sheet_rect(self, seen: Snapshot, window: Window) -> Rect:
        """Return the sheet up to its edges, also when it is coloured already; else the safe part of it."""
        region = self._visible_region(seen)
        img = screens.mask_rects(screens.capture(region), region, self._sensitive_rects(seen))
        return screens.find_sheet(img, region, self._ribbon_bottom(seen, region)) or self._canvas_rect(seen, window)

    def _ribbon_bottom(self, seen: Snapshot, region: Rect) -> int | None:
        """Return where the toolbar of the active window ends, or ``None`` if none is listed."""
        top_limit = region.top + int(region.height * 0.42)
        ribbon = [
            e.rect.bottom
            for e in seen.elements
            if not e.offscreen
            and e.type in {"Button", "TabItem", "MenuItem", "ComboBox", "SplitButton", "RadioButton"}
            and region.top <= e.rect.bottom <= top_limit
        ]
        return max(ribbon) + 8 if ribbon else None

    def _resolve_spot(self, spec: str, seen: Snapshot, region: Rect, mask: list[Rect]) -> Point:
        if coords := re.fullmatch(r"\s*(\d{1,4})\s*,\s*(\d{1,4})\s*", spec):
            nx = min(max(int(coords[1]), 0), 1000)
            ny = min(max(int(coords[2]), 0), 1000)
            return Point(
                min(region.left + round((nx / 1000.0) * max(1, region.width - 1)), region.right - 1),
                min(region.top + round((ny / 1000.0) * max(1, region.height - 1)), region.bottom - 1),
            )
        for element in _matching_elements(spec, seen):
            if self._scope is None or self._scope.holds_point(element.rect.center, seen.layout):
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
                self._guard.wait_idle(PAUSE_QUIET_S, on_wait=self._tell_waiting)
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

    def _do_fill(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Colour one drawn thing with Paint's bucket: find it, look a second time, click inside it, check the result.

        The steps belong together. Left to a planner, the colour and the tool were chosen again and again while the
        click on the drawing never came (live report). Like a person would, it first closes gaps in the outline with
        short lines, and then also colours what is attached, such as the fin of a fish.
        """
        if self._grounder is None:
            return failed("the vision model is off because GPU memory is short")
        window = self._active(seen)
        if window.exe.casefold() != "mspaint.exe":
            return failed("fill works only in Paint; choose the app's own fill tool and use click_by_sight")
        self._require_fresh(seen)
        if stop := self._approve(self._policy.draw(window)):
            return stop
        if win32.capture_blocked(window.hwnd):
            return failed("this window is hidden from screen capture, so I cannot see what is on it")
        what, colour = call.args["what"], call.args["colour"]
        since = self._ready(window)
        region, mask = self._visible_region(seen), self._picture_mask(seen)
        sheet = self._sheet_rect(seen, window)
        try:
            first = self._grounder.find(region, what, mask)
            second = self._grounder.find(region, what, mask)
        except GrounderError as exc:
            return failed(str(exc))
        if max(abs(first.x - second.x), abs(first.y - second.y)) > AIM_AGREE_PX:
            return failed(f'I am not sure where "{clean(what)}" is: two looks disagreed; look again')
        spot = Point((first.x + second.x) // 2, (first.y + second.y) // 2)
        named = words(what)
        side: Side = "below" if named & _BELOW_ITS_LINE else "above" if named & _ABOVE_ITS_LINE else ""
        picture = screens.capture(sheet)
        area = area_at(picture, sheet, spot, side)
        if area is None:
            return failed(f'I could not find "{clean(what)}" on the sheet')
        lines: list[Line] = []
        if _runs_out(area, sheet, side) and (side or not named & _OPEN_THINGS):
            lines = [
                (_within(start, region), _within(end, region))
                for start, end in lines_to_close(picture, sheet, area, side)
            ]
            # Any other colour than the paper will do here: this copy only shows what the lines would close.
            planned = with_lines(picture, sheet, lines, _RIM)
            shut = area_at(planned, sheet, area.inside)
            if lines and shut is not None:
                picture, area = planned, shut
            elif not side:
                return failed(f"the outline of {clean(what, 40)} is open, and I found no short line that closes it")
        if self._scope is not None and not all(
            self._scope.holds_point(point, seen.layout) for point in (area.inside, *(p for line in lines for p in line))
        ):
            return _limited(self._scope)
        parts: list[Area] = []
        if self._decider is not None:
            try:
                view = screens.marked_view(area.inside, area.box, region, mask)
                if self._decider.matches(what, screens.to_jpeg(view)) < MATCH_MIN:
                    return failed(f'I could not find "{clean(what)}" on the sheet')
                if not side and not area.open:
                    parts = self._attached(what, picture, sheet, area, seen, mask)
            except DeciderError as exc:
                log.info("no second opinion: %s", exc)
        self._ui.highlight(area.box, *(part.box for part in parts))
        # Before any line is drawn: without the tool or the colour there must not be one either.
        if (trouble := self._take_bucket(colour, window, since)) is not None:
            return failed(trouble)
        if lines:
            if (trouble := self._draw_closing(lines, area, sheet, side, window, seen.layout, since)) is not None:
                return failed(trouble)
            if (trouble := self._take_bucket(colour, window, since)) is not None:
                return failed(trouble)
        result = self._pour(area, sheet, window, seen.layout, since, redrawn=bool(lines))
        if result == "spilled":
            return failed(f"the colour ran out of {clean(what, 40)} through a gap, so I took it back")
        if result == "unchanged":
            return no_effect(f'"{clean(what)}" did not change; it may already be {colour}')
        done = sum(self._pour(part, sheet, window, seen.layout, since, redrawn=bool(lines)) == "" for part in parts)
        notes = []
        if lines:
            notes.append(f"I drew {len(lines)} line{'s' if len(lines) > 1 else ''} first to close it off.")
        elif _runs_out(area, sheet, side) and not named & _OPEN_THINGS:
            notes.append(f"Nothing closes off {clean(what, 40)}, so the colour spread around it. Say undo to go back.")
        if done:
            notes.append(f"I coloured {done} attached part{'s' if done > 1 else ''} as well.")
        if done < len(parts):
            notes.append("One attached part did not take the colour.")
        return verified(f"{clean(what)} is {colour} now", " ".join(notes))

    def _attached(
        self, what: str, picture: Image.Image, sheet: Rect, area: Area, seen: Snapshot, mask: list[Rect]
    ) -> list[Area]:
        """Return the closed areas next to ``area`` that the second look clearly takes for ``what`` as well."""
        if self._decider is None:
            return []
        found = []
        for part in parts_beside(picture, sheet, area):
            if self._scope is not None and not self._scope.holds_point(part.inside, seen.layout):
                continue
            view = screens.marked_view(part.inside, area.box.union(part.box), self._visible_region(seen), mask)
            if self._decider.matches(what, screens.to_jpeg(view)) >= PART_MIN:
                found.append(part)
        return found

    def _draw_closing(
        self, lines: list[Line], area: Area, sheet: Rect, side: Side, window: Window, layout: Layout, since: float
    ) -> str | None:
        """Draw ``lines`` in the colour of the fill and check that they close ``area``; return what went wrong.

        In that colour they become the rim of the coloured area. Lines that do not help are taken back.
        """
        self._take_brush(window, since)
        elements, _ = self._uia.snapshot(window.hwnd, [], "fill brushes pencil")
        bucket = next((e for e in elements if e.type != "MenuItem" and _BUCKET.fullmatch(e.name.strip())), None)
        if not any(e.name in _PENS for e in elements) or (bucket is not None and (bucket.on or bucket.selected)):
            # Dragging with the bucket still in hand would colour whatever is under it.
            return "I could not find a pen of Paint to close the outline with"
        for line in lines:
            self._require_free_path(list(line), window)
        for line in lines:
            self._require_free_path(list(line), window)
            self._inputs.draw_path(line, layout, since)
        deadline = time.monotonic() + FILL_WAIT_S
        while True:
            self._guard.check_running()
            now = area_at(screens.capture(sheet), sheet, area.inside)
            if now is not None and not _runs_out(now, sheet, side):
                return None
            if time.monotonic() >= deadline:
                break
            time.sleep(0.1)
        for _line in lines:
            self._take_back(window, since)
        return "the lines I drew did not close the outline, so I took them back"

    def _take_back(self, window: Window, since: float) -> None:
        """Undo the last thing drawn in Paint."""
        self._inputs.press(parse("ctrl+z"), window.hwnd, since)

    def _pour(
        self, area: Area, sheet: Rect, window: Window, layout: Layout, since: float, *, redrawn: bool
    ) -> Literal["", "unchanged", "spilled"]:
        """Click into ``area`` with the bucket and check what it did; colour that ran out is taken back.

        Args:
            area: The area as it was planned.
            sheet: The whole sheet.
            window: Paint.
            layout: The monitors.
            since: When the user last had the mouse.
            redrawn: Lines were added, so the area may differ from the plan by the width of a pen.
        """
        self._point_at(area.inside)
        self._require_same_window(window)
        self._require_hit(area.inside, window)
        before = screens.capture(sheet)
        still = area_at(before, sheet, area.inside)
        slack = PEN_SLACK if redrawn else 0
        if still is None or any(abs(new - old) > slack for new, old in zip(still.box, area.box, strict=True)):
            raise NeedsFreshLookError("the drawing changed before I could colour it; look again")
        self._inputs.click(area.inside, "left", layout, since)
        after, deadline = before, time.monotonic() + FILL_WAIT_S
        while (share := filled_share(before, after, still)) < FILLED_MIN and time.monotonic() < deadline:
            self._guard.check_running()
            time.sleep(0.1)
            after = screens.capture(sheet)
        if spilled_share(before, after, still) > SPILLED:
            self._take_back(window, since)
            return "spilled"
        return "" if share >= FILLED_MIN else "unchanged"

    def _take_bucket(self, colour: str, window: Window, since: float) -> str | None:
        """Choose Paint's Fill tool and ``colour``, and make sure that both are chosen; return what went wrong.

        A wrong colour on the drawing is worse than none, so unlike for a pen nothing is filled then.
        """
        name = _FILL_SWATCHES[colour]

        def read() -> tuple[Element | None, Element | None, bool]:
            elements, _ = self._uia.snapshot(window.hwnd, [], f"fill color {name}")
            bucket = next((e for e in elements if e.type != "MenuItem" and _BUCKET.fullmatch(e.name.strip())), None)
            swatch = next((e for e in elements if e.type == "ListItem" and e.name == name), None)
            return bucket, swatch, any(e.name == f"Color 1: {name}" for e in elements)

        bucket, swatch, coloured = read()
        if bucket is None:
            return "I could not find the Fill tool of Paint"
        if swatch is None and not coloured:
            return f"I could not find the colour {colour} in Paint"
        if swatch is not None and not coloured:
            self._click_at(swatch, window, "left", since)
        if not (bucket.on or bucket.selected):
            self._click_at(bucket, window, "left", since)
        time.sleep(BRUSH_READY_S)
        bucket, _swatch, coloured = read()
        if not coloured:
            return f"Paint did not take the colour {colour}"
        # Not every version reports which tool is chosen; one that says "off" is believed.
        if bucket is None or (bucket.on is False and not bucket.selected):
            return "Paint did not take the Fill tool"
        return None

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

    def _require_fresh(self, seen: Snapshot, max_age_s: float = 15.0) -> None:
        """Refuse coordinate-based actions on snapshots older than ``max_age_s`` seconds (CR52)."""
        taken = getattr(seen, "taken_at", 0.0)
        if taken and time.monotonic() - taken > max_age_s:
            raise NeedsFreshLookError("the screen snapshot is too old; look again before acting")

    def _do_drag(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        window = self._active(seen)
        self._require_fresh(seen)
        start_spec, end_spec = call.args["start"], call.args["end"]
        verdict = self._policy.drag(start_spec, end_spec, window)
        if stop := self._approve(verdict):
            return stop
        if verdict is not RUN:
            self._require_same_window(window)
        since = self._ready(window)
        region = self._visible_region(seen)
        mask = self._picture_mask(seen)
        start_pt = self._resolve_spot(start_spec, seen, region, mask)
        end_pt = self._resolve_spot(end_spec, seen, region, mask)
        if self._scope is not None and not (
            self._scope.holds_point(start_pt, seen.layout) and self._scope.holds_point(end_pt, seen.layout)
        ):
            return _limited(self._scope)
        self._ui.highlight(
            Rect(
                min(start_pt.x, end_pt.x),
                min(start_pt.y, end_pt.y),
                max(start_pt.x, end_pt.x) + 1,
                max(start_pt.y, end_pt.y) + 1,
            )
        )
        # The ring is left out of captures, so the pictures below do not see it (CR12).
        self._point_at(start_pt)
        self._require_hit(start_pt, window)
        self._active_layout = seen.layout
        before = self._pixels(window)
        end_around = region.around(end_pt, SPOT_PX, SPOT_PX)
        end_before = _crop_or_capture(before, end_around)
        try:
            self._inputs.drag(start_pt, end_pt, seen.layout, since)
        except Interrupted:
            # "Partial movement or uncertain drop" (round 3, R09): the drag was cut short.
            return uncertain("the drag was cut short; the drop may not have landed")
        outcome = self._verify(seen, goal, before, None)
        if "nothing changed" in outcome.text and (
            screens.changed_fraction(screens.to_image(end_before), screens.capture(end_around)) > SPOT_CHANGED
        ):
            # A pixel change at the drop spot alone does not prove the intended effect of the drag.
            return observed("dragged and the screen changed")
        return outcome

    def _do_annotate(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        if stop := self._approve(self._policy.annotate(seen.active)):
            return stop
        target, style, label = call.args["target"], call.args["style"], call.args["label"]
        rect: Rect | None = None
        for element in _matching_elements(target, seen, substring=True):
            if self._scope is None or self._scope.holds_point(element.rect.center, seen.layout):
                rect = element.rect
                break
        if rect is None:
            if self._grounder is None:
                return failed("the vision model is off because GPU memory is short")
            region = self._visible_region(seen)
            try:
                mask = self._picture_mask(seen)
                point = self._grounder.find(region, target, mask)
            except GrounderError as exc:
                return failed(str(exc))
            rect = region.around(point, 72, 72)
        if self._scope is not None and not self._scope.holds_point(rect.center, seen.layout):
            return _limited(self._scope)
        self._ui.annotate(rect, style, label)
        # The overlay of the app itself applies this draw: returning from the call is its acknowledgement (R09).
        return verified(f'highlighted "{clean(label, 60)}" on screen')

    def _do_clear_annotations(self, _call: Call, _seen: Snapshot, _goal: str) -> Outcome:
        self._ui.clear_annotations()
        return verified("cleared screen annotations")

    def _do_show_numbers(self, _call: Call, seen: Snapshot, _goal: str) -> Outcome:
        """Number what can be clicked. Only a spoken command leads here; the planner does not know this action."""
        if stop := self._approve(self._policy.annotate(seen.active)):
            return stop
        chosen = worth_a_number(seen)
        if not chosen:
            return failed("there is nothing here that I could number")
        self._recent.show(chosen)
        self._ui.show_numbers([e.rect for e in chosen])
        return verified(f"numbered {len(chosen)} controls")

    def _do_wait(self, call: Call, seen: Snapshot, _goal: str) -> Outcome:
        seconds = int(call.args["seconds"])
        # Wait until the screen settles instead of sleeping the whole time: once activity settles for WAIT_STABLE_S
        # (or stays still for 2 * WAIT_STABLE_S when no change began yet), end early (R2, CR52).
        region = self._visible_region(seen)
        started = time.perf_counter()
        deadline = started + seconds
        previous = screens.capture(region)
        still_since = started
        saw_change = False
        while True:
            if time.perf_counter() >= deadline:
                return verified(f"waited {seconds} s")
            self._guard.check_running()
            time.sleep(min(WAIT_POLL_S, max(0.0, deadline - time.perf_counter())))
            current = screens.capture(region)
            now = time.perf_counter()
            if screens.changed_fraction(previous, current) <= WAIT_STILL:
                needed = WAIT_STABLE_S if saw_change else min(float(seconds), WAIT_STABLE_S * 2)
                if now - still_since >= needed:
                    return verified(f"the screen settled after {now - started:.1f} s")
            else:
                saw_change = True
                still_since = now
            previous = current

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
        return verified(f'remembered "{saved}"')

    def _stored_offset(self, device: str) -> tuple[int, int] | None:
        """Return the sight-click correction stored for one screen, or the default screen's (R10)."""
        offsets: dict[str, Any] = getattr(self, "_aim_offsets", None) or {}
        offset = offsets.get(device)
        if offset is None:
            offset = offsets.get("")
        return (int(offset[0]), int(offset[1])) if offset is not None else None

    def calibrate_sight(self, seen: Snapshot, *, device: str) -> tuple[int, int] | None:
        """Measure the sight-click offset of one screen with two known named controls (R10).

        The vision model is asked to find two controls UI Automation has already placed; the mean difference between
        where they really are and where the model looked for them is that screen's correction.
        """
        if self._grounder is None:
            return None
        window = self._active(seen)
        region = self._visible_region(seen)
        mask = self._picture_mask(seen)
        probes = [
            e
            for e in seen.elements
            if not e.offscreen and e.hwnd == window.hwnd and not is_secret_field(e) and len(e.name.strip()) >= 3
        ]
        if len(probes) < 2:
            return None
        if not hasattr(self, "_calibrated"):
            self._calibrated = set()
        self._calibrated.add(device)
        first = probes[0]
        second = max(
            probes[1:],
            key=lambda e: abs(e.rect.center.x - first.rect.center.x) + abs(e.rect.center.y - first.rect.center.y),
        )
        find_in_image: Callable[..., Point] | None = getattr(self._grounder, "find_in_image", None)
        find_once: Callable[..., Point] | None = getattr(self._grounder, "find_once", None)
        if find_in_image is None and find_once is None:
            return None
        expected: list[Point] = []
        found: list[Point] = []
        if find_in_image is not None:
            try:
                image, view = screens.fit(screens.mask_rects(screens.capture(region), region, mask), region)
                jpeg = screens.to_jpeg(image)
            except (ScreenShotError, OSError) as exc:
                log.info("sight calibration capture failed: %s", exc)
                return None
            for element in (first, second):
                try:
                    found.append(find_in_image(jpeg, view, element.name.strip()))
                except GrounderError as exc:
                    log.info("sight calibration failed: %s", exc)
                    return None
                expected.append(element.rect.center)
        else:
            assert find_once is not None  # noqa: S101 - checked above
            for element in (first, second):
                try:
                    found.append(find_once(region, element.name.strip(), mask))
                except GrounderError as exc:
                    log.info("sight calibration failed: %s", exc)
                    return None
                expected.append(element.rect.center)
        dx, dy = offset_from_probes(expected, found)
        if max(abs(dx), abs(dy)) > AIM_MAX_OFFSET_PX:
            return None
        self._aim_offsets[device] = (dx, dy)
        return (dx, dy)

    def _do_click_by_sight(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        if self._grounder is None:
            return failed("the vision model is off because GPU memory is short")
        window = self._active(seen)
        self._require_fresh(seen)
        if (refusal := self._policy.read(window)).tier is Tier.REFUSE:
            return _refused(refusal.why)
        if win32.capture_blocked(window.hwnd):
            return failed("this window is hidden from screen capture, so I cannot see what is on it")
        what = call.args["what"]
        since = self._ready(window)
        region = self._visible_region(seen)
        mask = self._picture_mask(seen)
        monitor = seen.layout.monitor_of(window.rect)
        device = monitor.device if monitor else ""
        offset = self._stored_offset(device)
        if not hasattr(self, "_calibrated"):
            self._calibrated = set()
        if offset is None and device not in self._calibrated:
            # The first sight click on a screen with >=2 known controls calibrates its model offset once (R10).
            offset = self.calibrate_sight(seen, device=device)
        dx, dy = offset or (0, 0)
        try:
            first = self._grounder.find(region, what, mask)
            second = self._grounder.find(region, what, mask)
        except GrounderError as exc:
            return failed(str(exc))
        # Two looks must agree on the spot before anything is clicked, and their mean is steadier than either (R10).
        if max(abs(first.x - second.x), abs(first.y - second.y)) > AIM_AGREE_PX:
            return failed(f'I am not sure where "{clean(what)}" is: two looks disagreed; look again')
        point = Point((first.x + second.x) // 2 + dx, (first.y + second.y) // 2 + dy)
        # A named control covering or next to the point is more exact than any model; snap to its centre (R10).
        snapped = _snap_to_named(seen, what, point, window.hwnd)
        if snapped is not None:
            point = snapped
        if self._scope is not None and not self._scope.holds_point(point, seen.layout):
            return _limited(self._scope)
        crop = screens.marked_crop(point, region, mask=mask)
        element: Element | None = None
        if self._decider is not None:
            # Overlap CPU UIA at_point lookup with GPU decider verification; R10 two-look above stays intact (CR54).
            with ThreadPoolExecutor(max_workers=1, thread_name_prefix="sight-uia") as pool:
                uia_future = pool.submit(self._uia.at_point, point, window.hwnd)
                try:
                    score = self._decider.matches(what, screens.to_jpeg(screens.enlarged(crop)))
                except DeciderError as exc:
                    log.info("no second opinion: %s", exc)
                    score = MATCH_MIN
                if score < MATCH_MIN:
                    score = self._wide_opinion(what, point, region, mask)
                if score < MATCH_MIN:
                    return failed(f'I could not find "{clean(what)}" on the screen')
                element = uia_future.result()
        else:
            element = self._uia.at_point(point, window.hwnd)
        spot = Rect(point.x - 20, point.y - 20, point.x + 20, point.y + 20)
        self._ui.highlight(spot)
        verdict = self._policy.click_by_sight(what, element, window, at=point, scale=monitor.scale if monitor else 1.0)
        if stop := self._approve(verdict, spot, crop):
            return stop
        if verdict is not RUN:
            self._require_same_window(window)
            since = self._ready(window)
        # The ring is left out of captures, so showing it first does not change the comparison below (CR12).
        self._point_at(point)
        # The spot was judged on ``crop``. Something may have moved in since, also without a question (CR22), so the
        # surroundings are compared right before the click; if they changed, the next step looks again instead.
        if screens.changed_fraction(crop, screens.marked_crop(point, region, mask=mask)) > STALE_SPOT:
            raise NeedsFreshLookError("the screen changed around that spot before I could click; look again")
        self._active_layout = seen.layout
        before = self._pixels(window)
        around = region.around(point, SPOT_PX, SPOT_PX)
        spot_before = _crop_or_capture(before, around)
        self._require_hit(point, window)
        self._inputs.click(point, "left", seen.layout, since)
        outcome = self._verify(seen, goal, before, None)
        # Picking a shape may only draw a thin frame around it, which is nothing compared with the whole window.
        if (
            "nothing changed" in outcome.text
            and screens.changed_fraction(screens.to_image(spot_before), screens.capture(around)) > SPOT_CHANGED
        ):
            outcome = observed("the picture changed at that spot")
        if outcome.status == "ok":
            # Snapping or the screen's correction may move the click; the planner is told where it really landed (R10).
            return Outcome(
                outcome.status,
                f"{outcome.text} (landed at screen {point.x},{point.y})",
                outcome.note,
                outcome.refused,
                outcome.limit,
                outcome.effect,
            )
        return outcome

    def _wide_opinion(self, what: str, point: Point, region: Rect, mask: list[Rect]) -> float:
        """Return the second look's score with all of a large thing in view; 0.0 where the close look was enough.

        The close look stands wherever it shows something. Only in the middle of an even area, where it shows a blank
        square, is the whole area judged instead.
        """
        if self._decider is None or not screens.is_plain(point, region):
            return 0.0
        area = area_at(screens.mask_rects(screens.capture(region), region, mask), region, point)
        if area is None or area.open:
            return 0.0
        try:
            return self._decider.matches(what, screens.to_jpeg(screens.marked_view(point, area.box, region, mask)))
        except DeciderError as exc:
            log.info("no wide opinion: %s", exc)
            return 0.0

    # --- whole pages and mails (used by openskydive.workflow) --------------------------------------------------------

    def read_site(self, site: Site, about: str) -> tuple[Outcome, Page | None]:
        """Open the search page of ``site`` for ``about`` in the browser and read it once it has finished loading."""
        if stop := self._opening_refused() or self._approve(self._policy.search(site.name, about)):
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

        try:
            with self._foreground_handoff():
                if self._background:
                    self._ensure_foreground()
                page, window = self._open_page(site.url(about), complete)
                if page is None:
                    # Waited, saw neither the page nor proof it cannot come; a repeat of an open is harmless (R09).
                    return Outcome("failed", why_not_open(site.name, window), effect=EffectStatus.OBSERVED), None
                return verified(f"read {site.name}"), page
        except _ForegroundDeclined:
            return declined("the user did not give the screen; use a background-capable action or finish"), None

    def front_identity(self) -> tuple[str, str]:
        """Return the title and, for a browser, the address of the window in front; empty if it may not be read."""
        seen = self.observe("", beyond=False)
        if seen.active is None:
            return "", ""
        window = seen.active
        if self._approve(self._policy.read(window)):
            return "", ""
        try:
            return window.title, self._uia.address(window.hwnd)
        except UiaError:
            return window.title, ""

    def read_front(self) -> tuple[Outcome, Page | None]:
        """Read the page or document in front."""
        seen = self.observe("", beyond=False)
        if seen.active is None:
            if self._scope is not None:
                return _limited(self._scope), None
            return failed("no window is active; switch to one first"), None
        window = seen.active
        if stop := self._approve(self._policy.read(window)):
            return stop, None
        try:
            page = self._uia.page(window.hwnd)
        except UiaError as exc:
            return failed(str(exc)), None
        if page is None or not page.gist():
            return failed(f'I cannot read the text in "{clean(window.title)}"'), None
        return verified("read the page"), page

    def draft_mail(self, mail: Mail, to: str, address: str) -> Outcome:
        """Open Gmail with ``mail`` filled in. It is never sent, whatever the user asked for.

        Args:
            mail: Subject and text.
            to: The person as the user named them; may be empty.
            address: Their mail address, if it is known.
        """
        if stop := self._opening_refused() or self._approve(self._policy.draft(mail.subject, recipient=to or address)):
            return stop
        try:
            url = compose_url(mail.subject, mail.body, address)
        except ValueError:
            return failed("the mail is too long to open it in Gmail")

        def filled(window: Window) -> ComposeForm | None:
            elements, _ = self._uia.snapshot(window.hwnd, [], mail.subject)
            return compose_form(elements, mail.subject, mail.body)

        try:
            with self._foreground_handoff():
                if self._background:
                    self._ensure_foreground()
                form, window = self._open_page(url, filled)
                if form is None or window is None:
                    return Outcome("failed", why_not_open("Gmail", window), effect=EffectStatus.OBSERVED)
                ready = "The draft is open in Gmail. I have not sent it."
                if address:
                    return verified("the draft is open in Gmail", ready)
                if not to:
                    return verified("the draft is open in Gmail", f"{ready} Please add who it goes to.")
                try:
                    return self._choose_recipient(to, form, window, ready)
                except Interrupted:
                    return uncertain("typing the recipient was cut short; the draft may hold part of a name")
                except (InputError, UiaError) as exc:
                    log.info("recipient not chosen: %s", exc)
                    return verified("the draft is open in Gmail", f"{ready} Please add {clean(to, 40)} yourself.")
        except _ForegroundDeclined:
            return declined("the user did not give the screen; use a background-capable action or finish")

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
            return verified("the draft is open in Gmail", f"{ready} {many if people else none}")
        person = people[0]
        self._click_at(person, window, "left", since)
        left = self._soon(lambda: not suggestions(self._uia.snapshot(window.hwnd, [], to)[0], to) or None)
        if not left:
            raise InputError("the suggestion was not taken")
        return verified("the draft is open in Gmail", f"The draft to {name} is open in Gmail. I have not sent it.")

    def _soon(self, look: Callable[[], T | None]) -> T | None:
        """Return the first result of ``look`` that is not ``None``, or ``None`` after a few seconds."""
        start = time.perf_counter()
        deadline = start + REACTION_S
        while time.perf_counter() < deadline:
            self._guard.check_running()
            time.sleep(0.25)
            with contextlib.suppress(UiaError):
                if (found := look()) is not None:
                    self.last_react_ms += (time.perf_counter() - start) * 1000
                    return found
        self.last_react_ms += (time.perf_counter() - start) * 1000
        return None

    def _open_page(self, url: str, look: Callable[[Window], T | None]) -> tuple[T | None, Window | None]:
        """Open ``url``, already judged, and wait until ``look`` finds what it needs in the browser in front.

        Returns:
            What ``look`` returned, ``None`` after :data:`PAGE_LOAD_S`, and the browser window if one is in front.
        """
        if self._background:
            self._ensure_foreground()
        else:
            self._wait_for_user()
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
            if window is None:
                # The page is read from this window; under a screen scope it must be on that screen (CR12).
                self._into_scope(described.hwnd, screens.read_layout())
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
        if stop := self._opening_refused("notepad.exe"):
            return stop
        try:
            with self._foreground_handoff():
                if self._background:
                    self._ensure_foreground()
                else:
                    self._wait_for_user()
                opened = self._start(lambda: apps.launch(app), app.name)
                if opened.status != "ok":
                    return opened
                window = self._active(self.observe("", beyond=False))
                if window.exe.casefold() != "notepad.exe":
                    return no_effect("Notepad did not come to the front")

                def empty_page() -> tuple[Snapshot, Element] | None:
                    seen = self.observe("", beyond=False)
                    page = next((e for e in seen.elements if e.type in {"Document", "Edit"} and e.multiline), None)
                    return (seen, page) if page and not page.value.strip() else None

                # Notepad brings back the texts of last time, so a tab of our own is needed.
                self._inputs.press(parse("ctrl+n"), windows.foreground(self._own_pids), self._ready(window))
                found = self._soon(empty_page)
                if found is None:
                    return Outcome(
                        "failed",
                        "Notepad did not open an empty page",
                        effect=EffectStatus.OBSERVED,
                    )
                seen, page = found
                return self.perform(Call("write", {"element": page.id, "text": text, "mode": "add"}), seen, "")
        except _ForegroundDeclined:
            return declined("the user did not give the screen; use a background-capable action or finish")

    def may_send(self, helper: str, place: str, text: str, attached: str) -> Outcome | None:
        """Ask, if needed, whether text may go to another model; ``None`` means that it may."""
        return self._approve(self._policy.send_to_helper(helper, place, text, attached))

    # --- verifying ---------------------------------------------------------------------------------------------------

    def _pixels(self, window: Window, layout: Layout | None = None) -> tuple[Rect, Any]:
        rect = windows.rect_of(window.hwnd)
        active_layout = layout or getattr(self, "_active_layout", None) or screens.read_layout()
        monitor = active_layout.monitor_of(rect)
        region = monitor.rect.intersect(rect) if monitor else Rect(0, 0, 1, 1)
        return region, screens.capture_lazy(region)

    def _verify(
        self,
        seen: Snapshot,
        goal: str,
        pixels: tuple[Rect, Any] | None,
        element: Element | None,
        *,
        postcondition: Callable[[Snapshot], bool] | None = None,
    ) -> Outcome:
        """Compare the desktop with ``seen``, and judge the effect of what was just done (round 3, R09).

        A ``postcondition`` that holds is the only way to call the effect ``VERIFIED``. Otherwise the change itself is
        the evidence: something changed is ``OBSERVED`` (the screen answered, the exact result is unproven), and a
        completed action that changed nothing is ``OBSERVED`` too — nothing here cut the operation short, and repeating
        a click that may have landed is what :attr:`~openskydive.agent.Step` guards against, not this verdict.
        """
        now = self._settled(goal, seen, self._settle_wait)
        self._last_settled = (now, goal)
        hidden = self._policy.is_sensitive if self._policy.origin else None
        difference = describe_change(seen, now, element, hidden=hidden)
        if postcondition is not None and postcondition(now):
            return verified(difference or "the requested change was confirmed")
        if difference:
            return observed(difference)
        if pixels is not None:
            region, before = pixels
            # Canvas-like apps change only their picture. A blinking cursor is far below this threshold.
            if screens.changed_fraction(screens.to_image(before), screens.capture(region)) > PIXELS_CHANGED:
                return observed("the picture in the window changed")
        return Outcome("unverified", "nothing changed", effect=EffectStatus.OBSERVED)


_ORIG_LIST_WINDOWS = windows.list_windows
_ORIG_POPUPS_OF = windows.popups_of


def _crop_or_capture(before: tuple[Rect, Any] | None, sub: Rect) -> Any:
    """Crop ``sub`` from an existing capture when contained, avoiding a redundant full capture (CR54)."""
    if before is None:
        return screens.capture(sub)
    region, shot = before
    if (
        sub.left >= region.left
        and sub.top >= region.top
        and sub.right <= region.right
        and sub.bottom <= region.bottom
        and sub.area > 0
    ):
        img = screens.to_image(shot)
        if img.size == (region.width, region.height):
            return img.crop(
                (sub.left - region.left, sub.top - region.top, sub.right - region.left, sub.bottom - region.top)
            )
    return screens.capture(sub)


@dataclass(frozen=True)
class _Leads:
    """What opening something on the desktop or in a folder does."""

    target: str
    runs: bool
    admin: bool = False
    gone: bool = False
    # Whether what a shortcut leads to was downloaded; the mark is on the program and not on the shortcut.
    from_web: bool = False
    # Whether it only may run something, because nobody here knows this kind of file.
    unknown: bool = False


def _leads_to(place: Place) -> _Leads:
    """Return what opening ``place`` does, without starting anything or looking at another computer.

    Raises:
        OSError: if it is a shortcut that cannot be read.
    """
    path = Path(place.target)
    ending = path.suffix.casefold()
    if place.kind != "shortcut":
        runs = place.kind == "program" or (place.kind == "file" and files.may_run(path))
        admin = runs and _needs_admin(apps.App(place.name, place.target))
        return _Leads(place.target, runs, admin=admin, unknown=runs and not files.is_program(path))
    if ending == ".url":
        address = shell.read_address(path)
        return _Leads(address, not address.casefold().startswith(("https://", "http://")))
    if ending != ".lnk":
        return _Leads(place.target, True)
    link = shell.read_link(path)
    target = PureWindowsPath(link.target)
    local = target.is_absolute() and not shell.is_elsewhere(link.target)
    gone = local and not Path(target).exists()
    # Only what is certainly a folder counts as harmless; a shortcut without a target can lead to a Store app.
    runs = not (local and Path(target).is_dir())
    admin = link.admin or _needs_admin(apps.App(place.name, link.target))
    return _Leads(link.target, runs, admin, gone, from_web=local and shell.is_from_the_web(Path(target)))


def _is_window_of(name: str, window: Window) -> bool:
    """Return whether ``window`` belongs to the program called ``name``, which stands last in most titles.

    File Explorer shows the names of folders, which are often those of programs.
    """
    if window.exe.casefold() == "explorer.exe" and "explorer" not in name.casefold():
        return False
    # Some programs put invisible characters into their titles, and "Microsoft Edge" is one of them.
    last = re.split(r" [-\u2013\u2014|] ", re.sub(r"[\u200b-\u200f\u2060\ufeff]", "", window.title))[-1]
    wanted, shown = words(name), words(last)
    return bool(wanted) and wanted <= shown and len(shown) <= len(wanted) + 2


def _needs_admin(app: apps.App) -> bool:
    """Return whether ``app`` asks Windows for administrator rights; ``False`` when its manifest cannot be read.

    An unreadable manifest is no reason to refuse a start. If the program does ask for rights, Windows shows its prompt
    on the secure desktop, and :meth:`Desktop._wait_for_user` waits for the user to answer it (CR22).
    """
    try:
        return apps.needs_admin(app)
    except OSError as exc:
        log.info("could not read the manifest of %s: %s", clean(app.name), type(exc).__name__)
        return False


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
    """Judge a drawing by how much of its lines really appeared; the share is the check of its result (R09)."""
    if share >= DRAWN_MIN:
        return verified(text, note)
    if share < 0.05:
        return no_effect(
            "nothing changed on the canvas; select a drawing tool such as Brush or Pencil and a colour that shows"
        )
    return no_effect(f"only {share:.0%} of the lines appeared on the sheet")


def bounds_of(strokes: list[list[Point]], canvas: Rect, margin: int = 12) -> Rect:
    """Return the part of ``canvas`` that ``strokes`` run through, with room for the width of the line."""
    xs = [point.x for stroke in strokes for point in stroke]
    ys = [point.y for stroke in strokes for point in stroke]
    return canvas.intersect(Rect(min(xs) - margin, min(ys) - margin, max(xs) + margin, max(ys) + margin))


def with_extension(new: str, old: str) -> str:
    """Keep the file type when the user only said a new name: "bill" for "invoice.txt" becomes "bill.txt"."""
    ending = re.search(r"\.[A-Za-z0-9]{1,5}$", old)
    return new + ending[0] if ending and not re.search(r"\.[A-Za-z0-9]{1,5}$", new) else new


def readable_text(seen: Snapshot, limit: int = 4000) -> str:
    """Collect the text of the visible controls, longest contents cut first, for a question about the window."""
    lines = []
    for element in seen.elements:
        if not element.offscreen and not element.ocr and not is_secret_field(element):
            value = clean(show_breaks(element.value), 1500)
            lines.append(f"{clean(element.name)}: {value}" if value else clean(element.name))
    return "\n".join(line for line in lines if line.strip())[:limit]


def win_title(hwnd: int) -> str:
    """Return a window's current title."""
    return windows.describe(hwnd).title


_HIDDEN_WINDOW = "a window that agents may not see"


def describe_change(
    before: Snapshot,
    after: Snapshot,
    element: Element | None,
    *,
    hidden: Callable[[Window], bool] | None = None,
) -> str:
    """Say in a few words what is different, most telling difference first; empty if nothing is.

    When ``hidden`` is given (an agent drives), titles and controls of windows it matches are replaced with neutral
    wording so they never reach the agent, its step log or the planner history.
    """

    def is_hidden(window: Window) -> bool:
        return hidden is not None and hidden(window)

    old = {w.hwnd: w for w in before.windows}
    new = {w.hwnd: w for w in after.windows}
    if opened := [w for h, w in new.items() if h not in old]:
        return f"{_HIDDEN_WINDOW} opened" if is_hidden(opened[0]) else f'window "{clean(opened[0].title)}" opened'
    active_hidden = after.active is not None and is_hidden(after.active)
    if (
        element is not None
        and not active_hidden
        and after.active
        and before.active
        and after.active.hwnd == before.active.hwnd
    ):
        if element.ocr:
            same = [
                e
                for e in after.elements
                if e.ocr
                and e.type == element.type
                and e.id == element.id
                and abs(e.rect.center.x - element.rect.center.x) <= 20
                and abs(e.rect.center.y - element.rect.center.y) <= 20
            ]
        elif element.runtime_id:
            same = [e for e in after.elements if e.type == element.type and e.runtime_id == element.runtime_id]
        else:
            same = [e for e in after.elements if not e.ocr and e.type == element.type and e.id == element.id]
        if same and (change := _element_change(element, same[0])):
            return change
    if closed := [w for h, w in old.items() if h not in new]:
        return f"{_HIDDEN_WINDOW} closed" if is_hidden(closed[0]) else f'window "{clean(closed[0].title)}" closed'
    if after.active and (before.active is None or after.active.hwnd != before.active.hwnd):
        return f"{_HIDDEN_WINDOW} is now active" if active_hidden else f'"{clean(after.active.title)}" is now active'
    if before.active and after.active and before.active.title != after.active.title:
        return (
            f"the window changed to {_HIDDEN_WINDOW}"
            if active_hidden
            else f'the window title is now "{clean(after.active.title)}"'
        )
    if any(e.in_popup for e in after.elements):
        popup_before = {e.label() for e in before.elements if e.in_popup}
        popup: list[Element] = []
        for e in after.elements:
            if e.in_popup and e.label() not in popup_before:
                popup.append(e)
                if len(popup) == 4:
                    break
        if popup:
            if active_hidden:
                return "a menu or dialog opened"
            return f"a menu or dialog opened with {', '.join(e.label() for e in popup)}"
    # Fast-path unchanged raw (type, name) pairs before paying for clean() on every element (CR53).
    raw_before = {(e.type, e.name) for e in before.elements}
    labels: set[str] | None = None
    added: list[str] = []
    for e in after.elements:
        if e.offscreen or (e.type, e.name) in raw_before:
            continue
        if labels is None:
            labels = {b.label() for b in before.elements}
        lbl = e.label()
        if lbl not in labels:
            added.append(lbl)
            if len(added) == 4:
                break
    if added:
        if active_hidden:
            return "the screen changed"
        return f"new on screen: {', '.join(added)}"
    if before.signature() != after.signature():
        return "the screen changed"
    return ""


def _may_be_ocr_password_field(element: Element) -> bool:
    """Keep the post-OCR-password lock active when clicking an unlabeled/generic input without IsPassword."""
    if element.password:
        return True
    if element.type not in {"Edit", "Document", "ComboBox", "Spinner", "Custom"}:
        return False
    label = element.name.strip().casefold()
    return not label or label in _GENERIC_FIELD_NAMES or is_password_label(label)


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
        if new.password or is_secret_field(new):
            return "the secret field changed"
        return f'it now contains "{clean(show_breaks(new.value), 200)}"'
    return ""


class _CheckedOfficeBackend:
    """Guards ``OfficeBackend.attach`` so attached documents match allowed, unblocked windows (CR20)."""

    def __init__(
        self,
        backend: office_mod.OfficeBackend,
        expected_by_app: dict[office_mod.OfficeApp, list[tuple[int, str]]],
        is_blocked: Callable[[str], bool],
    ) -> None:
        self._backend = backend
        self._expected = expected_by_app
        self._is_blocked = is_blocked

    def attach(self, app: office_mod.OfficeApp) -> Any:
        expected = self._expected.get(app)
        if isinstance(self._backend, office_mod.ComOfficeBackend):
            return self._backend.attach(app, expected_windows=expected, is_blocked=self._is_blocked)
        handle = self._backend.attach(app)
        doc_name = str(getattr(handle, "name", ""))
        if self._is_blocked(doc_name):
            raise office_mod.OfficeRefusedError("I do not operate banking and payment windows")
        if expected and not any(office_mod.doc_name_matches_title(doc_name, title) for _, title in expected):
            raise office_mod.OfficeUnavailableError(
                f"the running {office_mod.APP_DISPLAY[app]} document does not match the active window"
            )
        return handle

    def detect_installed(self) -> dict[office_mod.OfficeApp, str]:
        return self._backend.detect_installed()
