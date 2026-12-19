"""What the last few seconds left behind: the numbers shown on the screen, and the command that "again" repeats.

One :class:`Recent` lives as long as the session, because every request is a task of its own. Both memories fade, so
that "again" or "click 7" can never refer to something the user has long forgotten.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from openskydive.state import ACTIONABLE, Element, Snapshot
from openskydive.tools import Call

# Long enough to read the numbers and say one, short enough that the screen is still the same.
NUMBERS_S = 30.0
# After the numbers have gone, "click 7" is answered with an explanation for this long instead of being guessed at.
EXPLAIN_S = 180.0
AGAIN_S = 30.0
# Two badges closer together than this could not be read.
_TOO_CLOSE_PX = 10


class Recent:
    """Short-lived memory shared by the requests of one session."""

    def __init__(self, now: Callable[[], float] = time.monotonic) -> None:
        """Start empty; ``now`` is the clock."""
        self._now = now
        self._numbered: tuple[Element, ...] = ()
        self._numbered_at = self._done_at = float("-inf")
        self._done: Call | None = None
        self._picked: Element | None = None

    # --- numbers on the screen ---------------------------------------------------------------------------------------

    def show(self, elements: tuple[Element, ...]) -> None:
        """Remember that ``elements`` now carry the numbers 1, 2, 3 and so on."""
        self._numbered, self._numbered_at = elements, self._now()

    def hide(self) -> None:
        """Forget the numbers, because they were used, taken away, or the screen has changed."""
        self._numbered = ()

    @property
    def numbers_shown(self) -> bool:
        """Whether numbers are on the screen now."""
        return bool(self._numbered) and self._now() - self._numbered_at < NUMBERS_S

    @property
    def numbers_gone(self) -> bool:
        """Whether numbers were on the screen a moment ago, so that a number still means one of them."""
        return not self.numbers_shown and self._now() - self._numbered_at < EXPLAIN_S

    def numbered(self, number: int, seen: Snapshot) -> Element | None:
        """Return the control under ``number`` as it is in ``seen``, or ``None`` if it is not there any more.

        A control that has moved does not count either: the user read the number where it was, and something else may
        lie under it now.
        """
        if not self.numbers_shown or not 1 <= number <= len(self._numbered):
            return None
        wanted = self._numbered[number - 1]
        return next(
            (
                e
                for e in seen.elements
                if e.runtime_id == wanted.runtime_id and e.same_as(wanted) and e.rect == wanted.rect
            ),
            None,
        )

    # --- what the user pointed out -----------------------------------------------------------------------------------

    def pick(self, element: Element) -> None:
        """Remember that the user chose exactly this control, by its number or its full name."""
        self._picked = element

    def was_picked(self, element: Element) -> bool:
        """Return whether the user chose ``element`` for the click that is about to happen. Counts once."""
        picked, self._picked = self._picked, None
        return (
            picked is not None
            and picked.runtime_id == element.runtime_id
            and picked.same_as(element)
            and (not element.ocr or picked.rect == element.rect)
        )

    # --- again -------------------------------------------------------------------------------------------------------

    def did(self, call: Call) -> None:
        """Remember a simple command that may be repeated."""
        self._done, self._done_at = call, self._now()

    def last(self) -> Call | None:
        """Return the last simple command, unless it is too long ago."""
        return self._done if self._now() - self._done_at < AGAIN_S else None


def worth_a_number(seen: Snapshot) -> tuple[Element, ...]:
    """Choose the controls that get a number: what can be clicked and is in view, in reading order."""
    chosen: list[Element] = []
    frame = seen.active.rect if seen.active else None
    for element in seen.reachable():
        if (element.type not in ACTIONABLE and not element.ocr) or element.type == "Document" or element.offscreen:
            continue
        visible = element.rect if element.in_popup or frame is None else element.rect.intersect(frame)
        if visible.width < 4 or visible.height < 4:
            continue
        corner = element.rect.left, element.rect.top
        if any(
            abs(corner[0] - other.rect.left) < _TOO_CLOSE_PX and abs(corner[1] - other.rect.top) < _TOO_CLOSE_PX
            for other in chosen
        ):
            continue
        chosen.append(element)
    return tuple(chosen)
