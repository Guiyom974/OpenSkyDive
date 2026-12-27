"""The browser for macros: open pages, click the first result, read a Google Sheet and write into its cells.

Everything goes through the same policy, guard and confirmations as any other action (:class:`WebDesk` is a
:class:`~openskydive.desktop.Desktop`). Nothing is taken for granted: a cell is written only after the editor has shown
its name and its old content, and only tabs that were opened here are closed.

With the browser bridge on (CR9, :meth:`WebDesk.use_bridge`), pages are opened, read and their links clicked through
the OpenSkyDive browser instead: it knows the HTTP status, the real page structure and when a page has loaded. The
same policy judges each click. When that browser is closed, the steps go on through UI Automation and the user is told.
"""

from __future__ import annotations

import contextlib
import logging
import re
import time
from collections.abc import Callable
from typing import Any

from openskydive import screens, windows
from openskydive.browser_bridge import ERROR_PAGES, Bridge, BridgeError, BridgeGone, Visit, pick_link
from openskydive.desktop import NO_ANSWER, PAGE_LOAD_S, Desktop, Outcome, _ForegroundDeclined, why_not_open
from openskydive.errands import Mail
from openskydive.geometry import Rect
from openskydive.keys import parse
from openskydive.pages import (
    BROWSERS,
    Page,
    asks_for_human,
    first_result,
    page_problem,
    wants_sign_in,
)
from openskydive.sheets import Cell, SheetRef, Table, find_sheet, table_from_grid
from openskydive.state import Element, Window, clean, word_list
from openskydive.tools import Call
from openskydive.uia import UiaError

log = logging.getLogger(__name__)

CELL_S, LINK_S = 4.0, 12.0
# How long a page may keep changing before it is used as it is; some never come to rest.
STILL_S = 8.0
# Gmail shows "Draft saved" a few seconds after a mail was opened; English and French, as the app understands them.
DRAFT_SAVED_S = 12.0
DRAFT_SAVED = ("draft saved", "brouillon enregistré")
SHEETS_TITLE = re.compile(r"\s+-\s+Google (?:Drive|Sheets)\b.*$")


class StepError(RuntimeError):
    """A step of a macro did not work. ``fatal`` means that going on with the next row makes no sense."""

    def __init__(self, text: str, *, fatal: bool = False, requires_review: bool = False) -> None:
        """Keep the reason, which the user will hear."""
        super().__init__(text)
        self.fatal = fatal or requires_review
        self.requires_review = requires_review


def _need(stop: Outcome | None) -> None:
    """Turn a refusal by the policy or the user into an error."""
    if stop is not None:
        declined = stop.status == "declined"
        no = "nobody answered the question" if stop.text == NO_ANSWER else "you did not agree"
        raise StepError(no if declined else stop.text, fatal=declined)


