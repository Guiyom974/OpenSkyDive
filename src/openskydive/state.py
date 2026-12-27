"""Plain descriptions of windows, elements and the whole desktop at one moment. No Windows calls.

Everything here that came from a window title or element is untrusted text. :func:`clean` is the only way it may reach
a model prompt, a confirmation or speech.
"""

from __future__ import annotations

import heapq
import re
import time
import unicodedata
from dataclasses import dataclass, field

from openskydive.geometry import Layout, Rect

MAX_NAME = 80
MAX_ELEMENTS = 60
# Names the planner has to write out itself are kept shorter, for speed.
MAX_KEY = 48
_SECRET_FIELD_NAME = re.compile(
    r"\b(?:password|passcode|passphrase|pin|api[_\s-]?key|security\s+key|secret|token|"
    r"mot\s+de\s+passe|mdp|cl[eé][_\s-]+api|jeton|code\s+confidentiel)\b",
    re.I,
)


# Every form needs an angle bracket, which is what clean() looks for first.
_CHAT_MARKER = re.compile(r"<\s*\|+|\|+\s*>|</?\s*(?:s|think|tool_call|im_start|im_end)\s*>", re.IGNORECASE)
_WORD_RE = re.compile(r"\w+")


def secret_name(name: str) -> bool:
    """Return whether an editable field's name marks it as holding a secret in English or French."""
    return bool(_SECRET_FIELD_NAME.search(name))


# Types a person acts on. Others are listed only when they carry text that answers a question (see rank()).
ACTIONABLE = frozenset(
    "Button CheckBox ComboBox Document Edit Hyperlink ListItem MenuItem RadioButton Slider Spinner SplitButton TabItem "
    "TreeItem DataItem".split()
)


def clean(text: str, limit: int = MAX_NAME) -> str:
    """Make untrusted screen text safe to place in a prompt or a message.

    Removes control, zero-width and direction-changing characters, breaks chat-template markers such as ``<|im_end|>``,
    folds whitespace, replaces double quotes (which delimit names in prompts) and shortens the result.
    """
    if not text:
        return ""
    # Fast path for long printable non-tag strings: split only enough words to cover ``limit`` chars (CR53).
    if text.isprintable():
        if "<" in text or ">" in text:
            text = _CHAT_MARKER.sub(" ", text)
        elif limit >= 4 and len(text) > limit * 2:
            maxsplit = limit // 2 + 2
            parts = text.split(None, maxsplit)
            if len(parts) > maxsplit:
                parts.pop()
            joined = " ".join(parts).replace('"', "'")
            return joined if len(joined) <= limit else joined[: limit - 3].rstrip() + "..."
    else:
        odd = {c for c in set(text) if not c.isprintable()}
        text = text.translate({ord(c): " " if c in "\r\n\t" else "" for c in odd if unicodedata.category(c)[0] == "C"})
        if "<" in text or ">" in text:
            text = _CHAT_MARKER.sub(" ", text)
    text = " ".join(text.split()).replace('"', "'")
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def show_breaks(text: str) -> str:
    """Write line breaks as ``\\n``, so a one-line description still tells a list from a sentence."""
    stripped = text.strip()
    if "\n" not in stripped and "\r" not in stripped:
        return stripped
    return stripped.replace("\r\n", r"\n").replace("\r", r"\n").replace("\n", r"\n")


@dataclass(frozen=True)
class Window:
    """A top-level window."""

    hwnd: int
    title: str
    exe: str
    pid: int
    rect: Rect
    class_name: str = ""
    minimized: bool = False
    maximized: bool = False
    # Windows does not let a normal process send input to a window that runs as administrator.
    elevated: bool = False


