"""Jobs on web pages: find hotels, fill a basket like last week's, and look up what a new version changes.

Prices, dates and quotes are taken from the pages word for word (see :mod:`openskydive.jobs.reading`) and calculated by
code. The basket job can never check out: buying is ruled out for the whole job, whatever a page or the model wants.
"""

from __future__ import annotations

import datetime as dt
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from openskydive.agent import Result
from openskydive.jobs import tabular
from openskydive.jobs.base import Job, JobError
from openskydive.jobs.reading import records, says, sort_into, squeeze
from openskydive.jobs.world import BrowserError, Link, View
from openskydive.pages import asks_for_human, not_a_result
from openskydive.state import clean, word_list, words

log = logging.getLogger(__name__)

MAX_CANDIDATES = 10
_GONE = re.compile(
    r"not available|no availability|sold out|fully booked|unavailable (?:for|on)|plus disponible|complet\b", re.I
)
_TAXED = re.compile(r"(?:includes?|including|incl\.?) (?:all )?(?:taxes|vat)|taxes (?:and \w+ )?included", re.I)
_MORE_TAX = re.compile(r"\+\s*([€$£]?\s?\d[\d.,]*\s?[€$£]?)\s*(?:taxes|tax|vat)", re.IGNORECASE)


def read(job: Job, address: str, *, source: str = "") -> View:
    """Open a page for reading.

    Raises:
        JobError: if it does not open or wants proof of a human, which is never worked around.
    """
    try:
        view = job.world.browser.open(address, source=source)
    except BrowserError as exc:
        raise JobError(f"I could not open {urlsplit(address).hostname}: {exc}") from exc
    if asks_for_human(view.title, view.text):
        raise JobError(f"{urlsplit(address).hostname} wants proof that you are human. Do that and ask again")
    return view


# --- hotels -----------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Stay:
    """What the user looks for."""

    city: str
    first: dt.date
    last: dt.date
    guests: int
    limit: Decimal
    currency: str

    @property
    def nights(self) -> int:
        """How many nights the stay has."""
        return (self.last - self.first).days


@dataclass(frozen=True)
class Offer:
    """One hotel that fits, with the full price of the stay."""

    name: str
    total: Decimal
    per_night: Decimal
    taxes: str
    rating: str
    cancellation: str
    link: str


def two_dates(text: str, today: dt.date) -> tuple[dt.date, dt.date] | None:
    """Return the first and the last day in "12 to 15 January", "from Jan 12 to Jan 15" or two written dates."""
    month = "|".join(sorted(tabular.MONTHS, key=len, reverse=True))
    joint = r"\s*(?:to|until|till|and|-|–|au?|et)\s*"
    whole = re.findall(r"\d{4}-\d{2}-\d{2}|\d{1,2}[/.]\d{1,2}[/.]\d{4}", text)
    if len(whole) == 2:
        order = tabular.date_order(whole)
        both = [tabular.read_date(w, order) for w in whole]
        return (both[0], both[1]) if both[0] and both[1] and both[0] < both[1] else None
    patterns = (
        rf"(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?(?: (?P<m1>{month}))?{joint}(?P<d2>\d{{1,2}})(?:st|nd|rd|th)? "
        rf"(?P<m2>{month})\b",
        rf"\b(?P<m1>{month}) (?P<d1>\d{{1,2}})(?:st|nd|rd|th)?{joint}(?:(?P<m2>{month}) )?(?P<d2>\d{{1,2}})\b",
    )
    for pattern in patterns:
        found = re.search(pattern, text, re.IGNORECASE)
        if found is None:
            continue
        end_month = tabular.MONTHS[(found["m2"] or found["m1"]).casefold()]
        start_month = tabular.MONTHS[(found["m1"] or found["m2"]).casefold()]
        said = re.search(r"\b(20\d\d)\b", text)
        year = int(said[1]) if said else today.year
        try:
            first = dt.date(year, start_month, int(found["d1"]))
            if first < today and not said:
                first = first.replace(year=year + 1)
            last = dt.date(first.year + (end_month < start_month), end_month, int(found["d2"]))
        except ValueError:
            return None
        return (first, last) if today <= first < last else None
    return None


