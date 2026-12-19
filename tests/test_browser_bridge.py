"""Tests for the bridge to the OpenSkyDive browser (CR9).

Unit tests drive :class:`Bridge` through a scripted channel that answers like Firefox did in a recorded session
(17 December 2026, Firefox 162). The live tests start a headless Firefox in a throwaway profile against a test server
on 127.0.0.1; they need Firefox and run with ``pytest -m live``.
"""

from __future__ import annotations

import http.server
import json
import os
import socket
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from websockets.exceptions import InvalidHandshake
from websockets.sync.client import connect
from websockets.typing import Origin

from conftest import window
from openskydive import browser_bridge as bb
from openskydive import doctor, paths, webdesk
from openskydive import session as session_module
from openskydive.browser_bridge import Bridge, BridgeError, BridgeGone, Link, pick_link
from openskydive.config import RESTART_REQUIRED_KEYS, Config
from openskydive.desktop import Question
from openskydive.geometry import Rect
from openskydive.pages import Page
from openskydive.policy import Policy
from openskydive.session import Session
from openskydive.waiver import Waiver
from openskydive.webdesk import StepError, WebDesk

Answer = Callable[[str, dict[str, Any]], tuple[list[dict[str, Any]], dict[str, Any]]]


class Scripted:
    """A channel answering through ``answer(method, params) -> (events, result)``; a result with ``error`` fails."""

    def __init__(self, answer: Answer) -> None:
        self.answer = answer
        self.sent: list[dict[str, Any]] = []
        self.outbox: list[str] = []
        self.closed = False
        self.gone = False

    def send(self, message: str) -> None:
        if self.gone:
            raise BridgeGone("closed")
        request = json.loads(message)
        self.sent.append(request)
        events, result = self.answer(request["method"], request["params"])
        self.outbox += [json.dumps({"type": "event", **event}) for event in events]
        if "error" in result:
            self.outbox.append(json.dumps({"type": "error", "id": request["id"], **result}))
        elif "silent" not in result:
            self.outbox.append(json.dumps({"type": "success", "id": request["id"], "result": result}))

    def receive(self, timeout: float) -> str:
        if self.gone:
            raise BridgeGone("closed")
        if not self.outbox:
            raise TimeoutError
        return self.outbox.pop(0)

    def close(self) -> None:
        self.closed = True

    def methods(self) -> list[str]:
        return [request["method"] for request in self.sent]


def response(navigation: str | None, status: int, context: str = "tab1") -> dict[str, Any]:
    """Return a ``network.responseCompleted`` event as Firefox sends it, cut to the parts that are used."""
    params = {"context": context, "navigation": navigation, "response": {"status": status, "url": "https://x.test/"}}
    return {"method": "network.responseCompleted", "params": params}


def string(text: str) -> dict[str, Any]:
    return {"type": "success", "result": {"type": "string", "value": text}}


def state(ready: str, url: str) -> dict[str, Any]:
    items = [{"type": "string", "value": ready}, {"type": "string", "value": url}]
    return {"type": "success", "result": {"type": "array", "value": items}}


class Browser:
    """A small model of Firefox for the scripted channel: tabs with addresses, and what a navigation answers."""

    def __init__(self, *, version: str = "162.0.1", statuses: tuple[int, ...] = (200,)) -> None:
        self.version = version
        self.statuses = statuses
        self.tabs: dict[str, str] = {"home": "about:home"}
        self.titles: dict[str, str] = {}
        self.on_click: Callable[[], None] = lambda: None

    def __call__(self, method: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if method == "session.new":
            caps = {"browserVersion": self.version, "moz:processID": 4242}
            return [], {"sessionId": "s", "capabilities": caps}
        if method == "browsingContext.getTree":
            root = params.get("root")
            tabs = [{"context": c, "url": u} for c, u in self.tabs.items() if root in {None, c}]
            return [], {"contexts": tabs}
        if method == "browsingContext.create":
            self.tabs["tab1"] = "about:blank"
            return [], {"context": "tab1"}
        if method == "browsingContext.navigate":
            self.tabs[params["context"]] = params["url"]
            # Firefox reports the responses before it answers the navigation, the last one after any redirects.
            events = [response("nav-1", status, params["context"]) for status in self.statuses]
            return events, {"navigation": "nav-1", "url": params["url"]}
        if method == "script.evaluate":
            context, expression = params["target"]["context"], params["expression"]
            if expression == bb._STATE:
                return [], state("complete", self.tabs.get(context, ""))
            if expression == bb._TITLE:
                return [], string(self.titles.get(context, "A page"))
            if expression == bb._TEXT:
                return [], string("Some text")
        if method == "input.performActions":
            before = dict(self.tabs)
            self.on_click()
            events = [
                response("nav-click", status, tid)
                for tid, url in self.tabs.items()
                if before.get(tid) != url
                for status in self.statuses
            ]
            return events, {}
        return [], {}


def bridge_for(browser: Browser) -> tuple[Bridge, Scripted]:
    channel = Scripted(browser)
    driver = bb.FirefoxDriver(channel, pid=1)
    bridge = Bridge(driver)
    bridge.begin()
    return bridge, channel


# --- session -------------------------------------------------------------------------------------------------------


def test_begin_takes_the_real_browser_process_and_the_first_tab() -> None:
    bridge, channel = bridge_for(Browser())
    assert bridge.pid == 4242  # the launcher's number is replaced by the browser's own
    assert bridge.version == 162
    assert bridge.home == "home"
    assert channel.methods()[:2] == ["session.new", "session.subscribe"]


def test_an_old_firefox_is_refused() -> None:
    with pytest.raises(BridgeError, match="too old"):
        bridge_for(Browser(version="115.0"))


def test_errors_of_the_browser_become_bridge_errors() -> None:
    bridge, channel = bridge_for(Browser())
    channel.answer = lambda method, params: ([], {"error": "no such frame", "message": "tab closed"})
    with pytest.raises(BridgeError, match="no such frame") as caught:
        bridge.title("tab9")
    assert not isinstance(caught.value, BridgeGone)
    assert bridge.alive


def test_a_closed_connection_ends_the_bridge_for_good() -> None:
    bridge, channel = bridge_for(Browser())
    channel.gone = True
    with pytest.raises(BridgeGone):
        bridge.title("tab1")
    assert not bridge.alive
    sent = len(channel.sent)
    with pytest.raises(BridgeGone):
        bridge.text("tab1")
    assert len(channel.sent) == sent  # nothing more is sent to a browser that is gone


def test_a_browser_that_does_not_answer_is_an_error_but_not_gone() -> None:
    bridge, channel = bridge_for(Browser())
    channel.answer = lambda method, params: ([], {"silent": True})
    with pytest.raises(BridgeError, match="in time") as caught:
        bridge._driver._call("browsingContext.getTree", {}, timeout=0.05)  # type: ignore[attr-defined]  # driver internals
    assert not isinstance(caught.value, BridgeGone)


def test_unreadable_messages_are_errors() -> None:
    bridge, channel = bridge_for(Browser())
    channel.receive = lambda timeout: "{not json"  # type: ignore[method-assign]
    with pytest.raises(BridgeError, match="unreadable"):
        bridge.title("tab1")


# --- pages ---------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("statuses", "expected"), [((200,), 200), ((404,), 404), ((301, 200), 200), ((), None)])
def test_open_reports_the_status_of_the_page_after_redirects(statuses: tuple[int, ...], expected: int | None) -> None:
    bridge, _ = bridge_for(Browser(statuses=statuses))
    visit = bridge.open("https://x.test/")
    assert (visit.context, visit.url, visit.status, visit.title) == ("tab1", "https://x.test/", expected, "A page")


def test_open_waits_while_the_page_is_loading_and_asks_the_guard() -> None:
    browser = Browser()
    looks = iter(["loading", "interactive", "complete"])
    plain = browser.__call__

    def slow(method: str, params: dict[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if method == "script.evaluate" and params["expression"] == bb._STATE:
            return [], state(next(looks), "https://x.test/")
        return plain(method, params)

    bridge, channel = bridge_for(browser)
    channel.answer = slow
    checks: list[int] = []
    assert bridge.open("https://x.test/", lambda: checks.append(1)).url == "https://x.test/"
    assert len(checks) == 3


def test_the_guard_stops_a_wait() -> None:
    class Stopped(Exception):
        pass

    def stop() -> None:
        raise Stopped

    bridge, _ = bridge_for(Browser())
    with pytest.raises(Stopped):
        bridge.open("https://x.test/", stop)


def test_events_are_kept_within_bounds() -> None:
    bridge, channel = bridge_for(Browser())
    channel.answer = lambda method, params: ([response("n", 200)] * (bb.EVENTS_KEPT + 50), {"contexts": []})
    bridge._driver._tops()  # type: ignore[attr-defined]  # driver internals
    assert len(bridge._driver._events) == bb.EVENTS_KEPT  # type: ignore[attr-defined]  # driver internals


def test_click_follows_a_link_into_a_new_tab_and_brings_it_to_the_front() -> None:
    browser = Browser()
    bridge, channel = bridge_for(browser)
    bridge.open("https://x.test/")

    def new_tab() -> None:
        browser.tabs["tab2"] = "https://x.test/next"

    browser.on_click = new_tab
    visit = bridge.click("tab1", Link("ref-1", "Next", "https://x.test/next"))
    assert visit.context == "tab2"
    assert "browsingContext.activate" in channel.methods()
    moves = [r for r in channel.sent if r["method"] == "input.performActions"]
    assert moves[0]["params"]["actions"][0]["actions"][0]["origin"]["element"] == {"sharedId": "ref-1"}


def test_click_in_the_same_tab_waits_for_the_new_page() -> None:
    browser = Browser()
    bridge, _ = bridge_for(browser)
    bridge.open("https://x.test/")

    def navigate() -> None:
        browser.tabs["tab1"] = "https://x.test/next"

    browser.on_click = navigate
    assert bridge.click("tab1", Link("ref-1", "Next", "https://x.test/next")).url == "https://x.test/next"


def test_a_click_that_opens_nothing_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bb, "LINK_S", 0.3)
    bridge, _ = bridge_for(Browser())
    bridge.open("https://x.test/")
    with pytest.raises(BridgeError, match="nothing opened"):
        bridge.click("tab1", Link("ref-1", "Next", "https://x.test/next"))


def test_the_first_tab_is_never_closed() -> None:
    bridge, channel = bridge_for(Browser())
    bridge.close("home")
    bridge.close("")
    assert "browsingContext.close" not in channel.methods()
    bridge.close("tab1")
    assert channel.methods()[-1] == "browsingContext.close"


def test_only_the_fixed_scripts_are_ever_sent() -> None:
    browser = Browser()
    browser.on_click = lambda: browser.tabs.update(tab1="https://x.test/next")
    bridge, channel = bridge_for(browser)
    bridge.open("https://x.test/")
    bridge.text("tab1")
    bridge.settle("tab1")
    bridge.links("tab1")
    bridge.click("tab1", Link("r", "Next", "https://x.test/next"))
    fixed = {bb._STATE, bb._TITLE, bb._TEXT, bb._LINKS, bb._INTO_VIEW}
    scripts = [r["params"].get("expression") or r["params"].get("functionDeclaration") for r in channel.sent]
    assert {s for s in scripts if s} <= fixed
    public = [name for name in dir(Bridge) if not name.startswith("_")]
    assert not [name for name in public if "eval" in name or "script" in name]


def test_links_are_read_from_the_serialized_answer() -> None:
    info = {"name": " Result  one ", "href": "https://r.test/", "rel": "sponsored", "main": True, "shown": True}
    items = [
        {"type": "array", "value": [{"type": "node", "sharedId": "n1"}, {"type": "string", "value": json.dumps(info)}]},
        {"type": "array", "value": [{"type": "node"}, {"type": "string", "value": "{}"}]},  # no reference
        {"type": "array", "value": [{"type": "node", "sharedId": "n3"}, {"type": "string", "value": "{bad"}]},
        {"type": "string", "value": "odd"},
    ]
    browser = Browser()
    bridge, channel = bridge_for(browser)
    answer = {"type": "success", "result": {"type": "array", "value": items}}
    channel.answer = lambda method, params: ([], answer)
    assert bridge.links("tab1") == [Link("n1", "Result one", "https://r.test/", "sponsored", main=True, shown=True)]


def test_a_script_that_fails_on_the_page_is_an_error() -> None:
    bridge, channel = bridge_for(Browser())
    channel.answer = lambda method, params: ([], {"type": "exception", "exceptionDetails": {}})
    with pytest.raises(BridgeError, match="could not be read"):
        bridge.text("tab1")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"type": "number", "value": 3}, 3),
        ({"type": "number", "value": "NaN"}, None),
        ({"type": "boolean", "value": True}, True),
        ({"type": "node", "sharedId": "x"}, None),
        ({"type": "array", "value": [{"type": "string", "value": "a"}, {"type": "null"}]}, ["a", None]),
    ],
)
def test_values_become_plain_python(value: dict[str, Any], expected: Any) -> None:
    assert bb._plain(value) == expected


