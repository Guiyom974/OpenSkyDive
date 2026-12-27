"""Bounded repeat loops, held-key fast paths, and "one agreement per loop" approval reuse (CR23).

Every round of a repeat re-finds its target by name on a fresh snapshot and is judged live by the policy. Ordinary
(non-strict, non-lasting) confirmations approved on the first round cover later rounds of the same action on the exact
same target in the same window; strict (sending/outward) and lasting (deleting/destructive) confirmations always ask
on every single round. Hard limits: at most 500 rounds or 2 hours, Esc twice stops, and user input pauses as usual.
"""

from __future__ import annotations

import logging
import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, Protocol

from openskydive.background import FOREGROUND_QUESTION
from openskydive.desktop import NO_ANSWER, Interface, Outcome, Question
from openskydive.geometry import Point, Rect
from openskydive.guard import Interrupted
from openskydive.inputs import MAX_HOLD_S, MIN_HOLD_S
from openskydive.keys import UnknownKeyError, parse, parse_hold
from openskydive.language import fold
from openskydive.ocr import text_contains, words_match
from openskydive.state import ACTIONABLE, Element, Snapshot, clean, word_list
from openskydive.tools import Call

log = logging.getLogger(__name__)

MAX_ROUNDS = 500
MAX_SECONDS = 2 * 3600.0
DEFAULT_INTERVAL_S = 0.5
SLEEP_SLICE_S = 0.05
RESUME_AFTER_S = 1.5

RepeatAction = Literal["click", "press", "scroll"]
StopKind = Literal["gone", "text", "count", "time"]
RepeatEnd = Literal["condition", "gone", "count", "time", "declined", "refused", "failed", "stopped", "limit", "review"]

_NUMBER_WORDS: dict[str, int] = {
    "a": 1,
    "an": 1,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
    "hundred": 100,
}
_UNIT_SECONDS = {
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
}
_UNIT_WORD = r"(?:seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)"
_NUM_TOKEN = rf"(?:\d+(?:\.\d+)?|[a-z]+(?:[- ](?!{_UNIT_WORD}\b)[a-z]+)?)"
_HOLD_RE = re.compile(
    rf"^(?:(?:please|can you|could you|ok|okay)\s+)*hold(?:\s+down(?!\s+(?:arrow|key)\b))?\s+(?P<keys>.+?)\s+for\s+"
    rf"(?P<amount>{_NUM_TOKEN})\s*(?P<unit>seconds?|secs?|s)\s*[.!?]*$",
    re.IGNORECASE,
)
_AT_MOST_RE = re.compile(
    rf"[ ,;]+(?:at most|up to|max(?:imum)?|no more than)\s+(?P<count>{_NUM_TOKEN})\s+times?\s*$",
    re.IGNORECASE,
)
_FOR_TIME_RE = re.compile(
    rf"[ ,;]+for\s+(?:the\s+next\s+)?(?P<amount>{_NUM_TOKEN})\s*"
    rf"(?P<unit>seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\s*$",
    re.IGNORECASE,
)
_UNTIL_TEXT_RE = re.compile(
    r"\s+until\s+(?:(?:the|this|that)\s+)?(?:page|window|screen|tab|app|it)\s+"
    r"(?:says|shows|displays|reads|contains)\s+(?P<text>.+)$",
    re.IGNORECASE,
)
_UNTIL_GONE_RE = re.compile(
    r"\s+until\s+(?:(?P<gone_target>.+?)\s+)?(?:disappears?|is\s+gone|goes\s+away|vanishes?|"
    r"no\s+longer\s+(?:appears?|shows?|exists?))$",
    re.IGNORECASE,
)
_GONE_PRONOUNS = frozenset({"it", "that", "this", "the button", "the control", "button", "control"})
_KEEP_CLICK_RE = re.compile(
    r"^(?:(?:please|can you|could you|ok|okay)\s+)*(?:keep\s+)?(?P<kind>double[- ]|right[- ])?click(?:ing)?\s+"
    r"(?:on\s+)?(?:the\s+)?(?P<target>.+?)(?:\s+button)?$",
    re.IGNORECASE,
)
_KEEP_PRESS_RE = re.compile(
    r"^(?:(?:please|can you|could you|ok|okay)\s+)*(?:keep\s+)?press(?:ing)?\s+"
    r"(?:the\s+)?(?P<target>.+?)(?:\s+key)?$",
    re.IGNORECASE,
)
_KEEP_SCROLL_RE = re.compile(
    r"^(?:(?:please|can you|could you|ok|okay)\s+)*(?:keep\s+)?scroll(?:ing)?\s+"
    r"(?P<target>up|down|top|bottom)$",
    re.IGNORECASE,
)
_COUNT_SUFFIX_RE = re.compile(rf"^(?P<body>.+?)\s+(?P<count>{_NUM_TOKEN})\s+times$", re.IGNORECASE)


