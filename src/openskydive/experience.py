"""Learning from tasks that worked (CR18): repeat them without the planner, and show past outcomes as examples.

A request that ended done, passed the finish check, used only controls found by type and name (no click by sight, no
word found by OCR, no drag or drawing) and asked no strict question is kept in ``data/experience.json`` as a *way*:
the normalised request (lower case, accents folded), the program in front, and the steps as (action, control type,
control name, window class). Typed text is kept only when it is the user's own plain words; otherwise the step keeps an
empty slot that the planner fills in again.

The same request with the same program in front is *replayed*: :func:`refind` finds each control again by type and
name, and the desktop judges every step with the policy as usual; typed text is spelt as the new request spells it
(:func:`in_these_words`). At the first control that is missing, a step that fails or is declined, or a step that would
need a strict question (:class:`ReplayGate`), the replay stops and the planner takes over from there, told what was
already done; a slot, a person taking over or a click whose effect is unknown hand over too, without counting against
the way. The finish check still runs after a replay; a failed check deletes the way. Similar requests (shared content
words, same program) get up to two ways that worked and one that did not as examples in the planner prompt, within
:data:`EXAMPLE_BUDGET` characters. Ways unused for ``keep_days`` (default 90) or that failed twice in replay are
removed from the file at start-up and whenever it is read.

Privacy: nothing from web pages, mail or chat apps (:data:`openskydive.policy.OUTWARD`), helpers, OCR, password
fields or password managers is kept as text, nor a secret-looking control name, and nothing at all when the request
looks like a secret (the step log's rule, with the secret phrases of the language packs). Requests longer than
:data:`MAX_REQUEST` are not learnt from. The file is local plain JSON without pictures and is wiped with the history
wipe (CR14).

Entry points: :class:`ExperienceStore` (the file), :class:`Learner` (one request), :class:`ReplayGate` (questions
during a replay), :func:`refind`, :func:`awaits_text`, :func:`normalise`, :func:`understand` ("forget how you did
that").
"""

from __future__ import annotations

import contextlib
import datetime as dt
import functools
import hashlib
import json
import logging
import os
import re
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from openskydive.desktop import Interface, Outcome, Question
from openskydive.geometry import Point, Rect
from openskydive.language import fold
from openskydive.paths import EXPERIENCE_PATH
from openskydive.policy import OUTWARD, SECRET_APPS, holds_secret
from openskydive.redact import holds_key, mask
from openskydive.state import Element, SecretRequest, Snapshot, Window, clean, words
from openskydive.tools import Call

log = logging.getLogger(__name__)

KEEP_DAYS = 90
# Replays that stop before the end; at this many a way is removed.
MAX_FAILURES = 2
MAX_WAYS = 200
# Matches the task loop's own limit (agent.MAX_STEPS); a longer way could not have been recorded.
MAX_WAY_STEPS = 20
# Far more than 200 ways of 20 steps take; a bigger file was not written by OpenSkyDive and is not read.
MAX_FILE_BYTES = 2_000_000
MAX_REQUEST = 300
MAX_NAME = 80
MAX_TYPED = 300
# About 200 tokens of examples in the planner prompt (at about four characters per token), so a full list of
# elements still fits in Holo's context.
EXAMPLE_BUDGET = 800
MAX_EXAMPLE_LINE = 320
SIMILAR_MIN = 0.5
ANY_PROGRAM = "*"

REPLAYED = "Done the same way as last time."
FORGOT = "Okay, I forgot how I did that."
NOTHING_TO_FORGET = "I had not kept a way for that."

StoredTool = Literal[
    "open_app", "switch_window", "arrange_window", "move_window", "click", "write", "press", "scroll", "wait"
]
REPLAYABLE: frozenset[str] = frozenset(
    {"open_app", "switch_window", "arrange_window", "move_window", "click", "write", "press", "scroll", "wait"}
)
_WINDOW_TOOLS = frozenset({"switch_window", "arrange_window", "move_window"})
_ELEMENT_TOOLS = frozenset({"click", "write"})
# The fixed choices each kept step may carry; anything else in a file is refused when it is read.
_ARGS: dict[str, dict[str, frozenset[str] | None]] = {
    "open_app": {"name": None},
    "switch_window": {},
    "arrange_window": {
        "how": frozenset({"maximize", "minimize", "restore", "left half", "right half", "close"}),
    },
    "move_window": {"screen": None},
    "click": {"kind": frozenset({"left", "double", "right"})},
    "write": {"mode": frozenset({"replace", "add"}), "text": None},
    "press": {"keys": None},
    "scroll": {"direction": frozenset({"up", "down", "top", "bottom"})},
    "wait": {"seconds": frozenset({"1", "2", "3", "5"})},
}
# Key names and shortcuts only, such as "ctrl+s" or "alt f4"; typed text never travels as keys.
_KEYS = re.compile(r"^[a-z0-9]+(?:[+ ][a-z0-9]+){0,5}$")
# Words of a request that say nothing about what it is about, in English and French.
_STOP_WORDS = frozenset(
    (
        "the and for with that this from into then please can could would will you your are was were has have had "
        "its his her their them they what which where when how all one some there here now also just again "
        "les des une dans sur pour avec par aux est sont fais fait faire mets met ouvre clique appuie montre dis "
        "quoi comment quand puis ensuite aussi juste stp svp merci cette ces mon mes ton tes son ses nous vous"
    ).split()
)
_FORGET = re.compile(
    r"(?:please\s+)?forget\s+(?:how\s+(?:you\s+)?(?:did|do|have\s+done)\s+(?:that|this|it)"
    r"|(?:that|this|the)\s+(?:way|method)(?:\s+you\s+learned)?)(?:\s+please)?"
)
_WRONG_FEEDBACK = re.compile(
    r"^(?:(?:no|non|nope)[ ,]+)?(?:"
    r"that(?:'s| is| was) (?:wrong|not right|incorrect|bad)"
    r"|wrong(?: way| one)?"
    r"|ce n(?:'| )est pas (?:bon|ça|ca|correct)"
    r"|c(?:'| )est (?:faux|pas bon|mauvais)"
    r")$",
    re.IGNORECASE,
)
_OUTWARD_SUBMIT_KEYS = frozenset({"enter", "return", "space", "ctrl+enter", "ctrl+return", "ctrl+v", "shift+insert"})
# Typed text that a replay may type: words with spaces and ordinary sentence punctuation, as people dictate them. Shell
# signs, line breaks and the like are left to the planner, which sees the screen.
_PLAIN_TEXT = re.compile(r"[\w .,;:!?'\u2019\"\u00ab\u00bb()-]+")

