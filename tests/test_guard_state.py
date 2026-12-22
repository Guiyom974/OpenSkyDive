"""R08: what the guard saw is read as one moment, and what is held down stays on record until Windows took its release.

No hook is installed and nothing is injected: ``SendInput`` is replaced, and the shared memory is an ordinary structure.
"""

from __future__ import annotations

import ctypes
import queue
import time
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from openskydive import guard as guard_mod
from openskydive import inputs as inputs_mod
from openskydive import win32
from openskydive.approval import RealClick
from openskydive.geometry import Layout, Monitor, Point, Rect
from openskydive.guard import MAX_HELD_KEYS, RELEASE_TRIES, VK_LBUTTON, Guard, GuardDead, Interrupted
from openskydive.inputs import InputError, Inputs
from openskydive.keys import parse_hold

CTRL, SHIFT, W = 0x11, 0x10, 0x57
KEY_UP, LEFT_DOWN, LEFT_UP = win32.KEYEVENTF_KEYUP, 0x2, 0x4
SCREEN = Layout((Monitor("DISPLAY1", Rect(0, 0, 1920, 1080), Rect(0, 0, 1920, 1080), 1.0, True),))


@pytest.fixture(autouse=True)
def quick(monkeypatch: pytest.MonkeyPatch) -> None:
    """Do not really wait between two tries of a release."""
    monkeypatch.setattr(guard_mod, "RELEASE_PAUSE_S", 0.0)
    monkeypatch.setattr(inputs_mod, "RELEASE_PAUSE_S", 0.0)


def app_side(shared: Any) -> Guard:
    """The app's half of the guard over ``shared``, without its process."""
    made = object.__new__(Guard)
    made._shared = shared
    made._process = SimpleNamespace(is_alive=lambda: False)  # type: ignore[assignment] - no real process
    made._hotkey_thread_id = 0
    return made


def hook(shared: Any) -> guard_mod._Watcher:
    """The hook's half over ``shared``."""
    events: Any = queue.Queue()
    return guard_mod._Watcher(shared, events, 0xA5, 0)


def button(watcher: guard_mod._Watcher, message: int, where: tuple[int, int]) -> None:
    """Pass one real mouse button event through the hook."""
    event = win32.MSLLHOOKSTRUCT()
    event.pt.x, event.pt.y = where
    watcher.mouse(0, message, ctypes.addressof(event))


class Between:
    """Shared memory in which something happens right after one field was read for the first time."""

    def __init__(self, shared: Any, field: str, happens: Callable[[], None]) -> None:
        self._shared, self._field, self._happens = shared, field, happens
        self._left = 1

    def __getattr__(self, name: str) -> Any:
        value = getattr(self._shared, name)
        if name == self._field and self._left:
            self._left = 0
            self._happens()
        return value


# --- what the user did -----------------------------------------------------------------------------------------------


def test_the_time_of_one_click_is_never_combined_with_the_place_of_another() -> None:
    shared = guard_mod._Shared()
    watcher = hook(shared)
    button(watcher, win32.WM_LBUTTONDOWN, (10, 10))
    button(watcher, win32.WM_LBUTTONUP, (10, 10))
    first = float(shared.last_press)

    def next_click() -> None:
        button(watcher, win32.WM_LBUTTONDOWN, (900, 900))
        button(watcher, win32.WM_LBUTTONUP, (900, 900))

    click = app_side(Between(shared, "last_press", next_click)).last_real_click
    assert click.pressed == shared.last_press >= first and click.down_at == Point(900, 900)
    assert click.released == shared.last_release and click.up_at == Point(900, 900)


def test_where_a_button_was_used_belongs_to_when_it_was_used() -> None:
    shared = guard_mod._Shared()
    watcher = hook(shared)
    button(watcher, win32.WM_LBUTTONDOWN, (10, 10))
    torn = Between(shared, "last_button", lambda: button(watcher, win32.WM_RBUTTONDOWN, (700, 20)))
    _key, when, where = app_side(torn).last_input_times()
    assert (when, where) == (shared.last_button, Point(700, 20))


def test_a_guard_that_died_while_writing_approves_nothing_and_ends_a_task() -> None:
    shared = guard_mod._Shared()
    button(hook(shared), win32.WM_LBUTTONDOWN, (10, 10))
    shared.turn += 1  # it never finished
    app = app_side(shared)
    started = time.perf_counter()
    assert app.last_real_click == RealClick()
    with pytest.raises(GuardDead):
        app.last_input_times()
    assert time.perf_counter() - started < 1


def test_an_error_in_the_hook_does_not_leave_the_counter_odd(monkeypatch: pytest.MonkeyPatch) -> None:
    shared = guard_mod._Shared()
    watcher = hook(shared)

    def fails(*_args: object) -> None:
        raise OSError("unexpected")

    monkeypatch.setattr(watcher, "_note_button", fails)
    with pytest.raises(OSError, match="unexpected"):
        button(watcher, win32.WM_LBUTTONDOWN, (10, 10))
    assert shared.turn % 2 == 0