@dataclass(frozen=True)
class HoldSpec:
    """Parsed request to hold a key, modifier or chord down for a bounded duration."""

    keys: str
    seconds: float


@dataclass(frozen=True)
class StopCondition:
    """When a bounded repeat loop stops."""

    kind: StopKind
    target: str = ""
    max_rounds: int = MAX_ROUNDS
    max_seconds: float = MAX_SECONDS


@dataclass(frozen=True)
class RepeatSpec:
    """One repeated action together with its stop condition and safety limits."""

    action: RepeatAction
    target: str
    stop: StopCondition
    interval_s: float = DEFAULT_INTERVAL_S
    click_kind: Literal["left", "double", "right"] = "left"


@dataclass(frozen=True)
class RepeatResult:
    """Summary returned when a repeat loop ends."""

    rounds: int
    reason: RepeatEnd
    message: str


class RepeatHands(Protocol):
    """Subset of :class:`openskydive.desktop.Desktop` used by :class:`RepeatRunner`; tests replace it."""

    def observe(self, goal: str) -> Snapshot:
        """Read the current desktop state."""

    def perform(self, call: Call, seen: Snapshot, goal: str) -> Outcome:
        """Carry out one action under live policy checks."""


class RepeatWatch(Protocol):
    """Subset of :class:`openskydive.guard.Guard` used by :class:`RepeatRunner`."""

    def check_running(self) -> None:
        """Raise :class:`Stopped` or :class:`GuardDead` when the loop must stop."""

    def wait_idle(self, quiet: float = ..., on_wait: Callable[[], None] | None = ...) -> float:
        """Wait until the user leaves mouse and keyboard alone."""


def parse_number(text: str) -> float | None:
    """Parse a positive digit string or simple English number words (up to 100)."""
    cleaned = text.strip().casefold()
    if not cleaned:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", cleaned):
        value = float(cleaned)
        return value if math.isfinite(value) and value > 0 else None
    tokens = [part for part in re.split(r"[- ]+", cleaned) if part]
    if not tokens or any(tok not in _NUMBER_WORDS for tok in tokens):
        return None
    if len(tokens) == 1:
        return float(_NUMBER_WORDS[tokens[0]])
    if len(tokens) == 2 and _NUMBER_WORDS[tokens[0]] >= 20 and 1 <= _NUMBER_WORDS[tokens[1]] <= 9:
        return float(_NUMBER_WORDS[tokens[0]] + _NUMBER_WORDS[tokens[1]])
    return None


def parse_seconds(amount_text: str, unit: str) -> float | None:
    """Convert a spoken duration and unit into seconds."""
    amount = parse_number(amount_text)
    factor = _UNIT_SECONDS.get(unit.casefold())
    if amount is None or factor is None:
        return None
    return amount * factor


