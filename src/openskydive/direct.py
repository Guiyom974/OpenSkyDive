"""Commands carried out directly, without a model: read the window aloud and dictate.

The main entry point is :func:`run`, which the session calls before anything is planned. Only a request that consists
of nothing but the command counts. What is done still
goes through the desktop, so the policy, the guard and the refusals are the same as for a planned step.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

from openskydive.agent import Result, Step, review_result
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.tools import Call

# About a minute and a half of speech. A longer page is cut after a whole sentence.
MAX_SPOKEN = 1500

_PLEASE = (
    r"(?:(?:please|ok|okay|hey|can you|could you|would you|"
    r"s['’]il te pla[iî]t|s['’]il vous pla[iî]t|stp|svp|peux[- ]tu|pourrais[- ]tu|pouvez[- ]vous)[,]?\s+)*"
)
_READ = re.compile(
    _PLEASE
    + r"(?:"
    + r"read (?:me )?(?:"
    + r"(?:this|the) (?:window|page|document|screen)(?: (?:aloud|out loud|to me))?"
    + r"|(?:this|it) (?:aloud|out loud|to me)"
    + r")"
    + r"|lis(?:[- ]moi)? (?:"
    + r"(?:cette |la |ce |cet )?(?:fen[eê]tre|page|document|[eé]cran)(?: [aà] voix haute)?"
    + r"|(?:[cç]a|ceci|cela) [aà] voix haute"
    + r")"
    + r")(?:[,]?\s+(?:please|s['’]il te pla[iî]t|s['’]il vous pla[iî]t|stp|svp))?[.!?]*",
    re.IGNORECASE,
)
# The words after "dictate" / "dicte" are typed exactly as they were heard, so nothing is stripped from them (CR56).
_DICTATE = re.compile(_PLEASE + r"(?:dictate|dicte)(?:\s*[:,]\s*|\s+)(?P<text>\S.*)", re.IGNORECASE | re.DOTALL)


def wants_reading(request: str) -> bool:
    """Return whether ``request`` asks for the window in front to be read aloud."""
    return _READ.fullmatch(request.strip()) is not None


def dictation(request: str) -> str | None:
    """Return the words to type for ``"dictate ..."``, or ``None``."""
    found = _DICTATE.fullmatch(request.strip())
    return found["text"] if found else None


def spoken(text: str) -> str:
    """Return ``text`` as it is read aloud: at most :data:`MAX_SPOKEN` characters, cut after a sentence."""
    text = " ".join(text.split())
    if len(text) <= MAX_SPOKEN:
        return text
    cut = text[:MAX_SPOKEN]
    end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "))
    return f"{cut[: end + 1] if end > 0 else cut} (there is more)"


def run(request: str, hands: Any, on_step: Callable[[Step], None], hear_ms: float = 0.0) -> Result | None:
    """Carry out ``request`` if it is a direct command; ``None`` means that it is none.

    Args:
        request: The owner's own words.
        hands: The desktop, with ``read_front``, ``observe`` and ``perform``.
        on_step: Records a step that changed something.
        hear_ms: How long hearing the request took, for the step log.
    """
    reading = wants_reading(request)
    words = None if reading else dictation(request)
    if not reading and words is None:
        return None
    try:
        if reading:
            outcome, page = hands.read_front()
            return Result("fail", outcome.text) if page is None else Result("done", spoken(page.gist()))
        seen = hands.observe(request, beyond=False)
        field = seen.focused
        if field is None or not field.takes_text:
            return Result("fail", "Click into a text field first, then say it again.")
        call = Call("write", {"element": field.id, "text": words, "mode": "add"})
        started = time.perf_counter()
        outcome = hands.perform(call, seen, request)
    except Stopped:
        return Result("stopped", "Stopped.")
    except Interrupted:
        return Result("fail", "You took over the mouse or keyboard, so I stopped.")
    except GuardDead as exc:
        return Result("fail", f"I had to stop: {exc}.")
    step = Step(1, call, outcome, 0.0, (time.perf_counter() - started) * 1000, mode="act", hear_ms=hear_ms)
    on_step(step)
    if outcome.requires_review:
        return review_result([step])
    return Result("done" if outcome.status in {"ok", "unverified"} else "fail", outcome.text, [step])
