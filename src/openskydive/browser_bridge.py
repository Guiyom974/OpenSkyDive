"""Bridge to the OpenSkyDive browser: Firefox (WebDriver BiDi, CR9) or Edge/Chrome (CDP, CR16).

Entry points: :meth:`Bridge.start` starts the selected browser in a profile of its own and wraps either
:class:`FirefoxDriver` or :class:`ChromiumDriver` behind the :class:`Driver` protocol; :meth:`Bridge.open`,
:meth:`Bridge.links`, :meth:`Bridge.click`, :meth:`Bridge.text`, :meth:`Bridge.title`, :meth:`Bridge.address`,
:meth:`Bridge.settle` and :meth:`Bridge.close` are all that web steps can do through it; :func:`pick_link` chooses
the link to click; :func:`resolve_browser`, :func:`bridge_profile`, :func:`find_firefox`, :func:`find_edge`,
:func:`find_chrome`, :func:`find_browser`, :func:`firefox_version`, :func:`chromium_version` and
:func:`browser_version` serve session startup and the doctor.

Assumptions and limits:

- Firefox writes its listening address into ``WebDriverBiDiServer.json`` in the profile. On Windows it writes nothing to
  stderr, so that file is the only source (Firefox 162, checked on 17 December 2026).
- Edge and Chrome write their debugging port and browser WebSocket path into ``DevToolsActivePort`` in the profile.
  Chromium is started with ``--remote-debugging-port=0``, ``--remote-debugging-address=127.0.0.1``,
  ``--remote-allow-origins=`` (empty allow-list so web pages carrying an Origin header are rejected),
  ``--user-data-dir=<own profile>``, ``--no-first-run``, ``--no-default-browser-check``, ``--disable-sync``, and
  ``--password-store=basic`` with password saving turned off in ``Default/Preferences``.
- Both browsers listen on 127.0.0.1 only, on a port that the system picks, only while OpenSkyDive keeps them running.
  The listener check verifies via psutil that the debugging port is never bound to a non-loopback address.
- No call runs script that a macro, a model or a page supplied. The few scripts here are fixed constants that read the
  page (title, text, links, load state) or scroll/locate a chosen link using data arguments only. Clicks are real
  pointer/mouse input inside the page, so the page sees them like a person's.
- Every wait has a deadline and calls ``check`` (the guard) between looks, so "stop" or taking over the mouse ends it.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import math
import os
import re
import subprocess
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol
from urllib.parse import urldefrag

import psutil
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.sync.client import ClientConnection, connect

from openskydive.pages import not_a_result
from openskydive.paths import BROWSER_PROFILE, CHROME_PROFILE, EDGE_PROFILE
from openskydive.state import word_list

log = logging.getLogger(__name__)

BrowserKind = Literal["auto", "firefox", "edge", "chrome"]
ConcreteBrowser = Literal["firefox", "edge", "chrome"]

BROWSER_NAMES: dict[ConcreteBrowser, str] = {
    "firefox": "Firefox",
    "edge": "Microsoft Edge",
    "chrome": "Google Chrome",
}

# The bridge needs network events and pointer input on elements, which Firefox has had since 129. Versions after the
# one it was tested with are tried, and the doctor says that they are untested.
MIN_FIREFOX, TESTED_FIREFOX = 129, 162
# Chromium 109 introduced --headless=new and supports flattened CDP sessions, Network.responseReceived and mouse input.
MIN_CHROMIUM, TESTED_CHROMIUM = 109, 159
START_S, CALL_S, LOAD_S, LINK_S = 30.0, 20.0, 45.0, 12.0
# A page counts as still when no response has come in for this long, or after STILL_S at the latest.
QUIET_S, STILL_S = 0.6, 8.0
MAX_MESSAGE = 16 * 2**20
MAX_TEXT = 2_000_000
MAX_LINKS = 1500
EVENTS_KEPT = 500
SERVER_FILE = "WebDriverBiDiServer.json"
DEVTOOLS_PORT_FILE = "DevToolsActivePort"
ERROR_PAGES = ("about:neterror", "about:certerror", "about:blocked", "chrome-error://", "edge-error://")
_DEVTOOLS_PATH = re.compile(r"^/devtools/browser/(?!\.+$)[A-Za-z0-9._-]+$")
# The profile is OpenSkyDive's alone: it keeps no passwords and sends no reports.
PREFERENCES = (
    'user_pref("signon.rememberSignons", false);',
    'user_pref("browser.shell.checkDefaultBrowser", false);',
    'user_pref("datareporting.policy.dataSubmissionEnabled", false);',
    'user_pref("toolkit.telemetry.enabled", false);',
    'user_pref("browser.aboutwelcome.enabled", false);',
)
CHROMIUM_PREFERENCES: dict[str, Any] = {
    "credentials_enable_service": False,
    "profile": {"password_manager_enabled": False},
    "sync": {"has_setup_completed": False},
}

_ASIDE_SEL = (
    "nav,header,footer,aside,[role=navigation],[role=banner],[role=contentinfo],[role=search],[role=complementary]"
)
_HEADING_SEL = "h1,h2,h3,h4,h5,h6,[role=heading]"
_AD_SEL = (
    '[data-text-ad],[data-ad],[data-ad-slot],[aria-label="Ads" i],[aria-label="Sponsored" i],'
    '[aria-label^="Advertisement" i],.ad,.ads,.sponsored,#tads,#bottomads,ins.adsbygoogle'
)
_STATE = "[document.readyState, location.href]"
_TITLE = "document.title"
_TEXT = f"(document.body ? document.body.innerText : '').slice(0, {MAX_TEXT})"
_DOCUMENT = "document"
# Every link with what the bridge needs to judge it, as [element, JSON] pairs in reading order (WebDriver BiDi).
_LINKS = (
    "(() => {"
    f" const aside = '{_ASIDE_SEL}';"
    f" const heading = '{_HEADING_SEL}';"
    f" const ad = '{_AD_SEL}';"
    f" return Array.from(document.querySelectorAll('a[href]')).slice(0, {MAX_LINKS}).map(a => {{"
    "  const r = a.getBoundingClientRect();"
    "  return [a, JSON.stringify({"
    "   name: (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().slice(0, 300),"
    "   href: a.href, rel: String(a.rel || '').toLowerCase(),"
    "   aside: !!a.closest(aside), heading: !!a.closest(heading), main: !!a.closest('main,[role=main]'),"
    "   ad: !!a.closest(ad),"
    "   shown: r.width > 2 && r.height > 2 && getComputedStyle(a).visibility !== 'hidden'})];"
    " });"
    "})()"
)
# Same link extraction for CDP in a single round trip; each item carries its index for _CDP_LOCATE.
_CDP_LINKS = (
    "(() => {"
    f" const aside = '{_ASIDE_SEL}';"
    f" const heading = '{_HEADING_SEL}';"
    f" const ad = '{_AD_SEL}';"
    f" return JSON.stringify(Array.from(document.querySelectorAll('a[href]')).slice(0, {MAX_LINKS}).map((a, i) => {{"
    "  const r = a.getBoundingClientRect();"
    "  return {"
    "   i,"
    "   name: (a.innerText || a.getAttribute('aria-label') || a.title || '').trim().slice(0, 300),"
    "   href: a.href, rel: String(a.rel || '').toLowerCase(),"
    "   aside: !!a.closest(aside), heading: !!a.closest(heading), main: !!a.closest('main,[role=main]'),"
    "   ad: !!a.closest(ad),"
    "   shown: r.width > 2 && r.height > 2 && getComputedStyle(a).visibility !== 'hidden'};"
    " }));"
    "})()"
)
_INTO_VIEW = "(a) => a.scrollIntoView({block: 'center', inline: 'nearest'})"
# Fixed CDP function that verifies href still matches, scrolls into view, and confirms the centre is visible and hit.
_CDP_LOCATE = (
    "function(index, href) {"
    " const all = document.querySelectorAll('a[href]');"
    " const a = all[index];"
    " if (!a || a.href !== href) return null;"
    " a.scrollIntoView({block: 'center', inline: 'nearest'});"
    " const r = a.getBoundingClientRect();"
    " const x = r.left + r.width / 2;"
    " const y = r.top + r.height / 2;"
    " if (r.width <= 0 || r.height <= 0)"
    " return JSON.stringify({x, y, w: r.width, h: r.height, inView: false, hit: false});"
    " const inView = x >= 0 && x < window.innerWidth && y >= 0 && y < window.innerHeight;"
    " const el = inView ? document.elementFromPoint(x, y) : null;"
    " const hit = !!(el && a.contains(el));"
    " return JSON.stringify({x, y, w: r.width, h: r.height, inView, hit});"
    "}"
)


class BridgeError(RuntimeError):
    """A call through the bridge did not work, such as for a tab that the user closed."""


class BridgeGone(BridgeError):  # noqa: N818 - reads as a state, like "Stopped" elsewhere in the app
    """The browser or the connection to it is gone; web steps go on through UI Automation."""


class Channel(Protocol):
    """A connection that carries text messages both ways; tests replace the websocket with a script."""

    def send(self, message: str) -> None:
        """Send one message."""

    def receive(self, timeout: float) -> str:
        """Return the next message.

        Raises:
            TimeoutError: if none comes within ``timeout`` seconds.
            BridgeGone: if the connection is closed.
        """

    def close(self) -> None:
        """Close the connection."""


class _Socket:
    """A loopback websocket as a :class:`Channel`."""

    def __init__(self, socket: ClientConnection) -> None:
        self._socket = socket

    def send(self, message: str) -> None:
        try:
            self._socket.send(message)
        except (ConnectionClosed, OSError) as exc:
            raise BridgeGone("the OpenSkyDive browser is closed") from exc

    def receive(self, timeout: float) -> str:
        try:
            message = self._socket.recv(timeout)
        except (ConnectionClosed, OSError) as exc:
            raise BridgeGone("the OpenSkyDive browser is closed") from exc
        return message if isinstance(message, str) else message.decode("utf-8", errors="replace")

    def close(self) -> None:
        self._socket.close()


@dataclass(frozen=True)
class Visit:
    """A page that was opened or reached by a click. ``status`` is the HTTP status; ``None`` without a response."""

    context: str
    url: str
    status: int | None
    title: str


@dataclass(frozen=True)
class Link:
    """A link on a page, with where it sits. ``ref`` identifies the element for the click."""

    ref: str
    name: str
    href: str
    rel: str = ""
    aside: bool = False
    heading: bool = False
    main: bool = False
    ad: bool = False
    shown: bool = True


def _nothing() -> None:
    """Stand in for the guard where nothing can stop a wait."""


class Driver(Protocol):
    """Browser-specific transport behind :class:`Bridge` (WebDriver BiDi for Firefox, CDP for Edge/Chrome)."""

    pid: int
    version: int
    home: str

    @property
    def alive(self) -> bool:
        """Whether the browser is still reachable as far as the last call knows."""

    def begin(self) -> None:
        """Open the browser session, validate the version, and record the initial tab."""

    def stop(self) -> None:
        """Close the browser and terminate its processes."""

    def open(self, url: str, check: Callable[[], None] = _nothing) -> Visit:
        """Open ``url`` in a new tab in front and wait until it has loaded."""

    def click(self, context: str, link: Link, check: Callable[[], None] = _nothing) -> Visit:
        """Click ``link`` with pointer/mouse input and wait for the resulting page."""

    def settle(self, context: str, check: Callable[[], None] = _nothing) -> None:
        """Wait until the page has loaded and network responses have paused."""

    def text(self, context: str) -> str:
        """Return the visible page text up to :data:`MAX_TEXT` characters."""

    def title(self, context: str) -> str:
        """Return the page title."""

    def address(self, context: str) -> str:
        """Return the current address of ``context``."""

    def links(self, context: str) -> list[Link]:
        """Return the page links in reading order with structure and ad markers."""

    def activate(self, context: str) -> None:
        """Bring the tab to the front of its window."""

    def close(self, context: str) -> None:
        """Close a tab opened by the bridge; the initial tab stays open."""


class Bridge:
    """Common facade over a browser :class:`Driver`. Not thread-safe: one macro run uses it at a time."""

    def __init__(self, driver: Driver) -> None:
        """Wrap an initialized ``driver``; call :meth:`begin` before issuing page operations."""
        self._driver = driver

    @classmethod
    def start(
        cls,
        executable: Path,
        profile: Path,
        *,
        kind: ConcreteBrowser = "firefox",
        headless: bool = False,
        check: Callable[[], None] = _nothing,
    ) -> Bridge:
        """Start the selected browser in ``profile`` with its automation port on loopback only.

        Args:
            executable: Path to ``firefox.exe``, ``msedge.exe``, or ``chrome.exe``.
            profile: Dedicated OpenSkyDive profile directory (never the user's everyday profile).
            kind: Browser family to launch (``"firefox"``, ``"edge"``, or ``"chrome"``).
            headless: Start without a visible window (used by live tests).
            check: Guard callback invoked while waiting for the debugging port.

        Raises:
            BridgeError: if the browser fails to start, binds outside 127.0.0.1, or is too old.
        """
        driver: Driver
        if kind == "firefox":
            driver = FirefoxDriver.start(executable, profile, headless=headless, check=check)
        else:
            driver = ChromiumDriver.start(executable, profile, kind=kind, headless=headless, check=check)
        return cls(driver)

    @property
    def pid(self) -> int:
        """Process ID of the running browser."""
        return self._driver.pid

    @property
    def version(self) -> int:
        """Major version of the running browser."""
        return self._driver.version

    @property
    def home(self) -> str:
        """Identifier of the initial tab that stays open."""
        return self._driver.home

    @property
    def alive(self) -> bool:
        """Whether the browser is still there, as far as the last call knows."""
        return self._driver.alive

    def begin(self) -> None:
        """Open the session and remember the first tab."""
        self._driver.begin()

    def stop(self) -> None:
        """Close the browser and end its processes. Safe to call more than once."""
        self._driver.stop()

    def open(self, url: str, check: Callable[[], None] = _nothing) -> Visit:
        """Open ``url`` in a new tab in front and wait until it has loaded."""
        return self._driver.open(url, check)

    def click(self, context: str, link: Link, check: Callable[[], None] = _nothing) -> Visit:
        """Click ``link`` like a mouse would, and wait for the page it opens."""
        return self._driver.click(context, link, check)

    def settle(self, context: str, check: Callable[[], None] = _nothing) -> None:
        """Wait until the page has loaded and no response came for :data:`QUIET_S`; :data:`STILL_S` at most."""
        self._driver.settle(context, check)

    def text(self, context: str) -> str:
        """Return the text of the page as the browser lays it out, up to :data:`MAX_TEXT` characters."""
        return self._driver.text(context)

    def title(self, context: str) -> str:
        """Return the title of the page."""
        return self._driver.title(context)

    def address(self, context: str) -> str:
        """Return the address of the page in this tab."""
        return self._driver.address(context)

    def links(self, context: str) -> list[Link]:
        """Return the links of the page in reading order, with whether each is in navigation, a heading or an ad."""
        return self._driver.links(context)

    def activate(self, context: str) -> None:
        """Bring the tab to the front of its window."""
        self._driver.activate(context)

    def close(self, context: str) -> None:
        """Close a tab that was opened here; the first tab stays."""
        self._driver.close(context)


class FirefoxDriver:
    """WebDriver BiDi driver for Firefox in a profile of its own (CR9)."""

    def __init__(self, channel: Channel, *, pid: int = 0) -> None:
        """Use ``channel``; :meth:`begin` opens the session. ``pid`` is the browser's, to end it in :meth:`stop`."""
        self._channel = channel
        self._ids = itertools.count(1)
        # Responses that the browser reported, numbered in arrival order, to find the status of a page.
        self._events: deque[tuple[int, dict[str, Any]]] = deque(maxlen=EVENTS_KEPT)
        self._received = 0
        self._gone = False
        self.pid = pid
        self.version = 0
        # The first tab is never closed: closing the last tab would end Firefox.
        self.home = ""

    @classmethod
    def start(
        cls, firefox: Path, profile: Path, *, headless: bool = False, check: Callable[[], None] = _nothing
    ) -> FirefoxDriver:
        """Start Firefox in ``profile`` with WebDriver BiDi on loopback only, and connect to it.

        Raises:
            BridgeError: if it does not start, listens elsewhere than on 127.0.0.1, or is too old.
        """
        profile.mkdir(parents=True, exist_ok=True)
        preferences = profile / "user.js"
        if not preferences.exists():
            preferences.write_text("\n".join(PREFERENCES) + "\n", encoding="utf-8")
        server = profile / SERVER_FILE
        server.unlink(missing_ok=True)
        arguments = [str(firefox), "--new-instance", "--profile", str(profile), "--remote-debugging-port", "0"]
        if headless:
            arguments.insert(1, "--headless")
        # Fixed program and arguments of our own; no shell.
        process = subprocess.Popen(  # noqa: S603
            arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            port = _port_from(server, check)
            socket = connect(
                f"ws://127.0.0.1:{port}/session", proxy=None, compression=None, max_size=MAX_MESSAGE, open_timeout=10
            )
        except (BridgeError, OSError, InvalidHandshake) as exc:
            _end_tree(process.pid)
            raise BridgeError("the OpenSkyDive browser did not start") from exc
        except BaseException:
            # Ensure Stopped / KeyboardInterrupt / unexpected errors never leave an orphan browser process.
            _end_tree(process.pid)
            raise
        driver = cls(_Socket(socket), pid=process.pid)
        try:
            driver.begin()
        except BaseException:
            driver.stop()
            raise
        return driver

    @property
    def alive(self) -> bool:
        """Whether the browser is still there, as far as the last call knows."""
        return not self._gone

    def begin(self) -> None:
        """Open the session and remember the first tab.

        Raises:
            BridgeError: if the browser refuses, or is older than :data:`MIN_FIREFOX`.
        """
        capabilities = self._call("session.new", {"capabilities": {}}).get("capabilities", {})
        # Firefox on Windows starts through a launcher that ends at once; the browser itself has another number.
        self.pid = int(capabilities.get("moz:processID") or self.pid)
        self.version = _major(str(capabilities.get("browserVersion", "")))
        if self.version < MIN_FIREFOX:
            raise BridgeError(f"Firefox {self.version} is too old for the bridge; {MIN_FIREFOX} or later is needed")
        self._call("session.subscribe", {"events": ["network.responseCompleted"]})
        tops = self._tops()
        self.home = tops[0]["context"] if tops else ""

    def stop(self) -> None:
        """Close the browser and end its processes. Safe to call more than once."""
        if not self._gone:
            with contextlib.suppress(BridgeError):
                self._call("browser.close", {}, timeout=10)
        self._gone = True
        with contextlib.suppress(OSError, ConnectionClosed):
            self._channel.close()
        if self.pid:
            _end_tree(self.pid)

    def open(self, url: str, check: Callable[[], None] = _nothing) -> Visit:
        """Open ``url`` in a new tab in front and wait until it has loaded.

        Raises:
            BridgeError: if it does not load within :data:`LOAD_S` seconds.
        """
        context = str(self._call("browsingContext.create", {"type": "tab"}).get("context", ""))
        navigation = self._call("browsingContext.navigate", {"context": context, "url": url, "wait": "none"})
        address = self._loaded(context, check)
        wanted = navigation.get("navigation")
        status = self._status(lambda event: event.get("navigation") == wanted)
        return Visit(context, address, status, self.title(context))

    def click(self, context: str, link: Link, check: Callable[[], None] = _nothing) -> Visit:
        """Click ``link`` like a mouse would, and wait for the page it opens, in this tab or a new one.

        Raises:
            BridgeError: if nothing opens within :data:`LINK_S` seconds.
        """
        before = {top["context"] for top in self._tops()}
        old = self.address(context)
        mark = self._received
        element = {"sharedId": link.ref}
        self._call(
            "script.callFunction",
            {
                "functionDeclaration": _INTO_VIEW,
                "arguments": [element],
                "target": {"context": context},
                "awaitPromise": False,
                "resultOwnership": "none",
            },
        )
        press = [
            {"type": "pointerMove", "x": 0, "y": 0, "origin": {"type": "element", "element": element}},
            {"type": "pointerDown", "button": 0},
            {"type": "pointerUp", "button": 0},
        ]
        pointer = {"type": "pointer", "id": "openskydive", "parameters": {"pointerType": "mouse"}, "actions": press}
        self._call("input.performActions", {"context": context, "actions": [pointer]})
        self._call("input.releaseActions", {"context": context})
        target = self._where_it_went(context, before, old, check)
        address = self._loaded(target, check, old if target == context else "about:blank")
        status = self._status(lambda event: event.get("context") == target and bool(event.get("navigation")), mark)
        return Visit(target, address, status, self.title(target))

    def _where_it_went(self, context: str, before: set[str], old: str, check: Callable[[], None]) -> str:
        deadline = time.monotonic() + LINK_S
        while time.monotonic() < deadline:
            check()
            time.sleep(0.25)
            tops = self._tops()
            if new := [top["context"] for top in tops if top["context"] not in before]:
                self.activate(new[0])
                return new[0]
            if any(top["context"] == context and top.get("url") != old for top in tops):
                return context
        raise BridgeError("nothing opened after the click")

    def settle(self, context: str, check: Callable[[], None] = _nothing) -> None:
        """Wait until the page has loaded and no response came for :data:`QUIET_S`; :data:`STILL_S` at most."""
        deadline = time.monotonic() + STILL_S
        last, since = self._received, time.monotonic()
        while time.monotonic() < deadline:
            check()
            state = self._read(context, _STATE)
            if self._received != last:
                last, since = self._received, time.monotonic()
            if isinstance(state, list) and state[:1] == ["complete"] and time.monotonic() - since >= QUIET_S:
                return
            time.sleep(0.2)

    def text(self, context: str) -> str:
        """Return the text of the page as the browser lays it out, up to :data:`MAX_TEXT` characters."""
        text = self._read(context, _TEXT)
        return text if isinstance(text, str) else ""

    def title(self, context: str) -> str:
        """Return the title of the page."""
        title = self._read(context, _TITLE)
        return title if isinstance(title, str) else ""

    def address(self, context: str) -> str:
        """Return the address of the page in this tab.

        Raises:
            BridgeError: if the tab is gone.
        """
        found = self._call("browsingContext.getTree", {"root": context, "maxDepth": 0}).get("contexts", [])
        if not found:
            raise BridgeError("the tab was closed")
        return str(found[0].get("url", ""))

    def links(self, context: str) -> list[Link]:
        """Return the links of the page in reading order, with whether each is in navigation, a heading or an ad."""
        result = self._call("script.evaluate", self._script(context, _LINKS))
        found: list[Link] = []
        for item in _value_of(result).get("value") or []:
            pair = item.get("value") if isinstance(item, dict) else None
            if not isinstance(pair, list) or len(pair) != 2:
                continue
            node, info = pair
            ref = node.get("sharedId") if isinstance(node, dict) else None
            try:
                data = json.loads(info.get("value", "")) if isinstance(info, dict) else None
            except json.JSONDecodeError:
                continue
            if ref and isinstance(data, dict):
                found.append(_link(str(ref), data))
        return found

    def activate(self, context: str) -> None:
        """Bring the tab to the front of its window."""
        self._call("browsingContext.activate", {"context": context})

    def close(self, context: str) -> None:
        """Close a tab that was opened here; the first tab stays."""
        if context and context != self.home:
            self._call("browsingContext.close", {"context": context})

    def _loaded(self, context: str, check: Callable[[], None], away_from: str = "about:blank") -> str:
        """Wait until the new page in ``context`` has loaded, and return its address."""
        deadline = time.monotonic() + LOAD_S
        while time.monotonic() < deadline:
            check()
            try:
                state = self._read(context, _STATE)
            except BridgeGone:
                raise
            except BridgeError:
                # While a page is replaced, the old document is gone before the new one can be read.
                state = None
            if (
                isinstance(state, list)
                and len(state) == 2
                and state[0] == "complete"
                and state[1] not in {"", away_from}
            ):
                return str(state[1])
            time.sleep(0.2)
        raise BridgeError("the page did not finish loading")

    def _status(self, fits: Callable[[dict[str, Any]], bool], after: int = 0) -> int | None:
        """Return the status of the last response that ``fits``, after redirects; ``None`` if there is none."""
        for number, event in reversed(self._events):
            params = event.get("params", {})
            if number > after and fits(params):
                status = params.get("response", {}).get("status")
                return int(status) if isinstance(status, int) else None
        return None

    def _tops(self) -> list[dict[str, Any]]:
        contexts = self._call("browsingContext.getTree", {"maxDepth": 0}).get("contexts", [])
        return [c for c in contexts if isinstance(c, dict) and "context" in c]

    @staticmethod
    def _script(context: str, expression: str) -> dict[str, Any]:
        return {
            "expression": expression,
            "target": {"context": context},
            "awaitPromise": False,
            "resultOwnership": "none",
            # Elements come back as references only, not with their content.
            "serializationOptions": {"maxDomDepth": 0},
        }

    def _read(self, context: str, expression: str) -> Any:
        """Run one of the fixed scripts above and return its result as plain Python."""
        return _plain(_value_of(self._call("script.evaluate", self._script(context, expression))))

    def _call(self, method: str, params: dict[str, Any], timeout: float = CALL_S) -> dict[str, Any]:
        """Send one command and return its result; events that come in meanwhile are kept.

        Raises:
            BridgeGone: if the connection is closed.
            BridgeError: if the browser reports an error or does not answer within ``timeout`` seconds.
        """
        if self._gone:
            raise BridgeGone("the OpenSkyDive browser is closed")
        number = next(self._ids)
        deadline = time.monotonic() + timeout
        try:
            self._channel.send(json.dumps({"id": number, "method": method, "params": params}))
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                message = json.loads(self._channel.receive(left))
                if not isinstance(message, dict):
                    continue
                if message.get("type") == "event":
                    if message.get("method") == "network.responseCompleted":
                        self._received += 1
                        self._events.append((self._received, message))
                    continue
                if message.get("id") == number:
                    break
        except BridgeGone:
            self._gone = True
            raise
        except TimeoutError as exc:
            raise BridgeError(f"the browser did not answer in time ({method})") from exc
        except json.JSONDecodeError as exc:
            raise BridgeError("the browser sent something unreadable") from exc
        if message.get("type") == "error":
            raise BridgeError(f"{message.get('error', 'error')}: {str(message.get('message', ''))[:200]}")
        result = message.get("result")
        return result if isinstance(result, dict) else {}


class ChromiumDriver:
    """Chrome DevTools Protocol driver for Edge and Chrome in a profile of their own (CR16)."""

    def __init__(self, channel: Channel, *, pid: int = 0, kind: ConcreteBrowser = "edge") -> None:
        """Use ``channel``; :meth:`begin` opens the session. ``pid`` is used to stop the browser process tree."""
        self._channel = channel
        self._kind = kind
        self._ids = itertools.count(1)
        self._events: deque[tuple[int, dict[str, Any]]] = deque(maxlen=EVENTS_KEPT)
        self._sessions: dict[str, str] = {}
        self._session_targets: dict[str, str] = {}
        self._enabled_sessions: set[str] = set()
        self._pending_attached: deque[dict[str, Any]] = deque()
        self._frames: dict[str, str] = {}
        self._received = 0
        self._gone = False
        self.pid = pid
        self.version = 0
        self.home = ""

    @classmethod
    def start(
        cls,
        executable: Path,
        profile: Path,
        *,
        kind: ConcreteBrowser = "edge",
        headless: bool = False,
        check: Callable[[], None] = _nothing,
    ) -> ChromiumDriver:
        """Start Edge or Chrome in ``profile`` with CDP on loopback only, and connect to it.

        Raises:
            BridgeError: if it does not start, exposes a non-loopback listener, or is too old.
        """
        _write_chromium_preferences(profile)
        port_file = profile / DEVTOOLS_PORT_FILE
        port_file.unlink(missing_ok=True)
        arguments = _chromium_arguments(executable, profile, headless=headless)
        # Fixed program and arguments of our own; no shell.
        process = subprocess.Popen(  # noqa: S603
            arguments, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        try:
            port, path = _devtools_endpoint(port_file, check)
            _verify_loopback_listener(process.pid, port)
            socket = connect(
                f"ws://127.0.0.1:{port}{path}", proxy=None, compression=None, max_size=MAX_MESSAGE, open_timeout=10
            )
        except (BridgeError, OSError, InvalidHandshake) as exc:
            _end_tree(process.pid)
            raise BridgeError("the OpenSkyDive browser did not start") from exc
        except BaseException:
            # Ensure Stopped / KeyboardInterrupt / unexpected errors never leave an orphan browser process.
            _end_tree(process.pid)
            raise
        driver = cls(_Socket(socket), pid=process.pid, kind=kind)
        try:
            driver.begin()
        except BaseException:
            driver.stop()
            raise
        return driver

    @property
    def alive(self) -> bool:
        """Whether the browser is still there, as far as the last call knows."""
        return not self._gone

    def begin(self) -> None:
        """Check the Chromium version and record the initial page target.

        Raises:
            BridgeError: if the browser is older than :data:`MIN_CHROMIUM`.
        """
        info = self._call("Browser.getVersion", {})
        self.version = _chromium_major(str(info.get("product", "")))
        label = BROWSER_NAMES.get(self._kind, "Chromium")
        if self.version < MIN_CHROMIUM:
            raise BridgeError(f"{label} {self.version} is too old for the bridge; {MIN_CHROMIUM} or later is needed")
        self._call(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True},
        )
        self._drain_attached()
        targets = self._page_targets()
        self.home = targets[0]["targetId"] if targets else ""

    def stop(self) -> None:
        """Close the browser and end its processes. Safe to call more than once."""
        if not self._gone:
            with contextlib.suppress(BridgeError):
                self._call("Browser.close", {}, timeout=10)
        self._gone = True
        with contextlib.suppress(OSError, ConnectionClosed):
            self._channel.close()
        if self.pid:
            _end_tree(self.pid)

    def open(self, url: str, check: Callable[[], None] = _nothing) -> Visit:
        """Open ``url`` in a new tab in front and wait until it has loaded.

        Raises:
            BridgeError: if the tab cannot be created or does not load within :data:`LOAD_S` seconds.
        """
        target_id = str(self._call("Target.createTarget", {"url": "about:blank"}).get("targetId", ""))
        if not target_id:
            raise BridgeError("the browser did not open a new tab")
        self._drain_attached()
        session_id = self._attach(target_id)
        mark = self._received
        navigation = self._call("Page.navigate", {"url": url}, session_id=session_id)
        if error_text := str(navigation.get("errorText", "")).strip():
            return Visit(target_id, f"chrome-error://{error_text}", None, "")
        frame_id = str(navigation.get("frameId", ""))
        loader_id = str(navigation.get("loaderId", ""))
        if frame_id:
            self._frames[target_id] = frame_id
        address = self._loaded(target_id, check)
        status = self._status(session_id, loader_id, frame_id, mark)
        return Visit(target_id, address, status, self.title(target_id))

    def click(self, context: str, link: Link, check: Callable[[], None] = _nothing) -> Visit:
        """Locate ``link``, scroll it into view, dispatch real mouse events, and wait for the next page.

        Raises:
            BridgeError: if the link reference is invalid, the element moved, or nothing opens in time.
        """
        index = _link_index(link.ref)
        session_id = self._attach(context)
        before = {target["targetId"] for target in self._page_targets()}
        old = self.address(context)
        mark = self._received
        point = self._locate_link(session_id, index, link.href)
        x, y = point
        self._call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, session_id=session_id)
        self._call(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1},
            session_id=session_id,
        )
        self._call(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1},
            session_id=session_id,
        )
        target = self._where_it_went(context, before, old, check)
        target_session = self._attach(target)
        address = self._loaded(target, check, old if target == context else "about:blank")
        status = self._status(target_session, "", self._frames.get(target, ""), mark)
        return Visit(target, address, status, self.title(target))

    def settle(self, context: str, check: Callable[[], None] = _nothing) -> None:
        """Wait until the page has loaded and no response came for :data:`QUIET_S`; :data:`STILL_S` at most."""
        deadline = time.monotonic() + STILL_S
        last, since = self._received, time.monotonic()
        while time.monotonic() < deadline:
            check()
            state = self._read(context, _STATE)
            if self._received != last:
                last, since = self._received, time.monotonic()
            if isinstance(state, list) and state[:1] == ["complete"] and time.monotonic() - since >= QUIET_S:
                return
            time.sleep(0.2)

    def text(self, context: str) -> str:
        """Return the text of the page as the browser lays it out, up to :data:`MAX_TEXT` characters."""
        text = self._read(context, _TEXT)
        return text if isinstance(text, str) else ""

    def title(self, context: str) -> str:
        """Return the title of the page."""
        title = self._read(context, _TITLE)
        return title if isinstance(title, str) else ""

    def address(self, context: str) -> str:
        """Return the address of the page in this tab.

        Raises:
            BridgeError: if the tab is gone.
        """
        for target in self._page_targets():
            if target.get("targetId") == context:
                return str(target.get("url", ""))
        raise BridgeError("the tab was closed")

    def links(self, context: str) -> list[Link]:
        """Return the links of the page in reading order, with whether each is in navigation, a heading or an ad."""
        raw = self._read(context, _CDP_LINKS)
        if not isinstance(raw, str):
            return []
        try:
            items = json.loads(raw)
        except json.JSONDecodeError:
            return []
        if not isinstance(items, list):
            return []
        found: list[Link] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            index = item.get("i")
            if isinstance(index, bool) or not isinstance(index, int) or not (0 <= index < MAX_LINKS):
                continue
            found.append(_link(str(index), item))
        return found

    def activate(self, context: str) -> None:
        """Bring the tab to the front of its window."""
        self._call("Target.activateTarget", {"targetId": context})

    def close(self, context: str) -> None:
        """Close a tab that was opened here; the first tab stays."""
        if context and context != self.home:
            self._call("Target.closeTarget", {"targetId": context})
            session_id = self._sessions.pop(context, None)
            if session_id:
                self._session_targets.pop(session_id, None)
                self._enabled_sessions.discard(session_id)
            self._frames.pop(context, None)

    def _attach(self, target_id: str) -> str:
        self._drain_attached()
        if existing := self._sessions.get(target_id):
            if existing not in self._enabled_sessions:
                self._enable_session(target_id, existing)
            elif not self._frames.get(target_id):
                self._record_main_frame(target_id, existing)
            return existing
        session_id = str(
            self._call("Target.attachToTarget", {"targetId": target_id, "flatten": True}).get("sessionId", "")
        )
        if not session_id:
            raise BridgeError("the browser did not attach to the tab")
        self._sessions[target_id] = session_id
        self._session_targets[session_id] = target_id
        self._enable_session(target_id, session_id)
        return session_id

    def _enable_session(self, target_id: str, session_id: str) -> None:
        if session_id in self._enabled_sessions:
            return
        self._call("Page.enable", {}, session_id=session_id)
        self._call("Network.enable", {}, session_id=session_id)
        # Mark enabled only after both succeed so transient errors are retried on the next _attach(),
        # and skip if the session detached while those calls were in flight.
        if self._session_targets.get(session_id) != target_id:
            return
        self._enabled_sessions.add(session_id)
        self._record_main_frame(target_id, session_id)

    def _record_main_frame(self, target_id: str, session_id: str) -> None:
        tree = self._call("Page.getFrameTree", {}, session_id=session_id)
        frame_tree = tree.get("frameTree")
        frame = frame_tree.get("frame") if isinstance(frame_tree, dict) else None
        frame_id = frame.get("id") if isinstance(frame, dict) else None
        if isinstance(frame_id, str) and frame_id:
            self._frames[target_id] = frame_id

    def _drain_attached(self) -> None:
        while self._pending_attached:
            params = self._pending_attached.popleft()
            session_id = str(params.get("sessionId", ""))
            info = params.get("targetInfo")
            target_id = str(info.get("targetId", "")) if isinstance(info, dict) else ""
            target_type = info.get("type") if isinstance(info, dict) else ""
            waiting = params.get("waitingForDebugger") is True
            if not session_id:
                continue
            try:
                if target_type == "page" and target_id:
                    self._sessions[target_id] = session_id
                    self._session_targets[session_id] = target_id
                    self._enable_session(target_id, session_id)
            except BridgeGone:
                raise
            except BridgeError:
                log.debug("failed to enable auto-attached target %s", target_id or session_id)
            finally:
                if waiting:
                    try:
                        self._call("Runtime.runIfWaitingForDebugger", {}, session_id=session_id)
                    except BridgeGone:
                        raise
                    except BridgeError:
                        log.debug("failed to resume waiting target %s", target_id or session_id)

    def _locate_link(self, session_id: str, index: int, href: str) -> tuple[float, float]:
        doc = self._call("Runtime.evaluate", {"expression": _DOCUMENT, "returnByValue": False}, session_id=session_id)
        object_id = str(doc.get("result", {}).get("objectId", "")) if isinstance(doc.get("result"), dict) else ""
        if not object_id:
            raise BridgeError("the link could not be found")
        try:
            located = self._call(
                "Runtime.callFunctionOn",
                {
                    "objectId": object_id,
                    "functionDeclaration": _CDP_LOCATE,
                    "arguments": [{"value": index}, {"value": href}],
                    "returnByValue": True,
                    "awaitPromise": False,
                },
                session_id=session_id,
            )
        finally:
            if not self._gone:
                try:
                    self._call("Runtime.releaseObject", {"objectId": object_id}, session_id=session_id)
                except BridgeGone:
                    raise
                except BridgeError:
                    log.debug("failed to release remote document handle")
        raw = _cdp_value(located)
        if not isinstance(raw, str):
            raise BridgeError("the link is no longer on the page")
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BridgeError("the link position was unreadable") from exc
        if not isinstance(data, dict):
            raise BridgeError("the link is no longer on the page")
        x, y, w, h = data.get("x"), data.get("y"), data.get("w"), data.get("h")
        if (
            not isinstance(x, int | float)
            or isinstance(x, bool)
            or not isinstance(y, int | float)
            or isinstance(y, bool)
            or not isinstance(w, int | float)
            or isinstance(w, bool)
            or not isinstance(h, int | float)
            or isinstance(h, bool)
            or not all(math.isfinite(v) for v in (x, y, w, h))
        ):
            raise BridgeError("the link position was unreadable")
        if w <= 0 or h <= 0:
            raise BridgeError("the link is not visible on the page")
        if data.get("inView") is not True:
            raise BridgeError("the link is outside the visible area")
        if data.get("hit") is not True:
            raise BridgeError("the link is covered by another element")
        return float(x), float(y)

    def _where_it_went(self, context: str, before: set[str], old: str, check: Callable[[], None]) -> str:
        deadline = time.monotonic() + LINK_S
        while time.monotonic() < deadline:
            check()
            time.sleep(0.25)
            targets = self._page_targets()
            self._drain_attached()
            if new := [target["targetId"] for target in targets if target["targetId"] not in before]:
                self.activate(new[0])
                return new[0]
            if any(target["targetId"] == context and target.get("url") != old for target in targets):
                return context
        raise BridgeError("nothing opened after the click")

    def _loaded(self, context: str, check: Callable[[], None], away_from: str = "about:blank") -> str:
        deadline = time.monotonic() + LOAD_S
        while time.monotonic() < deadline:
            check()
            try:
                state = self._read(context, _STATE)
            except BridgeGone:
                raise
            except BridgeError:
                state = None
            if (
                isinstance(state, list)
                and len(state) == 2
                and state[0] == "complete"
                and state[1] not in {"", away_from}
            ):
                return str(state[1])
            time.sleep(0.2)
        raise BridgeError("the page did not finish loading")

    def _status(self, session_id: str, loader_id: str, frame_id: str, after: int = 0) -> int | None:
        for number, event in reversed(self._events):
            if event.get("sessionId") != session_id:
                continue
            params = event.get("params", {})
            if not isinstance(params, dict) or params.get("type") != "Document":
                continue
            if loader_id:
                matched = params.get("loaderId") == loader_id
            else:
                ev_frame = params.get("frameId")
                matched = number > after and bool(frame_id) and ev_frame == frame_id
            if matched:
                response = params.get("response")
                if not isinstance(response, dict):
                    continue
                status = response.get("status")
                return int(status) if isinstance(status, int) and not isinstance(status, bool) else None
        return None

    def _page_targets(self) -> list[dict[str, Any]]:
        infos = self._call("Target.getTargets", {}).get("targetInfos", [])
        return [t for t in infos if isinstance(t, dict) and t.get("type") == "page" and "targetId" in t]

    def _read(self, context: str, expression: str) -> Any:
        session_id = self._attach(context)
        result = self._call(
            "Runtime.evaluate",
            {"expression": expression, "returnByValue": True, "awaitPromise": False},
            session_id=session_id,
        )
        return _cdp_value(result)

    def _call(
        self,
        method: str,
        params: dict[str, Any],
        *,
        session_id: str = "",
        timeout: float = CALL_S,
    ) -> dict[str, Any]:
        if self._gone:
            raise BridgeGone("the OpenSkyDive browser is closed")
        number = next(self._ids)
        deadline = time.monotonic() + timeout
        payload: dict[str, Any] = {"id": number, "method": method, "params": params}
        if session_id:
            payload["sessionId"] = session_id
        try:
            self._channel.send(json.dumps(payload))
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                message = json.loads(self._channel.receive(left))
                if not isinstance(message, dict):
                    continue
                if "id" not in message and "method" in message:
                    event_method = message.get("method")
                    if event_method == "Network.responseReceived":
                        self._received += 1
                        self._events.append((self._received, message))
                    elif event_method == "Target.attachedToTarget":
                        ev_params = message.get("params")
                        if isinstance(ev_params, dict):
                            sid = ev_params.get("sessionId")
                            info = ev_params.get("targetInfo")
                            tid = info.get("targetId") if isinstance(info, dict) else None
                            if (
                                isinstance(sid, str)
                                and sid
                                and isinstance(tid, str)
                                and tid
                                and isinstance(info, dict)
                                and info.get("type") == "page"
                            ):
                                self._sessions[tid] = sid
                                self._session_targets[sid] = tid
                            self._pending_attached.append(ev_params)
                    elif event_method == "Target.detachedFromTarget":
                        ev_params = message.get("params")
                        if isinstance(ev_params, dict):
                            sid = ev_params.get("sessionId")
                            if isinstance(sid, str) and sid:
                                tid = self._session_targets.pop(sid, None)
                                self._enabled_sessions.discard(sid)
                                # Drop queued attach events for this session so _drain_attached() cannot resurrect it.
                                self._pending_attached = deque(
                                    entry for entry in self._pending_attached if entry.get("sessionId") != sid
                                )
                                if tid and self._sessions.get(tid) == sid:
                                    self._sessions.pop(tid, None)
                                    self._frames.pop(tid, None)
                    elif event_method == "Page.frameNavigated":
                        ev_params = message.get("params")
                        sid = message.get("sessionId")
                        frame = ev_params.get("frame") if isinstance(ev_params, dict) else None
                        if (
                            isinstance(sid, str)
                            and isinstance(frame, dict)
                            and not frame.get("parentId")
                            and isinstance(frame.get("id"), str)
                            and frame["id"]
                            and (tid := self._session_targets.get(sid))
                        ):
                            self._frames[tid] = frame["id"]
                    continue
                if message.get("id") == number:
                    break
        except BridgeGone:
            self._gone = True
            raise
        except TimeoutError as exc:
            raise BridgeError(f"the browser did not answer in time ({method})") from exc
        except json.JSONDecodeError as exc:
            raise BridgeError("the browser sent something unreadable") from exc
        if "error" in message:
            err = message["error"]
            if isinstance(err, dict):
                raise BridgeError(f"{err.get('code', 'error')}: {str(err.get('message', ''))[:200]}")
            raise BridgeError(str(err)[:200])
        result = message.get("result")
        return result if isinstance(result, dict) else {}


