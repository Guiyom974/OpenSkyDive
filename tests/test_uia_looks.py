"""R07: a control resolves to the one it was read as, or fails; it never becomes the same number of a newer look.

UI Automation itself is replaced by stand-ins: no COM object, window or screen is touched.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from conftest import element
from openskydive import uia as uia_module
from openskydive.geometry import Point, Rect
from openskydive.uia import KEPT_LOOKS, UIA, Uia, UiaError, UiaTimeout, _References, _Worker


class Control:
    """One control of an app: what UI Automation's cache says about it, and what was done to it."""

    def __init__(self, name: str, runtime_id: tuple[int, ...], *, password: bool = False, top: int = 100) -> None:
        self.name, self.runtime_id, self.password, self.top = name, runtime_id, password, top
        self.done: list[str] = []

    def GetCachedPropertyValue(self, prop: int) -> Any:
        """Answer like a cached element."""
        return {
            UIA.UIA_ControlTypePropertyId: UIA.UIA_EditControlTypeId,
            UIA.UIA_NamePropertyId: self.name,
            UIA.UIA_BoundingRectanglePropertyId: (100, self.top, 200, 30),
            UIA.UIA_RuntimeIdPropertyId: self.runtime_id,
            UIA.UIA_IsEnabledPropertyId: True,
            UIA.UIA_IsPasswordPropertyId: self.password,
            UIA.UIA_IsValuePatternAvailablePropertyId: True,
            UIA.UIA_IsRangeValuePatternAvailablePropertyId: True,
            UIA.UIA_IsScrollItemPatternAvailablePropertyId: True,
        }.get(prop)

    def GetCachedPropertyValueEx(self, prop: int, _ignore_default: bool) -> Any:
        """Answer like a cached element; the values here are whole, as a provider returns them (round 3, R09)."""
        return self.GetCachedPropertyValue(prop)

    def BuildUpdatedCache(self, _request: object) -> Control:
        """Read again."""
        return self

    def SetFocus(self) -> None:
        """Take the keyboard."""
        self.done.append("focus")

    def GetCurrentPattern(self, _pattern: int) -> Any:
        """Return a pattern that notes what is done with it."""
        pattern = SimpleNamespace(
            SetValue=lambda value: self.done.append(f"value {value}"),
            ScrollIntoView=lambda: self.done.append("scroll"),
            Toggle=lambda: self.done.append("toggle"),
            CurrentMinimum=0,
            CurrentMaximum=10,
        )
        return SimpleNamespace(QueryInterface=lambda _interface: pattern)


@pytest.fixture
def reader(monkeypatch: pytest.MonkeyPatch) -> Iterator[Uia]:
    """The real :class:`Uia` with its real worker, over stand-in controls in ``shown``."""
    made = Uia.__new__(Uia)
    made._worker, made._worker_lock, made._closed = _Worker(), threading.Lock(), False
    made._references, made._mine, made.check = _References(), threading.local(), None
    made._request = None
    made._automation = SimpleNamespace(CompareElements=lambda a, b: a is b)
    monkeypatch.setattr(uia_module, "_frame_of", lambda _hwnd: Rect(0, 0, 800, 600))
    yield made
    made.close()


def show(reader: Uia, *controls: Control) -> None:
    """Let the next looks see ``controls``."""
    reader._descendants = lambda _hwnd: list(controls)  # type: ignore[method-assign] - stand-in for the tree


def test_a_number_of_an_older_look_stays_its_own_control(reader: Uia) -> None:
    send, delete = Control("Name", (1,)), Control("Delete", (2,))
    show(reader, send)
    first = reader.snapshot(1, [], "")[0][0]
    show(reader, delete)
    second = reader.snapshot(1, [], "")[0][0]
    assert first.id == second.id == 1 and first.observation_id != second.observation_id

    assert reader.live(first).name == "Name"
    assert reader.set_value(first, "Ann")
    assert send.done == ["value Ann"] and delete.done == []


@pytest.mark.parametrize(
    "act",
    [
        lambda r, e: r.live(e),
        lambda r, e: r.hits(e, Point(1, 1)),
        lambda r, e: r.has_focus(e),
        lambda r, e: r.activate(replace(e, type="CheckBox", patterns=frozenset({"Toggle"}))),
        lambda r, e: r.set_value(e, "x"),
        lambda r, e: r.set_range_value(e, 1.0),
        lambda r, e: r.scroll_into_view(e),
        lambda r, e: r.focus(e),
    ],
    ids=["live", "hits", "has_focus", "activate", "set_value", "set_range_value", "scroll_into_view", "focus"],
)
def test_every_use_of_a_forgotten_control_fails_and_touches_nothing(
    reader: Uia, act: Callable[[Uia, Any], Any]
) -> None:
    old, new = Control("Old", (1,)), Control("New", (2,))
    show(reader, old)
    chosen = reader.snapshot(1, [], "")[0][0]
    show(reader, new)
    for _ in range(KEPT_LOOKS):
        reader.snapshot(1, [], "")
    with pytest.raises(UiaError, match="earlier look"):
        act(reader, chosen)
    assert old.done == [] and new.done == []


