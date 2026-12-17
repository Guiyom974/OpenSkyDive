"""Understands corrections, such as "no, type good morning instead", said during a task or right after it.

Without this, every request would stand alone, and a correction would lose what it corrects. The old request is added as
context for the planner. What is allowed still depends on the user's own words, and a "no" or "don't" takes back any
earlier permission to send or delete something.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from openskydive import language
from openskydive.policy import without_risky_words
from openskydive.state import words

# Beyond this, a chain of corrections would crowd out the screen in the prompt.
MAX_GOAL = 900

_STARTS = re.compile(
    r"(?:no|nope|not|actually|wait|sorry|oops|rather|instead|i mean|i meant|make (?:it|that|them|this)|"
    r"change (?:it|that|them)|but|also|and)\b[ ,.:;-]*(?P<rest>.*)",
    re.IGNORECASE | re.DOTALL,
)
_ENDS = re.compile(r".+\b(?:instead|as well|too)[.!]?", re.IGNORECASE | re.DOTALL)
_TAKES_BACK = re.compile(r"\b(?:no|nope|not|never|without|don['’]?t|do not|instead|wait|cancel)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Earlier:
    """The request before this one."""

    goal: str
    said: str
    # How far it got: "running", "done" or "stopped".
    state: str


def steer(text: str, earlier: Earlier) -> tuple[str, str] | None:
    """Combine a correction with the request it belongs to.

    Args:
        text: What the user said now.
        earlier: The request that is running or has just ended.

    Returns:
        The request for the planner and the user's own words for the policy, or ``None`` if ``text`` stands on its own.
    """
    text = " ".join(text.split())
    start = _STARTS.fullmatch(text)
    if not (start and start["rest"].strip(" .!?,")) and not _ENDS.fullmatch(text):
        return None
    if len(earlier.goal) > MAX_GOAL:
        return None
    if earlier.state == "done":
        # What was finished must not be done a second time, so its words permit nothing any more.
        return f'{text} (This follows the request "{earlier.goal}", which is done already. Do only what is new.)', text
    said = f"{earlier.said} {text}"
    # "n'envoie pas" takes back a permission just as "don't send it" does (CR10).
    if _TAKES_BACK.search(text) or words(text) & language.words_for("takes_back"):
        said = without_risky_words(said)
    how = "While you were working on this" if earlier.state == "running" else "This was stopped before the end. Then"
    goal = (
        f'{earlier.goal} ({how}, the user said: "{text}". That counts more than the request before it. Parts of the '
        "request may be done already; look at the screen first.)"
    )
    return goal, said