@dataclass(frozen=True)
class Element:
    """One control inside a window, as UI Automation reports it."""

    id: int
    type: str
    name: str
    rect: Rect
    hwnd: int
    value: str = ""
    runtime_id: tuple[int, ...] = ()
    on: bool | None = None
    selected: bool | None = None
    expanded: bool | None = None
    focused: bool = False
    password: bool = False
    multiline: bool = False
    in_popup: bool = False
    # Exists further up or down the page or list; it must be scrolled into view before use.
    offscreen: bool = False
    patterns: frozenset[str] = field(default_factory=frozenset)
    ocr: bool = False
    # Containing phrase on the OCR line so multi-word labels ("Mot de passe", "Don't save") stay whole.
    ocr_line: str = ""
    # The look at the screen that ``id`` belongs to; 0 if UI Automation cannot operate this element again. It says
    # nothing about the control itself, so two looks at an unchanged control still compare equal.
    observation_id: int = field(default=0, compare=False, repr=False)
    # The provider's own id of the control. Neither this nor ``runtime_id`` is unique on its own (Microsoft says so);
    # together with the window and the parent they identify a control well enough to rebind a plan to it (round 3, R09).
    automation_id: str = ""
    # Whether ``value`` is the whole supported value from the provider: unmodified and not cut at :data:`MAX_VALUE`.
    # A cut or Text-pattern read is only what fit on screen, so it cannot prove that a field was filled exactly.
    value_complete: bool = False
    # The parent control in the UIA control view: one bounded lookup while preparing eligibility, empty when the
    # provider gives none (round 3, R16).
    parent_identity: tuple[int, ...] = ()

    def label(self) -> str:
        """Return type and name, for example ``Button "Save"``."""
        return f'{self.type} "{clean(self.name)}"'

    def key(self) -> str:
        """Return how the planner refers to this element, spelled exactly as :meth:`line` starts."""
        return element_key(self.type, self.name, self.id, ocr=self.ocr)

    @property
    def takes_text(self) -> bool:
        """Whether text can be put into this element."""
        return (
            not self.ocr
            and self.type in {"Edit", "Document", "ComboBox", "Spinner"}
            and not self.password
            and not secret_name(self.name)
        )

    def line(self) -> str:
        """Describe the element in one line for the planner, including the state that matters for choosing."""
        parts = [self.key()]
        is_secret = self.password or (
            self.type in {"Edit", "Document", "ComboBox", "Spinner"} and secret_name(self.name)
        )
        if self.type in {"Edit", "Document", "ComboBox", "Slider", "Spinner", "DataItem"} and not is_secret:
            # Documents show a little more, because their content is usually what the request is about.
            parts.append(f'value="{clean(show_breaks(self.value), 300 if self.type == "Document" else MAX_NAME)}"')
        if self.on is not None:
            parts.append("on" if self.on else "off")
        if self.selected:
            parts.append("selected")
        if self.expanded:
            parts.append("expanded")
        if self.focused:
            parts.append("focused")
        if self.offscreen:
            parts.append("further down or up, can be used directly")
        if self.ocr:
            parts.append("seen (OCR)")
        return " ".join(parts)

    def same_as(self, other: Element) -> bool:
        """Return whether ``other`` is still the control that was chosen, judged by what a person would notice."""
        return (self.type, clean(self.name), self.hwnd, self.ocr) == (
            other.type,
            clean(other.name),
            other.hwnd,
            other.ocr,
        )


@dataclass(frozen=True)
class SecretRequest:
    """Identify the one field into which the physical owner may enter one secret (CR21)."""

    window: Window
    element: Element
    address: str = ""


@dataclass(frozen=True)
class Snapshot:
    """The desktop as the planner is told about it."""

    layout: Layout
    windows: tuple[Window, ...]
    active: Window | None
    elements: tuple[Element, ...]
    # How many elements exist in total; more than len(elements) when the list was cut.
    total: int = 0
    # Windows outside the scope (CR12) that lie in front of the active one; pictures mask them.
    covered: tuple[Rect, ...] = ()
    # All visible password field rectangles in the active window (captured before the 60-element planner cap).
    password_rects: tuple[Rect, ...] = ()
    # Monotonic timestamp when this snapshot was taken, for frame-age checks before coordinate actions (CR52).
    taken_at: float = field(default_factory=time.monotonic, compare=False)
    _reachable_cache: tuple[Element, ...] | None = field(default=None, init=False, compare=False, repr=False)
    _sig_cache: int | None = field(default=None, init=False, compare=False, repr=False)

    def element(self, number: int) -> Element | None:
        """Return the listed element with this number."""
        return next((e for e in self.elements if e.id == number), None)

    @property
    def focused(self) -> Element | None:
        """The element that has the keyboard, if it is known."""
        return next((e for e in self.elements if e.focused), None)

    def screen_name(self, window: Window) -> str:
        """Return the name of the monitor showing most of ``window``."""
        monitor = self.layout.monitor_of(window.rect)
        return self.layout.name_of(monitor) if monitor else "no screen"

    def window_lines(self) -> list[str]:
        """Describe the open windows for the planner; the active one carries a star."""
        return [
            f'w{i}{"*" if self.active and w.hwnd == self.active.hwnd else ""} "{clean(w.title)}" '
            + ("minimized" if w.minimized else f"on {self.screen_name(w)}")
            for i, w in enumerate(self.windows, 1)
        ]

    def reachable(self) -> tuple[Element, ...]:
        """Return the elements that can be used now: while a menu is open, only its entries."""
        cached = self._reachable_cache
        if cached is not None:
            return cached
        menu = tuple(e for e in self.elements if e.in_popup)
        result = menu if any(e.type == "MenuItem" for e in menu) else self.elements
        object.__setattr__(self, "_reachable_cache", result)
        return result

    def window_keys(self) -> dict[str, int]:
        """Map how the planner refers to each window to its number."""
        return {window_key(w.title, i): i for i, w in enumerate(self.windows, 1)}

    def element_lines(self) -> list[str]:
        """Describe the listed elements for the planner."""
        shown = self.reachable()
        lines = [e.line() for e in shown]
        if shown != self.elements:
            lines.append("(a menu is open and covers the rest; press esc to close it)")
        elif self.total > len(self.elements):
            lines.append(f"({len(self.elements)} of {self.total} elements shown; scroll for others)")
        return lines

    def signature(self) -> int:
        """Return a number that changes when something a person would notice changes."""
        cached = self._sig_cache
        if cached is not None:
            return cached
        sig = hash(
            (
                self.active.hwnd if self.active else 0,
                tuple((w.hwnd, w.title, w.rect, w.minimized) for w in self.windows),
                tuple(
                    (e.type, e.name, e.value, e.on, e.selected, e.expanded, e.rect)
                    for e in self.elements
                    if not e.offscreen
                ),
            )
        )
        object.__setattr__(self, "_sig_cache", sig)
        return sig


