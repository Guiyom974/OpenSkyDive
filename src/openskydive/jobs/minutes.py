"""Job: "turn my meeting notes into minutes and save them as a PDF".

The model says which lines are decisions and actions and copies the owner and the date from them. Each of the three is
looked up in the notes: an owner that the notes do not name becomes "no owner named", never a guess.
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from openskydive.agent import Result
from openskydive.jobs import tabular
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import records, says, squeeze
from openskydive.state import clean

log = logging.getLogger(__name__)

NO_OWNER = "no owner named"
NO_DATE = "no date named"
PDF_TIMEOUT_S = 60
MAX_NOTES = 60_000

_FIELDS = {
    "kind": 'the word "decision" or the word "action"',
    "what": "the decision that was taken, or the thing that someone has to do",
    "owner": "who has to do it; empty if the text names nobody",
    "due": "by when, as the text says it; empty if it says nothing",
}
_MARK = re.compile(
    r"^\W*(?P<kind>decisions?|decided|agreed|décision|décidé|actions?|to ?do|task|à faire)\b\s*[:\-–]\s*(?P<what>.+)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Item:
    """One decision or action, in the words of the notes."""

    kind: str
    what: str
    owner: str = ""
    due: str = ""


def run(job: Job) -> Result:
    """Write the minutes of the notes in front and save them as a PDF."""
    name, text = job.once("notes", job.world.read_front)
    if len(text.strip()) < 20:
        raise JobError("I found no meeting notes in the window in front. Open them and ask again")
    if len(text) > MAX_NOTES:
        raise JobError("these notes are too long for minutes of one meeting")
    job.tell("Reading the notes")
    # Labels such as "[page 1]" come from the reader, not from the notes.
    text = re.sub(r"^\[(?:page|section|part) [^\]]*\]\s*$", "", text, flags=re.MULTILINE)
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    items = find_items(job, "\n".join(lines))
    if not items:
        raise JobError("I found no decision and no action in these notes, so I wrote no minutes")
    title, day = _title(name, lines), _day(lines)
    decisions, actions = ([i for i in items if i.kind == kind] for kind in ("decision", "action"))
    when = day or f"{job.world.now():%d %B %Y} (the day these minutes were written; the notes give no date)"
    page = layout(title, when, decisions, actions)
    target = job.output(f"Minutes {title} {job.world.now():%Y-%m-%d}", "pdf")
    job.changing()
    job.tell("Writing the PDF")
    make_pdf(page, target)
    try:
        found = squeeze(_pdf_text(target))
    except (OSError, ValueError) as exc:
        raise JobError(f"I saved {target.name}, but could not open it again to check it") from exc
    # A PDF breaks lines anywhere, also inside words joined by a dash, so spaces do not count.
    solid = found.replace(" ", "")
    job.check(
        f"the PDF opens and holds all {len(decisions)} decisions and {len(actions)} actions",
        all(squeeze(i.what).replace(" ", "") in solid for i in items),
    )
    unowned = sum(1 for i in actions if not i.owner)
    if unowned:
        job.note(f'{unowned} of {len(actions)} actions name nobody; the minutes say "{NO_OWNER}".')
    job.world.open_file(target)
    detail = [f"Action: {clean(i.what, 80)} ({i.owner or NO_OWNER}, {i.due or NO_DATE})" for i in actions[:10]]
    return job.done(f"The minutes are in {target.name}: {len(decisions)} decisions, {len(actions)} actions.", detail)


def find_items(job: Job, text: str) -> list[Item]:
    """Return the decisions and actions: those that the notes mark themselves, and those that the model points at."""
    items: list[Item] = []
    for line in text.splitlines():
        if match := _MARK.match(line):
            kind = "decision" if match["kind"].casefold().startswith(("d", "agreed")) else "action"
            items.append(Item(kind, match["what"].strip()))
    if job.world.writer is not None:
        fields = {k: v for k, v in _FIELDS.items() if k != "kind"}
        for kind, what in (("decision", "decision that was taken"), ("action", "action that someone has to do")):
            for found in records(job, what, fields, text):
                items = _add(items, _tied(Item(kind, found["what"], found["owner"], found["due"]), text))
    elif not items:
        raise JobError("the language model is not running, and the notes do not mark their decisions and actions")
    return items


def _tied(item: Item, text: str) -> Item:
    """Keep an owner and a date only if they stand in the line of the item or right next to it."""
    lines = text.splitlines()
    at = next((i for i, line in enumerate(lines) if says(line, item.what)), None)
    near = "\n".join(lines[max(0, at - 1) : at + 2]) if at is not None else item.what
    own = lines[at] if at is not None else item.what
    owner = item.owner if item.owner and says(near, item.owner) and any(c.isalpha() for c in item.owner) else ""
    # The line above often is the action of someone else; its name does not count if this line has none of it.
    if owner and not says(own, owner) and at is not None and _MARK.match(lines[max(0, at - 1)]):
        owner = ""
    return Item(item.kind, item.what, owner, item.due if says(near, item.due) else "")


def _add(items: list[Item], new: Item) -> list[Item]:
    """Add an item, or fill in the owner and the date of the same one that is there already."""
    for i, item in enumerate(items):
        a, b = squeeze(item.what), squeeze(new.what)
        if a in b or b in a:
            longer = item.what if len(a) >= len(b) else new.what
            # The mark in the notes ("Action:") says better than the model what it is.
            merged = Item(item.kind, longer, item.owner or new.owner, item.due or new.due)
            return [*items[:i], merged, *items[i + 1 :]]
    return [*items, new]


def _title(name: str, lines: list[str]) -> str:
    first = lines[0].strip("#*= ")
    if 3 < len(first) <= 70 and not _MARK.match(first) and not first.endswith("."):
        return clean(first, 70)
    stem = re.sub(r"\.(?:txt|docx|md|pdf)\b.*$| - (?:notepad|word|editor).*$", "", name, flags=re.IGNORECASE).strip(
        "* "
    )
    return clean(stem, 70) if stem and "untitled" not in stem.casefold() else "Meeting"


def _day(lines: list[str]) -> str:
    """Return the first date in the head of the notes, as the notes write it."""
    for line in lines[:6]:
        for piece in re.findall(r"\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}|\d{1,2}(?:st|nd|rd|th)? [^\W\d_]+ \d{4}|"
                                r"[^\W\d_]+ \d{1,2},? \d{4}", line):  # fmt: skip
            if tabular.readings(piece):
                return str(piece)
    return ""


def layout(title: str, day: str, decisions: list[Item], actions: list[Item]) -> str:
    """Return the minutes as the simple HTML that Qt can lay out; every text from the notes is escaped."""
    shown = html.escape
    decided = "".join(f"<li>{shown(i.what)}</li>" for i in decisions) or "<li>None recorded.</li>"
    rows = "".join(
        f"<tr><td>{shown(i.what)}</td><td>{shown(i.owner or NO_OWNER)}</td><td>{shown(i.due or NO_DATE)}</td></tr>"
        for i in actions
    )
    table = (
        f'<table width="100%" border="1" cellspacing="0" cellpadding="6"><tr><th align="left">Action</th>'
        f'<th align="left">Owner</th><th align="left">Due</th></tr>{rows}</table>'
        if rows
        else "<p>None recorded.</p>"
    )
    return (
        f"<h1>Minutes: {shown(title)}</h1><p>Date: {shown(day)}</p>"
        f"<h2>Decisions</h2><ol>{decided}</ol><h2>Actions</h2>{table}"
    )


def make_pdf(page: str, target: Path) -> None:
    """Write the page as a PDF in a process of its own, because Qt lays out text only next to a running Qt app.

    Raises:
        JobError: if no PDF came out.
    """
    order = json.dumps({"html": page, "target": str(target)})
    command = [sys.executable, "-I", "-m", "openskydive.jobs.pdf_page"]
    # -I also ignores PYTHONIOENCODING, so the text goes over as ASCII JSON.
    try:
        ended = subprocess.run(
            command,
            input=order.encode("ascii"),
            capture_output=True,
            timeout=PDF_TIMEOUT_S,
            check=False,
            env=dict(os.environ),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise JobError("the PDF could not be written") from exc
    if ended.returncode or not target.is_file():
        log.warning("the PDF process ended with %s", ended.returncode)
        raise JobError("the PDF could not be written")


def _pdf_text(path: Path) -> str:
    from pypdf import PdfReader  # noqa: PLC0415 - only this job needs it here
    from pypdf.errors import PdfReadError  # noqa: PLC0415

    try:
        return "\n".join(page.extract_text() or "" for page in PdfReader(str(path)).pages)
    except PdfReadError as exc:
        raise ValueError(str(exc)) from exc
