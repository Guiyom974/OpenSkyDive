"""Injects mouse and keyboard events. The only module that calls ``SendInput``.

Every event first passes :meth:`openskydive.guard.Guard.check`. Keys go only to the window they were meant for: the
foreground window is compared before each small batch, because another program may take the focus at any time.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import time
from collections.abc import Callable, Sequence

from openskydive.config import SPEED_PROFILES, SpeedProfile
from openskydive.geometry import Layout, Point
from openskydive.guard import Guard
from openskydive.keys import EXTENDED, KEYS, Chord
from openskydive.win32 import INPUT, OWN_TAG, user32

# Measured in Windows 11 Notepad: it looks typed characters and the Shift key up late, so anything faster garbles text
# whenever the app is busy for a moment ("from" became "mmmm", "#1" became "31"). 15 ms was right 4 times out of 4.
CHARACTER_PAUSE_S = 0.016
# Emoji overtake characters an app has not finished drawing, so they wait longer.
EMOJI_PAUSE_S = 0.25
# Bounds and guard-check interval for held keys (CR23).
MIN_HOLD_S = 0.1
MAX_HOLD_S = 10.0
HOLD_SLICE_S = 0.05
_MOUSE, _KEYBOARD = 0, 1
_MOVE, _ABSOLUTE, _VIRTUALDESK, _WHEEL = 0x1, 0x8000, 0x4000, 0x800
_BUTTONS = {"left": (0x2, 0x4), "right": (0x8, 0x10)}
_KEY_EXTENDED, _KEY_UP, _KEY_UNICODE = 0x1, 0x2, 0x4
_WHEEL_STEP = 120


class InputError(RuntimeError):
    """The events could not be delivered to the intended target."""


def _mouse(flags: int, x: int = 0, y: int = 0, data: int = 0) -> INPUT:
    event = INPUT(type=_MOUSE)
    event.mi.dx, event.mi.dy, event.mi.mouseData = x, y, data & 0xFFFFFFFF
    event.mi.dwFlags, event.mi.dwExtraInfo = flags, OWN_TAG
    return event


def _key(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    event = INPUT(type=_KEYBOARD)
    event.ki.wVk, event.ki.wScan, event.ki.dwExtraInfo = vk, scan, OWN_TAG
    event.ki.dwFlags = flags | (_KEY_EXTENDED if vk in EXTENDED else 0)
    return event


def _press_and_release(vk: int = 0, scan: int = 0, flags: int = 0) -> list[INPUT]:
    return [_key(vk, scan, flags), _key(vk, scan, flags | _KEY_UP)]


def _character(char: str) -> list[INPUT]:
    """Return events that write ``char`` on any keyboard layout, without touching Shift or other modifiers."""
    if char == "\n":
        return _press_and_release(KEYS["enter"])
    # Emoji are two UTF-16 units, each pressed and released in turn.
    units = char.encode("utf-16-le")
    codes = [int.from_bytes(units[i : i + 2], "little") for i in range(0, len(units), 2)]
    return [event for code in codes for event in _press_and_release(scan=code, flags=_KEY_UNICODE)]


def cursor() -> Point:
    """Return where the mouse pointer is."""
    point = wt.POINT()
    user32.GetCursorPos(ctypes.byref(point))
    return Point(point.x, point.y)


class Inputs:
    """Mouse and keyboard, under the guard's control."""

    def __init__(self, guard: Guard, speed: SpeedProfile | None = None) -> None:
        """Use ``guard`` to approve every event."""
        profile = speed or SPEED_PROFILES["balanced"]
        self._guard = guard
        self._char_pause = profile.char_pause
        self._drag_pause = profile.drag_pause
        self._drag_step_px = profile.drag_step_px

    def _send(self, events: list[INPUT], since: float) -> None:
        self._guard.check(since)
        before = self._guard.seen()
        array = (INPUT * len(events))(*events)
        if user32.SendInput(len(events), array, ctypes.sizeof(INPUT)) != len(events):
            raise InputError("Windows refused the input; the window may run as administrator")
        self._guard.confirm_seen(before, len(events))

    @staticmethod
    def _release_left_emergency() -> None:
        """Release the left mouse button without consulting the guard so an abort never leaves it stuck."""
        event = _mouse(_BUTTONS["left"][1])
        array = (INPUT * 1)(event)
        user32.SendInput(1, array, ctypes.sizeof(INPUT))

    @staticmethod
    def _release_keys_emergency(codes: Sequence[int]) -> None:
        """Release held keys in reverse order without consulting the guard so an abort never leaves them stuck."""
        if not codes:
            return
        events = [_key(vk, flags=_KEY_UP) for vk in reversed(codes)]
        array = (INPUT * len(events))(*events)
        user32.SendInput(len(events), array, ctypes.sizeof(INPUT))

    def move(self, point: Point, layout: Layout, since: float) -> None:
        """Move the pointer to an exact pixel on any monitor.

        Raises:
            InputError: if the pointer does not arrive.
        """
        x, y = layout.to_absolute(point)
        self._send([_mouse(_MOVE | _ABSOLUTE | _VIRTUALDESK, x, y)], since)
        for _ in range(20):
            if cursor() == point:
                return
            time.sleep(0.005)
        raise InputError(f"the pointer stopped at {tuple(cursor())} instead of {tuple(point)}")

    def click(self, point: Point, kind: str, layout: Layout, since: float) -> None:
        """Click ``point``; ``kind`` is ``left``, ``double`` or ``right``."""
        self.move(point, layout, since)
        down, up = _BUTTONS["right" if kind == "right" else "left"]
        # Press and release go in one call, so an abort cannot leave a button held.
        self._send([_mouse(down), _mouse(up)], since)
        if kind == "double":
            # Some apps ignore a second click that carries the same time stamp as the first.
            time.sleep(0.04)
            self._send([_mouse(down), _mouse(up)], since)

    def draw_path(self, points: Sequence[Point], layout: Layout, since: float) -> None:
        """Press left button at ``points[0]``, interpolate smoothly through all points, then release.

        Checks the guard before every step and always emits left mouse-up on abort so the button cannot stay stuck.
        """
        if len(points) < 2:
            raise InputError("a drag or stroke needs at least two points")
        down, up = _BUTTONS["left"]
        self.move(points[0], layout, since)
        self._send([_mouse(down)], since)
        pressed = True
        try:
            for start, end in zip(points, points[1:], strict=False):
                dist = math.hypot(end.x - start.x, end.y - start.y)
                # A lone drag needs a few moves to be recognised as one; a curve already consists of many short pieces.
                steps = max(4 if len(points) <= 5 else 1, min(80, math.ceil(dist / self._drag_step_px)))
                for index in range(1, steps + 1):
                    px = round(start.x + (end.x - start.x) * (index / steps))
                    py = round(start.y + (end.y - start.y) * (index / steps))
                    ax, ay = layout.to_absolute(Point(px, py))
                    self._send([_mouse(_MOVE | _ABSOLUTE | _VIRTUALDESK, ax, ay)], since)
                    time.sleep(self._drag_pause)
            self._send([_mouse(up)], since)
            pressed = False
        finally:
            if pressed:
                self._release_left_emergency()

    def drag(self, start: Point, end: Point, layout: Layout, since: float) -> None:
        """Drag smoothly with the left mouse button held from ``start`` to ``end``."""
        self.draw_path((start, end), layout, since)

    def wheel(self, point: Point, notches: int, layout: Layout, since: float) -> None:
        """Scroll at ``point``; positive ``notches`` scroll up."""
        self.move(point, layout, since)
        step = _WHEEL_STEP if notches > 0 else -_WHEEL_STEP
        for _ in range(abs(notches)):
            self._send([_mouse(_WHEEL, data=step)], since)
            time.sleep(0.01)

    def _require_foreground(self, hwnd: int) -> None:
        if user32.GetForegroundWindow() != hwnd:
            raise InputError("another window came to the front, so I did not type")

    def press(self, chord: Chord, hwnd: int, since: float) -> None:
        """Press a key or shortcut in window ``hwnd``."""
        self._require_foreground(hwnd)
        codes = chord.codes
        self._send([_key(vk) for vk in codes] + [_key(vk, flags=_KEY_UP) for vk in reversed(codes)], since)

    def hold(
        self,
        chord: Chord,
        seconds: float,
        hwnd: int,
        since: float,
        *,
        clock: Callable[[], float] = time.perf_counter,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Hold ``chord`` down for ``seconds`` (0.1 to 10 s) in ``hwnd``, checking the guard every 50 ms (CR23).

        Every held key is tracked on the guard and released in reverse order on completion, abort, error, or guard
        death without consulting the guard so a key can never stay stuck down.

        Raises:
            InputError: if ``seconds`` is out of range, ``hwnd`` is not in front, or ``SendInput`` fails.
        """
        if not math.isfinite(seconds) or not MIN_HOLD_S <= seconds <= MAX_HOLD_S:
            raise InputError(f"hold duration must be between {MIN_HOLD_S:g} and {MAX_HOLD_S:g} seconds")
        self._require_foreground(hwnd)
        codes = tuple(chord.codes)
        self._guard.check(since)
        before = self._guard.seen()
        down_events = [_key(vk) for vk in codes]
        array = (INPUT * len(down_events))(*down_events)
        set_held = getattr(self._guard, "set_held_keys", None)
        # Register before SendInput so the guard process can still release the keys if this process dies mid-call.
        if set_held is not None:
            set_held(codes)
        sent = user32.SendInput(len(down_events), array, ctypes.sizeof(INPUT))
        if sent != len(down_events):
            if sent > 0:
                self._release_keys_emergency(codes[:sent])
            if set_held is not None:
                set_held(())
            raise InputError("Windows refused the input; the window may run as administrator")
        held = True
        try:
            self._guard.confirm_seen(before, len(down_events))
            deadline = clock() + seconds
            while True:
                self._guard.check(since)
                remaining = deadline - clock()
                if remaining <= 0:
                    break
                sleep(min(HOLD_SLICE_S, remaining))
        finally:
            if held:
                self._release_keys_emergency(codes)
                if set_held is not None:
                    set_held(())

    def type_text(self, text: str, hwnd: int, since: float) -> None:
        """Type ``text`` into window ``hwnd``, one character at a time, so it can stop at once.

        Slow for long texts (about 60 characters per second). Prefer :meth:`openskydive.uia.Uia.set_value`.
        """
        for char in text:
            pause = EMOJI_PAUSE_S if ord(char) > 0xFFFF else self._char_pause
            if pause == EMOJI_PAUSE_S:
                time.sleep(pause)
            self._require_foreground(hwnd)
            self._send(_character(char), since)
            time.sleep(pause)
