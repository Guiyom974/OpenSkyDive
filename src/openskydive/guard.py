"""Keeps the user in charge: sees physical input, the talk key and the stop keys, and vetoes injected input.

The watching half runs in its own small process. Windows silently removes a low-level hook whose process is slow to
answer, so it must not share a process with speech and accessibility work.

Both halves share a block of memory. Every injected event is preceded by :meth:`Guard.check`, and afterwards
:meth:`Guard.confirm_seen` checks that the hook really saw it. A dead or blind guard therefore stops input within one
event instead of failing open.

The shared memory has no lock: the hook must never wait for the app. Values that belong together are read as one
whole through a counter (:func:`_coherent`), and the keys held down are kept in two slots of which one is complete at
any moment (:func:`set_shared_held_keys`).
"""

from __future__ import annotations

import atexit
import contextlib
import ctypes
import ctypes.wintypes as wt
import logging
import multiprocessing as mp
import queue
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from multiprocessing.queues import Queue
from typing import Any, Literal

from openskydive import win32
from openskydive.approval import RealClick
from openskydive.geometry import Point
from openskydive.keys import EXTENDED
from openskydive.win32 import OWN_TAG, kernel32, user32

log = logging.getLogger(__name__)

MOVE_THRESHOLD_PX = 15
DOUBLE_ESC_S = 0.6
# Keeping the pointer in a screen corner this long stops the task without the keyboard (R8).
CORNER_DWELL_S = 0.35
CORNER_MARGIN_PX = 8
HEARTBEAT_MS = 100
STALE_S = 1.0
MAX_HELD_KEYS = 8
# The hook writes for microseconds; a counter that stays odd this long means that the guard died while writing.
COHERENT_S = 0.05
# Windows refuses input for a moment while it shows its secure desktop (UAC, lock screen).
RELEASE_TRIES, RELEASE_PAUSE_S = 5, 0.05
# The left mouse button, recorded like a key while a drag holds it.
VK_LBUTTON = 0x01
VK_ESCAPE, VK_RETURN = 0x1B, 0x0D
TALK_KEYS = {
    "right alt": 0xA5,
    "right ctrl": 0xA3,
    "right shift": 0xA1,
    "pause": 0x13,
    "scroll lock": 0x91,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
}

# Shift, Ctrl, Alt and both Windows keys: held by the user, they would combine with injected keys.
_MODIFIER_KEYS = (0x10, 0x11, 0x12, 0x5B, 0x5C)
# The left and the right button: going down, and the message that lets the same button go. Both, because the hook sees
# the physical buttons, which a left-handed setting swaps for Qt; wheel turns and other buttons never answer a question.
_RELEASE_OF = {win32.WM_LBUTTONDOWN: win32.WM_LBUTTONUP, win32.WM_RBUTTONDOWN: win32.WM_RBUTTONUP}

Event = Literal["talk_down", "talk_up", "approve", "stop", "esc"]


class Interrupted(RuntimeError):  # noqa: N818 - reads better than InterruptedError, which Python already uses
    """The user touched the mouse or keyboard; the current input must end."""


class Stopped(RuntimeError):  # noqa: N818
    """The user asked to stop the task."""


class GuardDead(RuntimeError):  # noqa: N818
    """The watching process no longer works, so nothing may be injected."""


class _Shared(ctypes.Structure):
    """Memory both processes see. Each field has exactly one writer.

    A single field is read and written whole. The press, release and button fields belong together: the hook makes
    ``turn`` odd before it writes them and even afterwards, and :func:`_coherent` reads them. This relies on stores
    and loads keeping their order, as they do on x64, the only platform of this app.
    """

    _fields_ = [
        ("heartbeat", ctypes.c_double),
        ("last_user", ctypes.c_double),
        # When and where a real mouse button last went down, and when and where that button came up again; only such a
        # click may answer a question (CR22).
        ("last_press", ctypes.c_double),
        ("press_x", ctypes.c_long),
        ("press_y", ctypes.c_long),
        ("last_release", ctypes.c_double),
        ("release_x", ctypes.c_long),
        ("release_y", ctypes.c_long),
        # Non-talk, non-Esc physical key presses and non-move mouse events, so background mode pauses only on input
        # inside its target window (CR17).
        ("last_key", ctypes.c_double),
        ("last_button", ctypes.c_double),
        ("button_x", ctypes.c_long),
        ("button_y", ctypes.c_long),
        ("own_seen", ctypes.c_uint64),
        ("stops", ctypes.c_uint64),
        ("turn", ctypes.c_uint32),
        ("prompt_open", ctypes.c_bool),
        ("talking", ctypes.c_bool),
        ("ready", ctypes.c_bool),
        # Virtual key codes currently held down by OpenSkyDive, so the guard releases them if the app dies (CR23). The
        # slot ``held_turn % 2`` is the valid one; the other is being written, or is old.
        ("held_slots", (ctypes.c_uint16 * MAX_HELD_KEYS) * 2),
        ("held_counts", ctypes.c_uint32 * 2),
        ("held_turn", ctypes.c_uint32),
    ]


