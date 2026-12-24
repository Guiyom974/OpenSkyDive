"""A made-up computer for the tests of :mod:`openskydive.jobs`: files in a temporary folder, web pages, Windows, model.

:class:`Computer` holds the parts and what happened to them. :meth:`Computer.ask` carries out a sentence the way the app
does: the sentence is recognised, a question is answered from the test's list, and the request is sent again with it.
"""

from __future__ import annotations

import datetime as dt
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from openskydive.agent import Result
from openskydive.desktop import Question
from openskydive.files import Found
from openskydive.jobs import intent, report
from openskydive.jobs.base import Job, NeedAnswer, merged, split_answers
from openskydive.jobs.world import BrowserError, FormField, Front, Printer, PrintJob, View, World
from openskydive.limits import Constraints

# A Thursday morning.
NOW = dt.datetime(2026, 12, 24, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=1), "CET"))
Act = Callable[[], object]


class Model:
    """Stands in for the language model: ``reply`` gets the instructions, the text and returns the entries."""

    room = 6000

    def __init__(self, reply: Callable[[str, str], list[dict[str, Any]]]) -> None:
        """Answer every request with ``reply``."""
        self.reply = reply
        self.calls: list[tuple[str, str]] = []

    def _json(self, system: str, user: str, _tokens: int, _properties: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((system, user))
        return {"items": self.reply(system, user)}


@dataclass
class Site:
    """The browser: pages by address, what each control does, and the form in front."""

    confirm: Callable[[Question], bool]
    pages: dict[str, View | Exception | Callable[[], View]] = field(default_factory=dict)
    # What pressing a control does, by its name; it may return the page that is then in front.
    controls: dict[str, Act] = field(default_factory=dict)
    boxes: list[FormField] = field(default_factory=list)
    rows: list[list[str]] = field(default_factory=list)
    front: View = field(default_factory=lambda: View("", "", ""))
    on_search: Callable[[str], View] | None = None
    opened: list[str] = field(default_factory=list)
    clicked: list[str] = field(default_factory=list)
    sent: list[str] = field(default_factory=list)
    lookups: list[str] = field(default_factory=list)

    def open(self, address: str, *, source: str = "") -> View:
        """Open a page of the list; the longest address that the asked one begins with counts."""
        if source and not self.confirm(Question(f"Open {address}?", source, strict=True)):
            raise BrowserError("you said no")
        self.opened.append(address)
        key = max((k for k in self.pages if address.startswith(k)), key=len, default=None)
        if key is None:
            raise BrowserError(f"no page for {address}")
        page = self.pages[key]
        if isinstance(page, Exception):
            raise page
        self.front = page() if callable(page) else page
        return self.front

    def allow(self, addresses: Sequence[str], source: str) -> None:
        """Ask once for all addresses."""
        if not self.confirm(Question(f"Open {len(addresses)} addresses?", source, strict=True)):
            raise BrowserError("you said no")

    def visit(self, address: str) -> View:
        """Open a page like :meth:`open`."""
        return self.open(address)

    def view(self) -> View:
        """Return the page in front."""
        return self.front

    def click(self, name: str, *, starts: bool = False) -> View:
        """Do what the control of this name does."""
        found = [k for k in self.controls if k == name or (starts and k.startswith(name))]
        if len(found) != 1:
            raise BrowserError(f'I found no "{name}" on the page')
        self.clicked.append(found[0])
        came = self.controls[found[0]]()
        if isinstance(came, View):
            self.front = came
        return self.front

    def fields(self) -> list[FormField]:
        """Return the form in front."""
        return list(self.boxes)

    def fill(self, name: str, text: str, *, approved: bool = False) -> None:
        """Write into a field; a text that nobody approved is refused, as the rules would."""
        if not approved:
            raise BrowserError("you did not approve this text")
        at = [i for i, f in enumerate(self.boxes) if f.name == name and f.fillable]
        if len(at) != 1:
            raise BrowserError(f"there are {len(at)} fields called {name}")
        old = self.boxes[at[0]]
        self.boxes[at[0]] = FormField(old.name, text, old.required, old.fillable)

    def allow_lookups(self, texts: Sequence[str], source: str) -> None:
        """Ask once for all texts."""
        if not self.confirm(Question(f"Look up {len(texts)} entries?", source, strict=True)):
            raise BrowserError("you said no")
        self.lookups += texts

    def search(self, _name: str, text: str) -> View:
        """Search for a text that was allowed."""
        if text not in self.lookups:
            raise BrowserError("this text was not allowed")
        assert self.on_search is not None
        self.front = self.on_search(text)
        return self.front

    def send(self, control: str, question: str) -> bool:
        """Ask strictly and press the control after a yes."""
        if not self.confirm(Question(question, "this leaves your computer", strict=True)):
            return False
        self.sent.append(control)
        if control in self.controls:
            self.click(control)
        return True

    def table(self) -> list[list[str]]:
        """Return the table in front."""
        return self.rows

    def close_opened(self) -> None:
        """Nothing to close."""


@dataclass
class Laptop:
    """The parts of Windows that jobs use."""

    marked: list[Path] = field(default_factory=list)
    busy: set[Path] = field(default_factory=set)
    bin: list[Path] = field(default_factory=list)
    connected: int = 2
    mode: str = "internal"
    awake: bool = False
    quiet: bool | None = False
    show: dict[str, str] = field(default_factory=dict)
    # What appears once a slide show starts.
    show_as: dict[str, str] = field(default_factory=lambda: {"slides": "external", "notes": "internal"})
    listed: list[Printer] = field(default_factory=list)
    queue: list[PrintJob] = field(default_factory=list)
    spooler: bool = True
    after_restart: Callable[[Laptop], None] = lambda _laptop: None
    pages: list[str] = field(default_factory=list)
    versions: dict[str, tuple[str, str]] = field(default_factory=dict)

    def recycle(self, path: Path) -> None:
        """Take the file away and remember it."""
        self.bin.append(path)
        path.unlink()

    def in_use(self, path: Path) -> bool:
        """Return whether the test says so."""
        return path in self.busy

    def selected_files(self) -> list[Path]:
        """Return the selection."""
        return list(self.marked)

    def screens(self) -> int:
        """Return the screens in use."""
        return self.connected if self.mode == "extend" else 1

    def screen_mode(self) -> str:
        """Return the mode."""
        return self.mode

    def set_screen_mode(self, mode: str) -> None:
        """Set the mode; Windows refuses to extend onto nothing."""
        if mode == "extend" and self.connected < 2:
            raise OSError("no second screen")
        self.mode = mode

    def keep_awake(self, on: bool) -> None:
        """Remember the wish."""
        self.awake = on

    def do_not_disturb(self) -> bool | None:
        """Return the state."""
        return self.quiet

    def set_do_not_disturb(self, on: bool) -> bool:
        """Switch it."""
        self.quiet = on
        return True

    def slide_windows(self) -> dict[str, str]:
        """Return the open windows of the show."""
        return self.show

    def start_show(self, _path: Path) -> None:
        """Open the windows of the show."""
        self.show = self.show_as

    def printers(self) -> list[Printer]:
        """Return the printers."""
        return list(self.listed)

    def print_jobs(self) -> list[PrintJob]:
        """Return the queue."""
        return list(self.queue)

    def cancel_print(self, job: PrintJob) -> None:
        """Take a document out."""
        self.queue.remove(job)

    def set_default_printer(self, name: str) -> None:
        """Make one the default."""
        self.listed = [Printer(p.name, p.name == name, p.offline, p.problem) for p in self.listed]

    def restart_spooler(self) -> bool:
        """Restart, if the administrator prompt was accepted."""
        if self.spooler:
            self.after_restart(self)
        return self.spooler

    def test_page(self, name: str) -> None:
        """Remember the page."""
        self.pages.append(name)

    def installed_version(self, name: str) -> tuple[str, str] | None:
        """Return what the test installed."""
        return self.versions.get(name.casefold())


class Computer:
    """All parts together, and what was asked, opened, planned and said."""

    def __init__(self, folder: Path) -> None:
        """Make empty Documents, Downloads and Desktop folders in ``folder``."""
        self.documents, self.downloads, self.desktop, self.data, self.pictures = (
            folder / name for name in ("Documents", "Downloads", "Desktop", "data", "Pictures")
        )
        for made in (self.documents, self.downloads, self.desktop, self.data, self.pictures):
            made.mkdir(parents=True)
        self.outside = folder
        # What the user says at the bar: always the same, or by the question.
        self.says: bool | Callable[[Question], bool] = True
        self.approvals: list[Question] = []
        # The questions of the job and their detail, in order.
        self.questions: list[tuple[str, str]] = []
        self.site, self.windows = Site(self.confirm), Laptop()
        self.front = Front()
        self.note = ("", "")
        self.window: str | None = ""
        self.model: Model | None = None
        self.agent: Callable[[str, str], Result] = lambda _r, _w: Result("fail", "nothing to do it with")
        self.origin = ""
        self.contacts: dict[str, str] = {}
        self.opened: list[Path] = []
        self.planned: list[tuple[str, str]] = []
        self.news: list[str] = []
        self.offers: list[tuple[str, str]] = []
        self.shared: dict[str, Any] = {}
        self.fetch: Callable[[Callable[[], object]], Path] = lambda _start: Path()
        self.now = NOW

    def confirm(self, question: Question) -> bool:
        """Answer an approval and keep it."""
        self.approvals.append(question)
        return self.says(question) if callable(self.says) else self.says

    def put(self, path: Path, content: str | bytes = "", days_old: float = 0) -> Path:
        """Write a file that was last changed ``days_old`` days ago."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content.encode("utf-8") if isinstance(content, str) else content)
        return self.age(path, days_old)

    def age(self, path: Path, days_old: float) -> Path:
        """Set the time of the last change."""
        when = self.now.timestamp() - days_old * 86_400
        os.utime(path, (when, when))
        return path

    def roots(self) -> list[Path]:
        """Return the user's folders."""
        return [self.documents, self.desktop, self.downloads]

    def _files(self) -> list[Found]:
        return [Found(p, p.stat().st_mtime) for root in self.roots() for p in root.rglob("*") if p.is_file()]

    def _schedule(self, request: str, when: str) -> str:
        self.planned.append((request, when))
        return when

    def _later(self, question: str, request: str) -> bool:
        self.offers.append((question, request))
        return True

    def world(self, limits: str = "") -> World:
        """Return the world of one run."""
        return World(
            confirm=self.confirm, tell=lambda _t: None, check=lambda: None, now=lambda: self.now, roots=self.roots,
            downloads=lambda: self.downloads, documents=lambda: self.documents, pictures=lambda: self.pictures,
            files=self._files,
            open_file=self.opened.append, browser=self.site, windows=self.windows, front=lambda: self.front,
            read_front=lambda: self.note, window_text=lambda _h: self.window, agent=self.agent,
            writer=self.model,  # type: ignore[arg-type] # only the parts that the jobs use
            constraints=merged(Constraints(), limits), origin=self.origin, contacts=self.contacts, your_name="Sam",
            zone="Europe/Paris", data=self.data, fetch=lambda start: self.fetch(start), schedule=self._schedule,
            later=self._later, news=self.news.append, shared=self.shared,
        )  # fmt: skip

    def ask(self, sentence: str, replies: dict[str, str] | None = None, said: str = "") -> Result:
        """Carry out a sentence and answer the questions of the job.

        Args:
            sentence: What the user says; it must be recognised as a job.
            replies: Part of a question, and the user's answer to it. A question that is not listed ends the run.
            said: Restrictions in the user's words, such as "do not send anything".
        """
        recipe = intent.recognise(sentence, report.names(self.data))
        assert recipe is not None, f"not recognised: {sentence}"
        goal, memo = sentence, dict[str, Any]()
        for _ in range(12):
            base, answers = split_answers(goal)
            job = Job(base, self.world(f"{recipe.limits}. {said}"), said, answers, memo)
            try:
                return recipe.run(job)
            except NeedAnswer as asked:
                self.questions.append((asked.question, asked.detail))
                fitting = [a for part, a in (replies or {}).items() if re.search(part, asked.question)]
                if not fitting:
                    return Result("ask", asked.question, detail=asked.detail)
                goal = f'{goal}. (You asked: "{asked.question}" The user answered: "{fitting[0]}")'
        raise AssertionError("the job never stops asking")
