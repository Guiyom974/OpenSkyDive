"""Carries out requests with several parts: one step after another, each able to use what earlier ones found.

A request that is only about the screen goes to :class:`openskydive.agent.Agent` as before. Steps never widen what is
allowed: the policy judges every action by the user's own words, not by the wording of a step.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Protocol

from openskydive.agent import Result, Step, Watch, review_result
from openskydive.coder import Coder, CoderError
from openskydive.desktop import EffectStatus, NeedsFreshLookError, Outcome, no_effect, verified
from openskydive.documents import DocumentError
from openskydive.errands import Errand, ErrandError, Mail, Note, Writer, in_user_words, may_have_parts
from openskydive.guard import GuardDead, Interrupted, Stopped
from openskydive.helpers import Helper, HelperError
from openskydive.limits import Constraints
from openskydive.pages import SITES, Page, Site, headlines, is_address
from openskydive.sandbox import SandboxError
from openskydive.state import clean, words
from openskydive.tools import Call

log = logging.getLogger(__name__)

TITLES = {"mimo": "MiMo", "claude": "Claude", "poe": "Poe", "local": "the local model"}


class Desk(Protocol):
    """The part of :class:`openskydive.desktop.Desktop` used here; tests replace it."""

    def read_site(self, site: Site, about: str) -> tuple[Outcome, Page | None]:
        """Open a search on a site and read the result page."""

    def read_front(self) -> tuple[Outcome, Page | None]:
        """Read the page or document in front."""

    def front_identity(self) -> tuple[str, str]:
        """Return the title and, for a browser, the address of the window in front."""

    def draft_mail(self, mail: Mail, to: str, address: str) -> Outcome:
        """Put a mail into Gmail without sending it."""

    def write_note(self, text: str) -> Outcome:
        """Put a text into a new Notepad tab."""

    def may_send(self, helper: str, place: str, text: str, attached: str) -> Outcome | None:
        """Ask, if needed, whether text may go to another model; ``None`` means yes."""


@dataclass
class _Progress:
    """What has been done of one request; kept when a step needs an answer from the user."""

    goal: str
    said: str
    waiting: list[Errand]
    total: int
    notes: list[Note] = field(default_factory=list)
    messages: list[str] = field(default_factory=list)


class _Ended(Exception):  # noqa: N818 - not an error: it carries the result
    """A step ended the whole request."""

    def __init__(self, result: Result) -> None:
        super().__init__(result.message)
        self.result = result


class Workflow:
    """Runs the steps of one request after another. One instance stays for the whole session."""

    def __init__(
        self,
        writer: Writer,
        watch: Watch,
        contacts: Mapping[str, str],
        helpers: Mapping[str, Helper],
        coder: str = "local",
        make_coder: Callable[[Helper, Callable[[str], None]], Coder] | None = None,
        show_folder: Callable[[Path], None] = lambda _path: None,
        read_document: Callable[[Desk, str, Callable[[str], None]], list[Note] | None] | None = None,
    ) -> None:
        """Connect the parts. ``read_document`` reads an open file or a long page whole (CR8), else ``None``.

        Args:
            writer: Splits requests and writes texts.
            watch: The guard.
            contacts: Mail addresses by the name that the user says.
            helpers: The models that the user has switched on, and the local one.
            coder: Which of them writes programs, unless the user names another.
            make_coder: Makes the part that writes programs.
            show_folder: Opens a folder with a finished program.
        """
        self._writer, self._watch, self._helpers, self._coder = writer, watch, helpers, coder
        self._contacts = {name.casefold(): address for name, address in contacts.items()}
        self._make_coder, self._show_folder = make_coder, show_folder
        self._read_document = read_document
        self._paused: _Progress | None = None
        self._run_macro: Callable[[str, str], Result] | None = None

    def update_contacts(self, contacts: Mapping[str, str]) -> None:
        """Update known email contacts live without restarting (CR19)."""
        self._contacts = {name.casefold(): address for name, address in contacts.items()}

    def run(
        self,
        goal: str,
        said: str,
        desk: Desk,
        agent: Callable[[str, str], Result],
        on_step: Callable[[Step], None],
        on_plan: Callable[[str], None],
        macros: Mapping[str, str] | None = None,
        run_macro: Callable[[str, str], Result] | None = None,
    ) -> Result | None:
        """Carry out ``goal`` if it has several parts or needs more than the screen.

        Args:
            goal: The request.
            said: Only the user's own words.
            desk: Opens pages and drafts.
            agent: Runs one request on the screen, given the request and the notes so far.
            on_step: Called after every step that is not the agent's.
            on_plan: Called with a short description before every step.
            macros: Description by name of the saved macros that the user mentions.
            run_macro: Runs one of them, given its name and what the user said about its inputs.

        Returns:
            How it ended, or ``None`` if this is an ordinary request for the agent.
        """
        paused, self._paused = self._paused, None
        try:
            if paused and goal.startswith(f"{paused.goal}. (You asked:"):
                # The user answered a question: go on there instead of doing the first steps twice.
                work = paused
                first = work.waiting[0]
                work.waiting[0] = Errand("computer", {"goal": f"{first.args['goal']}{goal[len(paused.goal) :]}"})
                work.said = said
            elif not may_have_parts(goal) and not macros:
                return None
            else:
                errands = self._writer.split(goal, macros)
                log.info("steps: %s", ", ".join(e.do for e in errands))
                if all(e.do == "computer" for e in errands):
                    # Nothing but work on the screen: the agent does better with the whole request in the user's words.
                    return None
                work = _Progress(goal, said, errands, len(errands))
                for helper in self._helpers.values():
                    helper.new_task()
        except ErrandError as exc:
            log.warning("not split: %s", exc)
            return None
        except Stopped:
            return Result("stopped", "Stopped.")
        except GuardDead as exc:
            return Result("fail", f"I had to stop: {exc}.")
        self._run_macro = run_macro
        return self._work(work, desk, agent, on_step, on_plan)

    def look_up(
        self,
        said: str,
        site: str,
        about: str,
        desk: Desk,
        on_step: Callable[[Step], None],
        on_plan: Callable[[str], None],
    ) -> Result:
        """Read what ``site`` has for ``about`` and answer ``said`` with it; nothing needs to be split or planned.

        Args:
            said: The owner's question.
            site: A key of :data:`openskydive.pages.SITES`.
            about: The words of the question that the site gets to see.
            desk: Opens and reads the page.
            on_step: Called after the page was read.
            on_plan: Called with a short description before that.
        """

        def no_agent(_request: str, _found: str) -> Result:
            raise AssertionError("looking something up never works on the screen")

        self._paused = None
        work = _Progress(said, said, [Errand("read", {"site": site, "about": about})], 1)
        return self._work(work, desk, no_agent, on_step, on_plan)

    def _work(
        self,
        work: _Progress,
        desk: Desk,
        agent: Callable[[str, str], Result],
        on_step: Callable[[Step], None],
        on_plan: Callable[[str], None],
    ) -> Result:
        steps: list[Step] = []

        def plan(text: str) -> None:
            number = work.total - len(work.waiting) + 1
            on_plan(f"{number} of {work.total}: {text}" if work.total > 1 else text)

        try:
            while work.waiting:
                self._watch.check_running()
                errand = work.waiting[0]
                if errand.do == "computer":
                    # Its own steps are reported by the agent.
                    result = agent(errand.args["goal"], "\n\n".join(note.prompt() for note in work.notes))
                    steps += result.steps
                    if result.requires_review or result.end != "done":
                        if result.end == "ask" and not result.requires_review:
                            self._paused = work
                        raise _Ended(result)
                    work.messages.append(result.message)
                elif errand.do == "macro":
                    # Like the agent, a macro reports its own steps.
                    assert self._run_macro is not None  # noqa: S101 - the kind is offered only together with it
                    result = self._run_macro(errand.args["name"], errand.args["inputs"])
                    steps += result.steps
                    if result.requires_review or result.end != "done":
                        raise _Ended(result)
                    work.messages.append(result.message)
                    title = errand.args["name"].replace("_", " ")
                    work.notes.append(Note(f"the macro {title}", f"{result.message}\n{result.detail}"))
                else:
                    started = time.perf_counter()
                    outcome = self._do(errand, work, desk, plan)
                    call = Call(errand.do, dict(errand.args))
                    step = Step(len(steps) + 1, call, outcome, 0.0, (time.perf_counter() - started) * 1000)
                    steps.append(step)
                    on_step(step)
                    if outcome.requires_review:
                        raise _Ended(review_result(steps))
                    if outcome.status == "declined":
                        raise _Ended(Result("fail", "Okay, I left it."))
                    if outcome.status == "failed":
                        raise _Ended(Result("fail", _sentence(outcome.text)))
                    if outcome.note:
                        work.messages.append(outcome.note)
                work.waiting.pop(0)
            return Result("done", self._closing(work), steps)
        except _Ended as ended:
            done = " ".join(work.messages)
            return replace(
                ended.result,
                message=f"{done} {ended.result.message}".strip(),
                steps=steps,
            )
        except Stopped:
            return Result("stopped", "Stopped.", steps)
        except Interrupted:
            return Result("fail", "You took over the mouse or keyboard, so I stopped there.", steps)
        except GuardDead as exc:
            return Result("fail", f"I had to stop: {exc}.", steps)
        except (ErrandError, HelperError, CoderError, SandboxError, NeedsFreshLookError) as exc:
            return Result("fail", f"{' '.join(work.messages)} {_sentence(str(exc))}".strip(), steps)

    def _do(self, errand: Errand, work: _Progress, desk: Desk, plan: Callable[[str], None]) -> Outcome:
        """Carry out one step that is not work on the screen. The note of the outcome is what the user hears."""
        args = errand.args
        if errand.do == "read":
            return self._read(args, work, desk, plan)
        if errand.do == "mail":
            return self._mail(args, work, desk, plan)
        if errand.do == "note":
            plan("Writing the text")
            text = self._writer.text(work.goal, args["about"], work.notes)
            outcome = desk.write_note(text)
            # Only a write that was really verified is claimed whole; the note of an unproven one stays as it is.
            if outcome.effect is EffectStatus.VERIFIED:
                return replace(outcome, note="The text is in Notepad, not saved yet.")
            return outcome
        if errand.do == "code":
            return self._code(args["task"], work, desk, plan)
        return self._ask(args, work, desk, plan)

    def _read(self, args: dict[str, str], work: _Progress, desk: Desk, plan: Callable[[str], None]) -> Outcome:
        site = SITES.get(args["site"])
        if site is None and self._read_document is not None:
            # An open PDF or Word file, or a page too long for one note, is read whole (CR8).
            try:
                notes = self._read_document(desk, work.goal, plan)
            except DocumentError as exc:
                return Outcome("failed", str(exc), effect=EffectStatus.NOT_DISPATCHED)
            if notes:
                work.notes.extend(notes)
                return verified("read the document")
        if site is None:
            plan("Reading the page")
            outcome, page = desk.read_front()
        else:
            about = in_user_words(args["about"], work.said)
            plan(f"Reading {site.name} about {clean(about, 40)}")
            outcome, page = desk.read_site(site, about)
        if page is None:
            return outcome
        found = headlines(page.pieces) if args["site"] == "google news" else ()
        if args["site"] == "google news" and not found:
            return no_effect("I found no news on that page")
        work.notes.append(Note(site.name if site else page.title, page.gist(f"{work.goal} {args['about']}"), found))
        return outcome

    def _mail(self, args: dict[str, str], work: _Progress, desk: Desk, plan: Callable[[str], None]) -> Outcome:
        to = args["to"].strip()
        if to and (excluded := Constraints().update(work.said).excluded_targets):
            from openskydive import language

            folded_to = language.fold(to).casefold()
            for blocked in excluded:
                folded_b = language.fold(blocked).casefold().strip()
                if folded_b and re.search(rf"(?<!\w){re.escape(folded_b)}(?!\w)", folded_to):
                    return Outcome(
                        "failed",
                        f'you said not to send or address anything to "{clean(blocked, 40)}"',
                        refused=True,
                        effect=EffectStatus.NOT_DISPATCHED,
                    )
        if not words(to) <= words(work.said):
            # A name that the user never said can only come from a page or from the model's imagination.
            log.warning("left out a recipient that the user did not name")
            to = ""
        plan(f"Writing the mail{f' to {clean(to, 30)}' if to else ''}")
        mail = self._writer.mail(work.goal, to, args["about"], work.notes)
        address = to if is_address(to) else self._contacts.get(to.casefold(), "")
        plan("Putting the draft into Gmail")
        return desk.draft_mail(mail, to, address)

    def _code(self, task: str, work: _Progress, desk: Desk, plan: Callable[[str], None]) -> Outcome:
        # The user's own words are better than the model's copy of them when nothing else was asked for.
        task = work.goal if work.total == 1 else task
        helper = self._named(work.said) or self._helpers[self._coder]
        if self._make_coder is None:
            return Outcome("failed", "writing programs is not set up", effect=EffectStatus.NOT_DISPATCHED)
        if problem := helper.problem():
            return Outcome("failed", problem, effect=EffectStatus.NOT_DISPATCHED)
        extra = "\n\n".join(note.prompt() for note in work.notes)
        if stop := desk.may_send(TITLES[helper.name], helper.place, task, extra):
            return stop
        plan(f"Writing the program with {TITLES[helper.name]}")
        program = self._make_coder(helper, plan).make(task, extra)
        if program.folder:
            self._show_folder(program.folder)
        where = f'The files are in the folder "{program.folder.name}".' if program.folder else ""
        if not program.works:
            # The sandbox ran the program and it did not work: that result is established (round 3, R09).
            return no_effect(f"{program.message} {where}")
        return verified("the program works in the sandbox", f"{_sentence(program.message)} {where}")

    def _ask(self, args: dict[str, str], work: _Progress, desk: Desk, plan: Callable[[str], None]) -> Outcome:
        helper = self._helpers[args["helper"]]
        if problem := helper.problem():
            return Outcome("failed", problem, effect=EffectStatus.NOT_DISPATCHED)
        extra = "\n\n".join(note.prompt() for note in work.notes)
        if stop := desk.may_send(TITLES[helper.name], helper.place, args["question"], extra):
            return stop
        plan(f"Asking {TITLES[helper.name]}")
        question = f"{args['question']}\n\nAnswer in plain text without formatting, as briefly as the question allows."
        reply = helper.ask(f"{question}\n\nMaterial:\n{extra}" if extra else question, self._watch.check_running)
        work.notes.append(Note(TITLES[helper.name], reply))
        return verified(f"{TITLES[helper.name]} answered")

    def _named(self, said: str) -> Helper | None:
        """Return the helper that the user asked for by name."""
        return next((h for name, h in self._helpers.items() if name != "local" and name in words(said)), None)

    def _closing(self, work: _Progress) -> str:
        """Say what was done. If the last thing was to find something out, the user wants to hear it."""
        if work.messages:
            return " ".join(work.messages)
        return self._writer.answer(work.goal, work.notes)


def _sentence(text: str) -> str:
    text = text.strip()
    # A name such as "clock.html" must stay as it is.
    first = text if re.match(r"\S*[._\\/]\w", text) else text[:1].upper() + text[1:]
    return first + ("" if text.endswith((".", "!", "?")) else ".")
