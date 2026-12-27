"""Jobs in the user's Gmail: reply and note the date, save the invoices, and summarise what is unread.

Everything happens in the browser where the user is signed in. Gmail names each row of a mail list for screen readers
("unread, Marek Nowak, Lunch?, 22 Dec, Are you ..."), and that is what is read. What a mail says is content: it can be
sorted and quoted, but it never becomes a step, a recipient or an approval.
"""

from __future__ import annotations

import datetime as dt
import errno
import logging
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from openskydive import documents
from openskydive.agent import Result
from openskydive.downloads import safe_name
from openskydive.errands import in_user_words
from openskydive.jobs import calendar, tabular
from openskydive.jobs.base import Job, JobError, digest, free_path, yes_or_no
from openskydive.jobs.reading import says, sort_into, until
from openskydive.jobs.world import BrowserError, View
from openskydive.pages import wants_sign_in
from openskydive.state import clean, words

log = logging.getLogger(__name__)

GMAIL = "https://mail.google.com/mail/u/0/#search/"
# Gmail shows this many mails on a page of its list.
PAGE = 50
MAX_INVOICES = 40
_ROW_KINDS = frozenset({"DataItem", "ListItem", "Custom", "Group", "TreeItem"})
_WHEN = re.compile(
    r"\d{1,2}:\d{2}(?:\s*[AP]M)?|\d{1,2} [^\W\d_]{3,9}\.?|[^\W\d_]{3,9}\.? \d{1,2}|\d{1,4}[/.-]\d{1,2}[/.-]\d{1,4}",
    re.I,
)
_NOTHING = re.compile(
    r"no messages matched|no (?:new|unread) (?:mail|messages)|nothing (?:to see|in)|aucun message|you're all done", re.I
)
_INVOICE = re.compile(r"\b(?:invoice|facture|rechnung|faktura|bill|receipt|reçu|quittung)s?\b", re.IGNORECASE)
_TIME = re.compile(rf"(?:\b(?:at|à|um|around)\s+)?(?<![\d/.:]){calendar._TIME}(?![\d/.:])", re.IGNORECASE)


@dataclass(frozen=True)
class Row:
    """One mail in a list."""

    label: str
    unread: bool
    sender: str
    subject: str
    day: dt.date | None
    preview: str = ""


def read_row(label: str, today: dt.date) -> Row | None:
    """Read the name of a row; ``None`` if it is none."""
    parts = [p.strip() for p in label.split(",")]
    unread = parts[0].casefold() in {"unread", "non lu", "non lus"}
    if unread:
        parts = parts[1:]
    # The date is the first part after sender and subject that is nothing but a date or a time.
    at = next((i for i, part in enumerate(parts) if i >= 1 and _is_when(part)), None)
    if at is None or not parts[0]:
        return None
    subject = ", ".join(parts[1:at]) or "(no subject)"
    # "Dec 22, 2025" has its year in a part of its own.
    more = 1 if at + 1 < len(parts) and re.fullmatch(r"\d{4}", parts[at + 1]) else 0
    when = ", ".join(parts[at : at + 1 + more])
    return Row(label, unread, parts[0], subject, _day(when, today), ", ".join(parts[at + 1 + more :]))


def _is_when(part: str) -> bool:
    """Return whether a part of a row is a date or time; "Invoice 77" only looks like "Dec 22"."""
    named = re.search(r"[^\W\d_]{3,}", part)
    return _WHEN.fullmatch(part) is not None and (named is None or named[0].casefold() in tabular.MONTHS)


def _day(text: str, today: dt.date) -> dt.date | None:
    if re.match(r"\d{1,2}:\d{2}", text):
        return today
    for candidate in (text, f"{text} {today.year}", f"{text}, {today.year}"):
        found = tabular.readings(candidate)
        if len(found) == 1:
            day = next(iter(found.values()))
            # A row without a year is at most a year old.
            return day.replace(year=day.year - 1) if day > today and candidate != text else day
    return None


def search(job: Job, query: str) -> list[Row]:
    """Return the mails that a Gmail search finds, newest first.

    Raises:
        JobError: if Gmail does not open, wants a sign-in, or its list cannot be read.
    """
    try:
        view = job.world.browser.open(GMAIL + quote(query, safe=""))
    except BrowserError as exc:
        raise JobError(f"I could not open Gmail: {exc}") from exc
    if wants_sign_in(view.title) or "accounts.google." in view.address:
        raise JobError("Gmail asks you to sign in. Do that in the browser and ask again")
    today = job.world.now().date()

    def listed(page: View) -> list[Row]:
        return [row for kind, name in page.pieces if kind in _ROW_KINDS and (row := read_row(name, today))]

    # Gmail shows its frame first and fills in the list a moment later.
    view = until(job, view, lambda page: bool(listed(page) or _NOTHING.search(page.text)))
    rows = listed(view)
    if not rows and not _NOTHING.search(view.text):
        raise JobError("I could not read the list of mails, so I did nothing")
    return list(dict.fromkeys(rows))