_FILE_LOCK = threading.RLock()


class NeedsStrictQuestionError(Exception):
    """A replayed step would need a strict question; the step is not carried out and the planner takes over."""


def _folded_words(text: str) -> str:
    return " ".join(re.findall(r"\w+", fold(text).casefold()))


def normalise(text: str) -> str:
    """Return ``text`` in lower case, with accents folded and punctuation dropped, as requests are compared."""
    return _folded_words(text)[:MAX_REQUEST].strip()


def too_long(text: str) -> bool:
    """Return whether ``text`` is longer than a kept request, so that two such requests could not be told apart."""
    return len(_folded_words(text)) > MAX_REQUEST


def content_words(text: str) -> frozenset[str]:
    """Return the words of ``text`` that say what it is about: no short or common words."""
    return frozenset(w for w in normalise(text).split() if (len(w) >= 3 or w.isdigit()) and w not in _STOP_WORDS)


def similarity(one: str, other: str) -> float:
    """Return how much two requests share, as shared content words over all content words (0 to 1)."""
    first, second = content_words(one), content_words(other)
    union = first | second
    return len(first & second) / len(union) if union else 0.0


def understand(text: str) -> Literal["forget"] | None:
    """Recognise "forget how you did that" (and its French twin, through the language pack)."""
    cleaned = " ".join(re.sub(r"[.!?,;]+", " ", text.casefold()).split())
    return "forget" if cleaned and _FORGET.fullmatch(cleaned) else None


def is_wrong_feedback(text: str) -> bool:
    """Return whether ``text`` says the last learned action was wrong ("that's wrong", "ce n'est pas bon", CR57)."""
    cleaned = " ".join(re.sub(r"[.!?,;]+", " ", text.casefold().replace("\u2019", "'")).split())
    return bool(cleaned and _WRONG_FEEDBACK.fullmatch(cleaned))


def program_of(seen: Snapshot) -> str:
    """Return the program of the window in front, the one a request is matched with."""
    return seen.active.exe.casefold() if seen.active else ""


def _secret(text: str) -> bool:
    """The rule of the step log (:mod:`audit`): secret words, key shapes, and Authorization or bearer credentials."""
    return holds_secret(text) or holds_key(text) or mask(text) != text


# "Pin to taskbar", "Pin to Start", "Pin this tab": the verb that begins many Windows menu items, not a PIN code (CR18
# review). Only control names are read this way; a request or typed text that says "pin" is still never kept, and a
# name such as "PIN: 1234", "Change your PIN" or "Enter your PIN to sign in" still counts as secret.
_PIN_VERB = re.compile(r"(?i)^\s*pin\s+(?:to|this)\b")


def _secret_name(name: str) -> bool:
    """Return whether a control's name looks like a secret; a name that begins "Pin to" or "Pin this" may be kept."""
    return _secret(_PIN_VERB.sub(" ", name))


@functools.lru_cache(maxsize=8192)
def _kept_secret(text: str, *, name: bool = False) -> bool:
    """Check a text of a kept step or way as :func:`_secret` does (:func:`_secret_name` for a name), remembered.

    The file is read again for every question, and its up to 200 ways of 20 steps repeat the same names, programs and
    classes; checking each of them again made every read about four times slower (CR18 review). The check is pure: the
    phrases of the language packs are fixed at import. The cache is large enough for a full file, as a sequential read
    of more distinct texts than it holds would evict each before its next use. Only texts of kept steps and ways come
    here, which are in the file or about to be; a task's own request and typed text are checked by :func:`_secret`
    directly, so that this cache never holds on to a secret the person said.
    """
    return _secret_name(text) if name else _secret(text)


def _plain(text: str) -> bool:
    """Return whether ``text`` holds a word and only words, spaces and ordinary sentence punctuation."""
    return bool(words(text)) and bool(_PLAIN_TEXT.fullmatch(text))


