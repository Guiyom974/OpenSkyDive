"""What all jobs share: questions, approvals, checks, backups, the undo list and the journal for resuming.

A job is a function ``run(job) -> Result``. When it needs an answer it raises :class:`NeedAnswer`; the bar shows the
question, and the app sends the same request again with the question and the answer attached (see ``OpenSkyDive._heard``
in :mod:`openskydive.app`). The job then runs from the start and finds its answer by the text of the question. That
stays safe because of one rule that :class:`Job` enforces: every question comes before the first change. What a job read
before the question is kept in :attr:`Job.memo`, so "this window" still means the window that was in front at first.

Answers in the text of a request only choose between things. Deleting, sending and typing into other programs are
approved through :meth:`Job.approve`, which asks at the bar and takes no answer from a request, a phone or an agent.
"""

from __future__ import annotations

import datetime as dt
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypeVar

from openskydive.agent import Result
from openskydive.desktop import Question
from openskydive.downloads import safe_name
from openskydive.limits import Constraints
from openskydive.paths import DATA_DIR
from openskydive.state import clean, word_list, words

if TYPE_CHECKING:
    from openskydive.jobs.world import World

log = logging.getLogger(__name__)

T = TypeVar("T")

JOBS_DIR = DATA_DIR / "jobs"
MAX_OPTIONS = 9
MAX_QUESTION = 420
# How often the same thing is asked when the answer does not fit, before the job gives up.
MAX_TRIES = 3
# Undo lists and journals name files or people, so they are not kept longer than needed.
KEEP_DAYS = 30

_ANSWER = re.compile(r'\(You asked: "(?P<question>.*?)" The user answered: "(?P<answer>.*?)"\)', re.DOTALL)
_YES = words("yes yeah yep ok okay sure fine ahead proceed oui accord allez vas")
_NO = words("no nope not don't cancel stop never non annule arrête laisse")
_ORDINALS = {
    "first": 0, "second": 1, "third": 2, "fourth": 3, "fifth": 4, "sixth": 5,
    "premier": 0, "première": 0, "deuxième": 1, "troisième": 2, "quatrième": 3,
}  # fmt: skip


class JobError(RuntimeError):
    """The job cannot go on; the message is for the user and says what was left unchanged."""


class NeedAnswer(Exception):  # noqa: N818 - not an error: the job waits for the user
    """The job cannot go on before the user has answered ``question``."""

    def __init__(self, question: str, detail: str = "") -> None:
        """Keep the question and what the bar shows below it, such as numbered choices."""
        super().__init__(question)
        self.question, self.detail = question, detail


def split_answers(goal: str) -> tuple[str, dict[str, str]]:
    """Return the request without its follow-up questions, and the answer to each question."""
    found = list(_ANSWER.finditer(goal))
    base = goal[: found[0].start()].rstrip() if found else goal
    # The app puts ". " between the request and the first question.
    base = base.removesuffix(".").strip() if found else base.strip()
    return base, {m["question"]: m["answer"].strip() for m in found}


def yes_or_no(text: str) -> bool | None:
    """Return whether ``text`` agrees; ``None`` if it says neither or both."""
    said = words(text)
    no = bool(said & _NO)
    # "do it" agrees, but its words are also in "don't do it".
    yes = bool(said & _YES) or (not no and "do it" in " ".join(word_list(text)))
    return yes if yes != no else None


def picked(answer: str, options: Sequence[str]) -> int | None:
    """Return which option an answer means: by number, by "the first one", or by words that only one option has."""
    text = answer.casefold().strip().rstrip(".!")
    exact = [i for i, option in enumerate(options) if option.casefold() == text]
    if len(exact) == 1:
        return exact[0]
    said = word_list(re.sub(r"\b(\d+)(?:st|nd|rd|th)\b", r"\1", text))
    numbers = {int(w) - 1 for w in said if w.isdigit() and len(w) < 3} | {_ORDINALS[w] for w in said if w in _ORDINALS}
    if "last" in said or "dernier" in said:
        numbers.add(len(options) - 1)
    if len(numbers) == 1 and len(said) <= 4:
        number = numbers.pop()
        if 0 <= number < len(options):
            return number
        # "The 31st" is no place in the list, but the date in one of the options.
    # Words that every option has, such as the shared part of file names, decide nothing.
    names = [words(option) for option in options]
    scores = [len(set(said) & name) for name in names]
    best = max(scores, default=0)
    return scores.index(best) if best and scores.count(best) == 1 else None


