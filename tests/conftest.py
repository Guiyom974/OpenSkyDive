"""Shared builders for windows, elements and snapshots."""

from __future__ import annotations

import pytest

from openskydive.geometry import Layout, Monitor, Rect
from openskydive.state import Element, Snapshot, Window

# The development laptop: an external screen on the left, the panel (primary) on the right, different scaling.
LEFT = Monitor("DISPLAY5", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1032), 1.0, False)
MAIN = Monitor("DISPLAY1", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True)
TWO_SCREENS = Layout((LEFT, MAIN))


def window(title: str = "Untitled - Notepad", exe: str = "notepad.exe", **kwargs) -> Window:
    """Build a window with sensible defaults."""
    defaults = {"hwnd": 100, "pid": 1, "rect": Rect(100, 100, 900, 700)}
    return Window(title=title, exe=exe, **{**defaults, **kwargs})


def element(type: str = "Button", name: str = "Save", **kwargs) -> Element:
    """Build an element with sensible defaults."""
    defaults = {"id": 1, "rect": Rect(120, 120, 220, 150), "hwnd": 100}
    return Element(type=type, name=name, **{**defaults, **kwargs})


def snapshot(*elements: Element, active: Window | None = None, others: tuple[Window, ...] = ()) -> Snapshot:
    """Build a snapshot with one active window."""
    active = active or window()
    return Snapshot(TWO_SCREENS, (active, *others), active, elements, len(elements))


@pytest.fixture
def two_screens() -> Layout:
    """The layout of the development laptop."""
    return TWO_SCREENS
