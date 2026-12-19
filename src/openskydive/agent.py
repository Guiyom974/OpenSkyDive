"""The task loop: observe, plan one action, carry it out, remember what happened, until done or stuck."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol

from openskydive import background as bg
from openskydive.decider import Choice, Decider, DeciderError
from openskydive.desktop import Outcome
from openskydive.experience import REPLAYED, Learner, NeedsStrictQuestionError, Way, awaits_text, refind
from openskydive.guard import GuardDead, Interrupted, Stopped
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
from openskydive.quick import quick_call
from openskydive.recent import Recent
from openskydive.state import Snapshot, Window, clean
from openskydive.tips import tip_for
from openskydive.tools import FINAL_TOOLS, Call, Choices

log = logging.getLogger(__name__)

MAX_STEPS = 20
HISTORY = 6
MAX_FOUND = 3000
# One "no" leaves room for another way; being asked a third time would only annoy.
MAX_DECLINED = 2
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
LASTING = frozenset(
    {"open_app", "open_url", "write", "move_window", "arrange_window", "remember", "clear_annotations", "sketch"}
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


_QUOTED = frozenset({"text", "what", "question", "name", "url", "shapes", "start", "end", "target", "label", "note"})


def describe_call(call: Call, seen: Snapshot) -> str:
    """Name an action by what it touched; numbers mean nothing on the next screen."""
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
            element.password
            or (element.ocr and (is_password_label(element.name) or is_password_label(element.ocr_line)))
        )
    ):
        return True
    return call.tool == "press" and seen.focused is not None and seen.focused.password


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
        "hold": lambda: f"Holding {clean(args['keys'], 30)} for {clean(args['seconds'], 10)} s",
        "repeat": lambda: f"Repeating {args['action']} {clean(args['target'], 40)}",
        "scroll": lambda: f"Scrolling {args['direction']}",
        "click_by_sight": lambda: f"Looking for {clean(args['what'], 50)}",
        "sketch": lambda: f"Drawing {clean(args['what'], 60)}",
        "draw": lambda: "Drawing on the canvas",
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
            hidden: Set for the goal of another agent over MCP (CR11): the windows it is true for are left out of
                what the planner and the decider see, and so are the controls of such a window in front, because the
                planner's words go back to that agent. No quick command is tried either, so that the goal never
                counts as the person's own pick of a control.
        """
        self._mode: Mode = mode
        self._planner, self._hands, self._watch, self._decider = planner, hands, watch, decider
        self._on_step = on_step or (lambda _step: None)
        self._on_plan = on_plan or (lambda _text: None)
        self._own_tips = own_tips or {}
        self._memory = memory or (lambda: "")
        # The prompt must stay within the model's context together with a full list of elements.
        self._found = found[:MAX_FOUND]
        self._recent = recent or Recent()
        self._hear_ms = max(0.0, hear_ms)
        self._on_picture = on_picture
        self._background = background
        self._on_target = on_target or (lambda _name: None)
        self._learner = learner
        self._hidden = hidden
        # Whether the last finish check passed, whether this request is learnt from, and whether the person took over
        # during the last step.
        self._verified = False
        self._learning = False
        self._interrupted = False

    def run(self, goal: str, already: Sequence[str] = ()) -> Result:
        """Work on ``goal`` until it is done, needs the user, fails or is stopped.

        ``already`` lists steps that were carried out for this goal before, as "action -> result" lines, such as those
        of a preview that the user let go ahead (CR12); planning then goes on from there.
        """
        steps: list[Step] = []
        self._verified = self._learning = False
        try:
            result = self._run(goal, steps, list(already))
        except Stopped:
            result = Result("stopped", "Stopped.", steps)
        except (GuardDead, PlannerError) as exc:
            result = Result("fail", f"I had to stop: {exc}.", steps)
        except GuideIdleError:
            result = Result("fail", GUIDE_IDLE, steps)
        else:
            if self._learner is not None:
                self._learner.finish(result.end, self._verified, planned=self._learning)
            return result
        if self._learner is not None:
            # A stop or an error says nothing about the steps themselves, so nothing is kept of them.
            self._learner.finish(result.end, False, planned=False)
        return result

    def _notify_target(self, seen: Snapshot) -> None:
        if self._background and (target_fn := getattr(self._hands, "background_app_name", None)):
            self._on_target(str(target_fn(seen) or ""))

    def _run(self, goal: str, steps: list[Step], history: list[str]) -> Result:
        seen = self._hands.observe(goal)
        self._notify_target(seen)
        acting = self._mode == "act"
        # Only a fresh request can be a quick command or a question; one that is under way goes on with the planner.
        if not history and self._hidden is None and (quick := self._quickly(goal, seen, steps)):
            return quick
        # Only a fresh request in the user's own words, carried out for real, is learnt from (CR18); one that goes on
        # from a preview has steps that were never recorded here.
        learner = self._learner if acting and not history else None
        way: Way | None = None
        if learner is not None:
            learner.begin(seen)
            way = learner.way()
            self._learning = True
        achieved: set[str] = set()
        finished = 0.0
        # Clicks whose effect is unknown, with the screen they were made on. Never sent again automatically: only after
        # a look at a changed screen may the planner click there again (CR22). A replay obeys this too, and the
        # planner that takes over from it knows its clicks (CR18).
        unknown_clicks: set[tuple[int, tuple[str, str]]] = set()
        if way is not None and learner is not None:
            # The request was routed and carried out before, so it goes straight to the replay.
            seen, finished, replayed = self._replay(learner, way, goal, seen, steps, history, achieved, unknown_clicks)
            if replayed is not None:
                return replayed
        # In Preview and Guide a question such as "where do I turn on dark mode?" is meant to be shown, not answered.
        elif acting and not history and (direct := self._without_planning(goal, seen, steps)):
            self._learning = False
            return direct
        examples = learner.examples() if learner is not None else ""
        tried: Counter[tuple[int, str]] = Counter()
        doubted = False
        places: list[int] = []
        while len(steps) < MAX_STEPS:
            self._watch.check_running()
            situation = self._situation(goal, history, seen, finished >= FINISHED_MIN, examples)
            started = time.perf_counter()
            call = self._planner.next_action(situation)
            plan_ms = (time.perf_counter() - started) * 1000
            if call.tool == "done" and acting and steps and not doubted and finished < UNFINISHED_MAX:
                # Ask once for a second look; if the planner insists, it is probably right.
                doubted = True
                history.append("done -> NOT ACCEPTED: a part of the goal still seems to be missing")
                finished = 1.0
                continue
            if call.tool in FINAL_TOOLS:
                return self._finish(call, steps)
            name = describe_call(call, seen)
            signature = seen.signature()
            tried[signature, str(call)] += 1
            if tried[signature, str(call)] > 2 and self._mode == "preview":
                # A preview never changes the screen; choosing the same step again means nothing more is to come.
                return self._finish(Call("done", {"message": ""}), steps)
            if tried[signature, str(call)] > 2:
                return Result("fail", f"I got stuck: {name} does not help. What should I do instead?", steps)
            self._on_plan(self._telling(call, seen, len(steps) + 1))
            ocr_pw_hwnd = getattr(self._hands, "ocr_password_hwnd", None)
            started = time.perf_counter()
            if acting and name in achieved:
                outcome = Outcome("ok", "already done before; if nothing else is missing, use done")
            elif tried[signature, str(call)] == 2 and self._mode == "preview":
                outcome = Outcome("ok", ALREADY_SHOWN)
            elif tried[signature, str(call)] == 2 and steps[-1].outcome.status == "unverified":
                outcome = Outcome(
                    "unverified", "already done once; repeating it adds nothing. If nothing else is missing, use done"
                )
            elif tried[signature, str(call)] == 2 and self._mode != "guide":
                # In Guide the person may simply have missed it, or said "I'm stuck": pointing again is the help.
                outcome = Outcome("failed", "this was already tried on this screen and did not help")
            elif call.tool in CLICKS and (signature, _clicked_where(call)) in unknown_clicks:
                outcome = Outcome(
                    "unverified",
                    "the last click there may have worked even though the app did not show it; it is not sent again. "
                    "Look at what changed, or use done",
                )
            else:
                outcome = self._act(call, seen, goal)
                if learner is not None:
                    learner.saw(call, seen, outcome, interrupted=self._interrupted)
                if call.tool in CLICKS and outcome.status == "unverified":
                    unknown_clicks.add((signature, _clicked_where(call)))
                if getattr(self._hands, "newly_learned_fg", False):
                    # Just learned this control needs the foreground; allow one immediate foreground retry.
                    tried[signature, str(call)] = 0
            total_act_ms = (time.perf_counter() - started) * 1000
            react_ms = min(total_act_ms, float(getattr(self._hands, "last_react_ms", 0.0)))
            act_ms = max(0.0, total_act_ms - react_ms)
            step = Step(
                len(steps) + 1,
                call,
                outcome,
                plan_ms,
                act_ms,
                target_of(call, seen),
                self._mode,
                hear_ms=self._hear_ms if not steps else 0.0,
                react_ms=react_ms,
                password=_is_password_target(call, seen, ocr_pw_hwnd),
                background=bool(getattr(self._hands, "last_step_background", False)),
                took_foreground=bool(getattr(self._hands, "last_took_foreground", False)),
            )
            steps.append(step)
            history.append(f"{name} -> {outcome}")
            if outcome.limit:
                self._on_step(step)
                return Result("fail", f"{outcome.limit}.", steps)
            if sum(s.outcome.status == "declined" for s in steps) == MAX_DECLINED:
                self._on_step(step)
                return Result("fail", "Okay, I left it.", steps)
            if len(steps) >= MAX_REFUSED and all(s.outcome.refused for s in steps[-MAX_REFUSED:]):
                self._on_step(step)
                return Result("fail", "I keep being refused; I stopped.", steps)
            if acting and outcome.status == "ok" and call.tool in LASTING:
                achieved.add(name)
            check_started = time.perf_counter()
            observed = False
            try:
                seen = self._hands.observe(goal)
                self._notify_target(seen)
                observed = True
                # A preview leaves the screen as it was, so it cannot show progress; in Guide the planner sees the
                # person's progress itself, and the next pointer must not wait for a second model.
                finished = (
                    self._finished(goal, history, seen) if acting and outcome.status in {"ok", "unverified"} else 0.5
                )
                # Only a real check counts; the planner insisting on done (``doubted``) is not one.
                self._verified = finished >= FINISHED_MIN
            finally:
                step.check_ms = (time.perf_counter() - check_started) * 1000
                if observed:
                    self._capture_picture(step, seen)
                self._on_step(step)
            places.append(seen.signature())
            if _going_in_circles(places):
                return Result("fail", "I am going back and forth without getting further, so I stopped.", steps)
        return Result("fail", f"I stopped after {MAX_STEPS} steps without finishing.", steps)

    def _finished(self, goal: str, history: list[str], seen: Snapshot) -> float:
        """Ask the decision model whether the goal is reached; 0.5 means no opinion."""
        if self._decider is None:
            return 0.5
        try:
            window_lines, element_lines, _choices = self._shown(seen)
            return self._decider.finished(goal, history[-HISTORY:], window_lines[:8], element_lines)
        except DeciderError as exc:
            log.warning("no opinion on progress: %s", exc)
            return 0.5

    def _act(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        self._interrupted = False
        try:
            return self._hands.perform(call, seen, goal)
        except Interrupted:
            self._interrupted = True
            # The user took over. Wait until they pause, then plan again from what is on the screen now.
            self._watch.wait_idle(RESUME_AFTER_S)
            if hasattr(self._hands, "reset_bg_since"):
                self._hands.reset_bg_since()
            return Outcome("unverified", "interrupted by the user; check the current state before going on")

    def _replay(
        self,
        learner: Learner,
        way: Way,
        goal: str,
        seen: Snapshot,
        steps: list[Step],
        history: list[str],
        achieved: set[str],
        unknown_clicks: set[tuple[int, tuple[str, str]]],
    ) -> tuple[Snapshot, float, Result | None]:
        """Repeat ``way`` step by step without the planner (CR18).

        Every step goes through the hands as usual, so the policy judges it; a step that would need a strict question
        is not sent at all. At the first control that is missing, or a step that does not work, the planner takes over
        from there, told in ``history`` what was done. So it does for a text to be chosen now (a slot), and before a
        click on a spot whose last click had an unknown effect on the same screen (CR22), which ``unknown_clicks``
        collects. The finish check runs after the last step.

        Returns:
            The screen now, the finish check's opinion, and the result if the request ended here.
        """
        for number, stored in enumerate(way.steps, 1):
            self._watch.check_running()
            call = refind(stored, seen)
            if call is None and awaits_text(stored, seen):
                # The field is there; only the words were not the user's, so the planner chooses them now.
                where = f'{stored.type} "{clean(stored.name, 48)}"'
                self._hand_over(
                    learner, way, number, f"the text to write in {where} is to be chosen now", history, missed=False
                )
                return seen, 0.0, None
            if call is None:
                self._hand_over(learner, way, number, f"{stored.describe()} is not on the screen any more", history)
                return seen, 0.0, None
            signature = seen.signature()
            if call.tool in CLICKS and (signature, _clicked_where(call)) in unknown_clicks:
                self._hand_over(
                    learner,
                    way,
                    number,
                    "the last click there may have worked even though the app did not show it, so it is not sent again",
                    history,
                    missed=False,
                )
                return seen, 0.0, None
            name = describe_call(call, seen)
            self._on_plan(progress(call, seen))
            ocr_pw_hwnd = getattr(self._hands, "ocr_password_hwnd", None)
            started = time.perf_counter()
            try:
                with learner.replaying():
                    outcome = self._act(call, seen, goal)
            except NeedsStrictQuestionError:
                # Nothing was sent and nothing was shown; the planner chooses this step live, and then it is asked.
                self._hand_over(learner, way, number, "it needs the user's answer to a question", history)
                return seen, 0.0, None
            total_act_ms = (time.perf_counter() - started) * 1000
            react_ms = min(total_act_ms, float(getattr(self._hands, "last_react_ms", 0.0)))
            step = Step(
                len(steps) + 1,
                call,
                outcome,
                0.0,
                max(0.0, total_act_ms - react_ms),
                target_of(call, seen),
                self._mode,
                hear_ms=self._hear_ms if not steps else 0.0,
                react_ms=react_ms,
                password=_is_password_target(call, seen, ocr_pw_hwnd),
                background=bool(getattr(self._hands, "last_step_background", False)),
                took_foreground=bool(getattr(self._hands, "last_took_foreground", False)),
                replayed=True,
            )
            steps.append(step)
            history.append(f"{name} -> {outcome}")
            interrupted = self._interrupted
            learner.saw(call, seen, outcome, interrupted=interrupted)
            if call.tool in CLICKS and outcome.status == "unverified":
                unknown_clicks.add((signature, _clicked_where(call)))
            if outcome.limit:
                # The scope, not the way, stopped it; "forget how you did that" must still reach the way.
                learner.handed_over(way, number, "outside the scope")
                self._on_step(step)
                return seen, 0.0, Result("fail", f"{outcome.limit}.", steps)
            if outcome.status == "ok" and call.tool in LASTING:
                achieved.add(name)
            check_started = time.perf_counter()
            observed = False
            try:
                seen = self._hands.observe(goal)
                self._notify_target(seen)
                observed = True
            finally:
                step.check_ms = (time.perf_counter() - check_started) * 1000
                if observed:
                    self._capture_picture(step, seen)
                self._on_step(step)
            if interrupted:
                # The person's own steps are not the way's fault, so the way is not counted as missed.
                self._hand_over(learner, way, number, "the user took over", history, missed=False)
                return seen, 0.0, None
            if outcome.status not in {"ok", "unverified"}:
                self._hand_over(learner, way, number, "it did not work this time", history)
                return seen, 0.0, None
        finished = self._finished(goal, history, seen)
        self._verified = finished >= FINISHED_MIN
        if self._verified:
            learner.replayed(way)
            notes = [s.outcome.note for s in steps if s.outcome.note]
            return seen, finished, Result("done", " ".join([REPLAYED, *notes]), steps)
        if finished < UNFINISHED_MAX:
            learner.check_failed(way)
            history.append(
                "(the way that worked before was repeated but did not reach the goal this time; "
                "look at the screen and go on)"
            )
        else:
            learner.missed(way, len(way.steps), "the finish check was not sure")
            history.append("(the way that worked before was repeated; check whether the goal is reached, or go on)")
        return seen, finished, None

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
        self, goal: str, history: list[str], seen: Snapshot, seems_finished: bool, examples: str = ""
    ) -> Situation:
        names = [seen.layout.name_of(m) for m in seen.layout.monitors]
        main = seen.layout.name_of(seen.layout.main)
        screens = [f"{n} (laptop screen, has the taskbar)" if n == main and len(names) > 1 else n for n in names]
        usable = seen.reachable()
        window_lines, element_lines, choices = self._shown(seen)
        lines = window_lines, element_lines
        if self._background and self._mode == "act":
            learned = getattr(self._hands, "learned_foreground", None)
            annotated: list[str] = []
            by_key = {e.key(): e for e in usable}
            for line in lines[1]:
                matched = next((e for key, e in by_key.items() if line.startswith(key)), None)
                if matched is not None:
                    _, tag = bg.element_background_capable(matched, seen.active, learned=learned)
                    annotated.append(f"{line} [{tag}]")
                else:
                    annotated.append(line)
            lines = (lines[0], annotated)
        tip = tip_for(seen.active.exe, self._own_tips) if seen.active else ""
        note = {"preview": PREVIEW_NOTE, "guide": GUIDE_NOTE}.get(
            self._mode, bg.BACKGROUND_NOTE if self._background else ""
        )
        excluded = frozenset({"hold", "repeat"}) if self._hidden is not None else frozenset()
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
        )

    def _shown(self, seen: Snapshot) -> tuple[list[str], list[str], Choices]:
        """Return the window lines, the element lines and the choices that the planner and the decider may see.

        For another agent's goal (CR11) the windows that ``hidden`` names are left out, with the controls of such a
        window in front, as :func:`openskydive.mcp_host.view_of` leaves them out of what the agent sees itself. The
        numbers stay those of ``seen``, so every action is validated and carried out on the full snapshot.
        """
        choices = choices_for(seen, background=self._background)
        window_lines, element_lines = seen.window_lines(), seen.element_lines()
        hidden = self._hidden
        if hidden is None:
            return window_lines, element_lines, choices
        shown = {i for i, w in enumerate(seen.windows, 1) if not hidden(w)}
        window_lines = [line for i, line in enumerate(window_lines, 1) if i in shown]
        windows = {key: n for key, n in choices.windows.items() if n in shown}
        if seen.active is not None and hidden(seen.active):
            note = f"({HIDDEN_FRONT}; switch_window to a listed window)"
            return window_lines, [note], Choices(windows=windows, screens=choices.screens)
        return window_lines, element_lines, replace(choices, windows=windows)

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

    def _quickly(self, goal: str, seen: Snapshot, steps: list[Step]) -> Result | None:
        """Carry out a plain everyday command at once; ``None`` means that it is none, or that it did not work."""
        found = quick_call(goal, seen, self._hands.is_app, self._recent)
        if found is None:
            return None
        call, message, plan_if_failed = found
        if call.tool in FINAL_TOOLS:
            return self._finish(call, steps)
        self._on_plan(self._telling(call, seen, 1))
        ocr_pw_hwnd = getattr(self._hands, "ocr_password_hwnd", None)
        started = time.perf_counter()
        outcome = self._act(call, seen, goal)
        total_act_ms = (time.perf_counter() - started) * 1000
        react_ms = min(total_act_ms, float(getattr(self._hands, "last_react_ms", 0.0)))
        act_ms = max(0.0, total_act_ms - react_ms)
        step = Step(
            1,
            call,
            outcome,
            0.0,
            act_ms,
            target_of(call, seen),
            self._mode,
            hear_ms=self._hear_ms,
            react_ms=react_ms,
            password=_is_password_target(call, seen, ocr_pw_hwnd),
            background=bool(getattr(self._hands, "last_step_background", False)),
            took_foreground=bool(getattr(self._hands, "last_took_foreground", False)),
        )
        if getattr(self._hands, "history_pictures_on", False):
            check_started = time.perf_counter()
            after = self._hands.observe(goal)
            step.check_ms = (time.perf_counter() - check_started) * 1000
            self._capture_picture(step, after)
        self._on_step(step)
        if outcome.limit:
            # Another way would only run into the same limit, which only the user can lift.
            steps.append(step)
            return Result("fail", f"{outcome.limit}.", steps)
        if outcome.status == "failed" and plan_if_failed:
            # The planner sees the whole screen and may know another way, so it starts afresh.
            return None
        if outcome.status in {"ok", "unverified"} and call.tool in REPEATABLE and self._mode == "act":
            # "Again" must never carry out for real what a preview or a pointer only showed.
            self._recent.did(call)
        steps.append(step)
        return self._finish(Call("done", {"message": message}), steps)

    def _without_planning(self, goal: str, seen: Snapshot, steps: list[Step]) -> Result | None:
        """Answer questions that need no action on the computer; ``None`` means plan normally."""
        if self._decider is None:
            return None
        try:
            shown = [w for w in seen.windows if self._hidden is None or not self._hidden(w)]
            route: Choice = self._decider.route(goal, [clean(w.title) for w in shown[:8]])
        except DeciderError as exc:
            log.warning("no routing: %s", exc)
            return None
        log.info("route %s %.2f", route.option, route.probability)
        if route.option == "answer" and route.probability >= ANSWER_MIN:
            return Result("done", self._planner.answer(goal), steps)
        if route.option == "look" and route.probability >= LOOK_MIN:
            call = Call("look", {"question": goal})
            started = time.perf_counter()
            outcome = self._hands.perform(call, seen, goal)
            step = Step(
                1,
                call,
                outcome,
                0.0,
                (time.perf_counter() - started) * 1000,
                hear_ms=self._hear_ms,
            )
            steps.append(step)
            self._on_step(step)
            if outcome.status == "ok":
                return Result("done", outcome.text.strip('"'), steps)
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
            return Result("fail", "Okay, I left it.", steps)
        if last is not None and last.outcome.status == "failed":
            return Result("fail", f"The last step did not work: {last.outcome.text}.", steps)
        if last is not None and last.outcome.status == "unverified":
            return Result("done", f"{message.rstrip('. ')}. I could not check the last step.", steps)
        return Result("done", message, steps)


