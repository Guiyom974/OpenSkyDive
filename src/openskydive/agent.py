"""The task loop: observe, plan one action, carry it out, remember what happened, until done or stuck."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

from openskydive import background as bg
from openskydive import clarity, language, limits, pages, takeover
from openskydive.decider import Choice, Decider, DeciderError
from openskydive.desktop import NO_ANSWER, EffectStatus, Outcome
from openskydive.experience import REPLAYED, Learner, NeedsStrictQuestionError, Way, awaits_text, refind
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.inbox import Change, Pause, PlanSuperseded, TaskControl, Version
from openskydive.modes import (
    ALREADY_SHOWN,
    GUIDE_IDLE,
    GUIDE_NOTE,
    PREVIEW_NOTE,
    GuideIdleError,
    Mode,
    instruction,
)
from openskydive.ocr import is_password_label
from openskydive.planner import Planner, PlannerError, Situation, clock
from openskydive.policy import is_secret_field
from openskydive.quick import Quick, first_site, quick_call, window_quick_call
from openskydive.recent import Recent
from openskydive.state import Element, Snapshot, Window, clean, words
from openskydive.timing import Timings
from openskydive.tips import tip_for
from openskydive.tools import FINAL_TOOLS, Call, Choices

log = logging.getLogger(__name__)

MAX_STEPS = 20
# Owner may approve up to two +20 carry-on extensions (hard ceiling 60 steps total, CR55).
MAX_CARRY_ON = 2
HISTORY = 6
# Read-only tools whose failure/no-effect does not count as a failed mutating side effect for premature-done checks.
_READ_ONLY_TOOLS = frozenset(
    {"look", "wait", "annotate", "clear_annotations", "show_numbers", "search_web", "remember"}
)


def _mutating_step_no_effect(step: Step) -> bool:
    """Return whether ``step`` is a mutating action that failed or visibly had no effect (CR55)."""
    if step.call.tool in _READ_ONLY_TOOLS:
        return False
    if step.outcome.status == "failed":
        return True
    return step.outcome.status == "unverified" and "nothing changed" in step.outcome.text.casefold()


def _asks_to_close(goal: str) -> bool:
    """Return whether ``goal`` itself asks for a window to be closed or an app to be quit (CR61)."""
    return bool(words(language.fold(goal)) & _CLOSING_WORDS)


def _last_window_gone(state: RunState) -> bool:
    """Return whether the window of the last carried-out step is no longer listed, with nothing looked at since.

    Only a step that really touched the desktop counts, and the window handle it was planned on; a ``look`` since is
    a look, so the answer may rest on what it saw.
    """
    last = state.steps[-1] if state.steps else None
    if last is None or not state.step_window or last.call.tool == "look":
        return False
    return not any(window.hwnd == state.step_window for window in state.seen.windows)


# A screen that has barely changed for this many steps in a row ends the task: the agent is going in circles (R1).
CIRCLES_STEPS = 8
MAX_FOUND = 3000
# One "no" leaves room for another way; being asked a third time would only annoy.
MAX_DECLINED = 2
# Said when a task ends because a question stayed unanswered.
UNANSWERED = "Nobody answered my question, so I left it."
# A planner that keeps choosing what the rules refuse is not going to find an allowed way (CR22).
MAX_REFUSED = 3
# Clicks whose effect may stay unknown when the app does not answer in time (CR22).
CLICKS = frozenset({"click", "click_by_sight"})
RESUME_AFTER_S = 1.5
# The router must be this sure before it bypasses the planner; below it, the planner decides.
ANSWER_MIN, LOOK_MIN = 0.70, 0.60

# Limits for "is it finished?", from the planner cases: no unfinished case except one scored above 0.5, and no
# finished one below 0.05 except a request that had failed.
FINISHED_MIN, UNFINISHED_MAX = 0.6, 0.05
# Actions whose result stays, so repeating one with the same words can only be a mistake.
LASTING = frozenset("open_app open_url write move_window arrange_window remember clear_annotations sketch fill".split())

# CR61: said once to a planner that answers "done" while the window of its last action has just closed or cannot be
# found and nothing was looked at since (seen in a competitor's recording: Notepad closed, three lines "written").
CLOSED_WINDOW_NOTE = (
    "done -> NOT ACCEPTED: the window of your last action has closed or cannot be found, and you have looked at "
    "nothing since. Your answer cannot rest on what that window showed before. Compare what was asked with what your "
    "actions really did. If something is missing, do it now, or say plainly that it is not done. If only a window was "
    "to be closed, open nothing again and just answer."
)
# A request in these words wants the window gone, so a closed window is the result and not a gap (CR61).
_CLOSING_WORDS = frozenset(
    "close closes closed closing quit quits quit quitted shutting shut shutdown ferme fermer fermez fermee fermé "
    "fermée quitter quitte quitté quittée".split()
)

# Everyday commands that "again" may repeat. A click is left out: what lies under it may have changed.
REPEATABLE = frozenset({"scroll", "press"})
# What another agent (CR11), and the planner working on its goal, are told instead of a hidden window's controls.
HIDDEN_FRONT = "the window in front is one that OpenSkyDive does not show or use"

End = Literal["done", "ask", "fail", "stopped"]


class Hands(Protocol):
    """The part of :class:`openskydive.desktop.Desktop` the loop uses; tests replace it."""

    def observe(self, goal: str) -> Snapshot:
        """Read the desktop."""

    def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Carry out one action."""

    def is_app(self, name: str) -> bool:
        """Return whether ``name`` is exactly that of an installed app."""


class Watch(Protocol):
    """The part of :class:`openskydive.guard.Guard` the loop uses."""

    def check_running(self) -> None:
        """Raise if the task may not go on."""

    def wait_idle(self, quiet: float = ..., on_wait: Callable[[], None] | None = ...) -> float:
        """Wait until the user pauses."""


@dataclass
class Step:
    """One finished step, for the interface and the log."""

    number: int
    call: Call
    outcome: Outcome
    plan_ms: float
    act_ms: float
    # Type and name of the control that was used. Its number in ``call`` means nothing on another screen.
    target: tuple[str, str] = ("", "")
    # "preview" and "guide" steps were only shown, never carried out (CR12).
    mode: Mode = "act"
    # Five-clock timing breakdown (CR14): hearing, planning, acting, app reaction, checking.
    hear_ms: float = 0.0
    react_ms: float = 0.0
    check_ms: float = 0.0
    password: bool = False
    picture: str = ""
    background: bool = False
    took_foreground: bool = False
    # Repeated from a way that worked before, without the planner (CR18).
    replayed: bool = False


@dataclass
class Result:
    """How a task ended. ``message`` is what the user is told."""

    end: End
    message: str
    steps: list[Step] = field(default_factory=list)
    # Shown below the message but not read aloud, such as the steps of a macro.
    detail: str = ""
    # Whether the bar stays until the user has reacted.
    stays: bool = False
    # The last step's effect is unknown: nothing may start again until the owner has checked it (round 3, R09).
    requires_review: bool = False


def review_result(steps: list[Step], message: str = "") -> Result:
    """End automatic execution without claiming that an uncertain effect failed (round 3, R09).

    The step may or may not have worked; the owner looks and says so ("I checked it") before anything else starts.
    """
    return Result(
        "fail",
        message or "The last operation may have worked. Please check it before continuing.",
        steps,
        stays=True,
        requires_review=True,
    )


_QUOTED = frozenset({"text", "what", "question", "name", "url", "shapes", "start", "end", "target", "label", "note"})


def describe_call(call: Call, seen: Snapshot) -> str:
    """Name an action by what it touched; numbers mean nothing on the next screen."""
    if call.tool == "run_code":
        # The whole script never goes into the history; its title says what it was meant to do (CR62).
        return f'run_code "{clean(call.args.get("title") or "script", 60)}"'
    parts: list[str] = []
    for name, value in call.args.items():
        if name == "element" and (element := seen.element(value)):
            parts.insert(0, element.label())
        elif name == "window":
            parts.insert(0, f'"{clean(seen.windows[value - 1].title)}"')
        elif (name, value) not in {("kind", "left"), ("mode", "replace")}:
            parts.append(f'"{clean(value, 120)}"' if name in _QUOTED else str(value))
    return f"{call.tool} {', '.join(parts)}"


def target_of(call: Call, seen: Snapshot) -> tuple[str, str]:
    """Return the type and name of the control that ``call`` uses on ``seen``, for the step log."""
    element = seen.element(call.args["element"]) if "element" in call.args else None
    if element is None or (element.password and call.tool != "ask_secret"):
        return ("", "")
    return (element.type, element.name)


