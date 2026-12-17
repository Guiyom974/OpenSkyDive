"""Recognises short everyday commands that need no model, such as "scroll down", "click Save" or "open Paint".

Only a request that consists of nothing but the command counts; "scroll down and click Save" is planned as usual. The
result is an ordinary :class:`~openskydive.tools.Call`, so the same policy, guard and checks apply as for a planned one.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import NamedTuple

from openskydive.keys import UnknownKeyError, parse
from openskydive.recent import Recent
from openskydive.state import ACTIONABLE, Element, Snapshot, word_list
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
    "reload": "f5", "reload the page": "f5", "previous tab": "ctrl+shift+tab", "last tab": "ctrl+9",
    "close tab": "ctrl+w", "close the tab": "ctrl+w", "close this tab": "ctrl+w", "reopen tab": "ctrl+shift+t",
    "reopen the tab": "ctrl+shift+t", "reopen the last tab": "ctrl+shift+t", "reopen the closed tab": "ctrl+shift+t",
}  # fmt: skip
# In a browser these keys open bookmarks, page information or the source text instead.
_IN_EDITOR = {
    "bold": "ctrl+b", "make it bold": "ctrl+b", "make that bold": "ctrl+b", "make this bold": "ctrl+b",
    "italic": "ctrl+i", "make it italic": "ctrl+i", "make that italic": "ctrl+i", "make this italic": "ctrl+i",
    "underline": "ctrl+u", "underline it": "ctrl+u", "underline that": "ctrl+u", "underline this": "ctrl+u",
}  # fmt: skip
_BROWSERS = frozenset({"chrome.exe", "msedge.exe", "firefox.exe", "brave.exe"})

_AGAIN = frozenset({"again", "once more", "one more time", "do it again", "do that again", "repeat that", "repeat"})
_MORE = frozenset({"more", "a little more", "a bit more", "some more", "further", "keep going", "keep scrolling"})

_SHOW_NUMBERS = re.compile(r"(?:show(?: me)?(?: the| some)? numbers|number (?:the )?(?:buttons|controls|everything))")
_HIDE_NUMBERS = re.compile(r"(?:hide|remove|clear|take away)(?: the| those| these)? numbers")
_CLICK = re.compile(r"(?:(?P<kind>double|right) ?)?(?:click|tap|press|push|hit|choose|select)(?: on)? (?P<what>.+)")
_POINT = re.compile(r"(?:circle|highlight|point (?:to|at)|show me(?: where)?|where is) (?:the )?(?P<what>.+?)(?: is)?")
# What people call a control after its name, as in "click the Save button".
_CALLED = {
    "button": {"Button", "SplitButton"}, "link": {"Hyperlink"}, "tab": {"TabItem"}, "menu": {"MenuItem"},
    "checkbox": {"CheckBox"}, "box": {"CheckBox", "ComboBox", "Edit"}, "field": {"Edit", "ComboBox"},
}  # fmt: skip
_UNITS = dict(
    zip(
        "one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen "
        "eighteen nineteen".split(),
        range(1, 20),
        strict=True,
    )
)
_TENS = dict(zip("twenty thirty forty fifty sixty seventy eighty ninety".split(), range(20, 100, 10), strict=True))


class Quick(NamedTuple):
    """A command recognised without a model."""

    call: Call
    # What to say afterwards.
    message: str
    # Whether the planner may look for another way if this does not work.
    plan_if_failed: bool = True


def quick_call(
    request: str, seen: Snapshot, is_app: Callable[[str], bool], recent: Recent | None = None
) -> Quick | None:
    """Return the one action that ``request`` asks for and what to say afterwards, or ``None`` to plan normally.

    Args:
        request: The user's words.
        seen: The current desktop.
        is_app: Tells whether a name is exactly that of an installed app.
        recent: What the last few seconds left behind, for "again" and for numbers on the screen.
    """
    text = re.sub(r"[.!?,]+", " ", request.casefold())
    text = " ".join(text.split())
    while (shorter := _POLITE.sub("", text)) != text:
        text = shorter
    recent = recent or Recent()
    if seen.active is not None:
        for recognise in (_keys, _movement, _numbers):
            if found := recognise(text, seen, recent):
                return found
        if found := _label(text, seen, recent):
            return found
        # Only now, because a calculator really has a button "7".
        if recent.numbers_gone and (wanted := _CLICK.fullmatch(text)) and _number(wanted["what"]):
            return _explain("The numbers are gone.")
    if opening := re.fullmatch(r"(?:open|start|launch) (?:the )?(.+?)(?: app)?", text):
        name = opening[1]
        # An app that is already open should come to the front instead of starting twice; the planner knows the windows.
        running = any(name in w.title.casefold() for w in seen.windows)
        if is_app(name) and not running:
            return Quick(Call("open_app", {"name": name}), f"{name[0].upper()}{name[1:]} is open.")
    return None


def _keys(text: str, seen: Snapshot, recent: Recent) -> Quick | None:
    """Recognise shortcuts by what they do, keys by their names, and "again"."""
    assert seen.active is not None  # noqa: S101 - checked by the caller
    here = _IN_BROWSER if seen.active.exe.casefold() in _BROWSERS else _IN_EDITOR
    if keys := _SHORTCUTS.get(text) or here.get(text):
        return Quick(Call("press", {"keys": keys}), "Done.")
    last = recent.last()
    if last and (text in _AGAIN or (text in _MORE and _is_gradual(last))):
        # The planner does not know what came before, so it could only guess.
        return Quick(last, "Done.", plan_if_failed=False)
    pressed = re.fullmatch(r"(?:press|hit) (.+)", text)
    # While numbers are shown, "press 7" means the control with that number.
    if pressed and _is_key(pressed[1]) and not (recent.numbers_shown and _number(pressed[1])):
        return Quick(Call("press", {"keys": pressed[1]}), "Done.")
    return None


def _is_gradual(call: Call) -> bool:
    """Return whether "more" can mean this command; "more" after an undo would be anybody's guess."""
    return call.tool == "scroll" or call.args.get("keys") in {"ctrl+plus", "ctrl+minus", "pagedown", "pageup"}