def _cdp_value(result: dict[str, Any]) -> Any:
    """Extract the plain Python value returned by CDP ``Runtime.evaluate`` or ``Runtime.callFunctionOn``."""
    if "exceptionDetails" in result:
        raise BridgeError("the page could not be read")
    obj = result.get("result")
    if not isinstance(obj, dict):
        return None
    if "value" in obj:
        return obj["value"]
    return None


def _link_index(ref: str) -> int:
    if not ref.isdigit():
        raise BridgeError("the link reference is not valid")
    index = int(ref)
    if not (0 <= index < MAX_LINKS):
        raise BridgeError("the link reference is not valid")
    return index


def _chromium_arguments(executable: Path, profile: Path, *, headless: bool) -> list[str]:
    args = [
        str(executable),
        f"--user-data-dir={profile}",
        "--remote-debugging-port=0",
        "--remote-debugging-address=127.0.0.1",
        "--remote-allow-origins=",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-sync",
        "--password-store=basic",
    ]
    if headless:
        args.insert(1, "--headless=new")
    return args


def _write_chromium_preferences(profile: Path) -> None:
    default_dir = profile / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    prefs_file = default_dir / "Preferences"
    if not prefs_file.exists():
        prefs_file.write_text(json.dumps(CHROMIUM_PREFERENCES, indent=2) + "\n", encoding="utf-8")