def understand_stay(job: Job) -> Stay:
    """Read city, dates, guests and price from the request, and ask for what is missing."""
    goal, today = job.goal, job.world.now().date()
    place = re.search(r"\bhotels? (?:in|à|near) ((?:[A-ZÀ-Ý][\w'’-]*)(?:[ -][A-ZÀ-Ý][\w'’-]*)*)", goal)
    city = place[1] if place else job.ask("In which city?")
    price = re.search(
        r"(?:under|below|less than|up to|at most|max(?:imum)?|moins de)\s*([€$£])?\s*(\d+(?:[.,]\d+)?)\s*"
        r"([^\W\d_]+|[€$£])?",
        goal,
        re.IGNORECASE,
    )
    if price is None:
        amount = job.understand("What is the most a night may cost, for example 150 euros?", _price)
    else:
        amount = (Decimal(price[2].replace(",", ".")), tabular.currency(price[1] or price[3] or ""))
    code = amount[1] or job.understand("In which currency?", lambda a: tabular.currency(a) or None)
    dates = two_dates(goal, today) or job.understand(
        "For which dates? For example 12 to 15 January.", lambda a: two_dates(a, today)
    )
    guests = re.search(r"\b(\d+|one|two|three|four) (?:people|persons?|guests?|adults?|personnes)\b", goal, re.I)
    count = _count(guests[1]) if guests else job.understand("For how many guests?", _count)
    return Stay(city, *dates, count or 1, *(amount[0], code))


def _price(answer: str) -> tuple[Decimal, str] | None:
    value = tabular.read_amount(answer)
    return (value, tabular.currency(answer)) if value and value > 0 else None


def _count(answer: str) -> int | None:
    # word_list() turns "two" into 2.
    numbers = [int(w) for w in word_list(answer) if w.isdigit()]
    return numbers[0] if len(numbers) == 1 and 1 <= numbers[0] <= 12 else None


def hotels(job: Job) -> Result:
    """Find hotels that are free and cheap enough, read their full price, and save a table."""
    stay = understand_stay(job)
    asked = re.search(r"\b(\d|one|two|three|four|five|six) hotels?\b", job.goal, re.IGNORECASE)
    wanted = (_count(asked[1]) if asked else None) or 3
    fields = {
        "ss": stay.city, "checkin": stay.first.isoformat(), "checkout": stay.last.isoformat(),
        "group_adults": str(stay.guests), "no_rooms": "1", "group_children": "0", "selected_currency": stay.currency,
        "nflt": f"price={stay.currency}-min-{stay.limit}-1",
    }  # fmt: skip
    job.tell(f"Searching hotels in {stay.city}")
    page = read(job, f"https://www.booking.com/searchresults.html?{urlencode(fields)}")
    found = _candidates(page)
    if not found:
        raise JobError(f"the search showed no hotels in {stay.city} that I could open")
    offers: list[Offer] = []
    dropped: list[str] = []
    for number, link in enumerate(found[:MAX_CANDIDATES], 1):
        job.tell(f"Reading hotel {number}")
        try:
            offer = _offer(job, link, stay)
        except JobError as exc:
            offer = str(exc)
        if isinstance(offer, Offer):
            offers.append(offer)
        else:
            dropped.append(f"Left out {clean(link.name, 50)}: {offer}")
        if len(offers) == wanted:
            break
    job.world.browser.close_opened()
    if not offers:
        raise JobError("no hotel passed the checks of price and dates. " + "; ".join(dropped[:3]))
    target = job.output(f"Hotels {stay.city} {stay.first.isoformat()}", "xlsx")
    job.changing()
    _save(target, offers, stay)
    job.check(
        f"all {len(offers)} are free from {stay.first:%d %B} to {stay.last:%d %B %Y} and cost at most "
        f"{tabular.money(stay.limit, stay.currency)} a night",
        all(o.per_night <= stay.limit for o in offers),
    )
    if len(offers) < wanted:
        job.note(f"Only {len(offers)} of {wanted} hotels passed.")
    for text in dropped[:6]:
        job.note(text)
    job.world.open_file(target)
    lines = [
        f"{o.name}: {tabular.money(o.per_night, stay.currency)} a night, rating {o.rating or 'none'}" for o in offers
    ]
    return job.done(f"{len(offers)} hotels in {stay.city} are in {target.name}.", lines)