def test_an_element_that_no_look_made_cannot_be_used(reader: Uia) -> None:
    show(reader, Control("Name", (1,)))
    reader.snapshot(1, [], "")
    with pytest.raises(UiaError, match="earlier look"):
        reader.focus(element("Edit", "Name"))


def test_asking_for_the_keyboard_neither_replaces_nor_forgets_a_look(reader: Uia) -> None:
    listed, field = Control("Listed", (1,)), Control("Field", (2,))
    show(reader, listed)
    chosen = reader.snapshot(1, [], "")[0][0]
    reader._automation.GetFocusedElementBuildCache = lambda _request: field
    focused = [reader.focused() for _ in range(KEPT_LOOKS + 3)]

    assert reader.live(chosen).name == "Listed"
    newest = focused[-1]
    assert newest is not None and reader.set_value(newest, "hello")
    assert field.done == ["value hello"] and listed.done == []
    reader._automation.GetFocusedElementBuildCache = lambda _request: None
    assert reader.focused() is None


def test_a_control_whose_identity_changed_is_refused(reader: Uia) -> None:
    row = Control("Row", (1,))
    show(reader, row)
    chosen = reader.snapshot(1, [], "")[0][0]
    assert reader.live(chosen).observation_id == chosen.observation_id
    row.runtime_id = (9,)  # a list that reuses its rows
    with pytest.raises(UiaError, match="took its place"):
        reader.live(chosen)


def test_links_belong_to_their_own_look(reader: Uia) -> None:
    class Link(Control):
        CachedControlType = UIA.UIA_HyperlinkControlTypeId

    link, field = Link("Result", (1,)), Control("Field", (2,))
    found = SimpleNamespace(Length=1, GetElement=lambda _i: link)
    reader._front_page = lambda _hwnd: SimpleNamespace(FindAllBuildCache=lambda *_a: found)  # type: ignore[method-assign]
    reader._automation.CreateCacheRequest = lambda: SimpleNamespace(AddProperty=lambda _p: None)
    reader._automation.CreateTrueCondition = lambda: None
    links, _areas = reader.links(1)
    show(reader, field)
    reader.snapshot(1, [], "")
    reader.focus(links[0])
    assert link.done == ["focus"] and field.done == []


def test_a_read_that_finishes_after_its_deadline_changes_no_control(
    reader: Uia, monkeypatch: pytest.MonkeyPatch
) -> None:
    old, late = Control("Old", (1,)), Control("Late", (2,))
    show(reader, old)
    chosen = reader.snapshot(1, [], "")[0][0]
    release, hung = threading.Event(), reader._worker

    def slow(_hwnd: int) -> list[Any]:
        release.wait(5)
        return [late]

    reader._descendants = slow  # type: ignore[method-assign] - an app that hangs
    monkeypatch.setattr(uia_module, "SNAPSHOT_TIMEOUT_S", 0.05)
    with pytest.raises(UiaTimeout):
        reader.snapshot(1, [], "")
    release.set()
    hung.join(5)
    assert not hung.is_alive()
    reader.focus(chosen)
    assert old.done == ["focus"] and late.done == []


def test_password_fields_come_from_the_look_of_the_same_thread(reader: Uia) -> None:
    show(reader, Control("PIN", (1,), password=True, top=300))
    reader.snapshot(1, [], "")
    mine = reader.last_password_rects
    assert mine == (Rect(100, 300, 300, 330),)

    def another_reader() -> None:
        show(reader, Control("Name", (2,)))
        reader.snapshot(1, [], "")
        others.append(reader.last_password_rects)

    others: list[tuple[Rect, ...]] = []
    thread = threading.Thread(target=another_reader)
    thread.start()
    thread.join(5)
    assert others == [()] and reader.last_password_rects == mine

    def gone(_hwnd: int) -> list[Any]:
        raise ValueError("the window closed")

    reader._descendants = gone  # type: ignore[method-assign] - a window that closed
    with pytest.raises(UiaError):
        reader.snapshot(1, [], "")
    assert reader.last_password_rects == ()


def test_callers_that_wait_for_one_hung_worker_replace_it_once(reader: Uia) -> None:
    release, hung = threading.Event(), reader._worker
    ended: list[type[Exception]] = []

    def call(timeout: float) -> None:
        try:
            reader._call(lambda: release.wait(5), timeout)
        except UiaError as exc:
            ended.append(type(exc))

    callers = [threading.Thread(target=call, args=(0.05 + i * 0.1,)) for i in range(2)]
    for caller in callers:
        caller.start()
        time.sleep(0.01)
    callers[0].join(5)
    successor = reader._worker
    assert successor is not hung
    callers[1].join(5)
    release.set()
    assert ended == [UiaTimeout, UiaTimeout]
    assert reader._worker is successor and not successor.abandoned
    assert reader._call(lambda: "alive") == "alive"


def test_after_closing_every_call_fails_at_once_and_closing_again_is_harmless(reader: Uia) -> None:
    worker = reader._worker
    reader.close()
    reader.close()
    worker.join(5)
    assert not worker.is_alive()
    started = time.perf_counter()
    with pytest.raises(UiaError, match="closed"):
        reader.focused()
    assert time.perf_counter() - started < 1


def test_two_looks_at_an_unchanged_control_compare_equal() -> None:
    assert replace(element("Button", "Save"), observation_id=3) == replace(element("Button", "Save"), observation_id=4)
