"""Saved routines: a name for one or more requests, such as "good night" for "minimize everything".

Only the user's own requests create, run or delete routines; nothing that a model or a page says gets here. A routine
keeps plain requests, not clicks. Each is carried out as if the user had just said it, so every check applies again.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from openskydive.language import fold
from openskydive.paths import ROUTINES_PATH
from openskydive.state import word_list

log = logging.getLogger(__name__)

MAX_ROUTINES = 50
MAX_REQUESTS = 10
MAX_REQUEST = 600
MAX_NAME_WORDS = 6
MAX_NAME = 48
# These words answer questions, stop tasks or repeat commands, and must keep doing so.
_RESERVED = frozenset({"yes", "no", "ok", "okay", "stop", "again", "more", "cancel", "undo"})

_POLITE = r"(?:(?:please|can you|could you|ok|okay)[ ,]+)*"
_SAVE_LAST = re.compile(
    _POLITE + r"(?:save|keep|remember) (?:that|this|it|what i (?:just )?said|(?:the |my )?last (?:(?P<count>\w+) )?"
    r"requests?) as (?:a |the |my )?(?:new )?routine,?(?: (?:called|named))?,? (?P<name>.+)",
    re.IGNORECASE,
)
_WHEN_I_SAY = re.compile(
    _POLITE + r"when(?:ever)? i say (?P<name>.+?)(?: ?[,:;] ?(?:then )?| then )(?P<what>.+)", re.IGNORECASE | re.DOTALL
)
_MAKE = re.compile(
    _POLITE + r"(?:make|create|save|add|set up) (?:a |the |my )?(?:new )?routine,? ?(?:called |named )?(?P<name>.+?)"
    r"(?: ?[,:;] ?| that | to | which )(?:then )?(?P<what>.+)",
    re.IGNORECASE | re.DOTALL,
)
_RUN = re.compile(
    _POLITE + r"(?:run|start|do|play|launch) (?:the |my )?(?:routine (?:called |named )?(?P<after>.+)|(?P<before>.+) "
    r"routine)",
    re.IGNORECASE,
)
_DELETE = re.compile(
    _POLITE + r"(?:delete|forget|remove) (?:the |my )?(?:routine (?:called |named )?(?P<after>.+)|(?P<before>.+) "
    r"routine)",
    re.IGNORECASE,
)
_LIST = re.compile(
    _POLITE + r"(?:(?:list|show(?: me)?|tell me|read)(?: all)?(?: of)? (?:my |the )?(?:saved )?routines|"
    r"(?:what|which) routines (?:do i have|are there|have i saved|do you know)|what are my (?:saved )?routines)",
    re.IGNORECASE,
)

Kind = Literal["save last", "save", "run", "delete", "list"]


class RoutineError(ValueError):
    """The routine cannot be saved; the message says why, for the user."""


@dataclass(frozen=True)
class Command:
    """What the user wants to do with routines."""

    kind: Kind
    name: str = ""
    what: str = ""
    count: int = 1


def routine_name(text: str) -> str:
    """Return ``text`` as a name: lower-case words without accents, so that speech and typing find the same routine."""
    return " ".join(re.findall(r"[\w']+", fold(text).casefold()))


class Routines:
    """The saved routines, kept in one readable file."""

    def __init__(self, path: Path = ROUTINES_PATH, is_secret: Callable[[str], bool] = lambda _text: False) -> None:
        """Use ``path``; requests for which ``is_secret`` is true are not saved."""
        self._path, self._is_secret = path, is_secret

    def load(self) -> dict[str, list[str]]:
        """Return all routines by name. A damaged file counts as empty, entry by entry."""
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("the routines cannot be read: %s", type(exc).__name__)
            return {}
        found: dict[str, list[str]] = {}
        for name, requests in stored.items() if isinstance(stored, dict) else ():
            if isinstance(requests, list) and requests and all(isinstance(r, str) and r.strip() for r in requests):
                found[routine_name(name)] = [r[:MAX_REQUEST] for r in requests[:MAX_REQUESTS]]
        return found

    def save(self, name: str, requests: Sequence[str]) -> bool:
        """Save ``requests`` under ``name`` and return whether an older routine was replaced.

        Raises:
            RoutineError: if the name or a request cannot be used, or there are too many.
        """
        name = routine_name(name)
        if not name or name in _RESERVED or len(name) > MAX_NAME or len(name.split()) > MAX_NAME_WORDS:
            raise RoutineError("That name does not work. Choose one to six words, and not a word like stop or yes")
        requests = [" ".join(r.split()) for r in requests]
        if not requests or not all(requests):
            raise RoutineError("There is nothing to save yet")
        if len(requests) > MAX_REQUESTS or any(len(r) > MAX_REQUEST for r in requests):
            raise RoutineError("That is too long for a routine")
        if any(self._is_secret(r) for r in requests):
            raise RoutineError("I do not save passwords, payment details or secrets")
        routines = self.load()
        replaced = name in routines
        if not replaced and len(routines) >= MAX_ROUTINES:
            raise RoutineError(f"There are {MAX_ROUTINES} routines already. Delete one first")
        self._write({**routines, name: requests})
        return replaced

    def delete(self, name: str) -> bool:
        """Delete a routine and return whether there was one."""
        routines = self.load()
        if routines.pop(routine_name(name), None) is None:
            return False
        self._write(routines)
        return True

    def _write(self, routines: dict[str, list[str]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._path.with_suffix(".tmp")
        temporary.write_text(json.dumps(routines, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(self._path)


def understand(request: str, known: Sequence[str]) -> Command | None:
    """Return what ``request`` asks for, or ``None`` if it has nothing to do with routines.

    Args:
        request: The user's words.
        known: Names of the saved routines; saying just a name runs it.
    """
    text = request.strip().rstrip(".!? ")
    if routine_name(text) in known:
        return Command("run", routine_name(text))
    if found := _SAVE_LAST.fullmatch(text):
        return Command("save last", routine_name(found["name"]), count=_count(found["count"]))
    if found := _WHEN_I_SAY.fullmatch(text) or _MAKE.fullmatch(text):
        return Command("save", routine_name(found["name"]), found["what"].strip(" \"'"))
    if found := _DELETE.fullmatch(text):
        return Command("delete", routine_name(found["after"] or found["before"]))
    if _LIST.fullmatch(text):
        return Command("list")
    if found := _RUN.fullmatch(text):
        return Command("run", routine_name(found["after"] or found["before"]))
    return None


def _count(word: str | None) -> int:
    """Read the number in "the last three requests"; anything unclear counts as one."""
    digits = "".join(word_list(word or ""))
    return min(int(digits), MAX_REQUESTS) if digits.isdecimal() and int(digits) else 1


def spoken_list(routines: dict[str, list[str]]) -> str:
    """Describe the routines in a sentence or two."""
    if not routines:
        return 'You have no routines yet. Say, for example: when I say "good night", minimize all windows.'
    parts = [f'"{name}": {", then ".join(requests)}' for name, requests in routines.items()]
    return f"You have {len(parts)} routine{'s' if len(parts) > 1 else ''}. {'. '.join(parts)}."