def _normalise_key_name(raw: str) -> str:
    cleaned = " ".join(raw.strip().casefold().split())
    cleaned = cleaned.replace(" key", "").strip()
    return re.sub(r"\s+arrow$", "", cleaned).strip()


def understand_hold(request: str) -> HoldSpec | None:
    """Parse a spoken command like ``"hold W for two seconds"``.

    Returns ``None`` if the request is not a hold command.

    Raises:
        ValueError: if it clearly asks to hold a key for a duration outside 0.1..10 seconds.
    """
    stripped = request.strip()
    match = _HOLD_RE.fullmatch(stripped)
    if match is None:
        return None
    seconds = parse_seconds(match["amount"], match["unit"])
    if seconds is None:
        return None
    raw_keys = _normalise_key_name(match["keys"])
    try:
        chord = parse_hold(raw_keys)
    except UnknownKeyError:
        return None
    if not MIN_HOLD_S <= seconds <= MAX_HOLD_S:
        raise ValueError(f"I can only hold a key between {MIN_HOLD_S:g} and {MAX_HOLD_S:g} seconds.")
    return HoldSpec(str(chord), seconds)


def _strip_quotes(text: str) -> str:
    return text.strip().strip("\"'“”‘’").strip()


def _extract_limits(text: str) -> tuple[str, int | None, float | None]:
    max_rounds: int | None = None
    max_seconds: float | None = None
    body = text.strip().rstrip(".!? ")
    while True:
        if m := _AT_MOST_RE.search(body):
            value = parse_number(m["count"])
            if value is not None:
                max_rounds = min(MAX_ROUNDS, max(1, int(value)))
                body = body[: m.start()].strip()
                continue
        if m := _FOR_TIME_RE.search(body):
            seconds = parse_seconds(m["amount"], m["unit"])
            if seconds is not None:
                max_seconds = min(MAX_SECONDS, max(0.1, seconds))
                body = body[: m.start()].strip()
                continue
        break
    return body, max_rounds, max_seconds


def understand_repeat(request: str) -> RepeatSpec | None:
    """Parse bounded repeat fast paths such as ``"keep clicking Load more until it disappears"``.

    Returns ``None`` when the request does not match a repeat command.
    """
    cleaned = " ".join(request.strip().split())
    if not cleaned:
        return None
    body, max_rounds, max_seconds = _extract_limits(cleaned)
    had_explicit_limit = max_rounds is not None or max_seconds is not None

    stop_kind: StopKind | None = None
    stop_target = ""
    if m := _UNTIL_TEXT_RE.search(body):
        stop_kind = "text"
        stop_target = _strip_quotes(m["text"])
        body = body[: m.start()].strip()
    elif m := _UNTIL_GONE_RE.search(body):
        stop_kind = "gone"
        raw_gone = _strip_quotes(m["gone_target"] or "")
        raw_gone = re.sub(r"^the\s+", "", raw_gone, flags=re.IGNORECASE)
        raw_gone = re.sub(r"\s+(?:button|control)$", "", raw_gone, flags=re.IGNORECASE)
        raw_gone = _strip_quotes(raw_gone)
        if raw_gone and " ".join(raw_gone.casefold().split()) not in _GONE_PRONOUNS:
            stop_target = raw_gone
        body = body[: m.start()].strip()
    elif m := _COUNT_SUFFIX_RE.fullmatch(body):
        count = parse_number(m["count"])
        if count is not None:
            stop_kind = "count"
            max_rounds = min(MAX_ROUNDS, max(1, int(count)))
            body = m["body"].strip()
    elif max_seconds is not None:
        stop_kind = "time"
    elif max_rounds is not None:
        stop_kind = "count"

    if stop_kind is None and not had_explicit_limit:
        return None

    cap_rounds = max_rounds if max_rounds is not None else MAX_ROUNDS
    cap_seconds = max_seconds if max_seconds is not None else MAX_SECONDS
    is_keep = body.casefold().startswith(("keep ", "please keep "))

    if m := _KEEP_CLICK_RE.fullmatch(body):
        if stop_kind == "count" and not is_keep and max_rounds is None:
            return None
        target = _strip_quotes(m["target"])
        if not target:
            return None
        raw_kind = (m["kind"] or "").strip("- ").casefold()
        click_kind: Literal["left", "double", "right"] = (
            "double" if raw_kind == "double" else "right" if raw_kind == "right" else "left"
        )
        return RepeatSpec(
            "click",
            target,
            StopCondition(stop_kind or "count", stop_target, cap_rounds, cap_seconds),
            click_kind=click_kind,
        )
    if m := _KEEP_PRESS_RE.fullmatch(body):
        if not is_keep and stop_kind not in {"text", "gone", "count", "time"}:
            return None
        target = _strip_quotes(m["target"])
        if not target:
            return None
        return RepeatSpec(
            "press",
            target,
            StopCondition(stop_kind or "count", stop_target, cap_rounds, cap_seconds),
        )
    if m := _KEEP_SCROLL_RE.fullmatch(body):
        return RepeatSpec(
            "scroll",
            m["target"].casefold(),
            StopCondition(stop_kind or "count", stop_target, cap_rounds, cap_seconds),
        )
    return None


