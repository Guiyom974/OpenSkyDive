"""Keeps what a task typed over in a field of another app, so that "undo that" can put it back (CR59).

Only the complete values of fields that hold no secret are kept, in memory, for a short time and in bounded number:
nothing here reaches the disk, the model or a log. :class:`Desktop <openskydive.desktop.Desktop>` records with
:func:`remember` and :meth:`Desktop.undo_typed <openskydive.desktop.Desktop.undo_typed>` takes with :func:`take`.
Entry points: :class:`TypedUndo`, :class:`TypedField`, :func:`remember`, :func:`take`, :func:`clear`.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

DEFAULT_LIMIT = 50
DEFAULT_TTL_S = 600.0
# A whole document is not a sentence to take back, and memory stays small.
MAX_TEXT = 20_000


@dataclass(frozen=True)
class TypedField:
    """One field a task typed over: where it is, and its complete value before and after.

    ``runtime_id`` and ``automation_id`` are what UI Automation reports for the control; either may be empty, so the
    window (``hwnd``, ``pid``, ``exe``) and the control's ``type`` and ``name`` are kept as well.
    """

    hwnd: int
    pid: int
    exe: str
    title: str
    runtime_id: tuple[int, ...]
    automation_id: str
    type: str
    name: str
    before: str
    after: str
    at: float


class TypedUndo:
    """The newest fields that were typed over, kept for ``ttl`` seconds and at most ``limit`` of them."""

    def __init__(
        self,
        *,
        limit: int = DEFAULT_LIMIT,
        ttl: float = DEFAULT_TTL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep at most ``limit`` entries for ``ttl`` seconds; ``clock`` is what tells the time."""
        self._limit, self._ttl, self._clock = max(1, limit), ttl, clock
        self._fields: list[TypedField] = []
        # A task may type in one thread while the owner asks to take it back in another.
        self._lock = threading.Lock()

    def remember(self, field: TypedField) -> None:
        """Keep ``field`` as the newest entry, dropping the oldest one beyond the limit."""
        with self._lock:
            self._fields.append(field)
            del self._fields[: max(0, len(self._fields) - self._limit)]

    def take(self) -> TypedField | None:
        """Remove and return the newest entry that has not expired; ``None`` when there is none."""
        with self._lock:
            now = self._clock()
            self._fields = [field for field in self._fields if now - field.at <= self._ttl]
            return self._fields.pop() if self._fields else None

    def __len__(self) -> int:
        """Return how many entries are kept, expired ones included until the next :meth:`take`."""
        with self._lock:
            return len(self._fields)

    def clear(self) -> None:
        """Forget every entry, because the owner deletes what is kept about them."""
        with self._lock:
            self._fields.clear()


# One store for the whole process: the desktop of one request is not the desktop of the next.
_store = TypedUndo()


def remember(field: TypedField) -> None:
    """Keep ``field`` in the process-wide store."""
    _store.remember(field)


def take() -> TypedField | None:
    """Remove and return the newest field of the process-wide store that has not expired."""
    return _store.take()


def clear() -> None:
    """Forget every field of the process-wide store."""
    _store.clear()


def count() -> int:
    """Return how many fields the process-wide store keeps, expired ones included."""
    return len(_store)
