"""Watches a window and speaks up, as in "tell me when the page says Done". No model takes part.

The text of the window is read every few seconds, also while the user works in another one. All that can ever come of it
is a sentence made from the user's own words: what the window says is compared, never repeated and never acted on.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from openskydive.limits import Constraints
from openskydive.ocr import OcrError, text_contains
from openskydive.state import Element, Window, clean, word_list

if TYPE_CHECKING:
    from openskydive.desktop import Outcome

log = logging.getLogger(__name__)

EVERY_S = 3.0
LONGEST_S = 2 * 3600.0
DEFAULT_ACTION_S = 20 * 60.0
MAX_WATCHES = 5
MAX_WATCH_ACTIONS = 500
ACTION_COOLDOWN_S = 2.0
# Default stillness window for "quiet" watches, and cap on RAM-only observation history (CR57).
QUIET_S = 10.0
MAX_OBSERVATIONS = 50

_ASKS = re.compile(
    r"(?:(?:please|can you|could you|ok|okay)[ ,]+)*(?:(?:tell|notify|alert|warn|ping) me|let me know|say something|"
    r"give me a shout) (?:when|once|as soon as) (?P<what>.+)",
    re.IGNORECASE | re.DOTALL,
)
_PLACE = (
    r"(?:(?:the|this|that|my) )?"
    r"(?:page|web ?page|window|screen|site|website|tab|app|application|document|terminal|status|"
    r"remote desktop|desktop|session|video|player|game)"
)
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
_QUIET = re.compile(
    rf"(?:{_PLACE}|it|this|that) (?:goes quiet|gets quiet|is quiet|stops changing|settles(?: down)?|"
    r"becomes quiet|stops updating)",
    re.I,
)
_PROGRESS = re.compile(
    r"(?:the )?progress(?: bar)? (?:reaches|hits|is at|gets to) 100\s*%|"
    r"(?:the )?progress(?: bar)? (?:finishes|completes|is (?:done|complete|finished))",
    re.I,
)
_PROGRESS_DONE = re.compile(r"\b100(?:\.0+)?\s*%|\bprogress(?:\s+bar)?\s*[:=]?\s*100\b", re.I)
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
_ACTION_WATCH = re.compile(
    r"^(?:(?:please|can you|could you|ok|okay)[ ,]+)*"
    r"(?:every time|whenever|each time)\s+(?:(?:a|an|the)\s+)?"
    r"(?P<target>.+?)(?:\s+button|\s+link|\s+control)?\s+"
    r"(?:shows up|appears|pops up)(?:\s+(?:on|in)\s+(?:(?:the|this|that)\s+)?"
    r"(?:page|web ?page|window|screen|tab|app|application|video|player))?"
    r"[ ,;]+click\s+(?:it|on it|that)(?P<tail>.*)$",
    re.IGNORECASE,
)
_ACTION_FOR_TIME = re.compile(
    r"(?:^|[ ,;]+)for\s+(?:the\s+next\s+)?(?P<amount>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b",
    re.IGNORECASE,
)
_ACTION_MAX_TIMES = re.compile(
    r"(?:^|[ ,;]+)(?:at most|up to|max(?:imum)?)\s+(?P<count>\d+)\s+times?\b",
    re.IGNORECASE,
)
_UNIT_S = {
    "s": 1.0,
    "sec": 1.0,
    "secs": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "m": 60.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
}

Kind = Literal["shows", "gone", "changes", "quiet", "progress", "unclear"]


@dataclass(frozen=True)
class Observation:
    """One sanitized RAM-only watch poll record (counts and verdict only, never raw window text, CR57)."""

    at: float
    hwnd: int
    kind: str
    verdict: Literal["fired", "quiet", "skipped", "ended"]
    reason: str
    text_chars: int = 0


@dataclass(frozen=True)
class ActionWish:
    """A request to click one named ordinary control whenever it appears in a watched window (CR23)."""

    target: str
    duration_s: float = DEFAULT_ACTION_S
    max_times: int = MAX_WATCH_ACTIONS


def understand_action(request: str) -> ActionWish | None:
    """Parse watch-and-act commands like "every time a 'Skip ad' button shows up, click it, for 20 minutes".

    Only click actions are recognised; typing, sending and deleting requests never match.
    """
    stripped = request.strip().rstrip(".!? ")
    match = _ACTION_WATCH.fullmatch(stripped)
    if match is None:
        return None
    target = match["target"].strip(" \"'“”‘’")
    if not target or not word_list(target):
        return None
    tail = match["tail"].strip()
    duration_s = DEFAULT_ACTION_S
    max_times = MAX_WATCH_ACTIONS
    if tm := _ACTION_FOR_TIME.search(tail):
        duration_s = min(LONGEST_S, max(1.0, float(tm["amount"]) * _UNIT_S[tm["unit"].casefold()]))
    if cm := _ACTION_MAX_TIMES.search(tail):
        max_times = min(MAX_WATCH_ACTIONS, max(1, int(cm["count"])))
    return ActionWish(target=target, duration_s=duration_s, max_times=max_times)


@dataclass(frozen=True)
class Condition:
    """What to wait for; ``words`` are the user's own."""

    kind: Kind
    words: str = ""
    quiet_s: float = QUIET_S

    def met(self, before: str, now: str, *, fuzzy: bool = False) -> bool:
        """Return whether the text ``now`` fulfils the condition, given the text when the watch began."""
        if self.kind == "changes":
            return word_list(now) != word_list(before)
        if self.kind == "progress":
            return bool(_PROGRESS_DONE.search(now))
        if self.kind == "quiet":
            return word_list(now) == word_list(before)
        return _contains(now, self.words, allow_fuzzy=fuzzy) is (self.kind == "shows")

    def announce(self) -> str:
        """Say that it happened."""
        return {
            "shows": f'It says "{self.words}" now.',
            "gone": f'"{self.words}" is gone.',
            "changes": "The window you asked me to watch has changed.",
            "quiet": "The window you asked me to watch has gone quiet.",
            "progress": "Progress reached 100%.",
        }[self.kind]


