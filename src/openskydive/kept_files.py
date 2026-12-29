"""Reads and writes the small files the owner would miss, such as lists and reminders.

A virus scanner, a backup or a sync program may hold a file for a moment. That is no damage: :func:`read` and
:func:`write` try again shortly and then raise the :class:`OSError`, so that a good file is never replaced by an empty
one. Only a file whose content is broken is put aside, with :func:`set_aside`. :func:`delete_with_copies` removes a
file together with everything these functions may have left beside it.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger(__name__)

# Long enough for a scanner to let go, short enough for the interface thread.
TRIES, PAUSE_S = 3, 0.04


def _patiently[T](work: Callable[[], T]) -> T:
    """Return what ``work`` returns; try again if the file is held by somebody else."""
    for _ in range(TRIES - 1):
        try:
            return work()
        except FileNotFoundError:
            raise
        except OSError:
            time.sleep(PAUSE_S)
    return work()


def read(path: Path) -> str:
    """Return the text of ``path``.

    Raises:
        FileNotFoundError: there is no such file.
        OSError: it cannot be opened now; it may be good all the same.
        ValueError: it is no text.
    """
    return _patiently(lambda: path.read_text(encoding="utf-8"))


def write(path: Path, text: str) -> None:
    """Replace the content of ``path`` in one step, so that a crash leaves the old or the new one.

    Raises:
        OSError: it could not be written; the old content is still there.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(text, encoding="utf-8")
        _patiently(lambda: temporary.replace(path))
    except OSError:
        temporary.unlink(missing_ok=True)
        raise


def set_aside(path: Path) -> None:
    """Rename a broken file to ``<stem>.damaged-<time>``: the owner may still want to read it.

    Raises:
        OSError: it cannot be renamed now, so nothing may be written in its place.
    """
    log.warning("%s is damaged and is set aside", path.name)
    path.replace(path.with_suffix(f".damaged-{int(dt.datetime.now().timestamp())}"))


def delete_with_copies(path: Path) -> None:
    """Delete ``path`` for good, with its damaged copies that were set aside and a half-written one."""
    path.unlink(missing_ok=True)
    path.with_suffix(".tmp").unlink(missing_ok=True)
    for copy in path.parent.glob(f"{path.stem}.damaged-*"):
        copy.unlink(missing_ok=True)
