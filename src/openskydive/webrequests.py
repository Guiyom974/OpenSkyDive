"""Carries out requests for the web without a planner: a search, the way to a place, a question, the weather, music.

:mod:`openskydive.lookup` says what is wanted. :class:`WebRequests` opens the page and leaves it there, reads it and
answers aloud, or has the first result played and then checks with Windows that something really plays.

Only the owner's own words reach a site. A question that names one of the owner's contacts goes to none, and a search
that the owner orders with such a name in it is asked about first. The desktop does the opening, so the policy, the
scope and the guard are the same as for a planned step.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Collection
from dataclasses import replace
from typing import Any

from openskydive import lookup, people
from openskydive.agent import Result, Step, review_result
from openskydive.desktop import Outcome
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.lookup import Lookup
from openskydive.opening import why_not
from openskydive.playing import PlayerError, Track
from openskydive.state import clean
from openskydive.tools import Call

log = logging.getLogger(__name__)

# How long a page may take from the click on the first result until Windows reports that it plays.
PLAYS_WITHIN_S = 8.0
_LOOK_EVERY_S = 0.5


def _ended(exc: Exception) -> Result:
    """Return how a request ended that the owner or the guard broke off."""
    if isinstance(exc, Stopped):
        return Result("stopped", "Stopped.")
    if isinstance(exc, Interrupted):
        return Result("fail", "You took over the mouse or keyboard, so I stopped there.")
    return Result("fail", f"I had to stop: {exc}.")


class WebRequests:
    """Searches, asks and plays on the web for the owner."""

    def __init__(
        self,
        is_app: Callable[[str], object],
        track: Callable[[], Track | None],
        *,
        private: Callable[[], Collection[str]] = tuple,
        wait_s: float = PLAYS_WITHIN_S,
        sleep: Callable[[float], None] = time.sleep,
        check: Callable[[], None] = lambda: None,
    ) -> None:
        """Connect the parts.

        Args:
            is_app: Tells whether a name is that of an installed program.
            track: Returns what plays now, as Windows reports it.
            private: Returns the names of the owner's contacts, which reach no site without a yes.
            wait_s: How long to wait for music to start.
            sleep: Waits; tests replace it.
            check: Raises :class:`Stopped` or :class:`GuardDead` once the owner has ended the request.
        """
        self._is_app, self._track, self._private = is_app, track, private
        self._wait_s, self._sleep, self._check = wait_s, sleep, check

    def wants(self, *said: str) -> tuple[Lookup, str] | None:
        """Return the request for the web in the first wording that has one, with that wording; else ``None``."""
        for text in dict.fromkeys(said):
            # "Play Minecraft" counts too; the session opens what has that name here before anything is searched for.
            found = lookup.wanted(text, lambda _name: False, country=lookup.country())
            if found is not None and not self.keeps_here(found):
                return found, text
        return None

    def keeps_here(self, found: Lookup) -> bool:
        """Return whether ``found`` is a question with a contact's name in it, which no site may learn."""
        return found.kind in {"facts", "weather"} and people.names_any(found.about, self._private())

    def _is_known(self, found: Lookup) -> bool:
        """Return whether ``found`` may name one of the owner's contacts."""
        # The two ends of a way stand side by side in ``about``, and "Claire Lyon" would be somebody else.
        ends = (found.place, found.about.removeprefix(found.place)) if found.place else (found.about,)
        return any(people.names_one(end, self._private()) for end in ends)

    def show(self, found: Lookup, hands: Any, on_step: Callable[[Step], None], *, hear_ms: float = 0.0) -> Result:
        """Open the page of ``found`` and leave it to the owner."""
        site, about = found.site, clean(found.about, 60)
        known = self._is_known(found)
        step = self._open(found, lambda: hands.open_search(site, found.url, found.about, known=known), on_step, hear_ms)
        if isinstance(step, Result):
            return step
        if found.kind == "directions":
            place = clean(found.place, 60)
            told = f"Voici l'itinéraire : {place}." if found.french else f"Here is the way to {place}."
        else:
            told = f"J'ai cherché « {about} » sur {site}." if found.french else f'I searched {site} for "{about}".'
        return Result("done", told, [step])

    def play(
        self,
        found: Lookup,
        hands: Any,
        on_step: Callable[[Step], None],
        start_first: Callable[[str], Result],
        *,
        hear_ms: float = 0.0,
    ) -> Result:
        """Find what ``found`` names, have the first result started, and check that it plays.

        Args:
            found: What to play, and where if the owner said so.
            hands: The desktop.
            on_step: Records what was opened.
            start_first: Clicks the first result; it is given a sentence that says what was done already.
            hear_ms: How long hearing the request took.
        """
        before = self._playing()
        in_app = found.site in {"", "Spotify"} and "spotify" in str(self._is_app("spotify")).casefold()
        if not found.site:
            found = found.on("Spotify" if in_app else "YouTube")
        known = self._is_known(found)

        def opening() -> Outcome:
            if in_app:
                return hands.open_player(found.about, known=known)
            return hands.open_search(found.site, found.url, found.about, known=known)

        step = self._open(found, opening, on_step, hear_ms)
        if isinstance(step, Result):
            return step
        about = clean(found.about, 60)
        started = start_first(
            f'Already done (do not repeat): opened {found.site} with the results for "{about}". '
            "Now only start the first result that fits; finish as soon as it plays."
        )
        steps = [step, *started.steps]
        if started.end != "done":
            return Result(started.end, started.message, steps, detail=started.detail)
        try:
            track = self._new_track(before)
        except (Stopped, GuardDead) as exc:
            return replace(_ended(exc), steps=steps)
        if track is not None:
            by = f" {'de' if found.french else 'by'} {clean(track.artist, 60)}" if track.artist else ""
            title = clean(track.title, 80)
            return Result("done", f"Je joue « {title} »{by}." if found.french else f'Playing "{title}"{by}.', steps)
        told = (
            f"{found.site} montre les résultats pour « {about} », mais rien ne joue encore."
            if found.french
            else f'{found.site} shows the results for "{about}", but nothing is playing yet.'
        )
        return Result("fail", told, steps)

    def _playing(self) -> Track | None:
        """Return what plays now, or ``None`` for silence and when Windows does not say."""
        try:
            track = self._track()
        except PlayerError as exc:
            log.info("the player is not known: %s", exc)
            return None
        return track if track is not None and track.playing else None

    def _new_track(self, before: Track | None) -> Track | None:
        """Wait until something else than ``before`` plays; the song from before proves nothing.

        Raises:
            Stopped: the owner said "stop"; it is not kept waiting for the song.
            GuardDead: nothing may be done any more.
        """
        until = time.monotonic() + self._wait_s
        while True:
            self._check()
            now = self._playing()
            if now is not None and (before is None or (now.title, now.player) != (before.title, before.player)):
                return now
            if time.monotonic() >= until:
                return None
            self._sleep(_LOOK_EVERY_S)

    def _open(
        self, found: Lookup, opening: Callable[[], Outcome], on_step: Callable[[Step], None], hear_ms: float
    ) -> Step | Result:
        """Open one page and record it; return the step, or how the request ended if the page did not open."""
        started = time.perf_counter()
        try:
            outcome = opening()
        except (Stopped, Interrupted, GuardDead) as exc:
            return _ended(exc)
        call = Call("open_url", {"url": found.url})
        step = Step(1, call, outcome, 0.0, (time.perf_counter() - started) * 1000, mode="act", hear_ms=hear_ms)
        on_step(step)
        if outcome.requires_review:
            return review_result([step])
        if outcome.status in {"ok", "unverified"}:
            return step
        return Result("fail", why_not(outcome, french=found.french), [step])
