"""Puts the parts together: models, guard, accessibility, and one agent per task."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from openskydive import apps
from openskydive.agent import Agent, Result, Step
from openskydive.audit import Audit
from openskydive.composer import Composer
from openskydive.config import SPEED_PROFILES, Config, instructions
from openskydive.decider import Decider, DeciderError
from openskydive.desktop import Desktop, Interface, Question
from openskydive.engine import ALL_MODELS, HOLO, PLANNER_SLOT, VISION_SLOT, Engine
from openskydive.grounder import Grounder
from openskydive.guard import Guard
from openskydive.memory import MemoryStore
from openskydive.planner import Planner, Situation
from openskydive.policy import Policy
from openskydive.tools import Choices
from openskydive.uia import Uia

log = logging.getLogger(__name__)


class _Recorded:
    """Passes confirmations on to the interface and records the answers."""

    def __init__(self, interface: Interface, audit: Audit) -> None:
        self._interface, self._audit = interface, audit
        self.highlight = interface.highlight
        self.waiting = interface.waiting
        self.annotate = interface.annotate
        self.clear_annotations = interface.clear_annotations

    def confirm(self, question: Question) -> bool:
        approved = self._interface.confirm(question)
        self._audit.confirmation(question.strict, approved)
        return approved


class Session:
    """Everything that stays alive between tasks. Use as a context manager."""

    def __init__(self, config: Config, guard: Guard, on_status: Callable[[str], None] | None = None) -> None:
        """Keep the settings; nothing starts until :meth:`start`."""
        self.config, self.guard = config, guard
        self.engine = Engine()
        self.audit = Audit()
        self.memory = MemoryStore()
        self._status = on_status or (lambda _text: None)
        self._uia: Uia | None = None
        self._installed: list[apps.App] = []
        self._planner: Planner | None = None
        self._decider: Decider | None = None
        self._grounder: Grounder | None = None
        self._composer: Composer | None = None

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
        self._warm_up()
        # Only from now on: a stop key pressed while loading must not break the start.
        self._planner.check = self._grounder.check = self._composer.check = self.guard.check_running
        return self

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
        assert self._uia is not None  # noqa: S101 - start() came first
        assert self._planner is not None  # noqa: S101 - start() came first
        self.guard.clear_stop(stops_before)
        policy = Policy(goal if said is None else said, self.config.blocked_windows)
        speed = SPEED_PROFILES[self.config.action_speed]
        hands = Desktop(
            self.guard,
            self._uia,
            policy,
            _Recorded(interface, self.audit),
            self._installed,
            self._grounder,
            self._decider,
            speed=speed,
            memory=self.memory,
            composer=self._composer,
        )

        def record(step: Step) -> None:
            self.audit.step(step)
            if on_step:
                on_step(step)

        started = time.perf_counter()
        result = Agent(
            self._planner,
            hands,
            self.guard,
            self._decider,
            record,
            on_plan,
            self.config.tips,
            self.memory.prompt_text,
        ).run(goal)
        self.audit.result(result, time.perf_counter() - started)
        return result

    def close(self) -> None:
        """Stop the models and the accessibility worker."""
        if self._uia:
            self._uia.close()
        self.engine.stop()

    def __enter__(self) -> Session:
        return self.start()

    def __exit__(self, *_exc: object) -> None:
        self.close()
