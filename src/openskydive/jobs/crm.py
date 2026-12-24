"""Job: "copy the new customers from this website into our CRM".

Three things keep a customer from being entered twice: the CRM is searched before every entry, each entry is written
down before and after it is saved, and both hold when the job is started again after an interruption.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Mapping, Sequence
from functools import partial
from urllib.parse import urlsplit

from openskydive.agent import Result
from openskydive.jobs import tabular
from openskydive.jobs.base import Job, JobError, Journal, write_whole
from openskydive.jobs.reading import records, says
from openskydive.jobs.web import _address
from openskydive.jobs.world import BrowserError, FormField, View
from openskydive.state import clean, words

log = logging.getLogger(__name__)

MAX_PAGES = 50
MAX_CUSTOMERS = 500
NEXT = ("Next", "Next page", "Suivant", "Page suivante", "›", "»", ">")
SAVE = ("Save", "Create", "Add customer", "Create customer", "Add", "Enregistrer", "Créer")
# What the columns of a customer list and the fields of a CRM are called, the most common name first.
MEANINGS: dict[str, tuple[str, ...]] = {
    "email": ("email", "e-mail", "mail", "courriel"),
    "first name": ("first name", "firstname", "given name", "prénom"),
    "last name": ("last name", "lastname", "surname", "family name", "nom de famille"),
    "company": ("company", "organisation", "organization", "account", "business", "firm", "société", "entreprise"),
    "phone": ("phone", "telephone", "mobile", "tel", "téléphone"),
    "street": ("street", "address", "adresse", "rue"),
    "postcode": ("postcode", "postal code", "zip", "code postal"),
    "city": ("city", "town", "ville"),
    "country": ("country", "pays"),
    "website": ("website", "web site", "url"),
    "name": ("name", "customer", "client", "contact", "full name", "nom"),
}
Customer = dict[str, str]


def run(job: Job) -> Result:
    """Copy every customer that the CRM does not have yet, and check each record afterwards."""
    source = job.once("source", job.world.browser.view)
    if not source.address.startswith(("https://", "http://")):
        raise JobError("open the page with the new customers in the browser first")
    places = _places(job)
    customers = job.once("customers", lambda: read_all(job, source))
    if not customers:
        raise JobError("I found no customers on this page")
    if len(customers) > MAX_CUSTOMERS:
        raise JobError(f"there are more than {MAX_CUSTOMERS} customers, which is too many for one go")
    try:
        job.world.browser.open(places["new"])
        fields = job.world.browser.fields()
    except BrowserError as exc:
        _forget_places(job)
        raise JobError(f"I could not open the form for a new customer: {exc}") from exc
    mapping = map_fields(list(customers[0]), fields)
    unmet = [f.name for f in fields if f.required and f.name not in mapping.values() and not f.value]
    if not mapping:
        _forget_places(job)
        raise JobError("no field of the CRM form has the name of a column on the page, so I entered nobody")
    if unmet:
        raise JobError(f"the CRM requires {', '.join(clean(n, 40) for n in unmet)}, which the page does not say")

    mark = hashlib.sha256(f"{source.address}\n{places['new']}".encode()).hexdigest()[:16]
    journal = Journal(job.world.data / f"journal-crm-{mark}.json")
    job.changing()
    entered, present, wrong = 0, 0, list[str]()
    approved = False
    try:
        # One question for all look-ups; the first record is approved apart, as a sample for the rest.
        page = urlsplit(source.address).hostname or "the page"
        job.world.browser.allow_lookups([looked_up(c) for c in customers], page)
    except BrowserError as exc:
        raise JobError(f"{exc}, so I entered nobody") from exc
    for number, customer in enumerate(customers, 1):
        name, key = title(customer), identity(customer)
        job.tell(f"Customer {number} of {len(customers)}: {name}")
        try:
            # Also for a step that the journal calls done or started: the CRM itself knows best.
            if find(job, places["list"], customer):
                present += 1
                journal.mark(key, "done")
                continue
            if journal.state(key) == "done":
                wrong.append(f"{name}: I entered it earlier, but the CRM no longer finds it. I did not enter it again")
                continue
            values = {field: customer[column] for column, field in mapping.items() if customer[column]}
            if not approved:
                shown = "; ".join(f"{clean(f, 30)}: {clean(v, 50)}" for f, v in values.items())
                left = sum(1 for c in customers[number:] if journal.state(identity(c)) != "done")
                where = urlsplit(places["new"]).hostname
                question = f"Enter this customer into {where}, and up to {left} more the same way? {shown}"
                approved = job.approve(question, "these texts come from a web page, and others see it", strict=True)
                if not approved:
                    return job.done(f"I entered nobody. {present} customers are in the CRM already.")
            enter(job, places["new"], values, partial(journal.mark, key, "started"))
            if (record := find(job, places["list"], customer)) is None:
                wrong.append(f"{name}: saved, but the CRM does not find it. Look before you enter it by hand")
                continue
            journal.mark(key, "done")
            entered += 1
            missing = differences(job, record, customer, mapping)
            if missing:
                wrong.append(f"{name}: the record does not show {', '.join(missing)}")
        except BrowserError as exc:
            wrong.append(f"{name}: {exc}")
            if len(wrong) >= 3 and not entered:
                job.note("I stopped after three failures in a row.")
                break
    job.world.browser.close_opened()
    job.check(
        f"{entered} new and {present} known customers of {len(customers)} are in the CRM, and each record matches",
        not wrong and entered + present == len(customers),
    )
    if wrong:
        job.note("Ask me again to go on. Nobody is entered twice, because I search for each one first.")
    else:
        journal.clear()
    return job.done(f"I entered {entered} customers. {present} were in the CRM already.", wrong[:15])


def _places(job: Job) -> dict[str, str]:
    """Return the addresses of the CRM's customer list and of its form, asked once and kept on this computer."""
    path = job.world.data / "crm.json"
    try:
        kept = json.loads(path.read_text(encoding="utf-8"))
        if all(str(kept[k]).startswith(("https://", "http://")) for k in ("list", "new")):
            return {k: str(kept[k]) for k in ("list", "new")}
    except FileNotFoundError:
        pass
    except (OSError, ValueError, KeyError, TypeError):
        log.warning("the addresses of the CRM could not be read; asking again")

    def read(answer: str) -> str | None:
        found = _address(answer)
        return (found if "://" in found else f"https://{found}") if found else None

    places = {
        "list": job.understand("What is the address of the page in your CRM where you search for customers?", read),
        "new": job.understand("And the address of the page where you enter a new customer?", read),
    }
    write_whole(path, json.dumps(places))
    return places


