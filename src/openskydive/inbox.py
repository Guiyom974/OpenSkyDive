"""Corrections that reach a task while it works, pauses, and the signal that its plan is out of date (CR29, round 3).

Today a correction stops the running task and starts it again with a longer goal, so the steps already done are
forgotten. A :class:`TaskControl` lets the interface thread hand a correction to the worker that runs the task: the
worker takes it at the top of its next turn, keeps its history, and plans again. The same object tells a planner that is
still writing its reply that the owner has changed the request (:exc:`PlanSuperseded`), so that an obsolete reply is
never carried out.

Four things are communicated, and they are kept apart:

* **Cancellation**: this task must not continue (:meth:`TaskControl.stop`). It never depends on free room in a queue.
* **Invalidation**: what was planned belongs to an earlier request (:meth:`TaskControl.check`, :exc:`PlanSuperseded`).
  A :class:`Version` names its task as well as its revision, so work of one task is never taken for another's.
* **Steering**: the new words and goal (:class:`Change`), applied in the order they were said.
* **Pausing**: nothing new starts until the owner says how to go on (:meth:`TaskControl.pause`). A full inbox pauses
  the task instead of dropping a correction or restarting the task: the worker is behind, and what it already did on
  the screen is not undone by a restart. The owner's next words replace what waited
  (:meth:`TaskControl.resolve_overflow`). A pause that nobody resolves ends the task after :data:`PAUSE_TIMEOUT_S`.

No lock is held while a model, the desktop or a person is waited for. A correction is never dropped: when it cannot be
recorded, :meth:`TaskControl.change` says so, and the caller either restarts the task as before or, after an overflow,
asks the owner to restate what they want. A loop ends only through :meth:`TaskControl.try_finish`, which refuses while
a correction or a pause waits, so a correction said just as the task ends is never lost.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from openskydive.guard import Stopped
from openskydive.limits import Constraints

#: How many corrections may wait for the worker. More than this pauses the task; nothing is silently dropped.
CAPACITY = 5
#: How long a paused task waits for the owner before it ends, in seconds.
PAUSE_TIMEOUT_S = 600.0
# How often a paused worker wakes to check its guard; a stop or a resume wakes it at once.
_WAIT_SLICE_S = 0.05


class PlanSuperseded(Exception):
    """The owner changed the request while work was being planned; the work is obsolete, and nothing failed."""


@dataclass(frozen=True, slots=True)
class Version:
    """One revision of one task: a plan made under another revision, or for another task, must not be carried out."""

    revision: int
    task_id: str = ""


@dataclass(frozen=True, slots=True)
class Change:
    """One correction, in the order it was said: the new goal for the planner, the owner's words, and what was said.

    ``constraints`` is what the owner restricted as the correction left it; ``None`` lets the policy read it from
    ``said`` (round 3, R02).
    """

    goal: str
    said: str
    text: str
    constraints: Constraints | None = None


@dataclass(frozen=True, slots=True)
class Pause:
    """One pause of one task. Only this very pause can be resumed: an old "continue" never resumes a newer one."""

    task_id: str
    number: int
    reason: str
    deadline: float


class TaskControl:
    """Hands corrections to the worker that runs one task, pauses it, and tells it when its plan is obsolete."""

    def __init__(
        self, capacity: int = CAPACITY, *, task_id: str | None = None, clock: Callable[[], float] = time.monotonic
    ) -> None:
        """Start at revision zero, not yet taking corrections.

        Args:
            capacity: How many corrections may wait for the worker.
            task_id: The task's identity; a fresh random one when omitted.
            clock: The monotonic clock that pause deadlines are measured with.

        Raises:
            ValueError: if ``capacity`` is not positive.
        """
        if capacity < 1:
            raise ValueError("capacity must be positive")
        self.task_id = task_id or uuid.uuid4().hex
        self._clock = clock
        # One condition guards every field; waiting on it never holds the lock while the desktop or a model works.
        self._cv = threading.Condition()
        self._capacity = capacity
        self._changes: deque[Change] = deque()
        self._overflow: Change | None = None
        self._revision = 0
        self._accepting = False
        self._stopped = False
        self._latest: Change | None = None
        self._pause: Pause | None = None
        self._pauses = 0

    def _version(self) -> Version:
        return Version(self._revision, self.task_id)

    def _make_pause(self, reason: str) -> Pause:
        """Start a new pause that replaces any earlier one; the caller holds the lock."""
        self._pauses += 1
        self._pause = Pause(self.task_id, self._pauses, reason, self._clock() + PAUSE_TIMEOUT_S)
        self._cv.notify_all()
        return self._pause

    def attach(self) -> None:
        """Start taking corrections: called by the worker when it enters its loop."""
        with self._cv:
            self._accepting = not self._stopped

    def detach(self) -> tuple[Change, ...]:
        """Stop taking corrections and return those that arrived too late for the loop.

        After this, :meth:`change` returns ``False``, so a later correction is the caller's to handle.
        """
        with self._cv:
            self._accepting = False
            late = tuple(self._changes)
            self._changes.clear()
            return late

    def try_finish(self, version: Version) -> bool:
        """End the loop, unless a correction, an overflow or a pause still waits, or ``version`` is out of date.

        On ``True`` the loop takes no correction any more, as after :meth:`detach`, so the caller handles the next words
        as before; another loop of the same request may :meth:`attach` again. A stopped task always ends. On ``False``
        the worker takes its next turn: what the owner said just as the loop ended is never lost.
        """
        with self._cv:
            waiting = bool(self._changes) or self._overflow is not None or self._pause is not None
            if not self._stopped and (waiting or version != self._version()):
                return False
            self._accepting = False
            return True

    def stop(self) -> None:
        """Make this task end: every later check raises :exc:`openskydive.guard.Stopped`, and waiters wake at once."""
        with self._cv:
            self._stopped = True
            self._accepting = False
            self._cv.notify_all()

    def change(self, change: Change) -> bool:
        """Register a correction and make the current plan obsolete; ``False`` if the task did not take it.

        ``False`` with :attr:`overflowed` set means the inbox was full: the task is paused, and the owner's next words
        replace what waited (:meth:`resolve_overflow`). Otherwise the task cannot take corrections now.
        """
        with self._cv:
            if self._stopped or not self._accepting or self._overflow is not None:
                return False
            self._revision += 1
            self._cv.notify_all()
            if len(self._changes) >= self._capacity:
                self._overflow = change
                self._make_pause("several changes are waiting")
                return False
            self._changes.append(change)
            self._latest = change
            return True

    def resolve_overflow(self, replacement: Change) -> None:
        """Replace the corrections that waited, and the one that did not fit, by the owner's restatement.

        Raises:
            Stopped: if the task was stopped.
            ValueError: if there was no overflow.
        """
        with self._cv:
            if self._stopped:
                raise Stopped("the task was stopped")
            if self._overflow is None:
                raise ValueError("there is no overflow to resolve")
            self._changes.clear()
            self._changes.append(replacement)
            self._latest = replacement
            self._overflow = self._pause = None
            self._revision += 1
            self._cv.notify_all()

    @property
    def overflowed(self) -> bool:
        """Whether the inbox was full and the task waits for the owner to restate what they want."""
        with self._cv:
            return self._overflow is not None

    @property
    def pause_state(self) -> Pause | None:
        """The current pause, or ``None``."""
        with self._cv:
            return self._pause

    def pause(self, reason: str = "the owner asked for a pause") -> Pause:
        """Pause the task: the current plan becomes obsolete, and nothing new starts until :meth:`resume`.

        Raises:
            Stopped: if the task was stopped.
        """
        with self._cv:
            if self._stopped:
                raise Stopped("the task was stopped")
            self._revision += 1
            return self._make_pause(reason)

    def resume(self, pause: Pause) -> bool:
        """Go on after exactly ``pause``; ``False`` for an older pause, an overflow, a late answer or a stopped task."""
        with self._cv:
            if self._stopped or self._overflow is not None or self._pause != pause or self._clock() >= pause.deadline:
                return False
            self._pause = None
            self._cv.notify_all()
            return True

    def wait_runnable(self, check: Callable[[], None] | None = None) -> None:
        """Wait while the task is paused; ``check`` (the guard) runs between waits and may raise.

        Raises:
            Stopped: if the task is stopped, or stays paused past its deadline.
        """
        while True:
            if check is not None:
                check()
            with self._cv:
                if self._stopped:
                    raise Stopped("the task was stopped")
                if self._pause is None:
                    return
                if self._clock() >= self._pause.deadline:
                    self._stopped = True
                    self._accepting = False
                    self._cv.notify_all()
                    raise Stopped("the task waited too long for the owner")
                self._cv.wait(_WAIT_SLICE_S)

    def latest_change(self) -> Change | None:
        """Return the last correction that the task took, or ``None``."""
        with self._cv:
            return self._latest

    @property
    def version(self) -> Version:
        """The revision that work done now belongs to."""
        with self._cv:
            return self._version()

    def has_changes(self) -> bool:
        """Return whether a correction, or an overflow, waits for the worker."""
        with self._cv:
            return bool(self._changes) or self._overflow is not None

    def check(self, version: Version) -> None:
        """Raise if the task was stopped, or if ``version`` is out of date or the task is paused."""
        with self._cv:
            if self._stopped:
                raise Stopped("the task was stopped")
            if version != self._version() or self._pause is not None:
                raise PlanSuperseded

    def superseded(self, version: Version) -> bool:
        """Return whether ``version`` is out of date, without raising."""
        with self._cv:
            return version != self._version()

    def take_turn(self) -> tuple[Version, tuple[Change, ...]]:
        """Take the current revision and every correction that waits, in the order they were said.

        Raises:
            Stopped: if the task was stopped.
            PlanSuperseded: while the task is paused; the worker waits with :meth:`wait_runnable` first.
        """
        with self._cv:
            if self._stopped:
                raise Stopped("the task was stopped")
            if self._pause is not None:
                raise PlanSuperseded
            taken = tuple(self._changes)
            self._changes.clear()
            return self._version(), taken
