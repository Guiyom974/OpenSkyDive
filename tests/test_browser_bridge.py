"""Tests for the bridge to the OpenSkyDive browser (CR9).

Unit tests drive :class:`Bridge` through a scripted channel that answers like Firefox did in a recorded session
(17 December 2026, Firefox 162). The live tests start a headless Firefox in a throwaway profile against a test server
on 127.0.0.1; they need Firefox and run with ``pytest -m live``.
"""

from __future__ import annotations

import http.server
import json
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
from openskydive import doctor, webdesk
from openskydive import session as session_module
from openskydive.browser_bridge import Bridge, BridgeError, BridgeGone, Link, pick_link
from openskydive.config import Config
from openskydive.desktop import Question
from openskydive.geometry import Rect
from openskydive.pages import Page
from openskydive.policy import Policy
from openskydive.session import Session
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
            self.on_click()
        return [], {}


def bridge_for(browser: Browser) -> tuple[Bridge, Scripted]:
    channel = Scripted(browser)
    bridge = Bridge(channel, pid=1)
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
        bridge._call("browsingContext.getTree", {}, timeout=0.05)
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
    bridge._tops()
    assert len(bridge._events) == bb.EVENTS_KEPT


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


class Answering:
    """The bar: answers every question with ``yes`` and notes it."""

    def __init__(self, yes: bool = True) -> None:
        self.yes = yes
        self.asked: list[Question] = []

    def confirm(self, question: Question) -> bool:
        self.asked.append(question)
        return self.yes

    def waiting(self) -> None:
        pass

    def highlight(self, rect: Rect, *also: Rect) -> None:
        pass

    def annotate(self, rect: Rect, style: str, label: str) -> None:
        pass

    def clear_annotations(self) -> None:
        pass

    def show_numbers(self, rects: Any) -> None:
        pass


def web_desk(
    monkeypatch: pytest.MonkeyPatch, bridge: FakeBridge | None, said: str = "", yes: bool = True
) -> tuple[WebDesk, Answering, list[str]]:
    """Build a WebDesk without Windows behind it, using ``bridge``."""
    desk = object.__new__(WebDesk)
    ui, told = Answering(yes), []
    desk._policy, desk._ui, desk._guard = Policy(said), ui, Calm()
    desk._editors, desk._own_tabs, desk._own_pids = {}, set(), frozenset()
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
    return session


def test_with_the_bridge_off_nothing_is_asked() -> None:
    ui = Answering()
    assert bare_session("off").browser_bridge(ui, lambda text: None) is None
    assert ui.asked == []


def test_a_no_holds_until_the_next_start(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "find_firefox", lambda: Path("firefox.exe"))
    session, ui = bare_session("own-profile"), Answering(yes=False)
    assert session.browser_bridge(ui, lambda text: None) is None
    assert session.browser_bridge(ui, lambda text: None) is None
    assert len(ui.asked) == 1


def test_a_bridge_that_does_not_start_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(*args: Any, **kwargs: Any) -> Bridge:
        raise BridgeError("the OpenSkyDive browser did not start")

    monkeypatch.setattr(session_module, "find_firefox", lambda: Path("firefox.exe"))
    monkeypatch.setattr(session_module.Bridge, "start", fails)
    told: list[str] = []
    assert bare_session("own-profile").browser_bridge(Answering(), told.append) is None
    assert any("did not start" in line for line in told)


def test_without_firefox_the_user_is_told(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_module, "find_firefox", lambda: None)
    told: list[str] = []
    ui = Answering()
    assert bare_session("own-profile").browser_bridge(ui, told.append) is None
    assert ui.asked == [] and "not installed" in told[0]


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
    monkeypatch.setattr(doctor, "find_firefox", lambda: None)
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
