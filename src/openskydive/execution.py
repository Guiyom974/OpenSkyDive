"""One driver at a time: who may change the desktop now, and the hold after a step whose effect is unknown (R06).

The owner's tasks (also those of a schedule or a phone), the calls of coding agents and the clicks of a watch all change
the same desktop, from different threads. Each of them holds the :class:`ExecutionLease` while it works. The lease is
taken once, at the root: a routine, a macro or a nested plan runs under the lease of the request it belongs to.

The lease also keeps a *review*: when a step may or may not have worked, nothing may act on the desktop until the owner
has looked and says so ("I checked it"). Otherwise a second task could repeat the step or build on it. Only the owner
ends a review; it never ends by itself, and ending it starts nothing.

Main entry points: :meth:`ExecutionLease.enter`, :meth:`ExecutionLease.ask_for_review`,
:meth:`ExecutionLease.acknowledge` and :func:`says_checked`.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

#: How long a task waits for the driver before it, in seconds. A watch's click takes a moment, not a task's time.
WAIT_S = 10.0
# How often a waiting task checks its guard; a lease that becomes free wakes it at once.
_WAIT_SLICE_S = 0.05

_CHECKED = re.compile(
    r"(?:(?:ok|okay|yes|oui|d'accord) )?"
    r"(?:(?:i|we)(?: have|'ve)?(?: just)? (?:checked|verified)(?: (?:it|that|this|the last step))?"
    r"|(?:j'ai|je l'ai|nous avons|on a)(?: tout)? (?:v[ée]rifi[ée]|contr[ôo]l[ée])"
    r"(?: (?:ça|cela|la derni[èe]re [ée]tape))?)"
)


class DesktopBusy(RuntimeError):  # noqa: N818 - says what is the case, like guard.Stopped
    """Something else is working on the desktop."""


class ReviewRequired(RuntimeError):  # noqa: N818 - says what is the case, like guard.Stopped
    """A step may or may not have worked, and the owner has not checked it yet."""


@dataclass(frozen=True, slots=True, eq=False)
class Driver:
    """One holder of the lease; two holders are never equal, even when the same feature comes back.

    ``source`` is ``"owner"``, ``"remote:<device>"``, ``"mcp:<client>"`` or ``"watch"``.
    """

    source: str


@dataclass(frozen=True, slots=True, eq=False)
class Review:
    """A step that the owner has to check, in words for them; only this very review can be ended with it."""

    what: str
    source: str


class ExecutionLease:
    """Lets one driver at a time change the desktop, and none while a review is open."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Start free and without a review; ``clock`` is replaced in tests."""
        self._clock = clock
        # One condition guards both fields; it is never held while a driver works.
        self._cv = threading.Condition()
        self._driver: Driver | None = None
        self._review: Review | None = None

    @property
    def active(self) -> Driver | None:
        """Who changes the desktop now, or ``None``."""
        with self._cv:
            return self._driver

    @property
    def review(self) -> Review | None:
        """The step that the owner has to check, or ``None``."""
        with self._cv:
            return self._review

    @contextmanager
    def enter(self, source: str, *, wait_s: float = 0.0, check: Callable[[], None] | None = None) -> Iterator[Driver]:
        """Hold the desktop for ``source`` until the block ends.

        Args:
            source: Who works; see :class:`Driver`.
            wait_s: How long to wait for the driver before; a watch does not wait, it skips its turn.
            check: Called while waiting; may raise, as :meth:`openskydive.guard.Guard.check_running` does on a stop.

        Raises:
            ReviewRequired: while the owner has a step to check.
            DesktopBusy: if another driver still works after ``wait_s``.
        """
        driver = Driver(source)
        deadline = self._clock() + wait_s
        while not self._take(driver, deadline):
            if check is not None:
                check()
        try:
            yield driver
        finally:
            with self._cv:
                self._driver = None
                self._cv.notify_all()

    def _take(self, driver: Driver, deadline: float) -> bool:
        """Make ``driver`` the holder; ``False`` after a short wait if it is still another's turn."""
        with self._cv:
            if self._review is not None:
                raise ReviewRequired(f"{self._review.what}. Please check it, then say: I checked it")
            if self._driver is None:
                self._driver = driver
                return True
            if self._clock() >= deadline:
                raise DesktopBusy("something else is working on the desktop")
            self._cv.wait(_WAIT_SLICE_S)
            return False

    def ask_for_review(self, driver: Driver, what: str) -> Review:
        """Let nothing start after ``driver`` until the owner has checked ``what`` (a short clause for them).

        A review that is open already stays: the owner has not seen that one either.

        Raises:
            DesktopBusy: if ``driver`` does not hold the desktop.
        """
        with self._cv:
            if self._driver is not driver:
                raise DesktopBusy("only the one who works on the desktop can ask for a review")
            if self._review is None:
                self._review = Review(what, driver.source)
            return self._review

    def acknowledge(self, review: Review) -> bool:
        """End exactly ``review``, because the owner checked it; ``False`` for an older one. This starts nothing."""
        with self._cv:
            if self._review is not review:
                return False
            self._review = None
            self._cv.notify_all()
            return True


def says_checked(text: str) -> bool:
    """Return whether ``text`` is the owner's "I checked it", in English or French, and nothing else."""
    cleaned = " ".join(re.sub(r"[.!,;]+", " ", text.casefold().replace("\u2019", "'")).split())
    return _CHECKED.fullmatch(cleaned) is not None
