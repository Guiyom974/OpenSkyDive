"""Scope (CR12): limit what OpenSkyDive sees and uses to the windows of one program, or to one screen.

The user says "only work in Excel", "stay on this screen" or "only on the left screen", or picks it from the right-click
menu, and "you may use everything" lifts it. While a scope is set, :class:`openskydive.desktop.Desktop` lists only the
windows inside it, masks what lies outside in every picture, and refuses any action outside it. A scope only ever
narrows: the blocked-windows check and every question still come first. It lasts until it is lifted or the app quits.

Entry points: :func:`understand` for the spoken commands, :func:`for_program` and :func:`for_screen` to make one,
:func:`choices` for the menu, and :class:`Scope` itself.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import PureWindowsPath
from typing import Literal

from openskydive.apps import App, canonical, match
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.state import Window, clean, words

Kind = Literal["program", "screen", "region"]
# The longest name a scope is shown with; it comes from a window title, which is untrusted text.
MAX_NAME = 30
LIFT = "say 'you may use everything' to lift it"
# A drawn region smaller than this in either direction is treated as a stray click, not a scope (R14).
MIN_REGION_PX = 24

_POLITE = re.compile(r"^(?:(?:please|now|ok|okay|from now on|for now)\s+)+|\s+(?:please|for now|from now on)$")
_EVERYTHING = re.compile(
    r"(?:you (?:may|can) (?:use|work (?:in|on|with)) |(?:use|work with) )"
    r"(?:everything|all (?:the )?(?:apps|windows|screens|programs))(?: again)?"
    r"|(?:lift|remove|drop) the (?:limit|scope)|no more (?:limits?|scope)"
)
# Words that mean the program or screen in front, as in "stay in this window".
_HERE = frozenset({"this", "current", "same", "one"})
_HERE_PHRASES = frozenset(
    {"cette fenêtre", "cette fenetre", "ce programme", "cette appli", "cette application", "appli active",
     "application active"}
)  # fmt: skip
_ARTICLES = frozenset({"the", "a", "my", "le", "la", "les", "l", "un", "une"})
_SCREEN = re.compile(
    r"(?:(?:only|just) (?:work|act|stay|look) on|(?:work|act|stay|look) only on|stay on|only on|just on|keep to"
    r"|only use|just use|use only) (?P<which>.+?) (?:screen|monitor|display)"
)
_PROGRAM = re.compile(
    r"(?:(?:only|just) (?:work|act|stay|look) (?:in|with)|(?:work|act|stay|look) only (?:in|with)|only use|just use"
    r"|stay in|only in|just in|limit yourself to|keep to) (?:the )?(?P<what>.+?)(?: app| application| program| window"
    r"| windows)?"
)


@dataclass(frozen=True)
class Scope:
    """Where OpenSkyDive may look and act: the windows of one program, one screen, or a drawn region (R14).

    ``key`` is the program file in lower case (``excel.exe``), the device name of the screen, or ``"region"``; ``name``
    is what the user hears, such as "Excel", "the left screen" or "the chosen area". ``rect`` is the region in desktop
    pixels for a region scope.
    """

    kind: Kind
    key: str
    name: str
    rect: Rect | None = None

    def holds(self, window: Window, layout: Layout) -> bool:
        """Return whether ``window`` lies inside the scope: its program, its screen, or an overlap with the region."""
        if self.kind == "program":
            return window.exe.casefold() == self.key
        if self.kind == "region":
            return self.rect is not None and self.rect.intersect(window.rect).area > 0
        monitor = layout.monitor_of(window.rect)
        return monitor is not None and monitor.device == self.key

    def holds_point(self, point: Point, layout: Layout) -> bool:
        """Return whether ``point`` may be used: anywhere for a program (its window is checked), else in the area."""
        if self.kind == "program":
            return True
        if self.kind == "region":
            return self.rect is not None and self.rect.contains(point)
        monitor = layout.monitor_at(point)
        return monitor is not None and monitor.device == self.key

    def area(self, layout: Layout) -> Rect | None:
        """Return the area of a screen or region scope, or ``None`` for a program or a screen that is gone."""
        if self.kind == "program":
            return None
        if self.kind == "region":
            return self.rect
        return next((m.rect for m in layout.monitors if m.device == self.key), None)

    def refusal(self) -> str:
        """Say why an action outside the scope is not done, and how to lift the scope."""
        return f"I am limited to {self.name}; {LIFT}"

    def badge(self) -> str:
        """Return the short text the bar shows while the scope is set."""
        return f"Only {self.name}"

    def told(self) -> str:
        """Say what the user has just limited OpenSkyDive to, and how to lift it."""
        where = {"screen": f"on {self.name}", "region": f"inside {self.name}"}.get(self.kind, f"in {self.name}")
        return f"I only work {where} now. Say 'you may use everything' to lift it."


LIFTED = "I may use every app and screen again."
NOTHING_TO_LIFT = "There was no limit; I may use every app and screen."
# A longer name is most likely a whole request that starts like a scope ("only in Excel, add up column B").
MAX_WORDS = 4


@dataclass(frozen=True)
class Wish:
    """A spoken scope command: a program by its words, a screen by its words, or everything again."""

    kind: Literal["program", "screen", "everything"]
    words: str = ""


def understand(request: str) -> Wish | None:
    """Recognise "only work in Excel", "stay on this screen", "only on the left screen" and "you may use everything".

    Returns:
        The wish, or ``None`` when the request is about something else.
    """
    text = " ".join(re.sub(r"[.!?,]+", " ", request.casefold().replace("’", "'")).split())
    while (shorter := _POLITE.sub("", text)) != text:
        text = shorter
    if _EVERYTHING.fullmatch(text):
        return Wish("everything")
    if (found := _SCREEN.fullmatch(text)) and len(found["which"].split()) <= MAX_WORDS:
        return Wish("screen", found["which"].removeprefix("the ").strip())
    if (found := _PROGRAM.fullmatch(text)) and 0 < len(found["what"].split()) <= MAX_WORDS:
        return Wish("program", found["what"].strip())
    return None


# Programs whose window titles do not name them, such as File Explorer's "Downloads".
_KNOWN_NAMES = {"explorer.exe": "File Explorer"}


def _app_part(title: str) -> str:
    """Return the part of a window title that names its program, as in "Budget.xlsx - Excel"."""
    rest, dash, app = clean(title, 200).replace("—", "-").rpartition(" - ")
    return clean(app if dash else title, MAX_NAME)


def program_name(window: Window) -> str:
    """Return how the user calls the program of ``window``: the end of its title, or its file name."""
    if known := _KNOWN_NAMES.get(window.exe.casefold()):
        return known
    part = _app_part(window.title)
    # Characters that are not letters (such as the zero-width space in Edge's title) make two words one.
    part = " ".join(re.findall(r"\w+", part))
    return part or window.exe.removesuffix(".exe").removesuffix(".EXE").title()


_program_name = program_name


def for_program(
    wanted: str, listed: Sequence[Window], installed: Sequence[App], front: Window | None = None
) -> Scope | None:
    """Make the scope of the program the user named, from the open windows first, then from the installed apps.

    Args:
        wanted: The user's words for it, such as "excel" or "the calculator"; "this" means the program in front.
        listed: The open windows.
        installed: The app list, for a program that has no window yet.
        front: The window in front, for "this".

    Returns:
        The scope, or ``None`` when no open window and no installed program with a known file fits.
    """
    said = words(wanted) - _ARTICLES
    if not said:
        return None
    stripped = " ".join(w for w in re.findall(r"\w+", wanted.casefold()) if w not in _ARTICLES)
    if said <= _HERE or stripped in _HERE_PHRASES:
        return Scope("program", front.exe.casefold(), _program_name(front)) if front and front.exe else None
    aliases = words(canonical(stripped))
    for window in listed:
        program = window.exe.casefold()
        if not program:
            continue
        window_words = words(_program_name(window))
        if said <= window_words or aliases <= window_words or " ".join(sorted(said)) == program.removesuffix(".exe"):
            return Scope("program", program, _program_name(window))
    app = match(stripped, list(installed))
    if app is None or not app.target.casefold().endswith(".exe"):
        return None
    return Scope("program", PureWindowsPath(app.target).name.casefold(), clean(app.name, MAX_NAME))


def for_screen(which: str, layout: Layout, front: Rect | None) -> Scope | None:
    """Make the scope of the screen the user named; "this" is the screen of the window in front, else the main one."""
    monitor: Monitor | None
    if words(which) <= _HERE:
        monitor = (layout.monitor_of(front) if front is not None else None) or layout.main
    else:
        monitor = layout.find(which)
    if monitor is None:
        return None
    return Scope("screen", monitor.device, f"the {layout.name_of(monitor)} screen")


def for_region(rect: Rect, layout: Layout) -> Scope | None:
    """Make the scope of a rectangle the user drew, clipped to the screens; ``None`` when it is too small (R14)."""
    clipped = Rect(rect.left, rect.top, rect.right, rect.bottom)
    screens_union: Rect | None = None
    for monitor in layout.monitors:
        area = monitor.rect
        if screens_union is None:
            screens_union = area
        else:
            screens_union = Rect(
                min(screens_union.left, area.left),
                min(screens_union.top, area.top),
                max(screens_union.right, area.right),
                max(screens_union.bottom, area.bottom),
            )
    if screens_union is not None:
        clipped = clipped.intersect(screens_union)
    if clipped.width < MIN_REGION_PX or clipped.height < MIN_REGION_PX:
        return None
    return Scope("region", "region", "the chosen area", clipped)


def choices(listed: Sequence[Window], layout: Layout) -> list[Scope]:
    """Return what the menu offers: every program with an open window, then every screen, each once."""
    found: dict[str, Scope] = {}
    for window in listed:
        program = window.exe.casefold()
        if program and program not in found:
            found[program] = Scope("program", program, _program_name(window))
    screens = [Scope("screen", m.device, f"the {layout.name_of(m)} screen") for m in layout.monitors]
    return [*sorted(found.values(), key=lambda s: s.name.casefold()), *screens]
