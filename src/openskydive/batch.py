"""Validation and rebinding of ordinary local form-field plans (round 3, R16).

The evidence lives on the snapshot: eligibility needs a complete value, a stable runtime id, an automation id and a
parent identity from the control view, and the window must be an explicitly qualified local form. Binding captures
every member before the first effect, and rebinding refuses a batch whose field changed, moved to a popup or lost its
identity. The product configuration keeps the planning limit at one and the form list empty, so no batch activates
until both are deliberately raised. The parent identity is read only while ``Uia.read_parents`` is on, because it costs
a question to the other app for every text field: whoever wires batching in switches that on, too.
"""

from __future__ import annotations

from dataclasses import dataclass

from openskydive.state import Element, Snapshot
from openskydive.tools import Call


@dataclass(frozen=True, slots=True)
class Field:
    """Evidence identifying one editable field before a proposed write."""

    hwnd: int
    pid: int
    exe: str
    window_class: str
    window_title: str
    runtime_id: tuple[int, ...]
    automation_id: str
    parent_identity: tuple[int, ...]
    name: str
    old_value: str


@dataclass(frozen=True, slots=True)
class BoundWrite:
    """One proposed field replacement and its original target evidence."""

    field: Field
    text: str


def eligible(element: Element) -> bool:
    """Return whether this element has sufficient evidence for field-only batching."""
    return (
        element.type == "Edit"
        and element.takes_text
        and not element.multiline
        and not element.offscreen
        and not element.in_popup
        and not element.password
        and not element.ocr
        and bool(element.name.strip())
        and bool(element.runtime_id)
        and bool(element.automation_id)
        and bool(element.parent_identity)
        and element.value_complete
        and "Value" in element.patterns
        and "ReadOnly" not in element.patterns
    )


def planning_limit(
    seen: Snapshot,
    configured: int,
    *,
    local_forms: frozenset[str],
    acting: bool,
    background: bool,
    sensitive: bool,
) -> int:
    """Choose a bounded planning limit from trusted application evidence."""
    window = seen.active
    if (
        configured <= 1
        or not acting
        or background
        or sensitive
        or window is None
        or window.elevated
        or window.exe.casefold() not in local_forms
        or any(e.in_popup for e in seen.elements)
    ):
        return 1

    count = sum(eligible(e) for e in seen.elements)
    return max(1, min(configured, 3, count))


def identity(seen: Snapshot, element: Element) -> Field:
    """Capture exact, non-display target evidence."""
    window = seen.active
    if window is None or not eligible(element):
        raise ValueError("field is not eligible")
    return Field(
        window.hwnd,
        window.pid,
        window.exe.casefold(),
        window.class_name,
        window.title,
        element.runtime_id,
        element.automation_id,
        element.parent_identity,
        element.name,
        element.value,
    )


def bind(calls: tuple[Call, ...], seen: Snapshot) -> tuple[BoundWrite, ...]:
    """Bind every proposal before admitting any member of a batch."""
    if not 2 <= len(calls) <= 3:
        raise ValueError("not a supported field batch")

    writes = []
    used: set[tuple[int, ...]] = set()

    for call in calls:
        if call.tool != "write" or call.args.get("mode") != "replace":
            raise ValueError("only ordinary replacements may be batched")

        element = seen.element(call.args["element"])
        if element is None or not eligible(element):
            raise ValueError("insufficient target evidence")

        field = identity(seen, element)
        if field.runtime_id in used:
            raise ValueError("a field occurs more than once")

        used.add(field.runtime_id)
        text = call.args["text"]
        if not text or any(c in text for c in "\r\n"):
            raise ValueError("batch values must be single-line text")

        writes.append(BoundWrite(field, text))

    return tuple(writes)


def rebind(write: BoundWrite, seen: Snapshot) -> Call | None:
    """Return the current call only when the expected field is unchanged."""
    if seen.active is None or any(e.in_popup for e in seen.elements):
        return None

    matches = [element for element in seen.reachable() if eligible(element) and identity(seen, element) == write.field]
    if len(matches) != 1:
        return None

    return Call(
        "write",
        {"element": matches[0].id, "text": write.text, "mode": "replace"},
    )


def remaining_valid(writes: tuple[BoundWrite, ...], seen: Snapshot) -> bool:
    """Check every untouched field, not just the next field."""
    return all(rebind(write, seen) is not None for write in writes)
