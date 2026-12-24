"""Job: "when the build finishes, tell the team in chat and open the report".

A thread reads the window of the build without the mouse, so the user can go on working. When the build has ended, the
user is asked whether to go on; only then is the report opened, and the message is shown in full before it is posted.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from openskydive.agent import Result
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import candidates
from openskydive.jobs.world import BrowserError, World
from openskydive.state import clean, words

log = logging.getLogger(__name__)

EVERY_S = 3.0
LONGEST_S = 4 * 3600.0
# How long the question may wait until another task is over.
OFFER_S = 1800.0
FOLLOW_UP = "tell the team about the finished build"

_FAILED = re.compile(
    r"\bbuild (?:has )?(?:failed|was cancell?ed|aborted|stopped with errors?)|\bfailed to (?:build|compile)\b|"
    r"\b(?!0\b)\d+ (?:errors?|failed|failures?)\b|\bexit(?:ed with)? (?:code|status):? (?!0\b)-?\d+|\bBUILD FAILURE\b|"
    r"^\s*(?:error|failed|failure)[:!]|\bfatal error\b|\bcompilation (?:failed|terminated)",
    re.IGNORECASE | re.MULTILINE,
)
_WORKED = re.compile(
    r"\bbuild (?:has )?(?:succeeded|successful|completed|complete|finished|passed|done)|\bBUILD SUCCESS\b|"
    r"\b(?:compiled|built|finished) successfully\b|\bsuccessfully built\b|\bbuilt in \d|"
    r"\bexit(?:ed with)? (?:code|status):? 0\b",
    re.IGNORECASE,
)

Outcome = Literal["succeeded", "failed", "closed", "timeout"]


@dataclass
class Build:
    """One build that is being watched, and what to do with its result."""

    title: str
    hwnd: int
    channel: str
    before: str
    started: float
    outcome: Outcome | None = None
    line: str = ""
    over: threading.Event = field(default_factory=threading.Event)


def judge(before: str, now: str) -> tuple[Outcome, str] | None:
    """Return how the build ended and the line that says so, looking only at what is new since ``before``.

    A failure counts more than a success: "Build finished with 2 errors" is no good news.
    """
    old = [line.strip() for line in before.splitlines()]
    counts: dict[str, int] = {}
    for line in old:
        counts[line] = counts.get(line, 0) + 1
    fresh = []
    for line in (raw.strip() for raw in now.splitlines()):
        if counts.get(line, 0):
            counts[line] -= 1
        elif line:
            fresh.append(line)
    ends = [line for line in fresh if _WORKED.search(line)]
    bad = [line for line in fresh if _FAILED.search(line)]
    final = [line for line in bad if re.search(r"\bbuild\b|exit|failed to|compilation", line, re.IGNORECASE)]
    if ends:
        # Errors before "Build finished" mean that it failed, unless the program itself calls it a success.
        clear = re.search(r"succe(?:ss|eded)|passed", ends[-1], re.IGNORECASE) and not _FAILED.search(ends[-1])
        return ("succeeded", ends[-1]) if clear or not bad else ("failed", (final or bad)[-1])
    return ("failed", final[-1]) if final else None


def watch(job: Job) -> Result:
    """Begin to watch the build in the window in front."""
    front = job.once("front", job.world.front)
    if not front.hwnd:
        raise JobError("there is no window in front that I could watch. Bring the build to the front and ask again")
    running = job.world.shared.get("build")
    if isinstance(running, Build) and not running.over.is_set():
        raise JobError(f"I am watching {clean(running.title, 50)} already. Say stop watching first")
    before = job.world.window_text(front.hwnd)
    if before is None or not before.strip():
        raise JobError(f"I cannot read {clean(front.title, 50)}, so I cannot tell when the build ends")
    channel = job.ask("In which chat and channel should I tell the team? For example dev in Slack.")
    job.changing()
    build = Build(front.title, front.hwnd, channel, before, job.world.now().timestamp())
    job.world.shared["build"] = build
    threading.Thread(target=follow, args=(build, job.world), name="build-watch", daemon=True).start()
    return job.done(
        f"I am watching {clean(front.title, 50)}. When the build ends, I show you the message before I post it.",
        [f"For: {clean(channel, 60)}"],
    )


def stop(world: World) -> int:
    """End the watching; return how many builds were watched."""
    build = world.shared.get("build")
    if not isinstance(build, Build) or build.over.is_set():
        return 0
    build.over.set()
    return 1


def follow(build: Build, world: World, every: float = EVERY_S) -> None:
    """Look at the window until the build has ended, then ask the user whether to go on."""
    waited = 0.0
    while not build.over.wait(every):
        waited += every
        try:
            now = world.window_text(build.hwnd)
        except Exception:  # noqa: BLE001 - one bad look must not end the watch without a word to the user
            log.exception("the build window could not be read")
            continue
        found: tuple[Outcome, str] | None = ("closed", "") if now is None else judge(build.before, now)
        if found is None and waited >= LONGEST_S:
            found = ("timeout", "")
        if found is not None:
            build.outcome, build.line = found
            break
    if build.outcome is None:
        return  # the user ended the watch
    if build.outcome in {"closed", "timeout"}:
        build.over.set()
        why = "the window of the build was closed" if build.outcome == "closed" else "the build ran for over four hours"
        world.news(f"I do not know how the build ended, because {why}. I told nobody.")
        return
    question = f"The build {build.outcome}. Open the report and prepare the message to {clean(build.channel, 40)}?"
    waited = 0.0
    while not world.later(question, FOLLOW_UP):
        if waited >= OFFER_S or build.over.wait(every):
            world.news(f"The build {build.outcome}. I told nobody, because you were busy.")
            break
        waited += every
    build.over.set()


def tell(job: Job) -> Result:
    """Open the report of the finished build and post a message that says what really happened."""
    build = job.world.shared.get("build")
    if not isinstance(build, Build) or build.outcome not in {"succeeded", "failed"}:
        raise JobError("I know of no finished build")
    job.changing()
    report = _report(job, build)
    if report is not None:
        job.world.open_file(report)
        job.note(f"Opened {report.name}.")
    else:
        job.note("I found no report that is newer than the start of the build.")
    text = f"The build {build.outcome}."
    if build.outcome == "failed":
        text += f" It says: {clean(build.line, 160)}"
    if job.forbidden("send"):
        return job.done(f"The build {build.outcome}. You said not to post anything, so I told nobody.")
    where = clean(build.channel, 60)
    job.tell(f"Opening {where}")
    ended = job.world.agent(f"open the chat channel {where}, and do not write anything", "")
    if ended.end != "done":
        raise JobError(f"I could not open {where}, so I told nobody")
    try:
        boxes = [f.name for f in job.world.browser.fields() if re.search(r"message|reply|écri", f.name, re.IGNORECASE)]
        front = job.world.front()
        name = _channel_words(build.channel)
        if len(boxes) != 1 or not name <= words(f"{front.title} {boxes[0]}"):
            raise JobError(f"I am not sure that {where} is open, so I posted nothing")
        job.world.browser.fill(boxes[0], text, approved=True)
        posted = job.world.browser.send("enter", f"Post this in {where} ({clean(front.title, 60)})? {text}")
    except BrowserError as exc:
        raise JobError(f"I do not know whether the message was posted: {exc}. Look before you ask again") from exc
    build.outcome = None
    if not posted:
        return job.done(f"The build {text.split('.')[0].split()[-1]}. The message is written but not posted.")
    left = next((f.value for f in job.world.browser.fields() if f.name == boxes[0]), "")
    shown = job.world.window_text(front.hwnd) or ""
    job.check("the message is in the channel", text[:60] in " ".join(shown.split()) and text[:60] not in left)
    return job.done(f"I told {where}: {text}")


def _channel_words(channel: str) -> set[str]:
    """Return the words that name the channel, without the program: "dev in Slack" gives dev."""
    name = re.split(r"\b(?:in|on|dans|sur)\b", channel, maxsplit=1, flags=re.IGNORECASE)[0]
    return words(name) - words("the channel chat team group le la canal") or words(channel)


def _report(job: Job, build: Build) -> Path | None:
    """Return the newest report that was written after the watch began."""
    kinds = ("html", "htm", "pdf", "txt", "md", "xml", "log", "docx", "xlsx")
    found = [
        f for f in candidates(job, ("report", "results", "coverage", "rapport"), kinds) if f.changed >= build.started
    ]
    return found[0].path if found else None
