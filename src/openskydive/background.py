"""Background mode (CR17): work in one window via UI Automation patterns while the user works in another.

Actions whose target supports a UI Automation pattern (Invoke, Toggle, SelectionItem, ExpandCollapse, Value,
RangeValue, Scroll) or Win32 window arrangement run without stealing focus or touching the mouse/keyboard/clipboard.
Actions that need the foreground wait for 2 s of user idle, ask "May I take the screen for a moment?", act, and restore
focus to the previous foreground window. Controls that steal focus on Invoke are learned per app as foreground-only.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from openskydive import windows
from openskydive.paths import DATA_DIR
from openskydive.policy import CALCULATORS, OUTWARD
from openskydive.state import Element, Snapshot, Window, clean, words
from openskydive.tools import Call
from openskydive.uia import MAX_VALUE, action_for

log = logging.getLogger(__name__)

BackgroundMode = Literal["off", "when-possible"]

FOREGROUND_IDLE_S = 2.0
FOREGROUND_QUESTION = "May I take the screen for a moment?"
FOREGROUND_WHY = "this step needs the foreground"
FOREGROUND_CONTROLS_PATH = DATA_DIR / "background_foreground.json"

BACKGROUND_NOTE = (
    "Background mode is on: keep working in the target window without taking the user's mouse or focus. "
    "Actions marked [background] (UIA Invoke, Toggle, SelectionItem, ExpandCollapse, Value/RangeValue write, Scroll, "
    "switch_window, move_window, arrange_window) run silently in the background. "
    "Actions marked [needs foreground] (typing without ValuePattern, press, click_by_sight, drag, draw, sketch, fill, "
    "open_app, open_url) pause to ask the user first, so prefer [background] actions whenever possible."
)

_MODE_ON = re.compile(
    r"^(?:turn on|enable|start|enter|use|switch to|activate)\s+(?:the\s+)?background(?:\s+mode)?$"
    r"|^background\s+mode$"
)
_MODE_OFF = re.compile(
    r"^(?:stop|turn off|disable|exit|leave|quit)\s+(?:the\s+)?background(?:\s+mode)?$"
    r"|^(?:switch to|use)\s+(?:the\s+)?foreground(?:\s+mode)?$|^foreground\s+mode$"
)
_BG_PREFIX = re.compile(
    r"^(?:(?:run|do|work)\s+)?in\s+(?:the\s+)?background(?:\s+mode)?\s*[,;:\-]?\s+(?P<request>.+)$",
    re.IGNORECASE,
)
_BG_SUFFIX = re.compile(
    r"^(?P<request>.+?)\s+in\s+(?:the\s+)?background(?:\s+mode)?[.!?]*$",
    re.IGNORECASE,
)
# Requests that describe visual scenery ("draw a tree in the background") rather than background execution.
_SCENE_VERBS = re.compile(r"^(?:draw|sketch|paint|add|put)\b", re.IGNORECASE)
_VISUAL_TARGET = re.compile(r"\b(?:desktop|lock\s+screen|wallpaper)\s+in\s+(?:the\s+)?background\b", re.IGNORECASE)


@dataclass(frozen=True)
class BackgroundWish:
    """A parsed background command: either toggle session background mode or run one request in the background."""

    kind: Literal["mode", "run"]
    on: bool = False
    request: str = ""


@dataclass(frozen=True)
class Capability:
    """Whether a planned call can run in the background and why."""

    background: bool
    reason: str
    pattern: str = ""


def is_finite_number(text: str) -> bool:
    """Return whether ``text`` parses as a finite floating-point number."""
    try:
        return math.isfinite(float(text.strip()))
    except ValueError:
        return False


def can_set_directly(element: Element, outward: bool, mode: str) -> bool:
    """Return whether replacing a field's whole content via ValuePattern gives the same result as typing."""
    if mode == "replace" or not element.value.strip():
        return True
    return len(element.value) < MAX_VALUE and not (outward and element.multiline)


def is_rename_box(element: Element, window: Window) -> bool:
    """Return whether ``element`` is File Explorer's inline rename box, which needs Enter afterwards."""
    is_bar = bool(words(element.name) & {"address", "search", "filter"})
    return window.exe.casefold() == "explorer.exe" and element.type == "Edit" and element.focused and not is_bar


