"""Puts the parts together: models, guard, accessibility, and one agent per task."""

from __future__ import annotations

import datetime as dt
import logging
import re
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, TypeVar

import httpx

from openskydive import apps, documents, files, language, lookout, macro_words, routines, schedule, windows
from openskydive.agent import Agent, Result, Step
from openskydive.audit import Audit
from openskydive.browser_bridge import Bridge, BridgeError, find_firefox
from openskydive.chat import BIG, Route, Server, probe
from openskydive.coder import Coder
from openskydive.composer import Composer
from openskydive.config import SPEED_PROFILES, BrainJob, Config, instructions
from openskydive.decider import Decider, DeciderError
from openskydive.desktop import Desktop, Interface, Question
from openskydive.downloads import default_roots
from openskydive.engine import ALL_MODELS, HOLO, PLANNER_SLOT, VISION_SLOT, Engine, ModelSpec, free_vram_mib
from openskydive.errands import Mail, Note, Writer
from openskydive.extract import ModelChooser
from openskydive.grounder import Grounder
from openskydive.guard import Guard, GuardDead, Interrupted, Stopped
from openskydive.helpers import ClaudeHelper, Helper, LocalHelper, MimoHelper, PoeHelper
from openskydive.lineup import (
    BrainDecider,
    BrainProcess,
    Lineup,
    MemoryWatch,
    find_control,
    memory_mib,
    plan_lineup,
    port_of,
)
from openskydive.loopback import local_client
from openskydive.macro_maker import Maker
from openskydive.macro_mode import MacroMode
from openskydive.macro_run import MacroRunner, MacroTools, Pause, Turn
from openskydive.macros import Macro, MacroStore, outline, step_text
from openskydive.memory import MemoryStore
from openskydive.paths import BROWSER_PROFILE, DATA_DIR
from openskydive.planner import Planner, Situation
from openskydive.policy import Policy, Tier, holds_secret
from openskydive.recent import Recent
from openskydive.sheets import SheetRef, Table, find_sheet
from openskydive.skills import find_skills
from openskydive.state import clean
from openskydive.tools import Choices
from openskydive.uia import Uia, UiaError
from openskydive.webdesk import WebDesk
from openskydive.workflow import Workflow

log = logging.getLogger(__name__)

D = TypeVar("D", bound=Desktop)

# How many finished requests "save the last three requests as a routine" can reach back to.
REMEMBERED = 10
# A whole web page from the brain takes under a minute at about 150 tokens per second.
BRAIN_TIMEOUT_S = 120.0
# Output of a Strata server that the app started; its run log, not content.
BRAIN_LOG = DATA_DIR / "log" / "brain-server.log"


def _known_folder(name: str) -> Path | None:
    """Return Downloads, Documents or Desktop by name, for schedules that watch a folder."""
    return next((root for root in default_roots() if root.name.casefold() == name.casefold()), None)


class _Recorded:
    """Passes confirmations on to the interface and records the answers."""

    def __init__(self, interface: Interface, audit: Audit) -> None:
        self._interface, self._audit = interface, audit
        self.highlight = interface.highlight
        self.waiting = interface.waiting
        self.annotate = interface.annotate
        self.clear_annotations = interface.clear_annotations
        self.show_numbers = interface.show_numbers

    def confirm(self, question: Question) -> bool:
        approved = self._interface.confirm(question)
        self._audit.confirmation(question.strict, approved)
        return approved