class WebDesk(Desktop):
    """Hands for the steps of a macro. One instance serves one run."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Take the same parts as :class:`Desktop`."""
        super().__init__(*args, **kwargs)
        # The editor tab for each sheet, kept open between rows: the window and the identity of the tab.
        self._editors: dict[SheetRef, tuple[int, tuple[int, ...]]] = {}
        # The tabs that were opened here. A tab that the user opens meanwhile is not among them.
        self._own_tabs: set[tuple[int, ...]] = set()
        # The browser bridge (CR9): how to get it, the bridge once started, its tabs opened here, and the current one.
        self._get_bridge: Callable[[], Bridge | None] | None = None
        self._bridge: Bridge | None = None
        self._bridge_tabs: set[str] = set()
        self._page_tab = ""
        self._tell: Callable[[str], None] = log.info

    # --- browser bridge ----------------------------------------------------------------------------------------------

    def use_bridge(self, get: Callable[[], Bridge | None], tell: Callable[[str], None]) -> None:
        """Let web steps go through the OpenSkyDive browser. ``get`` is called once, at the first page to open."""
        self._get_bridge, self._tell = get, tell

    def _bridge_now(self) -> Bridge | None:
        if self._get_bridge is not None:
            get, self._get_bridge = self._get_bridge, None
            self._bridge = get()
        return self._bridge if self._bridge is not None and self._bridge.alive else None

    def _lose_bridge(self) -> None:
        """Go on without the bridge after its browser was closed, and say so."""
        self._bridge, self._bridge_tabs, self._page_tab = None, set(), ""
        self._tell("The OpenSkyDive browser was closed, so I go on in the normal browser")

    def _on_page(self) -> Bridge | None:
        """Return the bridge if the page that the macro works on is one of its tabs."""
        bridge = self._bridge
        return bridge if bridge is not None and bridge.alive and self._page_tab else None

    def _bridge_window(self, bridge: Bridge) -> Window:
        """Return the window of the OpenSkyDive browser, brought to the front for the steps that use the screen.

        Raises:
            StepError: if it has no window that can be seen.
        """
        found = [w for w in windows.list_windows(self._own_pids) if w.pid == bridge.pid and not w.minimized]
        if not found:
            raise StepError("the OpenSkyDive browser has no window on the screen")
        if self._background:
            self._ensure_foreground()
        windows.focus(found[0].hwnd)
        self._into_scope(found[0].hwnd, screens.read_layout())
        return windows.describe(found[0].hwnd)

    def _check_visit(self, bridge: Bridge, visit: Visit) -> None:
        if visit.url.startswith(ERROR_PAGES):
            raise StepError("the page did not load")
        if visit.status is not None and visit.status >= 400:
            raise StepError(f"the page returned {visit.status}")
        if asks_for_human(visit.title, bridge.text(visit.context)):
            raise StepError("the site wants proof that you are a person; please do that yourself", fatal=True)

    def _open_through(self, bridge: Bridge, url: str) -> str:
        visit = bridge.open(url, self._guard.check_running)
        self._bridge_tabs.add(visit.context)
        self._page_tab = visit.context
        self._bridge_window(bridge)
        self._check_visit(bridge, visit)
        return clean(visit.title)

    def _click_through(self, bridge: Bridge, name: str) -> str:
        context = self._page_tab
        link = pick_link(bridge.links(context), name, bridge.address(context))
        if link is None:
            raise StepError(f'there is no link "{clean(name, 60)}"' if name else "there is no result link on the page")
        window = self._bridge_window(bridge)
        # The policy judges the real link: its name and where it goes, in the browser window it is in.
        element = Element(0, "Hyperlink", link.name, Rect(0, 0, 0, 0), window.hwnd, value=link.href)
        _need(self._approve(self._policy.click(element, window, picked=bool(name))))
        self._wait_until_idle()
        visit = bridge.click(context, link, self._guard.check_running)
        if visit.context != context:
            self._bridge_tabs.add(visit.context)
            self._page_tab = visit.context
        self._check_visit(bridge, visit)
        return clean(link.name)

    # --- tabs --------------------------------------------------------------------------------------------------------

    def open_tabs(self) -> frozenset[tuple[int, ...]]:
        """Return the identities of all browser tabs, to find out later which ones are new."""
        return frozenset(tab.number for _, tabs in self._all_tabs() for tab in tabs)

    def _all_tabs(self) -> list[tuple[int, list[Any]]]:
        layout = screens.read_layout() if self._scope is not None else None
        found = []
        for window in windows.list_windows(self._own_pids):
            if window.exe.casefold() not in BROWSERS or window.minimized:
                continue
            if self._policy.is_sensitive(window):
                continue
            if self._scope is not None and layout is not None and not self._scope.holds(window, layout):
                continue
            with contextlib.suppress(UiaError):
                found.append((window.hwnd, self._uia.tabs(window.hwnd)))
        return found

    def close_new_tabs(self, before: frozenset[tuple[int, ...]]) -> None:
        """Close the tabs that were opened here since ``before``, except the editor of a sheet.

        Ctrl+W goes out only while a new tab is in front, so that no tab of the user's can be closed. Tabs of the
        OpenSkyDive browser are closed through the bridge.
        """
        if self._bridge is not None:
            for context in self._bridge_tabs:
                with contextlib.suppress(BridgeError):
                    self._bridge.close(context)
            self._bridge_tabs, self._page_tab = set(), ""
        keep = before | {number for _, number in self._editors.values()}
        try:
            with self._foreground_handoff():
                for hwnd, tabs in self._all_tabs():
                    for tab in tabs:
                        if tab.number not in self._own_tabs - keep or not self._uia.select_tab(hwnd, tab.number):
                            continue
                        since = self._ready(windows.describe(hwnd))
                        front = self._soon(lambda h=hwnd, n=tab.number: self._is_front(h, n) or None)  # type: ignore[misc]
                        if front:
                            self._inputs.press(parse("ctrl+w"), windows.foreground(self._own_pids), since)
                            time.sleep(0.2)
        except _ForegroundDeclined:
            log.info("tabs stayed open: the user did not give the screen")

    def close_editors(self) -> None:
        """Close the editor tabs at the end of a run. Call it only after the sheet has shown what was written."""
        editors = frozenset(number for _, number in self._editors.values())
        self._editors.clear()
        self.close_new_tabs(frozenset(self._own_tabs) - editors)

    def _is_front(self, hwnd: int, number: tuple[int, ...]) -> bool:
        return any(tab.selected and tab.number == number for tab in self._uia.tabs(hwnd))

    def _open_tab(self, url: str, look: Any) -> tuple[Any, Window]:
        """Open ``url`` and wait until ``look`` finds what it needs in a tab that was not there before.

        Raises:
            StepError: if the page does not open, or a scope to another program forbids opening it (CR12).
        """
        _need(self._opening_refused())
        if self._background:
            self._ensure_foreground()
        before = self.open_tabs()

        def in_new_tab(window: Window) -> Any:
            front = [tab for tab in self._uia.tabs(window.hwnd) if tab.selected]
            # Without any tabs to see, such as in full screen, the content alone has to decide.
            if front and all(tab.number in before for tab in front):
                return None
            self._own_tabs |= {tab.number for tab in front}
            return look(window)

        found, window = self._open_page(url, in_new_tab)
        if found is None or window is None:
            signing = window is not None and wants_sign_in(window.title)
            raise StepError(why_not_open("the page", window), fatal=window is None or signing)
        return found, window

    # --- pages -------------------------------------------------------------------------------------------------------

    def allow_addresses(self, addresses: frozenset[str], source: str) -> None:
        """Ask once for all addresses that a run will open.

        Raises:
            StepError: if the user does not agree.
        """
        _need(self._approve(self._policy.open_many(addresses, source)))
        self._policy.allow_addresses(addresses)

    def allow_typing(self, mapping: str, rows: int, source: str, texts: frozenset[str]) -> None:
        """Ask once whether the mapped cells of a sheet may be typed into a form (CR4), and allow exactly those texts.

        Raises:
            StepError: if the user does not agree.
        """
        _need(self._approve(self._policy.fill_many(mapping, rows, source)))
        self._policy.allow_texts(texts)

    def draft_row_mail(self, mail: Mail, address: str) -> None:
        """Put a mail into Gmail as a draft and wait until Gmail says that it saved it; it is never sent (CR4).

        Raises:
            StepError: if Gmail did not open the draft or did not save it.
        """
        outcome = self.draft_mail(mail, "", address)
        if outcome.status != "ok":
            raise StepError(outcome.text)
        deadline = time.perf_counter() + DRAFT_SAVED_S
        while time.perf_counter() < deadline:
            self._guard.check_running()
            text = self.page_values()["page.text"].casefold()
            if any(sign in text for sign in DRAFT_SAVED):
                return
            time.sleep(0.5)
        raise StepError("Gmail did not say that it saved the draft; it is still open")

    def open_address(self, url: str) -> str:
        """Open a page, wait until it is there and still, and return its title.

        Raises:
            StepError: if it does not load, or a scope to another program forbids opening it (CR12).
        """
        _need(self._opening_refused() or self._approve(self._policy.open_url(url)))
        try:
            with self._foreground_handoff():
                if self._background:
                    self._ensure_foreground()
                if (bridge := self._bridge_now()) is not None:
                    try:
                        return self._open_through(bridge, url)
                    except BridgeGone:
                        self._lose_bridge()
                    except BridgeError as exc:
                        raise StepError(str(exc)) from exc
                self._page_tab = ""
                looks: list[Page] = []
                started = time.perf_counter()

                def loaded(window: Window) -> Page | None:
                    page = self._uia.page(window.hwnd)
                    if page is None or not self._uia.address(window.hwnd).startswith(("https://", "http://")):
                        return None
                    looks.append(page)
                    still = len(looks) > 1 and looks[-1] == looks[-2] and bool(page.raw.strip() or page.pieces)
                    return page if still or time.perf_counter() - started > STILL_S else None

                page, window = self._open_tab(url, loaded)
                self._check_page(page, window)
                return clean(page.title)
        except _ForegroundDeclined:
            raise StepError("you did not agree", fatal=True) from None

    def _check_page(self, page: Page, window: Window) -> None:
        links, _ = self._uia.links(window.hwnd)
        if problem := page_problem(page.raw, [link.value for link in links]):
            raise StepError(problem)
        if asks_for_human(page.title, page.raw):
            raise StepError("the site wants proof that you are a person; please do that yourself", fatal=True)

    def page_values(self) -> dict[str, str]:
        """Return title, address and text of the page in front, for conditions and for noting them in a sheet.

        Raises:
            StepError: if there is no page or it may not be read.
        """
        if (bridge := self._on_page()) is not None:
            try:
                with self._foreground_handoff():
                    window = self._bridge_window(bridge)
                    _need(self._approve(self._policy.read(window)))
                    tab = self._page_tab
                    return {
                        "page.title": bridge.title(tab),
                        "page.address": bridge.address(tab),
                        "page.text": bridge.text(tab),
                    }
            except _ForegroundDeclined:
                raise StepError("you did not agree", fatal=True) from None
            except BridgeGone:
                self._lose_bridge()
            except BridgeError as exc:
                raise StepError(str(exc)) from exc
        window = self._front_browser()
        _need(self._approve(self._policy.read(window)))
        page = self._uia.page(window.hwnd)
        if page is None:
            raise StepError("there is no web page in front")
        return {"page.title": page.title, "page.address": self._uia.address(window.hwnd), "page.text": page.raw}

    def settle(self) -> None:
        """Wait until the page in front has stopped changing, or for :data:`STILL_S` at most."""
        if (bridge := self._on_page()) is not None:
            try:
                bridge.settle(self._page_tab, self._guard.check_running)
                return
            except BridgeGone:
                self._lose_bridge()
            except BridgeError as exc:
                raise StepError(str(exc)) from exc
        window = self._front_browser()
        deadline = time.perf_counter() + STILL_S
        last: Page | None = None
        while time.perf_counter() < deadline:
            self._guard.check_running()
            time.sleep(0.4)
            with contextlib.suppress(UiaError):
                now = self._uia.page(window.hwnd)
                if now is not None and now == last:
                    return
                last = now

    def wait_for(self, text: str) -> None:
        """Wait until the window in front says ``text``.

        Raises:
            StepError: if it does not within :data:`~openskydive.desktop.PAGE_LOAD_S` seconds.
        """
        window = self._active(self.observe("", beyond=False))
        _need(self._approve(self._policy.read(window)))
        wanted = word_list(text)
        deadline = time.perf_counter() + PAGE_LOAD_S
        while time.perf_counter() < deadline:
            self._guard.check_running()
            with contextlib.suppress(UiaError):
                said = word_list(self._uia.text(window.hwnd))
                if any(said[i : i + len(wanted)] == wanted for i in range(len(said) - len(wanted) + 1)):
                    return
            time.sleep(0.4)
        raise StepError(f'"{clean(text, 60)}" did not appear')

    def click_result(self, name: str = "") -> str:
        """Click the link called ``name``, or the first result, and return the name of the link.

        Raises:
            StepError: if there is none, if it may not be clicked, or if nothing opens.
        """
        if (bridge := self._on_page()) is not None:
            try:
                with self._foreground_handoff():
                    return self._click_through(bridge, name)
            except _ForegroundDeclined:
                raise StepError("you did not agree", fatal=True) from None
            except BridgeGone:
                self._lose_bridge()
            except BridgeError as exc:
                raise StepError(str(exc)) from exc
        window = self._front_browser()
        _need(self._approve(self._policy.read(window)))
        address = self._uia.address(window.hwnd)
        links, areas = self._uia.links(window.hwnd)
        if problem := page_problem("", [link.value for link in links]):
            raise StepError(problem)
        link = _called(name, links) if name else first_result(links, areas, address)
        if link is None:
            raise StepError(f'there is no link "{clean(name, 60)}"' if name else "there is no result link on the page")
        self._uia.scroll_into_view(link)
        self._ui.highlight(self._uia.live(link).rect)
        _need(self._approve(self._policy.click(link, window, picked=bool(name)), link.rect))
        try:
            with self._foreground_handoff():
                self._ready(window)
                before = (address, self._front_tab(window))
                if self._uia.activate(link) is None:
                    raise StepError("the link cannot be clicked")
                deadline = time.perf_counter() + LINK_S
                while time.perf_counter() < deadline:
                    self._guard.check_running()
                    time.sleep(0.25)
                    with contextlib.suppress(UiaError):
                        now = (self._uia.address(window.hwnd), self._front_tab(window))
                        if now != before and now[0].startswith(("https://", "http://")):
                            if now[1] != before[1]:
                                self._own_tabs.add(now[1])
                            self.settle()
                            if (page := self._uia.page(window.hwnd)) is not None:
                                self._check_page(page, window)
                            return clean(link.name)
                raise StepError(f'nothing opened after clicking "{clean(link.name, 60)}"')
        except _ForegroundDeclined:
            raise StepError("you did not agree", fatal=True) from None

    def _front_tab(self, window: Window) -> tuple[int, ...]:
        return next((tab.number for tab in self._uia.tabs(window.hwnd) if tab.selected), ())

    def _front_browser(self) -> Window:
        window = self._active(self.observe("", beyond=False))
        if window.exe.casefold() not in BROWSERS:
            raise StepError("there is no web page in front")
        return window

    def front_address(self) -> str:
        """Return the address of the page in front; empty if the window in front is no browser."""
        window = self.observe("", beyond=False).active
        if window is None or window.exe.casefold() not in BROWSERS or self._policy.is_sensitive(window):
            return ""
        return self._uia.address(window.hwnd)

    def sheet_called(self, title: str) -> SheetRef | None:
        """Find a sheet by the title of its open tab, bring it to the front and return it."""
        wanted = word_list(title)
        fitting = [
            (hwnd, tab.number)
            for hwnd, tabs in self._all_tabs()
            for tab in tabs
            if wanted and word_list(SHEETS_TITLE.sub("", tab.title)) == wanted and SHEETS_TITLE.search(tab.title)
        ]
        if len(fitting) != 1:
            return None
        try:
            with self._foreground_handoff():
                if self._background:
                    self._ensure_foreground()
                if not self._uia.select_tab(*fitting[0]):
                    return None
                windows.focus(fitting[0][0])
                return self._soon(lambda: find_sheet(self._uia.address(fitting[0][0])))
        except _ForegroundDeclined:
            raise StepError("you did not agree", fatal=True) from None

    def write_field(self, name: str, text: str, mode: str) -> bool:
        """Write into the one field called ``name``; return ``False`` if it takes the planner to find it.

        Raises:
            StepError: if the field did not take the text.
        """
        seen = self.observe(name)
        fields = [e for e in seen.elements if e.takes_text and word_list(e.name) == word_list(name)]
        if len(fields) != 1:
            return False
        outcome = self.perform(Call("write", {"element": fields[0].id, "text": text, "mode": mode}), seen, name)
        if outcome.requires_review:
            raise StepError(outcome.text, fatal=True, requires_review=True)
        if outcome.status == "declined":
            _need(outcome)
        if outcome.status == "failed":
            raise StepError(outcome.text)
        return True

    # --- sheets ------------------------------------------------------------------------------------------------------

    def read_sheet(self, ref: SheetRef) -> Table:
        """Read a sheet from Google's HTML view, in a tab that is closed again.

        Raises:
            StepError: if it cannot be read, for example because the browser is not signed in.
        """
        _need(self._opening_refused())
        looks: list[Any] = []

        def complete(window: Window) -> Table | None:
            found = self._uia.grid(window.hwnd)
            if found is None:
                return None
            looks.append(found)
            if len(looks) < 2 or looks[-1] != looks[-2]:
                return None
            return table_from_grid(SHEETS_TITLE.sub("", found[0]), found[1])

        try:
            with self._foreground_handoff():
                if self._background:
                    self._ensure_foreground()
                before = self.open_tabs()
                try:
                    table, _ = self._open_tab(ref.table_address, complete)
                except StepError as exc:
                    hint = "I cannot read that sheet. Is the address right, and is the browser signed in to Google?"
                    raise StepError(hint, fatal=True) from exc
                finally:
                    self.close_new_tabs(before)
        except _ForegroundDeclined:
            raise StepError("you did not agree", fatal=True) from None
        return table

    def write_cell(
        self, ref: SheetRef, table: Table, row: int, letter: str, text: str, *, column: str, counted: bool
    ) -> None:
        """Write ``text`` into one cell, after making sure that the row is still the one that was read.

        Raises:
            StepError: if the sheet has changed, may not be edited, or did not take the text.
        """
        _need(self._approve(self._policy.fill_cell(text, column, counted)))
        try:
            with self._foreground_handoff():
                if self._background:
                    self._ensure_foreground()
                window = self._show_editor(ref, f"{letter}{row}")
                if mark := _mark_of(table, row, letter):
                    shown = self._open_cell(window, ref, f"{mark}{row}")
                    self._press("esc", window)
                    if not shown.startswith("=") and _squeeze(shown) != _squeeze(table.cell(row, mark).text):
                        raise StepError("the sheet was changed meanwhile, so I stopped writing into it", fatal=True)
                cell = f"{letter}{row}"
                old = self._open_cell(window, ref, cell)
                if old.strip() and not table.cell(row, letter).text.strip():
                    self._press("esc", window)
                    raise StepError(f"somebody has filled in {cell} meanwhile, so I left it", fatal=True)
                # A leading sign would make a formula of the text.
                typed = f"'{text}" if text[:1] in {"=", "+", "-", "@"} else text
                self._press("ctrl+a", window)
                if typed:
                    self._inputs.type_text(typed, windows.foreground(self._own_pids), self._ready(window))
                else:
                    self._press("delete", window)
                if not self._soon(lambda: self._holds(cell, typed) or None):
                    # Sheets completes a beginning that other cells have; Delete removes what it has added.
                    self._press("delete", window)
                    if not self._soon(lambda: self._holds(cell, typed) or None):
                        self._press("esc", window)
                        raise StepError(f"{cell} did not take the text")
                self._press("enter", window)
                time.sleep(0.2)
                # The next write into this row must not take this change for somebody else's.
                table.cells.setdefault(row, {})[letter] = Cell(text)
        except _ForegroundDeclined:
            raise StepError("you did not agree", fatal=True) from None

    def _press(self, keys: str, window: Window) -> None:
        self._inputs.press(parse(keys), windows.foreground(self._own_pids), self._ready(window))

    def _show_editor(self, ref: SheetRef, cell: str) -> Window:
        """Bring the editor of the sheet to the front, in a tab of its own that stays open."""
        known = self._editors.get(ref)
        if known and windows.exists(known[0]) and self._uia.select_tab(*known):
            window = windows.describe(known[0])
            self._ready(window)
            return window

        def editing(window: Window) -> bool | None:
            return find_sheet(self._uia.address(window.hwnd)) == ref or None

        _, window = self._open_tab(ref.cell_address(cell), editing)
        self._editors[ref] = (window.hwnd, self._front_tab(window))
        # The address is there before the editor is; it takes keys only once it has drawn the cells.
        time.sleep(2.5)
        return window

    def _open_cell(self, window: Window, ref: SheetRef, cell: str) -> str:
        """Select ``cell`` through the address bar, open it for editing, and return its content."""
        self._press("ctrl+l", window)
        bar = self._soon(self._address_bar)
        if bar is None:
            raise StepError("the address bar did not take the keyboard")
        if not self._uia.set_value(bar, ref.cell_address(cell)):
            self._inputs.type_text(ref.cell_address(cell), windows.foreground(self._own_pids), self._ready(window))
        self._press("enter", window)
        deadline = time.perf_counter() + CELL_S
        while time.perf_counter() < deadline:
            time.sleep(0.4)
            self._press("f2", window)
            time.sleep(0.15)
            now = self._editor()
            if now and now[0] == cell:
                return now[1]
            if now and now[0]:
                # Still on the cell before: leave it as it is and look again.
                self._press("esc", window)
        raise StepError("I cannot edit that sheet. Do you have the right to change it?", fatal=True)

    def _address_bar(self) -> Element | None:
        focused = self._uia.focused()
        is_bar = focused is not None and focused.type in {"Edit", "ComboBox"} and "docs.google" in focused.value
        return focused if is_bar else None

    def _editor(self) -> tuple[str, str] | None:
        """Return the name of the cell that is being edited and its content, or ``None``."""
        with contextlib.suppress(UiaError):
            focused = self._uia.focused()
            if focused is not None and re.fullmatch(r"[A-Z]{1,3}\d{1,7}", focused.name.strip()):
                return focused.name.strip(), focused.value.replace("﻿", "")
        return None

    def _holds(self, cell: str, text: str) -> bool:
        now = self._editor()
        return now is not None and now[0] == cell and _squeeze(now[1]) == _squeeze(text)


def _squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text).casefold()


def _mark_of(table: Table, row: int, letter: str) -> str | None:
    """Choose the cell by which a row is recognised: its longest text that is not just a number or a date."""
    cells = table.cells.get(row, {})
    useful = {name: c.text for name, c in cells.items() if name != letter and re.search(r"[^\W\d_]{3}", c.text)}
    return max(useful, key=lambda name: len(useful[name]), default=None)


def _called(name: str, links: tuple[Element, ...]) -> Element | None:
    """Return the unique link with this name, or fail if several distinct links share the same name (CR52)."""
    wanted = word_list(name)
    exact = [link for link in links if word_list(link.name) == wanted]
    part = [link for link in links if wanted and set(wanted) <= set(word_list(link.name))]
    candidates = exact or part
    if not candidates:
        return None
    if len(candidates) > 1:
        # Two distinct destinations or non-overlapping rects with the same label are ambiguous; never click blindly.
        first = candidates[0]
        if any(
            (other.value and first.value and other.value != first.value)
            or (first.rect.area > 0 and other.rect.area > 0 and first.rect.intersect(other.rect).area == 0)
            for other in candidates[1:]
        ):
            raise StepError(f'there are {len(candidates)} different links called "{clean(name, 60)}"')
    return candidates[0]
