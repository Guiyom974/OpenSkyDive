"""Point-and-speak: "click here" and "what is this?" at the real mouse pointer (R14).

The pointer is the user's own, so a deictic request is resolved before planning: "click here" becomes a click on the
control under the pointer, and "what is this?" a look at the small area around it. The planner is also told, in one
short line, which control the pointer rests on, so it can understand "this" and "here" in longer requests.

Entry points: :func:`understand`, :func:`element_under`, :func:`pointer_line`, :class:`ClickHere`, :class:`WhatIsThis`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from openskydive.geometry import Point
from openskydive.state import Element, Snapshot

ClickKind = Literal["left", "double", "right"]

_CLICK_HERE = re.compile(
    r"^(?:please\s+)?(?:(?P<click>click|press|tap)|(?P<kind>double|right)(?:[- ]click|click))"
    r"(?:\s+(?:on|at))?\s+(?:right\s+)?(?:here|this|this one|this thing|there)[.!?]*$",
    re.IGNORECASE,
)
_WHAT_IS_THIS = re.compile(
    r"^(?:please\s+)?(?:what(?:'s|’s| is|s)?\s+(?:this|that|it)(?:\s+(?:here|thing|button|icon|picture|image))?"
    r"|(?:explain|describe)\s+this(?:\s+here)?)[?.!]*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ClickHere:
    """The user asked to click whatever the mouse pointer rests on."""

    kind: ClickKind = "left"


@dataclass(frozen=True)
class WhatIsThis:
    """The user asked what the thing under the mouse pointer is."""

    question: str = "What is this?"


Wish = ClickHere | WhatIsThis


def understand(request: str) -> Wish | None:
    """Recognise "click here" (left, double or right) and "what is this?"; ``None`` for anything else."""
    text = " ".join(request.strip().split())
    if not text:
        return None
    if (found := _CLICK_HERE.fullmatch(text)) is not None:
        one = found.groupdict()
        kind: ClickKind = "left"
        if one.get("kind"):
            kind = "double" if one["kind"].casefold().startswith("double") else "right"
        return ClickHere(kind)
    if _WHAT_IS_THIS.fullmatch(text):
        return WhatIsThis()
    return None


def element_under(seen: Snapshot, point: Point) -> Element | None:
    """Return the smallest listed control covering ``point``, or ``None`` when none does."""
    covering = [element for element in seen.elements if not element.offscreen and element.rect.contains(point)]
    if not covering:
        return None
    return min(covering, key=lambda element: element.rect.area)


def pointer_line(seen: Snapshot, point: Point) -> str:
    """Return one short planner line about what the mouse pointer rests on, or ``""`` when there is nothing to say."""
    element = element_under(seen, point)
    if element is not None:
        return f"Mouse pointer: on {element.label()}"
    window = next((w for w in seen.windows if not w.minimized and w.rect.contains(point)), None)
    if window is not None:
        return f'Mouse pointer: in the window "{window.title}" (no listed control under it)'
    return ""