def _devtools_endpoint(port_file: Path, check: Callable[[], None]) -> tuple[int, str]:
    """Wait for Chromium's ``DevToolsActivePort`` file and return ``(port, ws_path)``.

    Raises:
        BridgeError: if the file does not appear in time or contains an invalid port or path.
    """
    deadline = time.monotonic() + START_S
    incomplete = False
    unreadable = False
    while time.monotonic() < deadline:
        check()
        try:
            raw = port_file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            unreadable = True
            time.sleep(0.25)
            continue
        except OSError:
            time.sleep(0.25)
            continue
        unreadable = False
        lines = [line.strip() for line in raw.splitlines() if line.strip()]
        if len(lines) < 2:
            incomplete = True
            time.sleep(0.25)
            continue
        if not lines[0].isdigit():
            raise BridgeError("the browser debugging port is not valid")
        port = int(lines[0])
        if not (0 < port < 65536):
            raise BridgeError("the browser debugging port is out of range")
        path = lines[1]
        if not _DEVTOOLS_PATH.fullmatch(path):
            raise BridgeError("the browser debugging path is not valid")
        return port, path
    if incomplete:
        raise BridgeError("the browser debugging port file is incomplete")
    if unreadable:
        raise BridgeError("the browser debugging port file is not valid")
    raise BridgeError("the browser did not open its port")