class _MacroHands:
    """What macro mode needs from the computer, for one request."""

    def __init__(
        self,
        session: Session,
        interface: Interface,
        on_step: Callable[[Step], None],
        tell: Callable[[str], None],
        request: str,
    ) -> None:
        self._session, self._interface, self._on_step, self._tell = session, interface, on_step, tell
        self._request = request

    def front_sheet(self) -> SheetRef | None:
        return find_sheet(self._session.hands(WebDesk, Policy(self._request), self._interface).front_address())

    def read_sheet(self, ref: SheetRef) -> Table:
        return self._session.hands(WebDesk, Policy(self._request), self._interface).read_sheet(ref)

    def run_macro(self, macro: Macro, values: dict[str, str], dry: bool) -> Result:
        # The user has read and approved these steps, so their words count as the user's own. What the rows of a sheet
        # or a page say is never among them.
        approved = [step_text(step) for _, step in outline(macro)]
        policy = Policy(" ".join([self._request, *approved, *values.values()]), self._session.config.blocked_windows)
        desk = self._session.hands(WebDesk, policy, self._interface)
        if not dry and self._session.config.browser_bridge != "off":
            desk.use_bridge(lambda: self._session.browser_bridge(self._interface, self._tell), self._tell)

        def noted(turn: Turn, seconds: float) -> None:
            self._session.audit.turn(turn.index, turn.row, turn.state, seconds)

        def by_agent(request: str) -> Result:
            return self._session.agent(desk, self._on_step, self._tell).run(request)

        runner = MacroRunner(
            desk, by_agent, self._session.guard, self._tell, self._session.pause, noted, self._session.macro_tools()
        )
        self._session.macro_running = True
        try:
            return runner.run(macro, values, dry=dry)
        finally:
            self._session.macro_running = False
            self._session.pause.release()