def understand(request: str) -> Condition | None:
    """Return what ``request`` wants to be told about, or ``None`` if it is not such a request.

    "Tell me when the tower was built" is a question, not a watch, so only clear wording counts.
    """
    asked = _ASKS.fullmatch(request.strip().rstrip(".!? "))
    if asked is None:
        return None
    what = asked["what"].strip()
    if _QUIET.fullmatch(what):
        return Condition("quiet")
    if _PROGRESS.fullmatch(what):
        return Condition("progress")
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


def _contains(text: str, wanted: str, *, allow_fuzzy: bool = False) -> bool:
    """Return whether the words of ``wanted`` stand together in ``text``, whatever their case and punctuation."""
    return text_contains(text, wanted, allow_fuzzy=allow_fuzzy)


@dataclass
class _Watch:
    condition: Condition
    hwnd: int
    before: str
    until: float
    last_words: list[str] = field(default_factory=list)
    stable_since: float = 0.0


@dataclass
class _ActionWatch:
    wish: ActionWish
    hwnd: int
    user_words: str
    until: float
    # What the owner ruled out when the watch was set up: every trigger is judged under the same restrictions
    # (round 3, R10, its 5.2).
    constraints: Constraints = field(default_factory=Constraints)
    acted: int = 0
    last_acted: float = 0.0


