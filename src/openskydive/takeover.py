"""Classify interruptions without relying on elapsed time alone (round 3, R12).

An interruption is not one event: incidental movement while the assistant works is not the owner taking over, a click
or key in the target window is, and a prior operation whose effect is unknown must not be continued on an ordinary
"continue" at all. :func:`classify` maps the facts available when an interruption happens to one of three recovery
behaviours:

- ``REOBSERVE``: nothing suggests the owner meant to take over; wait for 1.5 seconds of quiet, then look again.
- ``CONTINUE``: the owner took over (or the facts are incomplete); pause the task and wait for "continue".
- ``REVIEW``: the effect of the prior operation is unknown; nothing goes on until the owner has checked the screen.

A pause that nobody answers ends the task after :data:`openskydive.inbox.PAUSE_TIMEOUT_S` (ten minutes), raising
:class:`openskydive.guard.Stopped` from :meth:`openskydive.inbox.TaskControl.wait_runnable`.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

#: How long the owner must leave mouse and keyboard alone after incidental movement before the task looks again.
RESUME_AFTER_S = 1.5
#: An interaction lasting at least this long is a real takeover, not incidental movement.
TAKEOVER_S = 4.0


class Response(StrEnum):
    """What an interruption requires."""

    REOBSERVE = "reobserve"
    CONTINUE = "continue"
    REVIEW = "review"


@dataclass(frozen=True, slots=True)
class Interruption:
    """Facts available when the owner intervenes during a step."""

    explicit_pause: bool = False
    foreground_changed: bool = False
    target_input: bool = False
    duration_s: float = 0.0
    effect_unknown: bool = False
    evidence_complete: bool = True


def classify(event: Interruption) -> Response:
    """Choose the conservative recovery behaviour for ``event`` (round 3, R12).

    An unknown effect always needs a review, whatever else was seen. An explicit pause, a changed foreground, input in
    the target, an interaction of four seconds or more, or incomplete evidence all need the owner's "continue". Only
    incidental movement with complete evidence is answered by waiting for quiet and looking again.
    """
    if event.effect_unknown:
        return Response.REVIEW
    if (
        event.explicit_pause
        or event.foreground_changed
        or event.target_input
        or event.duration_s >= TAKEOVER_S
        or not event.evidence_complete
    ):
        return Response.CONTINUE
    return Response.REOBSERVE
