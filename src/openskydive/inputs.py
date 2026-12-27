"""Injects mouse and keyboard events. The only module that calls ``SendInput``.

Every event first passes :meth:`openskydive.guard.Guard.check`. Keys go only to the window they were meant for: the
foreground window is compared before each small batch, because another program may take the focus at any time.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import logging
import math
import time
from collections.abc import Callable, Sequence

from openskydive.config import SPEED_PROFILES, SpeedProfile
from openskydive.geometry import Layout, Point
from openskydive.guard import RELEASE_PAUSE_S, RELEASE_TRIES, VK_LBUTTON, Guard
from openskydive.keys import EXTENDED, KEYS, Chord
from openskydive.win32 import INPUT, OWN_TAG, user32

log = logging.getLogger(__name__)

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
        # Keys kept down across actions (hold with keep=yes), released on release, stop, error or exit (R4).
        self._kept: list[int] = []

    def _send(self, events: list[INPUT], since: float) -> None:
        self._guard.confirm_seen(self._inject(events, since), len(events))

    def _inject(self, events: list[INPUT], since: float) -> int:
        """Send ``events`` if the guard allows it, and return what it had seen before, for ``confirm_seen``."""
        self._guard.check(since)
        before = self._guard.seen()
        array = (INPUT * len(events))(*events)
        if user32.SendInput(len(events), array, ctypes.sizeof(INPUT)) != len(events):
            raise InputError("Windows refused the input; the window may run as administrator")
        return before

    def _record_held(self, codes: Sequence[int], *, keep_existing: bool = False) -> None:
        """Tell the guard process what is held down, so that it can let go of it if this process dies."""
        if keep_existing:
            update_held = getattr(self._guard, "update_held_keys", None)
            if update_held is not None:
                update_held(codes)
                return
        set_held = getattr(self._guard, "set_held_keys", None)
        if set_held is not None:
            set_held(codes)

    def _let_go(self, codes: Sequence[int]) -> bool:
        """Release ``codes`` in reverse order without consulting the guard, so an abort never leaves them stuck.

        The record is cleared only once Windows took every event. Otherwise it stays, and the guard tries again when
        the next key is held or the app ends.
        """
        events = [
            _mouse(_BUTTONS["left"][1]) if vk == VK_LBUTTON else _key(vk, flags=_KEY_UP) for vk in reversed(codes)
        ]
        array = (INPUT * len(events))(*events)
        for left in reversed(range(RELEASE_TRIES)):
            if user32.SendInput(len(events), array, ctypes.sizeof(INPUT)) == len(events):
                self._record_held(())
                return True
            if left:
                time.sleep(RELEASE_PAUSE_S)
        log.error("Windows did not take the release of %d held keys or buttons", len(events))
        return False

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
        # Recorded before the button goes down, so the guard process can let go of it if this process dies mid-drag.
        drag_held = tuple(dict.fromkeys((*self._kept, VK_LBUTTON)))
        self._record_held(drag_held, keep_existing=bool(self._kept))
        pressed = False
        try:
            before = self._inject([_mouse(down)], since)
            pressed = True
            self._guard.confirm_seen(before, 1)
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
                released = self._let_go((VK_LBUTTON,))
                if released and self._kept:
                    self._record_held(tuple(self._kept), keep_existing=True)
            else:
                # It came up, or never went down; restore any intentionally kept keys (CR52).
                self._record_held(tuple(self._kept), keep_existing=bool(self._kept))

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
            InputError: if ``seconds`` is out of range, ``hwnd`` is not in front, or ``SendInput`` fails, also when the
                keys could not be released at the end.
        """
        if not math.isfinite(seconds) or not MIN_HOLD_S <= seconds <= MAX_HOLD_S:
            raise InputError(f"hold duration must be between {MIN_HOLD_S:g} and {MAX_HOLD_S:g} seconds")
        self._require_foreground(hwnd)
        codes = tuple(chord.codes)
        fresh = tuple(vk for vk in codes if vk not in self._kept)
        self._guard.check(since)
        before = self._guard.seen()
        combined = tuple(dict.fromkeys((*self._kept, *codes)))
        # Register before SendInput so the guard process can still release the keys if this process dies mid-call.
        self._record_held(combined, keep_existing=bool(self._kept))
        if fresh:
            down_events = [_key(vk) for vk in fresh]
            array = (INPUT * len(down_events))(*down_events)
            sent = user32.SendInput(len(down_events), array, ctypes.sizeof(INPUT))
            if sent != len(down_events):
                released = self._let_go(fresh[:sent]) if sent > 0 else True
                if released:
                    self._record_held(tuple(self._kept), keep_existing=bool(self._kept))
                raise InputError("Windows refused the input; the window may run as administrator")
        try:
            if fresh:
                self._guard.confirm_seen(before, len(fresh))
            deadline = clock() + seconds
            while True:
                self._guard.check(since)
                remaining = deadline - clock()
                if remaining <= 0:
                    break
                sleep(min(HOLD_SLICE_S, remaining))
        finally:
            released = self._let_go(fresh) if fresh else True
            if released and self._kept:
                self._record_held(tuple(self._kept), keep_existing=True)
        if not released:
            raise InputError("Windows did not let me release the key; please press it once yourself")

    def hold_kept(self, chord: Chord, hwnd: int, since: float) -> None:
        """Press ``chord`` and leave it down across later actions until :meth:`release_kept` (R4).

        Every held key stays in the guard's record together with the keys already kept, so a dead app or guard still
        lets go of them. A key already kept is left alone.

        Raises:
            InputError: if ``hwnd`` is not in front, ``SendInput`` fails, or the guard refuses the input.
        """
        self._require_foreground(hwnd)
        codes = tuple(chord.codes)
        fresh = [vk for vk in codes if vk not in self._kept]
        if not fresh:
            return
        self._guard.check(since)
        before = self._guard.seen()
        down_events = [_key(vk) for vk in fresh]
        array = (INPUT * len(down_events))(*down_events)
        combined = (*self._kept, *fresh)
        self._record_held(combined, keep_existing=bool(self._kept))
        sent = user32.SendInput(len(down_events), array, ctypes.sizeof(INPUT))
        if sent != len(down_events):
            released = self._let_go(tuple(fresh[:sent])) if sent > 0 else True
            if released:
                self._record_held(tuple(self._kept), keep_existing=bool(self._kept))
            raise InputError("Windows refused the input; the window may run as administrator")
        try:
            self._guard.confirm_seen(before, len(down_events))
        except BaseException:
            self._let_go(tuple(fresh))
            if self._kept:
                self._record_held(tuple(self._kept), keep_existing=True)
            raise
        self._kept.extend(fresh)

    def release_kept(self) -> bool:
        """Release every key kept down by :meth:`hold_kept`; never raises, and returns whether Windows took them."""
        if not self._kept:
            return True
        codes = tuple(self._kept)
        if self._let_go(codes):
            self._kept.clear()
            return True
        # Still recorded, so the guard can try again when the next key is held or the app ends.
        self._record_held(codes, keep_existing=True)
        return False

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
