"""Runs a script that passed ``code_rules.check`` against the desktop, under the desktop's rules (CR62).

Nothing in the script touches Windows itself: its only window to the screen is the ``computer`` object, whose methods
turn each request into an ordinary :class:`~openskydive.tools.Call` (``click``, ``write``, ``press``, ``scroll``,
``open_app``) and hand it to the desktop through a :class:`Desk` (on a real machine, ``Desktop.observe`` and
``Desktop.perform``). The policy of the request, the owner's approvals, the takeover guard, the scope and the
verification of each action therefore hold inside a loop just as they hold for a single planner step.

The script runs with ``__builtins__`` empty: only the plain functions of :data:`_BUILTINS` and the exception classes of
:data:`_EXCEPTIONS` are bound, plus ``computer``. Stops of ours derive from :class:`BaseException`, so a script's
``try: ... except Exception`` cannot swallow them. The run ends at :data:`MAX_ACTIONS` actions, :data:`MAX_SECONDS`
seconds or :data:`MAX_LINES` executed lines.

Entry points: :class:`Computer`, :class:`Desk`, :class:`CodeResult`, :func:`run`, :func:`find_named`.
"""

from __future__ import annotations

import builtins
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from types import CodeType, FrameType
from typing import Any, Protocol

from openskydive.code_rules import _EXCEPTIONS, FILENAME
from openskydive.desktop import EffectStatus, Outcome, failed
from openskydive.policy import is_secret_field
from openskydive.repeat import normalise_control_name
from openskydive.state import ACTIONABLE, Element, Snapshot, clean
from openskydive.tools import Call

MAX_ACTIONS = 40
MAX_SECONDS = 60.0
MAX_LINES = 20_000
MAX_WAIT_S = 2.0
MAX_NOTES = 20
# Which elements are preferred when a name matches more than one kind of control.
EDITABLE = frozenset({"Edit", "Document", "ComboBox"})
_MAX_CONTROL_NAMES = 200
_BUILTINS: dict[str, object] = {
    "len": len,
    "str": str,
    "int": int,
    "float": float,
    "bool": bool,
    "range": range,
    "enumerate": enumerate,
    "zip": zip,
    "min": min,
    "max": max,
    "abs": abs,
    "round": round,
    "sorted": sorted,
    "sum": sum,
    "any": any,
    "all": all,
    "reversed": reversed,
    "list": list,
    "dict": dict,
    "tuple": tuple,
    "set": set,
    "isinstance": isinstance,
    "ord": ord,
    "chr": chr,
}
_EXCEPTION_CLASSES: dict[str, object] = {name: getattr(builtins, name) for name in _EXCEPTIONS}


class Desk(Protocol):
    """What a script needs of the desktop: a fresh look, and one action under the desktop's rules."""

    def look(self, goal: str) -> Snapshot:
        """Return a fresh observation of the screen for ``goal``."""
        ...

    def act(self, call: Call) -> Outcome:
        """Carry out ``call`` as a planner step would (policy, approval, guard, verification)."""
        ...


class CodeStop(BaseException):
    """Ends a script at once; an ``except Exception`` in the script cannot swallow it."""

    def __init__(self, outcome: Outcome, action: str = "") -> None:
        self.outcome, self.action = outcome, action
        super().__init__(outcome.text)


@dataclass
class Budget:
    """The running count of a script: its time, its desktop actions and its lines."""

    clock: Callable[[], float]
    max_seconds: float = MAX_SECONDS
    max_actions: int = MAX_ACTIONS
    started: float = field(default=0.0)
    actions: int = 0
    lines: int = 0

    def __post_init__(self) -> None:
        self.started = self.clock()

    def check(self) -> None:
        """Raise :class:`CodeStop` when the time budget is spent."""
        if self.clock() - self.started > self.max_seconds:
            raise CodeStop(failed(f"the code step took more than {self.max_seconds:.0f} seconds"))

    def spend(self) -> None:
        """Count one desktop action, stopping the script once the action budget is spent."""
        self.actions += 1
        self.check()
        if self.actions > self.max_actions:
            raise CodeStop(failed(f"the code step tried more than {self.max_actions} desktop actions"))


@dataclass
class CodeResult:
    """How a code step ended: its outcome, how many actions it carried out and the notes it left."""

    outcome: Outcome
    actions: int
    notes: tuple[str, ...]


def find_named(name: str, seen: Snapshot, *, editable: bool = False) -> Element | None:
    """Return the one visible, non-secret element whose name is ``name``, or ``None`` when none or several match.

    For a field (``editable``) fields and combo boxes win over labels of the same name.
    """
    wanted = normalise_control_name(name)
    if not wanted:
        return None
    usable = [
        e for e in seen.reachable() if not e.offscreen and not e.password and not is_secret_field(e) and e.name.strip()
    ]
    exact = [e for e in usable if normalise_control_name(e.name) == wanted]
    pool = exact
    if not pool and editable:
        pool = [e for e in usable if wanted in normalise_control_name(e.name)]
    preferred = [e for e in pool if (e.type in EDITABLE if editable else e.type in ACTIONABLE)]
    if preferred:
        pool = preferred
    if len(pool) != 1:
        return None
    found = pool[0]
    # Two disjoint controls of the same name are two things on screen, not one (as repeat.find_target holds).
    for other in pool[1:]:
        if found.rect.area > 0 and other.rect.area > 0 and found.rect.intersect(other.rect).area == 0:
            return None
    return found