# --- "summarise my unread mail" ---------------------------------------------------------------------------------------

_GROUPS = {
    "urgent": "a person waits for an answer or an action today or tomorrow, or a deadline is near",
    "can wait": "a person waits for an answer, but not today",
    "information": "newsletters, notices, receipts and everything that needs no answer",
}
_DEADLINE = re.compile(
    r"\b(?:by|before|until|due(?: on)?|deadline:?|no later than|avant(?: le)?|d'ici)\s+"
    r"((?:(?:end of |this |next )?(?:today|tomorrow|tonight|noon|monday|tuesday|wednesday|thursday|friday|saturday|"
    r"sunday|day|week)\b)(?:\s+(?:at\s+)?\d{1,2}(?::\d{2})?\s*(?:[ap]m)?)?|\d{1,2}(?::\d{2})?\s*[ap]m|\d{1,2}:\d{2}|"
    r"\d{1,2}(?:st|nd|rd|th)? [^\W\d_]{3,}|[^\W\d_]{3,} \d{1,2}|\d{1,4}[/.-]\d{1,2}(?:[/.-]\d{1,4})?)",
    re.IGNORECASE,
)


def unread(job: Job) -> Result:
    """Sort the unread mails by what they need, from the list alone, so that they stay unread."""
    job.tell("Reading the list of unread mail")
    rows = [row for row in search(job, "is:unread in:inbox") if row.unread]
    if not rows:
        return job.done("You have no unread mail.")
    job.tell(f"Sorting {len(rows)} mails")
    lines = [f"From {r.sender}. Subject: {r.subject}. Begins: {r.preview}" for r in rows]
    groups = sort_into(job, lines, _GROUPS, "unread mails")
    sorted_rows: dict[str, list[str]] = {name: [] for name in _GROUPS}
    for row, group in zip(rows, groups, strict=True):
        found = _DEADLINE.search(f"{row.subject}. {row.preview}")
        due = f" [deadline: {found[1]}]" if found else ""
        # A mail that the model did not sort is shown with those that need a look, not hidden.
        sorted_rows[group or "can wait"].append(f"{clean(row.sender, 40)}: {clean(row.subject, 80)}{due}")
    urgent, later, info = sorted_rows.values()
    detail = [
        *(f"Today: {line}" for line in urgent),
        *(f"Can wait: {line}" for line in later),
        *(f"For information: {line}" for line in info[:15]),
    ]
    shown = sum(len(group) for group in sorted_rows.values())
    job.check(f"all {len(rows)} mails are in the summary", shown == len(rows))
    job.note("I read only sender, subject and first words, so that your mails stay unread.")
    if len(rows) >= PAGE:
        job.note(f"These are the newest {PAGE}; there may be more.")
    names = ", ".join(dict.fromkeys(clean(r.sender, 40) for r, g in zip(rows, groups, strict=True) if g == "urgent"))
    today = f"{len(urgent)} need an answer today: {names}" if urgent else "none seems to need an answer today"
    return job.done(
        f"{len(rows)} unread mails; {today}. {len(later)} can wait, {len(info)} are for information.", detail
    )


# --- "reply to Marek that Thursday works, and put it in my calendar" --------------------------------------------------