def _forget_places(job: Job) -> None:
    """Ask for the addresses again next time: one that was typed wrong would else be used for ever."""
    (job.world.data / "crm.json").unlink(missing_ok=True)
    job.note("I will ask for the addresses of your CRM again next time, in case one was wrong.")


def read_all(job: Job, view: View) -> list[Customer]:
    """Read the customers of this page and of all the pages after it."""
    found: dict[str, Customer] = {}
    seen: set[str] = set()
    for page in range(1, MAX_PAGES + 1):
        job.tell(f"Reading page {page} of the customers")
        if view.text in seen:
            break  # "Next" on the last page leads nowhere
        seen.add(view.text)
        for customer in _on_page(job, view):
            found.setdefault(identity(customer), customer)
        names = [n for _, n in view.pieces] + [link.name for link in view.links]
        button = next((n for n in NEXT if n in names), None)
        if button is None:
            break
        try:
            view = job.world.browser.click(button)
        except BrowserError as exc:
            raise JobError(f"I could not read page {page + 1} of the customers, so I entered nobody: {exc}") from exc
    else:
        raise JobError(f"the list has more than {MAX_PAGES} pages, so I entered nobody")
    return list(found.values())


def _on_page(job: Job, view: View) -> list[Customer]:
    rows = job.world.browser.table()
    try:
        top = tabular.header_row(rows)
    except ValueError:
        fields = {
            "name": "the name",
            "company": "the company",
            "email": "the mail address",
            "phone": "the phone number",
        }
        return [{k: v for k, v in entry.items() if v} for entry in records(job, "customer", fields, view.text)]
    names = [str(n).strip() for n in rows[top]]
    listed = [dict(zip(names, (" ".join(c.split()) for c in row), strict=False)) for row in rows[top + 1 :]]
    return [{k: v for k, v in entry.items() if k and meaning(k)} for entry in listed if any(entry.values())]