def normalise_control_name(name: str) -> list[str]:
    """Normalise a control name identically to :func:`find_target` for exact drift checks."""
    base = re.sub(r"\s*\([^()]*\)\s*$|\t.*$", "", name) or name
    return word_list(fold(base))


def find_target(name: str, seen: Snapshot) -> Element | None:
    """Re-find a visible control matching ``name`` in ``seen`` without reusing stale element ids."""
    wanted = word_list(fold(name))
    if not wanted:
        return None
    usable = [
        e
        for e in seen.reachable()
        if ((e.type in ACTIONABLE and e.type != "Document") or e.ocr)
        and not e.offscreen
        and not e.password
        and e.name.strip()
    ]

    exact = [e for e in usable if normalise_control_name(e.name) == wanted]
    if exact:
        first = exact[0]
        if any(
            first.rect.area > 0 and other.rect.area > 0 and first.rect.intersect(other.rect).area == 0
            for other in exact[1:]
        ):
            return None
        return first
    fuzzy = [e for e in usable if e.ocr and words_match(wanted, normalise_control_name(e.name), allow_fuzzy=True)]
    if fuzzy:
        first = fuzzy[0]
        if any(
            first.rect.area > 0 and other.rect.area > 0 and first.rect.intersect(other.rect).area == 0
            for other in fuzzy[1:]
        ):
            return None
        return first
    return None


def _snapshot_text(seen: Snapshot) -> str:
    """Collect visible text from window title and elements for stop-condition checks."""
    parts = [seen.active.title] if seen.active else []
    for el in seen.elements:
        if el.offscreen or el.password:
            continue
        if el.name.strip():
            parts.append(el.name)
        if el.value.strip():
            parts.append(el.value)
    return "\n".join(parts)