# --- what is held down -----------------------------------------------------------------------------------------------


def test_an_app_that_dies_while_recording_leaves_the_complete_record_before() -> None:
    shared = guard_mod._Shared()
    guard_mod.set_shared_held_keys(shared, (CTRL, W))

    class Dies:
        """The app ends right before the last store."""

        def __getattr__(self, name: str) -> Any:
            return getattr(shared, name)

        def __setattr__(self, name: str, value: object) -> None:
            raise SystemExit

    with pytest.raises(SystemExit):
        guard_mod.set_shared_held_keys(Dies(), (SHIFT,))
    assert guard_mod.get_shared_held_keys(shared) == (CTRL, W)


def test_a_record_that_changes_while_it_is_read_is_read_again() -> None:
    shared = guard_mod._Shared()
    guard_mod.set_shared_held_keys(shared, (CTRL,))

    def two_more() -> None:
        guard_mod.set_shared_held_keys(shared, (SHIFT,))
        guard_mod.set_shared_held_keys(shared, (W, SHIFT))

    assert guard_mod.get_shared_held_keys(Between(shared, "held_counts", two_more)) == (W, SHIFT)


@pytest.mark.parametrize(
    "codes", [tuple(range(1, MAX_HELD_KEYS + 2)), (CTRL, CTRL), (0,), (-1,), (0x1_0000,)],
    ids=["too many", "twice the same", "zero", "negative", "too large"],
)  # fmt: skip
def test_keys_that_cannot_be_recorded_are_refused_not_dropped(codes: tuple[int, ...]) -> None:
    shared = guard_mod._Shared()
    guard_mod.set_shared_held_keys(shared, (W,))
    with pytest.raises(ValueError, match="held down"):
        guard_mod.set_shared_held_keys(shared, codes)
    assert guard_mod.get_shared_held_keys(shared) == (W,)


@pytest.mark.parametrize("taken", [0, 1], ids=["none", "half of them"])
def test_a_release_that_windows_refused_stays_on_record(taken: int) -> None:
    shared = guard_mod._Shared()
    guard_mod.set_shared_held_keys(shared, (CTRL, W))
    assert guard_mod.release_held_keys(shared, send=lambda _events: taken) == ()
    assert guard_mod.get_shared_held_keys(shared) == (CTRL, W)
    assert guard_mod.release_held_keys(shared, send=len) == (W, CTRL)
    assert guard_mod.get_shared_held_keys(shared) == ()


def test_an_old_release_does_not_clear_a_newer_record() -> None:
    shared = guard_mod._Shared()
    guard_mod.set_shared_held_keys(shared, (CTRL,))

    def send(events: list[win32.INPUT]) -> int:
        guard_mod.set_shared_held_keys(shared, (W,))
        return len(events)

    assert guard_mod.release_held_keys(shared, send=send) == (CTRL,)
    assert guard_mod.get_shared_held_keys(shared) == (W,)


def test_a_dead_app_lets_go_of_the_mouse_button_of_a_drag() -> None:
    shared = guard_mod._Shared()
    guard_mod.set_shared_held_keys(shared, (VK_LBUTTON,))
    sent: list[tuple[int, int, int]] = []

    def send(events: list[win32.INPUT]) -> int:
        sent.extend((e.type, e.mi.dwFlags, e.mi.dwExtraInfo) for e in events)
        return len(events)

    assert guard_mod._release_if_parent_dead(SimpleNamespace(is_alive=lambda: False), shared, send=send)
    assert sent == [(win32.INPUT_MOUSE, LEFT_UP, win32.OWN_TAG)]


class Windows:
    """Stands in for ``SendInput``: takes what ``accepts`` allows and keeps what was sent."""

    def __init__(self, accepts: Callable[[int, int], int] = lambda _call, count: count) -> None:
        self.calls = 0
        self.sent: list[tuple[int, int]] = []
        self._accepts = accepts

    def send(self, count: int, array: Any, _size: int) -> int:
        """Keep ``(key, flags)`` of every event that is taken; the key of a mouse event is 0."""
        self.calls += 1
        taken = self._accepts(self.calls, count)
        for event in list(array)[:taken]:
            mouse = event.type == win32.INPUT_MOUSE
            self.sent.append((0, event.mi.dwFlags) if mouse else (event.ki.wVk, event.ki.dwFlags))
        return taken


def install(monkeypatch: pytest.MonkeyPatch, windows: Windows) -> Windows:
    """Let the app inject into ``windows`` instead of the desktop."""
    monkeypatch.setattr(inputs_mod.user32, "SendInput", windows.send)
    monkeypatch.setattr(inputs_mod.user32, "GetForegroundWindow", lambda: 42)
    monkeypatch.setattr(inputs_mod, "cursor", lambda: Point(10, 10))
    return windows


