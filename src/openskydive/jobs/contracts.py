"""Job: "compare these two contracts and list what changed".

No model takes part: which words changed is a matter of comparing, and a model would leave some out or soften them. Both
files are read whole, cut into clauses, matched, and every quote in the report is looked up in its file again.
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from openskydive import documents
from openskydive.agent import Result
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import candidates, selected, squeeze
from openskydive.state import words

KINDS = ("pdf", "docx", "txt", "md")
NAMES = ("contract", "agreement", "contrat", "accord", "lease", "nda", "terms", "bail")
# Below this likeness, two clauses are one removed and one added, not one reworded.
SAME_CLAUSE = 0.55
# With the same number or heading, less likeness is enough.
SAME_HEADING = 0.3
MAX_CLAUSES = 1500

_NUMBERED = re.compile(
    r"^\s*(?P<number>(?:(?:article|section|clause|annex|schedule|annexe|§)\s*)?(?:\d{1,3}(?:\.\d{1,3}){0,4}|[IVXLC]{1,6})"
    r"(?:\.|\)|:)?|\([a-z]{1,3}\)|[a-z]\))\s+(?=\S)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Clause:
    """One clause: its number as written, its text in one line, and the page or section where it begins."""

    number: str
    text: str
    place: str

    @property
    def body(self) -> str:
        """The text as it is compared, without the number."""
        return squeeze(self.text[len(self.number) :] if self.text.startswith(self.number) else self.text)


@dataclass(frozen=True)
class Change:
    """One difference between the two files; one side is ``None`` for a clause that was added or removed."""

    kind: str
    old: Clause | None
    new: Clause | None


def run(job: Job) -> Result:
    """Compare two contracts and write the differences into a new Word document."""
    old, new = _files(job)
    job.tell(f"Reading {old.name}")
    texts = [_read(old), _read(new)]
    before, after = clauses(texts[0]), clauses(texts[1])
    if max(len(before), len(after)) > MAX_CLAUSES:
        raise JobError(f"the contracts have more than {MAX_CLAUSES} clauses, which is too many to compare")
    job.tell("Comparing clause by clause")
    changes = compare(before, after, job.world.check)
    whole = [squeeze(" ".join(part.text for part in document.parts)) for document in texts]
    quoted = [(0, c.old) for c in changes if c.old] + [(1, c.new) for c in changes if c.new]
    missing = sum(1 for side, clause in quoted if squeeze(clause.text) not in whole[side])
    count = {kind: sum(1 for c in changes if c.kind == kind) for kind in ("reworded", "added", "removed", "renumbered")}
    summary = ", ".join(f"{n} {kind}" for kind, n in count.items() if n) or "no differences"
    for document, path in zip(texts, (old, new), strict=True):
        empty = [part.label for part in document.parts if not part.text.strip()]
        if empty:
            job.note(
                f"{path.name}: {', '.join(empty[:8])} has no readable text (a scan or a picture); check it yourself."
            )
    job.check(f"all {len(quoted)} quotes were found in their file", not missing)
    if missing:
        raise JobError(f"{missing} quotes could not be found in their file, so I wrote no list")
    target = job.output(f"Changes {old.stem} to {new.stem}", "docx")
    job.changing()
    write_report(target, old.name, new.name, changes, job.notes)
    saved = squeeze(" ".join(p.text for p in documents.read_file(target).parts))
    job.check("the list was saved with every change", all(squeeze(c.text) in saved for _, c in quoted))
    job.world.open_file(target)
    head = [f"{c.kind.capitalize()}: {_label(c)}" for c in changes[:12]]
    more = [f"... and {len(changes) - 12} more in the document"] if len(changes) > 12 else []
    return job.done(f"From {old.name} to {new.name}: {summary}. The list is in {target.name}.", [*head, *more])


def _files(job: Job) -> tuple[Path, Path]:
    """Return the older and the newer contract."""
    marked = selected(job, KINDS)
    if len(marked) == 2:
        pair = marked
    else:
        found = candidates(job, NAMES, KINDS)
        # Lists that this job wrote are not contracts.
        found = [f for f in found if not f.path.name.startswith("Changes ")]
        named = [f for f in found if words(f.path.stem) - words(" ".join(NAMES)) & words(job.goal)]
        found = named if len(named) == 2 else found
        if len(found) < 2:
            raise JobError("I found fewer than two contracts. Select both files in File Explorer and ask again")
        if len(found) == 2:
            pair = [f.path for f in found]
        else:
            options = [f"{f.path.name} ({f.path.parent.name})" for f in found]
            first = job.choose("Which is the first contract, the old version?", options)
            rest = [f for i, f in enumerate(found) if i != first]
            second = job.choose(
                "And which one is the new version?", [f"{f.path.name} ({f.path.parent.name})" for f in rest]
            )
            return found[first].path, rest[second].path
    older, newer = sorted(pair, key=lambda p: p.stat().st_mtime)
    job.note(f"I took {older.name} for the old version, because it was saved first.")
    return older, newer


def _read(path: Path) -> documents.Document:
    try:
        return documents.read_file(path)
    except documents.DocumentError as exc:
        raise JobError(str(exc)) from exc


def clauses(document: documents.Document) -> list[Clause]:
    """Cut a document into clauses, at numbers such as "4.2" or "Article 5" and at empty lines.

    A line that merely continues a paragraph stays with it, also across a page break; the place is where it begins.
    """
    found: list[Clause] = []
    number, lines, place, ended = "", list[str](), "", False

    def close() -> None:
        if text := " ".join(" ".join(lines).split()):
            found.append(Clause(number, text, place))

    by_line = any(p.label.startswith("section") or p.label == "the beginning" for p in document.parts)
    for part in document.parts:
        for line in part.text.splitlines():
            if not line.strip():
                ended = True
                continue
            if re.fullmatch(r"\s*(?:page\s*)?\d+(?:\s*(?:/|of|sur)\s*\d+)?\s*", line, re.IGNORECASE):
                continue  # a page number between two halves of a clause
            match = _NUMBERED.match(line)
            # In a Word file every line is a paragraph of its own; a PDF breaks lines anywhere.
            starts = match is not None or by_line or (ended and bool(lines) and lines[-1].rstrip()[-1:] in ".;:!?")
            if starts or not lines:
                close()
                number, lines, place = (match["number"].strip() if match else ""), [], part.label
            lines.append(line.strip())
            ended = False
    close()
    return found


def compare(old: Sequence[Clause], new: Sequence[Clause], check: object = None) -> list[Change]:
    """Return what was reworded, added, removed or only renumbered, in the order of the new contract."""
    free_old, free_new = dict(enumerate(old)), dict(enumerate(new))
    pairs: dict[int, int] = {}

    def take(i: int, j: int) -> None:
        pairs[j] = i
        del free_old[i], free_new[j]

    # 1. The same text, nearest place first; 2. the same number and similar text; 3. the most similar text.
    same = difflib.SequenceMatcher(None, [c.body for c in old], [c.body for c in new], autojunk=False)
    for block in same.get_matching_blocks():
        for k in range(block.size):
            take(block.a + k, block.b + k)
    where: dict[str, list[int]] = {}
    for i, clause in free_old.items():
        where.setdefault(clause.body, []).append(i)
    for j, clause in list(free_new.items()):
        if where.get(clause.body):
            take(where[clause.body].pop(0), j)
    for j, clause in list(free_new.items()):
        if callable(check):
            check()
        twins = [i for i, c in free_old.items() if clause.number and c.number == clause.number]
        best = max(((likeness(free_old[i].body, clause.body), i) for i in twins), default=(0.0, -1))
        if best[0] >= SAME_HEADING:
            take(best[1], j)
    scores = []
    for j, clause in free_new.items():
        if callable(check):
            check()
        for i, other in free_old.items():
            score = likeness(other.body, clause.body, SAME_CLAUSE)
            if score >= SAME_CLAUSE:
                scores.append((score, i, j))
    for _, i, j in sorted(scores, reverse=True):
        if i in free_old and j in free_new:
            take(i, j)

    changes: list[Change] = []
    gone = sorted(free_old)
    last = -1
    for j, clause in enumerate(new):
        if j not in pairs:
            changes.append(Change("added", None, clause))
            continue
        i = pairs[j]
        # A removed clause is listed where it used to stand.
        while gone and gone[0] < i and i > last:
            changes.append(Change("removed", old[gone.pop(0)], None))
        last = max(last, i)
        if old[i].body != clause.body:
            changes.append(Change("reworded", old[i], clause))
        elif old[i].number != clause.number:
            changes.append(Change("renumbered", old[i], clause))
    changes += [Change("removed", old[i], None) for i in gone]
    return changes


def likeness(a: str, b: str, least: float = 0.0) -> float:
    """Return how much of two texts is the same, word by word, from 0 to 1; 0 as soon as ``least`` is out of reach."""
    matcher = difflib.SequenceMatcher(None, a.split(), b.split(), autojunk=False)
    if least and (matcher.real_quick_ratio() < least or matcher.quick_ratio() < least):
        return 0.0
    return matcher.ratio()


def word_changes(old: str, new: str) -> list[tuple[str, str]]:
    """Return the words that were replaced, left out (new side empty) or put in (old side empty), in order."""
    a, b = old.split(), new.split()
    matcher = difflib.SequenceMatcher(None, [w.casefold() for w in a], [w.casefold() for w in b], autojunk=False)
    return [(" ".join(a[i1:i2]), " ".join(b[j1:j2])) for tag, i1, i2, j1, j2 in matcher.get_opcodes() if tag != "equal"]


def _label(change: Change) -> str:
    clause = change.new or change.old
    assert clause is not None  # noqa: S101 - a change has at least one side
    start = " ".join(clause.text.split()[:9])
    return f"{start}{'...' if len(clause.text.split()) > 9 else ''} ({clause.place})"


def write_report(path: Path, old: str, new: str, changes: Sequence[Change], notes: Sequence[str]) -> None:
    """Write the list of changes as a Word document, with the place of every quote."""
    from docx import Document  # noqa: PLC0415 - only this job needs it
    from docx.shared import RGBColor  # noqa: PLC0415

    report = Document()
    report.add_heading("What changed", level=1)
    report.add_paragraph(f"Old: {old}\nNew: {new}")
    for note in notes:
        report.add_paragraph(note)
    titles = {"reworded": "Reworded", "added": "Added", "removed": "Removed", "renumbered": "Only renumbered"}
    for kind, title in titles.items():
        listed = [c for c in changes if c.kind == kind]
        report.add_heading(f"{title} ({len(listed)})", level=2)
        if not listed:
            report.add_paragraph("None.")
        for change in listed:
            for side, clause, colour in (
                ("Old", change.old, (0x9C, 0x1C, 0x1C)),
                ("New", change.new, (0x1B, 0x5E, 0x20)),
            ):
                if clause is not None:
                    line = report.add_paragraph()
                    head = line.add_run(f"{side}, {clause.place}: ")
                    head.bold, head.font.color.rgb = True, RGBColor(*colour)
                    line.add_run(clause.text)
            if kind == "reworded" and change.old and change.new:
                parts = [
                    f"'{a}' became '{b}'" if a and b else f"'{a}' was taken out" if a else f"'{b}' was put in"
                    for a, b in word_changes(change.old.text, change.new.text)
                ]
                report.add_paragraph("; ".join(parts), style="List Bullet")
    report.save(str(path))