def meaning(name: str) -> str:
    """Return what a column or field holds, such as ``email`` for "Work e-mail", or an empty text."""
    said = words(re.sub(r"[_*:]+", " ", name.casefold().replace("e-mail", "email")))
    for kind, names in MEANINGS.items():
        if any(words(n.replace("e-mail", "email")) <= said for n in names):
            # "Company name" is a company, and "Name" alone is a person or a customer.
            return kind
    return ""


def map_fields(columns: Sequence[str], fields: Sequence[FormField]) -> dict[str, str]:
    """Return the field for each column that means the same; what is not clear is left out."""
    by_meaning: dict[str, list[str]] = {}
    for field in fields:
        if field.fillable and (kind := meaning(field.name)):
            by_meaning.setdefault(kind, []).append(field.name)
    mapping: dict[str, str] = {}
    for column in columns:
        fitting = by_meaning.get(meaning(column), [])
        if len(fitting) == 1 and fitting[0] not in mapping.values():
            mapping[column] = fitting[0]
    return mapping


def _value(customer: Mapping[str, str], kind: str) -> str:
    return next((v for k, v in customer.items() if v and meaning(k) == kind), "")


def title(customer: Mapping[str, str]) -> str:
    """Return how a customer is called."""
    person = " ".join(p for p in (_value(customer, "first name"), _value(customer, "last name")) if p)
    return _value(customer, "name") or person or _value(customer, "company") or _value(customer, "email")


def identity(customer: Mapping[str, str]) -> str:
    """Return what tells a customer from all others: the mail address, else name, company and phone together."""
    mail = _value(customer, "email")
    return (mail or "|".join([title(customer), _value(customer, "company"), _value(customer, "phone")])).casefold()


def looked_up(customer: Mapping[str, str]) -> str:
    """Return what the CRM is searched for: the mail address, or else the name."""
    return _value(customer, "email") or title(customer)


def find(job: Job, address: str, customer: Mapping[str, str]) -> View | None:
    """Search the CRM for a customer; return the page that shows them."""
    wanted = looked_up(customer)
    job.world.browser.open(address)
    boxes = [
        f.name for f in job.world.browser.fields() if words(f.name) & {"search", "find", "recherche", "rechercher"}
    ]
    if not boxes:
        raise BrowserError("the customer page of the CRM has no search field")
    view = job.world.browser.search(boxes[0], wanted)
    page = " ".join([view.text, *(n for _, n in view.pieces)])
    # "No results for anna@example.com" also contains the address.
    if re.search(
        r"\bno (?:results?|matches|customers?|records?|contacts?)\b|\bnothing found\b|\b0 results\b", page, re.I
    ):
        return None
    return view if says(page, wanted) else None


def enter(job: Job, address: str, values: Mapping[str, str], before_saving: object) -> None:
    """Fill in the form for one customer, read it back and save it."""
    job.world.browser.open(address)
    for field, value in values.items():
        job.world.browser.fill(field, value, approved=True)
    now = {f.name: f.value for f in job.world.browser.fields()}
    if any(now.get(field, "").strip() != value.strip() for field, value in values.items()):
        raise BrowserError("the form did not take every value, so I did not save it")
    if callable(before_saving):
        before_saving()
    view = job.world.browser.view()
    names = [n for _, n in view.pieces]
    button = next((n for n in SAVE if n in names), None)
    if button is None:
        raise BrowserError("the form has no button to save")
    job.world.browser.click(button)


def differences(job: Job, found: View, customer: Mapping[str, str], mapping: Mapping[str, str]) -> list[str]:
    """Open the record that the search found and return the columns whose value it does not show."""
    view = found
    name = title(customer)
    links = [link.name for link in found.links if says(link.name, name) or says(name, link.name)]
    if len(links) == 1:
        view = job.world.browser.click(links[0])
    page = " ".join([view.text, *(n for _, n in view.pieces), *(f.value for f in job.world.browser.fields())])
    return [column for column in mapping if customer[column] and not says(page, customer[column])]
