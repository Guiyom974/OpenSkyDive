"""A pause of the ordinary confirmations, for a time the user enters (right-click menu of the bar or the tray icon).

While a pause runs, a question that neither reaches outside the computer nor may destroy data is answered yes without
being shown. Strict questions (sending, mail, messages, publishing, addresses the user did not say, scheduled runs) and
lasting ones (deleting, replacing text, running commands, starting programs) still ask, and refusals stay refusals:
the pause never reaches :mod:`openskydive.policy` itself, only the step that would show its question.

Entry points: :func:`seconds_of` checks what the user typed, :class:`Waiver` holds the pause, :func:`spoken` and
:meth:`Waiver.until` word it for the bar and the menus.
"""

from __future__ import annotations

import datetime as dt
import threading
import time
from collections.abc import Callable

from openskydive.desktop import Question

# The longest pause: a working day and a night, so that a forgotten pause still ends on its own.
MAX_HOURS = 23
MAX_S = MAX_HOURS * 3600 + 59 * 60 + 59


def seconds_of(hours: int, minutes: int, seconds: int) -> int:
    """Return the length of a pause in seconds.

    Raises:
        ValueError: if a part is out of its range (hours 0 to 23, minutes and seconds 0 to 59) or all are zero.
    """
    for value, top, name in ((hours, MAX_HOURS, "hours"), (minutes, 59, "minutes"), (seconds, 59, "seconds")):
        if not 0 <= value <= top:
            raise ValueError(f"{name} must be between 0 and {top}")
    total = hours * 3600 + minutes * 60 + seconds
    if total == 0:
        raise ValueError("the pause must last at least one second")
    return total


def spoken(seconds: float) -> str:
    """Return a length such as ``1 h 5 min`` or ``40 s``, rounded up to whole seconds."""
    left = max(0, int(-(-seconds // 1)))
    hours, rest = divmod(left, 3600)
    minutes, secs = divmod(rest, 60)
    parts = [f"{hours} h" if hours else "", f"{minutes} min" if minutes else "", f"{secs} s" if secs else ""]
    return " ".join(part for part in parts if part) or "0 s"


class Waiver:
    """The current pause, if any. Started and ended in the interface thread, consulted from the task worker."""

    def __init__(
        self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], dt.datetime] = dt.datetime.now
    ) -> None:
        """Create a waiver with no pause.

        Args:
            clock: Seconds that only go forward, so that a change of the system time neither ends nor stretches a pause.
            wall: The local time, only for telling the user when the pause ends.
        """
        self._clock, self._wall = clock, wall
        self._ends = 0.0
        self._lock = threading.Lock()

    def start(self, seconds: float) -> None:
        """Pause ordinary confirmations for ``seconds``, replacing any pause that runs.

        Raises:
            ValueError: if ``seconds`` is not between one second and :data:`MAX_S`.
        """
        if not 1 <= seconds <= MAX_S:
            raise ValueError(f"a pause lasts between 1 and {MAX_S} seconds")
        with self._lock:
            self._ends = self._clock() + seconds

    def end(self) -> bool:
        """End the pause now; return whether one was running."""
        with self._lock:
            running = self._ends > self._clock()
            self._ends = 0.0
        return running

    def left(self) -> float:
        """Return the seconds until the pause ends, 0 when none runs."""
        with self._lock:
            return max(0.0, self._ends - self._clock())

    @property
    def active(self) -> bool:
        """Whether a pause runs."""
        return self.left() > 0

    def until(self) -> str:
        """Return the local time at which the pause ends, such as ``14:32``, or an empty string when none runs."""
        left = self.left()
        if not left:
            return ""
        return (self._wall() + dt.timedelta(seconds=left)).strftime("%H:%M")

    def covers(self, question: Question) -> bool:
        """Return whether ``question`` is answered yes without being shown: a pause runs and nothing is at stake."""
        return self.active and not question.strict and not question.lasting
