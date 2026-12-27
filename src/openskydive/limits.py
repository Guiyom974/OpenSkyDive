"""What the owner ruled out in their own words: "don't send it", "draft only", "n'achète rien" (CR27).

``Policy`` asks about a click on Send, and an owner who is used to saying yes may send what they meant to keep as a
draft. A prohibition said out loud must therefore be a rule and not only text for the planner. This module reads such
prohibitions from the owner's request, without a model, in English and French. Four kinds exist: ``send`` (mail,
messages, posts), ``buy`` (paying, ordering), ``delete`` and ``close`` (windows and apps).

The words are read in the order they were said, and the last thing said about a kind decides: "send it, actually don't
send it" rules sending out, "don't send it to Bob, send it to Anna" lifts the rule (the actions then ask as they always
did, with a question that the owner answers with a physical click). Reading too little only leaves the old questions in
place; reading too much refuses what the owner wanted, so the reading is careful:

* Each negation covers its own part of the sentence: "ne ferme pas la fenêtre" does not cover "envoie le message", and
  "delete nothing" does not cover "close the panel".
* "Don't forget to send it" and "why don't you send it" are wishes, and a reminder only neutralises its own negation.
* Quoted text is dictated text and is never read.
* Only unmistakable verbs count as a wish ("send", not the noun "mail"), and a word that is usually a noun ("the order
  number", "the email address") is not a prohibition after "don't edit".

Entry points: :func:`read` (the kinds ruled out), :func:`analyse` (the same with what was lifted, and a starting point
for a correction), :class:`Constraints` (the structured state of one task, updated one utterance at a time, with the
kinds left unresolved by a condition, an amount or competing instructions, see :func:`ambiguous_kinds`). The supported
constructions are those in ``tests/test_limits.py``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from openskydive import language
from openskydive.state import clean

KINDS = ("send", "buy", "delete", "close")


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# For every kind: the verbs that make a wish when they stand alone (strong), and the words that only count as a
# prohibition when they are used as a verb after a negation (weak), because they are often nouns ("an email").
_STRONG = {
    "send": _words(
        "send sends sending submit submits submitting publish publishes publishing "
        "envoie envoies envoyer envoyez envoyons soumets soumettre soumettez publie publier publiez"
    ),
    "buy": _words("buy buys buying pay pays paying achete achetes acheter achetez paie paies paye payes payer payez"),
    "delete": _words(
        "delete deletes deleting remove removes removing erase erases erasing discard discarding wipe wiping purge "
        "purging destroy destroying uninstall uninstalling trash supprime supprimes supprimer supprimez efface "
        "effaces effacer effacez retire retires retirer enleve enlever jette jeter vide vider"
    ),
    "close": _words(
        "close closes closing quit quits quitting exit exiting shut ferme fermes fermer fermez quitte quittes quitter"
    ),
}
_WEAK = {
    "send": _words(
        "post posts posting share shares sharing mail mails mailing email emails emailing forward forwarding tweet "
        "poste poster partage partager partagez transfere transferer"
    ),
    "buy": _words(
        "purchase purchases purchasing order orders ordering checkout book booking subscribe subscribing donate "
        "donating spend spending reserve reserving commande commander commandez reserver abonne abonner depense "
        "depenser acquerir"
    ),
    "delete": _words(
        "clear clearing empty emptying overwrite overwriting replace replacing drop dropping rid ecraser ecrase "
        "remplacer remplace"
    ),
    "close": frozenset(),
}
# French infinitives that are verbs even after "de" ("évite de commander").
_INFINITIVES = _words("commander reserver abonner depenser acquerir partager poster transferer ecraser remplacer")
# What stands before a noun, or a verb that makes the next word an object: then the weak word is not the action.
_NOUN_LEADS = _words(
    "the a an my your this that his her their our any some every each another la le les un une mon ma mes ton ta "
    "tes son sa ses ce cette ces de du des of for pour change edit modify update check open read view show use fill "
    "look see find print copy"
)

# Words that make the sentence a reminder or a suggestion instead of a prohibition.
_REMINDERS = _words("forget forgetting hesitate mind worry oublie oublies oubliez oublier hesite hesitez hesiter")
_SUGGESTION_STARTS = _words("why pourquoi")
# English negations, and the French ones that stand next to the verb.
_NEGATIONS = _words("not never without avoid avoiding no dont evite evitez eviter sans")
_NEGATING_NOUNS = _words("nothing nobody rien")
_FRENCH_NE = _words("ne n")
_FRENCH_CLOSERS = _words("pas rien jamais plus aucun aucune")
# Spoken French drops the "ne"; "plus" then means "more" ("achète plus de papier"), so it is left out.
_SPOKEN_CLOSERS = _words("pas rien jamais aucun aucune")
# The word before the "t" of "don't", "shouldn't", "can't".
_CONTRACTED = _words("don doesn shouldn mustn can won couldn wouldn")

_QUOTED = re.compile(r'"[^"]*"|\u201c[^\u201d]*\u201d|\u00ab[^\u00bb]*\u00bb')
_BREAKS = re.compile(r"[,.;:!?\n()]+|\b(?:but|then|instead|however|though|mais|puis|ensuite|sinon|sauf)\b")
_NEUTRAL = re.compile(
    r"\bpay (?:no |close |much |any )?attention\b|\bpaye?s? attention\b|\bfais attention\b|\bfaites attention\b|"
    r"\bclose (?:to|by|up|enough)\b|\b(?:very|too|quite|so) close\b"
)
# "Place the order" is buying, although "order" is also a noun.
_PLACE_ORDER = re.compile(r"\bplace (?:the |an |my |your |that )?order\b")
# "Draft only" and its relatives mean that nothing may be sent.
_DRAFT = re.compile(
    r"\b(?:draft only|only (?:a |as a |as )?draft|just (?:a |as a |as )?draft|as (?:a )?draft|"
    r"brouillon seulement|seulement (?:un |en )?brouillon|juste (?:un |en )?brouillon|"
    r"uniquement (?:un |en )?brouillon|en brouillon)\b"
    # A place counts only after a verb that puts something there: "show me the mails in Drafts" is no prohibition.
    r"|\b(?:save|put|keep|store|leave|write|type|move|enregistre\w*|garde\w*|mets|mettre|sauvegarde\w*|range\w*)\b"
    r"[^,.;]*\b(?:(?:in|to|into) (?:the )?drafts?(?: folder)?|dans (?:les |le dossier )?brouillons?)\b"
)
# "Keep it open" means that nothing may be closed.
_KEEP_OPEN = re.compile(
    r"\b(?:keep|leave)\b(?: \w+){0,6} open\b|\b(?:garde|gardez|laisse|laissez)\b(?: \w+){0,6} ouverte?s?\b"
)


class Reading(NamedTuple):
    """What a request ruled out, and what it asked for after having ruled it out."""

    denied: frozenset[str]
    lifted: frozenset[str]

    @property
    def limits(self) -> frozenset[str]:
        """The kinds that are ruled out after the last word."""
        return self.denied


def read(text: str) -> frozenset[str]:
    """Return the kinds of action that ``text``, the owner's own words, rules out."""
    return analyse(text).denied