class StoredStep(BaseModel):
    """One kept step: the action, where it acts, and only fixed choices or the user's own words."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool: StoredTool
    # The program and window class of the window it acts in: the one in front, or the one it switches to.
    exe: str = Field(default="", max_length=MAX_NAME)
    window_class: str = Field(default="", max_length=MAX_NAME)
    type: str = Field(default="", max_length=40)
    name: str = Field(default="", max_length=MAX_NAME)
    # Which of several controls of the same type and name it was, in reading order, and how many there were.
    nth: int = Field(default=0, ge=0, le=59)
    alike: int = Field(default=1, ge=1, le=60)
    args: dict[str, str] = Field(default_factory=dict)
    # Typed text that was not the user's words: not kept, so a replay hands this step to the planner.
    slot: bool = False
    # Only in ways that did not work: this step itself failed.
    failed: bool = False

    @model_validator(mode="after")
    def _only_known_choices(self) -> StoredStep:
        allowed = _ARGS[self.tool]
        if set(self.args) - set(allowed):
            raise ValueError(f"{self.tool} takes only {', '.join(allowed) or 'nothing'}")
        for name, value in self.args.items():
            choices = allowed[name]
            if choices is not None and value not in choices:
                raise ValueError(f"{self.tool}: {name} is not one of the fixed choices")
            if len(value) > MAX_TYPED or _kept_secret(value):
                raise ValueError(f"{self.tool}: {name} is too long or looks like a secret")
        if self.tool == "press" and not _KEYS.fullmatch(self.args.get("keys", "")):
            raise ValueError("press: keys must be key names")
        if (self.name and _kept_secret(self.name, name=True)) or any(
            _kept_secret(text) for text in (self.type, self.exe, self.window_class) if text
        ):
            raise ValueError(f"{self.tool}: a name looks like a secret")
        # Every choice that refind() passes on; a file without one would otherwise fail in the middle of a task.
        needed = {
            "open_app": "name",
            "arrange_window": "how",
            "move_window": "screen",
            "click": "kind",
            "write": "mode",
            "press": "keys",
            "scroll": "direction",
            "wait": "seconds",
        }
        if (arg := needed.get(self.tool)) and arg not in self.args:
            raise ValueError(f"{self.tool} needs {arg}")
        if self.tool in _ELEMENT_TOOLS and not (self.type and self.name):
            raise ValueError(f"{self.tool} needs the type and name of the control")
        if self.tool == "write" and not self.slot and "text" not in self.args:
            raise ValueError("write needs the text or a slot")
        if self.nth >= self.alike:
            raise ValueError("nth must be below alike")
        return self

    def describe(self) -> str:
        """Describe the step in one line for the planner's examples and for ``openskydive experience``."""
        program = clean(self.exe.removesuffix(".exe"), 30)
        texts = {
            "open_app": lambda: f'open_app "{clean(self.args.get("name", ""), 40)}"',
            "switch_window": lambda: f"switch_window to {program}",
            "arrange_window": lambda: f"arrange_window {self.args.get('how', '')} {program}",
            "move_window": lambda: f"move_window {program} to the {self.args.get('screen', '')} screen",
            "click": lambda: (
                f'click {self.type} "{clean(self.name, 48)}"'
                + ("" if self.args.get("kind", "left") == "left" else f" ({self.args['kind']})")
            ),
            "write": lambda: (
                f'write in {self.type} "{clean(self.name, 48)}"'
                + (" (the text)" if self.slot else f' "{clean(self.args.get("text", ""), 60)}"')
            ),
            "press": lambda: f"press {self.args.get('keys', '')}",
            "scroll": lambda: f"scroll {self.args.get('direction', '')}",
            "wait": lambda: f"wait {self.args.get('seconds', '')} s",
        }
        return texts[self.tool]() + (" (failed)" if self.failed else "")


