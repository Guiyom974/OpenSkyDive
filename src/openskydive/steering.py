"""Understands corrections, such as "no, type good morning instead", said during a task or right after it.

Without this, every request would stand alone, and a correction would lose what it corrects. The old request is added as
context for the planner. What is allowed still depends on the user's own words, and a "no" or "don't" takes back any
earlier permission to send or delete something.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from openskydive import language, limits
from openskydive.inbox import Change
from openskydive.policy import without_risky_words
from openskydive.state import words

# Beyond this, a chain of corrections would crowd out the screen in the prompt.
MAX_GOAL = 900

_STARTS = re.compile(
    r"(?:no|nope|not|actually|wait|sorry|oops|rather|instead|i mean|i meant|make (?:it|that|them|this)|"
    r"change (?:it|that|them)|but|also|and)\b[ ,.:;-]*(?P<rest>.*)",
    re.IGNORECASE | re.DOTALL,
)
_PROHIBITING = re.compile(
    r"(?:don['’]?t|do not|never|without|n['’]|ne\b|sans\b|just a draft|draft only|juste un brouillon|"
    r"brouillon seulement)",
    re.IGNORECASE,
)
_ENDS = re.compile(r".+\b(?:instead|as well|too)[.!]?", re.IGNORECASE | re.DOTALL)
_TAKES_BACK = re.compile(r"\b(?:no|nope|not|never|without|don['’]?t|do not|instead|wait|cancel)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Earlier:
    """The request before this one.

    ``constraints`` is what the owner restricted as that request left it; ``None`` means it is read from ``said``.
    ``origin`` says who asked: ``""`` for the owner, ``"mcp:<client>"`` or ``"remote:<phone>"`` for another caller.
    """

    goal: str
    said: str
    # How far it got: "running", "done" or "stopped".
    state: str
    constraints: limits.Constraints | None = None
    origin: str = ""

    def restrictions(self) -> limits.Constraints:
        """Return what the owner restricted for this request."""
        return self.constraints if self.constraints is not None else limits.Constraints().update(self.said)


def rules_out(text: str) -> bool:
    """Return whether ``text`` begins with a prohibition or a condition, new or already in force (CR27, round 3).

    "Don't send it" said again while a draft-only task runs is still a correction: standing alone, it would become a
    request of its own and wait in the queue.
    """
    text = " ".join(text.split())
    return bool(_PROHIBITING.match(text) and (limits.analyse(text).denied or limits.ambiguous_kinds(text)))


def correction(text: str, earlier: Earlier) -> Change | None:
    """Combine a correction with the request it belongs to.

    Args:
        text: What the user said now.
        earlier: The request that is running or has just ended.

    Returns:
        The request for the planner, the user's own words for the policy, ``text``, and the restrictions as they stand
        now; or ``None`` if ``text`` stands on its own.
    """
    text = " ".join(text.split())
    # A sentence that begins with a prohibition ("don't send it", "n'envoie pas") is a correction on its own, and a
    # long goal never stops the owner from ruling something out (CR27).
    prohibits = rules_out(text)
    start = _STARTS.fullmatch(text)
    if not (start and start["rest"].strip(" .!?,")) and not _ENDS.fullmatch(text) and not prohibits:
        return None
    if earlier.origin:
        # A phone's or another agent's task is never the basis of owner steering (round 3, R10, its 5.2): its request
        # text is not the owner's, so the owner's words stand alone and only stop that task. The running task is
        # stopped as before; what the words permit is judged from themselves alone.
        return Change(text, text, text, limits.Constraints().update(text))
    goal = earlier.goal
    if len(goal) > MAX_GOAL:
        if not prohibits:
            return None
        goal = goal[:MAX_GOAL].rsplit(" ", 1)[0] + " ..."
    if earlier.state == "done":
        # What was finished must not be done a second time, so its words permit nothing any more.
        goal = f'{text} (This follows the request "{goal}", which is done already. Do only what is new.)'
        return Change(goal, text, text, limits.Constraints().update(text))
    how = "While you were working on this" if earlier.state == "running" else "This was stopped before the end. Then"
    return _combine(text, earlier, goal, how)


def restatement(text: str, earlier: Earlier) -> Change:
    """Combine what the owner says after an overflow paused the task with the request it restates (round 3, R03).

    Any words count here, not only those that sound like a correction: the task asked the owner what to finish.
    """
    text = " ".join(text.split())
    goal = earlier.goal
    if len(goal) > MAX_GOAL:
        goal = goal[:MAX_GOAL].rsplit(" ", 1)[0] + " ..."
    return _combine(text, earlier, goal, "You paused because several changes were waiting. Then")


def _combine(text: str, earlier: Earlier, goal: str, how: str) -> Change:
    """Return the correction ``text`` of the running or stopped ``earlier``, with its words and restrictions."""
    constraints = earlier.restrictions().update(text)
    # A phone's task has no words of the owner, so only the correction counts as theirs (round 3, R04).
    said = f"{earlier.said} {text}".strip()
    # "n'envoie pas" takes back a permission just as "don't send it" does (CR10).
    if _TAKES_BACK.search(text) or words(text) & language.words_for("takes_back"):
        # Stripping the risky words also strips the word that a "don't send" was read from, so what the owner ruled
        # out travels in ``constraints`` and never in the words (CR27, round 3).
        said = without_risky_words(said)
    goal = (
        f'{goal} ({how}, the user said: "{text}". That counts more than the request before it. Parts of the '
        "request may be done already; look at the screen first.)"
    )
    return Change(goal, said, text, constraints)