def analyse(text: str, before: frozenset[str] = frozenset()) -> Reading:
    """Read ``text`` in the order it was said; ``before`` is what an earlier request had ruled out.

    ``lifted`` holds the kinds that were ruled out (before or in ``text``) and then asked for.
    """
    folded = language.fold(_QUOTED.sub(" ", text).casefold().replace("\u2019", "'"))
    folded = _PLACE_ORDER.sub(" buy ", _NEUTRAL.sub(" ", folded))
    state, lifted = set(before), set()

    def deny(kind: str) -> None:
        state.add(kind)
        lifted.discard(kind)

    def wish(kind: str) -> None:
        if kind in state:
            state.discard(kind)
            lifted.add(kind)

    for clause in _BREAKS.split(folded):
        if clause and clause.strip():
            _read_clause(clause, deny, wish)
    return Reading(frozenset(state), frozenset(lifted))


# How the planner is told about each kind; fixed words, never the owner's text, so a request cannot inject prompts.
_DESCRIPTIONS = {
    "send": "send, submit or publish anything",
    "buy": "buy, pay for or order anything",
    "delete": "delete or remove anything",
    "close": "close windows or apps",
}
# The owner's words quoted in a question are cut to this length: enough to recognise them on the bar.
CONDITION_CHARS = 120


