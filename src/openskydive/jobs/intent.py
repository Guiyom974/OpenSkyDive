"""Recognising the requests that a job carries out.

Fixed patterns decide, not the model: a job changes files and sends mails, so a request must clearly ask for it. Every
pattern of a recipe has to fit, wherever it stands in the sentence. Whatever is not clearly one of these jobs goes the
way it always went, to macros, errands and the planner; so does a request that asks for more than the job does, because
a job would silently leave the rest out.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from openskydive.agent import Result
from openskydive.jobs import (
    build,
    calendar,
    cleanup,
    contracts,
    crm,
    form,
    links,
    machine,
    mail,
    minutes,
    photos,
    report,
    sales,
    tidy,
    web,
)
from openskydive.jobs.base import Job


@dataclass(frozen=True)
class Recipe:
    """One job and the wording that asks for it."""

    name: str
    run: Callable[[Job], Result]
    # All of them must be found in the request.
    needs: tuple[str, ...]
    # Parts of other steps that this job does itself, and which are therefore no reason to leave it.
    covers: str = ""
    # Words that the user ruled out for this job, whether they said so or not.
    limits: str = ""


_SHEET = r"\b(?:spread ?sheet|sheet|workbook|excel(?: file)?|table|tableau|feuille|classeur|csv)\b"
_MAIL = r"\b(?:e-?mails?|mails?|inbox|gmail|courriels?|boîte de réception)\b"
_DAY = r"\b(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"

RECIPES: tuple[Recipe, ...] = (
    Recipe("sales chart", sales.run, (r"\bsales\b", r"\bcsv\b", r"\b(?:chart|graph)\b", r"\b(?:powerpoint|slide)\b")),
    Recipe(
        "compare contracts",
        contracts.run,
        (
            r"\b(?:compare|differences? between|what changed (?:in|between))\b",
            r"\b(?:contracts|agreements|leases|contrats|accords|(?:two|both) (?:contract|agreement)?\s?versions?)\b",
        ),
    ),
    Recipe(
        "check links",
        links.run,
        (r"\b(?:check|test|go through)\b", r"\b(?:links|urls|web addresses)\b", rf"\bbroken\b|\bdead\b|{_SHEET}"),
    ),
    Recipe(
        "clean up a spreadsheet",
        cleanup.run,
        (
            _SHEET,
            r"\b(?:clean(?: up)?|remove (?:the |all )?duplicates?|de-?duplicate|nettoie|nettoyer|doublons)\b",
        ),
    ),
    Recipe(
        "minutes",
        minutes.run,
        (
            r"\b(?:meeting |my |these |the )notes\b|\bnotes de (?:la )?réunion\b",
            r"\b(?:into|as|to|make|write)\b.{0,20}\bminutes\b|\bcompte[- ]rendu\b",
        ),
    ),
    Recipe(
        "fill in a form",
        form.run,
        (
            r"\b(?:fill(?: in| out)?|complete|remplis|remplir)\b",
            r"\b(?:form|application|formulaire)\b",
            r"\b(?:cv|résumé|resume|curriculum)\b",
        ),
    ),
    Recipe(
        "reply and enter in the calendar",
        mail.reply,
        (
            r"\b(?:reply|respond|answer|write back)\b",
            _DAY,
            r"\b(?:calendar|agenda|diary)\b",
            r"\b(?:works?|fine|good|suits?|ok(?:ay)?|possible|yes)\b",
        ),
    ),
    Recipe(
        "save invoices",
        mail.invoices,
        (r"\b(?:save|download|collect|get|put)\b", r"\b(?:invoices|bills|receipts)\b", _MAIL),
    ),
    Recipe(
        "find a slot",
        calendar.find_slot,
        (
            r"\b(?:slots?|free time|time)\b",
            r"\b(?:call|meeting)\b",
            r"\bnext week\b",
            r"\b(?:find|look for|suggest|propose)\b",
            r"\b(?:invitation|invite|calendar|slot)\b",
        ),
        covers=r"\b(?:draft|prepare|write)\b.{0,12}\b(?:invitation|invite)\b",
    ),
    Recipe(
        "unread mail",
        mail.unread,
        (r"\b(?:summari[sz]e|sum up|summary|go through|sort|résume|résumer)\b", r"\b(?:unread|non lus?)\b", _MAIL),
        covers=r"\btell me\b.*$",
    ),
    Recipe(
        "hotels",
        web.hotels,
        (
            r"\bfind\b",
            r"\bhotels?\b",
            r"\bin [A-Z]",
            r"\b(?:under|below|less than|at most|max(?:imum)?|up to)\b.{0,12}\d",
        ),
        covers=r"\bput (?:them|it)\b.*$",
    ),
    Recipe(
        "groceries",
        web.groceries,
        (
            r"\b(?:groceries|shopping|order)\b",
            r"\b(?:same|again)\b",
            r"\blast (?:week|time|order)\b",
            r"\b(?:basket|cart|trolley)\b",
        ),
        limits="do not buy anything",
    ),
    Recipe(
        "release notes",
        web.releases,
        (
            r"\bwhat (?:has |have |is |'s )?(?:changed|new)\b|\bwhat's new\b|\brelease notes\b",
            r"\b(?:new|latest|newest) (?:version|release|update)\b",
            r"\b(?:affects?|matters?|concerns?|relevant|means?)\b",
        ),
    ),
    Recipe(
        "sort Downloads",
        tidy.run,
        (
            r"\b(?:sort|tidy(?: up)?|organi[sz]e|clean(?: up)?|range|trie)\b",
            r"\b(?:my |the )?(?:downloads|téléchargements)\b",
        ),
    ),
    Recipe(
        "rename photos",
        photos.run,
        (
            r"\b(?:rename|renomme|renommer)\b",
            r"\b(?:photos?|pictures|images)\b",
            r"\b(?:dates?|places?|location|lieux?)\b",
        ),
    ),
    Recipe(
        "set up a presentation",
        machine.present,
        (
            r"\b(?:set|get|prepare|make|prépare)\b.{0,16}\b(?:laptop|computer|pc|notebook|ordinateur)\b",
            r"\b(?:presentation|presenting|présentation)\b",
        ),
    ),
    Recipe(
        "end of a presentation",
        machine.restore,
        (
            r"\b(?:presentation|présentation)\b.{0,12}\b(?:is|has|est)\b.{0,8}\b(?:over|done|finished|ended|finie|terminée)\b|"
            r"\b(?:restore|put back)\b.{0,20}\bbefore the presentation\b",
        ),
    ),
    Recipe(
        "printer",
        machine.printer,
        (
            r"\b(?:printer|imprimante)\b",
            r"\b(?:isn'?t|not|doesn'?t|won'?t|stopped|stuck|broken|fix|repair|problem|trouble|répare|marche pas)\b",
        ),
    ),
    Recipe(
        "watch a build",
        build.watch,
        (
            r"\b(?:when|once|as soon as)\b.{0,20}\bbuild\b.{0,15}\b(?:finish(?:es|ed)?|done|ends?|completes?|over)\b",
            r"\b(?:tell|inform|notify|message|let)\b.{0,12}\b(?:team|everyone|colleagues|channel|chat)\b",
        ),
        covers=r"\btell the team\b.*$",
    ),
    Recipe("tell the team", build.tell, (rf"^{re.escape(build.FOLLOW_UP)}$",)),
    Recipe(
        "copy customers",
        crm.run,
        (
            r"\b(?:copy|enter|add|transfer|move|put|import)\b",
            r"\b(?:customers?|clients?|contacts|leads)\b",
            r"\bcrm\b",
            r"\b(?:website|web ?site|page|list|site)\b",
        ),
    ),
    Recipe(
        "set up a report",
        report.setup,
        (
            r"\bevery\b",
            r"\b(?:make|build|create|prepare)\b.{0,30}\breport\b",
            r"\bfrom (?:these|the|this|those)\b.{0,20}\b(?:files?|sheets|spreadsheets)\b",
        ),
    ),
    Recipe(
        "undo a sorting",
        tidy.undo,
        (
            r"^(?:please )?undo (?:the |that |my )?(?:sorting|renaming|moves?|moving)\b|"
            r"^(?:please )?(?:put|move) (?:the|my) (?:files|photos) back$",
        ),
    ),
)

# Asking about a thing, or forbidding it, is no order to do it.
_NOT_AN_ORDER = re.compile(
    r"^(?:how (?:do|can|to|would|should|does|many|much|long)|why|who|explain|what (?:does|is the|are the|would)|"
    r"(?:please )?(?:don't|do not|never|stop)|is it|should i|do i|did you|have you|tell me how|show me how|"
    r"write (?:a|an|the)|comment (?:faire|puis-je))\b",
    re.IGNORECASE,
)
# A step after the job that no job does.
_MORE = re.compile(
    r"\b(?:then|afterwards|after that|and also)\b|"
    r"(?:\band|,)\s+(?:e-?mail|mail|send|post|share|upload|print|translate|write|draft|tell)\b(?! me\b)",
    re.IGNORECASE,
)


def _plain(text: str) -> str:
    return " ".join(text.replace("’", "'").split()).strip(" .!?")


def recognise(goal: str, reports: Sequence[str] = ()) -> Recipe | None:
    """Return the job that ``goal`` asks for, or ``None``.

    Args:
        goal: The request without any follow-up questions.
        reports: The names of the saved reports, which can be asked for by name.
    """
    said = _plain(goal)
    if not said or len(said) > 600 or _NOT_AN_ORDER.search(said):
        return None
    if made := re.fullmatch(
        r"(?:please )?(?:make|build|create|prepare|run|do) (?:the |my )?(.+ report)(?: now)?", said, re.I
    ):
        return Recipe("make a report", report.make, ()) if made[1].casefold() in reports else None
    for recipe in RECIPES:
        # A name of a town is told from other words by its capital letter, so only that pattern minds the case.
        if not all(re.search(p, said, 0 if p.endswith("[A-Z]") else re.IGNORECASE) for p in recipe.needs):
            continue
        rest = re.sub(recipe.covers, " ", said, flags=re.IGNORECASE) if recipe.covers else said
        return None if _MORE.search(rest) else recipe
    return None
