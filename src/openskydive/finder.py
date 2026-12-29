"""Knows everything on this computer that can be opened by its name, and what the owner calls it.

:class:`Finder` looks a name up among apps, shortcuts, folders, drives and places first and then among the files.
:class:`LearnedNames` keeps the owner's own names for things in ``data/names.json``, so that a question about a name
never comes twice. Neither opens anything; :mod:`openskydive.opening` and the desktop do.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from openskydive import places
from openskydive.files import DOCUMENTS
from openskydive.paths import DATA_DIR
from openskydive.places import Match, Place, Wish
from openskydive.policy import holds_secret
from openskydive.redact import holds_key

log = logging.getLogger(__name__)

NAMES_PATH = DATA_DIR / "names.json"
MAX_LEARNED, MAX_NAME = 300, 80


class LearnedNames:
    """What the owner calls things, learnt from the answers to "Did you mean ...?". Kept in ``data/names.json``.

    A name leads to a thing only while that thing is still on the list of what can be opened, so nothing written into
    the file can make anything else open.
    """

    def __init__(self, path: Path = NAMES_PATH) -> None:
        """Use the file at ``path``, which need not exist yet."""
        self._path = path

    def load(self) -> dict[str, str]:
        """Return the target for each name; nothing when the file is missing or broken."""
        try:
            stored = json.loads(self._path.read_text(encoding="utf-8"))["names"]
            return {
                said: target
                for said, target in list(stored.items())[-MAX_LEARNED:]
                if isinstance(said, str) and isinstance(target, str)
            }
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            log.warning("the learned names cannot be read: %s", type(exc).__name__)
            return {}

    def learn(self, said: str, place: Place) -> None:
        """Remember that ``said`` means ``place``."""
        name = places.core_of(said)
        if not name or len(name) > MAX_NAME or holds_secret(said) or holds_key(said):
            return
        names = self.load()
        names.pop(name, None)
        names[name] = place.target
        self._save(dict(list(names.items())[-MAX_LEARNED:]))

    def clear(self) -> int:
        """Forget every name and return how many there were."""
        count = len(self.load())
        self._path.unlink(missing_ok=True)
        return count

    def _save(self, names: dict[str, str]) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            fresh = self._path.with_suffix(".tmp")
            fresh.write_text(json.dumps({"names": names}, ensure_ascii=False, indent=1), encoding="utf-8")
            fresh.replace(self._path)
        except OSError as exc:
            log.warning("the learned names cannot be kept: %s", type(exc).__name__)


class Finder:
    """Knows everything that can be opened."""

    def __init__(
        self,
        things: Callable[[], Sequence[Place]],
        files: Callable[[], Iterable[Path]],
        *,
        folders: Callable[[], Iterable[Path]] = tuple,
        refresh: Callable[[], bool] | None = None,
        learned: LearnedNames | None = None,
    ) -> None:
        """Look among ``things`` first and then among the names of ``folders`` and ``files``.

        Args:
            things: Returns the apps, shortcuts, drives and places there are now, and what is on the desktop.
            files: Returns the paths of the user's files.
            folders: Returns the paths of further folders.
            refresh: Reads everything again when nothing was found, because something may have been installed or saved
                meanwhile; returns whether it did.
            learned: What the owner calls things.
        """
        self._things, self._files, self._folders, self._refresh = things, files, folders, refresh
        self.learned = learned

    def find(self, wish: Wish, *, look_again: bool = True) -> Match:
        """Return what ``wish`` means; with ``look_again``, apps and files are read anew before giving up."""
        match = self._look(wish)
        if match.sure or wish.inside or not look_again or self._refresh is None or not self._refresh():
            return match
        return self._look(wish)

    def called(self, name: str, *, look_again: bool = True) -> Match:
        """Return what a planned step means by ``name``, which is a name and not a whole request."""
        return self.find(Wish((places.fold(name),)), look_again=look_again)

    def _look(self, wish: Wish) -> Match:
        things = self._things()
        if known := self._known(wish, things):
            return Match(sure=known)
        match = places.find(wish, things)
        if wish.inside or (match.sure and places.says_exactly(wish, match.sure)):
            return match
        further = self._further(wish)
        if match.sure:
            # A folder with exactly the name that was said beats an app whose name only sounds like it.
            exact = places.find(wish, [place for place in further if places.says_exactly(wish, place)])
            return exact if exact.sure else match
        deep = places.find(wish, further)
        return deep if deep.sure or not match.maybe else match

    def _further(self, wish: Wish) -> list[Place]:
        found: list[Place] = []
        if not wish.kinds or "folder" in wish.kinds:
            found += places.of_folders(self._folders())
        if not wish.kinds or "file" in wish.kinds:
            # Settings, samples and data of programs lie among the documents; their odd names sound like anything.
            found += (
                place
                for place in places.of_files(self._files())
                if place.name.rpartition(".")[2].casefold() in DOCUMENTS or places.says_exactly(wish, place)
            )
        return found

    def _known(self, wish: Wish, things: Sequence[Place]) -> Place | None:
        """Return the thing that the owner once said they mean by these words, if it is still there."""
        names = self.learned.load() if self.learned is not None else {}
        target = next((names[core] for said in wish.said if (core := places.core_of(said)) in names), None)
        if target is None:
            return None
        return next((place for place in [*things, *self._further(wish)] if place.target == target), None)