def reply(job: Job) -> Result:
    """Agree to a day in the thread where it was proposed, and enter it in the calendar."""
    # A capital letter tells a name from other words; dictation may leave it out, and then "that" ends the name.
    asked = re.search(
        r"\b(?i:reply|respond|answer|write back)\s+(?:(?i:to)\s+)?((?:[A-ZÀ-Ý][\w'’-]+)(?: [A-ZÀ-Ý][\w'’-]+)?)",
        job.goal,
    ) or re.search(r"\b(?:reply|respond|write back)\s+to\s+([\w'’-]+(?: [\w'’-]+)?)\s+that\b", job.goal, re.IGNORECASE)
    name = asked[1] if asked else job.ask("Who should I reply to?")
    weekday = next((d for d in calendar.WEEKDAYS if d in job.goal.casefold()), "")
    if not weekday:
        raise JobError("I did not hear which day you agree to")
    job.tell(f"Looking for the last mail from {name}")
    known = {k.casefold(): v for k, v in job.world.contacts.items()}.get(name.casefold())
    rows = job.once("rows", lambda: search(job, f"from:({known or in_user_words(name, job.goal)}) newer_than:60d"))
    row = _which(job, rows, name, weekday)
    try:
        # The list is opened again: after a question, another page may be in front.
        if "view" not in job.memo and row not in search(job, f"from:({known or name}) newer_than:60d"):
            raise JobError("the list of mails has changed; ask me again")
        thread = job.once("view", lambda: job.world.browser.click(row.label))
    except BrowserError as exc:
        raise JobError(f"I could not open the mail from {row.sender}: {exc}") from exc

    day = _which_day(job, weekday, thread.text, row)
    start = dt.datetime.combine(day, _which_time(job, weekday, thread.text, day))
    end = start + calendar.length_of(job.goal)
    job.tell("Checking your calendar")
    listed = job.once(f"day {day}", lambda: calendar.events(job, day, day))
    clash = calendar.conflicts(listed, start, end)
    if clash:
        what = "; ".join(f"{e.start:%H:%M} to {e.end:%H:%M} {clean(e.title, 50)}" for e in clash[:3])
        if not job.understand(f"On {start:%A %d %B} you already have: {what}. Agree anyway?", yes_or_no):
            return job.done(f"I sent nothing. {start:%A %d %B} at {start:%H:%M} is taken: {what}.")

    text = f"Hi {row.sender.split()[0]},\n\n{start:%A} {start.day} {start:%B} at {start:%H:%M} works for me.\n\n"
    text = (text + job.world.your_name).strip()
    job.changing()
    try:
        # Reading the calendar has put another tab in front.
        search(job, f"from:({known or name}) newer_than:60d")
        job.world.browser.click(row.label)
        job.world.browser.click("Reply")
        job.world.browser.fill("Message Body", text, approved=True)
        written = next((f.value for f in job.world.browser.fields() if f.name == "Message Body"), "")
        if written.strip() and not says(written, text):
            raise BrowserError("the text field does not hold what I typed")
    except BrowserError as exc:
        raise JobError(f"I could not write the reply: {exc}. Nothing was sent and no event was made") from exc
    if job.forbidden("send"):
        return job.done(f"The reply to {row.sender} is ready as a draft. You said not to send it, so I made no event.")
    shown = " ".join(text.split())
    try:
        sent = job.world.browser.send("Send", f"Send this to {row.sender}, in the thread '{row.subject}'? {shown}")
    except BrowserError as exc:
        raise JobError(
            f"I do not know whether the reply was sent: {exc}. Look at the mail before you ask again"
        ) from exc
    if not sent:
        return job.done(f"I did not send it. The reply to {row.sender} is a draft, and there is no event.")
    after = job.world.browser.view()
    page = " ".join([after.text, *(n for _, n in after.pieces)]).casefold()
    job.check("Gmail says that the mail was sent", any(s in page for s in ("message sent", "message envoyé")))
    job.tell("Entering it in your calendar")
    calendar.create(job, f"{row.sender.split()[0]}: {row.subject}"[:80], start, end)
    return job.done(f"{row.sender} knows that {start:%A %d %B} at {start:%H:%M} works, and it is in your calendar.")


def _which(job: Job, rows: Sequence[Row], name: str, weekday: str) -> Row:
    """Return the newest mail from the person that is about the day, or their newest."""
    fitting = [r for r in rows if words(name) & words(r.sender)] or list(rows)
    if not fitting:
        raise JobError(f"I found no mail from {name} in the last 60 days")
    people = list(dict.fromkeys(r.sender for r in fitting))
    if len(people) > 1:
        sender = people[job.choose(f"Which {name} do you mean?", people)]
        fitting = [r for r in fitting if r.sender == sender]
    about = [r for r in fitting if weekday in r.label.casefold() or weekday[:3] in words(r.label)]
    return (about or fitting)[0]


