"""Job: "fill in this form with the details from my CV".

Only what the CV says word for word goes into the form. A field without a certain answer stays empty and is reported,
and the form is never submitted.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Sequence
from pathlib import Path

from openskydive import documents
from openskydive.agent import Result
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import candidates, choose_file, records, squeeze
from openskydive.jobs.world import BrowserError
from openskydive.state import clean, secret_name, words

log = logging.getLogger(__name__)

CV_NAMES = ("cv", "resume", "résumé", "curriculum", "lebenslauf")
MAX_FIELDS = 40
# A CV says nothing about these, or they are a decision of the person: consent, salary, a signature, a personal number.
_PERSONAL = re.compile(
    r"\b(?:salary|gehalt|salaire|signature|consent|agree|password|captcha|gender|ethnic\w*|race|religion|disabilit\w*|"
    r"veteran|social security|ssn|passport|bank|iban|card|criminal|why|motivation|how did you hear)\b",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<![\w/.-])\+?\d[\d ().-]{7,18}\d(?![\w/-])")


def run(job: Job) -> Result:
    """Fill in the certain fields of the form in front, read them back and stop."""
    try:
        listed = job.once("fields", job.world.browser.fields)
    except BrowserError as exc:
        raise JobError(f"I could not read the form: {exc}") from exc
    if not listed:
        raise JobError("I see no form with text fields in the window in front")
    if len(listed) > MAX_FIELDS:
        raise JobError(f"this form has more than {MAX_FIELDS} fields; let me do it page by page")
    path = choose_file(job, candidates(job, CV_NAMES, ("pdf", "docx", "txt", "md")), "Which file is your CV?")
    job.tell(f"Reading {path.name}")
    text = _read(path)
    names = [f.name for f in listed]
    # Two fields of one name, such as two "From" dates, cannot be told apart by it.
    twins = {n for n in names if names.count(n) > 1}
    open_fields = [
        f for f in listed if f.fillable and not f.value.strip() and f.name not in twins and _may_fill(f.name)
    ]
    facts = match(job, [f.name for f in open_fields], text)
    if not facts:
        raise JobError("I found nothing in the CV that certainly belongs into this form, so I left it empty")
    shown = "; ".join(f"{clean(name, 30)}: {clean(value, 50)}" for name, value in facts.items())
    job.changing()
    question = f"Type {len(facts)} details from {path.name} into this form? {shown}"
    if not job.approve(question, "these details are personal", strict=True):
        return job.done("I left the form empty.")
    failed: list[str] = []
    for name, value in facts.items():
        job.tell(f"Filling in {name}")
        try:
            job.world.browser.fill(name, value, approved=True)
        except BrowserError:
            log.warning("a field of the form did not take its text")
            failed.append(name)
    now = {f.name: f.value for f in job.world.browser.fields()}
    wrong = [n for n, value in facts.items() if squeeze(now.get(n, "")) != squeeze(value) and n not in failed]
    done = len(facts) - len(failed) - len(wrong)
    job.check(f"{done} of {len(facts)} fields read back as typed", not wrong and not failed)
    empty = [f for f in listed if not now.get(f.name, f.value).strip()]
    empty.sort(key=lambda f: not f.required)
    lines = [f"Still empty{' and required' if f.required else ''}: {clean(f.name, 60)}" for f in empty]
    lines += [f"Look at this one, it does not hold what I typed: {clean(n, 60)}" for n in [*wrong, *failed]]
    required = sum(1 for f in empty if f.required)
    more = f", {required} of them marked as required" if required else ""
    return job.done(f"I filled in {done} fields. {len(empty)} are still empty{more}. I did not submit the form.", lines)


def _read(path: Path) -> str:
    try:
        return "\n".join(part.text for part in documents.read_file(path).parts)
    except documents.DocumentError as exc:
        raise JobError(str(exc)) from exc


def _may_fill(name: str) -> bool:
    return bool(name.strip()) and not secret_name(name) and not _PERSONAL.search(name)


def match(job: Job, names: Sequence[str], text: str) -> dict[str, str]:
    """Return the text for each field that the CV answers; mail address and phone number are found by their form."""
    facts: dict[str, str] = {}
    left: list[str] = []
    for name in names:
        said = words(name)
        if said & {"email", "mail", "courriel"}:
            found = set(_EMAIL.findall(text))
        elif said & {"phone", "mobile", "telephone", "téléphone", "tel", "cell"}:
            found = {m[0].strip() for m in _PHONE.finditer(text) if 8 <= len(re.sub(r"\D", "", m[0])) <= 15}
        else:
            left.append(name)
            continue
        if len(found) == 1:
            facts[name] = found.pop()
        elif found:
            job.note(f"The CV has {len(found)} answers for {clean(name, 40)}, so I left it to you.")
    if left:
        facts |= _ask_fields(job, left, text)
    return {name: facts[name] for name in names if name in facts}


def _ask_fields(job: Job, names: Sequence[str], text: str) -> dict[str, str]:
    """Let the model copy the answer for every field from the CV, and keep what stands there word for word."""
    keys = {f"field{i}": name for i, name in enumerate(names, 1)}
    meanings = {
        key: f"the answer for a form field called '{clean(name, 60)}'; empty unless the text clearly says it"
        for key, name in keys.items()
    }
    facts: dict[str, str] = {}
    for entry in records(job, "person whose CV this is (there is only one)", meanings, text, need="any"):
        for key, value in entry.items():
            if value:
                facts.setdefault(keys[key], value)
    return facts
