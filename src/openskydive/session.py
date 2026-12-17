"""Puts the parts together: models, guard, accessibility, and one agent per task."""

from __future__ import annotations

import logging
import time
from collections import deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import TypeVar

import httpx

from openskydive import apps, lookout, macro_words, routines, windows
from openskydive.agent import Agent, Result, Step
from openskydive.audit import Audit
from openskydive.coder import Coder
from openskydive.composer import Composer
from openskydive.config import SPEED_PROFILES, Config, instructions
from openskydive.decider import Decider, DeciderError
from openskydive.desktop import Desktop, Interface, Question
from openskydive.engine import ALL_MODELS, HOLO, PLANNER_SLOT, VISION_SLOT, Engine
from openskydive.errands import Writer
from openskydive.grounder import Grounder
from openskydive.guard import Guard, GuardDead, Interrupted, Stopped
from openskydive.helpers import ClaudeHelper, Helper, LocalHelper, MimoHelper, PoeHelper
from openskydive.macro_maker import Maker
from openskydive.macro_mode import MacroMode
from openskydive.macro_run import MacroRunner, Pause, Turn
from openskydive.macros import Macro, MacroStore, outline, step_text
from openskydive.memory import MemoryStore
from openskydive.planner import Planner, Situation
from openskydive.policy import Policy, Tier, holds_secret
from openskydive.recent import Recent
from openskydive.sheets import SheetRef, Table, find_sheet
from openskydive.skills import find_skills
from openskydive.tools import Choices
from openskydive.uia import Uia, UiaError
from openskydive.webdesk import WebDesk
from openskydive.workflow import Workflow

log = logging.getLogger(__name__)

D = TypeVar("D", bound=Desktop)

# How many finished requests "save the last three requests as a routine" can reach back to.
REMEMBERED = 10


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

        def noted(turn: Turn, seconds: float) -> None:
            self._session.audit.turn(turn.index, turn.row, turn.state, seconds)

        def by_agent(request: str) -> Result:
            return self._session.agent(desk, self._on_step, self._tell).run(request)

        runner = MacroRunner(desk, by_agent, self._session.guard, self._tell, self._session.pause, noted)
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

    def start(self) -> Session:
        """Load the models and the app list, and warm the models up.

        Raises:
            EngineError: if the main model cannot run.
        """
        self._status("Loading models")
        with ThreadPoolExecutor(max_workers=2) as pool:
            index = pool.submit(apps.installed)
            self.engine.start(ALL_MODELS if self.config.use_decision_model else (HOLO,))
            self._uia = Uia()
            self._installed = index.result()
        holo = self.engine.client("holo")
        assert holo is not None  # noqa: S101 - start() raised otherwise
        self._planner = Planner(holo, instructions(), slot=PLANNER_SLOT)
        self._grounder = Grounder(holo, VISION_SLOT)
        self._composer = Composer(holo, VISION_SLOT)
        if client := self.engine.client("decider"):
            self._decider = Decider(client)
        writer = Writer(holo, VISION_SLOT, self.config.helpers, self.config.your_name)
        self._workflow = self._make_workflow(writer, holo)
        maker = Maker(holo, VISION_SLOT)
        self.macros = MacroMode(MacroStore(is_secret=holds_secret), maker)
        self._warm_up()
        # Only from now on: a stop key pressed while loading must not break the start.
        self._planner.check = self._grounder.check = self._composer.check = self.guard.check_running
        writer.check = maker.check = self.guard.check_running
        return self

    def _make_workflow(self, writer: Writer, holo: httpx.Client) -> Workflow:
        """Connect the part for requests with several steps with the models that the user has switched on."""
        config = self.config
        known: dict[str, Callable[[], Helper]] = {
            "mimo": lambda: MimoHelper(config.mimo_model),
            "claude": lambda: ClaudeHelper(config.claude_model),
            "poe": lambda: PoeHelper(config.poe_model, config.poe_points),
        }
        helpers: dict[str, Helper] = {"local": LocalHelper(holo, VISION_SLOT)}
        helpers |= {name: known[name]() for name in config.helpers}

        def make_coder(helper: Helper, tell: Callable[[str], None]) -> Coder:
            # The local model has no room for the list of skills next to a program.
            skills = {} if helper.name == "local" else find_skills(config.skills)
            return Coder(helper, skills, self.guard.check_running, tell)

        return Workflow(writer, self.guard, config.contacts, helpers, config.coder, make_coder, apps.open_result_folder)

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
        about_macros = self._macro(goal, interface, on_step, tell) if alone else None
        command = routines.understand(goal, list(self.routines.load())) if alone and not about_macros else None
        if about_macros:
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
            result = carry_out(request, request)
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
        """Stop the models and the accessibility worker."""
        self.lookout.stop()
        for connection in (self._uia, self._watching_uia):
            if connection:
                connection.close()
        self.engine.stop()

    def __enter__(self) -> Session:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()