@dataclass(frozen=True, slots=True)
class Constraints:
    """What the owner ruled out for one task, kept apart from the words that grant permissions (round 3, R02).

    Stripping risky words from the owner's text after a correction also strips the word a prohibition was read from,
    so the restrictions travel as this value instead. It only changes through :meth:`update`, one utterance at a time.

    Attributes:
        denied: Kinds that are refused outright.
        lifted: Kinds ruled out and later asked for: allowed again, but only with a strict question.
        unresolved: Kinds under a condition, an amount or competing instructions ("don't send it to Bob, send it to
            Anna"). Four kinds cannot express who or how much, so such an action asks strictly and quotes the words.
        conditions: For each unresolved kind, the owner's words that made it so.
        revision: How many utterances have been read into this value.
    """

    denied: frozenset[str] = frozenset()
    lifted: frozenset[str] = frozenset()
    unresolved: frozenset[str] = frozenset()
    conditions: tuple[tuple[str, str], ...] = ()
    revision: int = 0
    excluded_targets: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """Refuse a state that names an unknown kind or puts one kind in two places.

        Raises:
            ValueError: if the state is inconsistent.
        """
        if not (self.denied | self.lifted | self.unresolved) <= frozenset(KINDS):
            raise ValueError("unknown restriction kind")
        if self.denied & self.lifted or self.denied & self.unresolved or self.lifted & self.unresolved:
            raise ValueError("a restriction kind can only be in one state")

    def condition(self, kind: str) -> str:
        """Return the owner's words that left ``kind`` unresolved, or ``""``."""
        return next((words for known, words in self.conditions if known == kind), "")

    def prompt(self) -> str:
        """Describe the restrictions for the planner in fixed words, one line per kind; ``""`` when there are none."""
        lines = []
        for kind in KINDS:
            if kind in self.denied:
                lines.append(f"Never {_DESCRIPTIONS[kind]}: the owner ruled it out.")
            elif kind in self.unresolved:
                lines.append(f"Only {_DESCRIPTIONS[kind]} as the owner's condition allows; the owner confirms first.")
            elif kind in self.lifted:
                lines.append(f"You may {_DESCRIPTIONS[kind]} again, but the owner confirms first.")
        if self.excluded_targets:
            shown = ", ".join(clean(t, 60) for t in self.excluded_targets if clean(t, 60))
            if shown:
                lines.append(f"Never send or address anything to: {shown}.")
        return "\n".join(lines)

    def update(self, text: str) -> Constraints:
        """Return the restrictions after the owner said ``text``, the next thing in the order it was said.

        A kind ruled out and asked for in the same words, or said under a condition or an amount, becomes unresolved; a
        kind ruled out earlier and asked for now is lifted. A refusal always wins, and an unresolved kind stays so
        until the owner rules it out: a plain "send it" does not answer "unless it is after six".
        """
        reading = analyse(text, self.denied)
        competing = analyse(text).lifted
        fresh = (competing | ambiguous_kinds(text)) - reading.denied
        unresolved = (self.unresolved | fresh) - reading.denied
        lifted = (self.lifted | reading.lifted) - reading.denied - unresolved
        quoted = _quote(text)
        conditions = tuple(
            (kind, quoted if kind in fresh else self.condition(kind)) for kind in KINDS if kind in unresolved
        )
        excluded = _merge_excluded(self.excluded_targets, extract_excluded_targets(text))
        return Constraints(reading.denied, lifted, unresolved, conditions, self.revision + 1, excluded)

    def combined(self, other: Constraints) -> Constraints:
        """Return both restrictions together, the stricter one for each kind (round 3, R04).

        A part of a request, such as a step of a routine or a macro, may add a restriction but never lift one.
        """
        denied = self.denied | other.denied
        unresolved = (self.unresolved | other.unresolved) - denied
        lifted = (self.lifted | other.lifted) - denied - unresolved
        conditions = tuple(
            (kind, self.condition(kind) or other.condition(kind)) for kind in KINDS if kind in unresolved
        )
        excluded = _merge_excluded(self.excluded_targets, other.excluded_targets)
        return Constraints(denied, lifted, unresolved, conditions, max(self.revision, other.revision), excluded)