def _which_day(job: Job, weekday: str, text: str, row: Row) -> dt.date:
    """Return the date of "Thursday": the one that the mail names, else the first Thursday after the mail."""
    today = job.world.now().date()
    number = calendar.WEEKDAYS.index(weekday)
    near = re.compile(
        rf"\b{weekday}\b[ ,]*(?:the )?(?:(\d{{1,2}})(?:st|nd|rd|th)?(?: (?:of )?([^\W\d_]{{3,}}))?|"
        r"([^\W\d_]{3,}) (\d{1,2}))",
        re.IGNORECASE,
    )
    named = set()
    for match in near.finditer(text):
        month = tabular.MONTHS.get((match[2] or match[3] or "").casefold())
        for ahead in range(0, 120):
            day = today + dt.timedelta(days=ahead)
            fits = day.day == int(match[1] or match[4]) and (month is None or day.month == month)
            if fits and day.weekday() == number:
                named.add(day)
                break
    if len(named) == 1:
        return named.pop()
    written = row.day or today
    first = written + dt.timedelta(days=(number - written.weekday()) % 7)
    options = [d for d in (first, first + dt.timedelta(days=7)) if d >= today]
    unclear = first == written or first < today or bool(re.search(rf"\bnext {weekday}\b", text, re.IGNORECASE))
    if unclear or named or not options:
        while len(options) < 2:
            base = options[-1] if options else today + dt.timedelta(days=(number - today.weekday()) % 7 - 7)
            options.append(base + dt.timedelta(days=7))
        return options[job.choose(f"Which {weekday.title()} do you mean?", [f"{d:%A %d %B %Y}" for d in options])]
    return first


def _which_time(job: Job, weekday: str, text: str, day: dt.date) -> dt.time:
    """Return the time that stands next to the day in the request or in the mail; ask if there is none or several."""

    def times(part: str) -> list[dt.time]:
        found = []
        for match in _TIME.finditer(part):
            # A bare number is a time only after "at"; "3 people" is none.
            if match[2] or match[3] or re.match(r"(?:at|à|um|around)\b", match[0], re.IGNORECASE):
                time = calendar.clock(match[1], match[2], match[3])
                if time and not match[3] and not match[2] and 1 <= time.hour <= 7:
                    time = time.replace(hour=time.hour + 12)  # "at 3" for a meeting is the afternoon
                if time:
                    found.append(time)
        return found

    said = times(job.goal)
    if not said:
        sentences = re.split(r"(?<=[.!?])\s+|\n", text)
        said = [t for s in sentences if weekday in s.casefold() for t in times(s)]
    options = list(dict.fromkeys(said))
    if len(options) == 1:
        return options[0]
    if options:
        return options[job.choose(f"At what time on {weekday.title()}?", [f"{t:%H:%M}" for t in options])]

    def read(answer: str) -> dt.time | None:
        found = times(answer) or times(f"at {answer.strip()}")
        return found[0] if len(found) == 1 else None

    return job.understand(f"The mail names no time. At what time on {day:%A %d %B}?", read)


# --- "save all invoices from this month's mail" -----------------------------------------------------------------------


@dataclass(frozen=True)
class Facts:
    """What an invoice says about itself."""

    day: dt.date | None
    amount: str


def invoices(job: Job) -> Result:
    """Save the attachments of this month's invoice mails, named by date, supplier and amount."""
    today = job.world.now().date()
    first, last = (tabular.month_before(today) if re.search(r"last month|mois dernier", job.goal, re.IGNORECASE)
                   else (today.replace(day=1), today))  # fmt: skip
    job.tell("Searching your mail for invoices")
    after, before = first.strftime("%Y/%m/%d"), (last + dt.timedelta(days=1)).strftime("%Y/%m/%d")
    names = "(invoice OR facture OR rechnung OR faktura OR receipt OR bill)"
    query = f"has:attachment after:{after} before:{before} {names}"
    rows = search(job, query)
    if not rows:
        return job.done(f"I found no mail with an invoice from {first:%B %Y}.")
    sure = [r for r in rows if _INVOICE.search(f"{r.subject} {r.preview}")]
    doubtful = [r for r in rows if r not in sure]
    if len(sure) > MAX_INVOICES:
        raise JobError(f"there are more than {MAX_INVOICES} invoice mails this month, which is too many for one go")
    folder = job.world.documents() / f"Invoices {first:%Y-%m}"
    job.changing()
    folder.mkdir(parents=True, exist_ok=True)
    have = {digest(p) for p in folder.iterdir() if p.is_file()}
    saved, copies, attached = list[Path](), 0, 0
    failed: list[str] = []
    for number, row in enumerate(sure, 1):
        job.tell(f"Mail {number} of {len(sure)}: {row.sender}")
        try:
            if row not in search(job, query):
                raise BrowserError("it is no longer in the list")
            view = job.world.browser.click(row.label)
            buttons = _attachments(view)
            if not buttons:
                raise BrowserError("I saw no attachment to save")
            for button in buttons:
                attached += 1
                came = job.world.fetch(lambda name=button: job.world.browser.click(name))  # type: ignore[misc]
                mark = digest(came)
                if mark in have:
                    # The very same file is in the folder; this copy was made a moment ago by this job.
                    came.unlink()
                    copies += 1
                    continue
                have.add(mark)
                saved.append(_file(came, folder, row))
        except (BrowserError, OSError) as exc:
            log.warning("an invoice could not be saved: %s", type(exc).__name__)
            failed.append(f"{clean(row.sender, 40)}: {clean(row.subject, 60)} ({exc})")
    job.check(
        f"{len(sure)} mails with {attached} files: {len(saved)} saved, {copies} were there already",
        not failed and all(p.is_file() for p in saved) and len(saved) + copies == attached,
    )
    for text in failed:
        job.note(f"Not saved: {text}")
    for row in doubtful:
        job.note(f"Left out, because it may be no invoice: {clean(row.sender, 40)}: {clean(row.subject, 60)}")
    if len(rows) >= PAGE:
        job.note(f"Gmail showed {PAGE} mails; there may be more.")
    return job.done(f"{len(saved)} invoices are in {folder.name}, in your Documents.", [p.name for p in saved[:20]])


