"""Jobs with the laptop itself: set it up for a presentation and put it back, and get a printer going again."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path

from openskydive.agent import Result
from openskydive.jobs.base import Job, JobError, NeedAnswer, write_whole, yes_or_no
from openskydive.jobs.reading import candidates, choose_file, front_file
from openskydive.jobs.world import Printer
from openskydive.state import clean, words

log = logging.getLogger(__name__)

SLIDES = ("pptx", "ppt", "ppsx", "odp")
# How long a screen or a slide show may take to appear.
APPEAR_S = 12
PAPER = "Did the test page come out of the printer?"
_NO_PRINTER = re.compile(r"\b(?:pdf|xps|onenote|fax)\b", re.IGNORECASE)


# --- a presentation ---------------------------------------------------------------------------------------------------


def _kept(job: Job) -> Path:
    return job.world.data / "presentation.json"


def present(job: Job) -> Result:
    """Quiet the laptop, extend the screen, keep it awake and start the slides on the other screen."""
    path = front_file(job, SLIDES)
    if path is None:
        found = candidates(job, (), SLIDES)
        path = choose_file(job, found, "Which presentation?") if found else None
    windows = job.world.windows
    job.changing()
    quiet, mode = windows.do_not_disturb(), windows.screen_mode()
    if _kept(job).exists():
        # A second "set up" must not take the presentation settings for the usual ones.
        job.note("The laptop was set up already; I kept the settings from before that.")
    else:
        write_whole(_kept(job), json.dumps({"quiet": quiet, "screens": mode}))
    steps: list[str] = []

    job.tell("Turning on Do Not Disturb")
    if quiet is None:
        job.note("Windows did not tell me about Do Not Disturb, so please turn it on yourself.")
    elif quiet or windows.set_do_not_disturb(True):
        steps.append("Do Not Disturb is on")
    else:
        job.check("Do Not Disturb is on", ok=False)

    job.tell("Extending the screen")
    try:
        if mode != "extend":
            windows.set_screen_mode("extend")
        second = _wait(job, lambda: windows.screens() > 1)
    except OSError:
        second = False
    if job.check("a second screen is connected and extends this one", second):
        steps.append("the screen is extended")
    try:
        windows.keep_awake(True)
        steps.append("the screen stays on")
    except OSError:
        job.check("the screen stays on", ok=False)

    if path is None:
        job.note("I found no presentation to open.")
    elif not second:
        # Slides on the only screen would cover this message, and there is nobody to show them to.
        job.note(f"I did not start {path.name}, because there is no second screen.")
    else:
        job.tell(f"Opening {path.name}")
        windows.start_show(path)
        _wait(job, lambda: "slides" in windows.slide_windows())
        where = windows.slide_windows()
        job.check(f"the slides are on the external screen (now: {where.get('slides', 'nowhere')})",
                  where.get("slides") == "external")  # fmt: skip
        if "notes" in where:
            job.check(f"your notes are on the laptop (now: {where['notes']})", where["notes"] == "internal")
        else:
            job.note("There is no window with notes; turn on Presenter View in PowerPoint if you want one.")
        steps.append(f"{path.name} is open")
    job.note('Say "the presentation is over" and I put everything back.')
    return job.done(f"Ready: {', '.join(steps) or 'nothing changed'}.")


def restore(job: Job) -> Result:
    """Put back the settings from before the presentation."""
    try:
        before = json.loads(_kept(job).read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise JobError("the laptop is not set up for a presentation, so there is nothing to put back") from None
    except (OSError, ValueError) as exc:
        raise JobError("I could not read the settings from before the presentation") from exc
    windows = job.world.windows
    job.changing()
    windows.keep_awake(False)
    if before.get("screens") in {"clone", "internal", "external"} and windows.screen_mode() != before["screens"]:
        try:
            windows.set_screen_mode(before["screens"])
            job.check("the screens are as before", _wait(job, lambda: windows.screen_mode() == before["screens"]))
        except OSError:
            job.check("the screens are as before", ok=False)
    if before.get("quiet") is False:
        job.check("Do Not Disturb is off again", windows.set_do_not_disturb(False))
    if all(ok for _, ok in job.checks):
        _kept(job).unlink(missing_ok=True)
    return job.done("Everything is as it was before the presentation.")


def _wait(job: Job, there: object) -> bool:
    for _ in range(APPEAR_S * 2):
        job.world.check()
        if callable(there) and there():
            return True
        job.world.sleep(0.5)
    return bool(callable(there) and there())


# --- a printer --------------------------------------------------------------------------------------------------------


def printer(job: Job) -> Result:
    """Find out what stops a printer, clear its queue, restart the print service and print a test page."""
    if (answer := job.answers.get(PAPER)) is not None:
        return _after_paper(job, answer)
    windows = job.world.windows
    try:
        listed = windows.printers()
        waiting = windows.print_jobs()
    except OSError as exc:
        raise JobError("Windows did not tell me about the printers. The print service may be off") from exc
    real = [p for p in listed if not _NO_PRINTER.search(p.name)]
    if not real:
        raise JobError("no printer is installed on this laptop. Add it in Settings, Bluetooth and devices, Printers")
    chosen = _which_printer(job, real)
    stuck = [w for w in waiting if w.printer == chosen.name and (w.stuck or chosen.problem or chosen.offline)]
    job.changing()
    found: list[str] = []
    if chosen.offline:
        found.append(f"{chosen.name} is offline: check that it is switched on and connected")
    if chosen.problem:
        found.append(f"it reports: {chosen.problem}")
    if not chosen.default:
        now = next((p.name for p in listed if p.default), "none")
        if job.approve(f"Make {chosen.name} the default printer? It is {now} now", "this changes a setting"):
            windows.set_default_printer(chosen.name)
            job.check(
                f"{chosen.name} is the default", any(p.default and p.name == chosen.name for p in windows.printers())
            )
        else:
            found.append(f"your documents go to {now} unless you choose {chosen.name}")
    if stuck:
        shown = ", ".join(clean(w.document, 40) for w in stuck[:5])
        more = f" and {len(stuck) - 5} more" if len(stuck) > 5 else ""
        question = f"Cancel {len(stuck)} documents that are stuck in the queue? {shown}{more}. You can print them again"
        if not job.forbidden("delete") and job.approve(question, "this deletes print jobs"):
            for entry in stuck:
                try:
                    windows.cancel_print(entry)
                except OSError:
                    log.warning("a print job could not be cancelled")
            numbers = {(w.printer, w.number) for w in stuck}
            job.world.sleep(1.0)
            left = [w for w in windows.print_jobs() if (w.printer, w.number) in numbers]
            job.check("the stuck documents are gone", not left)
        else:
            found.append(f"{len(stuck)} documents are still stuck in the queue")
    job.tell("Restarting the print service. Windows asks you for permission")
    if windows.restart_spooler():
        found.append("the print service was restarted")
    else:
        found.append("the print service was not restarted, because the permission was not given")
    after = next((p for p in windows.printers() if p.name == chosen.name), None)
    if after is None or after.offline or after.problem:
        why = (after.problem if after else "") or "it is still offline"
        job.check(f"{chosen.name} is ready", ok=False)
        return job.done(f"{chosen.name} does not print yet: {why}.", found)
    try:
        windows.test_page(chosen.name)
    except OSError:
        job.check("the test page was sent", ok=False)
        return job.done(f"{chosen.name} took no test page.", found)
    # The paper is out of reach for software, so the job ends with the question; the answer starts it once more.
    raise NeedAnswer(PAPER, "\n".join(found))


def _which_printer(job: Job, real: list[Printer]) -> Printer:
    named = [p for p in real if (words(p.name) & words(job.goal)) - words("my the printer fix it")]
    if len(named) == 1:
        return named[0]
    default = [p for p in real if p.default]
    if default and len(real) > 1 and (default[0].offline or default[0].problem):
        return default[0]
    options = [f"{p.name}{' (default)' if p.default else ''}{', offline' if p.offline else ''}" for p in real]
    return real[job.choose("Which printer?", options)]


def _after_paper(job: Job, answer: str) -> Result:
    came = yes_or_no(answer)
    if came:
        return job.done("Good, the printer works again.")
    if came is None:
        return job.done("Look at the printer: if the test page is there, it works again.")
    job.check("the test page came out", ok=False)
    return job.done(
        "Windows sent the test page, so the fault is most likely at the printer itself.",
        [
            "Look at its display for paper, ink or a jam.",
            "Switch it off for a minute and on again.",
            "Check its cable, or that it is in the same Wi-Fi as the laptop.",
            "If that does not help, remove it in Settings and add it again.",
        ],
    )
