"""Recognises short everyday commands that need no model, such as "scroll down" or "open Paint".

Only a request that consists of nothing but the command counts; "scroll down and click Save" is planned as usual. The
result is an ordinary :class:`~openskydive.tools.Call`, so the same policy, guard and checks apply as for a planned one.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from openskydive.keys import UnknownKeyError, parse
from openskydive.state import Snapshot
from openskydive.tools import Call

_POLITE = re.compile(
    r"^(?:(?:please|now|ok|okay|hey|can you|could you|would you)\s+)+|\s+(?:please|now|for me|a bit|a little)$"
)
_SHORTCUTS = {
    "undo": "ctrl+z", "undo that": "ctrl+z", "undo it": "ctrl+z", "redo": "ctrl+y", "redo that": "ctrl+y",
    "copy": "ctrl+c", "copy that": "ctrl+c", "copy this": "ctrl+c", "select all": "ctrl+a",
    "select everything": "ctrl+a",
    "zoom in": "ctrl+plus", "zoom out": "ctrl+minus", "go back": "alt+left", "go forward": "alt+right",
    "page down": "pagedown", "page up": "pageup", "show the desktop": "win+d", "show desktop": "win+d",
}  # fmt: skip
_IN_BROWSER = {
    "new tab": "ctrl+t", "open a new tab": "ctrl+t", "next tab": "ctrl+tab", "refresh": "f5", "refresh the page": "f5",
    "reload": "f5", "reload the page": "f5",
}  # fmt: skip
_BROWSERS = frozenset({"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"})


def quick_call(request: str, seen: Snapshot, is_app: Callable[[str], bool]) -> tuple[Call, str] | None:
    """Return the one action that ``request`` asks for and what to say afterwards, or ``None`` to plan normally.

    Args:
        request: The user's words.
        seen: The current desktop.
        is_app: Tells whether a name is exactly that of an installed app.
    """
    text = re.sub(r"[.!?,]+", " ", request.casefold())
    text = " ".join(text.split())
    while (shorter := _POLITE.sub("", text)) != text:
        text = shorter
    if seen.active is not None:
        browsing = seen.active.exe.casefold() in _BROWSERS
        if keys := _SHORTCUTS.get(text) or (_IN_BROWSER.get(text) if browsing else None):
            return Call("press", {"keys": keys}), "Done."
        if found := re.fullmatch(r"scroll (?:all the way )?(?:to the )?(up|down|top|bottom)", text):
            direction = found[1]
            if "all the way" in text:
                direction = {"up": "top", "down": "bottom"}.get(direction, direction)
            return Call("scroll", {"direction": direction}), "Done."
        if found := re.fullmatch(r"(maximi[sz]e|minimi[sz]e)(?: it| this| the window| this window)?", text):
            number = next((i for i, w in enumerate(seen.windows, 1) if w.hwnd == seen.active.hwnd), None)
            if number:
                how = found[1].replace("ise", "ize")
                return Call("arrange_window", {"window": number, "how": how}), "Done."
        if (found := re.fullmatch(r"(?:press|hit) (.+)", text)) and _is_key(found[1]):
            return Call("press", {"keys": found[1]}), "Done."
    if found := re.fullmatch(r"(?:open|start|launch) (?:the )?(.+?)(?: app)?", text):
        name = found[1]
        # An app that is already open should come to the front instead of starting twice; the planner knows the windows.
        running = any(name in w.title.casefold() for w in seen.windows)
        if is_app(name) and not running:
            return Call("open_app", {"name": name}), f"{name[0].upper()}{name[1:]} is open."
    return None


def _is_key(text: str) -> bool:
    try:
        parse(text)
    except UnknownKeyError:
        return False
    return True