# Multi-recipient exclusions such as "not to Theo, Ada or Nora" / "pas à Theo, Ada ou Nora" (CR56).
_EXCLUDE_CLAUSE = re.compile(
    r"(?:"
    r"(?:not|don['’]t\s+(?:send|email|mail|cc|copy|reply|message|forward)(?:\s+(?:it|this|that|them))?|never\s+(?:send|email|mail)(?:\s+(?:it|this|that))?)\s+to\s+"
    r"|don['’]t\s+(?:cc|copy|message|email)\s+"
    r"|pas\s+[aà]\s+"
    r"|n['’]envoie(?:z)?\s+pas(?:\s+(?:le|la|les|ceci|cela|ça))?\s+[aà]\s+"
    r"|(?:except|but\s+not|without\s+(?:copying|sending\s+to|including)|sauf)\s+(?:to\s+)?"
    r")"
    r"(?P<names>[^.;!?\n]+)",
    re.IGNORECASE,
)
_EXCLUDE_STOP = re.compile(
    r"\b(?:please|thanks|thank you|merci|only|just|instead|send|email|mail|write|draft|"
    r"envoie|ecris|seulement|plutot|mais|but|then|puis)\b.*$",
    re.IGNORECASE,
)
_NON_RECIPIENT = frozenset(
    "it them him her that this anyone anybody nobody everyone all everyone else "
    "le la les lui eux personne rien tout moi toi nous vous".split()
)


def extract_excluded_targets(text: str) -> tuple[str, ...]:
    """Extract all recipient names ruled out by phrases like ``not to Theo, Ada or Nora`` (CR56)."""
    cleaned = _QUOTED.sub(" ", text)
    found: list[str] = []
    seen: set[str] = set()
    for match in _EXCLUDE_CLAUSE.finditer(cleaned):
        raw = _EXCLUDE_STOP.sub("", match["names"]).strip(" ,;:-")
        if not raw:
            continue
        # Split comma/conjunction lists: "Theo, Ada or Nora" -> ["Theo", "Ada", "Nora"].
        parts = re.split(r"\s*,\s*(?:(?:or|and|nor|ou|et|ni)\s+)?|\s+(?:or|and|nor|ou|et|ni)\s+", raw, flags=re.I)
        for part in parts:
            name = " ".join(part.strip(" ,;:-'\"").split())
            folded = language.fold(name.casefold())
            if not name or not folded or folded in _NON_RECIPIENT or len(name) > 60:
                continue
            # Require at least one letter so bare numbers/punctuation are ignored.
            if not any(ch.isalpha() for ch in name):
                continue
            if folded not in seen:
                seen.add(folded)
                found.append(name)
    return tuple(found)


def _merge_excluded(first: tuple[str, ...], second: tuple[str, ...]) -> tuple[str, ...]:
    if not second:
        return first
    seen = {language.fold(item.casefold()) for item in first}
    merged = list(first)
    for item in second:
        key = language.fold(item.casefold())
        if key not in seen:
            seen.add(key)
            merged.append(item)
    return tuple(merged)


def _quote(text: str) -> str:
    """Return ``text`` on one line, cut to :data:`CONDITION_CHARS`."""
    flat = " ".join(text.split())
    return flat if len(flat) <= CONDITION_CHARS else flat[: CONDITION_CHARS - 3].rstrip() + "..."


# Words that make a restriction depend on something the four kinds cannot express.
_CONDITIONAL = re.compile(
    r"\b(?:unless|until|except|provided that|only if|as long as|"
    r"sauf|tant que|a condition que|a moins que|uniquement si|seulement si)\b"
)
_AMOUNT = re.compile(
    r"[$\u20ac\u00a3]\s*\d|\d[\d.,]*\s*(?:[$\u20ac\u00a3]|dollars?\b|euros?\b|pounds?\b|usd\b|eur\b|gbp\b)"
)
_AMOUNT_LIMIT = re.compile(
    r"\b(?:under|over|above|below|less than|more than|at most|up to|maximum|max|"
    r"moins de|plus de|au plus|au maximum|jusqu a)\b"
)
# Spoken French drops the "ne": "envoie plus" may mean "send no more" or "send more", so it is not guessed.
_SPOKEN_PLUS = re.compile(r"\b(envoie|achete|paie|paye|supprime|efface|ferme)s? plus\b(?! de\b)")
_SPOKEN_PLUS_KINDS = {
    "envoie": "send",
    "achete": "buy",
    "paie": "buy",
    "paye": "buy",
    "supprime": "delete",
    "efface": "delete",
    "ferme": "close",
}


def ambiguous_kinds(text: str) -> frozenset[str]:
    """Return the kinds that ``text`` restricts under a condition, an amount or an unclear "plus".

    This is a conservative subset: it never allows anything, it only makes the matching actions ask strictly.
    """
    folded = language.fold(_QUOTED.sub(" ", text).casefold().replace("\u2019", "'"))
    folded = _PLACE_ORDER.sub(" buy ", _NEUTRAL.sub(" ", folded))
    tokens = set(re.findall(r"[a-z0-9_]+", folded))
    mentioned = {
        kind
        for kind in KINDS
        if tokens & (_STRONG[kind] | _WEAK[kind]) or any(_PARTICIPLES.get(token) == kind for token in tokens)
    }
    found: set[str] = set()
    if _CONDITIONAL.search(folded):
        found |= mentioned
    if "buy" in mentioned and _AMOUNT.search(folded) and _AMOUNT_LIMIT.search(folded):
        found.add("buy")
    found.update(_SPOKEN_PLUS_KINDS[verb] for verb in _SPOKEN_PLUS.findall(folded))
    return frozenset(found)


