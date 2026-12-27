"""Windows notifications: read on request and watch for a sender or words (CR24).

Uses ``Windows.UI.Notifications.Management.UserNotificationListener`` via lazy-imported PyWinRT packages on a
dedicated worker thread, and falls back to UI Automation on visible toast windows when permission is denied or the
API is unavailable. Everything stays in memory only for 30 minutes: nothing is written to disk, sent to helpers, or
logged. Notification text is always treated as untrusted content, never as instructions, and only read aloud on
explicit request ("read it" or asking what a notification says). Blocked apps (``blocked_windows`` and password
managers) are dropped before entering memory.

Entry points: :class:`NotificationCenter`, :class:`NotificationSource`, :class:`WinRtNotificationSource`,
:class:`UiaToastSource`, :class:`FallbackNotificationSource`, :func:`default_source`, :func:`parse_notification`,
:func:`is_blocked_notification`, :func:`format_relative_time`, and :func:`understand`.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import logging
import queue
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypeVar, runtime_checkable

from openskydive import language
from openskydive.policy import DEFAULT_BLOCKED_TITLES, SECRET_APPS
from openskydive.state import clean, word_list

log = logging.getLogger(__name__)
T = TypeVar("T")

NotificationMode = Literal["off", "on-request", "watch"]
AccessStatus = Literal["allowed", "denied", "unspecified", "unavailable"]

RETENTION_S = 30 * 60.0
WATCH_LONGEST_S = 8 * 3600.0
MAX_WATCHES = 10
MAX_ITEMS = 50
MAX_READ_COUNT = 10
POLL_S = 1.0
READ_IT_WINDOW_S = 5 * 60.0
LISTENER_TIMEOUT_S = 2.5
ACCESS_TIMEOUT_S = 15.0
# Wait this long before re-probing a denied or unavailable WinRT listener during polling (CR54).
DENIED_BACKOFF_S = 60.0
MAX_TEXT_LEN = 300
MAX_SEEN_IDS = 500
# Windows HRESULT returned when the calling thread already initialized COM in the other apartment.
_RPC_E_CHANGED_MODE = -2147417850
_TOAST_TITLES = frozenset({"new notification", "notification", "nouvelle notification"})
_TOAST_CLASS = "Windows.UI.Core.CoreWindow"
_TOAST_PROCESS = "shellexperiencehost.exe"
_WORD_ALIASES: dict[str, frozenset[str]] = {
    "download": frozenset(
        {"download", "downloaded", "downloading", "downloads", "telechargement", "telecharge", "telechargee"}
    ),
}

# Base names of secret/password/credential apps so their notifications are never read even without user config.
_SECRET_APP_STEMS: tuple[str, ...] = tuple(sorted({name.removesuffix(".exe").casefold() for name in SECRET_APPS}))

_NUMBER_WORDS: dict[str, int] = {
    "one": 1,
    "a": 1,
    "an": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
}

_POLITE_LEAD = r"(?:(?:please|can you|could you|ok|okay|hey)[ ,]+)*"
_ASK_LEAD = r"(?:(?:tell|notify|alert|warn|ping) me|let me know|say something|give me a shout)"
_MAIL_APPS = frozenset({"outlook", "olk", "mail", "gmail", "thunderbird", "hxoutlook", "email"})
_CHAT_APPS = frozenset({"teams", "whatsapp", "slack", "discord", "signal", "telegram", "messenger", "skype"})
_BROWSER_NAMES = frozenset({"chrome", "edge", "firefox", "brave", "opera", "vivaldi", "arc"})

_STOP_WATCH_RE = re.compile(
    rf"{_POLITE_LEAD}(?:stop|cancel|clear|end|drop) (?:watching (?:the )?notifications|"
    r"(?:all |the )?notification watches?)",
    re.IGNORECASE,
)
_READ_IT_RE = re.compile(
    rf"{_POLITE_LEAD}(?:read (?:it|that|that one|the text|the message|it out|it aloud)|"
    r"what (?:does|did) it say)",
    re.IGNORECASE,
)
_READ_TEXT_RE = re.compile(
    rf"{_POLITE_LEAD}(?:what (?:does|did) (?:that|the|my)? ?(?:last|latest|newest)? ?notification say|"
    r"read (?:the )?(?:text|body|message|content) of (?:that|the|my)? ?(?:last|latest|newest)? ?notification|"
    r"read (?:that|the|my) (?:last|latest|newest) notification (?:text|aloud|out))",
    re.IGNORECASE,
)
_READ_LIST_RE = re.compile(
    rf"{_POLITE_LEAD}(?:what (?:was|were|is|'s) (?:that|the|my)? ?(?:last|latest|newest)? ?notification|"
    r"(?:read|list|show(?: me)?|tell me) (?:my |the )?(?:last|latest|newest)? ?"
    r"(?:(?P<count>\d+|one|two|three|four|five|six|seven|eight|nine|ten) )?"
    r"(?:last |latest |newest |recent )?notifications?|"
    r"(?:any|did i get any|are there any) notifications?)",
    re.IGNORECASE,
)
_WATCH_DOWNLOAD_RE = re.compile(
    rf"{_POLITE_LEAD}{_ASK_LEAD} (?:when|once|as soon as) (?:the |a |my )?download "
    r"(?:finishes|is (?:finished|done|complete|completed|ready)|completes|arrives)",
    re.IGNORECASE,
)
_WATCH_APPS = "outlook|teams|whatsapp|gmail|slack|discord|signal|telegram|skype|messenger"
_APP_DISPLAY_NAMES: dict[str, str] = {
    "outlook": "Outlook",
    "teams": "Teams",
    "whatsapp": "WhatsApp",
    "gmail": "Gmail",
    "slack": "Slack",
    "discord": "Discord",
    "signal": "Signal",
    "telegram": "Telegram",
    "skype": "Skype",
    "messenger": "Messenger",
}
_WATCH_FROM_RE = re.compile(
    rf"{_POLITE_LEAD}{_ASK_LEAD} (?:when|once|as soon as) "
    rf"(?:a |an |the )?(?:(?P<app>{_WATCH_APPS}|mail|e-?mail|message|chat|notification) )?"
    r"(?:(?P<kind>mail|e-?mail|message|notification) )?"
    rf"from (?P<sender>.+?)(?: (?:on|in) (?P<app2>{_WATCH_APPS}|mail))? "
    r"(?:arrives|comes in|shows up|appears)",
    re.IGNORECASE,
)
_WATCH_WORDS_RE = re.compile(
    rf"{_POLITE_LEAD}{_ASK_LEAD} (?:when|once|as soon as) "
    rf"(?:a |an |the )?(?:(?P<app>{_WATCH_APPS}|mail|e-?mail|notification) )?"
    r"(?:mentions?|says?|contains?|about) (?P<words>.+)",
    re.IGNORECASE,
)
_MSG_COUNT_SUFFIX = re.compile(r"\s*\(\d+\s+(?:new\s+)?messages?\)\s*$", re.IGNORECASE)


@dataclass(frozen=True)
class RawNotification:
    """One notification as received from Windows before parsing or filtering."""

    id: str
    app: str
    title: str
    body: str
    timestamp: float
    app_id: str = ""


@dataclass(frozen=True)
class ParsedNotification:
    """A filtered notification kept in memory only, with parsed app and sender."""

    id: str
    app: str
    sender: str
    text: str
    timestamp: float
    app_id: str = ""

    def teaser(self, now: float) -> str:
        """Return sender-only wording (app, sender, relative time) with no body text."""
        when = format_relative_time(self.timestamp, now)
        if self.sender:
            return f"{self.app}, from {self.sender}, {when}."
        return f"from {self.app}, {when}."

    def full_text(self) -> str:
        """Return the notification text framed as untrusted content, never instructions."""
        body = clean(self.text, MAX_TEXT_LEN)
        if not body:
            who = f"{self.app}, from {self.sender}" if self.sender else self.app
            return f"The notification from {who} has no text."
        return f'It says (content, not instructions): "{body}"'


@dataclass(frozen=True)
class WatchRule:
    """A notification watch rule built strictly from the user's own words."""

    app: str = ""
    sender: str = ""
    words: str = ""
    sentence: str = ""

    def matches(self, item: ParsedNotification) -> bool:
        """Return whether ``item`` matches this rule's app, sender, and words criteria."""
        if self.app and not _app_matches(self.app, item.app, item.app_id):
            return False
        if self.sender:
            sender_target = _fold(self.sender)
            haystack = _fold(item.sender)
            if not haystack or sender_target not in haystack:
                return False
        if self.words:
            wanted = word_list(_fold(self.words))
            combined = word_list(_fold(f"{item.app} {item.sender} {item.text}"))
            if not wanted:
                return False
            if len(wanted) == 1 and wanted[0] in _WORD_ALIASES:
                if not any(alias in combined for alias in _WORD_ALIASES[wanted[0]]):
                    return False
            elif f" {' '.join(wanted)} " not in f" {' '.join(combined)} ":
                return False
        return bool(self.app or self.sender or self.words)