def _verify_loopback_listener(pid: int, port: int) -> None:
    """Confirm that ``port`` in ``pid``'s process tree is bound to loopback only.

    Fails closed when the process tree or TCP socket table cannot be inspected, or when no listening socket on ``port``
    is observed on ``127.0.0.1`` or ``::1``.

    Raises:
        BridgeError: if a listening socket binds to a non-loopback address or the listener cannot be verified.
    """
    try:
        root = psutil.Process(pid)
        family = [root, *root.children(recursive=True)]
    except psutil.Error as exc:
        log.warning("could not inspect browser process tree for pid %s: %s", pid, exc)
        raise BridgeError("could not verify that the browser listens on this computer only") from exc
    saw_loopback = False
    read_failed = False
    for proc in family:
        try:
            conns = proc.net_connections(kind="tcp")
        except psutil.NoSuchProcess as exc:
            if proc.pid == pid:
                log.warning("browser process %s exited before listener verification: %s", pid, exc)
                raise BridgeError("could not verify that the browser listens on this computer only") from exc
            log.debug("browser child process %s exited before listener check", proc.pid)
            continue
        except (psutil.Error, OSError, RuntimeError) as exc:
            log.warning("could not inspect TCP listeners for pid %s: %s", proc.pid, exc)
            read_failed = True
            continue
        for conn in conns:
            if conn.status == psutil.CONN_LISTEN and conn.laddr.port == port:
                if conn.laddr.ip not in {"127.0.0.1", "::1"}:
                    raise BridgeError("the browser does not listen on this computer only")
                saw_loopback = True
    if read_failed or not saw_loopback:
        raise BridgeError("could not verify that the browser listens on this computer only")


