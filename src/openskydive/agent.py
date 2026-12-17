"""The task loop: observe, plan one action, carry it out, remember what happened, until done or stuck."""

from __future__ import annotations

import logging
import time
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol

from openskydive.decider import Choice, Decider, DeciderError
from openskydive.desktop import Outcome
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.planner import Planner, PlannerError, Situation, clock
from openskydive.quick import quick_call
from openskydive.recent import Recent
from openskydive.state import Snapshot, clean
from openskydive.tips import tip_for
from openskydive.tools import FINAL_TOOLS, Call, Choices

log = logging.getLogger(__name__)

MAX_STEPS = 20
HISTORY = 6
MAX_FOUND = 3000
# One "no" leaves room for another way; being asked a third time would only annoy.
MAX_DECLINED = 2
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


def _target(call: Call, seen: Snapshot) -> tuple[str, str]:
    element = seen.element(call.args["element"]) if "element" in call.args else None
    return (element.type, element.name) if element else ("", "")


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
        "press": lambda: f"Pressing {clean(args['keys'], 30)}",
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
        """
        self._planner, self._hands, self._watch, self._decider = planner, hands, watch, decider
        self._on_step = on_step or (lambda _step: None)
        self._on_plan = on_plan or (lambda _text: None)
        self._own_tips = own_tips or {}
        self._memory = memory or (lambda: "")
        # The prompt must stay within the model's context together with a full list of elements.
        self._found = found[:MAX_FOUND]
        self._recent = recent or Recent()

    def run(self, goal: str) -> Result:
        """Work on ``goal`` until it is done, needs the user, fails or is stopped."""
        steps: list[Step] = []
        try:
            return self._run(goal, steps)
        except Stopped:
            return Result("stopped", "Stopped.", steps)
        except GuardDead as exc:
            return Result("fail", f"I had to stop: {exc}.", steps)
        except PlannerError as exc:
            return Result("fail", f"I had to stop: {exc}.", steps)

    def _run(self, goal: str, steps: list[Step]) -> Result:
        seen = self._hands.observe(goal)
        if quick := self._quickly(goal, seen, steps):
            return quick
        if direct := self._without_planning(goal, seen, steps):
            return direct
        history: list[str] = []
        tried: Counter[tuple[int, str]] = Counter()
        achieved: set[str] = set()
        doubted = False
        finished = 0.0
        places: list[int] = []
        while len(steps) < MAX_STEPS:
            self._watch.check_running()
            situation = self._situation(goal, history, seen, finished >= FINISHED_MIN)
            started = time.perf_counter()
            call = self._planner.next_action(situation)
            plan_ms = (time.perf_counter() - started) * 1000
            if call.tool == "done" and steps and not doubted and finished < UNFINISHED_MAX:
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
            if tried[signature, str(call)] > 2:
                return Result("fail", f"I got stuck: {name} does not help. What should I do instead?", steps)
            self._on_plan(progress(call, seen))
            started = time.perf_counter()
            if name in achieved:
                outcome = Outcome("ok", "already done before; if nothing else is missing, use done")
            elif tried[signature, str(call)] == 2 and steps[-1].outcome.status == "unverified":
                outcome = Outcome(
                    "unverified", "already done once; repeating it adds nothing. If nothing else is missing, use done"
                )
            elif tried[signature, str(call)] == 2:
                outcome = Outcome("failed", "this was already tried on this screen and did not help")
            else:
                outcome = self._act(call, seen, goal)
            step = Step(
                len(steps) + 1, call, outcome, plan_ms, (time.perf_counter() - started) * 1000, _target(call, seen)
            )
            steps.append(step)
            self._on_step(step)
            history.append(f"{name} -> {outcome}")
            if sum(s.outcome.status == "declined" for s in steps) == MAX_DECLINED:
                return Result("fail", "Okay, I left it.", steps)
            if outcome.status == "ok" and call.tool in LASTING:
                achieved.add(name)
            seen = self._hands.observe(goal)
            finished = self._finished(goal, history, seen) if outcome.status in {"ok", "unverified"} else 0.5
            places.append(seen.signature())
            if _going_in_circles(places):
                return Result("fail", "I am going back and forth without getting further, so I stopped.", steps)
        return Result("fail", f"I stopped after {MAX_STEPS} steps without finishing.", steps)

    def _finished(self, goal: str, history: list[str], seen: Snapshot) -> float:
        """Ask the decision model whether the goal is reached; 0.5 means no opinion."""
        if self._decider is None:
            return 0.5
        try:
            return self._decider.finished(goal, history[-HISTORY:], seen.window_lines()[:8], seen.element_lines())
        except DeciderError as exc:
            log.warning("no opinion on progress: %s", exc)
            return 0.5

    def _act(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        try:
            return self._hands.perform(call, seen, goal)
        except Interrupted:
            # The user took over. Wait until they pause, then plan again from what is on the screen now.
            self._watch.wait_idle(RESUME_AFTER_S)
            return Outcome("unverified", "interrupted by the user; check the current state before going on")

    def _situation(self, goal: str, history: list[str], seen: Snapshot, seems_finished: bool) -> Situation:
        names = [seen.layout.name_of(m) for m in seen.layout.monitors]
        main = seen.layout.name_of(seen.layout.main)
        screens = [f"{n} (laptop screen, has the taskbar)" if n == main and len(names) > 1 else n for n in names]
        usable = seen.reachable()
        program = seen.active.exe.casefold() if seen.active else ""
        # A calculator takes sums through any element, and File Explorer takes a new name on the file itself.
        extra = {"calculatorapp.exe": {"Text", "Button"}, "explorer.exe": {"ListItem", "DataItem"}}.get(program, set())
        choices = Choices(
            elements={e.key(): e.id for e in usable},
            fields={e.key(): e.id for e in usable if e.takes_text or e.type in extra},
            windows=seen.window_keys(),
            screens=names,
        )
        lines = seen.window_lines(), seen.element_lines()
        tip = tip_for(seen.active.exe, self._own_tips) if seen.active else ""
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
        )

    def _quickly(self, goal: str, seen: Snapshot, steps: list[Step]) -> Result | None:
        """Carry out a plain everyday command at once; ``None`` means that it is none, or that it did not work."""
        found = quick_call(goal, seen, self._hands.is_app, self._recent)
        if found is None:
            return None
        call, message, plan_if_failed = found
        if call.tool in FINAL_TOOLS:
            return self._finish(call, steps)
        self._on_plan(progress(call, seen))
        started = time.perf_counter()
        outcome = self._act(call, seen, goal)
        step = Step(1, call, outcome, 0.0, (time.perf_counter() - started) * 1000, _target(call, seen))
        self._on_step(step)
        if outcome.status == "failed" and plan_if_failed:
            # The planner sees the whole screen and may know another way, so it starts afresh.
            return None
        if outcome.status in {"ok", "unverified"} and call.tool in REPEATABLE:
            self._recent.did(call)
        steps.append(step)
        return self._finish(Call("done", {"message": message}), steps)

    def _without_planning(self, goal: str, seen: Snapshot, steps: list[Step]) -> Result | None:
        """Answer questions that need no action on the computer; ``None`` means plan normally."""
        if self._decider is None:
            return None
        try:
            route: Choice = self._decider.route(goal, [clean(w.title) for w in seen.windows[:8]])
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
            step = Step(1, call, outcome, 0.0, (time.perf_counter() - started) * 1000)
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


def _going_in_circles(places: list[int]) -> bool:
    """Return whether the last six screens were only two different ones, alternating."""
    last = places[-6:]
    return len(last) == 6 and len(set(last)) == 2 and all(a != b for a, b in zip(last, last[1:], strict=False))