def element_key(kind: str, name: str, number: int, *, ocr: bool = False) -> str:
    """Return how the planner refers to an element, for example ``Button "Save" [12]`` or ``Text "Export" [o12]``."""
    tag = f"o{number}" if ocr else str(number)
    return f'{kind} "{clean(name, MAX_KEY)}" [{tag}]'


def window_key(title: str, number: int) -> str:
    """Return how the planner refers to a window: app first, because a long title would be cut before its app."""
    rest, dash, app = clean(title, 200).replace("—", "-").rpartition(" - ")
    return f"{clean(app, 24)}: {clean(rest, 24)} [{number}]" if dash else f"{clean(title, MAX_KEY)} [{number}]"


# Speech delivers numbers as words, while labels show digits. "One" is left out: it mostly stands for a thing
# ("that one"), and taking it for a 1 would count controls as named that the user did not mean.
_NUMBERS = {
    "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7",
    "eight": "8", "nine": "9", "ten": "10", "eleven": "11", "twelve": "12",
}  # fmt: skip


def words(text: str) -> set[str]:
    """Split ``text`` into lower-case words for matching, with small numbers as digits."""
    return set(word_list(text))


def word_list(text: str) -> list[str]:
    """Like :func:`words`, but in order and with repetitions, to compare whole names."""
    return [_NUMBERS.get(word, word) for word in _WORD_RE.findall(text.casefold())]


# Words of a request that say nothing about which control is meant.
_COMMON = frozenset(
    "the and for with that this from into then add put set open close click press push tap select choose type write "
    "enter make turn switch move scroll show tell what does say please all one its his her their you can".split()
)


def missing_goal_words(goal: str, visible: list[Element]) -> set[str]:
    """Return meaningful words of ``goal`` absent from every control in ``visible`` (CR54)."""
    missing = {w for w in words(goal) if len(w) > 2 or w.isdigit()} - _COMMON
    if not missing:
        return missing
    for element in visible:
        if not element.name:
            continue
        missing -= words(element.name)
        if not missing:
            break
    return missing


def unseen(goal: str, visible: list[Element], hidden: list[Element], limit: int = 5) -> list[Element]:
    """Pick controls scrolled out of view whose names carry words of ``goal`` that nothing visible carries."""
    missing = missing_goal_words(goal, visible)
    if not missing or not hidden:
        return []
    scored = [(len(missing & words(e.name)) / (1 + len(words(e.name))), i) for i, e in enumerate(hidden)]
    best = sorted((item for item in scored if item[0] > 0), key=lambda item: (-item[0], item[1]))[:limit]
    return [hidden[i] for _, i in best]


def rank(elements: list[Element], goal: str, limit: int = MAX_ELEMENTS) -> list[Element]:
    """Pick the elements worth showing and number them in reading order.

    The planner cannot choose what it does not see, so whatever the goal mentions, the focused element and everything
    in an open menu or dialog always come before the rest.
    """
    if len(elements) <= limit:
        return list(elements)
    wanted = {w for w in words(goal) if len(w) > 2 or w.isdigit()}
    # Substring prefilter skips regex tokenization for the ~95% of controls that contain no goal token (CR53).
    prefilter = tuple(wanted | {word for word, digit in _NUMBERS.items() if digit in wanted})
    text_kinds = {"Edit", "Document"}
    actionable = ACTIONABLE

    def key(idx: int) -> tuple[int, int]:
        element = elements[idx]
        points = (8 if element.in_popup else 0) + (8 if element.focused else 0)
        name = element.name
        if name:
            points += 1
            if prefilter:
                low = name.casefold()
                if any(tok in low for tok in prefilter):
                    points += 5 * len(wanted & {_NUMBERS.get(w, w) for w in _WORD_RE.findall(low)})
        if element.type in actionable:
            points += 2
        if element.type in text_kinds:
            points += 3
        return (-points, idx)

    if len(elements) > limit * 2:
        chosen = heapq.nsmallest(limit, range(len(elements)), key=key)
    else:
        chosen = sorted(range(len(elements)), key=key)[:limit]
    chosen.sort()
    return [elements[i] for i in chosen]
