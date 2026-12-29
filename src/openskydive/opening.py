"""Carries out "open ..." for anything on this computer, without a model.

:class:`openskydive.finder.Finder` knows what can be opened. :class:`Opener` takes a whole request: what is certain
opens at once, what is not is asked about, and the answer is remembered so that the same question never comes twice.
Requests that are about something else, such as a web site or a link on the page in front, are left to the other ways by
returning ``None``.

The desktop still does the opening, so the policy, the scope and the guard are the same as for a planned step.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openskydive import asides, places, quick, seeking
from openskydive.agent import Result, Step, review_result
from openskydive.desktop import NO_ANSWER, Outcome
from openskydive.finder import Finder, Match
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.places import Place, Wish
from openskydive.state import clean, words
from openskydive.tools import Call

log = logging.getLogger(__name__)

# How long an answer to "Which one?" is waited for; the same as for the questions of the planner.
ANSWER_S = 120.0
# What can be shown in a folder; an app has none that anybody would want to see.
_HAS_A_FOLDER = frozenset({"file", "folder", "shortcut", "program"})
_ANSWERED = re.compile(r'\(You asked: "(?P<question>.*)" The user answered: "(?P<answer>.*?)"\)$', re.DOTALL)


@dataclass(frozen=True)
class _Asked:
    """A question that waits for its answer."""

    request: str
    wish: Wish
    offered: tuple[Place, ...]
    french: bool
    when: float
    # Whether the thing is to be shown in its folder and not opened.
    show: bool = False


_CORRECTS = re.compile(r"^(?:no|non|nope)[ ,]+(?:i (?:said|meant|mean)|je (?:voulais dire|veux dire)|j'ai dit)?[ ,]*")


class Opener:
    """Carries out requests to open something."""

    def __init__(self, finder: Finder, clock: Callable[[], float] = time.monotonic) -> None:
        """Open what ``finder`` finds."""
        self.finder, self._clock = finder, clock
        self._asked: _Asked | None = None

    def handle(
        self,
        request: str,
        hands: Any,
        on_step: Callable[[Step], None],
        *,
        french: bool = False,
        hear_ms: float = 0.0,
        may_ask: bool = True,
        tell_missing: bool = True,
    ) -> Result | None:
        """Open what ``request`` asks for, or ask which thing is meant; ``None`` if it is about something else.

        Args:
            request: The owner's words, or an earlier request with the question and the answer, as the bar joins them.
            hands: The desktop, with ``open_place`` and ``observe``.
            on_step: Records what was opened.
            french: Whether the owner spoke French although ``request`` is in English.
            hear_ms: How long hearing the request took, for the step log.
            may_ask: Whether an uncertain name leads to a question; else to ``None``, so that another way is tried.
            tell_missing: Whether a name that nothing has is told; else ``None``, for the same reason. Any result then
                means that something was found: after a no or a stop there must be no other way.
        """
        asked, self._asked = self._asked, None
        if answered := _ANSWERED.search(request):
            if asked is None or self._clock() - asked.when > ANSWER_S or not request.startswith(asked.request):
                return None
            return self._answered(answered["answer"], asked, hands, on_step, hear_ms)
        if sought := seeking.understand(request):
            in_french = french or sought.wish.french
            return self._seek(
                request, sought, hands, on_step, in_french, hear_ms, may_ask=may_ask, tell_missing=tell_missing
            )
        wish = places.understand(request)
        # Web sites have their own way, which also knows the sites that have no program here.
        if wish is None or quick.opens_a_site(request, self._is_app):
            return None
        in_french = french or wish.french
        return self._look(request, wish, hands, on_step, in_french, hear_ms, may_ask=may_ask, tell_missing=tell_missing)

    def knows(self, request: str) -> bool:
        """Return whether ``request`` names one thing on this computer to open, without opening it."""
        wish = places.understand(request)
        if wish is None or quick.opens_a_site(request, self._is_app):
            return False
        return self.finder.find(wish).sure is not None

    def _look(
        self,
        request: str,
        wish: Wish,
        hands: Any,
        on_step: Callable[[Step], None],
        french: bool,
        hear_ms: float,
        *,
        may_ask: bool = True,
        tell_missing: bool = True,
    ) -> Result | None:
        match = self.finder.find(wish)
        if place := match.sure:
            exactly = places.says_exactly(wish, place)
            if not wish.named_kind and not (exactly and place.kind in {"app", "place"}):
                label = place.name if exactly else places.core_of(wish.said[0])
                if _is_on_the_page(label, hands, request, whole=exactly):
                    return None
            return self._open(place, hands, on_step, french, hear_ms)
        if match.maybe and may_ask:
            if not wish.named_kind and _is_on_the_page(places.core_of(wish.said[0]), hands, request, whole=False):
                return None
            self._asked = _Asked(request, wish, match.maybe, french, self._clock())
            return Result("ask", places.question(match.maybe, french=french))
        if not wish.named_kind or wish.inside or not wish.kinds or not tell_missing:
            return None
        return Result("fail", _missing(wish, french))

    def _seek(
        self,
        request: str,
        sought: seeking.Sought,
        hands: Any,
        on_step: Callable[[Step], None],
        french: bool,
        hear_ms: float,
        *,
        may_ask: bool,
        tell_missing: bool,
    ) -> Result | None:
        """Say where something is and show it there; ``None`` if it may be no thing on this computer at all."""
        match = self.finder.find(sought.wish)
        if match.sure is not None and match.sure.kind in _HAS_A_FOLDER:
            finish = self._open if sought.opens else self._show
            return finish(match.sure, hands, on_step, french, hear_ms)
        offered = tuple(place for place in match.maybe if place.kind in _HAS_A_FOLDER)
        if match.sure is None and offered and may_ask:
            self._asked = _Asked(request, sought.wish, offered, french, self._clock(), show=not sought.opens)
            return Result("ask", places.question(offered, french=french))
        if match.sure is not None or not sought.surely_here or not tell_missing:
            return None
        name = clean(sought.name, 60)
        if french:
            return Result("fail", f"Je n'ai rien trouvé qui s'appelle « {name} » sur cet ordinateur.")
        return Result("fail", f'I found nothing called "{name}" on this computer.')

    def _show(self, place: Place, hands: Any, on_step: Callable[[Step], None], french: bool, hear_ms: float) -> Result:
        call = Call("open_app", {"name": f"the folder of {place.name}"})
        step = self.do(call, lambda: hands.show_place(place), on_step, hear_ms)
        if isinstance(step, Result):
            return step
        name, where = clean(place.name, 80), seeking.whereabouts(place, french=french)
        told = f"{name} est {where}." if french else f"{name} is {where}."
        if step.outcome.status in {"ok", "unverified"}:
            return Result("done", told, [step])
        return Result("fail", f"{told} {why_not(step.outcome, french=french)}", [step])

    def _answered(
        self, answer: str, asked: _Asked, hands: Any, on_step: Callable[[Step], None], hear_ms: float
    ) -> Result | None:
        chosen = places.choose(answer, asked.offered)
        if chosen is not None:
            if self.finder.learned is not None and len(asked.offered) >= 1:
                self.finder.learned.learn(asked.wish.said[0], chosen)
            if asked.show:
                return self._show(chosen, hands, on_step, asked.french, hear_ms)
            return self._open(chosen, hands, on_step, asked.french, hear_ms)
        said = places.fold(answer).strip(" .!?")
        if asides.declines(answer):
            return Result("done", "D'accord, je n'ouvre rien." if asked.french else "Okay, I opened nothing.")
        # "No, open Blue Heron", or just another name.
        rest = _CORRECTS.sub("", said)
        wish = places.understand(rest) or places.understand(f"open {rest}")
        if wish is None:
            return None
        return self._look(asked.request, wish, hands, on_step, asked.french, hear_ms)

    def _open(self, place: Place, hands: Any, on_step: Callable[[Step], None], french: bool, hear_ms: float) -> Result:
        call = Call("open_app", {"name": place.name})
        step = self.do(call, lambda: hands.open_place(place, named=True), on_step, hear_ms)
        if isinstance(step, Result):
            return step
        outcome = step.outcome
        name = clean(place.name, 60)
        if outcome.status == "ok":
            return Result("done", f"{name} est ouvert." if french else f"{name} is open.", [step])
        if outcome.status == "unverified":
            waiting = (
                f"J'ai lancé {name}, mais aucune fenêtre n'est encore apparue."
                if french
                else f"I started {name}, but no window has appeared yet."
            )
            return Result("done", waiting, [step])
        return Result("fail", why_not(outcome, french=french), [step])

    def app_called(self, name: str) -> str:
        """Return the full name of the installed program that is called ``name``, or nothing."""
        return _app_of(self.finder.called(name))

    def app_seen(self, name: str) -> str:
        """Do the same with the programs read so far, at once: for the interface thread, which must not wait."""
        return _app_of(self.finder.called(name, look_again=False))

    @staticmethod
    def do(call: Call, act: Callable[[], Outcome], on_step: Callable[[Step], None], hear_ms: float) -> Step | Result:
        """Do one thing and record it; return the step, or the result if the owner or the guard ended the request."""
        started = time.perf_counter()
        try:
            outcome = act()
        except Stopped:
            return Result("stopped", "Stopped.")
        except Interrupted:
            return Result("fail", "You took over the mouse or keyboard, so I stopped there.")
        except GuardDead as exc:
            return Result("fail", f"I had to stop: {exc}.")
        step = Step(1, call, outcome, 0.0, (time.perf_counter() - started) * 1000, mode="act", hear_ms=hear_ms)
        on_step(step)
        return review_result([step]) if outcome.requires_review else step

    def folder_called(self, name: str) -> Path | None:
        """Return the folder that is called exactly ``name``, or ``None`` if there is none or more than one."""
        match = self.finder.find(Wish((places.fold(name),), ("folder",)))
        place = match.sure
        exact = place is not None and place.kind == "folder" and places.is_exact(name, place)
        return Path(place.target) if place is not None and exact else None

    def has(self, name: str) -> bool:
        """Return whether something on this computer is called exactly ``name``, whatever kind of thing it is."""
        match = self.finder.called(name)
        return match.sure is not None and places.says_exactly(Wish((places.fold(name),)), match.sure)

    def _is_app(self, name: str) -> bool:
        match = self.finder.called(name)
        return match.sure is not None and match.sure.kind == "app" and places.is_exact(name, match.sure)


def why_not(outcome: Outcome, *, french: bool) -> str:
    """Tell the owner why something was not done. The words of ``outcome`` about a no are advice for the planner."""
    if outcome.status == "declined":
        if outcome.text == NO_ANSWER:
            return "Personne n'a répondu, donc je n'ai rien fait." if french else "Nobody answered, so I did nothing."
        return "D'accord, je n'ai rien fait." if french else "Okay, I did nothing."
    text = outcome.limit or outcome.text
    return f"{text[:1].upper()}{text[1:].rstrip('.')}."


def _app_of(match: Match) -> str:
    """Return the full name of the program that was found, or nothing if it is none."""
    return match.sure.name if match.sure is not None and match.sure.kind == "app" else ""


def _missing(wish: Wish, french: bool) -> str:
    """Say that nothing on this computer has the name in ``wish``."""
    name = clean(places.core_of(wish.said[0]), 60)
    name = f"{name[:1].upper()}{name[1:]}"
    if french:
        return f"Je n'ai rien trouvé qui s'appelle « {name} »{' sur le bureau' if wish.on_desktop else ''}."
    return f'I found nothing called "{name}"{" on the desktop" if wish.on_desktop else ""}.'


def _is_on_the_page(label: str, hands: Any, request: str, *, whole: bool) -> bool:
    """Return whether the window in front shows a control called ``label``, which then is what is meant.

    In File Explorer the control is the thing itself, so opening it directly is the same and more reliable.

    Args:
        label: The name that was said, or that of the thing it was taken for.
        hands: The desktop.
        request: What the owner asked for.
        whole: Whether only a control with exactly this name counts, not one that has more words.
    """
    wanted = words(places.fold(label))
    seen = hands.observe(request, beyond=False)
    if not wanted or seen.active is None or seen.active.exe.casefold() == "explorer.exe":
        return False
    shown = (words(places.fold(element.name)) for element in seen.elements if element.name)
    return any(name == wanted or (not whole and wanted <= name) for name in shown)
