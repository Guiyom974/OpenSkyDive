"""A board of screen marks that expire independently (round 3, R17).

Every mark carries its own lifetime: adding or recolouring one mark never extends another, and the oldest marks are
dropped once the board is full. The board lives on the Qt thread; nothing else touches it. The six colour names map
to theme tokens with a dark outline, so a mark reads on light and dark backgrounds alike.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from openskydive.geometry import Rect

COLORS = ("red", "yellow", "green", "blue", "purple", "pink")
STYLES = ("box", "circle", "arrow", "underline", "line")
MAX_MARKS = 12


@dataclass(frozen=True, slots=True)
class Mark:
    """One rectangle annotation and when it stops being shown."""

    id: str
    rect: Rect
    style: str
    label: str
    color: str
    expires_at: float
    anchor_id: int = 0


class Board:
    """Qt-thread-only state for visible rectangle annotations."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Use ``clock`` so tests can advance time without waiting."""
        self._clock = clock
        self._marks: dict[str, Mark] = {}
        self._order: list[str] = []

    def add(
        self,
        rect: Rect,
        style: str,
        label: str = "",
        *,
        ttl: float = 8.0,
        color: str = "blue",
        anchor_id: int = 0,
    ) -> str:
        """Add a mark, dropping the oldest mark when the board is full."""
        if style not in STYLES:
            raise ValueError(f"unsupported mark style: {style}")
        if color not in COLORS:
            raise ValueError(f"unsupported mark color: {color}")
        if ttl <= 0:
            raise ValueError("ttl must be positive")

        # The cap counts live marks: what its own clock already ended never holds a place (round 3, R17).
        self.expire()
        mark_id = uuid.uuid4().hex
        mark = Mark(
            id=mark_id,
            rect=rect,
            style=style,
            label=" ".join(str(label).split()),
            color=color,
            expires_at=self._clock() + ttl,
            anchor_id=anchor_id,
        )
        self._marks[mark_id] = mark
        self._order.append(mark_id)
        while len(self._order) > MAX_MARKS:
            self._marks.pop(self._order.pop(0), None)
        return mark_id

    def expire(self) -> bool:
        """Remove every mark whose own lifetime has ended; return whether any mark was removed."""
        now = self._clock()
        expired = [mark_id for mark_id in self._order if self._marks[mark_id].expires_at <= now]
        if not expired:
            return False
        for mark_id in expired:
            self._marks.pop(mark_id, None)
            self._order.remove(mark_id)
        return True

    def items(self) -> tuple[Mark, ...]:
        """Return the still-live marks in insertion order, dropping what its own clock has ended."""
        self.expire()
        return tuple(self._marks[mark_id] for mark_id in tuple(self._order))

    def remove(self, mark_id: str) -> bool:
        """Remove one mark by id; return whether it was present."""
        if mark_id not in self._marks:
            return False
        self._marks.pop(mark_id, None)
        self._order.remove(mark_id)
        return True

    def recolor(self, mark_id: str, color: str) -> None:
        """Change only the colour; the mark keeps its original expiry."""
        if color not in COLORS:
            raise ValueError(f"unsupported mark color: {color}")
        mark = self._marks.get(mark_id)
        if mark is None:
            return
        self._marks[mark_id] = Mark(
            id=mark.id,
            rect=mark.rect,
            style=mark.style,
            label=mark.label,
            color=color,
            expires_at=mark.expires_at,
            anchor_id=mark.anchor_id,
        )

    def invalidate(self, anchor_id: int) -> bool:
        """Remove marks attached to this control identity."""
        targets = [mark.id for mark in self.items() if mark.anchor_id == anchor_id]
        for mark_id in targets:
            self.remove(mark_id)
        return bool(targets)

    def clear(self) -> None:
        """Remove all marks."""
        self._marks.clear()
        self._order.clear()