def understand(text: str) -> BackgroundWish | None:
    """Recognise background mode toggles and per-request ``in the background`` phrases."""
    stripped = text.strip()
    if not stripped:
        return None
    normalized = " ".join(re.sub(r"[.!?,]+", " ", stripped.casefold()).split())
    if _MODE_ON.fullmatch(normalized):
        return BackgroundWish("mode", on=True)
    if _MODE_OFF.fullmatch(normalized):
        return BackgroundWish("mode", on=False)
    if match := _BG_PREFIX.match(stripped):
        req = match["request"].strip(" ,;:-")
        if req:
            return BackgroundWish("run", request=req)
    if match := _BG_SUFFIX.match(stripped):
        req = match["request"].strip(" ,;:-")
        if req and not _SCENE_VERBS.match(req) and not _VISUAL_TARGET.search(stripped):
            return BackgroundWish("run", request=req)
    return None


class ForegroundControlStore:
    """Remembers per-app controls that stole foreground on Invoke so future steps treat them as foreground-only."""

    def __init__(self, path: Path = FOREGROUND_CONTROLS_PATH) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._entries: set[tuple[str, str, str]] = set()
        self._loaded = False

    @staticmethod
    def _key(exe: str, element: Element) -> tuple[str, str, str] | None:
        app = exe.strip().casefold()
        name = clean(element.name).casefold()
        if not app or not name:
            return None
        return app, element.type, name

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            log.warning("could not read learned foreground controls: %s", exc)
            return
        if isinstance(raw, list):
            for item in raw:
                if isinstance(item, list) and len(item) == 3 and all(isinstance(part, str) for part in item):
                    self._entries.add((item[0].casefold(), item[1], item[2].casefold()))

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = [list(item) for item in sorted(self._entries)]
            self._path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        except OSError as exc:
            log.warning("could not save learned foreground controls: %s", exc)

    def is_foreground_only(self, exe: str, element: Element) -> bool:
        """Return whether ``element`` in ``exe`` was learned to require the foreground."""
        key = self._key(exe, element)
        if key is None:
            return False
        with self._lock:
            self._ensure_loaded()
            return key in self._entries

    def mark(self, exe: str, element: Element) -> bool:
        """Mark ``element`` in ``exe`` as foreground-only; return ``True`` if newly recorded."""
        key = self._key(exe, element)
        if key is None:
            return False
        with self._lock:
            self._ensure_loaded()
            if key in self._entries:
                return False
            self._entries.add(key)
            self._save()
            return True

    def count(self) -> int:
        """Return how many foreground-only controls are currently learned."""
        with self._lock:
            self._ensure_loaded()
            return len(self._entries)

    def clear(self) -> int:
        """Forget all learned foreground-only controls and return how many were removed."""
        with self._lock:
            self._ensure_loaded()
            removed = len(self._entries)
            self._entries.clear()
            if self._path.exists():
                self._path.unlink(missing_ok=True)
            return removed


def can_write_in_background(
    element: Element | None,
    window: Window | None,
    text: str,
    mode: str,
    *,
    learned: ForegroundControlStore | None = None,
) -> Capability:
    """Return whether ``write`` into ``element`` can use UIA ValuePattern or RangeValuePattern without focus."""
    if element is None:
        return Capability(False, "no UI Automation field at target")
    if element.ocr:
        return Capability(False, "OCR targets require foreground typing")
    if window is not None:
        exe = window.exe.casefold()
        if exe in CALCULATORS:
            return Capability(False, "calculator uses keystrokes")
        if exe == "explorer.exe" and element.type in {"ListItem", "DataItem"}:
            return Capability(False, "renaming in File Explorer uses keyboard shortcuts")
        if is_rename_box(element, window):
            return Capability(False, "confirming a rename presses Enter")
        if learned is not None and learned.is_foreground_only(window.exe, element):
            return Capability(False, "learned as foreground-only for this app")
    outward = window is not None and window.exe.casefold() in OUTWARD
    if "Value" in element.patterns and "ReadOnly" not in element.patterns and can_set_directly(element, outward, mode):
        return Capability(True, "supports UIA ValuePattern", "Value")
    if "RangeValue" in element.patterns and "RangeReadOnly" not in element.patterns and is_finite_number(text):
        return Capability(True, "supports UIA RangeValuePattern", "RangeValue")
    return Capability(False, "field does not support direct ValuePattern write")


