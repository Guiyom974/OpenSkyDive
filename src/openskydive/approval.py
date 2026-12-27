"""Which input may answer an open question: only physical input that began after the question appeared (CR22).

The bar asks; :mod:`openskydive.app` calls these rules for each kind of answer. All times are ``time.perf_counter()``
values. On Windows that clock is the same in every process, so the guard process's times can be compared with the
app's, as they already were for clicks. Places are physical desktop pixels, in which both processes see the screen.

:class:`Resolution` is how a question ended. Only an explicit yes or no is the owner's answer; a question that was
withdrawn, stopped or left unanswered is neither (round 3, R05).

Entry points: :class:`RealClick`, :func:`click_counts`, :func:`keys_count`, :func:`speech_counts`, :class:`Resolution`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from openskydive.geometry import Point, Rect
from openskydive.language import fold

# Polite acknowledgements that must NEVER count as spoken approval (CR56).
_THANKS_WORDS = frozenset({"thanks", "thank", "merci", "danke", "gracias", "grazie", "obrigado", "obrigada"})
_EXPLICIT_YES_WORDS = frozenset(
    {"yes", "yeah", "yep", "oui", "ouais", "confirm", "confirme", "approve", "si", "ja", "sim", "tak", "ano"}
)


def is_polite_non_approval(text: str) -> bool:
    """Return whether ``text`` is a polite thanks/acknowledgement that must never approve a confirmation (CR56)."""
    tokens = set(re.findall(r"[a-z]+", fold(text.casefold())))
    return bool(tokens & _THANKS_WORDS) and not bool(tokens & _EXPLICIT_YES_WORDS)


# A click this early was meant for whatever was there before the question.
ARM_S = 0.7
# A click on Yes must come from a real mouse button, let go this recently. Qt clicks when the button comes up, so the
# time counts from there: a slow or hesitant press is still the user's.
CLICK_MAX_AGE_S = 1.0


class Resolution(StrEnum):
    """How a question ended; the first one counts."""

    APPROVED = "approved"
    DECLINED = "declined"
    # The owner changed the request, so the question no longer applies.
    WITHDRAWN = "withdrawn"
    STOPPED = "stopped"
    # Nobody answered in time.
    EXPIRED = "expired"


class QuestionExpired(Exception):  # noqa: N818 - an outcome, not an error
    """Nobody answered the question in time. Nothing was approved, and nobody said no."""


@dataclass(frozen=True)
class RealClick:
    """When and where the guard last saw a real mouse button go down, and that same button come up again.

    Injected input never changes it: the guard drops events that carry ``LLMHF_INJECTED``.

    Attributes:
        pressed: When the button went down (``time.perf_counter`` clock); 0 if no button was used yet.
        down_at: Where it went down, in physical desktop pixels.
        released: When it came up again; earlier than ``pressed`` while it is still held down.
        up_at: Where it came up, in physical desktop pixels.
    """

    pressed: float = 0.0
    down_at: Point = Point(0, 0)
    released: float = 0.0
    up_at: Point = Point(0, 0)


def armed(shown: float, now: float) -> bool:
    """Return whether a question shown at ``shown`` may be answered yes at ``now``."""
    return now - shown > ARM_S


def click_counts(shown: float, now: float, click: RealClick, yes: Rect) -> bool:
    """Return whether a click on Yes, handled at ``now``, is the user's.

    ``click`` is the guard's last real button; ``yes`` is where the bar's Yes is, in the same physical pixels. Like a
    click of Qt's own, the button must have gone down on Yes and come up on Yes. It must have gone down after the
    question was armed and come up less than a second ago, however long it was held. A wheel turn, a press or a
    release elsewhere, or a button still held, never lends its time to a synthetic click on Yes.
    """
    pressed_on_yes = click.pressed > shown + ARM_S and yes.contains(click.down_at)
    released_on_yes = click.released >= click.pressed and yes.contains(click.up_at)
    recent = now - click.released < CLICK_MAX_AGE_S
    return armed(shown, now) and pressed_on_yes and released_on_yes and recent


def keys_count(shown: float, talk_down: float, enter_down: float, now: float) -> bool:
    """Return whether talk key + Enter approves a question shown at ``shown``.

    Both keys must have gone down after the question appeared, Enter only once it was armed. A talk key that was held
    from before (typed ahead, or held for an earlier sentence) never counts.
    """
    return talk_down > shown and enter_down > shown + ARM_S and armed(shown, now)


def speech_counts(
    shown: float,
    talk_down: float,
    now: float,
    *,
    strict: bool,
    hands_free: bool = False,
    text: str = "",
) -> bool:
    """Return whether a spoken yes approves: never for a strict question, hands-free, or polite thanks (R7, CR56).

    ``talk_down`` is when the talk key went down, or when hands-free speech started if ``hands_free`` is true. While
    listening hands-free the microphone is open, so a spoken yes never approves either: anyone nearby could say it and
    the bar's Yes (or the talk key with Enter) must be used instead (R7).
    """
    if strict or hands_free:
        return False
    if text and is_polite_non_approval(text):
        return False
    return talk_down > shown and armed(shown, now)