def _coherent[T](shared: Any, read: Callable[[], T]) -> T:
    """Return what ``read`` finds when the hook wrote nothing meanwhile, so that no two events are mixed.

    Raises:
        GuardDead: if the hook never finishes writing. That is no sign that the user did nothing.
    """
    deadline = time.perf_counter() + COHERENT_S
    while True:
        turn = int(shared.turn)
        if turn % 2 == 0:
            value = read()
            if int(shared.turn) == turn:
                return value
        if time.perf_counter() > deadline:
            raise GuardDead("the input guard stopped working, so I will not touch the mouse or keyboard")
        time.sleep(0)


class _Watcher:
    """Hook callbacks of the watching process. Kept minimal: every input on the computer passes through here."""

    def __init__(self, shared: Any, events: Queue[tuple[Event, float]], talk_vk: int, test_tag: int) -> None:
        self._shared, self._events = shared, events
        self._talk_vk, self._test_tag = talk_vk, test_tag
        self._talking = False
        # Windows repeats a held key as more key-downs; only a fresh press of Enter may answer a question.
        self._enter_held = False
        self._last_esc = 0.0
        self._anchor = self._last = (0, 0)
        self._last_move = 0.0
        # The message that lets go of the button last pressed; 0 once it came up.
        self._release = 0
        # The pointer resting in a screen corner: since when, and whether this stay already stopped the task (R8).
        self._corner_since = 0.0
        self._corner_fired = False
        # Cached physical monitor bounds (left, top, right, bottom); refreshed on WM_TIMER so mouse hooks never call
        # Win32 monitor APIs per event and L-shaped multi-monitor corners work accurately (CR52/CR54).
        self._monitor_rects: list[tuple[int, int, int, int]] = []

    def _put_event(self, event: Event, now: float) -> None:
        """Queue an event without ever blocking a Windows low-level hook callback (CR52)."""
        put = getattr(self._events, "put_nowait", self._events.put)
        try:
            put((event, now))
        except queue.Full:
            if event == "stop":
                # Drop one stale event so a stop notice still reaches the UI; shared.stops is already incremented.
                with contextlib.suppress(queue.Empty):
                    self._events.get_nowait()
                with contextlib.suppress(queue.Full):
                    put((event, now))
        except (ValueError, OSError):
            pass

    def refresh_monitors(self) -> None:
        """Snapshot physical monitor rectangles for corner-slam detection without per-event Win32 calls."""
        rects: list[tuple[int, int, int, int]] = []

        @win32.ENUM_MONITORS_PROC
        def _collect(_hmon: int, _hdc: int, rect_ptr: Any, _data: int) -> int:
            r = rect_ptr.contents
            rects.append((int(r.left), int(r.top), int(r.right) - 1, int(r.bottom) - 1))
            return 1

        try:
            if user32.EnumDisplayMonitors(None, None, _collect, 0) and rects:
                self._monitor_rects = rects
        except (OSError, AttributeError):
            pass

    def tick(self, now: float | None = None) -> None:
        """Check whether a stationary pointer has dwelled in a screen corner long enough to stop (CR52)."""
        if not self._corner_since or self._corner_fired:
            return
        current = time.perf_counter() if now is None else now
        if self._in_corner(self._last) and current - self._corner_since >= CORNER_DWELL_S:
            self._corner_fired = True
            self._shared.stops += 1
            self._put_event("stop", current)

    def _in_corner(self, where: tuple[int, int]) -> bool:
        """Return whether ``where`` is in one of the physical screen corners (R8, CR52)."""
        x, y = where
        rects = getattr(self, "_monitor_rects", None) if self is not None else None
        if rects:
            return any(
                left <= x <= right
                and top <= y <= bottom
                and (abs(x - left) <= CORNER_MARGIN_PX or abs(x - right) <= CORNER_MARGIN_PX)
                and (abs(y - top) <= CORNER_MARGIN_PX or abs(y - bottom) <= CORNER_MARGIN_PX)
                for left, top, right, bottom in rects
            )
        left, top = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
        right, bottom = left + user32.GetSystemMetrics(78) - 1, top + user32.GetSystemMetrics(79) - 1
        return (abs(x - left) <= CORNER_MARGIN_PX or abs(x - right) <= CORNER_MARGIN_PX) and (
            abs(y - top) <= CORNER_MARGIN_PX or abs(y - bottom) <= CORNER_MARGIN_PX
        )

    def _is_physical(self, injected: int, tag: int) -> bool:
        if tag == OWN_TAG:
            self._shared.own_seen += 1
        # Tests cannot press real keys; they may name one tag that counts as physical. It is 0 (off) in the app.
        return not injected or (self._test_tag != 0 and tag == self._test_tag)

    def key(self, code: int, wparam: int, lparam: int) -> int:
        """Handle one key event; returning 1 hides it from every app."""
        if code == 0:
            info = win32.KBDLLHOOKSTRUCT.from_address(lparam)
            down = wparam in (win32.WM_KEYDOWN, win32.WM_SYSKEYDOWN)
            if self._is_physical(info.flags & win32.LLKHF_INJECTED, info.dwExtraInfo) and self._on_key(
                info.vkCode, down
            ):
                return 1
        return int(user32.CallNextHookEx(None, code, wparam, lparam))

    def _on_key(self, vk: int, down: bool) -> bool:
        now = time.perf_counter()
        if vk == self._talk_vk:
            if down != self._talking:
                self._talking = self._shared.talking = down
                # Speaking to the assistant is taking over: what it is typing stops until it has listened.
                self._shared.last_user = now
                self._put_event("talk_down" if down else "talk_up", now)
            return True
        if vk == VK_RETURN:
            # An Enter held down from before the question must not approve it through its repeats (CR22).
            fresh, self._enter_held = down and not self._enter_held, down
            if self._talking and self._shared.prompt_open:
                if fresh:
                    self._put_event("approve", now)
                return True
        if down:
            self._shared.last_user = now
            if vk == VK_ESCAPE:
                if now - self._last_esc < DOUBLE_ESC_S:
                    self._shared.stops += 1
                    self._put_event("stop", now)
                else:
                    self._put_event("esc", now)
                self._last_esc = now
            else:
                self._shared.last_key = now
        return False

    def mouse(self, code: int, wparam: int, lparam: int) -> int:
        """Handle one mouse event. Mouse events are never hidden."""
        if code == 0:
            info = win32.MSLLHOOKSTRUCT.from_address(lparam)
            where = (info.pt.x, info.pt.y)
            if self._is_physical(info.flags & win32.LLMHF_INJECTED, info.dwExtraInfo):
                now = time.perf_counter()
                if wparam == win32.WM_MOUSEMOVE:
                    # A nudged desk or a jittery sensor is not the user taking over; a deliberate move is.
                    if now - self._last_move > 0.3:
                        self._anchor = self._last
                    self._last_move = now
                    if max(abs(where[0] - self._anchor[0]), abs(where[1] - self._anchor[1])) >= MOVE_THRESHOLD_PX:
                        self._shared.last_user = now
                    # A second way to stop, for when the keyboard is held: rest the pointer in a screen corner (R8).
                    if self._in_corner(where):
                        if not self._corner_since:
                            self._corner_since = now
                        elif not self._corner_fired and now - self._corner_since >= CORNER_DWELL_S:
                            self._corner_fired = True
                            self._shared.stops += 1
                            self._put_event("stop", now)
                    else:
                        self._corner_since = 0.0
                        self._corner_fired = False
                else:
                    self._shared.last_user = now
                    self._shared.turn += 1
                    try:
                        self._shared.button_x, self._shared.button_y = where
                        self._shared.last_button = now
                        self._note_button(wparam, where, now)
                    finally:
                        self._shared.turn += 1
            else:
                self._anchor = where
            self._last = where
        return int(user32.CallNextHookEx(None, code, wparam, lparam))

    def _note_button(self, message: int, where: tuple[int, int], now: float) -> None:
        """Keep when and where a real button went down, and when and where the same button came up again.

        Qt clicks Yes when the button comes up, so both ends are kept: a long press is still a click.
        """
        if message in _RELEASE_OF:
            self._release = _RELEASE_OF[message]
            self._shared.press_x, self._shared.press_y = where
            self._shared.last_press = now
        elif message == self._release:
            self._release = 0
            self._shared.release_x, self._shared.release_y = where
            self._shared.last_release = now