class Computer:
    """What a script calls to see and to act: ``computer.click('Save')``, ``computer.write('Name', 'text')``, ..."""

    def __init__(self, desk: Desk, goal: str, budget: Budget, sleep: Callable[[float], None] = time.sleep) -> None:
        self._desk, self._goal, self._budget, self._sleep = desk, goal, budget, sleep
        self._done: list[str] = []
        self._effects: list[EffectStatus] = []
        self.notes: list[str] = []

    @property
    def done(self) -> list[str]:
        """Return the labels of the desktop actions this script carried out."""
        return self._done

    @property
    def effects(self) -> list[EffectStatus]:
        """Return the effects reported by the desktop actions this script carried out."""
        return self._effects

    def _look(self) -> Snapshot:
        try:
            return self._desk.look(self._goal)
        except CodeStop:
            raise
        except Exception as exc:
            raise CodeStop(failed(f"the screen could not be read: {exc}")) from exc

    @staticmethod
    def _stops(outcome: Outcome) -> bool:
        return outcome.refused or outcome.status == "declined" or bool(outcome.limit) or outcome.requires_review

    def _send(self, call: Call, label: str) -> bool:
        self._budget.spend()
        outcome = self._desk.act(call)
        self._effects.append(outcome.effect)
        if self._stops(outcome):
            raise CodeStop(outcome, label)
        self._done.append(f"{label} ({outcome.text})")
        return outcome.status in {"ok", "unverified"}

    def _on_named(self, make: Callable[[Element], Call], label: str, name: object, *, editable: bool = False) -> bool:
        self._budget.check()
        element = find_named(str(name), self._look(), editable=editable)
        if element is None:
            self._budget.spend()
            return False
        return self._send(make(element), label)

    def click(self, target: object, kind: str = "left") -> bool:
        """Click the control named ``target`` (left, double or right); ``False`` when not found or not carried out."""
        click_kind = kind if kind in {"left", "double", "right"} else "left"
        return self._on_named(
            lambda e: Call("click", {"element": e.id, "kind": click_kind}), f'click "{clean(str(target), 60)}"', target
        )

    def write(self, target: object, text: object, mode: str = "replace") -> bool:
        """Write ``text`` in the field named ``target`` (``replace`` or ``add``); ``False`` when not found."""
        write_mode = mode if mode in {"replace", "add"} else "replace"
        shown = clean(str(target), 60)
        return self._on_named(
            lambda e: Call("write", {"element": e.id, "text": str(text), "mode": write_mode}),
            f'write in "{shown}"',
            target,
            editable=True,
        )

    def press(self, keys: object) -> bool:
        """Press a key or shortcut such as ``"enter"`` or ``"ctrl+s"``."""
        shown = clean(str(keys), 40)
        return self._send(Call("press", {"keys": shown}), f"press {shown}")

    def scroll(self, direction: str = "down") -> bool:
        """Scroll the active window up, down, to the top or to the bottom."""
        way = direction if direction in {"up", "down", "top", "bottom"} else "down"
        return self._send(Call("scroll", {"direction": way}), f"scroll {way}")

    def open_app(self, name: object) -> bool:
        """Open an app by name."""
        shown = clean(str(name), 60)
        return self._send(Call("open_app", {"name": shown}), f"open {shown}")

    def find(self, target: object) -> bool:
        """Return whether a control named ``target`` is on the screen now."""
        self._budget.spend()
        return find_named(str(target), self._look()) is not None

    def read(self, target: object) -> str:
        """Return the text of the field named ``target`` (its label when it has no value), or ``""`` when not found."""
        self._budget.spend()
        element = find_named(str(target), self._look(), editable=True)
        if element is None:
            return ""
        return element.value if element.value else element.name

    def controls(self) -> list[str]:
        """Return the names of the controls on the screen now (at most 200)."""
        self._budget.spend()
        names = {
            e.name.strip()
            for e in self._look().reachable()
            if not e.offscreen and not e.password and not is_secret_field(e) and e.name.strip()
        }
        return sorted(names)[:_MAX_CONTROL_NAMES]

    def wait(self, seconds: object = 1.0) -> None:
        """Wait briefly (at most two seconds per call) while keeping the script's time budget."""
        try:
            amount = float(seconds)  # type: ignore[arg-type]
        except (TypeError, ValueError) as exc:
            raise ValueError("wait takes a number of seconds") from exc
        amount = min(MAX_WAIT_S, max(0.0, amount))
        deadline = time.monotonic() + amount
        while True:
            self._budget.check()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            self._sleep(min(0.1, remaining))

    def note(self, text: object) -> None:
        """Leave one line for the planner in the code step's answer (at most 20 lines)."""
        if len(self.notes) < MAX_NOTES:
            self.notes.append(clean(str(text), 200))


