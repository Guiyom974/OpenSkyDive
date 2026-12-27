"""Names of keys and shortcuts, and their Windows key codes. Only keys listed here can ever be pressed."""

from __future__ import annotations

import re
from dataclasses import dataclass

MODIFIERS = {"ctrl": 0x11, "shift": 0x10, "alt": 0x12, "win": 0x5B}

KEYS: dict[str, int] = {
    "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20, "backspace": 0x08, "delete": 0x2E, "insert": 0x2D,
    "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
    "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
    "plus": 0xBB, "minus": 0xBD, "comma": 0xBC, "period": 0xBE,
    **{f"f{n}": 0x6F + n for n in range(1, 13)},
    **{chr(c): c - 32 for c in range(ord("a"), ord("z") + 1)},
    **{str(n): 0x30 + n for n in range(10)},
}  # fmt: skip

_ALIASES = {
    "control": "ctrl", "strg": "ctrl", "option": "alt", "windows": "win", "super": "win", "cmd": "ctrl", "meta": "win",
    "return": "enter", "numpad_enter": "enter", "kp_enter": "enter", "numpadenter": "enter",
    "escape": "esc", "del": "delete", "ins": "insert", "pgup": "pageup", "pgdn": "pagedown",
    "spacebar": "space", "arrowleft": "left", "arrowright": "right", "arrowup": "up", "arrowdown": "down",
    "=": "plus", "-": "minus", ",": "comma", ".": "period",
}  # fmt: skip

# Keys on the extended part of the keyboard need a flag, or they act as their numeric-pad twins.
EXTENDED = frozenset({0x2E, 0x2D, 0x24, 0x23, 0x21, 0x22, 0x25, 0x26, 0x27, 0x28, 0x5B})


class UnknownKeyError(ValueError):
    """The text does not name a key or shortcut from the list."""


@dataclass(frozen=True)
class Chord:
    """One key with any modifiers held."""

    modifiers: frozenset[str]
    key: str

    def __str__(self) -> str:
        return "+".join([m for m in ("ctrl", "alt", "shift", "win") if m in self.modifiers] + [self.key])

    @property
    def codes(self) -> list[int]:
        """Key codes in the order they are pressed."""
        held = [MODIFIERS[m] for m in ("ctrl", "alt", "shift", "win") if m in self.modifiers]
        return [*held, MODIFIERS[self.key] if self.key in MODIFIERS else KEYS[self.key]]


def parse_hold(text: str) -> Chord:
    """Read a key, modifier or chord that may be held down, such as ``w``, ``shift`` or ``ctrl+shift``.

    Unlike :func:`parse`, standalone modifiers (``ctrl``, ``shift``, ``alt``, ``win``) and modifier-only chords are
    accepted for ``hold``. Duplicates and unknown names are still refused.

    Raises:
        UnknownKeyError: if any part is unknown, duplicated, or not a holdable key or modifier chord.
    """
    squeezed = re.sub(r"\s+", "", text.casefold())
    if not squeezed:
        raise UnknownKeyError(f"{text[:40]!r} is not a key or modifier I can hold")
    squeezed = re.sub(r"(^|\+)\+$", r"\1plus", squeezed)
    parts = [_ALIASES.get(p, p) for p in squeezed.split("+")]
    if "" in parts or len(set(parts)) != len(parts):
        raise UnknownKeyError(f"{text[:40]!r} is not a key or modifier I can hold")
    key = parts[-1]
    modifiers = frozenset(parts[:-1])
    if not modifiers <= set(MODIFIERS) or (key not in KEYS and key not in MODIFIERS):
        raise UnknownKeyError(f"{text[:40]!r} is not a key or modifier I can hold")
    return Chord(modifiers, key)


def parse(text: str) -> Chord:
    """Read a shortcut such as ``ctrl+shift+n``, ``Page Down`` or ``Ctrl + +``.

    Raises:
        UnknownKeyError: if any part is not in the list, or there is not exactly one main key.
    """
    squeezed = re.sub(r"\s+", "", text.casefold())
    # "ctrl++" means ctrl and plus; make the key explicit before splitting on the separator.
    squeezed = re.sub(r"(^|\+)\+$", r"\1plus", squeezed)
    parts = [_ALIASES.get(p, p) for p in squeezed.split("+")]
    modifiers = frozenset(p for p in parts[:-1] if p in MODIFIERS)
    key = parts[-1]
    if len(modifiers) != len(parts) - 1 or (key not in KEYS and key != "win"):
        raise UnknownKeyError(f"{text[:40]!r} is not a key or shortcut I can press")
    return Chord(modifiers, key)