def _value_of(result: dict[str, Any]) -> dict[str, Any]:
    """Return the value that a BiDi script produced.

    Raises:
        BridgeError: if the script failed on the page.
    """
    if result.get("type") == "exception":
        raise BridgeError("the page could not be read")
    value = result.get("result")
    return value if isinstance(value, dict) else {}


def _plain(value: dict[str, Any]) -> Any:
    """Turn a value as WebDriver BiDi describes it into plain Python; elements and other objects become ``None``."""
    kind = value.get("type")
    if kind in {"string", "boolean"}:
        return value.get("value")
    if kind == "number":
        number = value.get("value")
        return number if isinstance(number, int | float) else None
    if kind == "array":
        return [_plain(item) for item in value.get("value") or [] if isinstance(item, dict)]
    return None


def _link(ref: str, data: dict[str, Any]) -> Link:
    def flag(key: str) -> bool:
        return data.get(key) is True

    return Link(
        ref,
        " ".join(str(data.get("name", "")).split()),
        str(data.get("href", "")),
        str(data.get("rel", "")),
        aside=flag("aside"),
        heading=flag("heading"),
        main=flag("main"),
        ad=flag("ad"),
        shown=flag("shown"),
    )


def pick_link(links: Sequence[Link], name: str, here: str) -> Link | None:
    """Return the link called ``name``, or else the first result of the page at ``here``.

    A result is a link outside navigation, header, footer and side bars, that is no advertisement (by its markers on
    the page, ``rel="sponsored"``, its address or its name) and no jump link. Inside the main part of the page when the
    page marks one; links in a heading come first, as on search engines.
    """
    page = urldefrag(here)[0]
    usable = [
        link
        for link in links
        if link.shown
        and link.name
        and link.href.startswith(("https://", "http://"))
        and urldefrag(link.href)[0] != page
    ]
    if name:
        wanted = word_list(name)
        exact = [link for link in usable if word_list(link.name) == wanted]
        part = [link for link in usable if wanted and set(wanted) <= set(word_list(link.name))]
        return next(iter(exact or part), None)
    results = [
        link
        for link in usable
        if not link.aside
        and not link.ad
        and "sponsored" not in link.rel.split()
        and not not_a_result(link.href, link.name)
    ]
    if any(link.main for link in results):
        results = [link for link in results if link.main]
    return next(iter([link for link in results if link.heading] or results), None)