class LoopApprover:
    """Wraps an :class:`Interface` to grant "one agreement per loop" for ordinary confirmations only (CR23).

    Strict (``question.strict``), destructive/lasting (``question.lasting``), and foreground-handoff confirmations are
    NEVER reused and always ask the user again on every round. Ordinary approvals apply only to the exact same
    ``(action, target, hwnd, window_title, question.text, question.why)`` tuple seen on the first round of this loop.
    """

    def __init__(self, inner: Interface) -> None:
        self._inner = inner
        self._current: tuple[str, str, int, str] | None = None
        self._granted: set[tuple[str, str, int, str, str, str]] = set()
        self.highlight = inner.highlight
        self.waiting = inner.waiting
        self.resumed = inner.resumed
        self.annotate = inner.annotate
        self.clear_annotations = inner.clear_annotations
        self.show_numbers = inner.show_numbers
        self.point = inner.point

    def begin_round(self, action: str, target: str, hwnd: int, window_title: str = "") -> None:
        """Identify the exact action, target name, window handle and title for the upcoming round."""
        self._current = (
            action,
            " ".join(fold(target).casefold().split()),
            hwnd,
            " ".join(fold(window_title).casefold().split()),
        )

    def confirm(self, question: Question) -> bool:
        """Ask the user, reusing a prior yes only for a matching ordinary (non-strict, non-lasting) round."""
        if question.strict or question.lasting or question.text == FOREGROUND_QUESTION:
            return self._inner.confirm(question)
        key = (*self._current, question.text, question.why) if self._current is not None else None
        if key is not None and key in self._granted:
            return True
        approved = self._inner.confirm(question)
        if approved and key is not None:
            self._granted.add(key)
        return approved

    def show_rect(self, rect: Rect) -> None:
        """Pass-through helper unused directly; keeps type parity."""
        _ = rect

    def show_point(self, point: Point) -> None:
        """Pass-through helper unused directly; keeps type parity."""
        _ = point


def _plural(count: int, word: str = "round") -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


