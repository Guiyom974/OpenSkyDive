"""Shared builders for windows, elements and snapshots, and the offscreen screen for every test that is not live."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from openskydive.geometry import Layout, Monitor, Rect
from openskydive.state import Element, Snapshot, Window

FONTS = Path("C:/Windows/Fonts")


def pytest_configure(config: pytest.Config) -> None:
    """Draw every window offscreen unless live tests were chosen.

    Qt keeps the platform of the first application made in the run. Without this, whichever test came first decided
    whether the bar, the overlays and the pointer ring of all later tests appeared on the real desktop, at the real
    screen's scale; a test of the bar's geometry then failed on a 150% screen (CR12).
    """
    chosen = str(config.option.markexpr or "")
    if "live" not in chosen.replace("not live", ""):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        if FONTS.is_dir():
            os.environ.setdefault("QT_QPA_FONTDIR", str(FONTS))


# The development laptop: an external screen on the left, the panel (primary) on the right, different scaling.
LEFT = Monitor("DISPLAY5", Rect(-1920, 0, 0, 1080), Rect(-1920, 0, 0, 1032), 1.0, False)
MAIN = Monitor("DISPLAY1", Rect(0, 0, 2560, 1600), Rect(0, 0, 2560, 1528), 1.5, True)
TWO_SCREENS = Layout((LEFT, MAIN))


def window(title: str = "Untitled - Notepad", exe: str = "notepad.exe", **kwargs) -> Window:
    """Build a window with sensible defaults."""
    defaults = {"hwnd": 100, "pid": 1, "rect": Rect(100, 100, 900, 700)}
    return Window(title=title, exe=exe, **{**defaults, **kwargs})


def element(type: str = "Button", name: str = "Save", **kwargs) -> Element:
    """Build an element with sensible defaults.

    The fakes stand for providers that hand out whole values, so ``value_complete`` starts true; a test of a cut or
    otherwise incomplete read passes ``value_complete=False`` itself (round 3, R09).
    """
    defaults = {"id": 1, "rect": Rect(120, 120, 220, 150), "hwnd": 100, "value_complete": True}
    return Element(type=type, name=name, **{**defaults, **kwargs})


def snapshot(*elements: Element, active: Window | None = None, others: tuple[Window, ...] = ()) -> Snapshot:
    """Build a snapshot with one active window."""
    active = active or window()
    return Snapshot(TWO_SCREENS, (active, *others), active, elements, len(elements))


@pytest.fixture
def two_screens() -> Layout:
    """The layout of the development laptop."""
    return TWO_SCREENS


def work_request(goal: str, said: str | None = None, *, origin: str = "", stops_before: int = 0):
    """Build the envelope that the app gives to its task worker."""
    from openskydive.app import WorkRequest
    from openskydive.inbox import TaskControl
    from openskydive.limits import Constraints

    words = goal if said is None else said
    return WorkRequest(goal, words, goal, "", origin, 0.0, stops_before, TaskControl(), Constraints().update(words))