class Lookout:
    """Looks after all open watches in one thread of its own, which ends when there are none left."""

    def __init__(
        self,
        read: Callable[[int], str | None],
        exists: Callable[[int], bool],
        tell: Callable[[str], None],
        every: float = EVERY_S,
        longest: float = LONGEST_S,
        read_ocr: Callable[[int], str | None] | None = None,
        find_control: Callable[[int, str], Element | None] | None = None,
        act_on_control: Callable[[int, Element, str, Constraints], Outcome] | None = None,
        check_ordinary: Callable[[Element, Window, str, Constraints], tuple[bool, str]] | None = None,
        describe_window: Callable[[int], Window | None] | None = None,
        action_cooldown_s: float = ACTION_COOLDOWN_S,
        blocked_windows: tuple[str, ...] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Connect the parts.

        Args:
            read: Returns the text of a window, or ``None`` if it cannot be read just now. May raise ``OSError`` or
                ``RuntimeError``; that counts as ``None``.
            exists: Tells whether a window is still open.
            tell: Receives the sentence for the user. Called from the lookout's thread.
            every: Seconds between two looks.
            longest: Seconds after which a watch gives up.
            read_ocr: Optional fallback reader using local OCR for windows without readable UI Automation text.
            find_control: Optional callback finding a named visible control in ``hwnd`` for watch-and-act (CR23).
            act_on_control: Optional callback clicking an approved ordinary control for watch-and-act (CR23).
            check_ordinary: Optional callback judging whether a control click is ordinary (not strict/lasting/refused).
            describe_window: Optional callback returning the live :class:`Window` metadata for ``hwnd``.
            action_cooldown_s: Minimum seconds between consecutive watch-and-act clicks on the same watch.
            blocked_windows: Optional user-configured blocked window title keywords for sensitivity checks.
        """
        self._read, self._exists, self._tell = read, exists, tell
        self._read_ocr = read_ocr
        self._find_control = find_control
        self._act_on_control = act_on_control
        self._check_ordinary = check_ordinary
        self._describe_window = describe_window
        self._action_cooldown_s = max(0.0, action_cooldown_s)
        self._blocked_windows = blocked_windows
        self._clock = clock
        self._every, self._longest = every, longest
        self._watches: list[_Watch] = []
        self._action_watches: list[_ActionWatch] = []
        self._observations: deque[Observation] = deque(maxlen=MAX_OBSERVATIONS)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def recent_observations(self) -> tuple[Observation, ...]:
        """Return recent RAM-only sanitized watch verdicts for troubleshooting (CR57)."""
        with self._lock:
            return tuple(self._observations)

    def clear_observations(self) -> None:
        """Clear the in-memory watch observation ring buffer."""
        with self._lock:
            self._observations.clear()

    def _is_sensitive_hwnd(self, hwnd: int) -> bool:
        """Return whether ``hwnd`` is blocked, a password manager, or elevated when ``describe_window`` is set."""
        if self._describe_window is None:
            return False
        live_win = self._describe_window(hwnd)
        if live_win is None:
            return False
        from openskydive.policy import Policy

        policy = Policy("", self._blocked_windows) if self._blocked_windows is not None else Policy("")
        return policy.is_sensitive(live_win)

    def _note_obs(
        self,
        hwnd: int,
        kind: str,
        verdict: Literal["fired", "quiet", "skipped", "ended"],
        reason: str,
        text_chars: int = 0,
    ) -> None:
        obs = Observation(self._clock(), hwnd, kind, verdict, reason, text_chars)
        with self._lock:
            self._observations.append(obs)

    @property
    def count(self) -> int:
        """Number of open text and action watches."""
        with self._lock:
            return len(self._watches) + len(self._action_watches)

    def add(self, condition: Condition, hwnd: int) -> tuple[bool, str]:
        """Begin to watch window ``hwnd``; return whether that worked or is done already, and what to say."""
        if self._is_sensitive_hwnd(hwnd):
            self._note_obs(hwnd, condition.kind, "skipped", "blocked or sensitive window", 0)
            return False, "I cannot watch a sensitive, blocked, or elevated window."
        text, used_ocr = self._text(hwnd)
        if text is None:
            return False, "I cannot read the text of this window, so I cannot watch it."
        if condition.kind == "shows" and condition.met("", text, fuzzy=used_ocr):
            return True, f'It says "{condition.words}" already.'
        if condition.kind == "gone" and condition.met("", text, fuzzy=used_ocr):
            return False, f'I do not see "{condition.words}" in this window.'
        if condition.kind == "progress" and condition.met("", text, fuzzy=used_ocr):
            return True, "Progress is at 100% already."
        now = self._clock()
        with self._lock:
            if len(self._watches) + len(self._action_watches) >= MAX_WATCHES:
                return False, f"I am watching {MAX_WATCHES} things already. Say: stop watching."
            self._watches.append(
                _Watch(condition, hwnd, text, now + self._longest, last_words=word_list(text), stable_since=now)
            )
            self._ensure_thread()
        return True, "I will tell you. Keep the page open; you can go on working."

    def add_action(
        self,
        wish: ActionWish,
        hwnd: int,
        user_words: str,
        *,
        window: Window | None = None,
        constraints: Constraints | None = None,
    ) -> tuple[bool, str]:
        """Begin watching ``hwnd`` to click an ordinary named control whenever it appears (CR23).

        Only ordinary clicks qualify (no sending, deleting or typing). Refuses risky control names and sensitive
        windows immediately, and re-checks the live control with ``check_ordinary`` before every trigger. The
        restrictions the owner set when the watch was made judge every trigger of it (round 3, R10).
        """
        if (
            self._find_control is None
            or self._act_on_control is None
            or self._check_ordinary is None
            or self._describe_window is None
        ):
            return False, "Watch-and-act is not available right now."
        from openskydive.policy import OUTWARD, Policy, is_safe_watch_target

        held = constraints if constraints is not None else Constraints()
        live_win = window or self._describe_window(hwnd)
        policy = (
            Policy(user_words, self._blocked_windows, constraints=held)
            if self._blocked_windows is not None
            else Policy(user_words, constraints=held)
        )
        if live_win is not None and policy.is_sensitive(live_win):
            return False, "I cannot watch or click inside a sensitive or elevated window."
        outward = live_win is not None and live_win.exe.casefold() in OUTWARD
        safe, why = is_safe_watch_target(wish.target, outward=outward, window=live_win)
        if not safe:
            return False, f"{why}."
        duration = min(self._longest, max(1.0, wish.duration_s))
        bounded = ActionWish(wish.target, duration, min(MAX_WATCH_ACTIONS, max(1, wish.max_times)))
        with self._lock:
            if len(self._watches) + len(self._action_watches) >= MAX_WATCHES:
                return False, f"I am watching {MAX_WATCHES} things already. Say: stop watching."
            self._action_watches.append(_ActionWatch(bounded, hwnd, user_words, time.monotonic() + duration, held))
            self._ensure_thread()
        minutes = max(1, round(duration / 60.0))
        return True, f'I will click "{clean(wish.target, 60)}" whenever it appears for {minutes} min.'

    def _ensure_thread(self) -> None:
        if self._thread is None:
            self._wake.clear()
            self._thread = threading.Thread(target=self._run, name="lookout", daemon=True)
            self._thread.start()

    def stop(self) -> int:
        """End all text and action watches and return how many there were."""
        with self._lock:
            count = len(self._watches) + len(self._action_watches)
            self._watches.clear()
            self._action_watches.clear()
        self._wake.set()
        return count

    def _text(self, hwnd: int) -> tuple[str | None, bool]:
        primary: str | None = None
        try:
            primary = self._read(hwnd)
        except (OSError, RuntimeError) as exc:
            log.info("cannot read the watched window: %s", exc)
        if primary is not None and primary.strip():
            return primary, False
        if self._read_ocr is not None:
            try:
                fallback = self._read_ocr(hwnd)
            except (OSError, RuntimeError, OcrError) as exc:
                log.info("cannot OCR the watched window: %s", exc)
            else:
                if fallback is not None:
                    return fallback, True
        return primary, False

    def _run(self) -> None:
        while True:
            self._wake.wait(self._every)
            with self._lock:
                watches = list(self._watches)
                action_watches = list(self._action_watches)
                if not watches and not action_watches:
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
            for aw in action_watches:
                if news := self._look_action(aw):
                    with self._lock:
                        if aw not in self._action_watches:
                            continue
                        self._action_watches.remove(aw)
                    self._tell(news)

    def _look_action(self, watch: _ActionWatch) -> str | None:
        """Inspect one action watch; return a closing message when it ends, else ``None`` to keep watching."""
        assert self._find_control is not None and self._act_on_control is not None  # noqa: S101 - guarded in add_action
        assert self._check_ordinary is not None  # noqa: S101 - guarded in add_action
        if not self._exists(watch.hwnd):
            return f'Stopped watching "{clean(watch.wish.target, 60)}" (window closed; clicked {watch.acted} times).'
        now = time.monotonic()
        if now > watch.until:
            return f'Finished watching "{clean(watch.wish.target, 60)}" (clicked {watch.acted} times).'
        if watch.acted >= watch.wish.max_times:
            return f'Finished watching "{clean(watch.wish.target, 60)}" (limit of {watch.acted} reached).'
        if self._action_cooldown_s > 0 and watch.last_acted > 0 and now - watch.last_acted < self._action_cooldown_s:
            return None
        try:
            element = self._find_control(watch.hwnd, watch.wish.target)
        except (OSError, RuntimeError) as exc:
            log.info("cannot scan watched window for action: %s", exc)
            return None
        if element is None:
            return None
        live_win = self._describe_window(watch.hwnd) if self._describe_window else None
        if live_win is None:
            return None
        allowed, why = self._check_ordinary(element, live_win, watch.user_words, watch.constraints)
        if not allowed:
            return f'Stopped watching "{clean(watch.wish.target, 60)}": {why}.'
        try:
            outcome = self._act_on_control(watch.hwnd, element, watch.user_words, watch.constraints)
        except (OSError, RuntimeError) as exc:
            log.info("watch-and-act click failed: %s", exc)
            return None
        if outcome.requires_review:
            # The effect of the click is unknown: the watch stops and the owner checks before anything else (R09).
            return "I stopped this watch because its last operation could not be verified."
        if outcome.status in {"ok", "unverified"}:
            watch.acted += 1
            watch.last_acted = time.monotonic()
            if watch.acted >= watch.wish.max_times:
                return f'Finished watching "{clean(watch.wish.target, 60)}" (clicked {watch.acted} times).'
        elif outcome.refused or outcome.status == "declined":
            return f'Stopped watching "{clean(watch.wish.target, 60)}": {outcome.text}.'
        return None

    def _look(self, watch: _Watch) -> str | None:
        """Return what there is to tell about ``watch``, or ``None`` to go on."""
        kind = watch.condition.kind
        if not self._exists(watch.hwnd):
            self._note_obs(watch.hwnd, kind, "ended", "window closed")
            return "The window I was watching was closed."
        now = self._clock()
        if now > watch.until:
            self._note_obs(watch.hwnd, kind, "ended", "watch timed out")
            return "I stopped watching, because nothing happened for a long time."
        if self._is_sensitive_hwnd(watch.hwnd):
            self._note_obs(watch.hwnd, kind, "skipped", "blocked or sensitive window", 0)
            return None
        text, used_ocr = self._text(watch.hwnd)
        # An empty or unreadable text (blocked/minimized/loading) never triggers a false match.
        if not text:
            self._note_obs(watch.hwnd, kind, "skipped", "unreadable or empty window", 0)
            return None
        if kind == "quiet":
            current_words = word_list(text)
            if current_words != watch.last_words:
                watch.last_words = current_words
                watch.stable_since = now
                self._note_obs(watch.hwnd, kind, "quiet", "text still changing", len(text))
                return None
            if now - watch.stable_since >= watch.condition.quiet_s:
                self._note_obs(watch.hwnd, kind, "fired", "window stayed unchanged", len(text))
                return watch.condition.announce()
            self._note_obs(watch.hwnd, kind, "quiet", "waiting for stillness duration", len(text))
            return None
        if not watch.condition.met(watch.before, text, fuzzy=used_ocr):
            self._note_obs(watch.hwnd, kind, "quiet", "condition not met", len(text))
            return None
        self._note_obs(watch.hwnd, kind, "fired", "condition met", len(text))
        return watch.condition.announce()