class Session:
    """Everything that stays alive between tasks. Use as a context manager."""

    def __init__(self, config: Config, guard: Guard, on_status: Callable[[str], None] | None = None) -> None:
        """Keep the settings; nothing starts until :meth:`start`."""
        self.config, self.guard = config, guard
        self.engine = Engine()
        self.audit = Audit()
        self.memory = MemoryStore()
        self.routines = routines.Routines(is_secret=holds_secret)
        self.recent = Recent()
        self.macros: MacroMode | None = None
        # Holds a running macro between two steps; used from the interface thread.
        self.pause = Pause()
        self.macro_running = False
        # Called from another thread with a sentence for the user when something they wait for has happened.
        self.on_news: Callable[[str], None] = lambda text: log.info("nobody listens for news")
        self.lookout = lookout.Lookout(self._window_text, windows.exists, lambda text: self.on_news(text))
        # The last finished requests, newest last; ``None`` for those that make no sense on their own.
        self._finished: deque[str | None] = deque(maxlen=REMEMBERED)
        self._status = on_status or (lambda _text: None)
        self._uia: Uia | None = None
        # The lookout reads with its own connection, so that a slow page never delays a task.
        self._watching_uia: Uia | None = None
        self._installed: list[apps.App] = []
        self._planner: Planner | None = None
        self._decider: Decider | None = None
        self._grounder: Grounder | None = None
        self._composer: Composer | None = None
        self._workflow: Workflow | None = None
        self._brain_server: Server | None = None
        self._route: Callable[[BrainJob], Route] | None = None
        self._writer: Writer | None = None
        self._brain_process: BrainProcess | None = None
        self._bridge: Bridge | None = None
        self._bridge_declined = False
        self._memory_watch = MemoryWatch(lambda text: self.on_news(text))
        self.schedules = schedule.ScheduleStore()
        self.file_index = files.FileIndex(lambda: self._folders())
        # Called from the scheduler's thread with a schedule that is due; returns whether the interface took it (CR6).
        self.on_due: Callable[[schedule.Due], bool] = lambda _due: False
        self._scheduler = schedule.Scheduler(
            self.schedules, lambda due: self.on_due(due), lambda text: self.on_news(text), folders=_known_folder
        )

    def start(self) -> Session:
        """Load the models and the app list, and warm the models up.

        Raises:
            EngineError: if the main model cannot run.
        """
        self._status("Loading models")
        wanted, lineup = self._lineup()
        with ThreadPoolExecutor(max_workers=2) as pool:
            index = pool.submit(apps.installed)
            self.engine.start(wanted)
            self._uia = Uia()
            self._installed = index.result()
        if lineup is not None and "brain" in lineup.start:
            self._start_brain(lineup.brain_reserve_mib)
        holo = self.engine.client("holo")
        assert holo is not None  # noqa: S101 - start() raised otherwise
        self._planner = Planner(holo, instructions(), slot=PLANNER_SLOT)
        self._grounder = Grounder(holo, VISION_SLOT)
        self._composer = Composer(holo, VISION_SLOT)
        route = self._route = self._routes(holo)
        if client := self.engine.client("decider"):
            self._decider = Decider(client)
        elif self._brain_server is not None and "sort" in self.config.brain_jobs and self.config.use_decision_model:
            # d1-2B did not fit beside the brain; the brain sorts requests instead (27 of 28 on the held-out set).
            self._decider = BrainDecider(route("sort"))
            log.info("the brain sorts requests; d1-2B is off")
        self._memory_watch.start()
        self._scheduler.start()
        writer = self._writer = Writer(route("write"), helpers=self.config.helpers, name=self.config.your_name)
        self._workflow = self._make_workflow(writer, route("code"))
        maker = Maker(route("draft"))
        self.macros = MacroMode(MacroStore(is_secret=holds_secret), maker)
        self._warm_up()
        # Only from now on: a stop key pressed while loading must not break the start.
        self._planner.check = self._grounder.check = self._composer.check = self.guard.check_running
        writer.check = maker.check = self.guard.check_running
        return self

    def macro_tools(self) -> MacroTools:
        """Return what the macro steps extract, draft_mail and download need from the models and the settings."""
        writer, extra = self._writer, [Path(p).expanduser() for p in self.config.macro_folders]
        chooser = ModelChooser(self._route("draft")) if self._route else None
        if chooser:
            chooser.check = self.guard.check_running

        def write_mail(about: str, facts: list[str]) -> Mail:
            assert writer is not None  # noqa: S101 - only offered when there is a writer
            # The facts come from the row; the model sees them as notes, never as the user's words.
            return writer.mail(about, "", about, [Note("the sheet", "\n".join(facts))])

        return MacroTools(
            choose=chooser,
            write_mail=write_mail if writer else None,
            roots=lambda: [*default_roots(), *extra],
        )

    def _lineup(self) -> tuple[tuple[ModelSpec, ...], Lineup | None]:
        """Return the models to start; with ``brain_start = "auto"``, plan them together with the brain first."""
        wanted = ALL_MODELS if self.config.use_decision_model else (HOLO,)
        if not (self.config.brain and self.config.brain_start == "auto"):
            return wanted, None
        if probe(local_client(self.config.brain_url)):
            log.info("a brain already answers at %s; it is used, not started", self.config.brain_url)
            return wanted, None
        lineup = plan_lineup(
            free_vram_mib(), memory_mib()[0], want_brain=True, want_decider=self.config.use_decision_model
        )
        for note in lineup.notes:
            log.info("line-up: %s", note)
            self._status(note[0].upper() + note[1:])
        return tuple(spec for spec in ALL_MODELS if spec.name in lineup.start), lineup

    def _start_brain(self, reserve_mib: int) -> None:
        """Start the Strata server that the settings name, after Holo, and wait until it answers."""
        control = Path(self.config.strata_control) if self.config.strata_control else find_control()
        if control is None:
            self._status("Strata was not found, so Holo writes")
            return
        process = BrainProcess(
            control, Path(self.config.brain_config).expanduser(), port_of(self.config.brain_url), BRAIN_LOG
        )
        if problem := process.problem():
            self._status(f"The brain cannot start: {problem}")
            return
        self._status("Starting the brain")
        client = local_client(self.config.brain_url)
        if process.start(reserve_mib, ready=lambda: bool(probe(client))):
            self._brain_process = process
        else:
            process.stop()
            self._status("The brain did not start; Holo writes")

    def _routes(self, holo: httpx.Client) -> Callable[[BrainJob], Route]:
        """Return a function that gives each text job its route: the brain if it is switched on for it, else Holo.

        Seeing, planning clicks and drawing always stay with Holo; they are not routed here.
        """
        small = Server(holo, HOLO.name)
        brain = self._brain_server = self._brain()

        def route(job: BrainJob) -> Route:
            on_holo = Route(small, VISION_SLOT, job, on_served=self.audit.served)
            if brain is None or job not in self.config.brain_jobs:
                return on_holo
            return Route(brain, -1, job, fallback=on_holo, on_served=self.audit.served)

        return route

    def _brain(self) -> Server | None:
        """Connect to the bigger local model if the settings name one. It may be down now and come up later."""
        if not self.config.brain:
            return None
        client = local_client(self.config.brain_url, timeout=BRAIN_TIMEOUT_S)
        name = probe(client)
        if name:
            self._status(f"Writing with {name}")
        else:
            log.warning("the brain at %s does not answer; Holo writes until it does", self.config.brain_url)
        return Server(
            client,
            name or "the bigger local model",
            BIG,
            {"reasoning_effort": "none"},
            up=bool(name),
            probe=lambda: probe(client),
            on_down=lambda text: self.on_news(text),
        )

    def _make_workflow(self, writer: Writer, local: Route) -> Workflow:
        """Connect the part for requests with several steps with the models that the user has switched on."""
        config = self.config
        known: dict[str, Callable[[], Helper]] = {
            "mimo": lambda: MimoHelper(config.mimo_model),
            "claude": lambda: ClaudeHelper(config.claude_model),
            "poe": lambda: PoeHelper(config.poe_model, config.poe_points),
        }
        helpers: dict[str, Helper] = {"local": LocalHelper(local)}
        helpers |= {name: known[name]() for name in config.helpers}

        def make_coder(helper: Helper, tell: Callable[[str], None]) -> Coder:
            # Holo has no room for the list of skills next to a program; the brain has.
            small = helper.name == "local" and local.budget.prompt < BIG.prompt
            skills = {} if small else find_skills(config.skills)
            return Coder(helper, skills, self.guard.check_running, tell)

        return Workflow(
            writer, self.guard, config.contacts, helpers, config.coder, make_coder, apps.open_result_folder,
            self._read_document,
        )  # fmt: skip

    def _warm_up(self) -> None:
        """Make the first real request as fast as later ones: it would otherwise compile GPU code first."""
        assert self._planner is not None  # noqa: S101 - called by start()
        self._planner.next_action(Situation("say hello", [], ["main"], [], [], Choices()))
        if self._decider:
            try:
                self._decider.route("hello", [])
            except DeciderError as exc:
                log.warning("decision model unavailable: %s", exc)
                self._decider = None

    def run_task(
        self,
        goal: str,
        interface: Interface,
        on_step: Callable[[Step], None] | None = None,
        on_plan: Callable[[str], None] | None = None,
        said: str | None = None,
        stops_before: int | None = None,
    ) -> Result:
        """Carry out one request and return how it ended. Call from one worker thread only.

        Args:
            goal: The request as the planner gets it.
            interface: Asks for confirmations.
            on_step: Called after every step.
            on_plan: Called with a short description before every step.
            said: Only the user's own words, when ``goal`` also contains others, such as a question they answered.
            stops_before: ``guard.stops`` when the request was made.
        """
        self.guard.clear_stop(stops_before)
        started = time.perf_counter()
        tell = on_plan or (lambda _text: None)

        def carry_out(request: str, words: str) -> Result:
            return self._carry_out(request, words, interface, on_step, tell)

        # An answer or a correction belongs to an earlier request; it can be neither a routine nor the name of one.
        alone = said is None or said == goal
        about_schedules = (self._schedule(goal) or self._open_file(goal)) if alone else None
        about_macros = self._macro(goal, interface, on_step, tell) if alone and not about_schedules else None
        command = (
            routines.understand(goal, list(self.routines.load()))
            if alone and not about_macros and not about_schedules
            else None
        )
        if about_schedules:
            result = about_schedules
        elif about_macros:
            result = about_macros
        elif command:
            result = self._routine(command, carry_out, tell)
        else:
            result = carry_out(goal, goal if said is None else said)
            if result.end == "done":
                self._finished.append(goal if alone else None)
            if self.macros and alone:
                self.macros.did(goal, result)
        self.audit.result(result, time.perf_counter() - started)
        return result

    def _schedule(self, request: str) -> Result | None:
        """Add, list, pause, resume, renew or delete schedules (CR6); ``None`` if the request is about none."""
        try:
            command = schedule.understand(request)
        except schedule.ScheduleError as exc:
            return Result("fail", f"{exc}.")
        if command is None:
            return None
        store = self.schedules
        if command.kind == "add":
            assert command.when is not None  # noqa: S101 - every add command has a time or an event
            if not self._runs_saved(command.request):
                return Result("fail", "I can only schedule a saved macro or routine, such as: run the price checker "
                                      "macro. Save it first.")  # fmt: skip
            try:
                made = store.add(command.request, command.when, dt.date.today())
            except schedule.ScheduleError as exc:
                return Result("fail", f"{exc}.")
            return Result("done", f'"{made.name}" will ask you {made.when.text()}, until {made.expires:%d %B %Y}.')
        found = store.load()
        if command.kind == "list":
            if not found:
                return Result("done", "There are no schedules.")
            lines = [f"{s.name}: {s.when.text()}{' (paused)' if s.paused else ''}" for s in found]
            return Result("done", f"{len(found)} schedule{'s' if len(found) > 1 else ''}.", detail="\n".join(lines))
        if command.kind in {"pause", "resume"}:
            store.save([s.model_copy(update={"paused": command.kind == "pause"}) for s in found])
            return Result("done", "All schedules are paused." if command.kind == "pause" else "Schedules are on again.")
        target = store.find(command.name)
        if target is None:
            return Result("fail", f'I have no single schedule called "{clean(command.name, 40)}".')
        if command.kind == "delete":
            store.save([s for s in found if s != target])
            return Result("done", f'Deleted the schedule "{target.name}".')
        renewed = target.model_copy(update={"expires": dt.date.today() + dt.timedelta(days=schedule.KEEP_DAYS)})
        store.save([renewed if s == target else s for s in found])
        return Result("done", f'"{target.name}" runs until {renewed.expires:%d %B %Y}.')

    def _open_file(self, request: str) -> Result | None:
        """Open a file of the user's by its name, or offer a short list (CR7); ``None`` if not about a file."""
        number = files.choice(request)
        wanted = None if number is not None else files.understand(request)
        if wanted is None and number is None:
            return None
        index = self.file_index
        if number is not None:
            if not index.offered:
                return None
            if number >= len(index.offered):
                return Result("fail", f"There is no number {number + 1}; say a number from 1 to {len(index.offered)}.")
            path = index.offered[number]
        else:
            assert wanted is not None  # noqa: S101 - checked above
            found = index.search(wanted)
            if not found:
                return Result("fail", "I found no such file in Documents, Desktop or Downloads.")
            winner = files.clear_winner(found, wanted)
            if winner is None:
                index.offered = [item.path for item in found[: files.MAX_LISTED]]
                count = len(index.offered)
                return Result("done", f"Which one? Say open 1 to {count}.", detail=files.describe(found), stays=True)
            path = winner.path
        index.offered = []
        try:
            files.open_file(path, self._folders())
        except (PermissionError, OSError) as exc:
            return Result("fail", f"I could not open {path.name}: {exc}.")
        return Result("done", f"Opened {path.name}.")

    def _read_document(self, desk: Any, question: str, plan: Callable[[str], None]) -> list[Note] | None:
        """Read the open PDF, Word or text file, or a long web page, whole (CR8); ``None`` for a short page.

        Raises:
            DocumentError: if the open file cannot be read, such as a scanned PDF.
        """
        writer = self._writer
        if writer is None:
            return None
        title, address = desk.front_identity()
        path = documents.from_address(address, self._folders()) or documents.from_title(title, self._named_file)
        if path is not None:
            plan(f"Reading {path.name}")
            document = documents.read_file(path)
        else:
            outcome, page = desk.read_front()
            if page is None or len(page.raw) <= writer.room:
                return None  # a short page is read as before
            plan(f"Reading the whole page {clean(page.title, 40)}")
            document = documents.from_page(page.title, page.raw)

        def summarize(label: str, text: str) -> str:
            plan(f"Reading {label}")
            about = f"a summary of {label} in at most {documents.MAX_SUMMARY_WORDS} words, keeping the [page] names"
            return writer.text("summarize this part of the document", about, [Note(label, text)])

        return documents.notes_for(document, question, writer.room, summarize)

    def _named_file(self, name: str) -> Path | None:
        """Return the one file of the user's that has exactly this name."""
        same = [f.path for f in self.file_index.files() if f.path.name.casefold() == name.casefold()]
        return same[0] if len(same) == 1 else None

    def _folders(self) -> list[Path]:
        """Return the folders whose files may be opened, read or written: the usual three and those in the settings."""
        return [*default_roots(), *(Path(p).expanduser() for p in self.config.macro_folders)]

    def _runs_saved(self, request: str) -> bool:
        """Return whether ``request`` runs a saved macro or routine, which are the only things that may be scheduled."""
        macro_names = list(self.macros.store.load()) if self.macros else []
        said = macro_words.understand(request, macro_names)
        if said is not None and said.kind == "run":
            return True
        bare = re.sub(r"^(?:run|start|do)\s+(?:the\s+|my\s+)?(?:routine\s+)?", "", request, flags=re.IGNORECASE)
        found = routines.understand(bare, list(self.routines.load()))
        return found is not None and found.kind == "run"

    def _macro(
        self,
        request: str,
        interface: Interface,
        on_step: Callable[[Step], None] | None,
        tell: Callable[[str], None],
    ) -> Result | None:
        """Let macro mode answer ``request``; ``None`` if it has nothing to do with macros."""
        assert self.macros is not None  # noqa: S101 - start() came first
        hands = _MacroHands(self, interface, self._recorder(on_step), tell, request)
        try:
            return self.macros.handle(request, hands, tell)
        except Stopped:
            return Result("stopped", "Stopped.")
        except Interrupted:
            return Result("fail", "You took over the mouse or keyboard, so I stopped there.")
        except GuardDead as exc:
            return Result("fail", f"I had to stop: {exc}.")
        except UiaError:
            return Result("fail", "The window did not answer.")

    def _recorder(self, on_step: Callable[[Step], None] | None) -> Callable[[Step], None]:
        """Return a function that logs a step and then tells the interface."""

        def record(step: Step) -> None:
            self.audit.step(step)
            if on_step:
                on_step(step)

        return record

    def hands(self, kind: type[D], policy: Policy, interface: Interface) -> D:
        """Make the part that reads and operates the desktop under ``policy``."""
        assert self._uia is not None  # noqa: S101 - start() came first
        return kind(
            self.guard,
            self._uia,
            policy,
            _Recorded(interface, self.audit),
            self._installed,
            self._grounder,
            self._decider,
            speed=SPEED_PROFILES[self.config.action_speed],
            memory=self.memory,
            composer=self._composer,
            recent=self.recent,
        )

    def agent(
        self, hands: Desktop, record: Callable[[Step], None], on_plan: Callable[[str], None], found: str = ""
    ) -> Agent:
        """Make the agent for one request."""
        assert self._planner is not None  # noqa: S101 - start() came first
        return Agent(
            self._planner,
            hands,
            self.guard,
            self._decider,
            record,
            on_plan,
            self.config.tips,
            self.memory.prompt_text,
            found,
            self.recent,
        )

    def _routine(
        self, command: routines.Command, carry_out: Callable[[str, str], Result], tell: Callable[[str], None]
    ) -> Result:
        """Save, run, list or delete a routine."""
        saved = self.routines.load()
        if command.kind == "list":
            return Result("done", routines.spoken_list(saved))
        if command.kind == "delete":
            if self.routines.delete(command.name):
                return Result("done", f'I deleted the routine "{command.name}".')
            return Result("fail", f'There is no routine "{command.name}". {routines.spoken_list(saved)}')
        if command.kind == "run":
            if command.name not in saved:
                return Result("fail", f'There is no routine "{command.name}". {routines.spoken_list(saved)}')
            return self._run_routine(command.name, saved[command.name], carry_out, tell)
        requests: list[str | None] = [command.what]
        if command.kind == "save last":
            requests = list(self._finished)[-command.count :]
            if len(requests) < command.count:
                return Result("fail", "There is not enough to save yet. Do it once, then save it.")
        plain = [r for r in requests if r is not None]
        if len(plain) < len(requests):
            return Result("fail", "I can only save requests that you said in one go, without answers or corrections.")
        try:
            replaced = self.routines.save(command.name, plain)
        except routines.RoutineError as exc:
            return Result("fail", f"{exc}.")
        done = "I replaced the routine" if replaced else "Saved. Just say"
        return Result("done", f'{done} "{command.name}": {", then ".join(plain)}.')

    def _run_routine(
        self, name: str, requests: list[str], carry_out: Callable[[str, str], Result], tell: Callable[[str], None]
    ) -> Result:
        """Carry out the requests of a routine one after another; the first that does not work ends it."""
        steps: list[Step] = []
        messages: list[str] = []
        for number, request in enumerate(requests, 1):
            if len(requests) > 1:
                tell(f"{name}, {number} of {len(requests)}: {request}")
            # A request saved in French takes the same fast paths as when it was said (CR10).
            english = found.text if (found := language.to_english(request)) else request
            result = carry_out(english, english)
            steps += result.steps
            messages.append(result.message)
            if result.end != "done":
                if result.end == "fail" and number < len(requests):
                    messages.append("I left out the rest of the routine.")
                return Result(result.end, messages[-1] if result.end == "ask" else " ".join(messages), steps)
        return Result("done", messages[-1] if len(messages) == 1 else f'"{name}" is done.', steps)

    def _watch(self, condition: lookout.Condition, hands: Desktop, policy: Policy) -> Result:
        """Begin to watch the window in front."""
        if condition.kind == "unclear":
            return Result(
                "fail", "Tell me which words to look for, for example: tell me when the page says download complete."
            )
        window = hands.observe("", beyond=False).active
        if window is None:
            return Result("fail", "There is no window in front that I could watch.")
        verdict = policy.read(window)
        if verdict.tier is Tier.REFUSE:
            return Result("fail", f"I left it, because {verdict.why}.")
        worked, message = self.lookout.add(condition, window.hwnd)
        return Result("done" if worked else "fail", message)

    def _window_text(self, hwnd: int) -> str | None:
        """Read a window for the lookout. A minimized one is not up to date, so it counts as unreadable."""
        if self._watching_uia is None:
            self._watching_uia = Uia()
        return None if windows.describe(hwnd).minimized else self._watching_uia.text(hwnd)

    def _carry_out(
        self,
        goal: str,
        said: str,
        interface: Interface,
        on_step: Callable[[Step], None] | None,
        on_plan: Callable[[str], None],
    ) -> Result:
        """Carry out one request that is not about routines."""
        assert self._workflow is not None and self.macros is not None  # noqa: S101 - start() came first
        if goal == said and lookout.wants_stop(goal):
            count = self.lookout.stop()
            return Result("done", "I stopped watching." if count else "I was not watching anything.")
        policy = Policy(said, self.config.blocked_windows)
        hands = self.hands(Desktop, policy, interface)
        if goal == said and (condition := lookout.understand(goal)):
            return self._watch(condition, hands, policy)

        record = self._recorder(on_step)
        mode = self.macros

        def work_on_screen(request: str, found: str = "") -> Result:
            return self.agent(hands, record, on_plan, found).run(request)

        def run_macro(name: str, inputs: str) -> Result:
            return mode.run_part(name, inputs, _MacroHands(self, interface, record, on_plan, said))

        saved = mode.store.load()
        named = {name: saved[name].description for name in macro_words.mentioned(said, saved)}
        result = self._workflow.run(goal, said, hands, work_on_screen, record, on_plan, named, run_macro)
        return result or work_on_screen(goal)

    def close(self) -> None:
        """Stop the models and the accessibility worker. A brain is only stopped if this session started it."""
        self.lookout.stop()
        self._memory_watch.stop()
        self._scheduler.stop()
        for connection in (self._uia, self._watching_uia):
            if connection:
                connection.close()
        self.engine.stop()
        if self._brain_process is not None:
            self._brain_process.stop()
            self._brain_process = None
        if self._bridge is not None:
            self._bridge.stop()
            self._bridge = None

    def browser_bridge(self, interface: Interface, tell: Callable[[str], None]) -> Bridge | None:
        """Return the OpenSkyDive browser for web steps (CR9), starting it after asking; ``None`` to use UI Automation.

        It is asked once per start of OpenSkyDive; a "no" holds until the next start.
        """
        if self.config.browser_bridge == "off" or self._bridge_declined:
            return None
        if self._bridge is not None and self._bridge.alive:
            return self._bridge
        self._bridge = None
        firefox = find_firefox()
        if firefox is None:
            tell("Firefox is not installed, so web steps use the normal browser")
            return None
        question = Question(
            "Start the OpenSkyDive browser for the web steps?",
            "it is Firefox with a profile of its own that OpenSkyDive controls; sign in there once to your sites",
            False,
        )
        if not _Recorded(interface, self.audit).confirm(question):
            self._bridge_declined = True
            return None
        tell("Starting the OpenSkyDive browser")
        try:
            self._bridge = Bridge.start(firefox, BROWSER_PROFILE, check=self.guard.check_running)
        except BridgeError as exc:
            log.warning("browser bridge: %s", exc)
            tell(f"The OpenSkyDive browser did not start ({exc}), so web steps use the normal browser")
        return self._bridge

    def __enter__(self) -> Session:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()