def choices_for(seen: Snapshot, *, background: bool = False) -> Choices:
    """Return what an action may use on ``seen``: its elements, the fields among them, its windows and screens.

    The planner and agents over MCP (CR11) both choose from this, so both are validated alike. In ``background`` mode
    a slider that can be set without the mouse takes a value like a field (CR17).
    """
    usable = seen.reachable()
    program = seen.active.exe.casefold() if seen.active else ""
    # A calculator takes sums through any element, and File Explorer takes a new name on the file itself.
    extra = {"calculatorapp.exe": {"Text", "Button"}, "explorer.exe": {"ListItem", "DataItem"}}.get(program, set())
    return Choices(
        elements={e.key(): e.id for e in usable},
        fields={
            e.key(): e.id
            for e in usable
            if e.takes_text
            or (not e.ocr and e.type in extra)
            or (background and not e.ocr and "RangeValue" in e.patterns and "RangeReadOnly" not in e.patterns)
        },
        secret_fields={e.key(): e.id for e in usable if is_secret_field(e)},
        windows=seen.window_keys(),
        screens=[seen.layout.name_of(m) for m in seen.layout.monitors],
    )


def _going_in_circles(places: list[int]) -> bool:
    """Return whether the last six screens were only two different ones, alternating."""
    last = places[-6:]
    return len(last) == 6 and len(set(last)) == 2 and all(a != b for a, b in zip(last, last[1:], strict=False))