def element_background_capable(
    element: Element,
    window: Window | None = None,
    *,
    learned: ForegroundControlStore | None = None,
) -> tuple[bool, str]:
    """Summarize whether ``element`` can be operated in the background for planner element annotations."""
    if element.ocr:
        return False, "needs foreground"
    if window is not None and learned is not None and learned.is_foreground_only(window.exe, element):
        return False, "needs foreground"
    if element.takes_text or element.type == "Slider":
        cap = can_write_in_background(element, window, "0", "replace", learned=learned)
        if cap.background:
            return True, f"background: {cap.pattern}"
    if pattern := action_for(element, background=True):
        return True, f"background: {pattern}"
    return False, "needs foreground"


def capability(
    call: Call,
    seen: Snapshot,
    *,
    learned: ForegroundControlStore | None = None,
    can_scroll: bool | None = None,
) -> Capability:
    """Decide whether ``call`` on ``seen`` can run in the background without taking focus or the mouse."""
    tool = call.tool
    if tool in {"switch_window", "move_window", "arrange_window"}:
        return Capability(True, "Win32 window operation", "Win32")
    if tool in {"wait", "remember", "annotate", "clear_annotations", "look", "ask", "done", "fail"}:
        return Capability(True, "no foreground input needed", "Read")
    if tool == "scroll":
        scrollable = any("Scroll" in e.patterns for e in seen.elements) if can_scroll is None else can_scroll
        if scrollable:
            return Capability(True, "supports UIA ScrollPattern", "Scroll")
        return Capability(False, "window has no UIA ScrollPattern")
    if tool == "click":
        kind = str(call.args.get("kind", "left"))
        if kind != "left":
            return Capability(False, f"{kind} click needs the foreground")
        element = seen.element(int(call.args["element"])) if "element" in call.args else None
        if element is None:
            return Capability(False, "no UI Automation control at target")
        if element.ocr:
            return Capability(False, "OCR targets require a mouse click in the foreground")
        if element.type == "Document":
            return Capability(False, "focusing a document needs the foreground")
        if learned is not None and seen.active is not None and learned.is_foreground_only(seen.active.exe, element):
            return Capability(False, "learned as foreground-only for this app")
        if pattern := action_for(element, background=True):
            return Capability(True, f"supports UIA {pattern}", pattern)
        return Capability(False, f"{element.type} has no background UI Automation pattern")
    if tool == "write":
        element = seen.element(int(call.args["element"])) if "element" in call.args else None
        return can_write_in_background(
            element,
            seen.active,
            str(call.args.get("text", "")),
            str(call.args.get("mode", "replace")),
            learned=learned,
        )
    return Capability(False, f"{tool} needs the foreground")


class FocusGuard:
    """Checks the foreground window and focused control around a background step and restores stolen focus."""

    def capture(self, own_pids: frozenset[int] = frozenset()) -> windows.FocusState:
        """Read current foreground window, focus, caret, and cursor without activating anything."""
        return windows.capture_focus(own_pids)

    def restore_if_moved(
        self,
        before: windows.FocusState,
        target_hwnd: int,
        step_started: float,
        *,
        own_pids: frozenset[int] = frozenset(),
        popups: Sequence[int] = (),
        guard: Any = None,
    ) -> bool:
        """Restore focus to ``before`` if the background call moved it; return ``True`` if focus was restored."""
        if not before.hwnd:
            return False
        after = windows.capture_focus(own_pids)
        moved_fg = after.hwnd != before.hwnd
        moved_focus = (
            after.hwnd == before.hwnd
            and before.focus_hwnd != 0
            and after.focus_hwnd != 0
            and after.focus_hwnd != before.focus_hwnd
        )
        if not moved_fg and not moved_focus:
            return False
        # If the user themselves clicked a third, unrelated window during the step, do not yank them back.
        if moved_fg and guard is not None and hasattr(guard, "last_input_times"):
            _last_key, last_button, button_pt = guard.last_input_times()
            if (
                last_button > step_started
                and after.hwnd != target_hwnd
                and after.hwnd not in popups
                and windows.root_at(button_pt) == after.hwnd
            ):
                return False
        windows.restore_focus(before, own_pids)
        return True