class RepeatRunner:
    """Executes a :class:`RepeatSpec` round by round under live policy and guard checks (CR23)."""

    def __init__(
        self,
        hands: RepeatHands,
        watch: RepeatWatch,
        interface: Interface,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        on_round: Callable[[int, Call, Outcome], None] | None = None,
    ) -> None:
        self._hands = hands
        self._watch = watch
        self._approver = interface if isinstance(interface, LoopApprover) else LoopApprover(interface)
        self._clock = clock
        self._sleep = sleep
        self._on_round = on_round

    @property
    def approver(self) -> LoopApprover:
        """Return the loop-scoped :class:`LoopApprover` to attach to the hands' policy layer."""
        return self._approver

    def _build_call(self, spec: RepeatSpec, seen: Snapshot) -> tuple[Call | None, str]:
        if spec.action == "click":
            target = find_target(spec.target, seen)
            if target is None:
                return None, ""
            return Call("click", {"element": target.id, "kind": spec.click_kind}), target.name
        if spec.action == "scroll":
            direction = spec.target if spec.target in {"up", "down", "top", "bottom"} else "down"
            return Call("scroll", {"direction": direction}), direction
        # "press" may name a key/chord directly ("space", "right") OR a control name ("Next") to re-find and click.
        try:
            chord = parse(spec.target)
            return Call("press", {"keys": str(chord)}), str(chord)
        except UnknownKeyError:
            target = find_target(spec.target, seen)
            if target is None:
                return None, ""
            return Call("click", {"element": target.id, "kind": "left"}), target.name

    def _wait_interval(self, interval_s: float) -> None:
        if interval_s <= 0:
            return
        deadline = self._clock() + interval_s
        while True:
            self._watch.check_running()
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            self._sleep(min(SLEEP_SLICE_S, remaining))

    def run(self, spec: RepeatSpec, goal: str) -> RepeatResult:
        """Run ``spec`` until its stop condition fires, a hard limit is reached, or it is stopped/refused."""
        max_rounds = min(MAX_ROUNDS, max(1, spec.stop.max_rounds))
        max_seconds = min(MAX_SECONDS, max(0.1, spec.stop.max_seconds))
        deadline = self._clock() + max_seconds
        rounds = 0

        from openskydive.guard import GuardDead, Stopped

        while True:
            try:
                self._watch.check_running()
            except Stopped:
                return RepeatResult(rounds, "stopped", f"Stopped after {_plural(rounds)}.")
            except GuardDead as exc:
                return RepeatResult(rounds, "failed", f"Stopped after {_plural(rounds)}: {exc}.")

            if rounds >= max_rounds:
                return RepeatResult(
                    rounds,
                    "count",
                    f"Done: ran {_plural(rounds)} (limit reached).",
                )
            if self._clock() >= deadline:
                return RepeatResult(
                    rounds,
                    "time",
                    f"Done: ran {_plural(rounds)} before the time limit.",
                )

            seen = self._hands.observe(goal)
            if spec.stop.kind == "text" and spec.stop.target and text_contains(_snapshot_text(seen), spec.stop.target):
                return RepeatResult(
                    rounds,
                    "condition",
                    f'Done: ran {_plural(rounds)}; "{clean(spec.stop.target, 60)}" appeared.',
                )
            if spec.stop.kind == "gone" and spec.stop.target and find_target(spec.stop.target, seen) is None:
                msg = (
                    f'"{clean(spec.stop.target, 60)}" is not on the screen.'
                    if rounds == 0
                    else f'Done: ran {_plural(rounds)}; "{clean(spec.stop.target, 60)}" is gone.'
                )
                return RepeatResult(rounds, "gone", msg)

            call, label = self._build_call(spec, seen)
            if call is None:
                msg = (
                    f'"{clean(spec.target, 60)}" is not on the screen.'
                    if rounds == 0
                    else f'Done: ran {_plural(rounds)}; "{clean(spec.target, 60)}" is gone.'
                )
                return RepeatResult(rounds, "gone", msg)

            hwnd = seen.active.hwnd if seen.active else 0
            window_title = seen.active.title if seen.active else ""
            self._approver.begin_round(call.tool, label, hwnd, window_title)

            # Use loop-approver only for this single round; strict/lasting questions always re-ask inside it.
            orig_ui: Any = getattr(self._hands, "_ui", None)
            if orig_ui is not None and orig_ui is not self._approver:
                saved_ui = orig_ui
                self._hands._ui = self._approver  # type: ignore[attr-defined]  # Protocol omits optional test/Desktop _ui hook
            else:
                saved_ui = None

            try:
                outcome = self._hands.perform(call, seen, goal)
            except Interrupted:
                try:
                    self._watch.wait_idle(RESUME_AFTER_S)
                except Stopped:
                    return RepeatResult(rounds, "stopped", f"Stopped after {_plural(rounds)}.")
                except GuardDead as exc:
                    return RepeatResult(rounds, "failed", f"Stopped after {_plural(rounds)}: {exc}.")
                continue
            except Stopped:
                return RepeatResult(rounds, "stopped", f"Stopped after {_plural(rounds)}.")
            except GuardDead as exc:
                return RepeatResult(rounds, "failed", f"Stopped after {_plural(rounds)}: {exc}.")
            finally:
                if saved_ui is not None:
                    self._hands._ui = saved_ui  # type: ignore[attr-defined]  # restore original _ui hook on hands

            if outcome.requires_review:
                return RepeatResult(rounds, "review", outcome.text)
            if outcome.limit:
                return RepeatResult(rounds, "limit", f"Stopped after {_plural(rounds)}: {outcome.limit}.")
            if outcome.refused:
                return RepeatResult(rounds, "refused", f"Stopped after {_plural(rounds)}: {outcome.text}.")
            if outcome.status == "declined":
                why = "nobody answered" if outcome.text == NO_ANSWER else "you said no"
                return RepeatResult(rounds, "declined", f"Stopped after {_plural(rounds)}; {why}.")
            if outcome.status == "failed":
                return RepeatResult(rounds, "failed", f"Stopped after {_plural(rounds)}: {outcome.text}.")

            rounds += 1
            if self._on_round is not None:
                self._on_round(rounds, call, outcome)

            if rounds < max_rounds and self._clock() < deadline:
                try:
                    self._wait_interval(spec.interval_s)
                except Stopped:
                    return RepeatResult(rounds, "stopped", f"Stopped after {_plural(rounds)}.")
                except GuardDead as exc:
                    return RepeatResult(rounds, "failed", f"Stopped after {_plural(rounds)}: {exc}.")
