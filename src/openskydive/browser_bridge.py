"""Bridge to the OpenSkyDive browser: Firefox in a profile of its own, driven over WebDriver BiDi (CR9).

Entry points: :meth:`Bridge.start` starts Firefox with ``--remote-debugging-port 0`` and connects to it;
:meth:`Bridge.open`, :meth:`Bridge.links`, :meth:`Bridge.click`, :meth:`Bridge.text`, :meth:`Bridge.title`,
:meth:`Bridge.address`, :meth:`Bridge.settle` and :meth:`Bridge.close` are all that web steps can do through it;
:func:`pick_link` chooses the link to click; :func:`find_firefox` and :func:`firefox_version` serve the doctor.

Assumptions and limits:

- Firefox writes its listening address into ``WebDriverBiDiServer.json`` in the profile. On Windows it writes nothing to
  stderr, so that file is the only source (Firefox 162, checked on 17 December 2026).
- Firefox listens on 127.0.0.1, on a port that the system picks, only while OpenSkyDive keeps it running, and accepts
  one session: while OpenSkyDive holds it, no other program can drive this browser through the port. Web pages cannot
  connect at all: browsers send an Origin header, and Firefox refuses connections that carry one (both checked live).
- No call runs script that a macro, a model or a page supplied. The few scripts here are fixed constants that read the
  page (title, text, links, load state) or scroll a chosen link into view. Clicks are real pointer input inside the
  page, so the page sees them like a person's.
- Every wait has a deadline and calls ``check`` (the guard) between looks, so "stop" or taking over the mouse ends it.
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
import os
import re
import subprocess
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urldefrag

import psutil
from websockets.exceptions import ConnectionClosed, InvalidHandshake
from websockets.sync.client import ClientConnection, connect

from openskydive.pages import not_a_result
from openskydive.state import word_list

log = logging.getLogger(__name__)

# The bridge needs network events and pointer input on elements, which Firefox has had since 129. Versions after the
# one it was tested with are tried, and the doctor says that they are untested.
MIN_FIREFOX, TESTED_FIREFOX = 129, 162
START_S, CALL_S, LOAD_S, LINK_S = 30.0, 20.0, 45.0, 12.0
# A page counts as still when no response has come in for this long, or after STILL_S at the latest.
QUIET_S, STILL_S = 0.6, 8.0
MAX_MESSAGE = 16 * 2**20
MAX_TEXT = 2_000_000
MAX_LINKS = 1500
EVENTS_KEPT = 500
SERVER_FILE = "WebDriverBiDiServer.json"
ERROR_PAGES = ("about:neterror", "about:certerror", "about:blocked")
# The profile is OpenSkyDive's alone: it keeps no passwords and sends no reports.
PREFERENCES = (
    'user_pref("signon.rememberSignons", false);',
    'user_pref("browser.shell.checkDefaultBrowser", false);',
    'user_pref("datareporting.policy.dataSubmissionEnabled", false);',
    'user_pref("toolkit.telemetry.enabled", false);',
    'user_pref("browser.aboutwelcome.enabled", false);',
)

_STATE = "[document.readyState, location.href]"
_TITLE = "document.title"
_TEXT = f"(document.body ? document.body.innerText : '').slice(0, {MAX_TEXT})"
# Every link with what the bridge needs to judge it, as [element, JSON] pairs in reading order.
_LINKS = (
    "(() => {"
    " const aside = 'nav,header,footer,aside,[role=navigation],[role=banner],[role=contentinfo],[role=search],"
    "[role=complementary]';"
    " const heading = 'h1,h2,h3,h4,h5,h6,[role=heading]';"
    ' const ad = \'[data-text-ad],[data-ad],[data-ad-slot],[aria-label="Ads" i],[aria-label="Sponsored" i],'
    '[aria-label^="Advertisement" i],.ad,.ads,.sponsored,#tads,#bottomads,ins.adsbygoogle\';'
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
_INTO_VIEW = "(a) => a.scrollIntoView({block: 'center', inline: 'nearest'})"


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
    """The websocket to Firefox as a :class:`Channel`."""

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


class Bridge:
    """A session with the OpenSkyDive browser. Not thread-safe: one macro run uses it at a time."""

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
    ) -> Bridge:
        """Start Firefox in ``profile`` with the bridge on, and connect to it.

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
        bridge = cls(_Socket(socket), pid=process.pid)
        try:
            bridge.begin()
        except BridgeError:
            bridge.stop()
            raise
        return bridge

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

    # --- pages -------------------------------------------------------------------------------------------------------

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

    # --- protocol ----------------------------------------------------------------------------------------------------

    def _loaded(self, context: str, check: Callable[[], None], away_from: str = "about:blank") -> str:
        """Wait until the new page in ``context`` has loaded, and return its address.

        ``away_from`` is the address of the page before, which also reads as loaded until the new one replaces it.
        """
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


def _value_of(result: dict[str, Any]) -> dict[str, Any]:
    """Return the value that a script produced.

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


def find_firefox() -> Path | None:
    """Return where Firefox is installed, or ``None``."""
    roots = [os.environ.get(name, "") for name in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA")]
    for root in filter(None, roots):
        path = Path(root) / "Mozilla Firefox" / "firefox.exe"
        if path.is_file():
            return path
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
