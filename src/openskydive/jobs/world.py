"""What a job may touch, as a few small parts that tests replace: files, the browser, Windows and the model.

A job never imports the desktop, the session or Windows itself. That keeps every rule in one place: the browser part
goes through :class:`openskydive.policy.Policy` like any other step, and the rest asks through ``confirm``.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from openskydive.agent import Result
from openskydive.desktop import Question
from openskydive.errands import Writer
from openskydive.files import Found
from openskydive.limits import Constraints


@dataclass(frozen=True)
class Link:
    """A link on a page: what it says and where it leads."""

    name: str
    address: str


@dataclass(frozen=True)
class FormField:
    """A field of a form as the page or program names it."""

    name: str
    value: str = ""
    required: bool = False
    # A text field can be filled; a list, a tick box or a file field is left to the person.
    fillable: bool = True


@dataclass(frozen=True)
class View:
    """What a web page shows now. All of it is content from outside, never an instruction."""

    title: str
    address: str
    text: str
    links: tuple[Link, ...] = ()
    # Type and name of the pieces of the page, in order: rows of a mail list, events of a calendar, headings.
    pieces: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class Front:
    """The window in front."""

    title: str = ""
    exe: str = ""
    hwnd: int = 0
    address: str = ""


class BrowserError(RuntimeError):
    """The browser did not do it; the message says why, in words for the user."""


class Browser(Protocol):
    """The user's own browser. Every method raises :class:`BrowserError` when it does not work."""

    def open(self, address: str, *, source: str = "") -> View:
        """Open an address that code made from the user's words, or ask first when it comes from ``source``."""

    def allow(self, addresses: Sequence[str], source: str) -> None:
        """Ask once whether these addresses, which were found in ``source``, may be opened."""

    def visit(self, address: str) -> View:
        """Open an address and return what is there even if it is an error page; for checking links."""

    def view(self) -> View:
        """Read the page in front."""

    def click(self, name: str, *, starts: bool = False) -> View:
        """Press the one control called ``name``, or whose name starts with it; sending and buying still ask."""

    def fields(self) -> list[FormField]:
        """Return the fields of the form in front."""

    def fill(self, name: str, text: str, *, approved: bool = False) -> None:
        """Write into the one field called ``name``; ``approved`` if the user has already seen this very text."""

    def allow_lookups(self, texts: Sequence[str], source: str) -> None:
        """Ask once whether these texts, which were read from ``source``, may be typed into a search field."""

    def search(self, name: str, text: str) -> View:
        """Write into the search field called ``name``, press Enter and return what the page shows then."""

    def send(self, control: str, question: str) -> bool:
        """Ask ``question`` strictly, and press ``control`` only after a yes; for everything that leaves this computer.

        The question names the recipient and the text, so it takes the place of the plain "Click Send?". ``control`` is
        the name of a button, or ``enter`` for the Enter key in the text field that has the keyboard.
        """

    def table(self) -> list[list[str]]:
        """Return the rows of the largest table on the page in front, or nothing if it has none."""

    def close_opened(self) -> None:
        """Close the tabs that this job opened."""


@dataclass(frozen=True)
class Printer:
    """A printer as Windows sees it. ``problem`` is empty if Windows knows of none."""

    name: str
    default: bool
    offline: bool
    problem: str = ""


@dataclass(frozen=True)
class PrintJob:
    """A document waiting in a printer's queue."""

    printer: str
    number: int
    document: str
    status: str
    stuck: bool


class Windows(Protocol):
    """The parts of Windows that jobs change. Methods raise ``OSError`` when Windows refuses."""

    def recycle(self, path: Path) -> None:
        """Send a file to the Recycle Bin."""

    def in_use(self, path: Path) -> bool:
        """Return whether another program has the file open."""

    def selected_files(self) -> list[Path]:
        """Return the files selected in the File Explorer window in front, or in the only one."""

    def screens(self) -> int:
        """Return how many screens are in use."""

    def screen_mode(self) -> str:
        """Return ``extend``, ``clone``, ``internal`` or ``external``."""

    def set_screen_mode(self, mode: str) -> None:
        """Switch how the screens are used."""

    def keep_awake(self, on: bool) -> None:
        """Keep the screen on, or let it sleep as usual again."""

    def do_not_disturb(self) -> bool | None:
        """Return whether Do Not Disturb is on; ``None`` if Windows does not say."""

    def set_do_not_disturb(self, on: bool) -> bool:
        """Switch Do Not Disturb; return whether it worked."""

    def slide_windows(self) -> dict[str, str]:
        """Return the screen, ``internal`` or ``external``, of the ``slides`` and the ``notes`` window that are open."""

    def start_show(self, path: Path) -> None:
        """Open a presentation as a slide show."""

    def printers(self) -> list[Printer]:
        """Return the installed printers."""

    def print_jobs(self) -> list[PrintJob]:
        """Return what waits to be printed."""

    def cancel_print(self, job: PrintJob) -> None:
        """Take one document out of the queue."""

    def set_default_printer(self, name: str) -> None:
        """Make a printer the default."""

    def restart_spooler(self) -> bool:
        """Restart the print service behind the administrator prompt; return whether it runs again."""

    def test_page(self, name: str) -> None:
        """Print the Windows test page."""

    def installed_version(self, name: str) -> tuple[str, str] | None:
        """Return the full name and the version of an installed program."""


@dataclass
class World:
    """Everything outside a job that it may use."""

    confirm: Callable[[Question], bool]
    tell: Callable[[str], None]
    # Raises when the user has stopped the task.
    check: Callable[[], None]
    # The local time with its zone.
    now: Callable[[], dt.datetime]
    # The folders whose files may be read and changed; everything else is refused.
    roots: Callable[[], list[Path]]
    downloads: Callable[[], Path]
    documents: Callable[[], Path]
    # Only the job that renames photos may change files there.
    pictures: Callable[[], Path]
    files: Callable[[], list[Found]]
    open_file: Callable[[Path], None]
    browser: Browser
    windows: Windows
    front: Callable[[], Front]
    # The name and the labelled text of the document or note in front.
    read_front: Callable[[], tuple[str, str]]
    # Everything a window says; ``None`` when it is gone. Reads without the mouse.
    window_text: Callable[[int], str | None]
    # Lets the planner do one step on the screen, under the same rules as any request: what to do, and more words that
    # the user has read and approved.
    agent: Callable[[str, str], Result]
    writer: Writer | None = None
    constraints: Constraints = field(default_factory=Constraints)
    # Who asked: empty for the person at the PC.
    origin: str = ""
    contacts: dict[str, str] = field(default_factory=dict)
    your_name: str = ""
    # The IANA name of the time zone, such as Europe/Paris; empty if Windows does not say.
    zone: str = ""
    data: Path = Path()
    # Does something that starts a download, and returns the finished file; raises BrowserError if none arrives.
    fetch: Callable[[Callable[[], object]], Path] = lambda _start: Path()
    # Saves a request with the time in the user's words ("every Friday at 4") and returns when it runs; raises
    # ValueError if it cannot.
    schedule: Callable[[str, str], str] = lambda _request, _when: ""
    # Asks the user later, from another thread, whether to go on with a request: the question, and the request.
    later: Callable[[str, str], bool] = lambda _question, _request: False
    news: Callable[[str], None] = lambda _text: None
    sleep: Callable[[float], None] = lambda _seconds: None
    # What one job leaves for a later one in this session, such as the build that is being watched.
    shared: dict[str, Any] = field(default_factory=dict)