def _port_from(server: Path, check: Callable[[], None]) -> int:
    """Wait for Firefox to say where it listens, and return the port.

    Raises:
        BridgeError: if it does not within :data:`START_S` seconds, or listens elsewhere than on 127.0.0.1.
    """
    deadline = time.monotonic() + START_S
    while time.monotonic() < deadline:
        check()
        with contextlib.suppress(OSError, ValueError):
            data = json.loads(server.read_text(encoding="utf-8"))
            port = int(data.get("ws_port", 0))
            if data.get("ws_host") != "127.0.0.1":
                raise BridgeError("the browser does not listen on this computer only")
            if 0 < port < 65536:
                return port
        time.sleep(0.25)
    raise BridgeError("the browser did not open its port")


def _end_tree(pid: int, timeout: float = 10.0) -> None:
    """Wait for a browser process that we started to end, then end it and what it started."""
    with contextlib.suppress(psutil.Error):
        process = psutil.Process(pid)
        try:
            process.wait(timeout)
            return
        except psutil.TimeoutExpired:
            family = [*process.children(recursive=True), process]
        for member in family:
            with contextlib.suppress(psutil.Error):
                member.kill()


def _major(version: str) -> int:
    found = re.match(r"\d+", version.strip())
    return int(found[0]) if found else 0