@dataclass(frozen=True, slots=True)
class HeldState:
    """One complete record of what is held down.

    Attributes:
        turn: Grows with every record, so that an old release cannot clear a newer one.
        codes: Virtual key codes in the order in which they went down.
    """

    turn: int
    codes: tuple[int, ...]


# The task's thread records keys, and the main thread may release them while the app closes.
_HELD_LOCK = threading.RLock()


def set_shared_held_keys(shared: Any, codes: Sequence[int]) -> None:
    """Record in ``shared`` what is held down now (CR23).

    The new record is written beside the valid one and becomes valid with the last store, so the guard finds a complete
    record even if the app dies at any point of this function.

    Raises:
        ValueError: if a code is invalid or repeated, or if there are too many. Dropping one would leave it stuck.
    """
    wanted = tuple(int(vk) for vk in codes)
    if len(wanted) > MAX_HELD_KEYS or len(set(wanted)) != len(wanted) or any(not 0 < vk <= 0xFFFF for vk in wanted):
        raise ValueError("these keys cannot be recorded as held down")
    with _HELD_LOCK:
        turn = int(shared.held_turn) + 1
        slot = turn % 2
        for idx, vk in enumerate(wanted):
            shared.held_slots[slot][idx] = vk
        shared.held_counts[slot] = len(wanted)
        shared.held_turn = turn