def _candidates(page: View) -> list[Link]:
    """Return the hotels of a result page once each, without advertisements."""
    seen: dict[str, Link] = {}
    for link in page.links:
        parts = urlsplit(link.address)
        if "/hotel/" in parts.path and link.name.strip() and not not_a_result(link.address, link.name):
            seen.setdefault(parts.path, link)
    return list(seen.values())


def _offer(job: Job, link: Link, stay: Stay) -> Offer | str:
    """Read one hotel page; return why it does not fit if it does not."""
    parts = urlsplit(link.address)
    query = {k: v[0] for k, v in parse_qs(parts.query).items()}
    query |= {"checkin": stay.first.isoformat(), "checkout": stay.last.isoformat(), "group_adults": str(stay.guests),
              "selected_currency": stay.currency}  # fmt: skip
    address = parts._replace(query=urlencode(query), fragment="").geturl()
    view = read(job, address)
    shown = {k: v[0] for k, v in parse_qs(urlsplit(view.address).query).items()}
    if shown.get("checkin") != query["checkin"] or shown.get("checkout") != query["checkout"]:
        return "the page shows other dates"
    found = records(
        job,
        "room offer with a price",
        {
            "price": "the price for the whole stay, with its currency",
            "cancellation": "the terms of cancellation",
            "rating": "the rating of the hotel by its guests, a number",
        },
        view.text,
    )
    priced = []
    for item in found:
        point = tabular.decimal_point([item["price"]]) or ("," if re.search(r",\d{2}\b", item["price"]) else ".")
        # "1,234" without cents: a price of a stay is not 1.234 euros.
        if re.fullmatch(r"\D*\d{1,3}[.,]\d{3}\D*", item["price"]):
            point = "." if "," in item["price"] else ","
        value = tabular.read_amount(item["price"], point)
        if value and tabular.currency(item["price"]) == stay.currency:
            priced.append((value, item))
    if not priced:
        return "not available for these dates" if _GONE.search(view.text) else f"no price in {stay.currency}"
    total, item = min(priced, key=lambda p: p[0])
    around = view.text[max(0, view.text.find(item["price"])) :][:300]
    taxes = "included" if _TAXED.search(around) else "not stated"
    if extra := _MORE_TAX.search(around):
        more = tabular.read_amount(extra[1], tabular.decimal_point([extra[1]]) or ".")
        if more:
            total, taxes = total + more, f"{tabular.money(more, stay.currency)} added"
    per_night = (total / stay.nights).quantize(Decimal("0.01"))
    if per_night > stay.limit:
        return f"{tabular.money(per_night, stay.currency)} a night with taxes is too much"
    name = view.title.split(",")[0].split(" - ")[0].split("|")[0].strip() or link.name
    rating = next((i["rating"] for _, i in priced if i["rating"]), "")
    return Offer(clean(name, 80), total, per_night, taxes, rating, item["cancellation"] or "not stated", address)


def _save(path: Path, offers: Sequence[Offer], stay: Stay) -> None:
    import openpyxl  # noqa: PLC0415 - loading it takes a moment that other jobs do not need
    from openpyxl.styles import Alignment, Font  # noqa: PLC0415

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = "Hotels"
    head = [
        "Name",
        f"Per night ({stay.currency})",
        f"Whole stay ({stay.currency})",
        "Taxes",
        "Rating",
        "Cancellation",
        "Link",
    ]
    sheet.append(head)
    for offer in offers:
        sheet.append([_cell(offer.name), float(offer.per_night), float(offer.total), offer.taxes, _cell(offer.rating),
                      _cell(offer.cancellation), offer.link])  # fmt: skip
        row = sheet.max_row
        sheet.cell(row, 7).hyperlink = offer.link
        for at in (2, 3):
            sheet.cell(row, at).number_format = "#,##0.00"
    for cell in sheet[1]:
        cell.font = Font(bold=True)
    for letter, width in zip("ABCDEFG", (34, 18, 18, 18, 10, 44, 60), strict=True):
        sheet.column_dimensions[letter].width = width
        for cell in sheet[letter]:
            cell.alignment = Alignment(wrap_text=letter != "G", vertical="top")
    sheet.freeze_panes = "A2"
    book.save(path)