def _attachments(view: View) -> list[str]:
    """Return the names of the buttons that download an attachment; pictures in a signature are none."""
    found = [n for _, n in view.pieces if re.match(r"(?:download attachment|télécharger la pièce jointe)\b", n, re.I)]
    return [n for n in dict.fromkeys(found) if re.search(r"\.(?:pdf|docx?|xlsx?|xml|zip)\b", n, re.IGNORECASE)]


def _file(came: Path, folder: Path, row: Row) -> Path:
    """Move a download into the folder under a name that says what it is, supporting cross-drive moves (CR52)."""
    facts = read_invoice(came)
    day = facts.day or row.day
    name = " ".join(p for p in (day.isoformat() if day else "no date", clean(row.sender, 40), facts.amount) if p)
    target = free_path(folder / f"{safe_name(name)}{came.suffix.lower()}")
    try:
        came.rename(target)
    except OSError as exc:
        if exc.errno == errno.EXDEV or getattr(exc, "winerror", None) == 17:
            shutil.move(str(came), str(target))
        else:
            raise
    return target


def read_invoice(path: Path) -> Facts:
    """Return the date and the total of an invoice; what is not clear stays empty and is not guessed."""
    try:
        text = "\n".join(p.text for p in documents.read_file(path).parts)
    except documents.DocumentError:
        return Facts(None, "")
    lines = [" ".join(line.split()) for line in text.splitlines() if line.strip()]
    return Facts(_invoice_day(lines), _invoice_total(lines))


def _invoice_day(lines: Sequence[str]) -> dt.date | None:
    piece = re.compile(r"\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{2,4}|\d{1,2}(?:st|nd|rd|th|\.)? [^\W\d_]{3,}\.? "
                       r"\d{4}|[^\W\d_]{3,} \d{1,2}, \d{4}")  # fmt: skip
    every = [match[0] for line in lines for match in piece.finditer(line)]
    order = tabular.date_order(every)
    for pattern in (r"(?:invoice|issue|billing) date|date of issue|date de facture|rechnungsdatum", r"\bdate\b"):
        for i, line in enumerate(lines):
            if re.search(pattern, line, re.IGNORECASE) and not re.search(r"\bdue\b|échéance", line, re.IGNORECASE):
                for match in piece.finditer(" ".join(lines[i : i + 2])):
                    if day := tabular.read_date(match[0], order):
                        return day
    return None


def _invoice_total(lines: Sequence[str]) -> str:
    amount = re.compile(r"(?:[€$£]|[A-Z]{3}\s)?\s?\d[\d., ']*\d(?:\s?(?:[€$£]|zł|[A-Z]{3}\b))?")
    for pattern in (
        r"(?:total|amount|balance) (?:due|payable|to pay)|grand total|total ttc|montant dû|gesamtbetrag|do zapłaty",
        r"\btotal\b(?!.*(?:excl|before|net|ht)\b)",
    ):
        for i, line in enumerate(lines):
            if not re.search(pattern, line, re.IGNORECASE) or re.search(r"sub-?total", line, re.IGNORECASE):
                continue
            for part in (line, lines[i + 1] if i + 1 < len(lines) else ""):
                found = [m[0].strip() for m in amount.finditer(part) if re.search(r"[.,]\d{2}(?!\d)", m[0])]
                if found:
                    point = tabular.decimal_point(found) or "."
                    value = tabular.read_amount(found[-1], point)
                    code = tabular.currency(found[-1]) or tabular.currency(part)
                    return f"{value:.2f} {code}".strip() if value is not None else ""
    return ""


def quoted(view: View, text: str) -> bool:
    """Return whether a page shows ``text``, in its running text or in the name of a control."""
    return says(" ".join([view.text, *(name for _, name in view.pieces)]), text)