def _held_state(shared: Any) -> HeldState:
    """Return the valid record, read again if a newer one replaced it meanwhile."""
    while True:
        turn = int(shared.held_turn)
        slot = turn % 2
        count = min(int(shared.held_counts[slot]), MAX_HELD_KEYS)
        codes = tuple(int(shared.held_slots[slot][idx]) for idx in range(count))
        if int(shared.held_turn) == turn:
            return HeldState(turn, codes)


def get_shared_held_keys(shared: Any) -> tuple[int, ...]:
    """Return the virtual key codes currently recorded in ``shared`` (CR23)."""
    return _held_state(shared).codes


def _key_up_events(codes: Sequence[int]) -> list[win32.INPUT]:
    """Build the events that let go of ``codes``, in reverse press order, with extended-key flags where required."""
    events: list[win32.INPUT] = []
    for vk in reversed(codes):
        if vk == VK_LBUTTON:
            event = win32.INPUT(type=win32.INPUT_MOUSE)
            event.mi.dwFlags, event.mi.dwExtraInfo = win32.MOUSEEVENTF_LEFTUP, OWN_TAG
            events.append(event)
            continue
        event = win32.INPUT(type=win32.INPUT_KEYBOARD)
        event.ki.wVk = int(vk)
        event.ki.dwFlags = win32.KEYEVENTF_KEYUP | (0x1 if int(vk) in EXTENDED else 0)
        event.ki.dwExtraInfo = OWN_TAG
        events.append(event)
    return events


def _send_key_ups(events: list[win32.INPUT]) -> int:
    """Inject ``events`` and return how many Windows took."""
    array = (win32.INPUT * len(events))(*events)
    return int(user32.SendInput(len(events), array, ctypes.sizeof(win32.INPUT)))