def _chromium_major(product: str) -> int:
    found = re.search(r"/(\d+)", product)
    return int(found[1]) if found else _major(product)


def _find_in_roots(relative: Path, roots: Sequence[str]) -> Path | None:
    for root in filter(None, roots):
        path = Path(root) / relative
        if path.is_file():
            return path
    return None


def find_firefox() -> Path | None:
    """Return where Firefox is installed, or ``None``."""
    roots = [os.environ.get(name, "") for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    return _find_in_roots(Path("Mozilla Firefox") / "firefox.exe", roots)


def find_edge() -> Path | None:
    """Return where Microsoft Edge is installed, or ``None``."""
    roots = [os.environ.get(name, "") for name in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA")]
    return _find_in_roots(Path("Microsoft") / "Edge" / "Application" / "msedge.exe", roots)


def find_chrome() -> Path | None:
    """Return where Google Chrome is installed, or ``None``."""
    roots = [os.environ.get(name, "") for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    return _find_in_roots(Path("Google") / "Chrome" / "Application" / "chrome.exe", roots)


def find_browser(kind: ConcreteBrowser) -> Path | None:
    """Return the executable path for ``kind``, or ``None`` if not installed."""
    if kind == "firefox":
        return find_firefox()
    if kind == "edge":
        return find_edge()
    return find_chrome()


def bridge_profile(kind: ConcreteBrowser) -> Path:
    """Return the dedicated OpenSkyDive profile folder for ``kind``."""
    if kind == "firefox":
        return BROWSER_PROFILE
    if kind == "edge":
        return EDGE_PROFILE
    return CHROME_PROFILE


def resolve_browser(
    setting: BrowserKind,
    *,
    firefox_profile: Path = BROWSER_PROFILE,
    find_firefox_fn: Callable[[], Path | None] = find_firefox,
    find_edge_fn: Callable[[], Path | None] = find_edge,
    find_chrome_fn: Callable[[], Path | None] = find_chrome,
) -> tuple[ConcreteBrowser, Path] | None:
    """Choose which browser the bridge should launch.

    For ``"auto"``, picks Firefox if CR9's profile already exists (and Firefox is installed), then Edge, then Chrome,
    and finally Firefox if it is the only supported browser installed.
    """
    if setting == "firefox":
        path = find_firefox_fn()
        return ("firefox", path) if path is not None else None
    if setting == "edge":
        path = find_edge_fn()
        return ("edge", path) if path is not None else None
    if setting == "chrome":
        path = find_chrome_fn()
        return ("chrome", path) if path is not None else None
    if firefox_profile.is_dir() and (ff := find_firefox_fn()) is not None:
        return ("firefox", ff)
    if (edge := find_edge_fn()) is not None:
        return ("edge", edge)
    if (chrome := find_chrome_fn()) is not None:
        return ("chrome", chrome)
    if (ff := find_firefox_fn()) is not None:
        return ("firefox", ff)
    return None


def firefox_version(firefox: Path) -> int:
    """Return the major version of the Firefox at ``firefox``; 0 if it cannot be told."""
    try:
        # Fixed program and argument; no shell.
        done = subprocess.run(  # noqa: S603
            [str(firefox), "--version"], capture_output=True, text=True, timeout=30, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    found = re.search(r"Firefox\s+(\d+)", done.stdout)
    return int(found[1]) if found else 0


def chromium_version(executable: Path) -> int:
    """Return the major version of Edge/Chrome by reading its versioned folder beside ``executable``.

    Reading the sibling folder avoids launching a browser binary just to inspect its version.
    """
    best = 0
    with contextlib.suppress(OSError):
        for entry in executable.parent.iterdir():
            if entry.is_dir() and (match := re.fullmatch(r"(\d+)\.\d+\.\d+\.\d+", entry.name)):
                best = max(best, int(match[1]))
    return best


def browser_version(kind: ConcreteBrowser, executable: Path) -> int:
    """Return the major version of ``executable`` for the given browser ``kind``."""
    if kind == "firefox":
        return firefox_version(executable)
    return chromium_version(executable)
