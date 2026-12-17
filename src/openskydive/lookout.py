"""Watches a window and speaks up, as in "tell me when the page says Done". No model takes part.

The text of the window is read every few seconds, also while the user works in another one. All that can ever come of it
is a sentence made from the user's own words: what the window says is compared, never repeated and never acted on.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from openskydive.state import word_list

log = logging.getLogger(__name__)

EVERY_S = 3.0
LONGEST_S = 2 * 3600.0
MAX_WATCHES = 5

_ASKS = re.compile(
    r"(?:(?:please|can you|could you|ok|okay)[ ,]+)*(?:(?:tell|notify|alert|warn|ping) me|let me know|say something|"
    r"give me a shout) (?:when|once|as soon as) (?P<what>.+)",
    re.IGNORECASE | re.DOTALL,
)
_PLACE = r"(?:(?:the|this|that|my) )?(?:page|web ?page|window|screen|site|website|tab|app|document|terminal|status)"
_SHOWS = (
    re.compile(rf"(?:{_PLACE}|it|this|that) (?:says|shows|displays|reads|contains|has) (?P<words>.+)", re.I | re.S),
    re.compile(rf"you (?:can )?see (?P<words>.+?)(?: (?:on|in) {_PLACE})?", re.I | re.S),
    re.compile(rf"(?:there is|there's) (?P<words>.+?) (?:on|in) {_PLACE}", re.I | re.S),
    re.compile(
        rf"(?P<words>.+?) (?:appears|shows up|pops up|is (?:on|in) {_PLACE})(?: (?:on|in) {_PLACE})?",
        re.I | re.S,
    ),
)
_GONE = (
    re.compile(
        rf"(?:{_PLACE}|it|this|that) (?:no longer (?:says|shows|displays|reads|contains|has)|"
        r"stops (?:saying|showing|displaying)) (?P<words>.+)",
        re.I | re.S,
    ),
    re.compile(
        rf"(?P<words>.+?) (?:disappears|goes away|vanishes|is gone|is no longer (?:there|on {_PLACE}))"
        rf"(?: from {_PLACE})?",
        re.I | re.S,
    ),
)
_CHANGES = re.compile(rf"(?:{_PLACE}|it|this|that|something|anything)(?: (?:on|in) {_PLACE})? changes", re.I)
# Wishes that need judgement; better to ask for the words than to pretend.
_UNCLEAR = re.compile(
    r".+ (?:(?:is|are|has|have) (?:been )?(?:finished|done|ready|completed?|loaded|over|arrived)|"
    r"finishes|completes|loads|comes in)",
    re.I | re.S,
)
_STOP = re.compile(
    r"(?:(?:please|ok|okay)[ ,]+)*(?:stop|cancel|quit|end) (?:watching|the watch|waiting for (?:it|that|the page))"
    r"(?: .*)?",
    re.IGNORECASE,
)

Kind = Literal["shows", "gone", "changes", "unclear"]


@dataclass(frozen=True)
class Condition:
    """What to wait for; ``words`` are the user's own."""

    kind: Kind
    words: str = ""

    def met(self, before: str, now: str) -> bool:
        """Return whether the text ``now`` fulfils the condition, given the text when the watch began."""
        if self.kind == "changes":
            return word_list(now) != word_list(before)
        return _contains(now, self.words) is (self.kind == "shows")

    def announce(self) -> str:
        """Say that it happened."""
        return {
            "shows": f'It says "{self.words}" now.',
            "gone": f'"{self.words}" is gone.',
            "changes": "The window you asked me to watch has changed.",
        }[self.kind]


def understand(request: str) -> Condition | None:
    """Return what ``request`` wants to be told about, or ``None`` if it is not such a request.

    "Tell me when the tower was built" is a question, not a watch, so only clear wording counts.
    """
    asked = _ASKS.fullmatch(request.strip().rstrip(".!? "))
    if asked is None:
        return None
    what = asked["what"].strip()
    if _CHANGES.fullmatch(what):
        return Condition("changes")
    kinds: tuple[tuple[Kind, tuple[re.Pattern[str], ...]], ...] = (("gone", _GONE), ("shows", _SHOWS))
    for kind, patterns in kinds:
        for pattern in patterns:
            if (found := pattern.fullmatch(what)) and (wanted := _bare(found["words"])):
                return Condition(kind, wanted)
    return Condition("unclear") if _UNCLEAR.fullmatch(what) else None