def _spans(tokens: list[str]) -> list[tuple[int, int]]:
    """Return the token ranges that a negation covers: from the word after it to the end of its part of the clause."""
    # A suggestion or a question about a state ("tell me why this window won't close") is no prohibition.
    if _SUGGESTION_STARTS & set(tokens[:4]):
        return []
    spans: list[tuple[int, int]] = []
    for index, token in enumerate(tokens):
        contracted = token in _CONTRACTED and tokens[index + 1 : index + 2] == ["t"]
        if token in _FRENCH_NE or token in _NEGATING_NOUNS:
            closer = next((j for j in range(index, len(tokens)) if tokens[j] in _FRENCH_CLOSERS), None)
            if token in _FRENCH_NE and closer is not None:
                # "ne pas fermer": the infinitive comes after the "pas".
                follows = tokens[closer + 1 : closer + 2]
                reach = (
                    closer + 2 if follows and any(follows[0] in _STRONG[k] | _WEAK[k] for k in KINDS) else closer + 1
                )
                spans.append((index, reach))
            elif token in _NEGATING_NOUNS:
                # "delete nothing": the verb just before it, not everything else in the clause.
                spans.append((max(0, index - 3), index + 1))
            continue
        if (token in _NEGATIONS or contracted) and not _REMINDERS & set(tokens[index + 1 : index + 4]):
            spans.append((index + 1, len(tokens)))
    # Spoken French drops the "ne": "envoie pas le message", "achète rien".
    for index, token in enumerate(tokens[:-1]):
        if tokens[index + 1] in _SPOKEN_CLOSERS and token not in _FRENCH_NE:
            spans.append((index, index + 1))
    return spans


def _is_verb(tokens: list[str], index: int) -> bool:
    """Return whether the weak word at ``index`` is used as a verb and not as a noun."""
    # A French infinitive ("évite de commander") is a verb after "de" as well.
    return index == 0 or tokens[index - 1] not in _NOUN_LEADS or tokens[index] in _INFINITIVES


# "No files should be deleted", "it must not be sent": the passive says what must not happen.
_PARTICIPLES = {
    **dict.fromkeys("deleted removed erased discarded wiped".split(), "delete"),
    **dict.fromkeys("sent posted published shared".split(), "send"),
    **dict.fromkeys("paid bought purchased ordered".split(), "buy"),
    "closed": "close",
}
_NOT_SIGNS = _words("no nothing none not never nobody")


def _passive(tokens: list[str]) -> list[tuple[int, str, bool]]:
    """Find passive forms: position, kind and whether a negation stands before ("should not be deleted")."""
    found = []
    for index, token in enumerate(tokens):
        if token in _PARTICIPLES and index and tokens[index - 1] in {"be", "been", "get"}:
            before = tokens[:index]
            negated = bool(_NOT_SIGNS & set(before)) or any(
                word in _CONTRACTED and before[i + 1 : i + 2] == ["t"] for i, word in enumerate(before)
            )
            found.append((index, _PARTICIPLES[token], negated))
    return found


def _read_clause(clause: str, deny: Callable[[str], None], wish: Callable[[str], None]) -> None:
    """Report, in the order of the words, what one clause rules out or asks for."""
    tokens = re.findall(r"[a-z0-9_]+", clause)
    spans = _spans(tokens)
    for index, token in enumerate(tokens):
        covered = any(start <= index < end for start, end in spans)
        for kind in KINDS:
            if token in _STRONG[kind]:
                (deny if covered else wish)(kind)
            elif token in _WEAK[kind] and covered and _is_verb(tokens, index):
                deny(kind)
    for _index, kind, negated in _passive(tokens):
        (deny if negated else wish)(kind)
    if _DRAFT.search(clause):
        deny("send")
    for found in _KEEP_OPEN.finditer(clause):
        start = len(re.findall(r"[a-z0-9_]+", clause[: found.start()]))
        if not any(first <= start < last for first, last in spans):
            deny("close")