def _movement(text: str, seen: Snapshot, _recent: Recent) -> Quick | None:
    """Recognise scrolling and changing the size of the window."""
    assert seen.active is not None  # noqa: S101 - checked by the caller
    if found := re.fullmatch(r"scroll (?:back )?(?:all the way )?(?:to the )?(up|down|top|bottom)", text):
        direction = found[1]
        if "all the way" in text:
            direction = {"up": "top", "down": "bottom"}.get(direction, direction)
        return Quick(Call("scroll", {"direction": direction}), "Done.")
    if found := re.fullmatch(r"(maximi[sz]e|minimi[sz]e)(?: it| this| the window| this window)?", text):
        number = next((i for i, w in enumerate(seen.windows, 1) if w.hwnd == seen.active.hwnd), None)
        if number:
            how = found[1].replace("ise", "ize")
            return Quick(Call("arrange_window", {"window": number, "how": how}), "Done.")
    return None


def _numbers(text: str, seen: Snapshot, recent: Recent) -> Quick | None:
    """Recognise everything about numbers on the screen. A number that is not there is never guessed at."""
    if _SHOW_NUMBERS.fullmatch(text):
        return Quick(Call("show_numbers", {}), 'Say "click" and a number.', plan_if_failed=False)
    if _HIDE_NUMBERS.fullmatch(text):
        return Quick(Call("clear_annotations", {}), "Done.")
    if not recent.numbers_shown:
        return None
    wanted = _CLICK.fullmatch(text)
    number = _number(wanted["what"] if wanted else text)
    if number is None:
        return None
    element = recent.numbered(number, seen)
    if element is None:
        return _explain(f"I cannot find number {number} any more, or it was never there.")
    recent.pick(element)
    return Quick(_click(element, wanted["kind"] if wanted else None), "Done.", plan_if_failed=False)


def _explain(what: str) -> Quick:
    return Quick(Call("fail", {"message": f'{what} Say "show numbers" for new ones.'}), "", plan_if_failed=False)


def _label(text: str, seen: Snapshot, recent: Recent) -> Quick | None:
    """Recognise a control that is called by its exact name, if only one is called that."""
    if (found := _CLICK.fullmatch(text)) and (element := _only_one(found["what"], seen)):
        recent.pick(element)
        return Quick(_click(element, found["kind"]), "Done.")
    if (found := _POINT.fullmatch(text)) and (element := _only_one(found["what"], seen)):
        name = element.name.strip()
        return Quick(Call("annotate", {"target": element.key(), "style": "circle", "label": name}), "Here it is.")
    return None


def _only_one(what: str, seen: Snapshot) -> Element | None:
    """Return the control that ``what`` names word for word, or ``None`` if there is none or more than one."""
    usable = [
        e
        for e in seen.reachable()
        if e.type in ACTIONABLE and e.type != "Document" and not e.offscreen and e.name.strip()
    ]
    for wanted in (what, what.removeprefix("the ")):
        words = word_list(wanted)
        fitting = [e for e in usable if _name_of(e) == words]
        if not fitting and len(words) > 1 and (kinds := _CALLED.get(words[-1])):
            fitting = [e for e in usable if e.type in kinds and _name_of(e) == words[:-1]]
        if fitting:
            return fitting[0] if len(fitting) == 1 else None
    return None


def _name_of(element: Element) -> list[str]:
    """Return the words of a name without the shortcut that apps add, as in "Save (Ctrl+S)"."""
    return word_list(re.sub(r"\s*\([^()]*\)\s*$|\t.*$", "", element.name) or element.name)


def _click(element: Element, kind: str | None) -> Call:
    return Call("click", {"element": element.id, "kind": kind or "left"})


def _number(text: str) -> int | None:
    """Read a number from 1 to 99 in digits or words, as in "number twenty-three"; ``None`` if it is anything else."""
    text = re.sub(r"^(?:the )?number ", "", text.strip())
    if re.fullmatch(r"\d{1,2}", text):
        return int(text) or None
    first, _, second = text.replace("-", " ").partition(" ")
    if first in _TENS:
        unit = _UNITS.get(second, 0)
        return _TENS[first] + unit if not second or 0 < unit < 10 else None
    return _UNITS.get(text)


def _is_key(text: str) -> bool:
    try:
        parse(text)
    except UnknownKeyError:
        return False
    return True