def test_closing_tries_again_and_says_so_when_a_key_stays_down(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    windows = install(monkeypatch, Windows(lambda call, count: count if call == 3 else 0))
    shared = guard_mod._Shared()
    guard_mod.set_shared_held_keys(shared, (W,))
    app_side(shared).close()
    assert windows.sent == [(W, KEY_UP)] and windows.calls == 3 and not caplog.records

    windows = install(monkeypatch, Windows(lambda _call, _count: 0))
    guard_mod.set_shared_held_keys(shared, (W,))
    app_side(shared).close()
    assert windows.calls == RELEASE_TRIES and guard_mod.get_shared_held_keys(shared) == (W,)
    assert "did not take the release" in caplog.text


def test_no_other_key_goes_down_while_one_could_not_be_released(monkeypatch: pytest.MonkeyPatch) -> None:
    refusing = install(monkeypatch, Windows(lambda _call, _count: 0))
    shared = guard_mod._Shared()
    app = app_side(shared)
    app.set_held_keys((W,))
    with pytest.raises(GuardDead, match="release"):
        app.set_held_keys((CTRL,))
    assert app.held_keys() == (W,) and refusing.sent == []
    install(monkeypatch, Windows())
    app.set_held_keys((CTRL,))
    assert app.held_keys() == (CTRL,)


class Permits:
    """A guard that permits input until ``stops_at``, and goes blind at ``blind_at``; keeps every record."""

    def __init__(self, *, stops_at: int = 0, blind_at: int = 0) -> None:
        self.checks = self.confirmed = 0
        self._stops_at, self._blind_at = stops_at, blind_at
        self.records: list[tuple[int, ...]] = []

    def check(self, _since: float) -> None:
        """Permit one event or raise."""
        self.checks += 1
        if self.checks == self._stops_at:
            raise Interrupted("the user took over")

    def seen(self) -> int:
        """Return how many events were seen."""
        return 0

    def confirm_seen(self, _before: int, _events: int) -> None:
        """Confirm, or fail as a guard whose hooks Windows removed."""
        self.confirmed += 1
        if self.confirmed == self._blind_at:
            raise GuardDead("blind")

    def set_held_keys(self, codes: tuple[int, ...]) -> None:
        """Keep the record."""
        self.records.append(tuple(codes))


def draw(guard: Permits) -> None:
    """Drag from one corner to the other."""
    hands = Inputs(guard)  # type: ignore[arg-type] - stand-in with the methods that Inputs uses
    hands.draw_path([Point(10, 10), Point(400, 400)], SCREEN, 0.0)


def test_a_drag_is_on_record_from_before_the_button_goes_down(monkeypatch: pytest.MonkeyPatch) -> None:
    guard = Permits()
    recorded_at_down: list[list[tuple[int, ...]]] = []

    class Watches(Windows):
        def send(self, count: int, array: Any, size: int) -> int:
            if array[0].mi.dwFlags == LEFT_DOWN:
                recorded_at_down.append(list(guard.records))
            return super().send(count, array, size)

    windows = install(monkeypatch, Watches())
    draw(guard)
    assert recorded_at_down == [[(VK_LBUTTON,)]] and guard.records == [(VK_LBUTTON,), ()]
    assert windows.sent[-1] == (0, LEFT_UP)


def test_a_guard_that_goes_blind_right_after_the_button_went_down_releases_it(monkeypatch: pytest.MonkeyPatch) -> None:
    windows = install(monkeypatch, Windows())
    guard = Permits(blind_at=2)  # the move is seen, the press is not
    with pytest.raises(GuardDead):
        draw(guard)
    assert windows.sent[-2:] == [(0, LEFT_DOWN), (0, LEFT_UP)] and guard.records[-1] == ()


def test_a_drag_that_never_pressed_leaves_the_users_own_button_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    windows = install(monkeypatch, Windows())
    guard = Permits(stops_at=2)  # the user takes over before the press
    with pytest.raises(Interrupted):
        draw(guard)
    assert not {LEFT_DOWN, LEFT_UP} & {flags for _key, flags in windows.sent}
    assert guard.records[-1] == ()


def test_a_held_key_that_windows_does_not_release_is_reported_and_stays_on_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    windows = install(monkeypatch, Windows(lambda call, count: count if call == 1 else 0))
    guard, now = Permits(), iter(range(100))
    hands = Inputs(guard)  # type: ignore[arg-type] - stand-in with the methods that Inputs uses
    with pytest.raises(InputError, match="did not let me release"):
        hands.hold(parse_hold("w"), 1.0, 42, 0.0, clock=lambda: float(next(now)), sleep=lambda _s: None)
    assert windows.sent == [(W, 0)] and windows.calls == 1 + RELEASE_TRIES
    assert guard.records == [(W,)]