def _is_password_target(call: Call, seen: Snapshot, ocr_password_hwnd: int | None = None) -> bool:
    """Return whether ``call`` targets a password field (or OCR password/PIN label) in ``seen``."""
    if (
        call.tool in {"write", "press", "ask_secret"}
        and seen.active is not None
        and ocr_password_hwnd is not None
        and ocr_password_hwnd == seen.active.hwnd
    ):
        return True
    if (
        "element" in call.args
        and (element := seen.element(call.args["element"])) is not None
        and (
            is_secret_field(element)
            or (element.ocr and (is_password_label(element.name) or is_password_label(element.ocr_line)))
        )
    ):
        return True
    return call.tool in {"press", "hold"} and seen.focused is not None and is_secret_field(seen.focused)


def _clicked_where(call: Call) -> tuple[str, str]:
    """Name the spot a click goes to, whatever kind of click it is: the element's number, or the described spot."""
    if call.tool == "click":
        return "element", str(call.args["element"])
    return "sight", " ".join(str(call.args.get("what", "")).casefold().split())


def progress(call: Call, seen: Snapshot) -> str:
    """Say in plain words what is about to happen, for the person watching."""
    args = call.args
    element = seen.element(args["element"]) if "element" in args else None
    window = clean(seen.windows[args["window"] - 1].title, 50) if "window" in args else ""
    target = (clean(element.name, 50) or f"a {element.type.lower()}") if element else ""
    texts = {
        "open_app": lambda: f"Opening {clean(args['name'], 50)}",
        "open_url": lambda: f"Opening {clean(args['url'], 50)}",
        "switch_window": lambda: f"Switching to {window}",
        "move_window": lambda: f"Moving {window} to the {args['screen']} screen",
        "arrange_window": lambda: f"{window}: {args['how']}",
        "click": lambda: f"Clicking {target}",
        "write": lambda: f"Writing in {target}",
        "ask_secret": lambda: f"Waiting for you to enter a secret in {target}",
        "press": lambda: f"Pressing {clean(args['keys'], 30)}",
        "hold": lambda: (
            f"Holding {clean(args['keys'], 30)}, kept down until released"
            if args.get("keep") == "yes"
            else f"Holding {clean(args['keys'], 30)} for {clean(args['seconds'], 10)} s"
        ),
        "release": lambda: "Releasing the held keys",
        "repeat": lambda: f"Repeating {args['action']} {clean(args['target'], 40)}",
        "run_code": lambda: f"Running code: {clean(args.get('title') or 'script', 60)}",
        "watch_and_click": lambda: f"Watching and clicking {clean(args['what'], 50)}",
        "scroll": lambda: f"Scrolling {args['direction']}",
        "click_by_sight": lambda: f"Looking for {clean(args['what'], 50)}",
        "sketch": lambda: f"Drawing {clean(args['what'], 60)}",
        "draw": lambda: "Drawing on the canvas",
        "fill": lambda: f"Colouring {clean(args['what'], 50)} {args['colour']}",
        "drag": lambda: f"Dragging to {clean(args['end'], 40)}",
        "annotate": lambda: f"Highlighting {clean(args['label'], 50)}",
        "clear_annotations": lambda: "Clearing highlights",
        "show_numbers": lambda: "Numbering the controls",
        "wait": lambda: f"Waiting {args['seconds']} s",
        "remember": lambda: f"Remembering {clean(args['note'], 50)}",
        "office": lambda: f"Running Office {clean(args['op'].replace('_', ' '), 40)}",
        "look": lambda: "Looking at the window",
    }
    return texts[call.tool]() if call.tool in texts else call.tool


@dataclass
class RunState:
    """Worker-owned state kept across the planning turns and corrections of one task (round 3, R11).

    Only the worker thread that runs the task reads or writes it. The steps and their history outlive a correction;
    the counters of one attempt start afresh when a task is tried again.
    """

    goal: str
    steps: list[Step]
    history: list[str]
    seen: Snapshot
    # The revision of the request that the current turn works on; None until the control is attached.
    version: Version | None = None
    achieved: set[str] = field(default_factory=set)
    tried: Counter[tuple[int, str]] = field(default_factory=Counter)
    # Last outcome status for each (screen signature, call) pair so repeat checks do not inspect an unrelated step.
    tried_status: dict[tuple[int, str], str] = field(default_factory=dict)
    # (hwnd, stable_control_key, text) already written with ok/unverified status to prevent duplicate "add" writes.
    written_fields: set[tuple[int, object, str]] = field(default_factory=set)
    opened: Counter[str] = field(default_factory=Counter)
    skipped: Counter[str] = field(default_factory=Counter)
    places: list[int] = field(default_factory=list)
    # The no-progress guard (R1): the last coarse screen shape and how many steps left it barely changed.
    quiet_shape: tuple[int, str, frozenset[tuple[str, str, str, bool | None, bool | None, bool | None]]] | None = None
    quiet_steps: int = 0
    finished: float = 0.0
    doubted: bool = False
    examples: str = ""
    learner: Learner | None = None
    # How many steps of this task were declined; a task refused twice stops.
    declined: int = 0
    refused_in_row: int = 0
    # Clicks whose effect is unknown, with the screen they were made on. Never sent again automatically (CR22).
    unknown_clicks: set[tuple[int, tuple[str, str]]] = field(default_factory=set)
    # Steps that do no work towards the goal: a quick command that failed before planning.
    before_planning: int = 0
    # The way that worked before and is being replayed, if any.
    way: Way | None = None
    # CR55: controls visible on the previous step (for [NEW] delta tagging), human-handoff signatures already paused
    # for, premature-done rejection counter, and task-wide carry-on budget (persists across mid-task corrections).
    prev_controls: frozenset[tuple[str, str]] | None = None
    handoff_seen: set[str] = field(default_factory=set)
    false_done_rejects: int = 0
    step_limit: int = MAX_STEPS
    # CR61: the window the last carried-out step was planned on, and whether the planner was already told that it
    # had closed when it said done (once per attempt).
    step_window: int = 0
    window_gone_told: bool = False
    carry_ons: int = 0