def release_held_keys(
    shared: Any,
    *,
    send: Callable[[list[win32.INPUT]], int] | None = None,
) -> tuple[int, ...]:
    """Let go of everything recorded in ``shared``, and clear the record once Windows took all of it (CR23).

    Letting go twice is harmless, forgetting a key is not: the record is cleared last, and only if it is still the one
    that was released.

    Args:
        shared: The shared memory.
        send: Injects the events and returns how many were taken; for tests.

    Returns:
        The released virtual key codes in release order; empty if there were none or Windows refused, see
        :func:`get_shared_held_keys`.
    """
    state = _held_state(shared)
    if not state.codes:
        return ()
    events = _key_up_events(state.codes)
    if (send or _send_key_ups)(events) != len(events):
        return ()
    with _HELD_LOCK:
        if _held_state(shared).turn == state.turn:
            set_shared_held_keys(shared, ())
    return tuple(reversed(state.codes))


def _release_before_leaving(shared: Any) -> bool:
    """Let go of everything before a process ends, with a few tries; return whether nothing is held any more."""
    for left in reversed(range(RELEASE_TRIES)):
        release_held_keys(shared)
        if not get_shared_held_keys(shared):
            return True
        if left:
            time.sleep(RELEASE_PAUSE_S)
    return False


def _release_if_parent_dead(
    parent_process: Any,
    shared: Any,
    *,
    send: Callable[[list[win32.INPUT]], int] | None = None,
) -> bool:
    """Release tracked held keys and return ``True`` when the parent app process is no longer alive (CR23)."""
    if parent_process is not None and not parent_process.is_alive():
        release_held_keys(shared, send=send)
        return True
    return False


def _watch(shared: Any, events: Queue[tuple[Event, float]], talk_vk: int, test_tag: int) -> None:
    """Entry point of the watching process: install the hooks and pump messages until told to quit."""
    watcher = _Watcher(shared, events, talk_vk, test_tag)
    key_proc, mouse_proc = win32.HOOKPROC(watcher.key), win32.HOOKPROC(watcher.mouse)
    module = kernel32.GetModuleHandleW(None)
    hooks = [
        user32.SetWindowsHookExW(win32.WH_KEYBOARD_LL, key_proc, module, 0),
        user32.SetWindowsHookExW(win32.WH_MOUSE_LL, mouse_proc, module, 0),
    ]
    start = wt.POINT()
    user32.GetCursorPos(ctypes.byref(start))
    watcher._anchor = watcher._last = (start.x, start.y)
    watcher.refresh_monitors()
    shared.heartbeat = time.perf_counter()
    shared.ready = all(hooks)
    user32.SetTimer(None, 0, HEARTBEAT_MS, None)
    message = wt.MSG()
    parent_process = mp.parent_process()
    ticks = 0
    try:
        while all(hooks) and user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == win32.WM_TIMER:
                now = time.perf_counter()
                shared.heartbeat = now
                watcher.tick(now)
                ticks += 1
                if ticks % 50 == 0:
                    watcher.refresh_monitors()
                # Without its app the guard would keep swallowing the talk key and could leave held keys stuck.
                if _release_if_parent_dead(parent_process, shared):
                    break
    finally:
        # The hooks go first: waiting for a release inside them would hold up the user's own input.
        for hook in hooks:
            user32.UnhookWindowsHookEx(hook)
        _release_before_leaving(shared)


def _modifier_held() -> bool:
    return any(user32.GetAsyncKeyState(vk) & 0x8000 for vk in _MODIFIER_KEYS)