def _cell(text: str) -> str:
    """Return text from a page so that Excel shows it and never runs it as a formula."""
    return f"'{text}" if text[:1] in "=+-@" and text[1:] else text


# --- groceries --------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Item:
    """One product and how many of it."""

    name: str
    count: int


def _items(job: Job, view: View) -> list[Item]:
    found = records(
        job,
        "product in the order or basket",
        {"name": "the name of the product", "count": "how many of it, only the number"},
        view.text,
    )
    listed: dict[str, Item] = {}
    for entry in found:
        number = re.search(r"\d+", entry["count"])
        count = max(1, min(99, int(number[0]))) if number else 1
        listed.setdefault(squeeze(entry["name"]), Item(clean(entry["name"], 80), count))
    return list(listed.values())


def _same(a: str, b: str) -> bool:
    """Return whether two names mean the same product: every word and number of the shorter one is in the longer."""
    first, second = words(a), words(b)
    small, large = sorted((first, second), key=len)
    return bool(small) and small <= large


def groceries(job: Job) -> Result:
    """Put last week's order into the basket again and stop there."""
    said = re.search(r"\b(?:at|on|from|chez|sur) ((?:https?://)?[\w-]+(?:\.[\w-]+)+\S*)", job.goal)
    shop = said[1] if said else job.understand("Which shop? Say or type its web address.", _address)
    address = shop if "://" in shop else f"https://{shop}"
    job.changing()  # from here on the basket may change; everything unclear is settled
    read(job, address)
    _step(job, "open the page with my past orders of this shop")
    history = job.world.browser.view()
    orders = records(job, "past order", {"date": "the date of the order", "number": "its order number"}, history.text)
    chosen = _last_week(job, orders)
    if chosen:
        _step(job, f"open the details of the order of {clean(chosen, 40)}")
    old = _items(job, job.world.browser.view())
    if not old:
        raise JobError("I could not read what you ordered last week, so the basket is unchanged")
    _step(job, "open the shopping basket")
    have = _items(job, job.world.browser.view())
    missing: list[str] = []
    wanted = [i for i in old if sum(h.count for h in have if _same(h.name, i.name)) < i.count]
    names = ", ".join(clean(i.name, 60) for i in wanted)
    if wanted and not job.approve(
        f"Search {urlsplit(address).hostname} for these {len(wanted)} products and put them into the basket? {names}",
        "these names come from the page of your old order", strict=True,
    ):  # fmt: skip
        return job.done("I left the basket as it is.")
    for number, item in enumerate(old, 1):
        there = sum(h.count for h in have if _same(h.name, item.name))
        if there >= item.count:
            continue  # it is in the basket already, perhaps from a run that was interrupted
        job.tell(f"Adding {number} of {len(old)}: {item.name}")
        request = f"search this shop for '{item.name}' and add {item.count - there} of it to the basket"
        # The user has just read and approved these names, so they count like words of their own.
        ended = job.world.agent(request, names)
        if ended.end == "stopped":
            return ended
        if ended.end != "done":
            missing.append(f"{item.count} x {item.name}{_substitutes(job, item)}")
    _step(job, "open the shopping basket")
    now = _items(job, job.world.browser.view())
    short = [i for i in old if sum(h.count for h in now if _same(h.name, i.name)) < i.count]
    extra = [h for h in now if not any(_same(h.name, i.name) for i in old)]
    unexplained = [i for i in short if not any(i.name in text for text in missing)]
    job.check(f"the basket holds {len(old) - len(short)} of the {len(old)} products of last week", not unexplained)
    lines = [f"Not available: {text}" for text in missing]
    lines += [f"Not in the basket: {i.count} x {i.name}" for i in unexplained]
    lines += [f"Was in the basket already: {h.count} x {h.name}" for h in extra]
    job.note("I did not go to the checkout.")
    return job.done(f"{len(old) - len(short)} of {len(old)} products are in the basket. Nothing was bought.", lines)