class Agent:
    """Runs one task at a time."""

    def __init__(
        self,
        planner: Planner,
        hands: Hands,
        watch: Watch,
        decider: Decider | None = None,
        on_step: Callable[[Step], None] | None = None,
        on_plan: Callable[[str], None] | None = None,
        own_tips: Mapping[str, str] | None = None,
        memory: Callable[[], str] | None = None,
        found: str = "",
        recent: Recent | None = None,
        mode: Mode = "act",
        hear_ms: float = 0.0,
        on_picture: Callable[[int, Any], str] | None = None,
        background: bool = False,
        on_target: Callable[[str], None] | None = None,
        learner: Learner | None = None,
        hidden: Callable[[Window], bool] | None = None,
        app_notes: Callable[[str], str] | None = None,
        control: TaskControl | None = None,
        on_review: Callable[[str], None] | None = None,
        on_pause: Callable[[Pause], None] | None = None,
        steerable: bool = True,
        unclear: Callable[[str, Snapshot], str] | None = None,
    ) -> None:
        """Connect the parts.

        Args:
            planner: Chooses the actions.
            hands: Reads and operates the desktop.
            watch: The guard.
            decider: Sorts requests first; optional.
            on_step: Called after every step.
            on_plan: Called with a short description before an action runs.
            own_tips: The user's know-how per program, used before the built-in ones.
            memory: Returns remembered local preferences to include in the prompt; optional.
            found: What earlier steps of the same request found.
            recent: What the last requests left behind, for "again" and for numbers on the screen.
            mode: ``act`` carries the steps out; ``preview`` and ``guide`` only show them, through hands that mark
                instead of acting (:class:`openskydive.modes.Marker`), and tell the planner so (CR12).
            hear_ms: Milliseconds spent transcribing speech before this task started (CR14).
            on_picture: Optional callback saving an already-masked post-step JPEG and returning its relative path.
            background: When ``True``, operate UIA pattern controls in the background without stealing focus (CR17).
            on_target: Optional callback receiving the current target app name for bar status updates (CR17).
            learner: Repeats a way that worked before for this request, shows similar ones to the planner, and keeps
                the steps of this one if they may be kept (CR18); only for requests in the user's own words.
            app_notes: Returns the notes the owner taught for a program, by its executable (CR32); none for the goal
                of another agent, which never sees the owner's notes.
            control: Hands corrections that the owner says while the task runs to this loop, which keeps its history
                and plans again instead of starting over (CR29).
            on_review: Called with what happened when a step's effect is unknown, so that nothing else starts on the
                desktop until the owner has checked it (round 3, R09); ``None`` in tests that only look at the result.
            on_pause: Called with the pause when the owner's takeover pauses the task, so the interface can show
                its Continue and Stop controls (round 3, R12); ``None`` in tests that resume the pause themselves.
            steerable: Whether this loop owns the task's control and may close it when it ends (round 3, R11). Only
                the root agent of a request does; an agent nested in a macro, workflow or routine leaves it open.
            hidden: Set for the goal of another agent over MCP (CR11): the windows it is true for are left out of
                what the planner and the decider see, and so are the controls of such a window in front, because the
                planner's words go back to that agent. No quick command is tried either, so that the goal never
                counts as the person's own pick of a control.
            unclear: Returns what to ask the owner when a fresh request can be meant in several ways on the screen, or
                an empty text (:func:`openskydive.clarity.question`); ``None`` where there is no owner to ask.
        """
        self._mode: Mode = mode
        self._planner, self._hands, self._watch, self._decider = planner, hands, watch, decider
        self._on_step = on_step or (lambda _step: None)
        self._on_plan = on_plan or (lambda _text: None)
        self._own_tips = own_tips or {}
        self._memory = memory or (lambda: "")
        self._app_notes = app_notes or (lambda _exe: "")
        self._control = control
        self._on_review = on_review
        self._on_pause = on_pause or (lambda _pause: None)
        self._steerable = steerable
        self._timings = Timings()
        # The revision of the turn that the loop works on; ``try_finish`` ends the loop only while it is current.
        self._turn: Version | None = None
        # The prompt must stay within the model's context together with a full list of elements.
        self._found = found[:MAX_FOUND]
        self._recent = recent or Recent()
        self._hear_ms = max(0.0, hear_ms)
        self._on_picture = on_picture
        self._background = background
        self._on_target = on_target or (lambda _name: None)
        self._learner = learner
        self._hidden = hidden
        self._unclear = unclear
        # Whether the last finish check passed, whether this request is learnt from, and whether the person took over
        # during the last step.
        self._verified = False
        self._learning = False
        self._interrupted = False
        # The owner asked for web options instead of how-to questions: at most three searches per task, one each.
        self._search_left = 3
        self._researched: set[str] = set()
        # Memoize _shown(seen) for the current Snapshot so finish check + _situation reuse one pass (CR53).
        self._shown_cache: tuple[Snapshot, tuple[list[str], list[str], Choices]] | None = None

    def run(self, goal: str, already: Sequence[str] = ()) -> Result:
        """Work on ``goal`` until it is done, needs the user, fails or is stopped.

        ``already`` lists steps that were carried out for this goal before, as "action -> result" lines, such as those
        of a preview that the user let go ahead (CR12); planning then goes on from there.
        """
        steps: list[Step] = []
        history = list(already)
        self._verified = self._learning = False
        self._turn = None
        try:
            result = self._run(goal, steps, history)
        except Stopped as exc:
            # A pause that nobody answered ends the task after ten minutes; say why, so the owner knows (round 3, R12).
            waited = "waited too long" in str(exc)
            result = Result(
                "stopped", "Stopped: it waited too long for you, so I left it." if waited else "Stopped.", steps
            )
        except (GuardDead, PlannerError) as exc:
            result = Result("fail", f"I had to stop: {exc}.", steps)
        except GuideIdleError:
            result = Result("fail", GUIDE_IDLE, steps)
        else:
            if self._learner is not None:
                self._learner.finish(result.end, self._verified, planned=self._learning)
            return result
        finally:
            # Only the root steerable loop owns and detaches TaskControl; nested agents leave parent steering intact.
            if self._control is not None and self._steerable:
                self._control.detach()
            self._bind_hands(None)
            # Keys held across actions are released when the task ends, however it ends (R4).
            release = getattr(self._hands, "release_held", None)
            if release is not None:
                release()
        if self._learner is not None:
            # A stop or an error says nothing about the steps themselves, so nothing is kept of them.
            self._learner.finish(result.end, False, planned=False)
        return result

    def _make_step(
        self,
        call: Call,
        seen: Snapshot,
        outcome: Outcome,
        *,
        number: int,
        plan_ms: float,
        total_act_ms: float,
        ocr_pw_hwnd: int | None,
        replayed: bool = False,
        dispatched: bool = True,
    ) -> Step:
        """Build the record of one step, the same way for planned, replayed and quick steps.

        ``dispatched`` is ``False`` for an outcome that was made up without touching the desktop ("already done",
        "not sent again"): it must not inherit the reaction time or the background flags of the step before it.
        """
        reaction = float(getattr(self._hands, "last_react_ms", 0.0)) if dispatched else 0.0
        react_ms = min(total_act_ms, max(0.0, reaction))
        return Step(
            number,
            call,
            outcome,
            plan_ms,
            max(0.0, total_act_ms - react_ms),
            target_of(call, seen),
            self._mode,
            hear_ms=self._hear_ms if number == 1 else 0.0,
            react_ms=react_ms,
            password=_is_password_target(call, seen, ocr_pw_hwnd),
            background=dispatched and bool(getattr(self._hands, "last_step_background", False)),
            took_foreground=dispatched and bool(getattr(self._hands, "last_took_foreground", False)),
            replayed=replayed,
        )

    def _apply_change(self, change: Change, history: list[str]) -> str:
        """Take one correction into the task: tell the policy, note it in the history; return the new goal (CR29)."""
        history.append(f'(the user said: "{clean(change.text, 200)}")')
        if (hear := getattr(self._hands, "hear", None)) is not None:
            if change.constraints is None:
                hear(change.said)
            else:
                hear(change.said, change.constraints)
        # A task that the owner corrected is not a way worth keeping for its first request.
        self._learning = self._verified = False
        return change.goal

    def _settled(self, state: RunState, result: Result) -> Result | None:
        """End the task with ``result``, or take a correction that arrived as it was ending (round 3, R11).

        :meth:`TaskControl.try_finish` decides atomically: either nothing waits and the loop takes no correction any
        more, or the worker takes another turn (round 3, R03). Only the root steerable agent closes the control; an
        agent nested in a macro, workflow or routine leaves it open to its parent. ``None`` means that a correction
        waits: its turn has been taken and applied, and the same :class:`RunState` goes on in another attempt.
        """
        control = self._control
        if control is None or not self._steerable or state.version is None:
            return result
        while not result.requires_review and not control.try_finish(state.version):
            if (turn := self._next_turn(control, state)) is None:
                continue  # paused again between the wait and the turn
            _version, changes = turn
            for change in changes:
                state.goal = self._apply_change(change, state.history)
            return None
        return result

    def _next_turn(self, control: TaskControl, state: RunState) -> tuple[Version, tuple[Change, ...]] | None:
        """Wait while the task is paused, then take the next revision and its corrections; ``None`` if paused again."""
        control.wait_runnable(self._watch.check_running)
        try:
            version, changes = control.take_turn()
        except PlanSuperseded:
            return None
        state.version = version
        self._turn = version
        self._bind_hands(version)
        return version, changes

    def _plan(self, situation: Situation, version: Version | None) -> Call:
        """Ask the planner for the next action; the reply is cut short if the owner changes the request meanwhile."""
        control = self._control
        if control is None or version is None:
            return self._planner.next_action(situation)

        def check() -> None:
            self._watch.check_running()
            control.check(version)

        return self._planner.next_action(situation, check=check)

    def _turn_ok(self, version: Version | None) -> None:
        """Raise :exc:`PlanSuperseded` if the owner changed the request since ``version``, or ``Stopped`` if stopped."""
        if self._control is not None and version is not None:
            self._control.check(version)

    def _bind_hands(self, version: Version | None) -> None:
        """Tie the steps and questions of the hands to ``version`` of the request; ``None`` unties them (R05)."""
        bind = getattr(self._hands, "begin_turn", None)
        if bind is not None:
            bind(None if self._control is None or version is None else lambda: self._turn_ok(version))

    def _notify_target(self, seen: Snapshot) -> None:
        if self._background and (target_fn := getattr(self._hands, "background_app_name", None)):
            self._on_target(str(target_fn(seen) or ""))

    def _run(self, goal: str, steps: list[Step], history: list[str]) -> Result:
        """Run the planning attempts of one task with one :class:`RunState` (round 3, R11)."""
        prefetched_route: Future[Choice | None] | None = None
        route_pool: ThreadPoolExecutor | None = None
        try:
            if (
                not history
                and self._hidden is None
                and self._mode == "act"
                and not self._background
                and "observe" not in getattr(self._hands, "__dict__", {})
                and hasattr(self._hands, "observe_windows")
                and hasattr(self._hands, "complete_observe")
            ):
                win_seen = self._hands.observe_windows()
                # Element-free quick commands (shortcuts, scroll, open URL/app/settings) run with zero UIA cost (CR54).
                if (fast := window_quick_call(goal, win_seen, self._hands.is_app, self._recent)) is not None:
                    state = RunState(goal, steps, history, win_seen)
                    quick = self._run_quick(state, fast)
                    if quick is not None:
                        settled = self._settled(state, quick)
                        if settled is not None:
                            return settled
                        state.seen = self._hands.observe(state.goal)
                        fresh = False
                    else:
                        state.seen = self._hands.observe(state.goal)
                        fresh = True
                else:
                    # Overlap GPU Decider.route() with CPU UIA complete_observe() on fresh tasks (CR54).
                    if self._decider is not None:
                        titles = [clean(w.title) for w in win_seen.windows[:8]]

                        def _route_bg(decider: Decider = self._decider) -> Choice | None:
                            try:
                                return decider.route(goal, titles)
                            except DeciderError as exc:
                                log.warning("no routing: %s", exc)
                                return None

                        route_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="route-overlap")
                        prefetched_route = route_pool.submit(_route_bg)
                    seen = self._hands.complete_observe(win_seen, goal)
                    state = RunState(goal, steps, history, seen)
                    fresh = True
            else:
                state = RunState(goal, steps, history, self._hands.observe(goal))
                fresh = True
            while True:
                result = self._attempt(state, fresh=fresh, prefetched_route=prefetched_route)
                prefetched_route = None
                fresh = False
                settled = self._settled(state, result)
                if settled is not None:
                    return settled
        finally:
            if prefetched_route is not None:
                prefetched_route.cancel()
            if route_pool is not None:
                route_pool.shutdown(wait=False)

    def _attempt(
        self,
        state: RunState,
        *,
        fresh: bool,
        prefetched_route: Future[Choice | None] | None = None,
    ) -> Result:
        """Try the task once from the screen as it is now: quick command, replay, direct answer, then planning."""
        steps, history = state.steps, state.history
        # Until the loop takes corrections, nothing can make a step out of date.
        self._bind_hands(None)
        if not fresh:
            state.seen = self._hands.observe(state.goal)
        self._notify_target(state.seen)
        acting = self._mode == "act"
        # The counters of one attempt start afresh; the finished steps and what they said stay.
        state.achieved.clear()
        state.tried.clear()
        state.tried_status.clear()
        state.written_fields.clear()
        state.opened.clear()
        state.skipped.clear()
        state.places.clear()
        state.quiet_shape = None
        state.quiet_steps = 0
        state.unknown_clicks.clear()
        state.finished = 0.0
        state.doubted = False
        state.before_planning = 0
        state.examples = ""
        state.learner = None
        state.way = None
        state.prev_controls = None
        state.handoff_seen.clear()
        state.false_done_rejects = 0
        state.step_window = 0
        state.window_gone_told = False
        # Only a fresh request can be a quick command or a question; one that is under way goes on with the planner.
        if not history and self._hidden is None:
            tried_quickly = len(steps)
            if (quick := self._quickly(state)) is not None:
                return quick
            state.before_planning = len(steps) - tried_quickly
            if state.before_planning:
                # A quick command that failed is kept as a step; the planner starts from the screen it left.
                state.seen = self._hands.observe(state.goal)
                self._notify_target(state.seen)
        if self._control is not None:
            self._control.attach()
            # A replay takes no turns of its own, so its steps belong to the request as it is now.
            self._bind_hands(self._control.version)
            state.version = self._control.version
        # Only a fresh request in the user's own words, carried out for real, is learnt from (CR18); one that goes on
        # from a preview has steps that were never recorded here.
        if acting and not history and self._learner is not None:
            state.learner = self._learner
            self._learning = True
            state.learner.begin(state.seen)
            state.way = state.learner.way()
        if state.way is not None and state.learner is not None:
            # The request was routed and carried out before, so it goes straight to the replay.
            state.seen, state.finished, replayed = self._replay(state)
            if replayed is not None:
                return replayed
        # In Preview and Guide a question such as "where do I turn on dark mode?" is meant to be shown, not answered.
        elif acting and not history:
            try:
                direct = self._without_planning(state, prefetched_route=prefetched_route)
            except PlanSuperseded:
                direct = None
            if direct is not None:
                self._learning = False
                return direct
            # Asked before planning, because a planner that is unsure what is meant simply picks the first one.
            if self._hidden is None and self._unclear and (asked := self._unclear(state.goal, state.seen)):
                self._learning = False
                return Result("ask", asked, steps)
        if state.learner is not None:
            state.examples = state.learner.examples()
        while True:
            if len(steps) >= state.step_limit:
                if acting and self._hidden is None and state.carry_ons < MAX_CARRY_ON:
                    ask_carry_on = getattr(self._hands, "ask_carry_on", None)
                    if callable(ask_carry_on):
                        try:
                            carry = bool(ask_carry_on(len(steps), MAX_STEPS))
                        except PlanSuperseded:
                            # The owner spoke a correction while the carry-on prompt was open; re-enter turn handling.
                            continue
                        if carry:
                            state.carry_ons += 1
                            state.step_limit += MAX_STEPS
                            continue
                return Result("fail", f"I stopped after {len(steps)} steps without finishing.", steps)
            self._watch.check_running()
            if self._control is not None:
                # A paused task waits here, between steps, until the owner says how to go on (round 3, R03).
                if (turn := self._next_turn(self._control, state)) is None:
                    continue
                _version, changes = turn
                for change in changes:
                    state.goal = self._apply_change(change, history)
                    state.learner, state.examples, state.doubted, state.finished = None, "", False, 0.0
                    state.quiet_shape, state.quiet_steps = None, 0
                    state.false_done_rejects = 0
                if changes:
                    state.seen = self._hands.observe(state.goal)
                    self._notify_target(state.seen)
            # CR55: Never click or solve CAPTCHA/2FA prompts; pause for the physical human to complete them.
            if (
                acting
                and (challenge := pages.needs_human_handoff(state.seen)) is not None
                and challenge.signature not in state.handoff_seen
            ):
                state.handoff_seen.add(challenge.signature)
                if challenge.element is not None:
                    hl = getattr(self._hands, "highlight_rect", None)
                    if callable(hl):
                        hl(challenge.element.rect)
                handoff_msg = (
                    "This page asks for human verification — complete it yourself and say 'continue', "
                    "or 'stop' to cancel."
                    if challenge.kind == "captcha"
                    else "This page asks for a verification code (2FA) — complete it yourself and say 'continue', "
                    "or 'stop' to cancel."
                )
                if self._control is not None:
                    pause = self._control.pause(handoff_msg)
                    self._on_pause(pause)
                    self._control.wait_runnable(self._watch.check_running)
                    state.seen = self._hands.observe(state.goal)
                    self._notify_target(state.seen)
                    continue
                return Result("ask", handoff_msg, steps)
            goal = state.goal
            situation = self._situation(
                goal,
                history,
                state.seen,
                state.finished >= FINISHED_MIN,
                state.examples,
                prev_controls=state.prev_controls,
            )
            started = time.perf_counter()
            try:
                if not steps and not history and self._hidden is None and (site := first_site(goal)) is not None:
                    # A site the request names is opened before planning; a planner can otherwise search for it on
                    # screen and then keep repeating that search instead of using the result (live report).
                    call = Call("open_url", {"url": site})
                else:
                    call = self._plan(situation, state.version)
                self._turn_ok(state.version)
            except PlanSuperseded:
                # The owner changed the request while this was being planned; nothing failed, plan again.
                continue
            plan_ms = (time.perf_counter() - started) * 1000
            if call.tool == "done" and acting and len(steps) > state.before_planning:
                last_step = steps[-1]
                # CR55: Reject premature done right after a failed or no-effect mutating step (up to 2 times).
                if _mutating_step_no_effect(last_step) and state.false_done_rejects < 2:
                    state.false_done_rejects += 1
                    history.append(
                        "done -> NOT ACCEPTED: Your last action did not succeed; check the current screen or try "
                        "another way before saying done."
                    )
                    continue
                if not state.window_gone_told and _last_window_gone(state) and not _asks_to_close(goal):
                    # CR61: the answer rests on a window that is no longer there; the planner looks again, once.
                    state.window_gone_told = True
                    history.append(CLOSED_WINDOW_NOTE)
                    continue
                if not state.doubted and state.finished < UNFINISHED_MAX:
                    # Ask once for a second look; if the planner insists, it is probably right.
                    state.doubted = True
                    history.append("done -> NOT ACCEPTED: a part of the goal still seems to be missing")
                    state.finished = 1.0
                    continue
            if call.tool in FINAL_TOOLS:
                if (
                    acting
                    and call.tool == "ask"
                    and self._search_left > 0
                    and (question := str(call.args.get("question", ""))) not in self._researched
                    and not clarity.only_the_owner_knows(question)
                ):
                    # Look up how something is done before asking the person; the answer is untrusted text.
                    self._researched.add(question)
                    self._search_left -= 1
                    call = Call("search_web", {"query": question[:400], "how": "quick"})
                else:
                    return self._finish(call, steps)
            name = describe_call(call, state.seen)
            signature = state.seen.signature()
            state.tried[signature, str(call)] += 1
            if call.tool == "open_url":
                # A new tab makes every try look like a new screen, so the same page counts across screens too.
                page = str(call.args["url"]).rstrip("/").casefold()
                state.opened[page] += 1
                if state.opened[page] > 2:
                    return Result(
                        "fail",
                        f"I already opened {page[:60]} twice and a third try would only do the same, so I stopped.",
                        steps,
                    )
            if state.tried[signature, str(call)] > 2 and self._mode == "preview":
                # A preview never changes the screen; choosing the same step again means nothing more is to come.
                return self._finish(Call("done", {"message": ""}), steps)
            if state.tried[signature, str(call)] > 2:
                return Result("fail", f"I got stuck: {name} does not help. What should I do instead?", steps)
            self._on_plan(self._telling(call, state.seen, len(steps) + 1))
            try:
                self._turn_ok(state.version)
            except PlanSuperseded:
                continue
            # A decision made here without touching the desktop; None means that the hands carry the call out.
            decided: Outcome | None = None
            if (
                acting
                and call.tool == "click"
                and "element" in call.args
                and (el := state.seen.element(call.args["element"])) is not None
                and pages.is_captcha_control(el)
            ):
                decided = Outcome(
                    "failed",
                    "I do not click CAPTCHA or human-verification checkboxes; complete it yourself.",
                    refused=True,
                    effect=EffectStatus.NOT_DISPATCHED,
                )
            elif acting and name in state.achieved:
                state.skipped[name] += 1
                if state.skipped[name] >= 2:
                    # A new tab makes every try look like a new screen: repeating an achieved step is still repeating.
                    return Result(
                        "fail", f"{name} is already done and repeating it changes nothing, so I stopped.", steps
                    )
                decided = Outcome(
                    "ok",
                    "already done before; if nothing else is missing, use done",
                    effect=EffectStatus.NOT_DISPATCHED,
                )
            elif state.tried[signature, str(call)] == 2 and self._mode == "preview":
                decided = Outcome("ok", ALREADY_SHOWN, effect=EffectStatus.NOT_DISPATCHED)
            elif (
                acting
                and call.tool == "write"
                and call.args.get("mode") == "add"
                and state.seen.active is not None
                and (el := state.seen.element(call.args["element"])) is not None
                and (
                    state.seen.active.hwnd,
                    el.runtime_id or (el.type, el.name, el.automation_id, el.rect),
                    str(call.args["text"]),
                )
                in state.written_fields
            ):
                decided = Outcome(
                    "ok",
                    "that text was already added to this field; if nothing else is missing, use done",
                    effect=EffectStatus.NOT_DISPATCHED,
                )
            elif (
                state.tried[signature, str(call)] == 2
                and state.tried_status.get((signature, str(call))) == "unverified"
            ):
                decided = Outcome(
                    "unverified",
                    "already done once; repeating it adds nothing. If nothing else is missing, use done",
                    effect=EffectStatus.NOT_DISPATCHED,
                )
            elif state.tried[signature, str(call)] == 2 and self._mode != "guide":
                # In Guide the person may simply have missed it, or said "I'm stuck": pointing again is the help.
                decided = Outcome(
                    "failed",
                    "this was already tried on this screen and did not help",
                    effect=EffectStatus.NOT_DISPATCHED,
                )
            elif call.tool in CLICKS and (signature, _clicked_where(call)) in state.unknown_clicks:
                decided = Outcome(
                    "unverified",
                    "the last click there may have worked even though the app did not show it; it is not sent again. "
                    "Look at what changed, or use done",
                    effect=EffectStatus.NOT_DISPATCHED,
                )
            prev_controls = frozenset((e.type, e.name) for e in state.seen.reachable() if e.name.strip())
            if decided is None:
                # Where this step is carried out, for the closed-window check of a later "done" (CR61).
                state.step_window = state.seen.active.hwnd if state.seen.active is not None else 0
            step = self._execute_one(state, call, plan_ms=plan_ms, outcome=decided, announce=False)
            if result := self._record_outcome(state, step, dispatched=decided is None):
                return result
            if result := self._observe_after(state, step, check_goal=True):
                return result
            state.prev_controls = prev_controls

    def _execute_one(
        self,
        state: RunState,
        call: Call,
        *,
        plan_ms: float = 0.0,
        replayed: bool = False,
        outcome: Outcome | None = None,
        announce: bool = True,
    ) -> Step:
        """Execute exactly one checked proposal and return its execution record (round 3, R11).

        ``outcome`` is a decision made without touching the desktop ("already done before", "not sent again"); when it
        is ``None`` the hands carry ``call`` out. A replayed step runs inside :meth:`Learner.replaying`, so a strict
        question stops it instead of being asked. ``announce`` is false when the caller has already told the interface
        what is about to happen.
        """
        if announce:
            self._watch.check_running()
            self._turn_ok(state.version)
            self._on_plan(self._telling(call, state.seen, len(state.steps) + 1))
            self._turn_ok(state.version)
        ocr_pw_hwnd = getattr(self._hands, "ocr_password_hwnd", None)
        started = time.perf_counter()
        dispatched = outcome is None
        if outcome is None:
            learner = state.learner if replayed else None
            if learner is not None:
                with learner.replaying():
                    outcome = self._act(call, state.seen, state.goal)
            else:
                outcome = self._act(call, state.seen, state.goal)
        return self._make_step(
            call,
            state.seen,
            outcome,
            number=len(state.steps) + 1,
            plan_ms=plan_ms,
            total_act_ms=(time.perf_counter() - started) * 1000,
            ocr_pw_hwnd=ocr_pw_hwnd,
            replayed=replayed,
            dispatched=dispatched,
        )

    def _record_outcome(
        self, state: RunState, step: Step, *, replayed: bool = False, dispatched: bool = True
    ) -> Result | None:
        """Record an attempted operation and apply the task-level stopping rules (round 3, R11).

        Returns the result that ends the task, or ``None`` to look at the screen and go on. ``replayed`` is a step of
        a kept way, whose failures are handed back to the planner by :meth:`_replay`; ``dispatched`` is false for an
        outcome made without touching the desktop.
        """
        state.steps.append(step)
        outcome = step.outcome
        call = step.call
        description = describe_call(call, state.seen)
        state.history.append(f"{description} -> {outcome}")
        learner, way, number = state.learner, state.way, len(state.steps)
        if self._interrupted and outcome.effect is EffectStatus.NOT_DISPATCHED:
            # The owner's takeover ended the step before anything was sent, so the same call may be tried again
            # once the task goes on (round 3, R12).
            key = (state.seen.signature(), str(call))
            state.tried[key] = max(0, state.tried[key] - 1)
        if outcome.requires_review:
            # The effect of this step is unknown: stop before anything can be built on it (round 3, R09).
            self._learning = self._verified = False
            if replayed and learner is not None and way is not None:
                learner.handed_over(way, number, "the effect of the last step is not known")
            return self._review_stop(step, state.steps)
        if dispatched:
            if outcome.status == "ok":
                state.false_done_rejects = 0
            state.tried_status[state.seen.signature(), str(call)] = outcome.status
            if (
                call.tool == "write"
                and outcome.status in {"ok", "unverified"}
                and state.seen.active is not None
                and "element" in call.args
                and "text" in call.args
                and (written_el := state.seen.element(call.args["element"])) is not None
            ):
                stable_key: object = written_el.runtime_id or (
                    written_el.type,
                    written_el.name,
                    written_el.automation_id,
                    written_el.rect,
                )
                state.written_fields.add((state.seen.active.hwnd, stable_key, str(call.args["text"])))
            if learner is not None:
                learner.saw(call, state.seen, outcome, interrupted=self._interrupted)
            if call.tool in CLICKS and outcome.status == "unverified":
                state.unknown_clicks.add((state.seen.signature(), _clicked_where(call)))
            if not replayed and getattr(self._hands, "newly_learned_fg", False):
                # Just learned this control needs the foreground; allow one immediate foreground retry.
                state.tried[state.seen.signature(), str(call)] = 0
        if outcome.limit:
            if replayed and learner is not None and way is not None:
                # The scope, not the way, stopped it; "forget how you did that" must still reach the way.
                learner.handed_over(way, number, "outside the scope")
            self._on_step(step)
            return Result("fail", f"{outcome.limit}.", state.steps)
        if replayed:
            if outcome.status == "ok" and call.tool in LASTING:
                state.achieved.add(description)
            return None
        state.declined = sum(s.outcome.status == "declined" for s in state.steps)
        refused = len(state.steps) >= MAX_REFUSED and all(s.outcome.refused for s in state.steps[-MAX_REFUSED:])
        state.refused_in_row = len(state.steps) if refused else 0
        if state.declined >= MAX_DECLINED:
            self._on_step(step)
            return Result("fail", _left(outcome), state.steps)
        if state.refused_in_row:
            self._on_step(step)
            return Result("fail", "I keep being refused; I stopped.", state.steps)
        if self._mode == "act" and outcome.status == "ok" and call.tool in LASTING:
            state.achieved.add(description)
        return None

    def _observe_after(self, state: RunState, step: Step, *, check_goal: bool) -> Result | None:
        """Observe the screen after one operation, finishing its timing and audit record once (round 3, R11).

        With ``check_goal`` the finish check runs and the screens are watched for going back and forth (planning);
        a replayed step looks at the screen only. Returns the result that ends the task, or ``None`` to go on.
        """
        started = time.perf_counter()
        observed = False
        try:
            # Reuse the freshly settled snapshot from Desktop._verify() instead of running a duplicate observe() (CR54).
            settled_fn = getattr(self._hands, "last_settled_snapshot", None)
            reused = settled_fn(state.goal) if callable(settled_fn) else None
            state.seen = reused if reused is not None else self._hands.observe(state.goal)
            self._notify_target(state.seen)
            observed = True
            if check_goal:
                # A preview leaves the screen as it was, so it cannot show progress; in Guide the planner sees the
                # person's progress itself, and the next pointer must not wait for a second model.
                acting = self._mode == "act"
                state.finished = (
                    self._finished(state.goal, state.history, state.seen)
                    if acting and step.outcome.status in {"ok", "unverified"}
                    else 0.5
                )
                # Only a real check counts; the planner insisting on done (``doubted``) is not one.
                self._verified = state.finished >= FINISHED_MIN
        finally:
            step.check_ms = (time.perf_counter() - started) * 1000
            if observed:
                self._capture_picture(step, state.seen)
            self._on_step(step)
        if check_goal:
            state.places.append(state.seen.signature())
            if _going_in_circles(state.places):
                return Result("fail", "I am going back and forth without getting further, so I stopped.", state.steps)
            # Varied steps on an unchanged screen are circles too: small variations count as one attempt (R1).
            shape = _screen_shape(state.seen)
            state.quiet_steps = state.quiet_steps + 1 if _barely_changed(state.quiet_shape, shape) else 0
            state.quiet_shape = shape
            if state.quiet_steps >= CIRCLES_STEPS:
                return Result(
                    "fail",
                    f"I tried {state.quiet_steps} steps in a row and the screen did not really change, so I stopped. "
                    "Tell me what is different or where to look.",
                    state.steps,
                )
        return None

    @property
    def timings(self) -> Timings:
        """This agent record of measurements, created on first use for tests that build it directly (R15)."""
        own = getattr(self, "_timings", None)
        if own is None:
            own = Timings()
            self._timings = own
        return own

    def _finished(self, goal: str, history: list[str], seen: Snapshot) -> float:
        """Ask the decision model whether the goal is reached; 0.5 means no opinion."""
        if self._decider is None:
            return 0.5
        try:
            window_lines, element_lines, _choices = self._shown(seen)
            with self.timings.measure("goal_check"):
                return self._decider.finished(
                    goal, history[-HISTORY:], self._checked_lines(seen, window_lines), element_lines
                )
        except DeciderError as exc:
            log.warning("no opinion on progress: %s", exc)
            return 0.5

    def _checked_lines(self, seen: Snapshot, lines: list[str]) -> list[str]:
        """Pick at most 8 window lines for the finish check, round-robin over the screens so none of them is missed.

        A check that only saw one screen went on repeating a step that had already happened on another (live report).
        """
        if len(lines) <= 8:
            return lines
        by_screen: dict[str, list[str]] = {}
        for window, line in zip(seen.windows, lines, strict=False):
            monitor = seen.layout.monitor_of(window.rect)
            by_screen.setdefault(monitor.device if monitor else "", []).append(line)
        picked: list[str] = []
        rows = list(by_screen.values())
        while len(picked) < 8 and any(rows):
            for row in rows:
                if row and len(picked) < 8:
                    picked.append(row.pop(0))
        return picked

    def _review_stop(self, step: Step, steps: list[Step]) -> Result:
        """End the task because the effect of ``step`` is unknown: nothing may build on it until the owner checks.

        The step itself is kept and told; a wrong "it failed" is never claimed (round 3, R09).
        """
        self._learning = self._verified = False
        self._on_step(step)
        if self._on_review is not None:
            self._on_review(step.outcome.text)
        return review_result(steps)

    def _act(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Carry out one call, classifying an interruption by what the owner actually did (round 3, R12).

        Incidental movement (nothing typed or clicked in the target, the same window in front, under four seconds)
        only waits for quiet and looks again. A real takeover (input in the target, a changed foreground, four seconds
        or more, or incomplete facts) pauses the task and waits for the owner's "continue". When the prior effect is
        unknown the outcome is ``UNKNOWN``, so the review stop runs instead: "continue" alone could build on something
        that never happened.
        """
        self._interrupted = False
        started = time.perf_counter()
        try:
            return self._hands.perform(call, seen, goal)
        except Interrupted:
            self._interrupted = True
            classify_input = getattr(self._hands, "interruption", None)
            event = (
                classify_input(seen, started)
                if classify_input is not None
                else takeover.Interruption(evidence_complete=False)
            )
            response = takeover.classify(event)
            if response is takeover.Response.REVIEW:
                # Nothing goes on until the owner has checked the screen; the effect is not ours to claim (R09).
                return Outcome(
                    "unverified",
                    "you took over and it is not known whether the step took effect; check the screen",
                    effect=EffectStatus.UNKNOWN,
                )
            if response is takeover.Response.CONTINUE:
                control = self._control
                if control is None:
                    # No inbox to pause for the owner's answer: the owner has the machine, so this task ends here.
                    raise Stopped("the owner took over") from None
                pause = control.pause("You took over")
                self._on_pause(pause)
                control.wait_runnable(self._watch.check_running)
            else:
                # Incidental movement while waiting: let the hands rest, then plan again from the screen as it is now.
                self._watch.wait_idle(RESUME_AFTER_S)
            if hasattr(self._hands, "reset_bg_since"):
                self._hands.reset_bg_since()
            # Nothing was sent to the app: the owner's own action is what is on the screen now, and a click that may
            # have landed is never sent again (round 3, R09).
            return Outcome(
                "failed",
                "the user intervened before the operation; observe again",
                effect=EffectStatus.NOT_DISPATCHED,
            )
        except PlanSuperseded:
            # The owner changed the request before this step, or while its question was open: that is no "no" to it.
            return Outcome(
                "failed",
                "the owner changed the request, so this step was not finished",
                effect=EffectStatus.NOT_DISPATCHED,
            )

    def _replay(self, state: RunState) -> tuple[Snapshot, float, Result | None]:
        """Repeat ``state.way`` step by step without the planner (CR18).

        Every step goes through the hands as usual, so the policy judges it; a step that would need a strict question
        is not sent at all. At the first control that is missing, or a step that does not work, the planner takes over
        from there, told in the history what was done (CR18, round 3, R11).

        Returns:
            The screen now, the finish check's opinion, and the result if the request ended here.
        """
        learner, way = state.learner, state.way
        assert learner is not None and way is not None  # noqa: S101 - only called with a kept way
        for number, stored in enumerate(way.steps, 1):
            self._watch.check_running()
            seen = state.seen
            if len(state.steps) >= MAX_STEPS:
                # A stored way obeys the same step budget as planning; the planner loop ends the task from here.
                self._hand_over(learner, way, number, "the step budget is used up", state.history, missed=False)
                return state.seen, 0.0, None
            if self._control is not None and self._control.has_changes():
                self._hand_over(learner, way, number, "the user changed the request", state.history, missed=False)
                return state.seen, 0.0, None
            call = refind(stored, seen)
            if call is None and awaits_text(stored, seen):
                # The field is there; only the words were not the user's, so the planner chooses them now.
                where = f'{stored.type} "{clean(stored.name, 48)}"'
                self._hand_over(
                    learner,
                    way,
                    number,
                    f"the text to write in {where} is to be chosen now",
                    state.history,
                    missed=False,
                )
                return state.seen, 0.0, None
            if call is None:
                self._hand_over(
                    learner, way, number, f"{stored.describe()} is not on the screen any more", state.history
                )
                return state.seen, 0.0, None
            signature = seen.signature()
            if call.tool in CLICKS and (signature, _clicked_where(call)) in state.unknown_clicks:
                self._hand_over(
                    learner,
                    way,
                    number,
                    "the last click there may have worked even though the app did not show it, so it is not sent again",
                    state.history,
                    missed=False,
                )
                return state.seen, 0.0, None
            try:
                step = self._execute_one(state, call, replayed=True)
            except NeedsStrictQuestionError:
                # Nothing was sent and nothing was shown; the planner chooses this step live, and then it is asked.
                self._hand_over(learner, way, number, "it needs the user's answer to a question", state.history)
                return state.seen, 0.0, None
            except PlanSuperseded:
                self._hand_over(learner, way, number, "the user changed the request", state.history, missed=False)
                return state.seen, 0.0, None
            if result := self._record_outcome(state, step, replayed=True):
                return state.seen, 0.0, result
            interrupted = self._interrupted
            if result := self._observe_after(state, step, check_goal=False):
                return state.seen, 0.0, result
            if interrupted:
                # The person's own steps are not the way's fault, so the way is not counted as missed.
                self._hand_over(learner, way, number, "the user took over", state.history, missed=False)
                return state.seen, 0.0, None
            if step.outcome.status not in {"ok", "unverified"}:
                changed = self._control is not None and self._control.has_changes()
                why = "the user changed the request" if changed else "it did not work this time"
                self._hand_over(learner, way, number, why, state.history, missed=not changed)
                return state.seen, 0.0, None
        finished = self._finished(state.goal, state.history, state.seen)
        self._verified = finished >= FINISHED_MIN
        if self._verified:
            learner.replayed(way)
            notes = [s.outcome.note for s in state.steps if s.outcome.note]
            return state.seen, finished, Result("done", " ".join([REPLAYED, *notes]), state.steps)
        if finished < UNFINISHED_MAX:
            learner.check_failed(way)
            state.history.append(
                "(the way that worked before was repeated but did not reach the goal this time; "
                "look at the screen and go on)"
            )
        else:
            learner.missed(way, len(way.steps), "the finish check was not sure")
            state.history.append(
                "(the way that worked before was repeated; check whether the goal is reached, or go on)"
            )
        return state.seen, finished, None

    @staticmethod
    def _hand_over(
        learner: Learner, way: Way, number: int, why: str, history: list[str], *, missed: bool = True
    ) -> None:
        """Stop a replay at step ``number`` and tell the planner, which goes on from there.

        ``missed`` counts an early stop against the way; a hand-over that is not the way's fault does not.
        """
        if missed:
            learner.missed(way, number, why)
        else:
            learner.handed_over(way, number, why)
        history.append(f"(a way that worked before stops at step {number}: {why}; go on from here)")

    def _situation(
        self,
        goal: str,
        history: list[str],
        seen: Snapshot,
        seems_finished: bool,
        examples: str = "",
        *,
        prev_controls: frozenset[tuple[str, str]] | None = None,
    ) -> Situation:
        names = [seen.layout.name_of(m) for m in seen.layout.monitors]
        main = seen.layout.name_of(seen.layout.main)
        screens = [f"{n} (laptop screen, has the taskbar)" if n == main and len(names) > 1 else n for n in names]
        usable = seen.reachable()
        window_lines, element_lines, choices = self._shown(seen)
        # Pair each formatted line with its exact Element before any [NEW] popup promotion so tags stay aligned (M1).
        paired: list[tuple[Element | None, str]] = [
            (usable[idx] if idx < len(usable) else None, line) for idx, line in enumerate(element_lines)
        ]
        if prev_controls is not None and self._mode == "act" and self._hidden is None:
            new_popups: list[tuple[Element | None, str]] = []
            rest: list[tuple[Element | None, str]] = []
            for el, line in paired:
                if el is not None:
                    is_new = bool(el.name.strip()) and (el.type, el.name) not in prev_controls
                    tagged = f"{line} [NEW]" if is_new else line
                    if is_new and el.in_popup:
                        new_popups.append((el, tagged))
                    else:
                        rest.append((el, tagged))
                else:
                    rest.append((None, line))
            paired = new_popups + rest
        if self._background and self._mode == "act":
            learned = getattr(self._hands, "learned_foreground", None)
            annotated: list[str] = []
            for el, line in paired:
                if el is not None:
                    _, tag = bg.element_background_capable(el, seen.active, learned=learned)
                    annotated.append(f"{line} [{tag}]")
                else:
                    annotated.append(line)
            lines = (window_lines, annotated)
        else:
            lines = (window_lines, [line for _, line in paired])
        tip = tip_for(seen.active.exe, self._own_tips) if seen.active else ""
        note = {"preview": PREVIEW_NOTE, "guide": GUIDE_NOTE}.get(
            self._mode, bg.BACKGROUND_NOTE if self._background else ""
        )
        # The planner is told the owner's restrictions in fixed words, so it does not plan what would be refused (R02).
        constraints = getattr(self._hands, "constraints", None)
        if isinstance(constraints, limits.Constraints) and (rules := constraints.prompt()):
            note = "\n".join(part for part in (note, "Owner restrictions:", rules) if part)
        # Code steps and watch loops belong to the person at the computer: never to an agent's hidden task, nor to a
        # preview or guide where only single controls are shown (CR62, CR63).
        excluded = (
            frozenset({"hold", "release", "repeat", "run_code", "watch_and_click"})
            if self._hidden is not None or self._mode != "act"
            else frozenset()
        )
        return Situation(
            goal,
            history[-HISTORY:],
            screens,
            *lines,
            choices,
            seems_finished,
            tip,
            clock(),
            self._memory(),
            self._found,
            note,
            examples,
            excluded,
            app_notes=self._app_notes(seen.active.exe) if seen.active else "",
            pointer=self._pointer_line(seen),
        )

    def _pointer_line(self, seen: Snapshot) -> str:
        """Return what the mouse pointer rests on, when the hands can tell and the planner may know (R14)."""
        tell = getattr(self._hands, "pointer_line", None)
        if self._mode != "act" or not callable(tell):
            return ""
        try:
            return str(tell(seen))
        except Exception as exc:  # noqa: BLE001 - the pointer is a hint, never a reason to fail a step
            log.info("no pointer line: %s", exc)
            return ""

    def _shown(self, seen: Snapshot) -> tuple[list[str], list[str], Choices]:
        """Return the window lines, the element lines and the choices that the planner and the decider may see.

        For another agent's goal (CR11) the windows that ``hidden`` names are left out, with the controls of such a
        window in front, as :func:`openskydive.mcp_host.view_of` leaves them out of what the agent sees itself. The
        numbers stay those of ``seen``, so every action is validated and carried out on the full snapshot.
        """
        cached = getattr(self, "_shown_cache", None)
        if cached is not None and cached[0] is seen:
            return cached[1]
        choices = choices_for(seen, background=self._background)
        window_lines, element_lines = seen.window_lines(), seen.element_lines()
        hidden = self._hidden
        if hidden is None:
            result = (window_lines, element_lines, choices)
            self._shown_cache = (seen, result)
            return result
        shown = {i for i, w in enumerate(seen.windows, 1) if not hidden(w)}
        window_lines = [line for i, line in enumerate(window_lines, 1) if i in shown]
        windows = {key: n for key, n in choices.windows.items() if n in shown}
        if seen.active is not None and hidden(seen.active):
            note = f"({HIDDEN_FRONT}; switch_window to a listed window)"
            result = (window_lines, [note], Choices(windows=windows, screens=choices.screens))
        else:
            result = (window_lines, element_lines, replace(choices, windows=windows))
        self._shown_cache = (seen, result)
        return result

    def _telling(self, call: Call, seen: Snapshot, number: int) -> str:
        """Say what is about to happen: what the agent does, what a preview shows, or what the person should do."""
        if self._mode == "preview":
            return f"Showing step {number}: {instruction(call, seen)}"
        if self._mode == "guide":
            return f"Your turn: {instruction(call, seen)}"
        return progress(call, seen)

    def _capture_picture(self, step: Step, seen: Snapshot) -> None:
        """Save an already-masked post-step picture when optional ``history_pictures`` is enabled."""
        if self._on_picture is None:
            return
        capture = getattr(self._hands, "capture_step_picture", None)
        if capture is None:
            return
        image = capture(seen)
        if image is not None:
            step.picture = self._on_picture(step.number, image)

    def _quickly(self, state: RunState) -> Result | None:
        """Carry out a plain everyday command at once; ``None`` means that it is none, or that it did not work."""
        found = quick_call(state.goal, state.seen, self._hands.is_app, self._recent)
        if found is None:
            return None
        return self._run_quick(state, found)

    def _run_quick(self, state: RunState, found: Quick) -> Result | None:
        """Execute a resolved quick command and return the task result, or ``None`` to fall back to planning."""
        if found.call.tool in FINAL_TOOLS:
            return self._finish(found.call, state.steps)
        if found.meant and (vouch := getattr(self._hands, "vouch_for", None)) is not None:
            vouch(found.meant)
        result: Result | None = None
        for call in (found.call, *found.more):
            result = self._run_quick_call(state, call, found.message, found.plan_if_failed)
            if result is None or result.end != "done":
                break
        return result

    def _run_quick_call(self, state: RunState, call: Call, message: str, plan_if_failed: bool) -> Result | None:
        """Carry out one call of a quick command; ``None`` to let the planner look for another way."""
        steps = state.steps
        step = self._execute_one(state, call)
        if getattr(self._hands, "history_pictures_on", False):
            check_started = time.perf_counter()
            after = self._hands.observe(state.goal)
            step.check_ms = (time.perf_counter() - check_started) * 1000
            self._capture_picture(step, after)
        steps.append(step)
        outcome = step.outcome
        if outcome.requires_review:
            # The effect of this step is unknown: stop before anything can be built on it (round 3, R09).
            return self._review_stop(step, steps)
        self._on_step(step)
        if outcome.limit:
            # Another way would only run into the same limit, which only the user can lift.
            return Result("fail", f"{outcome.limit}.", steps)
        if outcome.status == "failed" and plan_if_failed:
            # The planner sees the whole screen and may know another way, so it starts afresh; the attempt stays in
            # the task's steps, as the audit and the history already showed it.
            return None
        if (
            outcome.status in {"ok", "unverified"}
            and call.tool in REPEATABLE
            and self._mode == "act"
            and (not outcome.requires_review)
        ):
            # "Again" must never carry out for real what a preview or a pointer only showed.
            self._recent.did(call)
        return self._finish(Call("done", {"message": message}), steps)

    def _without_planning(
        self, state: RunState, *, prefetched_route: Future[Choice | None] | None = None
    ) -> Result | None:
        """Answer questions that need no action on the computer; ``None`` means plan normally."""
        if self._decider is None:
            return None
        seen, goal = state.seen, state.goal
        route: Choice | None
        if prefetched_route is not None:
            route = prefetched_route.result()
            if route is None:
                return None
        else:
            try:
                shown = [w for w in seen.windows if self._hidden is None or not self._hidden(w)]
                route = self._decider.route(goal, [clean(w.title) for w in shown[:8]])
            except DeciderError as exc:
                log.warning("no routing: %s", exc)
                return None
        log.info("route %s %.2f", route.option, route.probability)
        if route.option == "answer" and route.probability >= ANSWER_MIN:
            return Result("done", self._planner.answer(goal), state.steps)
        if route.option == "look" and route.probability >= LOOK_MIN:
            call = Call("look", {"question": goal})
            step = self._execute_one(state, call)
            state.steps.append(step)
            self._on_step(step)
            if step.outcome.status == "ok":
                return Result("done", step.outcome.text.strip('"'), state.steps)
        return None

    @staticmethod
    def _finish(call: Call, steps: list[Step]) -> Result:
        if call.tool == "ask":
            return Result("ask", call.args["question"], steps)
        message = call.args["message"]
        if call.tool == "fail":
            return Result("fail", message, steps)
        # The planner may believe it succeeded; the user hears it only as far as it was checked.
        last = steps[-1] if steps else None
        # What the planner leaves out when it sums up, such as that a part of a drawing is missing.
        message = " ".join([message, *(s.outcome.note for s in steps if s.outcome.note)])
        if last is not None and last.call.tool == "look" and last.outcome.status == "ok":
            # The answer came from looking; whatever was tried before no longer matters.
            return Result("done", message, steps)
        if last is not None and last.outcome.status == "declined":
            return Result("fail", _left(last.outcome), steps)
        if last is not None and last.outcome.status == "failed":
            return Result("fail", f"The last step did not work: {last.outcome.text}.", steps)
        if last is not None and _mutating_step_no_effect(last):
            return Result("fail", f"The last step had no effect: {last.outcome.text}.", steps)
        if last is not None and last.outcome.status == "unverified":
            return Result("done", f"{message.rstrip('. ')}. I could not check the last step.", steps)
        return Result("done", message, steps)


def _left(outcome: Outcome) -> str:
    """Say why a task ends after a declined step: the user said no, or did not answer."""
    return UNANSWERED if outcome.text == NO_ANSWER else "Okay, I left it."


def choices_for(seen: Snapshot, *, background: bool = False) -> Choices:
    """Return what an action may use on ``seen``: its elements, the fields among them, its windows and screens.

    The planner and agents over MCP (CR11) both choose from this, so both are validated alike. In ``background`` mode
    a slider that can be set without the mouse takes a value like a field (CR17).
    """
    usable = seen.reachable()
    program = seen.active.exe.casefold() if seen.active else ""
    # A calculator takes sums through any element, and File Explorer takes a new name on the file itself.
    extra = {"calculatorapp.exe": {"Text", "Button"}, "explorer.exe": {"ListItem", "DataItem"}}.get(program, set())
    elements: dict[str, int] = {}
    fields: dict[str, int] = {}
    secret_fields: dict[str, int] = {}
    # Single pass computing e.key() and secret classification once per element (CR53).
    for e in usable:
        key = e.key()
        elements[key] = e.id
        secret = is_secret_field(e)
        if secret:
            secret_fields[key] = e.id
        elif (
            e.takes_text
            or (not e.ocr and e.type in extra)
            or (background and not e.ocr and "RangeValue" in e.patterns and "RangeReadOnly" not in e.patterns)
        ):
            fields[key] = e.id
    return Choices(
        elements=elements,
        fields=fields,
        secret_fields=secret_fields,
        windows=seen.window_keys(),
        screens=[seen.layout.name_of(m) for m in seen.layout.monitors],
    )


def _going_in_circles(places: list[int]) -> bool:
    """Return whether the last six screens were only two different ones, alternating."""
    last = places[-6:]
    return len(last) == 6 and len(set(last)) == 2 and all(a != b for a, b in zip(last, last[1:], strict=False))


def _screen_shape(
    seen: Snapshot,
) -> tuple[int, str, frozenset[tuple[str, str, str, bool | None, bool | None, bool | None]]]:
    """Return a coarse fingerprint of a screen for the no-progress guard (R1, CR52).

    Includes visible control names/types plus editable field values (excluding secrets) and toggle/selection states so
    multi-field form filling counts as real progress while ticking clocks or moved cursors still do not.
    """
    active = seen.active
    items = frozenset(
        (
            e.type,
            e.name,
            e.value[:80] if (e.takes_text and not is_secret_field(e)) else "",
            e.on,
            e.selected,
            e.expanded,
        )
        for e in seen.elements
        if not e.offscreen and (e.name or e.takes_text)
    )
    return (active.hwnd if active else 0, active.title if active else "", items)


def _barely_changed(
    before: tuple[int, str, frozenset[tuple[str, str, str, bool | None, bool | None, bool | None]]] | None,
    after: tuple[int, str, frozenset[tuple[str, str, str, bool | None, bool | None, bool | None]]],
) -> bool:
    """Return whether two screen shapes show no meaningful change in controls, editable field text, or toggles."""
    return before == after
