"""The browser for jobs: :class:`~openskydive.jobs.world.Browser` on top of the hands that macros use.

:class:`JobDesk` is a :class:`~openskydive.webdesk.WebDesk`, so the guard, the scope, the wait for the user's hands and
every rule of :class:`~openskydive.policy.Policy` hold here as well. Three things differ from a macro, and only these:

* Code makes the addresses of a few known sites (Gmail, Google Calendar, Booking) from the user's request. Those, and
  pages of a site that the user has approved in this job, open without another question.
* A control is found by its exact name, which the job knows; that counts as picked. Sending and buying still ask.
* :meth:`JobDesk.send` asks one question that shows recipient and text instead of the bare 'Click "Send"?'.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import replace
from typing import Any
from urllib.parse import urlsplit

from openskydive import windows
from openskydive.browser_bridge import Bridge
from openskydive.desktop import NeedsFreshLookError, Outcome, _ForegroundDeclined
from openskydive.geometry import Rect
from openskydive.inputs import InputError
from openskydive.jobs.world import BrowserError, FormField, Link, View
from openskydive.keys import parse
from openskydive.pages import BROWSERS, Page
from openskydive.policy import Tier, Verdict
from openskydive.state import Element, Window, clean, words
from openskydive.tools import Call
from openskydive.uia import UiaError
from openskydive.webdesk import StepError, WebDesk, _need

log = logging.getLogger(__name__)

# Sites whose addresses the jobs build themselves. Nothing that a page says is ever put into such an address, except
# the title of a calendar entry, which goes into the user's own calendar.
KNOWN_HOSTS = frozenset({"mail.google.com", "calendar.google.com", "www.booking.com", "www.google.com"})
# How long a click may take to show something, and how long the page must then keep still.
CLICK_S = 8.0
MAX_ASKED = 700
_TEXT_FIELDS = frozenset({"Edit", "ComboBox", "Document"})
_FORM_PARTS = frozenset({"Edit", "ComboBox", "Document", "CheckBox", "RadioButton", "Spinner"})
_SEARCH = frozenset({"search", "find", "recherche", "rechercher", "suche", "buscar"})
# Rows and plain parts of a page react to the mouse; what accessibility offers for them often only selects.
_BY_MOUSE = frozenset({"DataItem", "ListItem", "TreeItem", "Custom", "Group"})
_MARKS = dict.fromkeys(map(ord, "\u200b\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069"))


@contextlib.contextmanager
def _in_words() -> Iterator[None]:
    """Turn what can go wrong with the hands into a :class:`BrowserError`; a stop by the user passes through."""
    try:
        yield
    except _ForegroundDeclined:
        raise BrowserError("you did not give me the screen") from None
    except (StepError, UiaError, InputError, NeedsFreshLookError) as exc:
        raise BrowserError(str(exc)) from exc


def _spelled(name: str) -> str:
    """Return a name as it is compared: without invisible direction marks, one space between words."""
    return " ".join(name.translate(_MARKS).split())


def _host(address: str) -> str:
    try:
        return (urlsplit(address).hostname or "").casefold()
    except ValueError:
        return ""


def find_control(controls: Sequence[Element], name: str, *, starts: bool = False) -> Element | None:
    """Return the one control with this name; ``None`` if there is none.

    A shortcut in brackets, as in Gmail's "Send (Ctrl-Enter)", is not part of the name.

    Raises:
        BrowserError: if several different controls have the name, so that nobody could say which one is meant.
    """
    wanted = _spelled(name)
    if not wanted:
        return None
    exact = [e for e in controls if _spelled(e.name) == wanted]
    bare = [e for e in controls if re.sub(r"\s*\([^()]*\)$", "", _spelled(e.name)) == wanted]
    begins = [e for e in controls if starts and _spelled(e.name).startswith(wanted)]
    found = exact or bare or begins
    # A row and the cell or link inside it often carry the same name and do the same; they overlap.
    first = found[0] if found else None
    if first is not None and any(_apart(first.rect, other.rect) for other in found[1:]):
        raise BrowserError(f'there are {len(found)} controls called "{clean(name, 60)}"')
    return first


def _apart(a: Rect, b: Rect) -> bool:
    return a.right <= b.left or b.right <= a.left or a.bottom <= b.top or b.bottom <= a.top


class JobDesk(WebDesk):
    """The user's browser as a job sees it. One instance serves one job."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Take the same parts as :class:`~openskydive.webdesk.WebDesk`."""
        super().__init__(*args, **kwargs)
        # Sites that the user has agreed to in this job.
        self._hosts: set[str] = set()
        # Texts from a page that the user allowed to be looked up, such as customers in a CRM.
        self._lookups: set[str] = set()
        self._checker: tuple[Callable[[], Bridge | None], Callable[[str], None]] | None = None

    def check_links_with(self, get: Callable[[], Bridge | None], tell: Callable[[str], None]) -> None:
        """Use the OpenSkyDive browser for :meth:`visit`, because only that one knows the status of a page.

        Everything else goes through the user's own browser, where they are signed in.
        """
        self._checker = (get, tell)

    # --- pages -------------------------------------------------------------------------------------------------------

    def open(self, address: str, *, source: str = "") -> View:
        """Open an address in a new tab; see :meth:`openskydive.jobs.world.Browser.open`."""
        with _in_words():
            host = _host(address)
            if source:
                self.allow_addresses(frozenset({address}), source)
            elif host in KNOWN_HOSTS or (host in self._hosts and not self._policy.origin):
                self._policy.allow_addresses(frozenset({address}))
            self.open_address(address)
            self._hosts.add(host)
            return self._look()

    def allow(self, addresses: Sequence[str], source: str) -> None:
        """Ask once whether addresses found in ``source`` may be opened."""
        with _in_words():
            self.allow_addresses(frozenset(addresses), source)

    def visit(self, address: str) -> View:
        """Open one address of a list, read it and close its tab again."""
        with _in_words():
            if self._checker is not None:
                self.use_bridge(*self._checker)
                self._checker = None
            before = self.open_tabs()
            try:
                self.open_address(address)
                values = self.page_values()
                links = () if self._on_page() is not None else self._links(self._front_browser())
                return View(values["page.title"], values["page.address"], values["page.text"], links)
            finally:
                # Fifty open tabs would slow the computer down.
                self.close_new_tabs(before)

    def view(self) -> View:
        """Read the page in front."""
        with _in_words():
            return self._look()

    def _look(self) -> View:
        window = self._front_browser()
        _need(self._approve(self._policy.read(window)))
        page = self._uia.page(window.hwnd)
        if page is None:
            raise StepError("there is no web page in front")
        controls, _ = self._uia.controls(window.hwnd)
        named = [(e.type, _spelled(e.name)) for e in controls if e.name.strip()]
        pieces = tuple(dict.fromkeys([*named, *((p.kind, _spelled(p.text)) for p in page.pieces)]))
        return View(page.title, self._uia.address(window.hwnd), page.raw, self._links(window), pieces)

    def _links(self, window: Window) -> tuple[Link, ...]:
        links, _ = self._uia.links(window.hwnd)
        return tuple(Link(_spelled(link.name), link.value) for link in links if link.value)

    def table(self) -> list[list[str]]:
        """Return the rows of the table on the page in front."""
        with _in_words():
            window = self._front_browser()
            _need(self._approve(self._policy.read(window)))
            found = self._uia.grid(window.hwnd)
        if found is None:
            return []
        rows: dict[int, dict[int, str]] = {}
        for row, column, text, _ in found[1]:
            rows.setdefault(row, {})[column] = text
        width = max(max(cells) for cells in rows.values()) + 1
        return [[rows[row].get(column, "") for column in range(width)] for row in sorted(rows)]

    def close_opened(self) -> None:
        """Close every tab that this job opened, and none of the user's."""
        with _in_words():
            self.close_new_tabs(frozenset())

    # --- controls ----------------------------------------------------------------------------------------------------

    def click(self, name: str, *, starts: bool = False) -> View:
        """Press the one control called ``name``; see :meth:`openskydive.jobs.world.Browser.click`."""
        with _in_words(), self._foreground_handoff():
            window = self._front_browser()
            element = self._called(window, name, starts=starts)
            _need(self._approve(self._policy.click(element, window, picked=True), element.rect))
            self._press_control(element, window)
            return self._look()

    def _called(self, window: Window, name: str, *, starts: bool = False) -> Element:
        controls, _ = self._uia.controls(window.hwnd)
        element = find_control(controls, name, starts=starts)
        if element is None:
            raise StepError(f'I found no "{clean(name, 60)}" on the page')
        self._uia.scroll_into_view(element)
        element = self._uia.live(element)
        self._ui.highlight(element.rect)
        return element

    def _press_control(self, chosen: Element, window: Window) -> None:
        """Press a control that was judged, and wait until the page has reacted and come to rest."""
        self._require_same_window(window)
        element = self._recheck(chosen)
        since = self._ready(window)
        before = (self._uia.address(window.hwnd), self._uia.page(window.hwnd))
        self._guard.check(since)
        if element.type in _BY_MOUSE or self._uia.activate(element) is None:
            self._click_at(element, window, "left", since)
        self._await_change(window, before)

    def _await_change(self, window: Window, before: tuple[str, Page | None]) -> None:
        # No change is no error here: every job reads the page afterwards and decides itself.
        deadline = time.perf_counter() + CLICK_S
        while time.perf_counter() < deadline:
            self._guard.check_running()
            time.sleep(0.25)
            with contextlib.suppress(UiaError):
                if (self._uia.address(window.hwnd), self._uia.page(window.hwnd)) != before:
                    self.settle()
                    return

    # --- forms -------------------------------------------------------------------------------------------------------

    def _form_window(self) -> Window:
        """Return the window in front, browser or not, if its form may be read."""
        window = self._active(self.observe("", beyond=False))
        _need(self._approve(self._policy.read(window)))
        return window

    def fields(self) -> list[FormField]:
        """Return the fields of the form in front; the content of a password field is never read."""
        with _in_words():
            controls, required = self._uia.controls(self._form_window().hwnd)
        found = []
        for element in controls:
            if element.type not in _FORM_PARTS or "ReadOnly" in element.patterns:
                continue
            value = (
                element.value if element.type in _TEXT_FIELDS else "chosen" if element.on or element.selected else ""
            )
            must = element.id in required or element.name.rstrip().endswith("*")
            found.append(FormField(_spelled(element.name), value, must, element.takes_text))
        return found

    def fill(self, name: str, text: str, *, approved: bool = False) -> None:
        """Write into the one field called ``name``; see :meth:`openskydive.jobs.world.Browser.fill`."""
        if approved:
            self._policy.allow_texts(frozenset({text}))
        with _in_words():
            self._write(self._form_window(), name, text)

    def _write(self, window: Window, name: str, text: str) -> None:
        seen = self.observe(name, beyond=False)
        if seen.active is None or seen.active.hwnd != window.hwnd:
            raise StepError("another window came to the front")
        controls, _ = self._uia.controls(window.hwnd)
        fields = [e for e in controls if e.takes_text and _spelled(e.name) == _spelled(name)]
        if len(fields) != 1:
            raise StepError(f'there are {len(fields)} text fields called "{clean(name, 60)}"')
        whole = replace(seen, elements=controls)
        outcome: Outcome = self.perform(
            Call("write", {"element": fields[0].id, "text": text, "mode": "replace"}), whole, name
        )  # noqa: E501
        if outcome.requires_review:
            raise StepError(outcome.text, fatal=True, requires_review=True)
        if outcome.status == "declined":
            _need(outcome)
        if outcome.status == "failed":
            raise StepError(outcome.text)

    def allow_lookups(self, texts: Sequence[str], source: str) -> None:
        """Ask once whether these texts, which come from ``source``, may be typed into a search field."""
        unsaid = [t for t in texts if not self._policy.user_dictated(t)]
        if not unsaid:
            return
        shown = "; ".join(clean(t, 40) for t in unsaid[:4]) + (
            f" and {len(unsaid) - 4} more" if len(unsaid) > 4 else ""
        )
        with _in_words():
            _need(
                self._approve(
                    Verdict(
                        Tier.ASK_STRICT,
                        "these texts come from a web page, not from you",
                        f'Look up {len(unsaid)} entries from "{clean(source, 80)}"? {shown}',
                    )
                )
            )
        self._policy.allow_texts(frozenset(unsaid))
        self._lookups |= {_spelled(t) for t in unsaid}

    def search(self, name: str, text: str) -> View:
        """Write into the search field called ``name`` and press Enter."""
        with _in_words(), self._foreground_handoff():
            window = self._front_browser()
            self._write(window, name, text)
            focused = self._uia.focused()
            if focused is None or not focused.takes_text or _spelled(focused.name) != _spelled(name):
                field = self._called(window, name)
                self._uia.focus(field)
                focused = self._uia.focused()
            if focused is None or _spelled(focused.name) != _spelled(name):
                raise StepError("the search field did not take the keyboard")
            verdict = self._policy.press(parse("enter"), focused, window)
            # The user agreed to look up this very text; Enter in a search field does nothing else with it.
            answered = _spelled(text) in self._lookups and bool(words(name) & _SEARCH) and not self._conditions(verdict)
            if verdict.tier is Tier.REFUSE or not answered:
                _need(self._approve(verdict, focused.rect))
            self._press_enter(focused, window)
            return self._look()

    def _press_enter(self, field: Element, window: Window) -> None:
        since = self._ready(window)
        self._require_same_window(window)
        now = self._uia.focused()
        if now is None or not now.same_as(field):
            # The question at the bar took the keyboard away.
            self._uia.focus(field)
            now = self._uia.focused()
        if now is None or not now.same_as(field):
            raise StepError("the text field did not take the keyboard")
        before = (self._uia.address(window.hwnd), self._uia.page(window.hwnd))
        self._inputs.press(parse("enter"), windows.foreground(self._own_pids), since)
        if window.exe.casefold() in BROWSERS:
            self._await_change(window, before)

    # --- what leaves this computer ------------------------------------------------------------------------------------

    def _conditions(self, verdict: Verdict) -> bool:
        """Return whether the owner put a condition on this kind of step; then their own words must be shown."""
        limits = self._policy.constraints
        return verdict.tier is not Tier.RUN and bool(limits.unresolved | limits.lifted)

    def send(self, control: str, question: str) -> bool:
        """Ask ``question`` strictly and press ``control`` only after a yes.

        The rules judge the control first: what they refuse is refused here too, and a condition that the owner put on
        sending is asked as well. The yes counts for this one press only.
        """
        with _in_words(), self._foreground_handoff():
            window = self._form_window()
            enter = control == "enter"
            element = self._uia.focused() if enter else self._called(window, control)
            if element is None or (enter and not element.takes_text):
                raise StepError("no text field has the keyboard")
            verdict = (
                self._policy.press(parse("enter"), element, window)
                if enter
                else self._policy.click(element, window, picked=True)
            )
            if verdict.tier is Tier.REFUSE:
                raise StepError(verdict.why)
            if self._conditions(verdict) and self._declined(verdict, element):
                return False
            own = Verdict(Tier.ASK_STRICT, "this leaves your computer", clean(question, MAX_ASKED))
            if self._declined(own, element):
                return False
            if enter:
                self._press_enter(element, window)
            else:
                self._press_control(element, window)
            return True

    def _declined(self, verdict: Verdict, element: Element) -> bool:
        stop = self._approve(verdict, element.rect)
        if stop is not None and stop.status != "declined":
            raise StepError(stop.text)
        return stop is not None
