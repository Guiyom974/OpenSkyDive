"""Understands a sentence about alarms by its parts, for the many wordings that no pattern of a whole sentence has.

"I'd like an alarm set for this Saturday at ten", "do I have any alarms for tomorrow morning", "get rid of my 6 am
alarm" and "push my alarm back by a quarter of an hour" have three parts in any order: a word for an alarm, what to do
with it, and when. :func:`understand` finds them and :class:`openskydive.reminders.Reminders` carries them out, after
its own patterns, which are more exact, found nothing.

It is strict about what it does not know: a smoke alarm, the volume of the alarm, a condition or a second request is
none of its business.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

Does = Literal["set", "list", "cancel", "move"]

_ALARM = re.compile(
    r"\b(?:(?:wake up|reminder|morning) )?(?:alarms?(?: clocks?| times?)?|alarmes?|"
    r"reveils?(?: (?:matin|telephonique))?)\b|"
    r"\bwake up (?:calls?|alerts?)\b|\bheures? d (?:alarme|reveil)\b"
)
# "Get me up at six" has no word for an alarm and can mean nothing else.
_GET_UP = re.compile(
    r"\b(?:(?:get|wake|ring|buzz) me(?: up)?|alarm me|alert me|"
    r"i (?:want|wanna|would like|d like|need|have|ve got|gotta) (?:to )?(?:wake|get|be) up|"
    r"(?:reveille|leve|alerte|sonne)[sz]?(?: |-)moi|"
    r"je (?:veux|voudrais|dois|souhaite|vais) (?:me (?:lever|reveiller)|etre (?:reveillee?|debout)))\b"
)
_WAKING = re.compile(
    r"\b(?:what time|when) (?:am i|i am|i m|do i|will i|should i) (?:be )?(?:waking|wake|getting|get) up\b|"
    r"\b(?:a quelle heure|quand) (?:est ce que )?(?:je|vais je|dois je)(?: vais| dois)? (?:me )?(?:leve|reveille)r?\b"
)
_ANOTHER_ALARM = re.compile(
    r"\b(?:house|home|back ?door|door|smoke|fire|car|burglar|security|maison|incendie|voiture|porte|fumee|intrusion|"
    r"app|appli|application|clock app|volume|tones?|sounds?|ringtones?|settings?|setting|system|systeme|sonneries?|"
    r"reglages?|parametres?|temps d|mountain|pacific|eastern)\b"
)
# What happens under a condition, or with something else, has to be planned.
_NOT_NOW = re.compile(
    r"\b(?:unless|until|before (?!\d)|after (?!\d)|(?:minutes?|hours?|heures?) (?:before|after|avant|apres)|as soon as|"
    r"avant (?:que|le|la|l|mon|ma|ca)|apres (?:que|le|la|l|mon|ma|ca)|des que|jusqu)\b|"
    r"\b(?:and|et|then|puis) (?:open|play|send|call|tell|start|turn|ouvre|joue|envoie|appelle|lance|allume)\b"
)
_IF = re.compile(r"^(?:if|when|si|quand)\b|\b(?:if|when|si|quand) (?:my|the|it|he|she|mon|ma|le|la|il|elle)\b")

_CANCELS = re.compile(
    r"\b(?:cancel(?:led)?|delete|remove[ds]?|get rid of|turn off|switch off|turn (?=.* off$)|unset|take off|disable|"
    r"deactivate|clear|erase|stop|silence[ds]?|no longer (?:need|want)|"
    r"(?:do not|don t) (?:need|want)|"
    r"annule[rz]?|supprime[rz]?|enleve[rz]?|retire[rz]?|retrait|desactive[rz]?|eteins|eteindre|eteignez|"
    r"arrete[rz]?|efface[rz]?|deprogramme[rz]?|(?:me |se )?debarrasse[rz]?(?: moi)?|(?:n ai|ai) plus besoin)\b"
)
_MOVES = re.compile(
    r"\b(?:change|move|postpone|push|delay|shift|reschedule|bump|bring|"
    r"put (?=.* (?:back|forward|off)\b)|"
    r"make (?=(?:my|the) )|reporte[rz]?|decale[rz]?|repousse[rz]?|retarde[rz]?|avance[rz]?|deplace[rz]?|"
    r"modifie[rz]?|change[rz]?)\b"
)
_EARLIER = re.compile(r"\b(?:earlier|forward|avance[rz]?|plus tot)\b")
_LISTS = re.compile(
    r"^(?:any|next|prochaine?s?|mes|my)\b|"
    r"\b(?:what|which|when|how many|show|list|is there|are there|is (?:my|the)|are (?:my|the)|(?:do|have|did) (?:i|"
    r"you)|"
    r"i (?:have )?(?:set|got)|if (?:i|there|any)|whether|check|confirm|let me (?:see|know)|review|status|state|tell me|"
    r"read|view|display|provide|give me the|see|know|quels?|quelles?|combien|liste[rz]?|montre[rz]?|affiche[rz]?|"
    r"a quelle heure|y a t il|il y a|ai je|j ai (?:mis|regle|defini)|est ce que|est (?:il|elle)|sont elles|"
    r"verifie[rz]?|"
    r"confirme[rz]?|voir|revoir|lis|lit|lire|dis(?: |-)moi|informe[rz]?|fourni\w*|etat|parle[rz]?|connaitre|savoir)\b"
)
# Only these make a new alarm out of a sentence that also has a word of the list above.
_SURELY_SETS = re.compile(r"^(?:set|create|make|add|mets|mettre|regle[rz]?|programme[rz]?|cree[rz]?|ajoute[rz]?)\b")
# Words that say nothing about when or what for.
_FILLER = frozenset(
    "a an the my me i im m d s ve want wanna need would like could can you please to set up put place fix turn on make "
    "create add have get give arrange schedule sound ring start go off going have been is be do it that this for at "
    "new "
    "one of and let us going there right now just sure would someone kindly permanently currently all any every times "
    "time next goes active are they what did had you your wake waking "
    "un une le la les l mon ma mes moi je j ai veux voudrais voudrai souhaite aimerais besoin avoir faire fais faites "
    "fait mets mettre mettez met place en regler regle reglez reglee reglees regles programmer programme programmez "
    "programmee creer cree creez ajouter ajoute allumer allume lancer lance activer active qu que soit sonne sonner "
    "pour a de du des d il faut sur se s y et tu vous peux pouvez avez avons toutes tous tout "
    "actuelles actuellement definie definies definis defini ici est sont elle il".split()
)
_EVERYTHING = frozenset({"every", "all", "tous", "toutes"})
_BY = re.compile(r"\b(?:by|back|forward|earlier|later|de plus|plus (?:tard|tot)|de)\b")
_FROM_NOW = re.compile(r"\b((?:[\w.]+ ){1,3}(?:minutes?|mins?|hours?|heures?)) (?:from now|a partir de maintenant)\b")


@dataclass(frozen=True)
class AlarmRequest:
    """What is wanted of the alarms.

    Attributes:
        does: What to do.
        when: The words of the sentence that may say when, or which alarm.
        earlier: Whether an alarm is moved to an earlier time.
    """

    does: Does
    when: str
    earlier: bool = False


def understand(said: str) -> AlarmRequest | None:
    """Return what ``said`` wants of the alarms, or ``None`` if it is not surely about them.

    Args:
        said: The request, folded and without what people say around it.
    """
    if _WAKING.search(said):
        return AlarmRequest("list", _WAKING.sub(" ", said))
    noun = _ALARM.search(said)
    if _ANOTHER_ALARM.search(said) or _NOT_NOW.search(said) or not (noun or _GET_UP.search(said)):
        return None
    rest = _ALARM.sub(" ", _GET_UP.sub(" ", _FROM_NOW.sub(r"in \1", said)))
    if noun is None:
        return None if _IF.search(said) or _LISTS.match(said) or _never(said) else AlarmRequest("set", _bare(rest))
    if (found := _CANCELS.search(said)) and not _SURELY_SETS.match(said):
        return AlarmRequest("cancel", _bare(_CANCELS.sub(" ", rest))) if found else None
    if _MOVES.search(said) and not _SURELY_SETS.match(said):
        words = " ".join(_MOVES.sub(" ", rest).split())
        return AlarmRequest("move", _bare(_BY.sub(" ", words)), _EARLIER.search(said) is not None)
    if _LISTS.search(said) and not _SURELY_SETS.match(said):
        return AlarmRequest("list", rest)
    return None if _IF.search(said) else AlarmRequest("set", _bare(rest))


def telling(words: str) -> list[str]:
    """Return those of ``words`` that say something of their own, such as a name."""
    return [w for w in _LISTS.sub(" ", words).split() if w not in _FILLER and not w.isdigit()]


def _never(said: str) -> bool:
    """Return whether ``said`` asks not to be woken."""
    return re.search(r"\b(?:do not|don t|never|ne|pas|jamais)\b", said) is not None


def _bare(words: str) -> str:
    """Return ``words`` without filler at both ends, so that "for", "at" and names inside stay where they are."""
    left = words.split()
    while left and left[0] in _FILLER - {"at", "a", "for", "pour", *_EVERYTHING}:
        left.pop(0)
    while left and left[-1] in _FILLER - _EVERYTHING:
        left.pop()
    return " ".join(left)