# --- choosing the link ---------------------------------------------------------------------------------------------

HERE = "https://search.test/?q=boats"


def link(name: str, href: str, **flags: Any) -> Link:
    return Link(f"ref-{name}", name, href, **{"shown": True, **flags})


def test_the_first_result_skips_ads_navigation_and_jump_links() -> None:
    links = [
        link("Skip to content", "https://search.test/#main", main=True),
        link("Home", "https://search.test/home", aside=True),
        link("Cheap boats", "https://shop.test/", rel="sponsored noopener", main=True, heading=True),
        link("Boats for sale", "https://shop2.test/", ad=True, main=True, heading=True),
        link("Sponsored boat deals", "https://shop3.test/", main=True, heading=True),
        link("Tracked", "https://googleadservices.com/x", main=True, heading=True),
        link("Hidden one", "https://hidden.test/", main=True, heading=True, shown=False),
        link("This page", HERE, main=True, heading=True),
        link("A boat article", "https://news.test/boats", main=True),
        link("Boat - Wikipedia", "https://en.wikipedia.org/wiki/Boat", main=True, heading=True),
    ]
    assert pick_link(links, "", HERE) == links[-1]


def test_without_headings_the_first_link_in_the_main_part_wins() -> None:
    links = [link("Outside main", "https://a.test/"), link("Inside main", "https://b.test/", main=True)]
    assert pick_link(links, "", HERE) == links[1]
    assert pick_link([links[0]], "", HERE) == links[0]


def test_a_link_by_name_prefers_the_exact_name() -> None:
    links = [link("Contact us today", "https://a.test/"), link("Contact", "https://b.test/")]
    assert pick_link(links, "contact", HERE) == links[1]
    assert pick_link(links, "us today", HERE) == links[0]
    assert pick_link(links, "pricing", HERE) is None


def test_no_link_means_none() -> None:
    assert pick_link([], "", HERE) is None
    assert pick_link([link("Only ad", "https://a.test/", ad=True)], "", HERE) is None


# --- starting ------------------------------------------------------------------------------------------------------


def test_the_port_is_taken_only_from_a_loopback_address(tmp_path: Path) -> None:
    server = tmp_path / bb.SERVER_FILE
    server.write_text(json.dumps({"ws_host": "127.0.0.1", "ws_port": 50123}), encoding="utf-8")
    assert bb._port_from(server, lambda: None) == 50123
    # The address of every network card: what Firefox must not listen on. Only written into a file here.
    server.write_text(json.dumps({"ws_host": "0.0.0.0", "ws_port": 50123}), encoding="utf-8")  # noqa: S104
    with pytest.raises(BridgeError, match="this computer only"):
        bb._port_from(server, lambda: None)


def test_no_port_file_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bb, "START_S", 0.3)
    with pytest.raises(BridgeError, match="did not open its port"):
        bb._port_from(tmp_path / bb.SERVER_FILE, lambda: None)


def test_a_missing_firefox_cannot_start(tmp_path: Path) -> None:
    with pytest.raises((BridgeError, OSError)):
        Bridge.start(tmp_path / "no-firefox.exe", tmp_path / "profile")