def _address(answer: str) -> str | None:
    found = re.search(r"(?:https?://)?[\w-]+(?:\.[\w-]+)+\S*", answer.casefold().replace(" dot ", "."))
    return found[0].rstrip(".,") if found else None


def _step(job: Job, what: str) -> None:
    ended = job.world.agent(what, "")
    if ended.end != "done":
        raise JobError(f"I could not {what.replace('my', 'your')}: {ended.message}")


def _last_week(job: Job, orders: Sequence[dict[str, str]]) -> str:
    """Return the date, as the page writes it, of the order that is about a week old; the newest one otherwise."""
    today = job.world.now().date()
    texts = [o["date"] for o in orders]
    order = tabular.date_order(texts)
    dated = [(day, text) for text in texts if (day := tabular.read_date(text, order)) and day <= today]
    if not dated:
        return texts[0] if texts else ""
    recent = [d for d in dated if 3 <= (today - d[0]).days <= 13]
    day, text = max(recent or dated)
    if not recent:
        job.note(f"There was no order last week, so I took the last one, of {day:%d %B}.")
    return text


def _substitutes(job: Job, item: Item) -> str:
    """Name up to three products that the shop showed instead."""
    try:
        shown = records(job, "product for sale", {"name": "the name of the product"}, job.world.browser.view().text)
    except (JobError, BrowserError):
        return ""
    near = [s["name"] for s in shown if words(s["name"]) & words(item.name) and not _same(s["name"], item.name)]
    return f" (instead perhaps: {'; '.join(clean(n, 60) for n in near[:3])})" if near else ""


# --- what a new version changes ---------------------------------------------------------------------------------------

_VERSION = re.compile(r"(?<![\w.])v?(\d{1,4}(?:\.\d{1,6}){1,3})(?![\w.])", re.IGNORECASE)
_BREAKING = re.compile(
    r"\bbreaking\b|\bno longer\b|\bremov(?:ed|es|al)\b|\bdropp?(?:ed|s)\b|\bdeprecat|\bincompatib|\bmigrat|"
    r"\bend of support\b|\brequires?\b|\bmust now\b",
    re.IGNORECASE,
)