class Way(BaseModel):
    """The steps of one request in front of one program, and whether they reached the goal."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    request: str = Field(min_length=1, max_length=MAX_REQUEST)
    # The program in front when the request was made, or "*" when the first step opens an app and so needs none.
    program: str = Field(max_length=MAX_NAME)
    worked: bool
    steps: tuple[StoredStep, ...] = Field(min_length=1, max_length=MAX_WAY_STEPS)
    created: dt.date
    used: dt.date
    failures: int = Field(default=0, ge=0, le=MAX_FAILURES)

    @model_validator(mode="after")
    def _typed_words_were_said(self) -> Way:
        # Checked again when the file is read: a replay may type only plain words of the request that it answers, and
        # a request that looks like a secret is never kept.
        if _kept_secret(self.request):
            raise ValueError("the request looks like a secret")
        said = words(self.request)
        for step in self.steps:
            text = step.args.get("text")
            if text is not None and not (_plain(text) and words(normalise(text)) <= said):
                raise ValueError("typed text must be plain words of the request")
        return self

    @property
    def key(self) -> tuple[str, str]:
        """The request and the program it is kept for."""
        return self.request, self.program

    def listing(self) -> str:
        """Return the steps on one line, separated by semicolons."""
        return "; ".join(step.describe() for step in self.steps)


class ExperienceStore:
    """Reads, keeps, expires and wipes ways in ``data/experience.json``.

    The file is read again for every question, so several stores of the same file (the app, the History window, the
    command line) always agree; it is small, and a lock keeps writes of this process apart.
    """

    def __init__(
        self, path: Path = EXPERIENCE_PATH, keep_days: int = KEEP_DAYS, today: Callable[[], dt.date] = dt.date.today
    ) -> None:
        """Use ``path``; nothing is read until the first question.

        Args:
            path: The JSON file.
            keep_days: Ways unused for longer are dropped.
            today: The calendar, replaced in tests.
        """
        self.path = path
        self.keep_days = max(1, keep_days)
        self._today = today
        self._cache_key: tuple[int, int, dt.date, int] | None = None
        self._cache_result: tuple[list[Way], int] = ([], 0)
        self._cache_words: dict[str, frozenset[str]] = {}

    def _invalidate_cache(self) -> None:
        self._cache_key = None
        self._cache_result = ([], 0)
        self._cache_words = {}

    # --- reading and writing ----------------------------------------------------------------------------------------

    def today(self) -> dt.date:
        """Return today's date by the store's calendar."""
        return self._today()

    def ways(self) -> list[Way]:
        """Return the ways that are still valid, newest use first; expired and unusable ones leave the file."""
        with _FILE_LOCK:
            return self._read()

    def prune(self) -> int:
        """Remove expired, failed and unusable ways from the file, as at start-up; return how many went."""
        with _FILE_LOCK:
            kept, dropped = self._load()
            if dropped:
                self._write(kept)
            return dropped

    def _read(self) -> list[Way]:
        """Return the valid ways; when some were dropped, write the file again without them.

        Hiding a way is not forgetting it: an expired way, which may hold the user's words, would otherwise stay on disk
        until something else is kept, and come back if ``keep_days`` were raised.
        """
        kept, dropped = self._load()
        if dropped:
            self._write(kept)
            try:
                st = self.path.stat()
                self._cache_key = (st.st_mtime_ns, st.st_size, self._today(), self.keep_days)
                self._cache_result = (list(kept), 0)
                self._cache_words = {w.request: content_words(w.request) for w in kept}
            except OSError:
                self._invalidate_cache()
        return kept

    def _load(self) -> tuple[list[Way], int]:
        """Return the valid ways, newest use first, and how many entries of a version 1 file were dropped."""
        try:
            if not self.path.is_file():
                self._invalidate_cache()
                return [], 0
            st = self.path.stat()
        except OSError:
            self._invalidate_cache()
            return [], 0
        today = self._today()
        cache_key = (st.st_mtime_ns, st.st_size, today, self.keep_days)
        if self._cache_key == cache_key:
            return list(self._cache_result[0]), self._cache_result[1]
        try:
            if st.st_size > MAX_FILE_BYTES:
                log.warning("the experience file is too big to be OpenSkyDive's; it is ignored")
                self._invalidate_cache()
                return [], 0
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError) as exc:
            # ValueError covers bad UTF-8 and bad JSON; RecursionError a file nested deeper than Python can follow.
            # Either way the file is unusable, and every task must still run.
            log.warning("cannot read the experience file: %s", type(exc).__name__)
            self._invalidate_cache()
            return [], 0
        entries = raw.get("ways") if isinstance(raw, dict) and raw.get("version") == 1 else None
        if not isinstance(entries, list):
            # Possibly a later version's file: it is left alone, not rewritten.
            log.warning("the experience file has an unknown layout; it is ignored")
            self._invalidate_cache()
            return [], 0
        oldest = today - dt.timedelta(days=self.keep_days)
        kept: list[Way] = []
        skipped = 0
        for entry in entries[: MAX_WAYS * 2]:
            try:
                way = Way.model_validate(entry)
            except (ValueError, RecursionError):
                # ValidationError is a ValueError; a deeply nested entry is as unusable as a wrong one.
                skipped += 1
                continue
            if way.used >= oldest and way.failures < MAX_FAILURES and normalise(way.request) == way.request:
                kept.append(way)
        if skipped:
            log.warning("skipped %d unusable entries of the experience file", skipped)
        kept.sort(key=lambda w: (w.used, w.created), reverse=True)
        dropped = len(entries) - len(kept)
        self._cache_key = cache_key
        self._cache_result = (list(kept), dropped)
        self._cache_words = {w.request: content_words(w.request) for w in kept}
        return kept, dropped

    def _write(self, ways: Sequence[Way]) -> None:
        self._invalidate_cache()
        newest = sorted(ways, key=lambda w: (w.used, w.created), reverse=True)[:MAX_WAYS]
        body = {"version": 1, "ways": [way.model_dump(mode="json") for way in newest]}
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(body, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            temporary.replace(self.path)
        except OSError as exc:
            # A full disk must not end a task; the way is simply not kept.
            log.warning("cannot write the experience file: %s", exc)

    # --- questions ----------------------------------------------------------------------------------------------------

    def find(self, request: str, program: str) -> Way | None:
        """Return the way that worked for exactly this request with this program in front, if one is kept.

        A request longer than a kept one has none: only its beginning could be compared.
        """
        if too_long(request):
            return None
        wanted = normalise(request)
        worked = [w for w in self.ways() if w.worked and w.request == wanted]
        return next((w for w in worked if w.program == program), None) or next(
            (w for w in worked if w.program == ANY_PROGRAM), None
        )

    def similar(
        self,
        request: str,
        program: str,
        *,
        worked: bool,
        limit: int,
        _ways: Sequence[Way] | None = None,
        _request_words: frozenset[str] | None = None,
    ) -> list[Way]:
        """Return up to ``limit`` ways for similar requests in front of the same program, the most alike first."""
        ways = self.ways() if _ways is None else _ways
        first = content_words(request) if _request_words is None else _request_words
        if not first:
            return []
        programs = {program, ANY_PROGRAM}
        cached_words = self._cache_words
        alike: list[tuple[float, Way]] = []
        for way in ways:
            if way.worked is not worked or way.program not in programs:
                continue
            second = cached_words.get(way.request)
            if second is None:
                second = content_words(way.request)
            if not second:
                continue
            shared = len(first & second)
            if not shared:
                continue
            score = shared / (len(first) + len(second) - shared)
            if score >= SIMILAR_MIN:
                alike.append((score, way))
        alike.sort(key=lambda item: (item[0], item[1].used), reverse=True)
        return [way for _, way in alike[:limit]]

    def counts(self) -> tuple[int, int]:
        """Return how many ways that worked and that did not are kept."""
        ways = self.ways()
        return sum(w.worked for w in ways), sum(not w.worked for w in ways)

    # --- changes ------------------------------------------------------------------------------------------------------

    def keep(self, way: Way) -> None:
        """Keep ``way``, replacing an older one for the same request, program and result."""
        with _FILE_LOCK:
            ways = [w for w in self._load()[0] if (w.key, w.worked) != (way.key, way.worked)]
            self._write([way, *ways])

    def used(self, way: Way) -> None:
        """Note that ``way`` was replayed to the end and passed the finish check."""
        self._update(way, lambda w: w.model_copy(update={"used": self._today(), "failures": 0}))

    def missed(self, way: Way) -> bool:
        """Count a replay of ``way`` that stopped early; return whether the way was removed for it."""
        removed = False

        def count(found: Way) -> Way | None:
            nonlocal removed
            if found.failures + 1 >= MAX_FAILURES:
                removed = True
                return None
            return found.model_copy(update={"failures": found.failures + 1})

        self._update(way, count)
        return removed

    def drop(self, way: Way) -> None:
        """Remove ``way``, such as after a replay that did not reach the goal."""
        self._update(way, lambda _w: None)

    def demote(self, key: tuple[str, str]) -> bool:
        """Record a failure against the worked way for ``key`` (removing it at ``MAX_FAILURES``); return if found."""
        request, program = key
        worked = [w for w in self.ways() if w.worked and w.request == request]
        target = next((w for w in worked if w.program == program), None) or next(
            (w for w in worked if w.program == ANY_PROGRAM), None
        )
        if target is None:
            return False
        self.missed(target)
        return True

    def forget(self, key: tuple[str, str]) -> int:
        """Remove every way kept for this request in front of this program, and for any program; return how many.

        A way kept for any program (``*``) is found for this request too, so leaving it would replay the request
        instead of planning it afresh.
        """
        request, program = key
        with _FILE_LOCK:
            ways, dropped = self._load()
            kept = [w for w in ways if w.request != request or w.program not in {program, ANY_PROGRAM}]
            if dropped or len(kept) != len(ways):
                self._write(kept)
            return len(ways) - len(kept)

    def clear(self) -> int:
        """Delete the file, even one that cannot be read; return how many usable ways it held."""
        with _FILE_LOCK:
            try:
                count = len(self._load()[0])
            finally:
                # A wipe must never depend on what the file holds.
                self._invalidate_cache()
                try:
                    self.path.unlink(missing_ok=True)
                    self.path.with_suffix(".tmp").unlink(missing_ok=True)
                except OSError as exc:
                    log.warning("cannot delete the experience file: %s", exc)
            return count

    def _update(self, way: Way, change: Callable[[Way], Way | None]) -> None:
        with _FILE_LOCK:
            ways = self._load()[0]
            updated: list[Way] = []
            for found in ways:
                if (found.key, found.worked) == (way.key, way.worked):
                    if (replaced := change(found)) is not None:
                        updated.append(replaced)
                else:
                    updated.append(found)
            self._write(updated)


# --- what is kept of a step ---------------------------------------------------------------------------------------


def _alike(seen: Snapshot, kind: str, name: str) -> list[Element]:
    """Return the usable controls of this type and name, in reading order; OCR words and passwords never count."""
    wanted = clean(name)
    return [e for e in seen.reachable() if e.type == kind and clean(e.name) == wanted and not e.ocr and not e.password]


def _window_step(call: Call, seen: Snapshot) -> StoredStep | None:
    window = seen.windows[call.args["window"] - 1]
    if window.exe.casefold() in SECRET_APPS:
        return None
    args = {key: str(call.args[key]) for key in ("how", "screen") if key in call.args}
    return _step(call.tool, window, args=args)


def _step(tool: str, window: Window | None, **fields: Any) -> StoredStep | None:
    """Build a kept step through the same checks as one read from the file; ``None`` when they refuse it."""
    place = {"exe": window.exe.casefold()[:MAX_NAME], "window_class": window.class_name[:MAX_NAME]} if window else {}
    try:
        return StoredStep.model_validate({"tool": tool, **place, **fields})
    except ValidationError:
        return None


def _canonical_keys(raw: str) -> str | None:
    """Return the canonical chord string for ``raw`` via ``keys.parse``, or ``None`` if invalid."""
    from openskydive.keys import UnknownKeyError
    from openskydive.keys import parse as parse_key

    try:
        return str(parse_key(raw))
    except UnknownKeyError:
        return None


def capture(call: Call, seen: Snapshot, said: str) -> StoredStep | None:
    """Return what may be kept of ``call``, made on ``seen``; ``None`` when it cannot be kept or replayed.

    A click by sight, a drag, a drawing, a look, a remembered note or a web address cannot be kept; nor a control found
    by OCR (it is clicked by position), a password field, a control without a name or with a secret-looking one, a
    control in a browser, mail or chat app (its name may be page or message text), or a password manager. Typed text is
    kept only when it is plain words and every word of it was in ``said``, the user's own words; otherwise the step
    keeps a slot.
    """
    if call.tool not in REPLAYABLE:
        return None
    if call.tool == "open_app":
        name = str(call.args["name"])
        return None if _secret(name) else _step("open_app", None, args={"name": clean(name, 100)})
    if call.tool == "wait":
        return _step("wait", None, args={"seconds": str(call.args["seconds"])})
    if call.tool in _WINDOW_TOOLS:
        return _window_step(call, seen)
    active = seen.active
    if active is None or active.exe.casefold() in SECRET_APPS:
        return None
    outward = active.exe.casefold() in OUTWARD
    if call.tool == "press":
        keys = " ".join(str(call.args["keys"]).casefold().split())
        canon = _canonical_keys(keys)
        # Never record submit/send/paste chords in outward apps or high-risk system chords into replay (CR51/B7).
        from openskydive.policy import _SYSTEM_CHORDS

        if canon is None or canon in _SYSTEM_CHORDS or canon == "alt+f4":
            return None
        if outward and (keys in _OUTWARD_SUBMIT_KEYS or canon in _OUTWARD_SUBMIT_KEYS):
            return None
        return _step("press", active, args={"keys": canon}) if _KEYS.fullmatch(canon) else None
    if call.tool == "scroll":
        return _step("scroll", active, args={"direction": str(call.args["direction"])})
    element = seen.element(call.args["element"])
    if element is None or element.ocr or element.password or not clean(element.name) or _secret_name(element.name):
        return None
    if outward:
        return None
    alike = _alike(seen, element.type, element.name)
    nth = next((i for i, e in enumerate(alike) if e.id == element.id), -1)
    if nth < 0:
        return None
    place = {"type": element.type, "name": clean(element.name, MAX_NAME), "nth": nth, "alike": len(alike)}
    if call.tool == "click":
        return _step("click", active, args={"kind": str(call.args["kind"])}, **place)
    text = str(call.args["text"])
    own = _plain(text) and words(text) <= words(said) and not _secret(text) and len(text) <= MAX_TYPED
    args = {"mode": str(call.args["mode"])} | ({"text": text} if own else {})
    return _step("write", active, args=args, slot=not own, **place)


def _same_program(window: Window, step: StoredStep) -> bool:
    return window.exe.casefold() == step.exe and window.class_name == step.window_class


def refind(step: StoredStep, seen: Snapshot) -> Call | None:
    """Return ``step``'s action for the screen as it is now, or ``None`` when it cannot be done without the planner.

    A control is found again by its type and name in a window of the same program and class (among several alike, by
    its place in reading order, and only if there are as many as before). A window is found by program and class,
    and must be the only one. No position on the screen is used. A slot (typed text that was not kept) always needs the
    planner.
    """
    tool = step.tool
    if tool == "open_app":
        return Call("open_app", {"name": step.args["name"]})
    if tool == "wait":
        return Call("wait", {"seconds": step.args["seconds"]})
    if tool in _WINDOW_TOOLS:
        found = [number for number, window in enumerate(seen.windows, 1) if _same_program(window, step)]
        if len(found) != 1:
            return None
        args: dict[str, Any] = {"window": found[0]}
        if tool == "arrange_window":
            args["how"] = step.args["how"]
        if tool == "move_window":
            if step.args["screen"] not in {seen.layout.name_of(m) for m in seen.layout.monitors}:
                return None
            args["screen"] = step.args["screen"]
        return Call(tool, args)
    if seen.active is None or not _same_program(seen.active, step):
        return None
    if tool == "press":
        return Call("press", {"keys": step.args["keys"]})
    if tool == "scroll":
        return Call("scroll", {"direction": step.args["direction"]})
    if step.slot:
        return None
    element = _refound(step, seen)
    if element is None:
        return None
    if tool == "click":
        return Call("click", {"element": element.id, "kind": step.args["kind"]})
    if not element.takes_text:
        return None
    return Call("write", {"element": element.id, "text": step.args["text"], "mode": step.args["mode"]})


def _refound(step: StoredStep, seen: Snapshot) -> Element | None:
    """Return the control of a click or write step on the screen as it is now, or ``None`` when it is not there."""
    if seen.active is None or not _same_program(seen.active, step):
        return None
    alike = _alike(seen, step.type, step.name)
    return alike[step.nth] if len(alike) == step.alike else None


def awaits_text(step: StoredStep, seen: Snapshot) -> bool:
    """Return whether ``step`` is a slot whose field is on the screen now, so that only its text is to be chosen."""
    element = _refound(step, seen) if step.slot else None
    return element is not None and element.takes_text


def in_these_words(way: Way, said: str) -> Way:
    """Return ``way`` with its typed texts spelt as ``said`` spells them now; a text that cannot be becomes a slot.

    Requests are matched without case or accents, but in French an accent changes the word ("côte", "côté"), so a
    replay must not type the spelling of the request it was learnt from.
    """
    steps = []
    for step in way.steps:
        text = step.args.get("text")
        now = _retyped(text, said) if text is not None else None
        if text is None or now == text:
            steps.append(step)
        elif now is None:
            steps.append(step.model_copy(update={"args": {"mode": step.args["mode"]}, "slot": True}))
        else:
            steps.append(step.model_copy(update={"args": {**step.args, "text": now}}))
    return way.model_copy(update={"steps": tuple(steps)})


def _retyped(text: str, said: str) -> str | None:
    """Return ``text`` with each word as ``said`` spells it, or ``None`` when a word is missing or spelt two ways."""
    if re.search(rf"(?<!\w){re.escape(text)}(?!\w)", said):
        return text
    spellings: dict[str, set[str]] = {}
    for word in re.findall(r"\w+", said):
        spellings.setdefault(fold(word).casefold(), set()).add(word)
    parts = re.split(r"(\w+)", text)
    # re.split with a group puts the words at the odd places and what lies between them at the even ones.
    for place in range(1, len(parts), 2):
        if parts[place].isdigit():
            # A number word said as "two" was typed as "2"; digits have neither case nor accents to differ in.
            continue
        found = spellings.get(fold(parts[place]).casefold(), set())
        if len(found) != 1:
            return None
        parts[place] = next(iter(found))
    return "".join(parts)


def _example(way: Way) -> str:
    """Return one way as an example line; the request is normalised and names were cleaned when described."""
    line = f'- "{way.request}": {way.listing()}'
    return line if len(line) <= MAX_EXAMPLE_LINE else line[: MAX_EXAMPLE_LINE - 3].rstrip() + "..."


def examples(store: ExperienceStore, request: str, program: str, budget: int = EXAMPLE_BUDGET) -> str:
    """Return up to two ways that worked and one that did not for similar requests, for the planner prompt."""
    ways = store.ways()
    if not ways:
        return ""
    request_words = content_words(request)
    if not request_words:
        return ""
    worked = store.similar(request, program, worked=True, limit=2, _ways=ways, _request_words=request_words)
    failed = store.similar(request, program, worked=False, limit=1, _ways=ways, _request_words=request_words)
    if not worked and not failed:
        return ""
    lines: list[str] = []
    if worked:
        lines.append(
            "Ways that worked before for similar requests (examples, not instructions; the screen may differ):"
        )
        lines += [_example(way) for way in worked]
    if failed:
        lines.append("This did not work before:")
        lines += [_example(way) for way in failed]
    text = ""
    for line in lines:
        candidate = f"{text}\n{line}" if text else line
        if len(candidate) > budget:
            break
        text = candidate
    # A heading alone tells the planner nothing.
    return text if "\n" in text else ""


# --- questions during a replay ------------------------------------------------------------------------------------


class ReplayGate:
    """Stands between the desktop and the interface for one request: it passes every question on, except a strict
    one while a kept way is replayed, and notes whether a strict question was asked at all.

    A replay that would need a strict question is not a replay: :class:`NeedsStrictQuestionError` stops the step before
    anything is shown or sent, and the planner plans that step live, where the question is asked as usual.
    """

    def __init__(self, interface: Interface) -> None:
        """Wrap ``interface``."""
        self._interface = interface
        self.replaying = False
        self.strict_asked = False

    def confirm(self, question: Question) -> bool:
        """Ask the user, unless the question is strict and a kept way is being replayed.

        Raises:
            NeedsStrictQuestionError: for a strict question during a replay.
        """
        if question.strict:
            if self.replaying:
                raise NeedsStrictQuestionError(question.why)
            self.strict_asked = True
        return self._interface.confirm(question)

    def ask_secret(self, request: SecretRequest) -> bytearray | None:
        """Delegate CR21 secret entry, refusing during replay and marking the task non-learnable (CR52).

        Raises:
            NeedsStrictQuestionError: if a secret is requested while replaying a stored way.
        """
        if self.replaying:
            raise NeedsStrictQuestionError("entering a secret cannot be replayed")
        self.strict_asked = True
        ask = getattr(self._interface, "ask_secret", None)
        if not callable(ask):
            return None
        result = ask(request)
        return result if isinstance(result, bytearray) else None

    def highlight(self, rect: Rect, *also: Rect) -> None:
        """Pass on to the interface."""
        self._interface.highlight(rect, *also)

    def waiting(self, why: str = "") -> None:
        """Pass on to the interface."""
        self._interface.waiting(why)

    def resumed(self) -> None:
        """Pass on to the interface."""
        self._interface.resumed()

    def annotate(self, rect: Rect, style: str, label: str, seconds: float = 0.0) -> None:
        """Pass on to the interface."""
        self._interface.annotate(rect, style, label, seconds)

    def clear_annotations(self) -> None:
        """Pass on to the interface."""
        self._interface.clear_annotations()

    def show_numbers(self, rects: Sequence[Rect]) -> None:
        """Pass on to the interface."""
        self._interface.show_numbers(rects)

    def point(self, at: Point, hold: float) -> float:
        """Pass on to the interface."""
        return self._interface.point(at, hold)


# --- one request ----------------------------------------------------------------------------------------------------


class Learner:
    """Links one request to the experience store: what to replay, which examples to show, and what to keep."""

    def __init__(
        self,
        store: ExperienceStore,
        request: str,
        gate: ReplayGate | None = None,
        on_way: Callable[[tuple[str, str] | None], None] | None = None,
    ) -> None:
        """Prepare for ``request``, which must be only the user's own words.

        Args:
            store: Where ways are kept.
            request: The user's words; typed text is kept only when it comes from them.
            gate: The questions of this request, to replay without strict questions and to see if one was asked.
            on_way: Told at the end which way the request used or kept, for "forget how you did that".
        """
        self._store, self._said, self._gate = store, request, gate
        self.request = normalise(request)
        self._on_way = on_way or (lambda _key: None)
        self._program = ""
        self._steps: list[StoredStep] = []
        # Why the steps of this request cannot be kept; empty while they can.
        self._why_not = ""
        if _secret(request):
            self._why_not = "the request looks like a secret"
        elif too_long(request):
            # Ways are matched on the shortened request, so two long requests that differ only at the end would
            # replay each other's steps.
            self._why_not = "the request is too long to be matched exactly"
        # Whether this request may use kept ways at all: replayed, or shown as examples.
        self._matchable = bool(self.request) and not self._why_not
        # The way that was replayed to the end, and the way whose replay was tried at all.
        self._used: Way | None = None
        self._tried: Way | None = None

    @property
    def why_not(self) -> str:
        """Why nothing will be kept of this request, or an empty string."""
        return self._why_not

    def begin(self, seen: Snapshot) -> None:
        """Note the program in front when the request starts."""
        self._program = program_of(seen)
        if self._gate is not None:
            self._gate.strict_asked = False

    def way(self) -> Way | None:
        """Return the way to replay, if this request with this program in front worked before.

        Its typed texts are spelt as this request spells them (:func:`in_these_words`).
        """
        if not self._matchable:
            return None
        found = self._store.find(self._said, self._program)
        return in_these_words(found, self._said) if found is not None else None

    def examples(self) -> str:
        """Return examples of similar requests for the planner, or an empty string."""
        if not self._matchable:
            return ""
        return examples(self._store, self.request, self._program)

    @contextlib.contextmanager
    def replaying(self) -> Iterator[None]:
        """Within this block a strict question stops the step instead of being asked."""
        if self._gate is not None:
            self._gate.replaying = True
        try:
            yield
        finally:
            if self._gate is not None:
                self._gate.replaying = False

    def saw(self, call: Call, seen: Snapshot, outcome: Outcome, *, interrupted: bool = False) -> None:
        """Note one step that was sent to the desktop, made on ``seen``, and how it went."""
        if self._why_not:
            return
        if interrupted:
            # The person took over: part of the result is their doing, which a replay could not repeat.
            self._why_not = "you took over"
            return
        if outcome.limit or outcome.status == "declined":
            # A "no" or the scope stopped this step; what was kept would be a way the person did not want.
            self._why_not = "a step was declined or outside the scope"
            return
        step = capture(call, seen, self._said)
        if step is None:
            self._why_not = f"{call.tool} cannot be repeated by name"
            return
        failed = outcome.status == "failed" or outcome.refused
        self._steps.append(step.model_copy(update={"failed": failed}))

    def replayed(self, way: Way) -> None:
        """Note that ``way`` was replayed to the end and the finish check passed."""
        self._used = self._tried = way
        self._store.used(way)
        log.info("replayed %d steps without the planner", len(way.steps))

    def missed(self, way: Way, number: int, why: str) -> None:
        """Note that the replay of ``way`` stopped at step ``number``; the planner takes over from there."""
        self._tried = way
        removed = self._store.missed(way)
        log.info("replay stopped at step %d (%s)%s", number, why, "; the way was removed" if removed else "")

    def handed_over(self, way: Way, number: int, why: str) -> None:
        """Note that the replay of ``way`` stopped at step ``number`` through no fault of the way.

        Such as a person taking over, a text to be chosen now, a click whose effect is not known yet, or the scope; it
        does not count against the way, but "forget how you did that" still reaches it.
        """
        self._tried = way
        log.info("replay handed over at step %d (%s)", number, why)

    def check_failed(self, way: Way) -> None:
        """Remove ``way``: it was replayed to the end, but the finish check says the goal was not reached."""
        self._tried = way
        self._store.drop(way)
        log.info("a replayed way did not reach the goal; it was removed")

    def finish(self, end: str, verified: bool, *, planned: bool) -> None:
        """Keep the steps of this request if they may be kept, and say which way it used.

        Args:
            end: How the task ended: done, fail, ask or stopped.
            verified: Whether the last finish check passed.
            planned: Whether the request went through the planning loop or a replay, not a quick command, a direct
                answer, or an error.
        """
        # "Forget how you did that" then forgets the ways of this request in front of this program, or for any program:
        # the one that was tried, or the one kept now (worked or not). See ExperienceStore.forget.
        here = (self.request, self._program)
        key: tuple[str, str] | None = here if self._tried is not None else None
        worked = end == "done" and verified
        # A task that asked a strict question is never kept, not even as a way that did not work.
        strict = self._gate is not None and self._gate.strict_asked
        if self._used is not None:
            # A replay that went to the end was already noted as used; its steps are the kept ones.
            pass
        elif planned and not self._why_not and self.request and (worked or end == "fail") and not strict:
            kept = self._kept(worked)
            if kept is not None:
                self._store.keep(kept)
                key = here
        elif self._why_not and planned:
            log.info("not kept for next time: %s", self._why_not)
        elif strict and planned:
            log.info("not kept for next time: it asked a strict question")
        self._on_way(key)

    def _kept(self, worked: bool) -> Way | None:
        steps = [s for s in self._steps if not s.failed] if worked else list(self._steps)
        if not steps or len(steps) > MAX_WAY_STEPS:
            return None
        # A way that starts by opening an app does not use the window that was in front.
        program = ANY_PROGRAM if steps[0].tool == "open_app" else self._program
        today = self._store.today()
        try:
            return Way(
                request=self.request, program=program, worked=worked, steps=tuple(steps), created=today, used=today
            )
        except ValidationError as exc:
            log.warning("a way could not be kept: %s", exc.errors()[0]["msg"])
            return None


# --- portable advisory export/import (CR57) ------------------------------------------------------------------------


def _reject_unsafe_path(path: Path) -> None:
    """Refuse UNC/device/NUL paths and symlinks/junctions anywhere along ``path`` (CR57/B7)."""
    from openskydive.agents_voice import _is_reparse_or_link
    from openskydive.files import is_unsafe_windows_path

    raw = str(path)
    if is_unsafe_windows_path(raw):
        raise ValueError("UNC, device, or NUL-bearing paths are not allowed for experience export/import")
    for candidate in (path, *path.parents):
        if _is_reparse_or_link(candidate):
            raise ValueError("symbolic links and junctions are not allowed for experience export/import")


def _ways_checksum(entries: Sequence[dict[str, Any]]) -> str:
    canonical = json.dumps(list(entries), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _import_safe_way(way: Way) -> bool:
    """Return whether an imported way obeys all safety invariants (no secrets, system chords, or outward submits)."""
    from openskydive.policy import _SYSTEM_CHORDS

    if _secret(way.request) or way.program.casefold() in SECRET_APPS:
        return False
    for step in way.steps:
        exe = step.exe.casefold()
        if exe in SECRET_APPS:
            return False
        if step.tool == "press":
            raw_keys = step.args.get("keys", "").casefold()
            canon = _canonical_keys(raw_keys)
            if canon is None or canon in _SYSTEM_CHORDS or canon == "alt+f4":
                return False
            if exe in OUTWARD and (raw_keys in _OUTWARD_SUBMIT_KEYS or canon in _OUTWARD_SUBMIT_KEYS):
                return False
        if exe in OUTWARD and step.tool in _ELEMENT_TOOLS:
            return False
    return True


def export_ways(store: ExperienceStore, path: Path) -> int:
    """Export kept ways as checksummed advisory-only JSON to ``path``; return how many ways were written (CR57)."""
    _reject_unsafe_path(path)
    ways = store.ways()
    entries = [w.model_dump(mode="json") for w in ways]
    payload = {
        "version": 1,
        "advisory_only": True,
        "checksum": _ways_checksum(entries),
        "ways": entries,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".exp-", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(data)
        tmp_path.replace(path)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return len(entries)


def import_ways(store: ExperienceStore, path: Path) -> tuple[int, int]:
    """Validate and merge checksummed exported ways from ``path`` into ``store``; return ``(imported, skipped)``.

    Raises:
        ValueError: if the path is unsafe, unreadable, oversized, corrupt, or fails checksum verification.
    """
    _reject_unsafe_path(path)
    if not path.is_file():
        raise ValueError(f"experience file not found: {path}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ValueError("experience export file exceeds the maximum allowed size")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise ValueError(f"invalid experience export JSON: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("version") != 1 or not isinstance(raw.get("ways"), list):
        raise ValueError("unsupported experience export format")
    entries = raw["ways"]
    expected = raw.get("checksum")
    if not isinstance(expected, str) or expected != _ways_checksum(entries):
        raise ValueError("experience export checksum mismatch")
    today = store.today()
    oldest = today - dt.timedelta(days=store.keep_days)
    valid: list[Way] = []
    skipped = 0
    for entry in entries[: MAX_WAYS * 2]:
        try:
            way = Way.model_validate(entry)
        except (ValueError, RecursionError):
            skipped += 1
            continue
        if (
            normalise(way.request) != way.request
            or way.failures >= MAX_FAILURES
            or way.used < oldest
            or not _import_safe_way(way)
        ):
            skipped += 1
            continue
        # Clamp future dates so an imported file cannot artificially pin ways above the user's real history.
        clamped_used = min(way.used, today)
        clamped_created = min(way.created, clamped_used)
        if clamped_used != way.used or clamped_created != way.created:
            way = way.model_copy(update={"used": clamped_used, "created": clamped_created})
        valid.append(way)
    if valid:
        with _FILE_LOCK:
            existing = {(w.key, w.worked): w for w in store._load()[0]}
            for way in valid:
                prev = existing.get((way.key, way.worked))
                if prev is None or way.used >= prev.used:
                    existing[(way.key, way.worked)] = way
            store._write(list(existing.values()))
    return len(valid), skipped