def wants_stop(request: str) -> bool:
    """Return whether the user wants to end the watching."""
    return _STOP.fullmatch(request.strip().rstrip(".!? ")) is not None


def _bare(text: str) -> str:
    """Return the words to look for, without quotes and without "the word" in front."""
    text = re.sub(r"^(?:the )?(?:words?|text|message) ", "", text.strip(), flags=re.IGNORECASE)
    return text.strip(" \"'“”‘’") if word_list(text) else ""


def _contains(text: str, wanted: str) -> bool:
    """Return whether the words of ``wanted`` stand together in ``text``, whatever their case and punctuation."""
    return f" {' '.join(word_list(wanted))} " in f" {' '.join(word_list(text))} "


@dataclass(frozen=True)
class _Watch:
    condition: Condition
    hwnd: int
    before: str
    until: float


class Lookout:
    """Looks after all open watches in one thread of its own, which ends when there are none left."""

    def __init__(
        self,
        read: Callable[[int], str | None],
        exists: Callable[[int], bool],
        tell: Callable[[str], None],
        every: float = EVERY_S,
        longest: float = LONGEST_S,
    ) -> None:
        """Connect the parts.

        Args:
            read: Returns the text of a window, or ``None`` if it cannot be read just now. May raise ``OSError`` or
                ``RuntimeError``; that counts as ``None``.
            exists: Tells whether a window is still open.
            tell: Receives the sentence for the user. Called from the lookout's thread.
            every: Seconds between two looks.
            longest: Seconds after which a watch gives up.
        """
        self._read, self._exists, self._tell = read, exists, tell
        self._every, self._longest = every, longest
        self._watches: list[_Watch] = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def count(self) -> int:
        """Number of open watches."""
        with self._lock:
            return len(self._watches)

    def add(self, condition: Condition, hwnd: int) -> tuple[bool, str]:
        """Begin to watch window ``hwnd``; return whether that worked or is done already, and what to say."""
        text = self._text(hwnd)
        if text is None:
            return False, "I cannot read the text of this window, so I cannot watch it."
        if condition.kind == "shows" and condition.met("", text):
            return True, f'It says "{condition.words}" already.'
        if condition.kind == "gone" and condition.met("", text):
            return False, f'I do not see "{condition.words}" in this window.'
        with self._lock:
            if len(self._watches) >= MAX_WATCHES:
                return False, f"I am watching {MAX_WATCHES} things already. Say: stop watching."
            self._watches.append(_Watch(condition, hwnd, text, time.monotonic() + self._longest))
            if self._thread is None:
                self._wake.clear()
                self._thread = threading.Thread(target=self._run, name="lookout", daemon=True)
                self._thread.start()
        return True, "I will tell you. Keep the page open; you can go on working."

    def stop(self) -> int:
        """End all watches and return how many there were."""
        with self._lock:
            count = len(self._watches)
            self._watches.clear()
        self._wake.set()
        return count

    def _text(self, hwnd: int) -> str | None:
        try:
            return self._read(hwnd)
        except (OSError, RuntimeError) as exc:
            log.info("cannot read the watched window: %s", exc)
            return None

    def _run(self) -> None:
        while True:
            self._wake.wait(self._every)
            with self._lock:
                watches = list(self._watches)
                if not watches:
                    self._thread = None
                    return
                self._wake.clear()
            for watch in watches:
                if news := self._look(watch):
                    with self._lock:
                        # Ended by the user in the meantime: then they want to hear nothing more about it.
                        if watch not in self._watches:
                            continue
                        self._watches.remove(watch)
                    self._tell(news)

    def _look(self, watch: _Watch) -> str | None:
        """Return what there is to tell about ``watch``, or ``None`` to go on."""
        if not self._exists(watch.hwnd):
            return "The window I was watching was closed."
        if time.monotonic() > watch.until:
            return "I stopped watching, because nothing happened for a long time."
        text = self._text(watch.hwnd)
        # An empty text means that the page is loading, not that the words are gone.
        if not text or not watch.condition.met(watch.before, text):
            return None
        return watch.condition.announce()