def number(version: str) -> tuple[int, ...]:
    """Return a version for comparing, so that 1.10 comes after 1.9 and 2.0 equals 2.0.0."""
    parts = [int(p) for p in re.findall(r"\d+", version)[:4]]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def releases(job: Job) -> Result:
    """Read the official release notes since the installed version and say what matters for the user."""
    named = re.search(
        r"(?:version|release|update) of (?!this|the|that|my\b)([\w .+#-]+?)(?: and\b|[?,.]|$)", job.goal, re.I
    )
    front = job.once("front", job.world.front)
    name = named[1].strip() if named else front.title.rsplit(" - ", 1)[-1].strip()
    if not name:
        name = job.ask("Which program do you mean?")
    installed = job.world.windows.installed_version(name)
    if installed is None:
        name = job.ask(f"I found no installed program called {clean(name, 40)}. What is it called?")
        installed = job.world.windows.installed_version(name)
        if installed is None:
            raise JobError(f"I cannot tell which version of {clean(name, 40)} you have")
    full, have = installed
    uses = job.ask(f"What do you use {clean(full, 50)} for? Name the features that matter to you.")
    job.tell(f"Looking for the release notes of {name}")
    query = urlencode({"q": f"{name} official release notes changelog"})
    results = read(job, f"https://www.google.com/search?{query}")
    options = _official(results.links, name)
    if not options:
        raise JobError(f"I found no official release notes of {name}")
    shown = [f"{urlsplit(o.address).hostname}: {clean(o.name, 70)}" for o in options]
    link = options[job.choose(f"Which page is the official one for {name}?", shown)]
    page = read(job, link.address, source="the search results")
    notes = sections(page.text)
    newer = {v: lines for v, lines in notes.items() if number(v) > number(have)}
    if not notes:
        raise JobError(
            f"{urlsplit(link.address).hostname} does not list its changes by version, so I cannot compare them"
        )
    if not newer:
        newest = max(notes, key=number)
        return job.done(f"You have {full} {have}. The notes list nothing newer; their newest version is {newest}.",
                        [f"Source: {page.address}"])  # fmt: skip
    changes = [(v, line) for v in sorted(newer, key=number, reverse=True) for line in newer[v]]
    if len(changes) > 200:
        job.note(f"There are {len(changes)} changes; I looked at the newest 200.")
        changes = changes[:200]
    kinds = sort_into(
        job,
        [line for _, line in changes],
        {
            "affects": f"changes something that a person needs who uses it for: {clean(uses, 200)}",
            "other": "everything else",
        },
        "changes of a program",
    )
    breaking = [c for c in changes if _BREAKING.search(c[1])]
    ours = [c for c, kind in zip(changes, kinds, strict=True) if kind == "affects"]
    first = [c for c in breaking if c in ours] + [c for c in breaking if c not in ours]
    rest = [c for c in ours if c not in breaking]
    job.check("every change is quoted from the notes", all(says(page.text, line) for _, line in changes))
    oldest = min(notes, key=number)
    if number(oldest) > number(have):
        job.note(f"The page begins with version {oldest}, so changes between {have} and that are missing here.")
    lines = [f"May break ({v}{', concerns you' if (v, t) in ours else ''}): {clean(t, 200)}" for v, t in first[:12]]
    lines += [f"Concerns you ({v}): {clean(t, 200)}" for v, t in rest[:12]]
    newest = max(newer, key=number)
    touched = sum(1 for c in breaking if c in ours)
    verdict = (
        f"{touched} of {len(breaking)} breaking changes concern what you use"
        if breaking
        else f"no breaking change is named, and {len(rest)} changes concern what you use"
    )
    return job.done(f"{full}: you have {have}, the newest is {newest}. {verdict.capitalize()}.",
                    [*lines, f"Source: {page.address}"])  # fmt: skip


def _official(links: Sequence[Link], name: str) -> list[Link]:
    """Return the links that look like the maker's own notes: its site by name, or its releases on GitHub."""
    wanted = [w for w in word_list(name) if len(w) > 2 and not w.isdigit()]
    found: dict[str, Link] = {}
    for link in links:
        parts = urlsplit(link.address)
        host = (parts.hostname or "").removeprefix("www.")
        if parts.scheme != "https" or not_a_result(link.address, link.name) or "google." in host:
            continue
        place = f"{host}{parts.path}".casefold()
        about = re.search(r"release|change-?log|what-?s-?new|whatsnew|history|news", f"{place} {link.name}", re.I)
        own_site = any(w in host.casefold() for w in wanted)
        github = host == "github.com" and any(w in parts.path.casefold() for w in wanted) and "/releases" in parts.path
        if about and (own_site or github):
            found.setdefault(place.rstrip("/"), link)
    return list(found.values())[:5]


def sections(text: str) -> dict[str, list[str]]:
    """Return the changes under each version heading: a short line with one version in it, and the lines below."""
    found: dict[str, list[str]] = {}
    current = ""
    for line in (" ".join(raw.split()) for raw in text.splitlines()):
        versions = _VERSION.findall(line)
        if len(versions) == 1 and len(line) <= 60 and not line.endswith((".", ":")) and _heading(line):
            current = versions[0]
            found.setdefault(current, [])
        elif current and len(line) >= 12:
            found[current].append(line.lstrip("-*• "))
    return {version: list(dict.fromkeys(lines)) for version, lines in found.items() if lines}


def _heading(line: str) -> bool:
    """Return whether a line is little more than a version, a date and the name of the program."""
    rest = _VERSION.sub(" ", line)
    return len([w for w in words(rest) if w not in tabular.MONTHS and not w.isdigit()]) <= 4