def test_the_profile_keeps_no_passwords(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise OSError("not started in this test")

    monkeypatch.setattr(bb.subprocess, "Popen", refuse)
    with pytest.raises(OSError, match="not started"):
        Bridge.start(tmp_path / "firefox.exe", tmp_path / "profile")
    assert 'user_pref("signon.rememberSignons", false);' in (tmp_path / "profile" / "user.js").read_text("utf-8")


# --- WebDesk with the bridge ---------------------------------------------------------------------------------------

FIREFOX_WINDOW = window("A page - Mozilla Firefox", "firefox.exe", pid=77, hwnd=700)


class FakeBridge:
    """The part of :class:`Bridge` that :class:`WebDesk` uses. ``gone`` names a method that finds the browser closed."""

    def __init__(self, *, status: int | None = 200, title: str = "A page", text: str = "Hello", gone: str = "") -> None:
        self.status, self.page_title, self.page_text, self.gone = status, title, text, gone
        self.alive, self.pid = True, 77
        self.links_shown: list[Link] = [link("Result", "https://r.test/", main=True, heading=True)]
        self.new_tab_on_click = False
        self.closed: list[str] = []
        self.calls: list[str] = []

    def _maybe_gone(self, name: str) -> None:
        self.calls.append(name)
        if name == self.gone:
            self.alive = False
            raise BridgeGone("closed")

    def open(self, url: str, check: Callable[[], None]) -> bb.Visit:
        self._maybe_gone("open")
        return bb.Visit("t1", url, self.status, self.page_title)

    def text(self, context: str) -> str:
        self._maybe_gone("text")
        return self.page_text

    def title(self, context: str) -> str:
        return self.page_title

    def address(self, context: str) -> str:
        return "https://search.test/"

    def links(self, context: str) -> list[Link]:
        self._maybe_gone("links")
        return self.links_shown

    def click(self, context: str, chosen: Link, check: Callable[[], None]) -> bb.Visit:
        self._maybe_gone("click")
        return bb.Visit("t2" if self.new_tab_on_click else context, chosen.href, self.status, "Next")

    def settle(self, context: str, check: Callable[[], None]) -> None:
        self._maybe_gone("settle")

    def close(self, context: str) -> None:
        self.closed.append(context)


class Calm:
    """A guard that never stops anything."""

    def check_running(self) -> None:
        pass

    def wait_idle(self, on_wait: Callable[[], None] | None = None) -> None:
        pass


class Busy(Calm):
    """A guard whose user still has a hand on mouse or keyboard when the step wants to act, and then lets go."""

    def wait_idle(self, on_wait: Callable[[], None] | None = None) -> None:
        if on_wait is not None:
            on_wait()


class Answering:
    """The bar: answers every question with ``yes`` and notes it, and what it was told about waiting."""

    def __init__(self, yes: bool = True) -> None:
        self.yes = yes
        self.asked: list[Question] = []
        self.notes: list[str] = []

    def confirm(self, question: Question) -> bool:
        self.asked.append(question)
        return self.yes

    def waiting(self, why: str = "") -> None:
        self.notes.append("waiting")

    def resumed(self) -> None:
        self.notes.append("resumed")

    def highlight(self, rect: Rect, *also: Rect) -> None:
        pass

    def annotate(self, rect: Rect, style: str, label: str) -> None:
        pass

    def clear_annotations(self) -> None:
        pass

    def show_numbers(self, rects: Any) -> None:
        pass

    def point(self, at: Any, hold: float) -> float:
        return 0.0


def web_desk(
    monkeypatch: pytest.MonkeyPatch, bridge: FakeBridge | None, said: str = "", yes: bool = True
) -> tuple[WebDesk, Answering, list[str]]:
    """Build a WebDesk without Windows behind it, using ``bridge``."""
    desk = object.__new__(WebDesk)
    ui, told = Answering(yes), []
    desk._policy, desk._ui, desk._guard = Policy(said), ui, Calm()
    desk._editors, desk._own_tabs, desk._own_pids, desk._told_waiting = {}, set(), frozenset(), False
    desk._get_bridge, desk._bridge, desk._bridge_tabs, desk._page_tab = None, None, set(), ""
    monkeypatch.setattr(webdesk.windows, "list_windows", lambda own=frozenset(): [FIREFOX_WINDOW])
    monkeypatch.setattr(webdesk.windows, "focus", lambda hwnd, timeout=1.0: True)
    monkeypatch.setattr(webdesk.windows, "describe", lambda hwnd: FIREFOX_WINDOW)
    desk.use_bridge(lambda: bridge, told.append)  # type: ignore[arg-type, return-value]
    return desk, ui, told


def test_a_page_opens_through_the_bridge_and_its_title_is_returned(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = FakeBridge()
    desk, _, _ = web_desk(monkeypatch, bridge, "open https://shop.test/")
    assert desk.open_address("https://shop.test/") == "A page"
    assert desk.page_values() == {"page.title": "A page", "page.address": "https://search.test/", "page.text": "Hello"}


@pytest.mark.parametrize("status", [404, 500])
def test_an_error_status_fails_the_row_with_its_code(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    desk, _, _ = web_desk(monkeypatch, FakeBridge(status=status), "open https://shop.test/")
    with pytest.raises(StepError, match=f"returned {status}") as caught:
        desk.open_address("https://shop.test/")
    assert not caught.value.fatal


def test_a_robot_check_stops_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = FakeBridge(title="Just a moment...", text="Checking your browser")
    desk, _, _ = web_desk(monkeypatch, bridge, "open https://shop.test/")
    with pytest.raises(StepError, match="person") as caught:
        desk.open_address("https://shop.test/")
    assert caught.value.fatal


def test_a_closed_bridge_falls_back_to_ui_automation_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    desk, _, told = web_desk(monkeypatch, FakeBridge(gone="open"), "open https://shop.test/")
    monkeypatch.setattr(desk, "_open_tab", lambda url, look: (Page("Seen by UI Automation", ()), FIREFOX_WINDOW))
    monkeypatch.setattr(desk, "_check_page", lambda page, seen: None)
    assert desk.open_address("https://shop.test/") == "Seen by UI Automation"
    assert any("closed" in line for line in told)
    assert desk._bridge is None


def test_the_bridge_is_asked_for_once_and_only_when_a_page_opens(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []
    desk, _, _ = web_desk(monkeypatch, None, "open https://shop.test/")
    desk.use_bridge(lambda: asked.append(1) or None, lambda text: None)  # type: ignore[func-returns-value]
    assert asked == []
    monkeypatch.setattr(desk, "_open_tab", lambda url, look: (Page("Plain", ()), FIREFOX_WINDOW))
    monkeypatch.setattr(desk, "_check_page", lambda page, seen: None)
    desk.open_address("https://shop.test/")
    desk.open_address("https://shop.test/")
    assert asked == [1]


def test_the_first_result_is_clicked_through_the_bridge_without_a_question(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = FakeBridge()
    desk, ui, _ = web_desk(monkeypatch, bridge, "open https://shop.test/")
    desk.open_address("https://shop.test/")
    assert desk.click_result() == "Result"
    assert ui.asked == []


def test_after_waiting_for_the_user_the_bar_goes_back_to_the_step_before_a_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bar must not go on saying that it waits for the user while the page behind the link loads (CR22)."""
    bridge = FakeBridge()
    desk, ui, _ = web_desk(monkeypatch, bridge, "open https://shop.test/")
    desk.open_address("https://shop.test/")
    desk._guard = Busy()
    notes_at_click: list[list[str]] = []
    click = bridge.click

    def noting_click(context: str, chosen: Link, check: Callable[[], None]) -> bb.Visit:
        notes_at_click.append(list(ui.notes))
        return click(context, chosen, check)

    monkeypatch.setattr(bridge, "click", noting_click)
    assert desk.click_result() == "Result"
    assert notes_at_click == [["waiting", "resumed"]]
    assert ui.notes == ["waiting", "resumed"]


def test_the_policy_judges_the_real_link_of_the_bridge(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = FakeBridge()
    bridge.links_shown = [link("Delete my account", "https://shop.test/delete", main=True)]
    desk, ui, _ = web_desk(monkeypatch, bridge, "open https://shop.test/", yes=False)
    desk.open_address("https://shop.test/")
    with pytest.raises(StepError, match="did not agree"):
        desk.click_result("delete my account")
    assert ui.asked and ui.asked[0].strict is False
    assert "click" not in bridge.calls


def test_tabs_of_the_bridge_are_closed_after_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = FakeBridge()
    bridge.new_tab_on_click = True
    desk, _, _ = web_desk(monkeypatch, bridge, "open https://shop.test/")
    monkeypatch.setattr(desk, "_all_tabs", lambda: [])
    desk.open_address("https://shop.test/")
    desk.click_result()
    desk.close_new_tabs(frozenset())
    assert sorted(bridge.closed) == ["t1", "t2"]
    assert desk._page_tab == ""


def test_settle_uses_the_bridge_and_falls_back_when_it_is_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    bridge = FakeBridge(gone="settle")
    desk, _, told = web_desk(monkeypatch, bridge, "open https://shop.test/")
    desk.open_address("https://shop.test/")
    monkeypatch.setattr(desk, "_front_browser", lambda: FIREFOX_WINDOW)
    monkeypatch.setattr(webdesk, "STILL_S", 0.0)
    desk.settle()
    assert "settle" in bridge.calls
    assert told


# --- session, doctor, settings -------------------------------------------------------------------------------------


class Noting:
    """An audit that only counts confirmations."""

    def __init__(self) -> None:
        self.confirmations = 0

    def confirmation(self, strict: bool, approved: bool) -> None:
        self.confirmations += 1


def bare_session(setting: str) -> Session:
    session = object.__new__(Session)
    session.config = Config(browser_bridge=setting)  # type: ignore[arg-type]
    session.audit, session.guard = Noting(), Calm()  # type: ignore[assignment]
    session._bridge, session._bridge_declined = None, False
    session.waiver = Waiver()
    return session


def test_with_the_bridge_off_nothing_is_asked() -> None:
    ui = Answering()
    assert bare_session("off").browser_bridge(ui, lambda text: None) is None
    assert ui.asked == []


def test_a_no_holds_until_the_next_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "resolve_browser", lambda *_a, **_k: ("firefox", Path("firefox.exe")))
    session, ui = bare_session("own-profile"), Answering(yes=False)
    assert session.browser_bridge(ui, lambda text: None) is None
    assert session.browser_bridge(ui, lambda text: None) is None
    assert len(ui.asked) == 1


def test_a_bridge_that_does_not_start_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(*args: Any, **kwargs: Any) -> Bridge:
        raise BridgeError("the OpenSkyDive browser did not start")

    monkeypatch.setattr(session_module, "resolve_browser", lambda *_a, **_k: ("firefox", Path("firefox.exe")))
    monkeypatch.setattr(session_module.Bridge, "start", fails)
    told: list[str] = []
    assert bare_session("own-profile").browser_bridge(Answering(), told.append) is None
    assert any("did not start" in line for line in told)


def test_without_firefox_the_user_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "resolve_browser", lambda *_a, **_k: None)
    told: list[str] = []
    ui = Answering()
    assert bare_session("own-profile").browser_bridge(ui, told.append) is None
    assert ui.asked == [] and "Firefox, Edge or Chrome" in told[0]

    told_ff: list[str] = []
    ff_session = object.__new__(Session)
    ff_session.config = Config(browser_bridge="own-profile", bridge_browser="firefox")
    ff_session.audit, ff_session.guard, ff_session.waiver = Noting(), Calm(), Waiver()  # type: ignore[assignment]  # fakes
    ff_session._bridge, ff_session._bridge_declined = None, False
    assert ff_session.browser_bridge(ui, told_ff.append) is None
    assert "not installed" in told_ff[0]


@pytest.mark.parametrize(
    ("setting", "firefox", "version", "level"),
    [
        ("off", None, 0, "ok"),
        ("own-profile", None, 0, "problem"),
        ("own-profile", Path("firefox.exe"), 115, "problem"),
        ("own-profile", Path("firefox.exe"), 162, "ok"),
        ("own-profile", Path("firefox.exe"), 170, "note"),
    ],
)
def test_the_doctor_checks_firefox(
    monkeypatch: pytest.MonkeyPatch, setting: str, firefox: Path | None, version: int, level: str
) -> None:
    monkeypatch.setattr(doctor, "resolve_browser", lambda _s: None)
    config = Config(browser_bridge=setting)  # type: ignore[arg-type]
    (finding,) = doctor.check_bridge(config, firefox, version)
    assert finding.level == level


def test_an_unknown_bridge_setting_is_refused() -> None:
    with pytest.raises(ValueError, match="browser_bridge"):
        Config(browser_bridge="chrome")  # type: ignore[arg-type]


# --- live: a real Firefox, headless, against a server on 127.0.0.1 -------------------------------------------------

PAGE = """<!doctype html><html><head><title>Test results</title></head><body>
<nav><a href="{base}/home">Home</a></nav>
<main><a rel="sponsored" href="{base}/ad">Sponsored boats</a>
<h3><a href="{base}/result">First real result</a></h3><p>Price: 12.50 EUR</p></main></body></html>"""


class _Pages(http.server.BaseHTTPRequestHandler):
    """Serve the result page, one target page, and 404 for anything else."""

    def do_GET(self) -> None:  # noqa: N802 - name required by http.server
        base = f"http://127.0.0.1:{self.server.server_address[1]}"
        known = {"/": PAGE.format(base=base), "/result": "<title>The result</title><p>Arrived</p>"}
        body = known.get(self.path, "<title>Not here</title><p>gone</p>").encode("utf-8")
        self.send_response(200 if self.path in known else 404)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        """Keep test output quiet."""


@pytest.fixture
def site() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Pages)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def _second_session_is_refused(port: int) -> None:
    """Another program on this computer cannot take over the browser while OpenSkyDive holds the session."""
    with connect(f"ws://127.0.0.1:{port}/session", proxy=None, open_timeout=10) as other:
        other.send(json.dumps({"id": 1, "method": "session.new", "params": {"capabilities": {}}}))
        answer = json.loads(other.recv(10))
    assert answer["type"] == "error", answer


def _web_pages_cannot_connect(port: int) -> None:
    """A page in any browser sends an Origin header; Firefox refuses such connections."""
    with pytest.raises(InvalidHandshake):
        connect(f"ws://127.0.0.1:{port}/session", proxy=None, open_timeout=10, origin=Origin("https://evil.test"))


@pytest.mark.live
@pytest.mark.timeout(180)
def test_live_bridge_against_a_real_firefox(site: str, tmp_path: Path) -> None:
    firefox = bb.find_firefox()
    if firefox is None:
        pytest.skip("Firefox is not installed")
    bridge = Bridge.start(firefox, tmp_path / "profile", headless=True)
    try:
        assert bridge.version >= bb.MIN_FIREFOX
        port = json.loads((tmp_path / "profile" / bb.SERVER_FILE).read_text("utf-8"))["ws_port"]
        _second_session_is_refused(port)
        _web_pages_cannot_connect(port)
        visit = bridge.open(f"{site}/")
        assert (visit.status, visit.title) == (200, "Test results")
        assert "Price: 12.50 EUR" in bridge.text(visit.context)
        chosen = pick_link(bridge.links(visit.context), "", visit.url)
        assert chosen is not None
        assert chosen.name == "First real result"
        bridge.settle(visit.context)
        reached = bridge.click(visit.context, chosen)
        assert (reached.url, reached.status, reached.title) == (f"{site}/result", 200, "The result")
        missing = bridge.open(f"{site}/missing")
        assert missing.status == 404
        bridge.close(missing.context)
    finally:
        bridge.stop()
    assert not bridge.alive
    with pytest.raises(BridgeGone):
        bridge.open(f"{site}/")


# --- CR16: Chromium (Edge and Chrome) driver, shared contract, and auto selection ---------------------------------


class CdpScripted:
    """A channel speaking CDP JSON-RPC through ``answer(method, params, session_id) -> (events, result)``."""

    def __init__(
        self, answer: Callable[[str, dict[str, Any], str], tuple[list[dict[str, Any]], dict[str, Any]]]
    ) -> None:
        self.answer = answer
        self.sent: list[dict[str, Any]] = []
        self.outbox: list[str] = []
        self.closed = False
        self.gone = False

    def send(self, message: str) -> None:
        if self.gone:
            raise BridgeGone("closed")
        request = json.loads(message)
        self.sent.append(request)
        events, result = self.answer(request["method"], request.get("params", {}), request.get("sessionId", ""))
        self.outbox += [json.dumps(event) for event in events]
        if "error" in result:
            self.outbox.append(json.dumps({"id": request["id"], "error": result["error"]}))
        elif "silent" not in result:
            self.outbox.append(json.dumps({"id": request["id"], "result": result}))

    def receive(self, timeout: float) -> str:
        if self.gone:
            raise BridgeGone("closed")
        if not self.outbox:
            raise TimeoutError
        return self.outbox.pop(0)

    def close(self) -> None:
        self.closed = True

    def methods(self) -> list[str]:
        return [request["method"] for request in self.sent]


def cdp_response(
    session_id: str,
    loader_id: str,
    status: int,
    *,
    resource_type: str = "Document",
    frame_id: str | None = None,
) -> dict[str, Any]:
    """Return a CDP ``Network.responseReceived`` event cut to the fields used by ChromiumDriver."""
    return {
        "method": "Network.responseReceived",
        "sessionId": session_id,
        "params": {
            "loaderId": loader_id,
            "frameId": frame_id if frame_id is not None else f"frame-{session_id}",
            "type": resource_type,
            "response": {"status": status, "url": "https://x.test/"},
        },
    }


class CdpBrowser:
    """A small model of Edge/Chrome for the CDP scripted channel."""

    def __init__(
        self,
        *,
        product: str = "Edg/159.0.4402.55",
        statuses: tuple[int, ...] = (200,),
        click_statuses: tuple[int, ...] = (200,),
        click_iframe_status: int | None = None,
        navigate_error: str = "",
        links_json: str | None = None,
        locate_json: str | None = None,
    ) -> None:
        self.product = product
        self.statuses = statuses
        self.click_statuses = click_statuses
        self.click_iframe_status = click_iframe_status
        self.navigate_error = navigate_error
        self.links_json = links_json
        self.locate_json = locate_json
        self.tabs: dict[str, str] = {"home": "about:blank"}
        self.sessions: dict[str, str] = {}
        self.titles: dict[str, str] = {}
        self.on_click: Callable[[], None] = lambda: None
        self.released: list[str] = []
        self.auto_attach = False
        self.wait_for_debugger = False
        self._waiting_events: dict[str, list[dict[str, Any]]] = {}
        self.network_enabled: set[str] = set()
        self.resumed: list[str] = []
        self._next_tab = 1

    def _tab_for(self, session_id: str) -> str:
        for tab, sid in self.sessions.items():
            if sid == session_id:
                return tab
        return ""

    def _attach_event(self, tid: str) -> dict[str, Any]:
        sid = f"sid-{tid}"
        self.sessions[tid] = sid
        return {
            "method": "Target.attachedToTarget",
            "params": {
                "sessionId": sid,
                "targetInfo": {"targetId": tid, "type": "page", "url": self.tabs.get(tid, "about:blank")},
                "waitingForDebugger": self.wait_for_debugger,
            },
        }

    def __call__(
        self, method: str, params: dict[str, Any], session_id: str
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if method == "Browser.getVersion":
            return [], {"product": self.product, "protocolVersion": "1.3"}
        if method == "Target.setAutoAttach":
            self.auto_attach = bool(params.get("autoAttach"))
            self.wait_for_debugger = bool(params.get("waitForDebuggerOnStart"))
            events = [self._attach_event(tid) for tid in list(self.tabs)] if self.auto_attach else []
            return events, {}
        if method == "Target.getTargets":
            infos = [
                {"targetId": t, "type": "page", "url": u, "title": self.titles.get(t, "A page")}
                for t, u in self.tabs.items()
            ]
            return [], {"targetInfos": infos}
        if method == "Target.createTarget":
            tid = f"tab{self._next_tab}"
            self._next_tab += 1
            self.tabs[tid] = params.get("url", "about:blank")
            events = [self._attach_event(tid)] if self.auto_attach else []
            return events, {"targetId": tid}
        if method == "Target.attachToTarget":
            tid = params["targetId"]
            sid = f"sid-{tid}"
            self.sessions[tid] = sid
            return [], {"sessionId": sid}
        if method == "Target.closeTarget":
            tid = params["targetId"]
            self.tabs.pop(tid, None)
            self.sessions.pop(tid, None)
            return [], {"success": True}
        if method == "Network.enable":
            if session_id:
                self.network_enabled.add(session_id)
            return [], {}
        if method == "Page.getFrameTree":
            return [], {"frameTree": {"frame": {"id": f"frame-{session_id}"}}}
        if method == "Runtime.runIfWaitingForDebugger":
            self.resumed.append(session_id)
            events = self._waiting_events.pop(session_id, [])
            return events, {}
        if method == "Page.navigate":
            tid = self._tab_for(session_id)
            if self.navigate_error:
                return [], {"frameId": f"frame-{session_id}", "loaderId": "load-1", "errorText": self.navigate_error}
            self.tabs[tid] = params["url"]
            events = [cdp_response(session_id, "load-1", status) for status in self.statuses]
            return events, {"frameId": f"frame-{session_id}", "loaderId": "load-1"}
        if method == "Runtime.evaluate":
            expr = params["expression"]
            tid = self._tab_for(session_id)
            if expr == bb._STATE:
                return [], {"result": {"type": "array", "value": ["complete", self.tabs.get(tid, "")]}}
            if expr == bb._TITLE:
                return [], {"result": {"type": "string", "value": self.titles.get(tid, "A page")}}
            if expr == bb._TEXT:
                return [], {"result": {"type": "string", "value": "Some text"}}
            if expr == bb._CDP_LINKS:
                payload = self.links_json if self.links_json is not None else "[]"
                return [], {"result": {"type": "string", "value": payload}}
            if expr == bb._DOCUMENT:
                return [], {"result": {"type": "object", "objectId": "doc-1"}}
        if method == "Runtime.callFunctionOn":
            payload = (
                self.locate_json
                if self.locate_json is not None
                else json.dumps({"x": 40.0, "y": 24.0, "w": 80.0, "h": 20.0, "inView": True, "hit": True})
            )
            return [], {"result": {"type": "string", "value": payload}}
        if method == "Runtime.releaseObject":
            self.released.append(params.get("objectId", ""))
            return [], {}
        if method == "Input.dispatchMouseEvent" and params.get("type") == "mouseReleased":
            before = dict(self.tabs)
            self.on_click()
            events: list[dict[str, Any]] = []
            for tid, url in self.tabs.items():
                if before.get(tid) == url:
                    continue
                is_new = tid not in before
                if is_new and self.auto_attach:
                    events.append(self._attach_event(tid))
                sid = self.sessions.get(tid, "")
                if not sid:
                    continue
                doc_events = [cdp_response(sid, "load-click", s) for s in self.click_statuses]
                if self.click_iframe_status is not None:
                    doc_events.append(
                        cdp_response(sid, "load-iframe", self.click_iframe_status, frame_id=f"iframe-{sid}")
                    )
                if is_new and self.auto_attach and self.wait_for_debugger:
                    # Only emit if Network.enable runs before resuming, matching real CDP waitForDebuggerOnStart.
                    self._waiting_events[sid] = doc_events
                elif sid in self.network_enabled:
                    events.extend(doc_events)
            return events, {}
        return [], {}


def cdp_bridge_for(browser: CdpBrowser) -> tuple[Bridge, CdpScripted]:
    channel = CdpScripted(browser)
    driver = bb.ChromiumDriver(channel, pid=5151, kind="edge")
    bridge = Bridge(driver)
    bridge.begin()
    return bridge, channel


def _contract_pair(
    kind: str,
    *,
    statuses: tuple[int, ...] = (200,),
    old: bool = False,
) -> tuple[Bridge, Scripted | CdpScripted, Callable[[Callable[[], None]], None], Callable[[str, str], None]]:
    if kind == "firefox":
        browser = Browser(version="115.0" if old else "162.0.1", statuses=statuses)
        bridge, channel = bridge_for(browser)
        return (
            bridge,
            channel,
            lambda fn: setattr(browser, "on_click", fn),
            lambda tab, url: browser.tabs.__setitem__(tab, url),
        )
    cdp = CdpBrowser(product="Edg/90.0.0.0" if old else "Edg/159.0.4402.55", statuses=statuses)
    bridge, channel_cdp = cdp_bridge_for(cdp)
    return (
        bridge,
        channel_cdp,
        lambda fn: setattr(cdp, "on_click", fn),
        lambda tab, url: cdp.tabs.__setitem__(tab, url),
    )


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
@pytest.mark.parametrize(("statuses", "expected"), [((200,), 200), ((404,), 404), ((301, 200), 200), ((), None)])
def test_contract_open_reports_status_after_redirects(
    kind: str, statuses: tuple[int, ...], expected: int | None
) -> None:
    bridge, _, _, _ = _contract_pair(kind, statuses=statuses)
    visit = bridge.open("https://x.test/")
    assert (visit.context, visit.url, visit.status, visit.title) == ("tab1", "https://x.test/", expected, "A page")


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
def test_contract_old_browser_is_refused(kind: str) -> None:
    with pytest.raises(BridgeError, match="too old"):
        _contract_pair(kind, old=True)


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
def test_contract_closed_connection_ends_the_bridge(kind: str) -> None:
    bridge, channel, _, _ = _contract_pair(kind)
    channel.gone = True
    with pytest.raises(BridgeGone):
        bridge.title("home")
    assert not bridge.alive


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
def test_contract_unreadable_message_is_an_error(kind: str) -> None:
    bridge, channel, _, _ = _contract_pair(kind)
    channel.receive = lambda timeout: "{bad json"  # type: ignore[method-assign]  # fault injection
    with pytest.raises(BridgeError, match="unreadable"):
        bridge.title("home")


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
def test_contract_click_same_tab_and_new_tab(kind: str) -> None:
    bridge, _, set_on_click, set_tab = _contract_pair(kind)
    visit = bridge.open("https://x.test/")
    set_on_click(lambda: set_tab("tab1", "https://x.test/next"))
    link_ref = "ref-1" if kind == "firefox" else "0"
    same = bridge.click(visit.context, Link(link_ref, "Next", "https://x.test/next"))
    assert same.url == "https://x.test/next"
    assert same.status == 200

    set_on_click(lambda: set_tab("tab2", "https://x.test/new"))
    reached = bridge.click(visit.context, Link(link_ref, "New", "https://x.test/new"))
    assert reached.context == "tab2"
    assert reached.url == "https://x.test/new"
    assert reached.status == 200


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
def test_contract_first_tab_is_never_closed(kind: str) -> None:
    bridge, channel, _, _ = _contract_pair(kind)
    bridge.close("home")
    bridge.close("")
    close_method = "browsingContext.close" if kind == "firefox" else "Target.closeTarget"
    assert close_method not in channel.methods()
    bridge.open("https://x.test/")
    bridge.close("tab1")
    assert channel.methods()[-1] == close_method


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
def test_contract_missing_tab_address_is_an_error(kind: str) -> None:
    bridge, _, _, _ = _contract_pair(kind)
    with pytest.raises(BridgeError, match="closed"):
        bridge.address("no-such-tab")


@pytest.mark.parametrize("kind", ["firefox", "chromium"])
def test_contract_only_fixed_scripts_are_sent(kind: str) -> None:
    bridge, channel, set_on_click, set_tab = _contract_pair(kind)
    set_on_click(lambda: set_tab("tab1", "https://x.test/next"))
    bridge.open("https://x.test/")
    bridge.text("tab1")
    bridge.settle("tab1")
    bridge.links("tab1")
    bridge.click("tab1", Link("0", "Next", "https://x.test/next"))
    fixed = {bb._STATE, bb._TITLE, bb._TEXT, bb._LINKS, bb._INTO_VIEW, bb._DOCUMENT, bb._CDP_LINKS, bb._CDP_LOCATE}
    sent_scripts = [
        r.get("params", {}).get("expression") or r.get("params", {}).get("functionDeclaration") for r in channel.sent
    ]
    assert {s for s in sent_scripts if s} <= fixed


def test_chromium_begin_reads_version_for_edge_and_chrome() -> None:
    edge_bridge, _ = cdp_bridge_for(CdpBrowser(product="Edg/159.0.4402.55"))
    assert edge_bridge.version == 159
    assert edge_bridge.home == "home"
    chrome_channel = CdpScripted(CdpBrowser(product="Chrome/159.0.8154.60"))
    chrome_bridge = Bridge(bb.ChromiumDriver(chrome_channel, pid=6161, kind="chrome"))
    chrome_bridge.begin()
    assert chrome_bridge.version == 159


def test_chromium_errors_and_script_exceptions_become_bridge_errors() -> None:
    bridge, channel = cdp_bridge_for(CdpBrowser())
    bridge.open("https://x.test/")
    channel.answer = lambda m, p, s: ([], {"error": {"code": -32000, "message": "No target"}})
    with pytest.raises(BridgeError, match="-32000") as caught:
        bridge.title("tab1")
    assert not isinstance(caught.value, BridgeGone)
    assert bridge.alive

    channel.answer = lambda m, p, s: ([], {"result": {}, "exceptionDetails": {"text": "Boom"}})
    with pytest.raises(BridgeError, match="could not be read"):
        bridge.text("tab1")


def test_chromium_navigate_error_returns_error_page() -> None:
    bridge, _ = cdp_bridge_for(CdpBrowser(navigate_error="net::ERR_NAME_NOT_RESOLVED"))
    visit = bridge.open("https://missing.invalid/")
    assert visit.url.startswith(bb.ERROR_PAGES)


def test_chromium_links_are_parsed_and_bad_entries_skipped() -> None:
    payload = json.dumps(
        [
            {"i": 0, "name": " Ad  one ", "href": "https://ad.test/", "rel": "sponsored", "ad": True, "shown": True},
            {"i": 1, "name": " Real  result ", "href": "https://r.test/", "main": True, "heading": True, "shown": True},
            {"i": -1, "name": "Bad index", "href": "https://bad.test/"},
            "not-a-dict",
        ]
    )
    bridge, _ = cdp_bridge_for(CdpBrowser(links_json=payload))
    bridge.open("https://x.test/")
    found = bridge.links("tab1")
    assert found == [
        Link("0", "Ad one", "https://ad.test/", "sponsored", ad=True, shown=True),
        Link("1", "Real result", "https://r.test/", main=True, heading=True, shown=True),
    ]
    chosen = pick_link(found, "", "https://x.test/")
    assert chosen is not None and chosen.name == "Real result"


def test_chromium_click_refuses_bad_ref_and_missing_link_and_releases_document() -> None:
    browser = CdpBrowser()
    bridge, channel = cdp_bridge_for(browser)
    bridge.open("https://x.test/")
    for bad_ref in ("not-an-int", "-1", str(bb.MAX_LINKS)):
        with pytest.raises(BridgeError, match="valid"):
            bridge.click("tab1", Link(bad_ref, "Next", "https://x.test/next"))
    assert "Input.dispatchMouseEvent" not in channel.methods()

    browser.locate_json = "null"
    with pytest.raises(BridgeError, match="no longer"):
        bridge.click("tab1", Link("0", "Next", "https://x.test/next"))
    assert "Input.dispatchMouseEvent" not in channel.methods()
    assert browser.released == ["doc-1"]

    browser.locate_json = json.dumps({"x": 50.0, "y": 30.0, "w": 100.0, "h": 24.0, "inView": True, "hit": True})
    browser.on_click = lambda: browser.tabs.__setitem__("tab1", "https://x.test/next")
    visit = bridge.click("tab1", Link("0", "Next", "https://x.test/next"))
    assert visit.url == "https://x.test/next"
    mouse = [r["params"] for r in channel.sent if r["method"] == "Input.dispatchMouseEvent"]
    assert [m["type"] for m in mouse] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert (mouse[1]["x"], mouse[1]["y"], mouse[1]["button"]) == (50.0, 30.0, "left")
    assert browser.released == ["doc-1", "doc-1"]


def test_chromium_click_new_tab_captures_404_and_ignores_iframe() -> None:
    browser = CdpBrowser(statuses=(200,), click_statuses=(404,), click_iframe_status=200)
    bridge, _ = cdp_bridge_for(browser)
    visit = bridge.open("https://shop.test/")
    browser.on_click = lambda: browser.tabs.__setitem__("tab2", "https://shop.test/missing")
    reached = bridge.click(visit.context, Link("0", "Missing", "https://shop.test/missing"))
    assert reached.context == "tab2"
    assert reached.status == 404
    assert "sid-tab2" in browser.network_enabled
    assert "sid-tab2" in browser.resumed


def test_chromium_status_handles_missing_response_dict_and_empty_frame() -> None:
    browser = CdpBrowser()
    channel = CdpScripted(browser)
    driver = bb.ChromiumDriver(channel, pid=5151, kind="edge")
    driver.begin()
    driver._received = 2
    driver._events.append(
        (
            1,
            {
                "method": "Network.responseReceived",
                "sessionId": "sid-tab1",
                "params": {"type": "Document", "frameId": "iframe-1", "response": {"status": 200}},
            },
        )
    )
    driver._events.append(
        (
            2,
            {
                "method": "Network.responseReceived",
                "sessionId": "sid-tab1",
                "params": {"type": "Document", "frameId": "frame-sid-tab1", "response": None},
            },
        )
    )
    assert driver._status("sid-tab1", "", "", 0) is None
    assert driver._status("sid-tab1", "", "frame-sid-tab1", 0) is None


@pytest.mark.parametrize("failing_method", ["Page.enable", "Network.enable"])
def test_chromium_enable_session_retries_after_transient_error(failing_method: str) -> None:
    browser = CdpBrowser()
    browser.tabs["tab2"] = "https://shop.test/"
    failed_once = False

    def answer(method: str, params: dict[str, Any], session_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        nonlocal failed_once
        if method == failing_method and session_id == "sid-tab2" and not failed_once:
            failed_once = True
            return [], {"error": {"code": -32000, "message": "transient error"}}
        return browser(method, params, session_id)

    channel = CdpScripted(answer)
    driver = bb.ChromiumDriver(channel, pid=5151, kind="edge")
    driver.begin()

    assert failed_once
    assert "sid-tab2" not in driver._enabled_sessions
    assert "tab2" not in driver._frames
    assert "sid-home" in driver._enabled_sessions

    before_retry = len(channel.sent)
    assert driver._attach("tab2") == "sid-tab2"
    retried = [(r["method"], r.get("sessionId")) for r in channel.sent[before_retry:]]
    assert ("Page.enable", "sid-tab2") in retried
    assert ("Network.enable", "sid-tab2") in retried
    assert ("Page.getFrameTree", "sid-tab2") in retried
    assert "sid-tab2" in driver._enabled_sessions
    assert driver._frames["tab2"] == "frame-sid-tab2"


def test_chromium_stale_attached_event_dropped_after_detach() -> None:
    browser = CdpBrowser()
    browser.tabs["tab2"] = "https://shop.test/"

    def answer(method: str, params: dict[str, Any], session_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        events, result = browser(method, params, session_id)
        if method == "Target.setAutoAttach":
            events.append({"method": "Target.detachedFromTarget", "params": {"sessionId": "sid-tab2"}})
        return events, result

    channel = CdpScripted(answer)
    driver = bb.ChromiumDriver(channel, pid=5151, kind="edge")
    driver.begin()

    assert "tab2" not in driver._sessions
    assert "sid-tab2" not in driver._session_targets
    assert "sid-tab2" not in driver._enabled_sessions
    assert "tab2" not in driver._frames
    assert "home" in driver._sessions
    assert "sid-home" in driver._enabled_sessions
    assert not [r for r in channel.sent if r.get("sessionId") == "sid-tab2"]


def test_chromium_enable_session_skips_mark_when_detached_in_flight() -> None:
    browser = CdpBrowser()
    browser.tabs["tab2"] = "https://shop.test/"

    def answer(method: str, params: dict[str, Any], session_id: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        events, result = browser(method, params, session_id)
        if method == "Network.enable" and session_id == "sid-tab2":
            events.append({"method": "Target.detachedFromTarget", "params": {"sessionId": "sid-tab2"}})
        return events, result

    channel = CdpScripted(answer)
    driver = bb.ChromiumDriver(channel, pid=5151, kind="edge")
    driver.begin()

    assert "tab2" not in driver._sessions
    assert "sid-tab2" not in driver._session_targets
    assert "sid-tab2" not in driver._enabled_sessions
    assert "tab2" not in driver._frames


def test_chromium_click_rejects_offscreen_or_occluded_link() -> None:
    assert "window.innerWidth" in bb._CDP_LOCATE
    assert "window.innerHeight" in bb._CDP_LOCATE
    assert "document.elementFromPoint" in bb._CDP_LOCATE

    browser = CdpBrowser()
    bridge, channel = cdp_bridge_for(browser)
    bridge.open("https://x.test/")
    cases = [
        ({"x": -10.0, "y": 20.0, "w": 40.0, "h": 20.0, "inView": False, "hit": False}, "outside"),
        ({"x": 40.0, "y": 20.0, "w": 40.0, "h": 20.0, "inView": True, "hit": False}, "covered"),
        ({"x": 40.0, "y": 20.0, "w": 40.0, "h": 20.0}, "outside"),
    ]
    for payload, expected in cases:
        browser.locate_json = json.dumps(payload)
        with pytest.raises(BridgeError, match=expected):
            bridge.click("tab1", Link("0", "Next", "https://x.test/next"))
    assert "Input.dispatchMouseEvent" not in channel.methods()


def test_chromium_404_fails_macro_row_and_close_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    edge_window = window("A page - Microsoft Edge", "msedge.exe", pid=5151, hwnd=701)
    browser = CdpBrowser(statuses=(404,), click_statuses=(404,), click_iframe_status=200)
    bridge, channel = cdp_bridge_for(browser)
    desk, _, _ = web_desk(monkeypatch, bridge, "open https://shop.test/")  # type: ignore[arg-type]  # real Bridge
    monkeypatch.setattr(webdesk.windows, "list_windows", lambda own=frozenset(): [edge_window])
    monkeypatch.setattr(webdesk.windows, "describe", lambda hwnd: edge_window)
    with pytest.raises(StepError, match="returned 404") as caught:
        desk.open_address("https://shop.test/")
    assert not caught.value.fatal

    browser2 = CdpBrowser(
        statuses=(200,),
        click_statuses=(404,),
        click_iframe_status=200,
        links_json=json.dumps(
            [{"i": 0, "name": "Result", "href": "https://r.test/", "main": True, "heading": True, "shown": True}]
        ),
    )
    bridge2, channel2 = cdp_bridge_for(browser2)
    desk2, _, told = web_desk(monkeypatch, bridge2, "open https://shop.test/")  # type: ignore[arg-type]  # real Bridge
    monkeypatch.setattr(webdesk.windows, "list_windows", lambda own=frozenset(): [edge_window])
    monkeypatch.setattr(webdesk.windows, "describe", lambda hwnd: edge_window)
    desk2.open_address("https://shop.test/")
    browser2.on_click = lambda: browser2.tabs.__setitem__("tab2", "https://r.test/")
    with pytest.raises(StepError, match="returned 404") as caught2:
        desk2.click_result()
    assert not caught2.value.fatal

    channel2.gone = True
    monkeypatch.setattr(desk2, "_front_browser", lambda: edge_window)
    desk2._uia = type(  # type: ignore[assignment]  # minimal fake UIA for fallback test
        "FakeUia",
        (),
        {"address": lambda self, hwnd: "https://shop.test/", "links": lambda self, hwnd: ([], ())},
    )()
    with pytest.raises(StepError, match="no result link"):
        desk2.click_result()
    assert any("closed" in line for line in told)
    assert desk2._bridge is None
    assert not channel.closed


def test_devtools_active_port_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    port_file = tmp_path / bb.DEVTOOLS_PORT_FILE
    port_file.write_text("54321\n/devtools/browser/abc-123_DEF.4\n", encoding="utf-8")
    assert bb._devtools_endpoint(port_file, lambda: None) == (54321, "/devtools/browser/abc-123_DEF.4")

    for bad in (
        "0\n/devtools/browser/abc\n",
        "70000\n/devtools/browser/abc\n",
        "notaport\n/devtools/browser/abc\n",
        "54321\n/devtools/page/abc\n",
        "54321\n/devtools/browser/../secret\n",
        "54321\n/devtools/browser/..\n",
        "54321\n/devtools/browser/.\n",
        "54321\n/devtools/browser/abc?x=1\n",
    ):
        port_file.write_text(bad, encoding="utf-8")
        with pytest.raises(BridgeError):
            bb._devtools_endpoint(port_file, lambda: None)

    monkeypatch.setattr(bb, "START_S", 0.35)
    for incomplete in ("", "54321\n"):
        port_file.write_text(incomplete, encoding="utf-8")
        with pytest.raises(BridgeError, match="incomplete"):
            bb._devtools_endpoint(port_file, lambda: None)

    port_file.write_bytes(b"\xff\xfe\x00\x01")
    with pytest.raises(BridgeError, match="not valid"):
        bb._devtools_endpoint(port_file, lambda: None)

    # Partial write that finishes before START_S succeeds instead of failing immediately.
    monkeypatch.setattr(bb, "START_S", 1.5)
    port_file.write_text("54321\n", encoding="utf-8")
    checks = 0

    def finish_write() -> None:
        nonlocal checks
        checks += 1
        if checks == 2:
            port_file.write_text("54321\n/devtools/browser/late-ok\n", encoding="utf-8")

    assert bb._devtools_endpoint(port_file, finish_write) == (54321, "/devtools/browser/late-ok")

    monkeypatch.setattr(bb, "START_S", 0.3)
    with pytest.raises(BridgeError, match="did not open its port"):
        bb._devtools_endpoint(tmp_path / "missing", lambda: None)


def test_verify_loopback_listener_accepts_loopback_and_rejects_other_interfaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def make_proc(conns: list[Any] | Exception) -> Any:
        def get_conns(self: Any, kind: str = "tcp") -> list[Any]:
            if isinstance(conns, Exception):
                raise conns
            return conns

        return type(
            "Proc",
            (),
            {"pid": 1234, "net_connections": get_conns, "children": lambda self, recursive=True: []},
        )()

    # Positive controls via fake psutil: loopback IPv4 and IPv6 listening sockets pass.
    for ok_ip in ("127.0.0.1", "::1"):
        addr = type("Addr", (), {"ip": ok_ip, "port": 55555})()
        conn = type("Conn", (), {"status": bb.psutil.CONN_LISTEN, "laddr": addr})()
        monkeypatch.setattr(bb.psutil, "Process", lambda pid, c=conn: make_proc([c]))
        bb._verify_loopback_listener(1234, 55555)

    # Negative control: listening on 0.0.0.0 or a LAN IP must be rejected.
    for bad_ip in ("0.0.0.0", "::", "192.168.1.5"):  # noqa: S104 - synthetic test address
        addr = type("Addr", (), {"ip": bad_ip, "port": 55555})()
        conn = type("Conn", (), {"status": bb.psutil.CONN_LISTEN, "laddr": addr})()
        monkeypatch.setattr(bb.psutil, "Process", lambda pid, c=conn: make_proc([c]))
        with pytest.raises(BridgeError, match="this computer only"):
            bb._verify_loopback_listener(1234, 55555)

    # Fail-closed controls: errors or missing listener must raise BridgeError.
    for err in (RuntimeError("GetExtendedTcpTable failed"), bb.psutil.AccessDenied(pid=1234)):
        monkeypatch.setattr(bb.psutil, "Process", lambda pid, e=err: make_proc(e))
        with pytest.raises(BridgeError, match="could not verify"):
            bb._verify_loopback_listener(1234, 55555)

    monkeypatch.setattr(bb.psutil, "Process", lambda pid: make_proc([]))
    with pytest.raises(BridgeError, match="could not verify"):
        bb._verify_loopback_listener(1234, 55555)

    def no_proc(pid: int) -> Any:
        raise bb.psutil.NoSuchProcess(pid)

    monkeypatch.setattr(bb.psutil, "Process", no_proc)
    with pytest.raises(BridgeError, match="could not verify"):
        bb._verify_loopback_listener(1234, 55555)


def test_verify_loopback_listener_real_socket_probe() -> None:
    # Real socket test: confirm loopback verification when the OS exposes the TCP table, or fail closed if restricted.
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)
    try:
        port = int(sock.getsockname()[1])
        try:
            bb.psutil.Process(os.getpid()).net_connections(kind="tcp")
        except (bb.psutil.Error, OSError, RuntimeError):
            with pytest.raises(BridgeError, match="could not verify"):
                bb._verify_loopback_listener(os.getpid(), port)
            pytest.skip("psutil cannot inspect the TCP table in this restricted environment")
        bb._verify_loopback_listener(os.getpid(), port)
        candidates = {
            info[4][0]
            for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
            if isinstance(info[4][0], str) and not info[4][0].startswith("127.")
        }
        for other_ip in candidates:
            probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            probe.settimeout(0.5)
            try:
                with pytest.raises(OSError):
                    probe.connect((other_ip, port))
            finally:
                probe.close()
    finally:
        sock.close()


@pytest.mark.parametrize("kind", ["firefox", "edge"])
def test_driver_start_cleans_up_process_when_check_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: bb.ConcreteBrowser
) -> None:
    class Stopped(Exception):
        pass

    ended: list[int] = []
    dummy = type("DummyProc", (), {"pid": 99999})()
    monkeypatch.setattr(bb.subprocess, "Popen", lambda *a, **k: dummy)
    monkeypatch.setattr(bb, "_end_tree", lambda pid: ended.append(pid))

    def stop_now() -> None:
        raise Stopped("user stopped")

    with pytest.raises(Stopped):
        Bridge.start(tmp_path / f"{kind}.exe", tmp_path / f"profile-{kind}", kind=kind, check=stop_now)
    assert ended == [99999]


def test_chromium_start_flags_and_password_saving_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen_args: list[str] = []

    def capture(args: list[str], **_kwargs: Any) -> Any:
        seen_args.extend(args)
        raise OSError("not started in this test")

    monkeypatch.setattr(bb.subprocess, "Popen", capture)
    profile = tmp_path / "edge-profile"
    with pytest.raises(OSError, match="not started"):
        Bridge.start(tmp_path / "msedge.exe", profile, kind="edge", headless=True)

    assert "--headless=new" in seen_args
    assert f"--user-data-dir={profile}" in seen_args
    assert "--remote-debugging-port=0" in seen_args
    assert "--remote-debugging-address=127.0.0.1" in seen_args
    assert "--remote-allow-origins=" in seen_args
    assert "--no-first-run" in seen_args
    assert "--no-default-browser-check" in seen_args
    assert "--disable-sync" in seen_args
    assert "--password-store=basic" in seen_args

    prefs = json.loads((profile / "Default" / "Preferences").read_text("utf-8"))
    assert prefs["credentials_enable_service"] is False
    assert prefs["profile"]["password_manager_enabled"] is False


def test_chromium_version_reads_version_subfolder_without_launching(tmp_path: Path) -> None:
    exe = tmp_path / "msedge.exe"
    exe.write_bytes(b"")
    (tmp_path / "158.0.1.0").mkdir()
    (tmp_path / "159.0.4402.55").mkdir()
    assert bb.chromium_version(exe) == 159


def test_resolve_browser_auto_order_and_profiles(tmp_path: Path) -> None:
    ff_profile = tmp_path / "browser-profile"
    ff_exe, edge_exe, chrome_exe = Path("firefox.exe"), Path("msedge.exe"), Path("chrome.exe")

    def pick(
        setting: bb.BrowserKind, *, ff: Path | None, edge: Path | None, chrome: Path | None
    ) -> tuple[str, Path] | None:
        return bb.resolve_browser(
            setting,
            firefox_profile=ff_profile,
            find_firefox_fn=lambda: ff,
            find_edge_fn=lambda: edge,
            find_chrome_fn=lambda: chrome,
        )

    assert pick("auto", ff=ff_exe, edge=edge_exe, chrome=chrome_exe) == ("edge", edge_exe)
    assert pick("auto", ff=ff_exe, edge=None, chrome=chrome_exe) == ("chrome", chrome_exe)
    assert pick("auto", ff=ff_exe, edge=None, chrome=None) == ("firefox", ff_exe)
    ff_profile.mkdir()
    assert pick("auto", ff=ff_exe, edge=edge_exe, chrome=chrome_exe) == ("firefox", ff_exe)
    assert pick("edge", ff=ff_exe, edge=edge_exe, chrome=chrome_exe) == ("edge", edge_exe)
    assert pick("chrome", ff=ff_exe, edge=edge_exe, chrome=None) is None
    assert pick("firefox", ff=None, edge=edge_exe, chrome=chrome_exe) is None

    assert bb.bridge_profile("firefox") == paths.BROWSER_PROFILE
    assert bb.bridge_profile("edge") == paths.EDGE_PROFILE
    assert bb.bridge_profile("chrome") == paths.CHROME_PROFILE
    assert len({paths.BROWSER_PROFILE, paths.EDGE_PROFILE, paths.CHROME_PROFILE}) == 3


def test_bridge_browser_config_validation_and_restart_flag() -> None:
    assert Config().bridge_browser == "auto"
    for choice in ("auto", "firefox", "edge", "chrome"):
        assert Config(bridge_browser=choice).bridge_browser == choice  # type: ignore[arg-type]  # loop literal
    assert "bridge_browser" in RESTART_REQUIRED_KEYS
    with pytest.raises(ValueError, match="bridge_browser"):
        Config(bridge_browser="brave")  # type: ignore[arg-type]  # negative validation test


@pytest.mark.parametrize(("kind", "label"), [("edge", "Microsoft Edge"), ("chrome", "Google Chrome")])
def test_session_starts_selected_chromium_browser(
    monkeypatch: pytest.MonkeyPatch, kind: bb.ConcreteBrowser, label: str
) -> None:
    started: list[tuple[Path, Path, str]] = []

    def fake_start(exe: Path, profile: Path, *, kind: str = "firefox", **_k: Any) -> Any:
        started.append((exe, profile, kind))
        return FakeBridge()

    session = object.__new__(Session)
    session.config = Config(browser_bridge="own-profile", bridge_browser=kind)
    session.audit, session.guard, session.waiver = Noting(), Calm(), Waiver()  # type: ignore[assignment]  # fakes
    session._bridge, session._bridge_declined = None, False
    monkeypatch.setattr(session_module, "resolve_browser", lambda setting, **_k: (kind, Path(f"{kind}.exe")))
    monkeypatch.setattr(session_module.Bridge, "start", fake_start)
    ui = Answering(yes=True)
    assert session.browser_bridge(ui, lambda _t: None) is not None
    assert label in ui.asked[0].why
    assert started == [(Path(f"{kind}.exe"), bb.bridge_profile(kind), kind)]


@pytest.mark.parametrize(
    ("setting", "kind", "exe", "version", "level"),
    [
        ("edge", "edge", Path("msedge.exe"), 159, "ok"),
        ("edge", "edge", Path("msedge.exe"), 90, "problem"),
        ("edge", "edge", Path("msedge.exe"), 180, "note"),
        ("chrome", "chrome", Path("chrome.exe"), 159, "ok"),
        ("chrome", "chrome", None, 0, "problem"),
    ],
)
def test_doctor_checks_edge_and_chrome(
    monkeypatch: pytest.MonkeyPatch,
    setting: bb.BrowserKind,
    kind: bb.ConcreteBrowser,
    exe: Path | None,
    version: int,
    level: str,
) -> None:
    monkeypatch.setattr(doctor, "resolve_browser", lambda s: (kind, exe) if exe else None)
    config = Config(browser_bridge="own-profile", bridge_browser=setting)
    (finding,) = doctor.check_bridge(config, exe, version, kind=kind if exe else None)
    assert finding.level == level


def test_settings_window_exposes_and_saves_bridge_browser(tmp_path: Path) -> None:
    from PySide6.QtWidgets import QApplication

    from openskydive import theme
    from openskydive.settings_panel import SettingsWindow

    app = QApplication.instance() or QApplication([])
    assert app is not None
    config_path = tmp_path / "config.toml"
    win = SettingsWindow(
        theme.DAY,
        Config(browser_bridge="own-profile", bridge_browser="edge"),
        config_path=config_path,
        voices=(),
        microphones=(),
        loaded_summary="ok",
    )
    try:
        items = [win.bridge_browser_combo.itemText(i) for i in range(win.bridge_browser_combo.count())]
        assert items == ["auto", "firefox", "edge", "chrome"]
        assert win.bridge_browser_combo.currentText() == "edge"
        win.bridge_browser_combo.setCurrentText("chrome")
        assert win._collect_changes()["bridge_browser"] == "chrome"
    finally:
        win.close()


def _chromium_web_pages_cannot_connect(ws_url: str) -> None:
    """A page in any browser sends an Origin header; Chromium rejects it when --remote-allow-origins= is empty."""
    with pytest.raises(InvalidHandshake):
        connect(ws_url, proxy=None, open_timeout=10, origin=Origin("https://evil.test"))


@pytest.mark.live
@pytest.mark.timeout(180)
@pytest.mark.parametrize("kind", ["edge", "chrome"])
def test_live_bridge_against_a_real_chromium(site: str, tmp_path: Path, kind: bb.ConcreteBrowser) -> None:
    exe = bb.find_browser(kind)
    if exe is None:
        pytest.skip(f"{kind} is not installed")
    profile = tmp_path / f"profile-{kind}"
    bridge = Bridge.start(exe, profile, kind=kind, headless=True)
    try:
        assert bridge.version >= bb.MIN_CHROMIUM
        port, path = bb._devtools_endpoint(profile / bb.DEVTOOLS_PORT_FILE, lambda: None)
        bb._verify_loopback_listener(bridge.pid, port)
        _chromium_web_pages_cannot_connect(f"ws://127.0.0.1:{port}{path}")
        visit = bridge.open(f"{site}/")
        assert (visit.status, visit.title) == (200, "Test results")
        assert "Price: 12.50 EUR" in bridge.text(visit.context)
        chosen = pick_link(bridge.links(visit.context), "", visit.url)
        assert chosen is not None
        assert chosen.name == "First real result"
        bridge.settle(visit.context)
        reached = bridge.click(visit.context, chosen)
        assert (reached.url, reached.status, reached.title) == (f"{site}/result", 200, "The result")
        missing = bridge.open(f"{site}/missing")
        assert missing.status == 404
        bridge.close(missing.context)
    finally:
        bridge.stop()
    assert not bridge.alive
    with pytest.raises(BridgeGone):
        bridge.open(f"{site}/")