def _namespace(computer: Computer) -> dict[str, object]:
    """The globals a script runs in: ``__builtins__`` empty, plain functions and exceptions, and ``computer``."""
    namespace: dict[str, object] = {"__builtins__": {}, "__name__": "__main__", "computer": computer}
    namespace.update(_BUILTINS)
    namespace.update(_EXCEPTION_CLASSES)
    return namespace


def _trace_for(budget: Budget) -> Callable[[FrameType, str, object], Any]:
    """Return a trace function that counts only the script's own lines and checks its time budget."""

    def trace(frame: FrameType, event: str, _arg: object) -> Callable[[FrameType, str, object], Any]:
        if event == "line" and frame.f_code.co_filename == FILENAME:
            budget.check()
            budget.lines += 1
            if budget.lines > MAX_LINES:
                raise CodeStop(failed("the code step ran too many lines; a loop never ends"))
        return trace

    return trace


def _combined(effects: list[EffectStatus]) -> EffectStatus:
    """Combine what the child actions left known about their effects (as Desktop._together does)."""
    dispatched = [effect for effect in effects if effect is not EffectStatus.NOT_DISPATCHED]
    if not dispatched:
        return EffectStatus.NOT_DISPATCHED
    if EffectStatus.UNKNOWN in dispatched:
        return EffectStatus.UNKNOWN
    if EffectStatus.OBSERVED in dispatched:
        return EffectStatus.OBSERVED
    return EffectStatus.VERIFIED


def _stopped_outcome(stop: CodeStop, computer: Computer) -> Outcome:
    """Turn a stop into an outcome that keeps a refusal, a no or a review need as such."""
    outcome = stop.outcome
    prefix = f"code step stopped at {stop.action}" if stop.action else "code step stopped"
    effect = _combined(computer.effects)
    if outcome.requires_review or effect is EffectStatus.UNKNOWN:
        return Outcome("unverified", f"{prefix}: {outcome.text}", effect=EffectStatus.UNKNOWN)
    if outcome.status == "declined":
        return Outcome("declined", f"{prefix}: {outcome.text}", effect=EffectStatus.NOT_DISPATCHED)
    return Outcome("failed", f"{prefix}: {outcome.text}", refused=outcome.refused, limit=outcome.limit, effect=effect)


def run(
    code_object: CodeType,
    desk: Desk,
    goal: str,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    max_seconds: float = MAX_SECONDS,
    max_actions: int = MAX_ACTIONS,
) -> CodeResult:
    """Run ``code_object`` (compiled by ``code_rules.program`` after ``code_rules.check``) with ``desk`` as its hands.

    Returns:
        CodeResult: how it ended, the number of desktop actions it tried, and its notes.
    """
    budget = Budget(clock, max_seconds, max_actions)
    computer = Computer(desk, goal, budget, sleep)
    outcome: Outcome | None = None
    try:
        sys.settrace(_trace_for(budget))
        # The tree passed code_rules.check (syntax allow-list, no imports, no system names) and runs with
        # __builtins__ empty and only our Computer object in scope; every action goes through Desktop.perform (CR62).
        exec(code_object, _namespace(computer))  # noqa: S102  # nosec B102  # nosemgrep: python.lang.security.audit.exec-detected.exec-detected
    except CodeStop as stop:
        outcome = _stopped_outcome(stop, computer)
    except Exception as exc:  # the script's own mistake (NameError, ZeroDivisionError, ...) stops it
        tb = sys.exc_info()[2]
        line = 0
        while tb is not None:
            if tb.tb_frame.f_code.co_filename == FILENAME:
                line = tb.tb_lineno
            tb = tb.tb_next
        where = f" (line {line})" if line else ""
        text = f"code step failed with {type(exc).__name__}: {clean(str(exc), 160)}{where}"
        outcome = Outcome("failed", text, effect=_combined(computer.effects))
    finally:
        sys.settrace(None)
    if outcome is not None:
        summary = _summary(computer, outcome.text, budget.actions)
        if outcome.status == "unverified":
            final = Outcome("unverified", summary, effect=EffectStatus.UNKNOWN)
        elif outcome.status == "declined":
            final = Outcome("declined", summary, effect=EffectStatus.NOT_DISPATCHED)
        else:
            final = Outcome(
                outcome.status, summary, refused=outcome.refused, limit=outcome.limit, effect=outcome.effect
            )
        return CodeResult(final, budget.actions, tuple(computer.notes))
    notes = f"; notes: {' | '.join(computer.notes)}" if computer.notes else ""
    done = f"; last: {'; '.join(computer.done[-5:])}" if computer.done else ""
    text = f"code step ran {len(computer.done)} action(s){notes}{done}"
    return CodeResult(Outcome("ok", text, effect=_combined(computer.effects)), budget.actions, tuple(computer.notes))


def _summary(computer: Computer, reason: str, actions: int) -> str:
    """Put why a script stopped, its notes and what it already did into one line."""
    notes = f"; notes: {' | '.join(computer.notes)}" if computer.notes else ""
    done = f"; done ({len(computer.done)}): {'; '.join(computer.done[-5:])}" if computer.done else ""
    return f"{reason}{notes}{done}"
