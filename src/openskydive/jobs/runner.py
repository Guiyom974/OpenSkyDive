"""Carrying out jobs for a session: builds the :class:`~openskydive.jobs.world.World`, and keeps what an answer needs.

:meth:`JobRunner.handle` is called for every request in Act mode. It returns ``None`` at once for the many requests that
are no job, so they go the way they always went.
"""

from __future__ import annotations

import datetime as dt
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from openskydive import documents, downloads, files, schedule
from openskydive.agent import Result
from openskydive.approval import QuestionExpired
from openskydive.desktop import Question
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.jobs import build, intent, report
from openskydive.jobs.base import JOBS_DIR, Job, JobError, NeedAnswer, forget_old, merged, split_answers
from openskydive.jobs.browser import JobDesk
from openskydive.jobs.system import RealWindows, time_zone
from openskydive.jobs.world import BrowserError, Front, World
from openskydive.uia import UiaError
from openskydive.webdesk import StepError

if TYPE_CHECKING:
    from openskydive.desktop import Interface
    from openskydive.files import Found
    from openskydive.session import Session

log = logging.getLogger(__name__)

DOWNLOAD_S = 60.0
# Carries out one request on the screen: the request, and the owner's words that count for it.
CarryOut = Callable[[str, str], Result]


class JobRunner:
    """The jobs of one session."""

    def __init__(self, session: Session, data: Path = JOBS_DIR) -> None:
        """Serve ``session`` and keep undo lists, journals and saved reports in ``data``."""
        self._session, self._data = session, data
        # What the job read before its question, by the request it belongs to; only the last one can be answered.
        self._waiting: tuple[str, dict[str, Any]] | None = None
        self._shared: dict[str, Any] = {}
        self._windows: RealWindows | None = None
        self._last_world: World | None = None

    @property
    def waiting(self) -> bool:
        """Whether a job has asked something, so that "go ahead" is an answer to it."""
        return self._waiting is not None

    def knows_report(self, request: str) -> bool:
        """Return whether ``request`` makes a saved report, which may therefore be scheduled."""
        found = intent.recognise(request, report.names(self._data))
        return found is not None and found.run is report.make

    def stop_watching(self) -> int:
        """End the watch of a build; return how many there were."""
        return build.stop(self._last_world) if self._last_world is not None else 0

    def close(self) -> None:
        """Let go of what outlives a job: the watch of a build and the wish to keep the screen on."""
        self.stop_watching()
        if self._windows is not None:
            self._windows.keep_awake(False)

    def handle(
        self,
        goal: str,
        said: str,
        interface: Interface,
        tell: Callable[[str], None],
        carry_out: CarryOut,
        origin: str = "",
    ) -> Result | None:
        """Carry out ``goal`` if it is a job; ``None`` if not.

        Args:
            goal: The request, with the questions and answers that belong to it.
            said: The owner's own words.
            interface: Asks for confirmations.
            tell: Shows what is being done.
            carry_out: Lets the planner do one step on the screen.
            origin: Who asked; empty for the person at the PC.
        """
        waiting, self._waiting = self._waiting, None
        base, answers = split_answers(goal)
        recipe = intent.recognise(base, report.names(self._data))
        if recipe is None:
            return None
        memo = waiting[1] if waiting is not None and answers and waiting[0] == base else {}
        log.info("job: %s", recipe.name)
        world = self._world(said, recipe.limits, interface, tell, carry_out, origin)
        self._last_world = world
        job = Job(base, world, said, answers, memo)
        forget_old(self._data, world.now())
        try:
            return recipe.run(job)
        except NeedAnswer as asked:
            self._waiting = (base, memo)
            return Result("ask", asked.question, detail=asked.detail)
        except Stopped:
            return Result("stopped", "Stopped.", detail="\n".join(job.notes))
        except Interrupted:
            return _failed(job, "You took over the mouse or keyboard, so I stopped there")
        except GuardDead as exc:
            return _failed(job, f"I had to stop: {exc}")
        except (JobError, BrowserError) as exc:
            text = str(exc)
            return _failed(job, text[:1].upper() + text[1:])
        except UiaError:
            return _failed(job, "The window did not answer")
        except OSError as exc:
            log.warning("job %s: %s", recipe.name, type(exc).__name__)
            return _failed(job, f"Windows refused something I needed: {exc.strerror or exc}")

    # --- the world ---------------------------------------------------------------------------------------------------

    def _world(
        self,
        said: str,
        limits: str,
        interface: Interface,
        tell: Callable[[str], None],
        carry_out: CarryOut,
        origin: str,
    ) -> World:
        session = self._session
        # What a phone or an agent sent are not the owner's words.
        words = "" if origin else said
        policy = session.policy(words, limits)
        desk = session.hands(JobDesk, policy, interface)
        desk.check_links_with(lambda: session.browser_bridge(interface, tell), tell)
        guard, ask = session.guard, session.recorded(interface)

        def confirm(question: Question) -> bool:
            try:
                return ask.confirm(question)
            except QuestionExpired:
                return False  # nobody at the PC: the job then leaves that part undone and says so

        listed: list[list[Found]] = []

        def all_files() -> list[Found]:
            # Read anew for each job: "last month's CSV" may have arrived a minute ago.
            if not listed:
                listed.append(files.FileIndex(session._folders).files())
            return listed[0]

        def agent(request: str, approved: str) -> Result:
            return carry_out(request, ". ".join(part for part in (words, limits, approved) if part))

        def fetch(start: Callable[[], object]) -> Path:
            folder = downloads.downloads_folder()
            before = downloads.snapshot(folder)
            start()
            try:
                return downloads.wait_for_new_file(folder, before, guard.check_running, DOWNLOAD_S)
            except downloads.DownloadError as exc:
                raise BrowserError(str(exc)) from exc

        def sleep(seconds: float) -> None:
            deadline = time.monotonic() + seconds
            while (left := deadline - time.monotonic()) > 0:
                guard.check_running()
                time.sleep(min(0.1, left))

        if self._windows is None:
            self._windows = RealWindows(session.controls, guard.check_running)
        return World(
            confirm=confirm,
            tell=tell,
            check=guard.check_running,
            now=lambda: dt.datetime.now().astimezone(),
            roots=session._folders,
            downloads=downloads.downloads_folder,
            documents=lambda: downloads.default_roots()[0],
            pictures=downloads.pictures_folder,
            files=all_files,
            open_file=self._open_file,
            browser=desk,
            windows=self._windows,
            front=lambda: _front(desk),
            read_front=lambda: self._read_front(desk),
            window_text=session._window_text,
            agent=agent,
            writer=session._writer,
            constraints=merged(policy.constraints, limits) if limits else policy.constraints,
            origin=origin,
            contacts=session.config.contacts,
            your_name=session.config.your_name,
            zone=time_zone(),
            data=self._data,
            fetch=fetch,
            schedule=self._plan,
            later=lambda question, request: session.on_later(question, request),
            news=lambda text: session.on_news(text),
            sleep=sleep,
            shared=self._shared,
        )

    def _open_file(self, path: Path) -> None:
        """Show a result. The work is done by then, so a file that does not open is no failure of the job."""
        if self._session.scope is not None:
            log.info("the result is not opened, because the user limited what may be used")
            return
        try:
            files.open_file(path, self._session._folders())
        except OSError as exc:
            log.warning("a result did not open: %s", type(exc).__name__)

    def _read_front(self, desk: JobDesk) -> tuple[str, str]:
        """Return the name and the text of the document in front: its file, or else what the window says."""
        title, address = desk.front_identity()
        path = documents.from_address(address, self._session._folders()) or documents.from_title(
            title, self._session._named_file
        )
        try:
            if path is not None:
                return path.stem, "\n".join(part.text for part in documents.read_file(path).parts)
            window = desk.observe("", beyond=False).active
            if window is None:
                raise JobError("there is no window in front that I could read")
            # A note that was never saved exists only in its window.
            return title.rsplit(" - ", 1)[0].strip(" *•"), desk.read_window(window)
        except (documents.DocumentError, UiaError) as exc:
            raise JobError(f"I could not read what is open: {exc}") from exc

    def _plan(self, request: str, when: str) -> str:
        """Save a schedule and return when it runs.

        Raises:
            ValueError: if the time is not understood or the schedule cannot be saved.
        """
        command = schedule.understand(f"{when} run {request}")
        if command is None or command.when is None:
            raise ValueError(f"I did not understand the time '{when}'")
        return self._session.schedules.add(request, command.when, dt.date.today()).when.text()


def _front(desk: JobDesk) -> Front:
    window = desk.observe("", beyond=False).active
    if window is None or desk._policy.is_sensitive(window):
        return Front()
    try:
        address = desk.front_address()
    except (StepError, UiaError):
        address = ""
    return Front(window.title, window.exe, window.hwnd, address)


def _failed(job: Job, message: str) -> Result:
    """Return a failure that still says what was done before it."""
    return Result("fail", f"{message.rstrip('.')}.", detail="\n".join(job.notes))
