"""Shopping, to-do and other lists the owner keeps by voice, in English and French, without a model or an account.

"Add milk and eggs to my shopping list", "what's on my to-do list?", "take the milk off", "start a packing list". The
lists are kept in ``data/lists.json`` on this computer and never reach the web. :meth:`OwnLists.handle` takes a whole
request and returns the answer, or ``None`` if it is not surely about one of these lists: a playlist, a mailing list, a
list in a document or a second request in the same sentence is for others.

Right after such a request the next words may leave the list out: "also add butter", "take the milk off".

A list that was deleted or emptied is set aside, and "bring back my shopping list" returns it. So nothing here has to
be asked twice. :meth:`OwnLists.way_back` takes the last change back, whichever it was.

An answer to "What shall I put on it?" goes on the list only if it is no refusal and no request of its own.

"The list" without a "my" or a name may be one in the program in front. It is emptied, or loses its last item, only
right after a request about one of these lists.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

from openskydive import asides, clarity, kept_files, lookup, reminders, wishes
from openskydive.language import as_said
from openskydive.numerals import in_digits
from openskydive.paths import LISTS_PATH
from openskydive.policy import must_not_be_kept
from openskydive.state import clean
from openskydive.when import fold

log = logging.getLogger(__name__)

MAX_LISTS, MAX_ITEMS, MAX_ITEM = 40, 200, 120
MAX_WORDS = 60
# How long "which one?" waits for its answer, and how long a list stays what "add butter" is about.
_ANSWER_S = 45.0

Does = Literal["add", "remove", "show", "all", "has", "create", "clear", "delete", "restore"]

# Lists that everybody calls differently, by the name they are kept under.
SHOPPING, TO_DO = "shopping", "to do"
_KNOWN = {
    SHOPPING: "shopping|grocery|groceries|food|supermarket|courses?|commissions|epicerie|achats|supermarche",
    TO_DO: "to ?dos?|things? to do|stuff to do|tasks?|chores?|errands?|taches?|(?:choses|trucs) a faire|a faire",
}
_SHOWN = {
    SHOPPING: ("shopping list", "liste de courses"),
    TO_DO: ("to-do list", "liste de choses à faire"),
    "": ("list", "liste"),
}
# Lists that are kept somewhere else, or are a way to write.
_NOT_OURS = re.compile(
    r"\b(?:play|contacts?|friends?|mail(?:ing)?|e ?mail|distribution|recipients?|price|files?|track|channel|black|"
    r"white|block|waiting|drop ?down|bullet(?:ed)?|numbered|numerotee|lecture|diffusion|amis|prix|attente|puces|"
    r"deroulante|alarms?|reminders?|apps?|applications?|open|windows?|fenetres?|fichiers?|menu|python|html|longest|"
    r"first|same|whole|this|that|these|cette|ces)\b"
)
# "My shopping list", "the list of things to do", "shopping list"; without a "my" or "the" only a well-known one counts.
_OWN = r"(?:(?P<own>my|our|the|ma|mes|la|notre) )?"
_NAME = r"(?P<name>(?:(?!(?:my|our|the|list)\b)[a-z0-9]+ ){0,3}?)"
_LIST = (
    rf"(?:{_OWN}{_NAME}list(?: of (?P<of>(?:things|stuff)(?: i have)? to do|[a-z0-9]+))?|"
    r"(?:(?P<own2>ma|la|notre) )?(?:to ?do )?liste"
    r"(?: (?:de |des |du |d )(?P<de>(?!(?:ma|la|mes)\b)[a-z0-9]+(?: [a-z0-9]+){0,2}?))?)"
)
_NOW = (
    r"(?: (?:for )?(?:today|tomorrow|now|right now|this week|the week|"
    r"cette semaine|pour la semaine|pour aujourd hui|aujourd hui|maintenant))?"
)
_ADD = (
    r"(?:(?:add|put|write|include|stick|pop|throw|chuck|note(?: down)?|jot(?: down)?|"
    r"(?:r?ajoute|inscri[st]?|note|marque)[rz]?|inscrire|mets|mettre|mettez|ecris)(?: moi)?)"
)
_TAKE = (
    r"(?:remove|delete|erase|cancel|take(?: off)?|cross(?: off| out)?|strike|scratch|tick(?: off)?|check off|drop|"
    r"get rid of|"
    r"(?:enleve|retire|supprime|annule|raye|barre|coche|efface|ote|vire)[rz]?)"
)
_WISHES = (
    r"(?:(?:i (?:want|need|would like|d like)(?: you)? to|(?:je|j) (?:veux|voudrais|aimerais)(?: que tu)?|"
    r"j ai besoin de|je dois) )?"
)
_TO, _OFF = r"(?:to|on|onto|in|into|a|sur|dans)", r"(?:from|off|off of|out of|on|de|du|sur|dans)"

# "Everything except milk": what stays on the list.
_BUT = r"(?:except(?: for)?|but(?: not)?|apart from|other than|besides|sauf|excepte|hormis|mais pas|a part)"
_ALL_THINGS = r"(?:everything|all(?: the)?(?: items| things)?|tout)"

_ROWS: tuple[tuple[Does, str], ...] = (
    ("remove", rf"{_WISHES}{_TAKE} {_ALL_THINGS} {_OFF} {_LIST} (?P<what>{_BUT} .+)"),
    ("remove", rf"{_WISHES}(?:clear(?: out)?|empty|wipe|reset|vide[rz]?) {_LIST} (?P<what>{_BUT} .+)"),
    ("clear", rf"{_WISHES}{_TAKE} {_ALL_THINGS} {_OFF} {_LIST}"),
    ("clear", rf"{_WISHES}(?:clear(?: out)?|empty|wipe|reset|vide[rz]?) {_LIST}"),
    ("add", rf"{_WISHES}{_ADD} (?P<what>.+?) {_TO} {_LIST}{_NOW}"),
    ("add", rf"(?:(?:to|on|sur|a|dans) )?{_LIST}[ ,:]* (?:please |s il te plait )?{_ADD}[ ,:]* (?P<what>.+)"),
    ("add", rf"{_ADD} {_TO} {_LIST}[ ,:]* (?P<what>.+)"),
    ("remove", rf"{_WISHES}{_TAKE} (?P<what>.+?) {_OFF} {_LIST}"),
    ("delete", rf"{_WISHES}(?:{_TAKE}|destroy|discard|scrap|jette[rz]?|supprimes) {_LIST}"),
    ("restore", rf"(?:bring|get|put) {_LIST} back"),
    ("restore", rf"(?:(?:bring|get|put) back|restore|recover|recupere[rz]?|restaure[rz]?|remets|ressors) {_LIST}"),
    ("has", rf"(?:is|are|do i have|have i got|did i (?:put|add|write)) (?:there )?(?P<what>.+?) (?:already )?"
     rf"(?:on|in|to) {_LIST}(?: already)?"),
    ("has", r"(?:est ce qu il y a|est ce que j ai(?: mis| ajoute| note)?|y a t il|il y a) (?P<what>.+?) "
     rf"(?:sur|dans) {_LIST}"),
    ("create", rf"{_WISHES}(?:make|create|start|begin|set up)(?: me)? (?:a|an) (?:new )?"
     r"(?P<name>(?:(?!new )[a-z0-9]+ ){1,2})list(?: for me)?(?: with (?P<what>.+))?"),
    ("create", rf"{_WISHES}(?:make|create|start|begin|set up)(?: me)? (?:a|an) (?:new )?list (?:called|named|for) "
     r"(?P<name>(?!me\b)[a-z0-9]+(?: [a-z0-9]+)?)(?: with (?P<what>.+))?"),
    ("create", rf"{_WISHES}(?:cree|creer|fais|faire|commence[rz]?|demarre[rz]?|prepare[rz]?)(?: moi)? "
     r"une (?:nouvelle )?liste (?:(?:de |d )|appelee )(?P<name>[a-z0-9]+(?: (?:de |d |a )?[a-z0-9]+)?)"
     r"(?: avec (?P<what>.+))?"),
    ("create", rf"{_WISHES}(?:(?:make|create|start|begin|open)(?: me)? )?(?:a )?new list(?: for me)?|"
     rf"{_WISHES}(?:(?:cree|creer|fais|faire|commence[rz]?|ouvre)(?: moi)? )?(?:une )?nouvelle liste"),
)  # fmt: skip
_WAYS = tuple((does, re.compile(pattern)) for does, pattern in _ROWS)
# The next words after a list was used. What comes off must be on the list; what is put on needs "add", or a "too"
# together with one of the other words for it or an "and".
_SO = r"(?:(?:and|also|oh|ok|okay|no|actually|et|en fait)[ ,]+)*"
_TOO = r"(?:too|as well|also|aussi|en plus)"
_ON_IT = r"(?: (?:on|to) (?:it|there|that list|the list)| (?:dessus|sur la liste|a la liste))?"
_NEXT_OFF = re.compile(rf"{_SO}{_TAKE} (?P<what>.+?)(?: (?:off|again|{_TOO}|de la liste))*")
_NEXT_ON = tuple(
    re.compile(pattern)
    for pattern in (
        rf"{_SO}(?:add|r?ajoute[rz]?)(?: moi)?(?: {_TOO})? (?P<what>.+?){_ON_IT}(?: {_TOO})?",
        rf"{_SO}{_ADD} (?P<what>.+?){_ON_IT} {_TOO}",
    )
)
_AND_TOO = re.compile(
    rf"(?:and|et) (?!.*\b(?:you|me|us|merci)\b)(?P<what>(?:(?:some|du|de la|des) )?[a-z0-9]+(?: [a-z0-9]+)?) {_TOO}"
)
# "Add two minutes" is for a timer, "add a title" for a document, and "me too" is only talk.
_NOT_NEXT = re.compile(
    r".*\b(?:\d+|an?|one|two|few|deux|une?|quelques) (?:more )?(?:minutes?|seconds?|secondes?|hours?|heures?)\b.*|"
    r"(?:an? |the |un |une |le |la |some |des )?(?:new |nouvel(?:le)? )?(?:title|titre|slide|page|tab|onglet|row|"
    r"column|"
    r"ligne|colonne|event|evenement|note|comment|commentaire|picture|image|photo|chart|file|folder|dossier|table|"
    r"tableau|link|lien|text|texte|word|password|account|user|compte|bookmark|favori)s?\b.*|"
    r"(?:me|you|him|her|us|them|not|so|this|that|now|then|moi|toi|lui|nous|vous|eux|pas|la)\b.*|"
    r".*\b(?:to|into|onto|in|on|from|dans|sur|a) (?:the|my|this|that|le|la|les|mon|ma|mes|ce|cette)\b.*"
)
# "Add a border to the list" is about a list in a document.
_OF_A_DOCUMENT = re.compile(
    r"(?:an? |the |un |une |le |la |some |des |more )?(?:new |nouvel(?:le)? )?(?:border|check ?box|heading|header|"
    r"footer|bullet|number|numbering|level|indent|shadow|colou?r|filter|field|button|cell|bordure|case|en tete|"
    r"puce|numero|niveau|couleur|filtre|champ|bouton|cellule)(?:e?s)?\b.*"
)
_KEEPS = re.compile(rf"(?:{_ALL_THINGS} )?{_BUT} (?P<kept>.+)")
# What is said around "my lists" by somebody who wants to hear which there are.
_ALL = re.compile(r"\b(?:lists|listes)\b")
# Everything that can stand before a list that is only to be read: "read me back what else is still on my list".
_READS = frozenset(
    "what whats which s is are there there's show me us read back out tell give check open see view display let "
    "hear can could i have do got anything something everything all still left else the items item things thing "
    "names noms stuff on in from how many much of to need buy get remaining you update name a available opened sont "
    "currently moment at qu est ce que qui il y t quoi quelle quelles montre montrer affiche afficher lis lire relis "
    "relisez objets objet elements element chose quelque dis dites donne donner ouvre vois voir consulte "
    "consulter verifie verifier rappelle moi c encore reste combien "
    "choses trucs articles sur dans de d en tout ai j je l".split()
)
# "What have I put on my list" asks for it; "put it on my list" does not.
_I_PUT = re.compile(
    r"\b(?:have )?(?:i|we)(?: have| ve| did)? (?:put|add|added|write|wrote|written|noted)\b|"
    r"\b(?:j ai|on a) (?:mis|ajoute|note|ecrit)\b"
)
_AT_THE_END = re.compile(rf"(?P<before>(?:[a-z']+ )*?){_LIST}{_NOW}(?: (?:out loud|to me|again|a voix haute))?")
# The comma in "1,5 litre" parts nothing.
_COMMA = r"\s*(?:(?<!\d),|,(?!\d))\s*"
_JOINT = re.compile(rf"(?:\s+(?:and|et|plus))?{_COMMA}(?:(?:and|et|plus)\s+)?|\s+(?:and|et|plus)\s+")
# What people say while they think. "Uhu" is a glue.
_HESITATES = re.compile(r"(?:^|(?<=[\s,]))(?:u+m+|u+h+|erm+|hm+|euh+|heu+)\b[\s,]*", re.IGNORECASE)
# "I need bread" as the answer to "What shall I put on it?".
_NEEDS = re.compile(
    r"^(?:(?:i|we)(?: also| still)? (?:need|want|lack|d like|would like)(?: to buy| to get)?|"
    r"(?:we|i) (?:re|m|are|am|ran|have run) out of|there (?:is|s) no|get|buy|"
    r"il (?:me|nous|manque|faut)(?: faut| manque)?|"
    r"(?:j ai|on a|nous avons) besoin d(?:e|u|es)?|(?:il )?(?:n )?y a plus(?: de| d)?|"
    r"(?:je|on|j|nous) (?:n )?(?:veux|veut|voudrais|voudrait|aimerais|ai plus|a plus)(?: plus)?(?: de| d)?|"
    r"more|encore)"
    r"[ ,]+(?:more |some more |encore )?(?=\w)"
)
_YES = re.compile(r"^(?:(?:yes|yeah|yep|sure|ok|okay|well|oui|alors|bon|ben)[ ,]+)+(?=\w)")
_ARTICLE = re.compile(r"^(?:some|the|du|de la|de l|des|le|la|les|l) (?=\w)")
_ANY_ARTICLE = re.compile(r"^(?:some|any|the|an?|du|de la|de l|des|de|d|le|la|les|l|une?|my|mon|ma|mes) (?=\w)")
# What is kept in a mail program or a calendar.
_ELSEWHERE = re.compile(
    r"\b(?:contacts?|e ?mails?|mails?|phone|number|address|adresse|numero|reminders?|rappels?|alarms?|alarmes?|"
    r"meetings?|appointments?|reunions?|rendez vous)\b"
)
_SOMETHING = re.compile(
    r"(?:some |a |an |another |one more |new |a new )?(?:things?|items?|something(?: else| new)?|stuff|entry|"
    r"articles?|choses?|trucs?|elements?)|"
    r"(?:quelque chose|un truc|une chose|un (?:nouvel )?(?:article|element)|des (?:choses|trucs|articles))"
)
# "Never mind" is no name for a list.
_NO_NAME = re.compile(
    r"(?:never mind|nothing|none|no|nope|cancel|stop|forget it|what|who|when|where|why|how|yes|yeah|ok|"
    r"rien|non|laisse|annule|tant pis|oublie|quoi|qui|quand|ou|pourquoi|comment|combien|quel(?:le)?s?|oui)\b"
)
# What the owner says to the computer and never means as something to buy or to do. "A timer" is a thing, "set" is not.
_FOR_THE_COMPUTER = re.compile(
    r"(?:open|close|play|pause|resume|skip|rewind|mute|unmute|launch|scroll|click|tap|press|type|switch|turn|set|remind|"
    r"wake|(?:un)?lock|restart|reboot|shut|sleep|show|tell|google|search|speak|talk|say|minimi[sz]e|maximi[sz]e|refresh|"
    r"reload|undo|redo|snooze|take a (?:screen ?shot|note|picture)|(?:read|check) (?:me|my|this|that|out)|"
    r"ouvre|ferme|joue|mets (?:un|une) (?:minuteur|alarme|reveil|rappel)|reprends|passe|coupe|remets|lance|demarre|"
    r"redemarre|clique|appuie|tape|allume|eteins|reveille|rappelle|verrouille|montre|affiche|dis|parle|cherche|lis|"
    r"reduis|agrandis|actualise|annule|monte|baisse|augmente|diminue) \w"
)
# On a shopping list these are no things either; on a to-do list they are what the owner wants to do.
_SOMETHING_TO_DO = re.compile(
    r"(?:find|start|run|read|text|message|e ?mail|mail|check|look|get me|make me|give me|help|explain|calculate|record|"
    r"trouve|regarde|envoie|ecris|verifie|donne|aide|explique|calcule) \w"
)
# "Paint brushes", "tape", "colle blanche": things that are called like an action. With "the" or "my" it is an action.
_A_THING = re.compile(
    r"(?:paint|tape|tap|book|sleep|switch|press|draw|print|type|order|mail|drop|pick|fill|check|record|run|lock|set|"
    r"copy|paste|save|play|colle|lis|tape|copie|passe|imprime)"
    r"(?:$| (?!(?:the|an?|my|your|our|this|that|these|those|it|me|us|him|her|them|some|something|on|off|up|down|to|"
    r"\d+|le|la|les|l|une?|mon|ma|mes|ce|cette|ces|ca|cela|moi|du texte|tout|all|everything)\b)\w)"
)
# "Play-Doh" and "coupe-ongles", but not "ouvre-le".
_COMPOUND = re.compile(r"\W*\w+-(?!(?:moi|toi|le|la|les|lui|leur|nous|vous|en|y)\b)\w", re.IGNORECASE)
_PUTS = re.compile(
    rf"(?:please )?{_ADD} (?P<what>.+?)(?: (?:on|to|in|sur|dans) (?:it|there|that|the list|la liste)| dessus)?"
)
_MINE = frozenset({"my", "our", "mes", "nos", "toutes", "les"})
# "Add this to my list" is about the screen, and "add an item" does not say which.
_POINTS = re.compile(
    r"(?:this|that|these|those|it|them|ca|cela|ceci|ce|cet|cette|ces)\b.*|"
    r"(?:(?:an?|the|new|another|some|email|un|une|le|la|nouvel(?:le)?|quelque) )*"
    r"(?:items?|rows?|things?|something|entry|line|contact|song|objet|element|ligne|chose|article|chanson)"
)
_PLACE = re.compile(
    r"(?:the )?(?:item|number|no|entry|l article|article|le numero|numero|l element) (?P<at>\d{1,3})|"
    r"(?:the |le |la |l )?(?P<end>first|last|premier|premiere|dernier|derniere)(?: (?:one|item|thing|entry|article|"
    r"element|chose))?"
)


@dataclass(frozen=True)
class _Request:
    """What is wanted of which list."""

    does: Does
    # The name of the list as it is kept; "" for "my list" without a name.
    name: str
    what: str = ""
    french: bool = False
    # Whether the owner said "my"; "the list" may be one on the screen.
    mine: bool = False


# The lists, those that were set aside, and the name of the one used last.
type _Kept = tuple[dict[str, list[str]], dict[str, list[str]], str]


def _copy(lists: dict[str, list[str]], aside: dict[str, list[str]], last: str) -> _Kept:
    """Return the lists as they are now, whatever is done to them later."""
    return {name: [*items] for name, items in lists.items()}, {name: [*items] for name, items in aside.items()}, last


class OwnLists:
    """The lists, and the requests that read and change them."""

    def __init__(self, path: Path = LISTS_PATH) -> None:
        """Keep the lists in ``path``."""
        self._path = path
        # What to do once the owner has said which list, and until when that answer is awaited.
        self._asked: tuple[_Request, float] | None = None
        # The list of the last request, and until when the next words may be about it.
        self._subject: tuple[str, float] | None = None
        # The lists before and after the last request, if it changed them; "after" tells whether they are still so.
        self._change_made: tuple[_Kept, _Kept] | None = None
        # Whether the owner still has to hear that the file was damaged.
        self._damaged = False

    # --- the file ---

    def _load(self) -> tuple[dict[str, list[str]], dict[str, list[str]], str]:
        """Return the lists, those that were set aside, and the name of the one used last.

        A damaged file is set aside, because the owner may still want to read it.

        Raises:
            OSError: another program holds the file, which may be good all the same.
        """
        try:
            data = json.loads(kept_files.read(self._path))
            return _words(data["lists"]), _words(data.get("aside", {})), str(data.get("last", ""))
        except FileNotFoundError:
            return {}, {}, ""
        except (ValueError, KeyError, TypeError, AttributeError):
            kept_files.set_aside(self._path)
            self._damaged = True
            return {}, {}, ""

    def _save(self, lists: dict[str, list[str]], aside: dict[str, list[str]], last: str) -> None:
        body = {"version": 1, "lists": lists, "aside": aside, "last": last}
        kept_files.write(self._path, json.dumps(body, indent=2, ensure_ascii=False) + "\n")

    def names(self) -> list[str]:
        """Return the names of all lists."""
        return list(self._load()[0])

    def items(self, name: str) -> list[str]:
        """Return what is on the list ``name``, oldest first."""
        return self._load()[0].get(name, [])

    def clear(self) -> int:
        """Delete all lists for good, also those set aside, and return how many things were on them."""
        count = sum(map(len, self._load()[0].values()))
        kept_files.delete_with_copies(self._path)
        self._damaged = False
        self._asked = self._subject = self._change_made = None
        return count

    def way_back(self) -> Callable[[], bool] | None:
        """Return what takes the last request back, or ``None`` if that request changed no list.

        The function returns whether the lists are as they were; it leaves them alone if they were changed since.
        """
        if self._change_made is None:
            return None
        before, after = self._change_made

        def back() -> bool:
            try:
                lists, aside, _ = self._load()
                if (lists, aside) != after[:2]:
                    return False
                self._save(*before)
            except OSError as exc:
                log.warning("the lists cannot be put back now: %s", type(exc).__name__)
                return False
            return True

        return back

    # --- requests ---

    def handle(self, text: str) -> str | None:
        """Carry out ``text`` if it is about one of the lists and return the answer, otherwise ``None``.

        Args:
            text: The whole request as it was said or typed.
        """
        self._change_made = None
        # One word is a request only as the answer to a question: "What shall I put on it?" - "Milk".
        if not (1 if self._asked else 2) <= len(text.split()) <= MAX_WORDS:
            return None
        wanted, waiting = _understand(text), (self._asked, self._subject)
        if wanted is None and waiting == (None, None):
            return None
        try:
            answer = self._answer(text, wanted)
        except OSError as exc:
            log.warning("the lists cannot be opened now: %s", type(exc).__name__)
            self._asked, self._subject = waiting
            # Only a request that is surely about these lists is answered with that.
            ours = wanted is not None and (wanted.mine or wanted.does == "all" or wanted.name in _KNOWN)
            return _held(wanted.french) if wanted is not None and ours else None
        if answer is not None and self._damaged:
            self._damaged = False
            french = wanted.french if wanted is not None else clarity.is_french(fold(text))
            answer += (
                " Le fichier de tes listes était abîmé ; je l'ai mis de côté."
                if french
                else " The file with your lists was damaged; I set it aside."
            )
        return answer

    def _answer(self, text: str, wanted: _Request | None) -> str | None:
        """Carry out ``wanted``, or what ``text`` means as the next words after the last request."""
        lists, aside, last = self._load()
        before = _copy(lists, aside, last)
        now = time.monotonic()
        asked, self._asked = self._asked, None
        subject, self._subject = self._subject, None
        used = subject[0] if subject is not None and subject[0] in lists and now < subject[1] else None
        if wanted is None and used is not None:
            wanted = _next(text, used, lists[used])
        if asked is not None and now < asked[1]:
            if put_off := asides.put_off(text, french=asked[0].french):
                if put_off[1]:
                    self._asked, self._subject = (asked[0], now + _ANSWER_S), subject
                return put_off[0]
            if asked[0].does == "add":
                things = "" if wanted is not None else _answer_things(text, asked[0].name)
                wanted = replace(asked[0], what=things) if things else wanted
            else:
                name = _new_name(text) if asked[0].does == "create" else _one_of(lists, text)
                wanted = replace(asked[0], name=name) if name else wanted
        if wanted is None:
            return None
        if wanted.does == "all":
            return _all(lists, wanted.french)
        if not (wanted.name or wanted.mine or wanted.does == "create"):
            if used is None and _may_be_on_the_screen(wanted, lists.get(last, [])):
                return None
            last = used or last
            # Which list to empty or to delete is asked if there are several.
            wanted = wanted if wanted.does in {"clear", "delete"} else replace(wanted, name=used or "")
        name = wanted.name
        if wanted.does == "create" and not name:
            self._asked = wanted, time.monotonic() + _ANSWER_S
            return "Comment s'appelle la liste ?" if wanted.french else "What is the list called?"
        if not name and name not in lists:
            if wanted.does in {"delete", "clear"} and len(lists) > 1:
                self._asked = wanted, time.monotonic() + _ANSWER_S
                return _which(lists, wanted.french)
            if not lists and not (wanted.mine and wanted.does == "add"):
                return None
            name = last if last in lists else next(iter(lists), "")
        elif name not in lists and name not in _KNOWN and not wanted.mine and wanted.does not in {"create", "restore"}:
            return None  # "the guest list" that nobody started here is one on the screen
        if wanted.does == "restore" and name not in aside:
            return None
        answer = self._change(wanted, name, lists, aside)
        if answer is not None:
            self._subject = name, time.monotonic() + _ANSWER_S
        if (lists, aside) != before[:2]:
            self._change_made = before, _copy(lists, aside, name)
        return answer

    def _change(
        self, wanted: _Request, name: str, lists: dict[str, list[str]], aside: dict[str, list[str]]
    ) -> str | None:
        """Carry out ``wanted`` on the list ``name`` and keep the result."""
        french, called = wanted.french, _called(name, wanted.french)
        items = lists.get(name, [])
        if wanted.does == "show":
            self._save(lists, aside, name) if name in lists else None
            return _told(called, items, french)
        if wanted.does == "has":
            return _has(called, items, wanted.what, french)
        if wanted.does in {"clear", "delete"}:
            if not items and name not in lists:
                return f"Il n'y a pas de {called}." if french else f"There is no {called}."
            if items:
                aside[name] = items
            lists.pop(name, None)
            if wanted.does == "clear":
                lists[name] = []
            self._save(lists, aside, name)
            return _gone(called, wanted.does, french)
        if wanted.does == "restore":
            back = aside.pop(name)
            lists[name] = [*back, *(item for item in items if _find(back, item) is None)]
            self._save(lists, aside, name)
            return _told(called, lists[name], french)
        if wanted.does == "remove":
            return self._take_off(wanted, name, lists, aside)
        return self._put_on(wanted, name, lists, aside)

    def _put_on(
        self, wanted: _Request, name: str, lists: dict[str, list[str]], aside: dict[str, list[str]]
    ) -> str | None:
        french, called = wanted.french, _called(name, wanted.french)
        items = lists.get(name, [])
        things = _split(wanted.what, name) if wanted.what else []
        vague = _SOMETHING.fullmatch(fold(wanted.what)) is not None
        if vague and len(items) < MAX_ITEMS and (wanted.mine or name in _KNOWN):
            self._asked = replace(wanted, name=name, what=""), time.monotonic() + _ANSWER_S
            return f"Qu'est-ce que je mets sur ta {called} ?" if french else f"What shall I put on your {called}?"
        if any(_POINTS.fullmatch(fold(thing)) for thing in things):
            return None
        if name != TO_DO and any(lookup.is_something_to_do(fold(thing)) for thing in things[1:]):
            return None  # "add oranges and open Spotify"
        if any(must_not_be_kept(thing) for thing in (*things, name)):
            return (
                "Je ne garde ni mots de passe ni autres secrets."
                if french
                else "I do not keep passwords or other secrets."
            )
        new = [clean(thing, MAX_ITEM) for thing in things if _find(items, thing) is None]
        if len(items) + len(new) > MAX_ITEMS or (name not in lists and len(lists) >= MAX_LISTS):
            return f"Ta {called} est pleine." if french else f"Your {called} is full."
        lists[name] = [*items, *new]
        self._save(lists, aside, name)
        if not things:
            return f"Ta {called} est prête." if french else f"Your {called} is ready."
        if not new:
            has = _and(things, french)
            return f"Déjà sur ta {called} : {has}." if french else f"Already on your {called}: {has}."
        return (
            f"Ajouté à ta {called} : {_and(new, french)}."
            if french
            else f"Added to your {called}: {_and(new, french)}."
        )

    def _take_off(
        self, wanted: _Request, name: str, lists: dict[str, list[str]], aside: dict[str, list[str]]
    ) -> str | None:
        french, called = wanted.french, _called(name, wanted.french)
        items = lists.get(name, [])
        if keeps := _KEEPS.fullmatch(fold(wanted.what)):
            return self._leave_only(_split(as_said(wanted.what, keeps["kept"]), SHOPPING), name, lists, aside, french)
        place = _PLACE.fullmatch(in_digits(fold(wanted.what)))
        if place:
            at = int(place["at"]) - 1 if place["at"] else 0 if place["end"].startswith(("first", "prem")) else -1
            found = [items[at]] if items and at < len(items) else []
            missing = [] if found else [wanted.what]
        else:
            # "Fish and chips" can be one thing on the list.
            whole = _find(items, wanted.what)
            things = [wanted.what] if whole else _split(wanted.what, SHOPPING)
            if any(_POINTS.fullmatch(fold(thing)) for thing in things):
                return None
            found = [item for thing in things if (item := _find(items, thing)) is not None]
            missing = [thing for thing in things if _find(items, thing) is None]
        if not found:
            lost = _and(missing, french)
            return f"Il n'y a pas {lost} sur ta {called}." if french else f"There is no {lost} on your {called}."
        lists[name] = [item for item in items if item not in found]
        self._save(lists, aside, name)
        answer = (
            f"Enlevé de ta {called} : {_and(found, french)}."
            if french
            else f"Off your {called}: {_and(found, french)}."
        )
        if missing:
            lost = _and(missing, french)
            answer += f" Je n'ai pas trouvé {lost}." if french else f" I did not find {lost}."
        return answer

    def _leave_only(
        self, things: list[str], name: str, lists: dict[str, list[str]], aside: dict[str, list[str]], french: bool
    ) -> str:
        """Take everything but ``things`` off a list; if one of them is not on it, nothing is taken off."""
        items, called = lists.get(name, []), _called(name, french)
        unknown = [_without(_ANY_ARTICLE, thing) for thing in things if _find(items, thing) is None]
        if unknown or not things:
            lost = _and(unknown, french)
            if french:
                return f"Il n'y a pas {lost} sur ta {called}, donc je n'y ai pas touché."
            return f"There is no {lost} on your {called}, so I left it as it is."
        kept = {_find(items, thing) for thing in things}
        gone = [item for item in items if item not in kept]
        if not gone:
            return f"Il n'y a rien d'autre sur ta {called}." if french else f"There is nothing else on your {called}."
        lists[name], aside[name] = [item for item in items if item in kept], items
        self._save(lists, aside, name)
        return (
            f"Enlevé de ta {called} : {_and(gone, french)}." if french else f"Off your {called}: {_and(gone, french)}."
        )


def _may_be_on_the_screen(wanted: _Request, items: list[str]) -> bool:
    """Return whether "the list" of ``wanted`` is likelier one in the program in front than one of ours.

    Args:
        wanted: A request about "the list", without a name and without "my".
        items: What is on the list that was used last.
    """
    if wanted.does in {"clear", "delete"}:
        return True
    if wanted.does == "remove":
        said = fold(wanted.what)
        things = _split(wanted.what, SHOPPING)
        return bool(_PLACE.fullmatch(in_digits(said)) or _KEEPS.fullmatch(said)) or not any(
            _find(items, thing) for thing in (wanted.what, *things)
        )
    if wanted.does == "add":
        things = [fold(thing) for thing in _split(wanted.what, SHOPPING)]
        return any(_NOT_NEXT.fullmatch(thing) or _OF_A_DOCUMENT.fullmatch(thing) for thing in things)
    return False


def _held(french: bool) -> str:
    """Say that another program holds the file."""
    if french:
        return "Je ne peux pas ouvrir tes listes pour l'instant, donc rien n'a changé. Réessaie dans un instant."
    return "I cannot open your lists right now, so nothing was changed. Try again in a moment."


def _words(data: dict[str, list[str]]) -> dict[str, list[str]]:
    """Return the lists of a file with nothing but short words in them."""
    return {
        clean(str(name), MAX_ITEM): [clean(item, MAX_ITEM) for item in items if isinstance(item, str) and item.strip()]
        for name, items in data.items()
        if isinstance(items, list)
    }


def _understand(text: str) -> _Request | None:
    """Return what ``text`` wants of a list, whichever it is."""
    said = " ".join(asides.bare(text).replace(":", " : ").split())
    if _ALL.search(said):
        around = set(_ALL.sub(" ", said).split())
        asks = around & {"my", "mes", "what", "which", "all", "quelles", "toutes", "name", "nommer"}
        return _Request("all", "", french="listes" in said) if asks and around - _MINE <= _READS else None
    for does, pattern in _WAYS:
        found = pattern.fullmatch(said)
        if found is None:
            continue
        named = _named(found)
        if named is None or _names_nobodys(found, named):
            return None
        what = as_said(text, _bare_words(found.groupdict().get("what") or ""))
        if does == "has" and _READS.issuperset(fold(what).split()):
            continue  # "is there anything on my list" wants to hear it
        if does == "has" and _ELSEWHERE.search(fold(what)):
            return None
        return _Request(does, named, what, _is_french(found), _is_mine(found))
    found = _AT_THE_END.fullmatch(" ".join(_I_PUT.sub(" ", said.replace(",", "")).split()))
    if found is None or not _READS.issuperset(found["before"].split()):
        return None
    named = _named(found)
    # "The list" and "my list" alone ask for nothing.
    if named is None or not (named or found["before"]) or _names_nobodys(found, named):
        return None
    return _Request("show", named, "", _is_french(found), _is_mine(found))


def _next(text: str, name: str, items: list[str]) -> _Request | None:
    """Return what ``text`` wants of the list ``name``, which was used a moment ago and is not named again."""
    said = asides.bare(text).replace(",", " ")
    said = " ".join(said.split())
    french = clarity.is_french(fold(text))
    if (off := _NEXT_OFF.fullmatch(said)) is not None:
        what = as_said(text, off["what"])
        things = [what] if _find(items, what) else _split(what, SHOPPING)
        # Only what is on the list can come off it: "delete the file" is about a file.
        known = _PLACE.fullmatch(in_digits(fold(what))) or all(_find(items, thing) for thing in things)
        return _Request("remove", name, what, french, mine=True) if things and known else None
    # An "and" at the start is dropped as politeness elsewhere; here it is what tells "and butter too" from "me too".
    raw = " ".join(re.sub(r"[^a-z0-9 ]", " ", fold(text)).split())
    for on in (*(pattern.fullmatch(said) for pattern in _NEXT_ON), _AND_TOO.fullmatch(raw)):
        if on is None:
            continue
        what = as_said(text, on["what"])
        things = _split(what, name)
        if any(
            _NOT_NEXT.fullmatch(fold(thing)) or _ELSEWHERE.search(fold(thing)) or lookup.is_something_to_do(fold(thing))
            for thing in things
        ):
            return None
        return _Request("add", name, what, french, mine=True)
    return None


def _named(found: re.Match[str]) -> str | None:
    """Return the name that the list of a match is kept under, or ``None`` if it is no list of ours."""
    groups = found.groupdict()
    said = " ".join(next(filter(None, map(groups.get, ("name", "of", "de"))), "").replace("i have ", "").split())
    said = re.sub(r"^(?:new|nouvelle|own|little|big) ", "", said)
    for name, words in _KNOWN.items():
        if re.fullmatch(words, said):
            return name
    return None if _NOT_OURS.search(said) else said


def _names_nobodys(found: re.Match[str], name: str) -> bool:
    """Return whether a list was named without "my" or "the", and it is not one that everybody has."""
    groups = found.groupdict()
    return "own" in groups and not (groups.get("own") or groups.get("own2") or name in _KNOWN)


def _is_mine(found: re.Match[str]) -> bool:
    """Return whether the owner called it theirs; "the list" may be one on the screen."""
    groups = found.groupdict()
    return bool({groups.get("own"), groups.get("own2")} & {"my", "our", "ma", "notre"})


def _is_french(found: re.Match[str]) -> bool:
    return re.search(r"\b(?:listes?|ma|mes)\b", found.string) is not None


def _bare_words(words: str) -> str:
    return " ".join(words.replace(" : ", " ").split()).strip(" ,")


def _split(what: str, name: str) -> list[str]:
    """Return the single things in "milk, eggs and bread"; a task keeps its "and"."""
    what = _HESITATES.sub("", what)
    parts = re.split(_COMMA, what) if name == TO_DO else _JOINT.split(what)
    things = [part.strip(" ,.") for part in parts if part.strip(" ,.")]
    return things if name == TO_DO else [_without(_ARTICLE, thing) for thing in things]


def _without(article: re.Pattern[str], thing: str) -> str:
    """Return ``thing`` as it was said without an article at its start: "de l'huile" is "huile"."""
    said = fold(thing)
    rest = article.sub("", said)
    return as_said(thing, rest) if rest != said else thing


def _key(thing: str) -> str:
    """Return ``thing`` in a form in which "the Egg" and "eggs" are the same."""
    said = _ANY_ARTICLE.sub("", " ".join(re.sub(r"[^\w ]", " ", fold(thing)).split()))
    return " ".join(re.sub(r"(?<=\w{2})(?:s|x)$", "", word) for word in said.split())


def _find(items: list[str], thing: str) -> str | None:
    """Return the item that ``thing`` means: the same words, or the only one that has all of them."""
    wanted = _key(thing)
    if not wanted:
        return None
    same = next((item for item in items if _key(item) == wanted), None)
    if same is not None:
        return same
    having = [item for item in items if set(wanted.split()) <= set(_key(item).split())]
    return having[0] if len(having) == 1 else None


def _called(name: str, french: bool) -> str:
    if name in _SHOWN:
        return _SHOWN[name][french]
    return f"liste de {name}" if french else f"{name} list"


def _and(things: list[str], french: bool) -> str:
    """Return "milk, eggs and bread"."""
    joint = " et " if french else " and "
    return joint.join(filter(None, (", ".join(things[:-1]), things[-1]))) if things else ""


def _told(called: str, items: list[str], french: bool) -> str:
    if not items:
        return f"Il n'y a rien sur ta {called}." if french else f"There is nothing on your {called}."
    return f"Ta {called} : {_and(items, french)}." if french else f"Your {called}: {_and(items, french)}."


def _has(called: str, items: list[str], what: str, french: bool) -> str:
    if item := _find(items, what):
        return f"Oui, sur ta {called} : {item}." if french else f"Yes, on your {called}: {item}."
    thing = _without(_ANY_ARTICLE, what)
    return f"Non, pas sur ta {called} : {thing}." if french else f"No, not on your {called}: {thing}."


def _gone(called: str, does: Does, french: bool) -> str:
    if french:
        done = "vide" if does == "clear" else "supprimée"
        return f"Ta {called} est {done}. Dis « remets ma {called} » pour la retrouver."
    done = "empty" if does == "clear" else "deleted"
    return f'Your {called} is {done}. Say "bring back my {called}" to get it again.'


def _all(lists: dict[str, list[str]], french: bool) -> str:
    if not lists:
        if french:
            return "Tu n'as pas encore de liste. Dis par exemple « ajoute du lait à ma liste de courses »."
        return 'You have no lists yet. Say for example "add milk to my shopping list".'
    told = _and([f"{_called(name, french)} ({len(items)})" for name, items in lists.items()], french)
    return f"Tes listes : {told}." if french else f"Your lists: {told}."


def _new_name(text: str) -> str:
    """Return the name that an answer gives to a new list; nothing if it is a request or a refusal."""
    said = re.sub(
        r"^(?:the|my|a|la|ma|une?|call it|appelle la) |\b(?:lists?|liste (?:de |d )?)\b", "", asides.bare(text)
    )
    said = " ".join(re.sub(r"[^a-z0-9 ]", " ", said).split())
    if not 1 <= len(said.split()) <= 3 or _NO_NAME.match(said) or lookup.is_something_to_do(said):
        return ""
    if _NOT_OURS.search(said) or _SOMETHING_TO_DO.match(said) or _is_for_the_computer(text):
        return ""
    return next((name for name, words in _KNOWN.items() if re.fullmatch(words, said)), said)


def _is_for_the_computer(text: str) -> bool:
    """Return whether ``text`` is a request of its own, such as an alarm, and no answer to a question about a list."""
    if _FOR_THE_COMPUTER.match(asides.bare(text)) or wishes.meant(text) is not None:
        return True
    return reminders.sets_one(text, dt.datetime.now().astimezone())


def _answer_things(text: str, name: str) -> str:
    """Return what an answer puts on the list ``name``; nothing if it is a refusal or a request of its own."""
    said = " ".join(re.sub(r"[^a-z0-9,. ]", " ", asides.bare(text)).split()).strip(" ,.")
    said = _YES.sub("", said)
    if not said or _NO_NAME.match(said) or len(said.split()) > MAX_WORDS // 2:
        return ""
    if name != TO_DO and (_COMPOUND.match(text) or _A_THING.match(said)):
        return as_said(text, said)
    if _is_for_the_computer(text):
        return ""
    if name != TO_DO:
        if _SOMETHING_TO_DO.match(said) or lookup.wanted(text, lambda _name: False) is not None:
            return ""
        said = _NEEDS.sub("", said)
        if (puts := _PUTS.fullmatch(said)) is not None:
            said = puts["what"]  # "put milk on it"
        if lookup.is_something_to_do(said):
            return ""
    return as_said(text, said)


def _one_of(lists: dict[str, list[str]], text: str) -> str | None:
    """Return the list that an answer such as "the shopping one" names; more than its name is a new request."""
    said = re.sub(r"\b(?:the|my|la|ma|celle|de|d|des|one|lists?|listes?|please|s il te plait)\b", " ", fold(text))
    said = " ".join(re.sub(r"[^a-z0-9 ]", " ", said).split())
    return next((n for n in lists if n and re.fullmatch(_KNOWN.get(n, re.escape(fold(n))), said)), None)


def _which(lists: dict[str, list[str]], french: bool) -> str:
    joint = " ou " if french else " or "
    told = joint.join(_called(name, french) for name in lists)
    return f"Laquelle : {told} ?" if french else f"Which one: {told}?"