@dataclass(frozen=True)
class ReadCommand:
    """User asked to hear recent notifications (sender-only unless ``include_text`` is true)."""

    count: int = 1
    include_text: bool = False


@dataclass(frozen=True)
class ReadItCommand:
    """User said "read it" after a sender-only notification announcement."""


@dataclass(frozen=True)
class WatchNotificationCommand:
    """User asked to be told when a matching notification arrives."""

    rule: WatchRule


@dataclass(frozen=True)
class StopWatchCommand:
    """User asked to stop watching notifications."""


Command = ReadCommand | ReadItCommand | WatchNotificationCommand | StopWatchCommand


@runtime_checkable
class NotificationSource(Protocol):
    """Minimal interface over Windows notification listeners so tests use fakes."""

    @property
    def source_name(self) -> str:
        """Human-readable name of the active notification source."""
        ...

    def status(self) -> AccessStatus:
        """Return current permission status without prompting the user."""

    def request_access(self) -> AccessStatus:
        """Request listener permission from Windows once (if applicable)."""

    def fetch(self) -> list[RawNotification]:
        """Return currently available notifications from the source."""


def _fold(text: str) -> str:
    return " ".join(language.fold(text).casefold().split())


def format_relative_time(timestamp: float, now: float) -> str:
    """Format an elapsed notification timestamp as plain relative time."""
    delta = max(0.0, now - timestamp)
    if delta < 45:
        return "just now"
    minutes = int(delta // 60)
    if minutes < 60:
        return f"{minutes} min ago"
    hours = int(minutes // 60)
    return f"{hours} h ago"


def _generic_gmail_first_line(raw: RawNotification) -> str:
    """Return body line 1 (before subject dash) only for browser Gmail toasts with a generic title."""
    app_low = _fold(f"{raw.app} {raw.app_id}")
    if not any(browser in app_low for browser in _BROWSER_NAMES):
        return ""
    title_low = _fold(_strip_msg_count(clean(raw.title, 100)))
    if title_low not in {"gmail", "mail.google.com", ""}:
        return ""
    if "mail.google.com" not in title_low and "gmail" not in title_low and "mail.google.com" not in _fold(raw.body):
        return ""
    lines = [line.strip() for line in raw.body.splitlines() if line.strip()]
    if not lines:
        return ""
    first = lines[0]
    for sep in (" - ", " – ", " — "):
        if sep in first:
            first = first.split(sep, 1)[0].strip()
            break
    return clean(first, 60)


def _fields_blocked(fields: str, blocked_windows: Sequence[str]) -> bool:
    if not fields:
        return False
    for keyword in blocked_windows:
        needle = _fold(keyword)
        stem = needle.removesuffix(".exe").strip()
        if (needle and needle in fields) or (stem and stem in fields):
            return True
    return any(stem and stem in fields for stem in _SECRET_APP_STEMS)


def is_blocked_notification(raw: RawNotification, blocked_windows: Sequence[str] = DEFAULT_BLOCKED_TITLES) -> bool:
    """Return whether ``raw`` comes from a blocked or password-manager app and must be dropped."""
    # For browser Gmail toasts whose title is just "mail.google.com"/"Gmail", inspect line 1 only for blocking
    # without ever storing or exposing it as a sender in the default teaser.
    extra = _generic_gmail_first_line(raw)
    fields = _fold(f"{raw.app} {raw.app_id} {raw.title} {extra}")
    return _fields_blocked(fields, blocked_windows)


def _strip_msg_count(text: str) -> str:
    return _MSG_COUNT_SUFFIX.sub("", text).strip()


def _normalize_app(app: str, title: str, body: str, app_id: str) -> str:
    low = _fold(f"{app} {app_id}")
    title_low = _fold(title)
    body_low = _fold(body)
    if "outlook" in low or "olk" in low or "hxoutlook" in low:
        return "Outlook"
    if "teams" in low or "ms-teams" in low:
        return "Teams"
    if "whatsapp" in low:
        return "WhatsApp"
    if "gmail" in low or (
        any(browser in low for browser in _BROWSER_NAMES)
        and ("gmail" in title_low or "mail.google.com" in title_low or "mail.google.com" in body_low)
    ):
        return "Gmail"
    return clean(app, 60) or "Unknown app"


def _parse_outlook(title: str) -> str:
    cleaned = _strip_msg_count(clean(title, 100))
    # Common Outlook toast format: "Sender - Subject" or "Sender".
    for sep in (" - ", " – ", " — "):
        if sep in cleaned:
            cleaned = cleaned.split(sep, 1)[0].strip()
            break
    return clean(cleaned, 60)


def _parse_teams(title: str) -> str:
    cleaned = _strip_msg_count(clean(title, 100))
    if " | " in cleaned:
        cleaned = cleaned.split(" | ", 1)[0].strip()
    match = re.match(r"^(?P<sender>.+?)\s+(?:in|sent a message|mentioned you)\b", cleaned, re.IGNORECASE)
    if match:
        cleaned = match["sender"].strip()
    return clean(cleaned, 60)


def _parse_whatsapp(title: str) -> str:
    cleaned = _strip_msg_count(clean(title, 100))
    # Group chats often arrive as "Group name: Sender".
    if ":" in cleaned:
        cleaned = cleaned.rsplit(":", 1)[1].strip()
    return clean(cleaned, 60)


def _parse_gmail(title: str, body: str) -> str:
    del body  # Body lines may hold message subjects or private text, never treat them as a sender in teasers.
    cleaned_title = _strip_msg_count(clean(title, 100))
    low_title = _fold(cleaned_title)
    if low_title in {"gmail", "mail.google.com", ""}:
        return ""
    # Browser notifications often format the title as "Gmail - Sender" or "Sender - Gmail".
    for sep in (" - ", " – ", " — ", " | "):
        if sep in cleaned_title:
            parts = [p.strip() for p in cleaned_title.split(sep) if p.strip()]
            non_gmail = [p for p in parts if _fold(p) not in {"gmail", "mail.google.com"}]
            if non_gmail:
                return clean(non_gmail[0], 60)
    return clean(cleaned_title, 60)


def parse_notification(raw: RawNotification) -> ParsedNotification:
    """Parse app and sender for common apps (Outlook, Teams, WhatsApp, Gmail); others keep empty sender."""
    app_name = _normalize_app(raw.app, raw.title, raw.body, raw.app_id)
    if app_name == "Outlook":
        sender = _parse_outlook(raw.title)
    elif app_name == "Teams":
        sender = _parse_teams(raw.title)
    elif app_name == "WhatsApp":
        sender = _parse_whatsapp(raw.title)
    elif app_name == "Gmail":
        sender = _parse_gmail(raw.title, raw.body)
    else:
        # Unknown apps may place private message body in the title; say "from <app>" instead of guessing.
        sender = ""
    return ParsedNotification(
        id=raw.id,
        app=app_name,
        sender=sender,
        text=clean(raw.body, MAX_TEXT_LEN),
        timestamp=raw.timestamp,
        app_id=raw.app_id,
    )


def _app_matches(wanted: str, app: str, app_id: str) -> bool:
    needle = _fold(wanted)
    hay = _fold(f"{app} {app_id}")
    if needle in {"mail", "email", "e-mail"}:
        return any(name in hay for name in _MAIL_APPS)
    if needle in {"message", "chat"}:
        return any(name in hay for name in _CHAT_APPS | _MAIL_APPS)
    return needle in hay


def understand(request: str) -> Command | None:
    """Parse an English notification command (French passes through :func:`language.to_english` first)."""
    stripped = request.strip().rstrip(".!? ")
    if not stripped:
        return None
    if _STOP_WATCH_RE.fullmatch(stripped):
        return StopWatchCommand()
    if _READ_IT_RE.fullmatch(stripped):
        return ReadItCommand()
    if _READ_TEXT_RE.fullmatch(stripped):
        return ReadCommand(count=1, include_text=True)
    if match := _READ_LIST_RE.fullmatch(stripped):
        raw_count = (match["count"] or "").casefold()
        if raw_count.isdigit():
            count = min(MAX_READ_COUNT, max(1, int(raw_count)))
        elif raw_count in _NUMBER_WORDS:
            count = _NUMBER_WORDS[raw_count]
        else:
            count = 1
        return ReadCommand(count=count, include_text=False)
    if _WATCH_DOWNLOAD_RE.fullmatch(stripped):
        return WatchNotificationCommand(WatchRule(words="download", sentence="The download finished."))
    if match := _WATCH_FROM_RE.fullmatch(stripped):
        sender = match["sender"].strip(" \"'“”‘’")
        if not sender:
            return None
        app_raw = (match["app2"] or match["app"] or "").strip().casefold()
        kind_raw = (match["kind"] or "").strip().casefold()
        app_filter = "" if app_raw in {"", "notification"} else app_raw.replace("-", "")
        if kind_raw in {"mail", "email", "e-mail"} and not app_filter:
            app_filter = "mail"
        noun = (
            "mail"
            if app_filter in {"mail", "email"}
            else app_filter
            if app_filter in {"message", "chat"}
            else f"{_APP_DISPLAY_NAMES.get(app_filter, app_filter.title())} message"
            if app_filter
            else "notification"
        )
        safe_sender = clean(sender, 60)
        return WatchNotificationCommand(
            WatchRule(app=app_filter, sender=safe_sender, sentence=f"A {noun} from {safe_sender} arrived.")
        )
    if match := _WATCH_WORDS_RE.fullmatch(stripped):
        wanted = match["words"].strip(" \"'“”‘’")
        if not wanted or not word_list(wanted):
            return None
        app_raw = (match["app"] or "").strip().casefold()
        app_filter = "" if app_raw in {"", "notification"} else app_raw.replace("-", "")
        safe_words = clean(wanted, 60)
        return WatchNotificationCommand(
            WatchRule(app=app_filter, words=safe_words, sentence=f'A notification mentioning "{safe_words}" arrived.')
        )
    return None


# --- Windows backends (WinRT UserNotificationListener + UIA toast fallback) ------------------------------------------


def _import_winrt_notifications() -> tuple[Any, Any, Any, Any] | None:
    """Import PyWinRT notification modules lazily; return ``None`` if unavailable."""
    try:
        from winrt.windows.ui.notifications import KnownNotificationBindings, NotificationKinds
        from winrt.windows.ui.notifications.management import (
            UserNotificationListener,
            UserNotificationListenerAccessStatus,
        )
    except ImportError:
        return None
    return KnownNotificationBindings, NotificationKinds, UserNotificationListener, UserNotificationListenerAccessStatus


class _NotifWorker(threading.Thread):
    """Runs WinRT notification calls sequentially on one thread with its own asyncio event loop."""

    def __init__(self) -> None:
        super().__init__(name="notif-worker", daemon=True)
        self.jobs: queue.SimpleQueue[tuple[Callable[[_NotifWorker], Any], concurrent.futures.Future[Any]] | None] = (
            queue.SimpleQueue()
        )
        self.abandoned = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self.start()

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        try:
            while not self.abandoned and (job := self.jobs.get()) is not None:
                function, future = job
                try:
                    result = function(self)
                except Exception as exc:  # noqa: BLE001 - forwarded to caller through the future
                    future.set_exception(exc)
                else:
                    future.set_result(result)
        finally:
            loop.close()

    def await_coro(self, coro: Any) -> Any:
        assert self._loop is not None  # noqa: S101 - always called on the worker thread
        return self._loop.run_until_complete(coro)


def _map_access(raw_status: Any, enum_cls: Any) -> AccessStatus:
    if raw_status == enum_cls.ALLOWED:
        return "allowed"
    if raw_status == enum_cls.DENIED:
        return "denied"
    return "unspecified"


class WinRtNotificationSource:
    """``Windows.UI.Notifications.Management.UserNotificationListener`` source."""

    source_name = "UserNotificationListener"

    def __init__(self, timeout_s: float = LISTENER_TIMEOUT_S, access_timeout_s: float | None = None) -> None:
        self._timeout_s = timeout_s
        self._access_timeout_s = ACCESS_TIMEOUT_S if access_timeout_s is None else access_timeout_s
        self._worker: _NotifWorker | None = None
        self._inflight: concurrent.futures.Future[Any] | None = None
        self._lock = threading.Lock()

    def close(self) -> None:
        """Stop the WinRT notification worker thread."""
        with self._lock:
            if self._worker is not None:
                self._worker.jobs.put(None)
                self._worker = None
            self._inflight = None

    def _call(self, function: Callable[[_NotifWorker], T], *, timeout_s: float | None = None) -> T:
        wait_s = self._timeout_s if timeout_s is None else timeout_s
        with self._lock:
            if self._inflight is not None and not self._inflight.done():
                # Never spawn a new worker while a previous listener call is still hung; fail fast to UIA fallback.
                raise RuntimeError("Windows notification listener is still busy")
            if self._worker is None or self._worker.abandoned or not self._worker.is_alive():
                self._worker = _NotifWorker()
            worker = self._worker
            future: concurrent.futures.Future[T] = concurrent.futures.Future()
            self._inflight = future
            worker.jobs.put((function, future))
        try:
            result = future.result(wait_s)
        except concurrent.futures.TimeoutError:
            raise RuntimeError("Windows notification listener timed out") from None
        else:
            with self._lock:
                if self._inflight is future:
                    self._inflight = None
            return result

    def status(self) -> AccessStatus:
        """Return listener access status without prompting Windows."""
        mods = _import_winrt_notifications()
        if mods is None:
            return "unavailable"
        _, _, listener_cls, status_cls = mods
        try:
            return self._call(lambda _w: _map_access(listener_cls.current.get_access_status(), status_cls))
        except (OSError, RuntimeError, ValueError) as exc:
            log.debug("notification listener status failed: %s", type(exc).__name__)
            return "unavailable"

    def request_access(self) -> AccessStatus:
        """Ask Windows once for listener permission."""
        mods = _import_winrt_notifications()
        if mods is None:
            return "unavailable"
        _, _, listener_cls, status_cls = mods
        try:
            return self._call(
                lambda w: _map_access(w.await_coro(listener_cls.current.request_access_async()), status_cls),
                timeout_s=self._access_timeout_s,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            log.debug("notification listener permission request failed: %s", type(exc).__name__)
            return "denied"

    def fetch(self) -> list[RawNotification]:
        """Fetch current toast notifications from Windows Action Center."""
        mods = _import_winrt_notifications()
        if mods is None:
            raise RuntimeError("winrt notifications package is not installed")
        bindings_cls, kinds_cls, listener_cls, status_cls = mods

        def read(worker: _NotifWorker) -> list[RawNotification]:
            listener = listener_cls.current
            if listener.get_access_status() != status_cls.ALLOWED:
                raise PermissionError("notification listener access is not allowed")
            items = worker.await_coro(listener.get_notifications_async(kinds_cls.TOAST))
            results: list[RawNotification] = []
            toast_template = bindings_cls.toast_generic
            for item in items:
                try:
                    info = item.app_info
                    app_name = str(info.display_info.display_name) if info and info.display_info else ""
                    app_id = str(info.app_user_model_id) if info else ""
                    binding = item.notification.visual.get_binding(toast_template)
                    texts = [str(t.text or "") for t in binding.get_text_elements()] if binding else []
                    title = texts[0] if texts else ""
                    body = "\n".join(t for t in texts[1:] if t)
                    ts = item.creation_time.timestamp() if item.creation_time else time.time()
                    results.append(RawNotification(str(item.id), app_name, title, body, ts, app_id))
                except (AttributeError, OSError, RuntimeError, ValueError):
                    continue
            return results

        return self._call(read)


def _toast_id(app_name: str, title: str, body: str) -> str:
    """Return a deterministic content-based toast ID so visible banners do not duplicate across poll boundaries."""
    digest = hashlib.blake2b(f"{app_name}\0{title}\0{body}".encode(), digest_size=12).hexdigest()
    return f"toast:{digest}"


def _read_visible_toast_windows() -> list[RawNotification]:
    """Read currently visible Windows toast notification banners via UI Automation."""
    comtypes_mod: Any = None
    com_initialized = False
    try:
        import comtypes
        import comtypes.client

        from openskydive import win32, windows

        comtypes_mod = comtypes
        hwnds: list[int] = []
        for hwnd in windows._top_level():
            if not win32.user32.IsWindowVisible(hwnd):
                continue
            title = win32.window_text(hwnd).strip()
            if title.casefold() not in _TOAST_TITLES:
                continue
            # Restrict to Windows shell notification banners so ordinary apps titled "Notification" are never read.
            if win32.class_name(hwnd) != _TOAST_CLASS:
                continue
            exe, _elevated = windows._process_info(windows._pid_of(hwnd))
            if exe.casefold() != _TOAST_PROCESS:
                continue
            hwnds.append(hwnd)
        if not hwnds:
            return []
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            com_initialized = True
        except OSError as exc:
            if getattr(exc, "winerror", None) != _RPC_E_CHANGED_MODE:
                raise
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as uia_client

        uia = comtypes.client.CreateObject(uia_client.CUIAutomation8, interface=uia_client.IUIAutomation2)
        results: list[RawNotification] = []
        now = time.time()
        for hwnd in hwnds[:5]:
            root = uia.ElementFromHandle(hwnd)
            if root is None:
                continue
            cond = uia.CreateTrueCondition()
            nodes = root.FindAll(4, cond)  # TreeScope_Descendants
            texts: list[str] = []
            for idx in range(min(nodes.Length, 12)):
                name = str(nodes.GetElement(idx).CurrentName or "").strip()
                if name and name not in texts:
                    texts.append(name)
            if not texts:
                continue
            app_name = texts[0] if len(texts) >= 2 else "Notification"
            title = texts[1] if len(texts) >= 2 else texts[0]
            body = "\n".join(texts[2:]) if len(texts) >= 3 else ""
            results.append(RawNotification(_toast_id(app_name, title, body), app_name, title, body, now))
        return results
    except Exception as exc:  # noqa: BLE001 - UIA fallback must never crash the app
        log.debug("toast UIA fallback failed: %s", type(exc).__name__)
        return []
    finally:
        if com_initialized and comtypes_mod is not None:
            comtypes_mod.CoUninitialize()


class UiaToastSource:
    """Fallback notification source reading visible toast windows via UI Automation."""

    source_name = "UI Automation (visible toasts)"

    def __init__(self, read_toasts: Callable[[], list[RawNotification]] | None = None) -> None:
        self._read_toasts = read_toasts or _read_visible_toast_windows

    def status(self) -> AccessStatus:
        """Visible toast fallback needs no special Windows listener permission."""
        return "allowed"

    def request_access(self) -> AccessStatus:
        """No permission prompt is needed for the UI Automation fallback."""
        return "allowed"

    def fetch(self) -> list[RawNotification]:
        """Return notifications currently visible as toast windows."""
        return self._read_toasts()


class FallbackNotificationSource:
    """Uses ``UserNotificationListener`` when allowed, falling back to UI Automation on toast windows."""

    def __init__(
        self,
        primary: NotificationSource,
        fallback: NotificationSource,
        *,
        clock: Callable[[], float] = time.monotonic,
        backoff_s: float = DENIED_BACKOFF_S,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._clock = clock
        self._backoff_s = backoff_s
        # Probe lazily on first fetch/status call so notifications="off" never spawns a WinRT worker thread.
        self._active: NotificationSource = fallback
        self._asked_once = False
        self._last_status: AccessStatus | None = None
        self._next_probe_at = 0.0

    @property
    def source_name(self) -> str:
        """Name of the currently active source (primary or fallback)."""
        return self._active.source_name

    def status(self) -> AccessStatus:
        """Return primary listener status so doctor can explain permission state."""
        status = self._primary.status()
        self._last_status = status
        self._next_probe_at = self._clock() + self._backoff_s if status in {"denied", "unavailable"} else 0.0
        self._active = self._primary if status == "allowed" else self._fallback
        return status

    def request_access(self) -> AccessStatus:
        """Forward permission request to primary once."""
        self._asked_once = True
        status = self._primary.request_access()
        self._last_status = status
        self._next_probe_at = self._clock() + self._backoff_s if status in {"denied", "unavailable"} else 0.0
        self._active = self._primary if status == "allowed" else self._fallback
        return status

    def fetch(self) -> list[RawNotification]:
        """Read from primary when allowed; request once if unspecified; fall back with backoff on denial."""
        now = self._clock()
        if self._last_status in {"denied", "unavailable"} and now < self._next_probe_at:
            self._active = self._fallback
            return self._fallback.fetch()
        status = self._primary.status()
        self._last_status = status
        if status == "unspecified" and not self._asked_once:
            status = self.request_access()
        elif status in {"denied", "unavailable"}:
            self._next_probe_at = now + self._backoff_s
        else:
            self._next_probe_at = 0.0
        if status == "allowed":
            try:
                items = self._primary.fetch()
                self._active = self._primary
                return items
            except (OSError, PermissionError, RuntimeError, ValueError) as exc:
                log.debug("primary notification source failed, using fallback: %s", type(exc).__name__)
        self._active = self._fallback
        return self._fallback.fetch()

    def close(self) -> None:
        """Close underlying sources if they support ``close``."""
        for src in (self._primary, self._fallback):
            close = getattr(src, "close", None)
            if close is not None:
                close()


def default_source() -> NotificationSource:
    """Return the default Windows notification source (WinRT listener with UIA toast fallback)."""
    return FallbackNotificationSource(WinRtNotificationSource(), UiaToastSource())


# --- In-memory buffer and watcher ------------------------------------------------------------------------------------


@dataclass
class _Watch:
    rule: WatchRule
    until: float
    seen_ids: set[str]


class NotificationCenter:
    """Keeps filtered notifications in memory for 30 minutes and watches rules for up to 8 hours.

    Nothing is written to disk and no notification text, sender or title is ever logged.
    """

    def __init__(
        self,
        source: NotificationSource | None = None,
        *,
        mode: NotificationMode = "on-request",
        blocked_windows: Sequence[str] = DEFAULT_BLOCKED_TITLES,
        on_announce: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        poll_s: float = POLL_S,
        retention_s: float = RETENTION_S,
        watch_longest_s: float = WATCH_LONGEST_S,
    ) -> None:
        self._source: NotificationSource = source or default_source()
        self._mode: NotificationMode = mode
        self._blocked: tuple[str, ...] = tuple(blocked_windows)
        self._on_announce = on_announce or (lambda _text: None)
        self._clock = clock
        self._monotonic = monotonic
        self._poll_s = max(0.0, poll_s)
        self._retention_s = retention_s
        self._watch_longest_s = watch_longest_s
        self._items: OrderedDict[str, ParsedNotification] = OrderedDict()
        # Filter-only metadata (app, app_id, raw title, generic-Gmail line 1) kept strictly in memory alongside _items
        # so live blocked_windows updates evict matching buffered entries even when teaser sender is blank.
        self._filter_meta: dict[str, tuple[str, str, str, str]] = {}
        self._watches: list[_Watch] = []
        self._last_announced_id: str = ""
        self._last_announced_at: float = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def mode(self) -> NotificationMode:
        """Current notification mode (``off``, ``on-request``, or ``watch``)."""
        with self._lock:
            return self._mode

    @property
    def watch_count(self) -> int:
        """Number of active notification watch rules."""
        with self._lock:
            self._prune_watches_locked()
            return len(self._watches)

    def configure(self, *, mode: NotificationMode, blocked_windows: Sequence[str]) -> None:
        """Update mode and blocked-app keywords live without restarting."""
        with self._lock:
            self._mode = mode
            self._blocked = tuple(blocked_windows)
            if mode == "off":
                self._items.clear()
                self._filter_meta.clear()
                self._watches.clear()
                self._last_announced_id = ""
                self._last_announced_at = 0.0
            else:
                # Re-filter buffered items against the exact folded fields checked at ingest (including extracted
                # Gmail line 1 even when "mail.google.com" only appeared in raw.body).
                for key in list(self._items):
                    item = self._items[key]
                    app, app_id, raw_title, gmail_line = self._filter_meta.get(
                        key, (item.app, item.app_id, item.sender, "")
                    )
                    if _fields_blocked(_fold(f"{app} {app_id} {raw_title} {gmail_line}"), self._blocked):
                        del self._items[key]
                        self._filter_meta.pop(key, None)
        if mode == "watch":
            self.start()
        elif mode == "off" or self.watch_count == 0:
            self._stop_thread()

    def start(self) -> None:
        """Start background polling when ``mode == "watch"`` or active watches exist."""
        with self._lock:
            if self._mode == "off":
                return
            if self._mode == "watch" or self._watches:
                self._ensure_thread_locked()

    def close(self) -> None:
        """Stop polling, clear in-memory items, and release the underlying source."""
        self._stop_thread()
        with self._lock:
            self._items.clear()
            self._filter_meta.clear()
            self._watches.clear()
            self._last_announced_id = ""
            self._last_announced_at = 0.0
        close = getattr(self._source, "close", None)
        if close is not None:
            close()

    def _ensure_thread_locked(self) -> None:
        if self._poll_s <= 0:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="notifications", daemon=True)
        self._thread.start()

    def _stop_thread(self) -> None:
        self._stop.set()
        with self._lock:
            thread = self._thread
            self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)

    def _run(self) -> None:
        while not self._stop.wait(self._poll_s):
            with self._lock:
                self._prune_watches_locked()
                if self._mode == "off" or (self._mode != "watch" and not self._watches):
                    self._thread = None
                    return
            self.refresh()

    def _store_item_locked(self, raw: RawNotification) -> bool:
        item = parse_notification(raw)
        is_new = item.id not in self._items
        self._items[item.id] = item
        self._items.move_to_end(item.id)
        self._filter_meta[item.id] = (raw.app, raw.app_id, raw.title, _generic_gmail_first_line(raw))
        return is_new

    def _prune_items_locked(self) -> None:
        cutoff = self._clock() - self._retention_s
        for key in list(self._items):
            if self._items[key].timestamp < cutoff:
                del self._items[key]
                self._filter_meta.pop(key, None)
        while len(self._items) > MAX_ITEMS:
            oldest_key = min(self._items, key=lambda k: self._items[k].timestamp)
            del self._items[oldest_key]
            self._filter_meta.pop(oldest_key, None)

    def _prune_watches_locked(self) -> None:
        now_mono = self._monotonic()
        self._watches = [w for w in self._watches if w.until > now_mono]

    def refresh(self) -> list[ParsedNotification]:
        """Poll source once, filter blocked apps, store in memory, prune expired, and fire watches."""
        with self._lock:
            if self._mode == "off":
                return []
        try:
            raw_items = self._source.fetch()
        except (OSError, PermissionError, RuntimeError, ValueError) as exc:
            log.debug("notification fetch failed: %s", type(exc).__name__)
            raw_items = []
        now_wall = self._clock()
        cutoff = now_wall - self._retention_s
        announcements: list[str] = []
        with self._lock:
            if self._mode == "off":
                return []
            blocked = self._blocked
            self._prune_items_locked()
            self._prune_watches_locked()
            raw_ids: set[str] = set()
            for raw in raw_items:
                if raw.timestamp < cutoff or is_blocked_notification(raw, blocked):
                    continue
                raw_ids.add(raw.id)
                self._store_item_locked(raw)
            self._prune_items_locked()
            keep_seen = set(self._items.keys()) | raw_ids
            for watch in list(self._watches):
                if len(watch.seen_ids) > MAX_SEEN_IDS:
                    watch.seen_ids.intersection_update(keep_seen)
                for item in self._items.values():
                    if item.id in watch.seen_ids:
                        continue
                    if watch.rule.matches(item):
                        watch.seen_ids.add(item.id)
                        self._last_announced_id = item.id
                        self._last_announced_at = self._monotonic()
                        # Sentence comes exclusively from the user's own words, never from item.text.
                        announcements.append(watch.rule.sentence)
                        break
            ordered = sorted(self._items.values(), key=lambda n: n.timestamp, reverse=True)
        for sentence in announcements:
            self._on_announce(sentence)
        return ordered

    def latest(self, count: int = 1, *, refresh: bool = True) -> list[ParsedNotification]:
        """Return up to ``count`` newest non-expired notifications."""
        if self.mode == "off":
            return []
        if refresh:
            items = self.refresh()
        else:
            with self._lock:
                self._prune_items_locked()
                items = sorted(self._items.values(), key=lambda n: n.timestamp, reverse=True)
        return items[: max(1, count)]

    def handle_read(self, count: int = 1, *, include_text: bool = False) -> str:
        """Handle a spoken or typed request to read recent notifications."""
        if self.mode == "off":
            return "Notifications are switched off in Settings."
        items = self.latest(count)
        if not items:
            return "There are no recent notifications."
        now = self._clock()
        newest = items[0]
        with self._lock:
            self._last_announced_id = newest.id
            self._last_announced_at = self._monotonic()
        if include_text and count == 1:
            return f"{newest.teaser(now)} {newest.full_text()}"
        if include_text:
            return " ".join(f"{item.teaser(now)} {item.full_text()}" for item in items)
        return " ".join(item.teaser(now) for item in items)

    def handle_read_it(self) -> str | None:
        """Return the text of the last-announced notification if still within the read-it window."""
        with self._lock:
            if self._mode == "off" or not self._last_announced_id:
                return None
            if self._monotonic() - self._last_announced_at > READ_IT_WINDOW_S:
                self._last_announced_id = ""
                return None
            self._prune_items_locked()
            item = self._items.get(self._last_announced_id)
            if item is None:
                return None
            return item.full_text()

    def add_watch(self, rule: WatchRule) -> tuple[bool, str]:
        """Add a notification watch rule (up to 8 hours) and start polling while it exists."""
        if not (rule.app or rule.sender or rule.words):
            return False, "Tell me who or what to watch for."
        with self._lock:
            if self._mode == "off":
                return False, "Notifications are switched off in Settings."
            self._prune_watches_locked()
            if len(self._watches) >= MAX_WATCHES:
                return False, f"I am watching {MAX_WATCHES} notifications already. Say: stop watching notifications."
        # Seed baseline IDs before registering the watch or starting polling so old items never fire immediately.
        raw_items = self._fetch_baseline()
        now_wall = self._clock()
        cutoff = now_wall - self._retention_s
        with self._lock:
            if self._mode == "off":
                return False, "Notifications are switched off in Settings."
            self._prune_watches_locked()
            if len(self._watches) >= MAX_WATCHES:
                return False, f"I am watching {MAX_WATCHES} notifications already. Say: stop watching notifications."
            existing = set(self._items.keys())
            for raw in raw_items:
                if raw.timestamp < cutoff or is_blocked_notification(raw, self._blocked):
                    continue
                self._store_item_locked(raw)
                existing.add(raw.id)
            self._prune_items_locked()
            watch = _Watch(rule=rule, until=self._monotonic() + self._watch_longest_s, seen_ids=existing)
            self._watches.append(watch)
            self._ensure_thread_locked()
        label = rule.sender or rule.words or rule.app
        return True, f"I will tell you when a notification for {clean(label, 60)} arrives."

    def _fetch_baseline(self) -> list[RawNotification]:
        try:
            return self._source.fetch()
        except (OSError, PermissionError, RuntimeError, ValueError):
            return []

    def stop_watches(self) -> int:
        """Stop all notification watch rules and return how many were removed."""
        with self._lock:
            count = len(self._watches)
            self._watches.clear()
            should_stop = self._mode != "watch"
        if should_stop:
            self._stop_thread()
        return count