@dataclass
class Job:
    """One request being carried out as a job."""

    goal: str
    world: World
    # The owner's own words, for the rules; a phone or an agent has none.
    said: str = ""
    answers: dict[str, str] = field(default_factory=dict)
    # What was read before a question, kept until the job ends; the runner hands the same dictionary to the next run.
    memo: dict[str, Any] = field(default_factory=dict)
    checks: list[tuple[str, bool]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    _changed: bool = False

    # --- 1. settle what is unclear ------------------------------------------------------------------------------------

    def once(self, key: str, read: Callable[[], T]) -> T:
        """Return what ``read`` found the first time, also after a question ("this window" must stay the same one)."""
        if key not in self.memo:
            self.memo[key] = read()
        value: T = self.memo[key]
        return value

    def ask(self, question: str, detail: str = "") -> str:
        """Return the user's answer to ``question``.

        Raises:
            NeedAnswer: if there is none yet.
            RuntimeError: if something was changed already; the job would do it twice.
        """
        question = _one_line(question)
        if question in self.answers:
            return self.answers[question]
        if self._changed:
            raise RuntimeError("a job may ask only before its first change")
        raise NeedAnswer(question, detail)

    def understand(self, question: str, read: Callable[[str], T | None], detail: str = "") -> T:
        """Ask until ``read`` makes sense of the answer, at most :data:`MAX_TRIES` times.

        Raises:
            JobError: if no answer made sense.
        """
        for number in range(MAX_TRIES):
            # Each try needs a text of its own: answers are found by the text of their question.
            lead = ("", "I did not get that. ", "Sorry, once more. ")[number]
            value = read(self.ask(f"{lead}{question}", detail))
            if value is not None:
                return value
        raise JobError("I could not make out your answer, so I changed nothing")

    def choose(self, question: str, options: Sequence[str]) -> int:
        """Return the number of the option that the user means; a single option needs no question."""
        if not options:
            raise JobError("there is nothing to choose from")
        if len(options) == 1:
            return 0
        shown = [clean(option, 110) for option in options[:MAX_OPTIONS]]
        detail = "\n".join(f"{i}. {option}" for i, option in enumerate(shown, 1))
        return self.understand(question, lambda answer: picked(answer, shown), detail)

    def go_ahead(self, question: str, detail: str) -> bool:
        """Show a preview and wait for "go ahead" or "no"; for changes that can be undone.

        A request that did not come from the person at the PC is approved at the bar instead.
        """
        if self.world.origin:
            return self.approve(question, "this was asked from elsewhere", strict=True)
        return self.understand(f"{question} Say go ahead or no.", yes_or_no, detail)

    # --- 2. a way back ------------------------------------------------------------------------------------------------

    def changing(self) -> None:
        """Note that the job changes something from here on; no question in the text of the request comes after this."""
        self.world.check()
        self._changed = True

    def backup(self, path: Path) -> Path:
        """Copy ``path`` next to itself before it is changed, and check the copy.

        Raises:
            JobError: if the copy cannot be made; then nothing may be changed.
        """
        copy = free_path(path.with_name(f"{path.stem}.backup-{self.world.now():%Y%m%d-%H%M%S}{path.suffix}"))
        try:
            shutil.copy2(path, copy)
            same = digest(copy) == digest(path)
        except OSError as exc:
            raise JobError(f"I could not back up {path.name}, so I changed nothing") from exc
        if not same:
            raise JobError(f"the backup of {path.name} is not the same as the file, so I changed nothing")
        return copy

    # --- 3. check the result ------------------------------------------------------------------------------------------

    def check(self, what: str, ok: bool) -> bool:
        """Note the outcome of a check; a failed one makes the whole job end as failed."""
        self.checks.append((what, ok))
        log.info("job check %s", "passed" if ok else "FAILED")
        return ok

    def note(self, text: str) -> None:
        """Add a line to the report, such as what was left out."""
        self.notes.append(text)

    def done(self, message: str, detail: Iterable[str] = ()) -> Result:
        """Return the end of the job with its checks; it is done only if every check passed."""
        failed = [what for what, ok in self.checks if not ok]
        lines = [*detail, *self.notes, *(f"{'Checked' if ok else 'CHECK FAILED'}: {what}" for what, ok in self.checks)]
        if failed:
            message = f"{message} But a check failed: {failed[0]}."
        return Result("fail" if failed else "done", message, detail="\n".join(lines), stays=True)

    # --- 4. ask at the point of no return -----------------------------------------------------------------------------

    def approve(self, question: str, why: str, *, strict: bool = False) -> bool:
        """Ask at the bar and wait for yes or no.

        Args:
            question: What will happen, with the names and numbers that matter.
            why: Why it is asked.
            strict: Only a click or Enter at the PC counts, not a spoken yes; for everything that leaves this computer.
        """
        text = clean(question, MAX_QUESTION).replace('"', "'")
        strict = strict or bool(self.world.origin)
        # ``lasting``: a pause of the ordinary confirmations never answers for a job.
        return self.world.confirm(Question(text, why, strict, lasting=True))

    def forbidden(self, kind: Literal["send", "buy", "delete", "close"]) -> bool:
        """Return whether the user ruled out this kind of action, as in "but don't delete anything"."""
        return kind in self.world.constraints.denied

    def tell(self, text: str) -> None:
        """Show what is being done, and stop here if the user pressed the stop key."""
        self.world.check()
        self.world.tell(clean(text, 90))

    # --- where results go ---------------------------------------------------------------------------------------------

    def output(self, name: str, ending: str) -> Path:
        """Return a new path in Documents for a result; an existing file is never overwritten."""
        folder = self.world.documents()
        folder.mkdir(parents=True, exist_ok=True)
        return free_path(folder / f"{safe_name(name)}.{ending}")


def _one_line(text: str) -> str:
    # The question comes back between double quotes; one inside it would end it early.
    return " ".join(text.replace('"', "'").split())


def free_path(path: Path) -> Path:
    """Return ``path``, or the first "name (2)" that does not exist yet."""
    number, free = 2, path
    while free.exists():
        free = path.with_name(f"{path.stem} ({number}){path.suffix}")
        number += 1
    return free


def digest(path: Path) -> str:
    """Return a fingerprint of the content of a file."""
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_whole(path: Path, text: str) -> None:
    """Write a small file so that a crash leaves either the old or the new content, never half of it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}-", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(text)
        Path(name).replace(path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


# --- 5. resume without doing a step twice -----------------------------------------------------------------------------

State = Literal["new", "started", "done"]


class Journal:
    """Which steps of a long job were started and finished, kept on disk so that a crash does not repeat them.

    Only fingerprints of the steps are written, because the steps name people. A step that was "started" but never
    "done" may or may not have worked: the job must look before it does it again.
    """

    def __init__(self, path: Path) -> None:
        """Read the journal at ``path``; a missing or damaged one is empty."""
        self._path = path
        self._steps: dict[str, str] = {}
        try:
            read = json.loads(path.read_text(encoding="utf-8"))
            self._steps = {str(k): str(v) for k, v in read["steps"].items() if v in {"started", "done"}}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            log.warning("a job journal could not be read; the job looks at every step again")

    @staticmethod
    def _key(step: str) -> str:
        return hashlib.sha256(step.casefold().encode()).hexdigest()

    def state(self, step: str) -> State:
        """Return how far ``step`` got."""
        found = self._steps.get(self._key(step))
        return "done" if found == "done" else "started" if found == "started" else "new"

    def mark(self, step: str, state: Literal["started", "done"]) -> None:
        """Write down how far ``step`` got, before the next thing happens."""
        self._steps[self._key(step)] = state
        write_whole(self._path, json.dumps({"steps": self._steps}))

    def clear(self) -> None:
        """Forget the journal once the whole job is done."""
        self._steps = {}
        self._path.unlink(missing_ok=True)


@dataclass(frozen=True)
class Move:
    """A file that was moved or renamed."""

    old: Path
    new: Path


class UndoList:
    """The moves of one job, written down before each move so that "undo the sorting" can take them back."""

    def __init__(self, folder: Path, name: str, now: dt.datetime) -> None:
        """Start a list called ``name`` in ``folder``."""
        self.path = free_path(folder / f"undo-{now:%Y%m%d-%H%M%S}.json")
        self._name, self._moves = name, list[Move]()

    def move(self, old: Path, new: Path) -> None:
        """Move ``old`` to ``new``, which must not exist.

        Raises:
            FileExistsError: if ``new`` exists; nothing is ever overwritten.
            OSError: if the move fails; it is then taken off the list again.
        """
        if new.exists():
            raise FileExistsError(str(new))
        new.parent.mkdir(parents=True, exist_ok=True)
        self._moves.append(Move(old, new))
        self._save()
        try:
            # On Windows, unlike elsewhere, a rename fails if the target has appeared meanwhile.
            try:
                old.rename(new)
            except OSError as exc:
                if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17:
                    shutil.move(str(old), str(new))
                else:
                    raise
        except OSError:
            self._moves.pop()
            self._save()
            raise

    def _save(self) -> None:
        moves = [{"old": str(m.old), "new": str(m.new)} for m in self._moves]
        write_whole(self.path, json.dumps({"name": self._name, "moves": moves}, ensure_ascii=False, indent=1))


def last_undo(folder: Path) -> tuple[Path, str, list[Move]] | None:
    """Return the newest undo list with its name and moves, or ``None``."""
    for path in sorted(folder.glob("undo-*.json"), reverse=True):
        try:
            read = json.loads(path.read_text(encoding="utf-8"))
            moves = [Move(Path(m["old"]), Path(m["new"])) for m in read["moves"]]
            return path, str(read["name"]), moves
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("an undo list could not be read")
    return None


def forget_old(folder: Path, now: dt.datetime, days: int = KEEP_DAYS) -> int:
    """Delete undo lists and journals older than ``days``; return how many."""
    count = 0
    for path in [*folder.glob("undo-*.json"), *folder.glob("journal-*.json")]:
        try:
            if now.timestamp() - path.stat().st_mtime > days * 86_400:
                path.unlink()
                count += 1
        except OSError:
            log.warning("an old job file could not be deleted")
    return count


def merged(base: Constraints, more: str) -> Constraints:
    """Return ``base`` with the restrictions in ``more`` added; a job may add one but never lift one."""
    return base.combined(Constraints().update(more))