@dataclass
class Guard:
    """The app's side of the guard.

    Attributes:
        talk_key: One of :data:`TALK_KEYS`.
        test_tag: For tests only: injected events with this tag count as physical.
    """

    talk_key: str = "right alt"
    test_tag: int = 0

    def __post_init__(self) -> None:
        """Prepare the shared memory; nothing runs until :meth:`start`."""
        context = mp.get_context("spawn")
        # Any: type checkers cannot see the fields of a ctypes structure.
        self._shared: Any = context.Value(_Shared, lock=False)
        self._events: Queue[tuple[Event, float]] = context.Queue()
        self._process = context.Process(
            target=_watch,
            args=(self._shared, self._events, TALK_KEYS[self.talk_key], self.test_tag),
            name="openskydive-guard",
            daemon=True,
        )
        self._stops_handled = 0
        self._local_stops = 0
        self._on_hold = False
        self._hotkey_thread_id = 0
        atexit.register(self.release_held_keys)

    def start(self) -> Guard:
        """Start watching.

        Raises:
            GuardDead: if the hooks could not be installed within 10 s.
        """
        self._process.start()
        deadline = time.perf_counter() + 10
        while not self._shared.ready:
            if time.perf_counter() > deadline or not self._process.is_alive():
                raise GuardDead("the input guard did not start")
            time.sleep(0.02)
        threading.Thread(target=self._second_stop_key, name="stop-hotkey", daemon=True).start()
        return self

    def _second_stop_key(self) -> None:
        """Offer Ctrl+Alt+Esc as a stop key that does not depend on the hooks."""
        self._hotkey_thread_id = kernel32.GetCurrentThreadId()
        mod_alt_ctrl_norepeat = 0x1 | 0x2 | 0x4000
        if not user32.RegisterHotKey(None, 1, mod_alt_ctrl_norepeat, VK_ESCAPE):
            log.warning("Ctrl+Alt+Esc is taken by another program; Esc twice still stops")
            return
        message = wt.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == win32.WM_HOTKEY:
                self.request_stop()

    def set_held_keys(self, codes: Sequence[int], *, release_existing: bool = True) -> None:
        """Record virtual key codes currently held down so guard/app exit always releases them (CR23).

        Args:
            codes: Virtual key codes to track as held down.
            release_existing: When ``True`` (default), release any previously tracked keys before recording new ones.
                Pass ``False`` when extending or updating an intentional kept-key set (R4, CR52).

        Raises:
            GuardDead: if an earlier key could still not be released; another one must not go down then.
        """
        if release_existing and codes and self.held_keys() and not self.release_held_keys():
            raise GuardDead("Windows did not let me release a key, so I will not press another")
        set_shared_held_keys(self._shared, codes)

    def update_held_keys(self, codes: Sequence[int]) -> None:
        """Update tracked held keys without releasing keys intentionally kept down across actions (CR52)."""
        self.set_held_keys(codes, release_existing=False)

    def held_keys(self) -> tuple[int, ...]:
        """Return virtual key codes currently tracked as held down (CR23)."""
        return get_shared_held_keys(self._shared)

    def release_held_keys(self) -> tuple[int, ...]:
        """Emergency-release any keys currently tracked as held down without consulting the guard (CR23)."""
        return release_held_keys(self._shared)

    def close(self) -> None:
        """Stop watching and release any keys still tracked as held."""
        atexit.unregister(self.release_held_keys)
        if not _release_before_leaving(self._shared):
            log.error("Windows did not take the release of a held key; pressing that key once frees it")
        if self._hotkey_thread_id:
            user32.PostThreadMessageW(self._hotkey_thread_id, win32.WM_QUIT, 0, 0)
        if self._process.is_alive():
            self._process.terminate()
            self._process.join(2)

    def __enter__(self) -> Guard:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # --- events for the user interface -------------------------------------------------------------------------------

    def next_event(self, timeout: float = 0.0) -> tuple[Event, float] | None:
        """Return the next key event and when it happened, or ``None``."""
        with contextlib.suppress(Exception):  # queue.Empty, or a closed queue during shutdown
            return self._events.get(timeout=timeout) if timeout else self._events.get_nowait()
        return None

    @property
    def last_real_click(self) -> RealClick:
        """When (``time.perf_counter`` clock) and where (physical pixels) a real mouse button last went down and up.

        All four come from the same moment. If the guard died while writing them there is no click, which approves
        nothing.
        """
        shared = self._shared

        def read() -> RealClick:
            return RealClick(
                float(shared.last_press),
                Point(int(shared.press_x), int(shared.press_y)),
                float(shared.last_release),
                Point(int(shared.release_x), int(shared.release_y)),
            )

        try:
            return _coherent(shared, read)
        except GuardDead as exc:
            log.error("no click can be read: %s", exc)
            return RealClick()

    def set_prompt_open(self, is_open: bool) -> None:
        """Tell the guard whether talk key + Enter currently means yes."""
        self._shared.prompt_open = is_open

    # --- stopping ----------------------------------------------------------------------------------------------------

    def request_stop(self) -> None:
        """Stop the current task, from the interface or a spoken "stop"."""
        self._local_stops += 1
        with contextlib.suppress(ValueError, OSError):
            self._events.put(("stop", time.perf_counter()))

    @property
    def stops(self) -> int:
        """How many times a stop was requested so far."""
        return int(self._shared.stops) + self._local_stops

    def clear_stop(self, upto: int | None = None) -> None:
        """Forget earlier stop requests; called when a new task starts.

        Args:
            upto: The value of :attr:`stops` when the task was requested, so that a stop between request and start
                still counts; by default everything until now is forgotten.
        """
        self._stops_handled = self.stops if upto is None else upto

    @property
    def stopped(self) -> bool:
        """Whether a stop was requested since :meth:`clear_stop`."""
        return self.stops > self._stops_handled

    def hold(self, on: bool) -> None:
        """Pause all input while the user writes a request in our own window."""
        self._on_hold = on

    # --- permission to inject ----------------------------------------------------------------------------------------

    def check(self, since: float) -> None:
        """Allow one injected event, or raise.

        Args:
            since: When the current action began. Any physical input after that ends it.

        Raises:
            GuardDead: if the watching process is gone or silent.
            Stopped: if the user asked to stop.
            Interrupted: if the user used the mouse or keyboard.
        """
        self.check_running()
        if self._shared.last_user > since or self._on_hold:
            raise Interrupted("the user is using the mouse or keyboard")

    def check_running(self) -> None:
        """Raise :class:`GuardDead` or :class:`Stopped` if the task may not go on at all."""
        if not self._process.is_alive() or time.perf_counter() - self._shared.heartbeat > STALE_S:
            raise GuardDead("the input guard stopped working, so I will not touch the mouse or keyboard")
        if self.stopped:
            raise Stopped("stopped by the user")

    def last_input_times(self) -> tuple[float, float, Point]:
        """Return ``(last_key, last_button, button_point)`` for background-target takeover checks (CR17).

        Raises:
            GuardDead: if the guard died while writing them.
        """
        shared = self._shared
        return _coherent(
            shared,
            lambda: (
                float(shared.last_key),
                float(shared.last_button),
                Point(int(shared.button_x), int(shared.button_y)),
            ),
        )

    def check_target_input(
        self,
        target_hwnd: int,
        since: float,
        *,
        popups: Sequence[int] = (),
        foreground: int = 0,
        root_at: Callable[[Point], int] | None = None,
    ) -> None:
        """Pause a background task only if the user typed or clicked inside ``target_hwnd`` itself (CR17).

        Physical input in other windows (such as Notepad in front) leaves background pattern steps running.
        """
        self.check_running()
        if self._on_hold:
            raise Interrupted("the user is using the assistant")
        if not target_hwnd:
            return
        targets = {target_hwnd, *popups}
        last_key, last_button, button_pt = self.last_input_times()
        if last_key > since and foreground in targets:
            raise Interrupted("the user is typing in the target window")
        if last_button > since and root_at is not None and root_at(button_pt) in targets:
            raise Interrupted("the user clicked in the target window")

    def seen(self) -> int:
        """Return how many of our own events the hooks have seen."""
        return int(self._shared.own_seen)

    def confirm_seen(self, before: int, events: int, timeout: float = 0.3) -> None:
        """Check that the hooks saw ``events`` injected events since :meth:`seen` returned ``before``.

        Raises:
            GuardDead: if they did not, which means Windows removed the hooks.
        """
        deadline = time.perf_counter() + timeout
        while self.seen() - before < events:
            if time.perf_counter() > deadline:
                raise GuardDead("the input guard went blind, so I will not touch the mouse or keyboard")
            time.sleep(0.002)

    def wait_idle(self, quiet: float = 0.4, on_wait: Callable[[], None] | None = None) -> float:
        """Wait until the user has left mouse and keyboard alone for ``quiet`` seconds; return the current time.

        Args:
            quiet: Required pause.
            on_wait: Called once if waiting is needed, to tell the user.

        Raises:
            Stopped: if the user asked to stop meanwhile.
            GuardDead: if the guard died meanwhile.
        """
        told = False
        while True:
            self.check_running()
            now = time.perf_counter()
            busy = self._on_hold or self._shared.talking
            if not busy and now - self._shared.last_user >= quiet and not _modifier_held():
                return now
            if on_wait and not told:
                on_wait()
                told = True
            time.sleep(0.03)
