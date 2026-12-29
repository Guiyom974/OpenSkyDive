"""Alarms, timers and reminders that need no model and no other program (CR34).

"Set a timer for ten minutes", "ten minutes for the pasta", "add two minutes", "wake me up at 7", "remind me every
Monday to send the report", "don't let me forget the bins tonight", "what are my reminders", "five more minutes", and
their French twins are understood by code. Items are kept in ``data/reminders.json``. An item only ever shows and says
its own words: it never starts anything, so a text on the list can never become an action.

Entry points: :class:`Reminders` (``handle`` for a spoken or typed command, ``due`` for what has come due,
``missed`` for what fell due while the app was closed) and :func:`apart`, which tells a timer from another request in
the same sentence. :mod:`openskydive.when` reads the times.

Timers and relative reminders ("in half an hour") end at an instant, so a change of the clock does not stretch them.
Reminders and alarms at a time of day ("at 9") use the local clock, so they move with it. An alarm rings only while
the computer is awake, and every answer that sets one says so.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from openskydive import alarm_words, asides, kept_files
from openskydive.language import as_said
from openskydive.numerals import in_digits
from openskydive.paths import DATA_DIR
from openskydive.policy import must_not_be_kept
from openskydive.ringing import RINGS_S
from openskydive.state import clean
from openskydive.when import (
    MAX_AHEAD,
    Moment,
    NotClear,
    When,
    fold,
    format_clock,
    next_time,
    read_clock,
    read_when,
    split_duration,
    spoken_day,
    spoken_duration,
    spoken_every,
    take_moment,
)

log = logging.getLogger(__name__)

REMINDERS_PATH = DATA_DIR / "reminders.json"
MAX_ITEMS = 50
MAX_TEXT = 200
SNOOZE_S = 300.0
# How long after an alert "done" and "five more minutes" still mean that alert.
ALERT_WINDOW_S = 600.0

_FRENCH = re.compile(
    r"\b(?:minuteurs?|rappelle|rappeler|dans|demain|aujourd|heures?|secondes?|annule|supprime|efface|encore|combien"
    r"|quels?|quelles?|mes|mon|rappels?|reveils?|alarmes?|reveille|reveiller|pour|les?|la|une|ajoute|rajoute|reprends"
    r"|relance|previens|dis|ce soir|penser|oublier|arrete|eteins|c est|je suis|plus tard|chaque|tous|toutes|mets|quoi"
    r"|cree|laisse|tu peux|rebours|repousse|merci|bon|fait|reste)\b"
)

# "In like twenty minutes" is in twenty minutes.
_ROUGHLY = re.compile(
    r"\b(?:like|about|roughly|approximately|maybe|genre|environ|a peu pres) (?=(?:[\w.]+ ){1,2}"
    r"(?:hours?|minutes?|mins?|seconds?|secs?|heures?|secondes?)\b)"
)
_LINK = re.compile(r"^(?:[:, ]|(?:to|de|d|that|que|qu|about|pour|for|of|a propos de)\b(?! (?:me|moi)$))+")
_LOOSE_END = re.compile(r"(?:[:, ]|\b(?:at|on|for|to|and|a|le|pour|et))+$")

_TIMER = re.compile(r"\b(?:timers?|minuteurs?)\b")
_SET_TIMER = re.compile(
    r"(?:set|start|make|create|put|begin|run|give me|i need|i want|i d like|mets|met|mettre|lance|lancer|programme|"
    r"programmer|demarre|demarrer|cree|creer|fais|il me faut|je veux|je voudrais|j ai besoin d)\b"
)
_NO_NEW_TIMER = re.compile(
    r"^(?:cancel|delete|remove|stop|clear|turn off|annule|supprime|efface|arrete|how|what|which|when|why|is|are|do|did"
    r"|does|was|quels?|quelles?|combien|pourquoi|list|show|pause|resume)\b|\b(?:ago|il y a|went off|gone off|a sonne|"
    r"rang|is up|was up)\b"
)
_NAME_NOISE = frozenset(
    "a an the my me of for in on to with un une le la les l mon ma mes de du des d pour called named appele nomme new "
    "another one two up set start make put create begin run give i need want like mets met lance fais programme moi "
    "please timer minuteur timers il faut je veux voudrais j ai besoin cree demarre mettre lancer regler programmer "
    "creer demarrer regle".split()
)
_ARTICLE = r"(?:the|my|our|a|an|some|le|la|les|l|mon|ma|mes|notre|un|une|des|du)"
_FOR_SOMETHING = re.compile(rf"(?:for|pour) {_ARTICLE} (?P<name>[a-z]+(?: [a-z]+)?)")
_START = re.compile(r"(?:(?:set|start|put|give me|mets|met|lance|compte|donne moi)(?: moi| on)?)?")
_TELL = (
    r"(?:(?:tell|warn|alert|notify|ping|beep|buzz|nudge) me|let me know|give me a shout|previens moi|previens nous|"
    r"avertis moi|dis moi|dis le moi|alerte moi|fais moi signe|bipe moi|me prevenir|me dire|m avertir)"
)
_TELL_WHEN = re.compile(rf"{_TELL} (?:when|once|as soon as|after|quand|lorsque|des que|une fois que) (?P<rest>.+)")
_IS_OVER = re.compile(
    r"(?:(?:are|is|have|has|sont|est|ont|seront|sera|se sont) )?(?:up|over|passed|gone|gone by|done|elapsed|passees?|"
    r"ecoulees?|finies?|terminees?)"
)
_IT_HAS_BEEN = re.compile(r"(?:it s been|it has been|ca fait|ca fera|on est a) ")
_TELL_IN = re.compile(rf"{_TELL} (?=(?:in|after|dans|apres|at|a|tomorrow|tonight|demain|ce soir)\b)")
_COUNT = re.compile(
    r"(?:(?:start|set|do|run|lance|fais|demarre|mets|met)(?: me| moi)? )?(?:(?:a|un|le) )?(?:count ?down|time|"
    r"compte(?: a rebours)?|"
    r"chrono(?:metre)?)(?: (?:from|of|for|de|d|pour))? (?P<rest>.+)"
)
_ANOTHER = re.compile(
    r" (?:and|et|then|puis),? (?:(?:another|a second|a third|a|one|un|une)(?: (?:one|timer|other|autre|minuteur))*|"
    r"un autre|encore un)(?= (?:for|of|de|pour|d)\b)"
)
_AND_MORE = re.compile(r"^(?:,? ?\b(?:and|then|et|puis)\b|,)")

_REMIND = re.compile(
    r"(?:remind me(?: again)?|(?:don t|do not|dont) let me forget(?: about)?|make sure (?:that )?i (?:remember|don t "
    r"forget)(?: about)?|help me (?:to )?remember|i (?:need|have|must|want) to remember|(?:(?:set|create|add|make|put|"
    r"schedule|send|give me|i need|i want)(?: me)?(?: up| in| down)? )?(?:(?:a|an|another) )?reminder"
    r"(?: (?:for me|in|up))?|"
    r"rappell?e[rz]? moi|me rappeler|"
    r"(?:fais moi|me faire) (?:rappeler|penser)(?: (?:aux?|a|d|de)\b)?|ne me laisse pas oublier|"
    r"(?:mets|met|mettre|cree|creer|ajoute|ajouter|programme|programmer|fais|note)(?: moi)? (?:un |le )?rappel|"
    r"(?:un )?rappel(?= (?:pour|a|de|d|demain|dans|tous|chaque)\b))\b ?"
)
_ASKS = re.compile(
    r"^(?:what|who|whom|whose|how|why|where|which|whether|if|when(?! \d)|ce que|ce qu|qui|comment|pourquoi|ou|quels?|"
    r"quelles?|combien|si|quand|qu est|est ce)\b"
)
# "Tomorrow at 9 remind me to email Bob" and "set a 7 am alarm" put the time first.
_TIME_FIRST = re.compile(r"^(?P<time>.+?),? (?P<ask>(?:remind me|wake me(?: up)?|rappelle moi|reveille moi)\b.*)$")
_TIME_INSIDE = re.compile(
    r"^(?:(?:set|create|make|add|put|turn on|schedule|give me|i need|i want)(?: me)?(?: up)?) (?:an?|the|my) "
    r"(?P<time>.+?) (?P<noun>alarm|reminder)\b(?P<rest>.*)$"
)
# After the noun comes when or what for; "a reminder app" and "the alarm volume" are other things.
_NOUN = re.compile(r"(?:alarms?|clock|reminder|alarme|reveil|rappel)$")
_AFTER_THE_NOUN = re.compile(
    r"^(?:$|[,:\d]|(?:at|for|on|in|to|by|about|around|of|that|every|each|tomorrow|today|tonight|this|next|called|named|"
    r"after|before|half|quarter|noon|midnight|midi|minuit|weekdays|pour|a|dans|de|d|du|des|que|vers|apres|avant|demain|"
    r"ce|cet|cette|tous|toutes|chaque|en|aujourd|le|appelee?|nommee?|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|monday|tuesday|wednesday|thursday|friday|saturday|sunday|lundi|mardi|mercredi|jeudi|vendredi|"
    r"samedi|"
    r"dimanche|sept|huit|neuf|dix|cinq|quatre)\b)"
)
_WAKE = re.compile(
    r"(?:wake me(?: up)?|get me up|i (?:need|have|want|ve got) to (?:wake|get|be) up|i need waking(?: up)?|"
    r"(?:set|create|make|add|put|schedule|give me|i need|i want|start)(?: me)?(?: up| on)? "
    r"(?:(?:an?|the|my|another|one more|new|a new) )?(?:wake up )?alarms?(?: clock)?|"
    r"(?:(?:an?|my) )?alarm(?: clock)?(?= (?:at|for|in|every|tomorrow|on|\d))|"
    r"(?:reveilles?z?|que tu me reveilles)(?: moi)|(?:que tu )?me reveill(?:er|es)|"
    r"(?:mets|met|mettre|regle|regler|programme|programmer|cree|creer|ajoute|ajouter|active|activer|lance)(?: moi)? "
    r"(?:(?:une|un|le|mon|l|ma|la|encore un|encore une|une autre|un autre|une nouvelle|un nouveau) )?"
    r"(?:alarme|reveil)|(?:(?:une|un|mon) )?(?:alarme|reveil)(?= (?:a|pour|dans|demain|tous|chaque|en semaine|\d))|"
    r"je dois (?:me lever|me reveiller|etre debout)|il faut que je me (?:leve|reveille))\b ?"
)
_CALLED = re.compile(r"^(?:called|named|labell?ed|appele|appelee|nomme|nommee|intitulee?)\s+")

_ADD_TIME = re.compile(
    r"^(?:add|extend|give|another|ajoute|rajoute|prolonge|donne|encore)\b|\b(?:more|extra|de plus|en plus|encore)\b"
)
_ADD_NOISE = frozenset(
    "add extend give another ajoute rajoute prolonge donne encore more extra de plus en to on the my it by of a au aux "
    "sur le la les timer minuteur me moi please i need want il me faut for pour".split()
)
_PAUSE = re.compile(
    r"^(?:(?:pause|hold|freeze|suspend|suspends) (?P<a>.+)|(?:put|mets|met|mettre) (?P<b>.+) (?:on pause|on hold|en "
    r"pause)|(?:mets|met|mettre) en pause (?P<c>.+))$"
)
_FOR_A_WHILE = re.compile(r" (?:for|pendant|pour|durant|during)$")
_RESUME = re.compile(
    r"^(?:resume|continue|restart|unpause|un pause|start|carry on with|reprends|relance|continue|redemarre) (?P<a>.+?)"
    r"(?: again| going)?$"
)
_SET_ANEW = re.compile(
    r"(?:change|modify|switch|adjust|modifie[rz]?|passe[rz]?|regle[rz]?) (?P<which>(?:(?:the|my|le|mon) )?"
    r"(?:[a-z]+ ){0,2}?(?:timer|minuteur)(?: (?:du|de la|de l|des|d|de|for the|pour le|pour la))?(?: [a-z]+)??) "
    r"(?:to|for|a|en|sur|pour) (?P<length>.+)"
)
_CANCEL = re.compile(
    r"^(?:cancel|delete|remove|stop|clear|turn off|switch off|get rid of|forget(?: about)?|kill|end|disable|drop|"
    r"never mind|annule|annuler|supprime|supprimer|efface|effacer|arrete|enleve|retire|desactive|eteins|coupe|vire|"
    r"oublie)\b\s*"
)
_KINDS = {
    "timer": re.compile(r"\b(?:timers?|minuteurs?)\b"),
    "alarm": re.compile(r"\b(?:alarms?(?: clocks?)?|wake up calls?|alarmes?|reveils?)\b"),
    "reminder": re.compile(r"\b(?:reminders?|rappels?)\b"),
}
_ABOUT_THEM = re.compile(
    r"(?<!me )(?<!know )\b(?:about|on|sur|concernant) (?:the |les |des )?(?:timers?|reminders?|alarms?|minuteurs?|"
    r"rappels?|"
    r"alarmes?|reveils?)$"
)
_CANCEL_FILLER = frozenset(
    "the my a an le la l les mon ma mes about on sur de du des d au aux a for at to set that this one ones ce cet "
    "cette celui celle pour named called please which all every both tous toutes them of running oh just and et "
    "deux".split()
)
_EVERYTHING = re.compile(r"\b(?:all|every|both|tous|toutes|les deux)\b")
_LIST = re.compile(
    r"^(?:what|which|list|show|read|tell|give|do i|have i|are there|is there|is (?=my|the)|are (?=my|the)|any|when|"
    r"check|see|view|display|quels?|"
    r"quelles?|liste|montre|affiche|lis|donne|j ai|est ce que j ai|ai je|il y a|a quelle heure|c est quand|quand)\b.*?"
    r"\b(?P<kind>timers?|reminders?|alarms?|minuteurs?|rappels?|alarmes?|reveils?)\b(?P<rest>.*)$"
    r"|^(?:my|mes|mon) (?P<mine>timers?|reminders?|alarms?|minuteurs?|rappels?|alarmes?|reveils?)$"
)
_LIST_REST = re.compile(
    r"^(?: (?:list|do i have|have i got|i have|i ve got|are|is|there|set|on|running|left|active|going|now|right now|"
    r"for|"
    r"today|tomorrow|tonight|this|week|coming up|up|ai je|j ai|est|sont|en cours|actifs?|actives?|prevus?|prevues?|"
    r"programmes?|programmees?|regles?|reglees?|pour|aujourd hui|demain|ce soir|que|maintenant|did i set|please|me|"
    r"at the moment|en ce moment))*$"
)
_LEFT = re.compile(
    r"^(?:(?:and )?how (?:long|much (?:time|longer))(?: (?:is|do i have|have i got|is there|there is|does it have))?"
    r"(?: (?:left|remaining|to go))(?: (?:on it|now|please))?|how much longer|(?:il (?:me )?)?(?:reste combien|reste t "
    r"il combien)(?: de temps)?|combien(?: de temps)?(?: il)? (?:me )?reste(?: t il)?|(?:il )?reste combien(?: de "
    r"temps)?|how long(?: do i have)?(?: left)?)$"
)
_LEFT_NAMED = re.compile(r"\b(?:how (?:long|much (?:time|longer))|combien)\b")

_DONE = re.compile(
    r"(?:i m |i am |it s |c est |je suis |ok |okay |all |yes |oui |alright )*(?:done|dismiss(?: it)?|ok|okay|thanks|"
    r"thank you|merci|fait|bon|good|fine|stop(?: it| that)?|enough|that s enough|shut up|be quiet|quiet|silence|got it|"
    r"i got it|up|awake|reveillee?|levee?|debout|ca suffit|ca va|tais toi|arrete(?: ca)?|(?:stop|end|kill|cancel|"
    r"turn off|switch off|arrete|eteins|coupe|dismiss|stoppe) (?:the |my |this |that |le |l |mon |la |ce |cette |cet )?"
    r"(?:alarm|timer|reminder|ringing|noise|sound|beeping|it|reveil|alarme|minuteur|rappel|sonnerie|bruit))"
    r"(?: (?:merci|thanks|thank you))?"
)
_LATER = re.compile(
    r"(?:snooze(?: it| that| the alarm)?|remind me again|not now|later|remind me later|in a (?:bit|while|minute)|"
    r"wake me (?:up )?(?:again|later)|rappelle moi(?: encore| plus tard)?|plus tard|pas maintenant|tout a l heure|"
    r"repete|repousse(?: le| l alarme| le reveil)?)"
)
_AFTER_A_WHILE = re.compile(
    r"^(?:snooze(?: it| that| the alarm)?|remind me(?: again)?|wake me(?: up)?(?: again)?|tell me again|again|give me|"
    r"let me sleep|i need|another|rappelle moi(?: encore)?|reveille moi|encore|laisse moi(?: dormir)?|donne moi|"
    r"repousse|ask me again|come back|reviens)?(?: (?:for|in|dans|de|by|pendant))? ?$"
)
_DICTATES = re.compile(r"^(?:write|type|say|tell|note|send|reply|answer|ecris|tape|dis|envoie|reponds|note|ajoute)\b")


_UNFINISHED = re.compile(
    r"\b(?:is|are|starts?|begins?|opens?|closes?|leaves?|est|sont|commence|debute|part|ferme|ouvre)$"
)
_TWO_ALARMS = re.compile(
    r" (?:and|et) (?:(?:another|one|un|une)(?: (?:one|other|autre))? )?(?:(?:at|for|a|pour) )?(?=\S+)"
)


# "Dictate: set a timer for ten minutes" and "write that the timer lasts 10 minutes" are text for a program.
_WRITES = re.compile(
    r"(?:dictate|type|write(?: down)?|say|send(?! me\b)|reply|answer|dicte[rz]?|tape[rz]?|ecri[st]|ecrivez|envoie[rz]?|"
    r"reponds?)\b"
)
# A routine or a macro may be called "tea timer"; "set a timer for my morning routine" is no request about one.
_A_ROUTINE = re.compile(
    r"(?:delete|remove|run|start|play|do|rename|stop|record|cancel|forget|supprime|efface|lance|joue|execute|fais|"
    r"renomme|arrete|annule|oublie)[rz]? (?:(?:the|my|le|la|ma|mon|l) )?(?:routine|macro)\b"
)
# What a program shows: "delete the reminder email" and "remove the alarm column" are not about our reminders.
_THING = (
    r"(?:e ?mails?|mails?|messages?|columns?|rows?|slides?|cells?|buttons?|pages?|files?|folders?|tabs?|windows?|"
    r"apps?|applications?|icons?|events?|paragraphs?|sentences?|texts?|words?|pictures?|images?|sections?|sheets?|"
    r"tables?|titles?|headings?|settings?|volume|sound|videos?|songs?|posts?|threads?|conversations?|"
    r"colonnes?|lignes?|diapos?|diapositives?|cellules?|boutons?|fichiers?|dossiers?|onglets?|fenetres?|applis?|"
    r"icones?|evenements?|paragraphes?|phrases?|textes?|mots?|tableaux?|feuilles?|titres?|courriels?|reglages?)"
)
_ANY_KIND = r"(?:timers?|reminders?|alarms?|minuteurs?|rappels?|alarmes?|reveils?)"
_THING_OF = re.compile(
    rf"\b{_ANY_KIND} {_THING}\b|\b{_THING} (?:of|about|for|with|from|de|du|des|d|pour|avec|sur) "
    rf"(?:(?:the|my|le|la|les|l|mon|mes) )?{_ANY_KIND}\b"
)
_IN_SOMETHING = re.compile(
    r"\b(?:from|in|inside|within|dans) (?:(?:the|my|this|that|our|le|la|l|mon|ma|ce|cet|cette) )?"
    r"(?!(?:list|morning|afternoon|evening|night|matin|soir|liste)\b)[a-z]+"
)
_ON_A_THING = re.compile(rf"\b(?:on|in|from|sur|dans|de|du) (?:(?:the|my|this|le|la|ma|mon|cette|ce) )?{_THING}\b")
# With one of these it is a sentence about a timer and not the wish for one.
_VERBS = frozenset(
    "is are was were be change changes changed last lasts lasted run runs ran take takes took say says said show shows "
    "shown ended ends stopped has have had can could should will would est sont etait dure durent durait dit affiche "
    "changer modifie passe a sera peut".split()
)
# "All my reminders except the dentist".
_KEEP = re.compile(
    r"\b(?:except(?: for)?|but(?: not)?|apart from|other than|besides|sauf|excepte|hormis|mais pas|a part)\b"
)

# An alarm that cannot ring is worse than none, so what it depends on is said each time.
_RINGS = "It rings even with the sound off, but only while this computer is awake."
_RINGS_FR = "Il sonne même si le son est coupé, mais seulement si l'ordinateur n'est ni éteint ni en veille."


# What is asked if something is missing, for :func:`completes`.
_ASKS_WHEN = frozenset({"When?", "Quand ?", "For what time?", "Pour quelle heure ?"})
_ASKS_HOW_LONG = frozenset({"For how long?", "Pour combien de temps ?"})
_ASKS_WHAT = frozenset({"What should I remind you of?", "De quoi dois-je te rappeler ?"})
_ABOUT_AS_LONG = re.compile(r"^(?:(?:for|pour|pendant|make it|let s say|say|disons|like|about|environ) )+")
_TALK_BEFORE_A_TIME = re.compile(r"^(?:make it|let s say|say|make that|disons|mettons|plutot|how about) ")
_AROUND_A_TIME = frozenset(
    "at a on for pour to the le la um uh maybe then it is around about please vers sharp pile peut etre exactly "
    "peut-etre alors ok yes oui s il te plait".split()
)


class RemindersError(NotClear):
    """The text cannot become a timer or reminder; the message is the answer to the person."""


class CannotOpen(RemindersError):
    """Another program holds the file; nothing was changed."""

    def __init__(self, french: bool = False) -> None:
        """Say so in French or English."""
        super().__init__(
            "Je ne peux pas ouvrir tes rappels pour l'instant, donc rien n'a changé. Réessaie dans un instant."
            if french
            else "I cannot open your reminders right now, so nothing was changed. Try again in a moment."
        )


@dataclass(frozen=True)
class Item:
    """One timer, alarm or reminder. A timer or relative reminder has ``ends`` (an instant), the others have ``at``."""

    id: str
    kind: str  # "timer", "alarm" or "reminder"
    text: str  # a timer's name, or a reminder's words
    ends: float | None = None  # seconds since 1970 (UTC)
    at: str = ""  # local date and time, "2026-12-21T17:00:00"
    told: bool = False  # the person was already told that it is due
    made: float = 0.0
    every: str = ""  # how it repeats: "024" days of the week (Monday is 0), "+3600" seconds, "" once
    rest: float | None = None  # the seconds that were left when a timer was paused
    french: bool = False  # it was set in French, and is told in French

    def left(self, now: dt.datetime) -> float:
        """Return the seconds until it is due; zero or negative once it is."""
        if self.rest is not None:
            return self.rest
        if self.ends is not None:
            return self.ends - now.timestamp()
        return (dt.datetime.fromisoformat(self.at) - now.replace(tzinfo=None)).total_seconds()

    def after(self, now: dt.datetime) -> Item | None:
        """Return the item for the next time it is due after ``now``; ``None`` if it does not repeat."""
        if not self.every:
            return None
        if self.every.startswith("+"):
            step, ends = int(self.every[1:]), self.ends or now.timestamp()
            behind = max(0.0, now.timestamp() - ends)
            return replace(self, ends=ends + step * (behind // step + 1), told=False)
        moment = next_time(dt.datetime.fromisoformat(self.at), self.every, now)
        return replace(self, at=moment.isoformat(timespec="seconds"), told=False)

    @property
    def called(self) -> str:
        """Return its words, or "timer" or "alarm" if it has none."""
        return self.text or self.kind

    def alert(self, now: dt.datetime) -> tuple[str, str]:
        """Return what to say when it is due, and how it can be answered, in the language it was set in."""
        named = f" {self.text}" if self.text else ""
        answers = "Dis « c'est bon » ou « encore cinq minutes »" if self.french else 'Say "done" or "five more minutes"'
        if self.kind == "reminder":
            return f"{'Rappel :' if self.french else 'Reminder:'}{named}", answers
        if self.kind == "timer":
            if self.french:
                return f"Le minuteur{named} est terminé", answers
            return f"The{named} timer is up" if named else "Your timer is up", answers
        clock = format_clock(now, self.french)
        return f"Il est {clock}.{named}" if self.french else f"It is {clock}.{named}", answers


def _new(kind: str, text: str, moment: Moment, now: dt.datetime, french: bool) -> Item:
    at = moment.at.isoformat(timespec="seconds") if moment.at else ""
    made = now.timestamp()
    new_id = uuid.uuid4().hex[:8]
    return Item(new_id, kind, text, ends=moment.ends, at=at, made=made, every=moment.every, french=french)


def _request(text: str) -> tuple[str, bool]:
    """Return ``text`` folded and without what people say around a request, and whether it is French."""
    # Looked up with the accents: "thé" is no "the".
    english = re.search(r"\b(?:remind|wake|the|my|set|timer|what)\b", text.casefold())
    french = bool(_FRENCH.search(fold(text))) and not english
    return _ROUGHLY.sub("", asides.bare(text)), french


def apart(text: str, now: dt.datetime) -> tuple[str, str] | None:
    """Tell a timer, alarm or reminder from another request in one sentence.

    "Open Spotify and set a timer for 10 minutes" is two requests; "remind me to buy bread and call Anna" is one.

    Returns:
        The words of the timer and the words of the other request, or ``None`` if it is one request.
    """
    if _understood(text, now):
        return None
    for joint in re.finditer(
        r"(?:\s*[,;.]\s*|\s+)(?:and then|and also|and|then|also|et puis|et ensuite|et|puis|ensuite)\s+",
        text,
        re.IGNORECASE,
    ):
        first, second = text[: joint.start()].strip(), text[joint.end() :].strip()
        if not first or len(second.split()) < 2:
            continue
        mine_first, mine_second = _understood(first, now), _understood(second, now)
        if mine_second and not mine_first and not _DICTATES.match(_request(first)[0]) and not _is_opener(first):
            return second, first
        # Words after a reminder belong to it. Words after a timer do too if they are only another length of time.
        if mine_first in {"timer", "alarm"} and not _whole_duration(fold(second)):
            return first, second
    return None


def _is_opener(text: str) -> bool:
    said, _ = _request(text)
    return bool(_REMIND.match(said) or _WAKE.match(said))


def sets_one(text: str, now: dt.datetime) -> bool:
    """Return whether ``text`` would set a timer, an alarm or a reminder; nothing is kept."""
    return bool(_understood(text, now)) or alarm_words.understand(_request(text)[0]) is not None


def _understood(text: str, now: dt.datetime) -> str:
    """Return the kind of the item that ``text`` would make, or an empty text; nothing is kept."""
    said, french = _request(text)
    try:
        made = _make(said, text, now, french)
    except NotClear:
        return ""
    return made[0][0].kind if made else ""


def completes(question: str, words: str, now: dt.datetime) -> bool:
    """Return whether ``words`` can only be the answer to ``question``, which :meth:`Reminders.handle` asked.

    "Shut down in an hour" has a time in it, but it is a request of its own and no answer to "When?".

    Args:
        question: What was asked.
        words: What the owner said next.
        now: The time now, with its zone.
    """
    said, french = _request(words)
    if question in _ASKS_WHAT:
        return bool(said)
    if question in _ASKS_HOW_LONG:
        return _whole_duration(_ABOUT_AS_LONG.sub("", said)) is not None
    if question in _ASKS_WHEN:
        return _only_says_when(said, now, french)
    # "Which one: the alarm at 7 am or the alarm at 8 am?"
    offered = set(in_digits(fold(question)).split()) | _CANCEL_FILLER
    return bool(said) and set(in_digits(said).split()) <= {word.strip(",:") for word in offered}


def _only_says_when(said: str, now: dt.datetime, french: bool) -> bool:
    """Return whether nothing is left of ``said`` without its time, not even one that has passed."""
    said = _TALK_BEFORE_A_TIME.sub("", said)
    for alarm in (False, True):
        try:
            _, left = take_moment(said, now, french, alarm=alarm)
        except NotClear as exc:
            if str(exc) in _ASKS_WHEN:
                continue
            return True  # "today at 3" in the evening: the answer says what is wrong with it
        if set(left.split()) <= _AROUND_A_TIME:
            return True
    return False


def _whole_duration(said: str) -> float | None:
    """Return the seconds if ``said`` is a length of time and nothing else."""
    split = split_duration(said)
    return split[1] if split and not split[0] and not split[2] else None


def _make(said: str, text: str, now: dt.datetime, french: bool) -> list[tuple[Item, str]]:
    """Return the new items that ``said`` asks for, each with its answer; an empty list if it asks for none.

    Args:
        said: The request, folded and without what stands around it.
        text: The same request as it was said, for the capitals and accents of a reminder's words.
        now: The time now, with its zone.
        french: Whether to answer in French.

    Raises:
        NotClear: it asks for one, but something is missing or impossible.
    """
    if _WRITES.match(said) or _A_ROUTINE.match(said):
        return []
    if both := _ANOTHER.search(said):
        made = _make(said[: both.start()], text, now, french)
        if made and made[0][0].kind == "timer":
            return [*made, *_make(f"set a timer {said[both.end() :].strip()}", text, now, french)]
    if (opener := _WAKE.match(said)) and (both := _TWO_ALARMS.search(said)):
        second = said[both.end() :]
        if read_clock(f"at {second}") and len(second.split()) <= 3:
            return [
                *_make(said[: both.start()], text, now, french),
                *_make(f"{opener[0].strip()} {'a' if french else 'at'} {second}", text, now, french),
            ]
    if (inside := _TIME_INSIDE.match(said)) and read_clock(f"at {inside['time']}"):
        said = f"set {inside['noun']} for {inside['time']}{inside['rest']}"
    elif (first := _TIME_FIRST.match(said)) and _is_time(first["time"], now, french):
        said = f"{first['ask']} {first['time']}"
    for maker in (_make_alarm, _make_timer, _make_reminder):
        if (one := maker(said, text, now, french)) is not None:
            return [one]
    return []


def _is_time(words: str, now: dt.datetime, french: bool) -> bool:
    """Return whether ``words`` say when, and nothing else."""
    try:
        return not take_moment(words, now, french)[1]
    except NotClear:
        return False


def _make_alarm(said: str, text: str, now: dt.datetime, french: bool) -> tuple[Item, str] | None:
    found = _WAKE.match(said)
    if not found or not _goes_on(found, rest := said[found.end() :]):
        return None
    moment, left = take_moment(rest, now, french, alarm=True)
    left = _LOOSE_END.sub("", _CALLED.sub("", _LINK.sub("", left)))
    if _AND_MORE.match(left):
        return None
    name = _kept_words(text, left, french)
    item = _new("alarm", name, moment, now, french)
    what = f"{' ' if french else ''}: {name}" if name else ""
    if french:
        spoken = f" pour {moment.spoken}" if moment.at and not moment.every else f" : {moment.spoken}"
        return item, f"Réveil réglé{spoken}{what}. {_RINGS_FR}"
    spoken = f" for {moment.spoken.removeprefix('on ')}" if moment.at and not moment.every else f": {moment.spoken}"
    return item, f"Alarm set{spoken}{what}. {_RINGS}"


def _goes_on(found: re.Match[str], rest: str) -> bool:
    """Return whether ``rest`` can follow "remind me", "wake me up" or "set an alarm"."""
    if _ASKS.match(rest):
        return False  # "remind me what the capital of Peru is"
    return not _NOUN.search(found[0].strip()) or bool(_AFTER_THE_NOUN.match(rest))


def _make_timer(said: str, text: str, now: dt.datetime, french: bool) -> tuple[Item, str] | None:
    name, total = "", None
    if found := _TIMER.search(said):
        if _NO_NEW_TIMER.search(said):
            return None
        before, after = said[: found.start()], said[found.end() :]
        called = re.search(r"\b(?:called|named|appele|nomme)\s+(.+)$", after)
        if called:
            after = after[: called.start()]
        split, first = split_duration(after), split_duration(before)
        if split is None and first is None:
            # "open the timer app" is not a request for a timer; "set a timer" is one without a length.
            if (_SET_TIMER.match(said) or said in {"timer", "minuteur"}) and not after.strip(" ,"):
                raise RemindersError("Pour combien de temps ?" if french else "For how long?")
            return None
        total = split[1] if split else first[1] if first else 0.0
        rest = split[2] if split else after.strip()
        if _AND_MORE.match(rest):
            return None  # more than a timer: see :func:`apart`
        words = f"{first[0]} {first[2]}" if first else before
        if split:
            words += f" {split[0]}"
        if re.search(r"\b(?:and|then|et|puis)\b|,", words):
            return None
        purpose = _FOR_SOMETHING.fullmatch(rest)
        if rest and not purpose and _LINK.match(rest):
            # "Set a timer for ten minutes to check the oven" says what to be told then.
            return _reminder(Moment(_in(total, french), ends=now.timestamp() + total), rest, text, now, french)
        around = [w for w in words.split() if w not in _NAME_NOISE]
        if not _VERBS.isdisjoint(around) or _ON_A_THING.search(words) or _ON_A_THING.search(rest):
            return None  # "the exam timer is 2 hours long"
        kept = [*around, *(w for w in (called[1].split() if called else []) if w not in _NAME_NOISE)]
        if purpose:
            kept.append(purpose["name"])
        if len(kept) > 4:
            return None  # a sentence that only mentions a timer
        name = clean(" ".join(kept), 40)
    elif found := _TELL_WHEN.fullmatch(said):
        been = _IT_HAS_BEEN.match(found["rest"])
        split = split_duration(found["rest"][been.end() if been else 0 :])
        if split is None or split[0] or not (_IS_OVER.fullmatch(split[2]) or (been and not split[2])):
            return None
        total = split[1]
    elif found := _TELL_IN.match(said):
        total = _whole_duration(re.sub(r"^(?:in|after|dans|apres) ", "", said[found.end() :]))
    elif found := _COUNT.fullmatch(said):
        total = _whole_duration(found["rest"])
    elif (
        (split := split_duration(said)) and _START.fullmatch(split[0]) and (found := _FOR_SOMETHING.fullmatch(split[2]))
    ):
        name, total = found["name"], split[1]
    if total is None:
        return None
    if total > MAX_AHEAD.total_seconds():
        raise RemindersError("C'est trop long pour un minuteur." if french else "That is too long for a timer.")
    name = _kept_words(text, name, french).casefold()
    item = _new("timer", name, Moment("", ends=now.timestamp() + total), now, french)
    spoken = spoken_duration(total, french)
    if french:
        return item, f"Minuteur{' ' + name if name else ''} : {spoken}."
    return item, f"{name.title() + ' timer' if name else 'Timer'} set for {spoken}."


def _in(seconds: float, french: bool) -> str:
    return f"{'dans' if french else 'in'} {spoken_duration(seconds, french)}"


def _make_reminder(said: str, text: str, now: dt.datetime, french: bool) -> tuple[Item, str] | None:
    tells = _TELL_IN.match(said)
    found = _REMIND.match(said) or tells
    if not found:
        return None
    rest = said[found.end() :]
    if not _goes_on(found, rest):
        return None
    try:
        moment, left = take_moment(rest, now, french)
    except NotClear:
        if tells:
            return None  # "tell me at what time the shop closes"
        raise
    if tells and not _LINK.match(left):
        return None
    return _reminder(moment, left, text, now, french, rest=rest)


def _reminder(
    moment: Moment, left: str, text: str, now: dt.datetime, french: bool, *, rest: str = ""
) -> tuple[Item, str]:
    """Return a reminder and its answer; ``left`` are its words, ``rest`` the same words with the time in them."""
    words = _LOOSE_END.sub("", _LINK.sub("", left)).strip()
    if _UNFINISHED.search(words) and rest:
        # "The meeting is at 4": the time belongs to the words too.
        words = _LINK.sub("", rest)
    if not words:
        raise RemindersError("De quoi dois-je te rappeler ?" if french else "What should I remind you of?")
    shown = _kept_words(text, words, french)
    item = _new("reminder", shown, moment, now, french)
    if french:
        return item, f"Je te le rappellerai {moment.spoken} : {shown}."
    return item, f"I will remind you {moment.spoken}: {shown}."


def _kept_words(text: str, folded_words: str, french: bool) -> str:
    """Return the words of an item as they were said, with capitals and accents, if they can be found again."""
    kept = as_said(text, folded_words)
    # A key is only known by its capitals and signs, which are gone from the folded words.
    if must_not_be_kept(folded_words) or must_not_be_kept(kept):
        raise RemindersError(
            "Je ne garde pas de mots de passe ni de secrets." if french else "I do not keep passwords or secrets."
        )
    return clean(kept, MAX_TEXT)


def _label(item: Item, french: bool) -> str:
    """Name an item: "the pasta timer", "the alarm at 7 am", "call Anna"."""
    if item.kind == "reminder":
        return item.text
    if item.kind == "timer":
        if french:
            return f"minuteur {item.text}".strip()
        return f"{item.text} timer".strip()
    name = f" {item.text}" if item.text else ""
    if not item.at:
        return f"réveil{name}" if french else f"alarm{name}"
    clock = format_clock(dt.datetime.fromisoformat(item.at), french)
    return f"réveil{name} à {clock}" if french else f"alarm{name} at {clock}"


class Reminders:
    """The list of timers and reminders, and the commands that change it."""

    def __init__(self, path: Path = REMINDERS_PATH) -> None:
        """Keep the items in ``path``."""
        self._path = path
        self.damaged = False
        # Whether the file could not be opened at the last look: then nothing may be written over it.
        self._held = False
        self._cache_stat: tuple[int, int] | None = None
        self._cache_items: list[Item] = []
        # The items before and after the last command, if it changed them.
        self._change_made: tuple[list[Item], list[Item]] | None = None

    # --- the file ---

    def load(self) -> list[Item]:
        """Return the items. A damaged file is set aside and reported once through :attr:`damaged`.

        A file that another program holds is not damaged: what was read before still counts, and nothing is written
        until it can be read again.
        """
        self._held = False
        try:
            st = self._path.stat()
            stat_key = (st.st_mtime_ns, st.st_size)
            if self._cache_stat == stat_key:
                return list(self._cache_items)
            text = kept_files.read(self._path)
        except FileNotFoundError:
            self._remember(None, [])
            return []
        except OSError as exc:
            log.warning("the reminders cannot be opened now: %s", type(exc).__name__)
            self._held = True
            return list(self._cache_items)
        except ValueError:
            text = ""
        try:
            items = [Item(**entry) for entry in json.loads(text)["items"]]
        except (ValueError, KeyError, TypeError):
            return self._put_aside()
        self._remember(stat_key, items)
        return items

    def _put_aside(self) -> list[Item]:
        """Set the damaged file aside and start with an empty list."""
        try:
            kept_files.set_aside(self._path)
        except OSError as exc:
            log.warning("the reminders file cannot be set aside: %s", type(exc).__name__)
            self._held = True
            return list(self._cache_items)
        self._remember(None, [])
        self.damaged = True
        return []

    def _remember(self, stat_key: tuple[int, int] | None, items: list[Item]) -> None:
        self._cache_stat, self._cache_items = stat_key, list(items)

    def _check_open(self, french: bool) -> None:
        """Raise :class:`CannotOpen` if it is not known what is set: "you have no reminders" would be a guess."""
        if self._held and self._cache_stat is None:
            raise CannotOpen(french)

    def _save(self, items: list[Item]) -> None:
        """Write ``items``; raises :class:`CannotOpen` if the file is held by another program."""
        if self._held:
            raise CannotOpen
        body = {"version": 1, "items": [asdict(item) for item in items]}
        try:
            kept_files.write(self._path, json.dumps(body, indent=2, ensure_ascii=False) + "\n")
        except OSError as exc:
            log.warning("the reminders cannot be written now: %s", type(exc).__name__)
            raise CannotOpen from exc
        try:
            st = self._path.stat()
            self._remember((st.st_mtime_ns, st.st_size), items)
        except OSError:
            self._remember(None, [])

    def _add(self, item: Item) -> None:
        items = self.load()
        if len(items) >= MAX_ITEMS:
            raise RemindersError("The list is full (50 items). Cancel one first.")
        self._save([*items, item])

    def clear(self) -> int:
        """Delete everything and return how many items were removed (used by "wipe my data")."""
        count = len(self.load())
        kept_files.delete_with_copies(self._path)
        self._remember(None, [])
        self._change_made = None
        return count

    def way_back(self) -> Callable[[dt.datetime], bool] | None:
        """Return what takes the last command back, or ``None`` if that command changed nothing.

        The function takes the time now and returns whether anything was put back. What was told, or would have been
        due since, does not come back, and what was changed again stays as it is.
        """
        if self._change_made is None:
            return None
        before, after = self._change_made
        was, became = {i.id: i for i in before}, {i.id: i for i in after}

        def back(now: dt.datetime) -> bool:
            items = self.load()
            added = {i.id for i in items if i.id in became and i.id not in was}
            changed = {i.id: was[i.id] for i in items if i.id in was and became.get(i.id) == i != was[i.id]}
            gone = [i for i in before if i.id not in became and not i.told and (i.every or i.left(now) > 0)]
            if not (added or changed or gone):
                return False
            try:
                self._save([*(changed.get(i.id, i) for i in items if i.id not in added), *gone])
            except CannotOpen:
                return False
            return True

        return back

    # --- what is due ---

    def has_due(self, now: dt.datetime) -> bool:
        """Return whether any untold item is due at ``now`` using the stat-validated cache (CR54)."""
        return any(not i.told and i.left(now) <= 0 for i in self.load())

    def to_ring(self, now: dt.datetime, since: dt.datetime) -> list[Item]:
        """Return the alarms and timers that came due after ``since`` and were not told yet; nothing changes."""
        return [i for i in self.load() if not i.told and i.kind in RINGS_S and i.left(now) <= 0 < i.left(since)]

    def due(self, now: dt.datetime) -> list[Item]:
        """Return the items that are due and were not told yet, and mark them told.

        What repeats stays on the list for its next time; the alert is a copy, which "done" can remove alone. If the
        file cannot be written now, nothing is returned, because it would be told again and again: the next look does.
        """
        items = self.load()
        late = [i for i in items if not i.told and i.left(now) <= 0]
        if not late:
            return []
        alerts = [replace(i, id=f"{i.id}+", every="", told=True) if i.every else replace(i, told=True) for i in late]
        gone = {i.id for i in late} | {i.id for i in alerts}
        again = [later for i in late if (later := i.after(now)) is not None]
        try:
            self._save([*(i for i in items if i.id not in gone), *again, *alerts])
        except CannotOpen:
            return []
        return alerts

    def forget(self, item_id: str) -> None:
        """Remove one item once it was shown."""
        self._save([i for i in self.load() if i.id != item_id])

    def missed(self, now: dt.datetime) -> list[Item]:
        """Return the items that fell due while the app was closed (called once at start).

        They leave the list, except for what repeats, which goes on with its next time. What repeats within the day
        ("every hour") is not reported: nobody needs to hear of the hours the computer was off. If the file cannot be
        written now, they stay on it and :meth:`due` tells them.
        """
        items = self.load()
        late = [i for i in items if i.left(now) <= 0]
        if late:
            ids = {i.id for i in late}
            again = [later for i in late if (later := i.after(now)) is not None]
            try:
                self._save([*(i for i in items if i.id not in ids), *again])
            except CannotOpen:
                return []
        return [i for i in late if not i.every.startswith("+")]

    # --- commands ---

    def handle(self, text: str, now: dt.datetime, *, alerting: Item | None = None) -> str | None:
        """Carry out a command about alarms, timers or reminders and return the answer; ``None`` if it is none.

        ``alerting`` is the item that was shown a moment ago, which "done" and "five more minutes" refer to.
        """
        before = self.load()
        answer = self._handle(text, now, alerting)
        # "I'm boiling eggs, set a timer for 7 minutes": the request without what is said around it.
        answer = answer or asides.core(text, lambda request: self._handle(request, now, None))
        answer = answer or self._by_parts(text, now)
        after = self.load()
        self._change_made = (before, after) if after != before else None
        return answer

    def _handle(self, text: str, now: dt.datetime, alerting: Item | None) -> str | None:
        said, french = _request(text)
        if not said:
            return None
        try:
            if alerting is not None and (answer := self._answer_alert(said, now, french, alerting)) is not None:
                return answer
            for handler in (self._pause, self._add_time, self._set_anew, self._cancel, self._list):
                if (answer := handler(said, now, french)) is not None:
                    return answer
            made = _make(said, text, now, french)
            for item, _ in made:
                self._add(item)
        except CannotOpen:
            return str(CannotOpen(french))
        except NotClear as exc:
            return str(exc)
        return " ".join(answer for _, answer in made) or None

    def _by_parts(self, text: str, now: dt.datetime) -> str | None:
        """Carry out a request about alarms in other words, "I'd like to be up at six"; ``None`` if in doubt."""
        said, french = _request(text)
        wanted = None if _WRITES.match(said) or _A_ROUTINE.match(said) else alarm_words.understand(said)
        if wanted is None:
            return None
        try:
            if wanted.does == "set":
                return self._set_alarm(wanted.when, text, now, french)
            when, rest = read_when(wanted.when, now, french)
            alarms = self._waiting("alarm", now)
            self._check_open(french)
            if wanted.does == "move":
                return self._move(wanted, alarms, now, french)
            if (left := alarm_words.telling(rest)) and not _named(alarms, " ".join(left)):
                return None  # it says something else, too
            if wanted.does == "cancel":
                return self._cancel(f"cancel alarm {wanted.when}", now, french)
            return _told("alarm", _named(alarms, " ".join(left)) or alarms, when, now, french)
        except CannotOpen:
            return str(CannotOpen(french))
        except NotClear as exc:
            return str(exc)

    def _set_alarm(self, words: str, text: str, now: dt.datetime, french: bool) -> str | None:
        """Set the alarm that ``words`` give the time of; ``None`` if they say more than that."""
        try:
            moment, left = take_moment(words, now, french, alarm=True)
        except NotClear:
            if alarm_words.telling(words):
                return None
            raise
        purpose = _LINK.match(left)
        if not purpose and alarm_words.telling(left):
            return None
        name = _LOOSE_END.sub("", _LINK.sub("", left)) if alarm_words.telling(left) else ""
        made = _make_alarm(f"set an alarm {_for_this(words, name)}", text, now, french)
        if made is None or not moment:
            return None
        self._add(made[0])
        return made[1]

    def _move(self, wanted: alarm_words.AlarmRequest, alarms: list[Item], now: dt.datetime, french: bool) -> str | None:
        """Move an alarm to another time or by a length of time; ask which one if there are several."""
        length, target = split_duration(wanted.when), When()
        if length and re.search(r"(?:^| )(?:to|for|a|pour|sur)$", length[0]):
            length = None  # "pour 8 heures" is a time of day in French
        words = f"{length[0]} {length[2]}" if length else wanted.when
        if length is None:
            # "My 7 am alarm to 8 am" and "de 7 h à 8 h" have two times: which one it is, and when it is to be.
            old, new = _old_and_new(words)
            target, more = read_when(new, now, french)
            words = f"{old} {more}"
        which, rest = read_when(words, now, french)
        if alarm_words.telling(rest):
            return None
        chosen = [i for i in alarms if which.fits(_moment_of(i, now), i.every)]
        if not chosen:
            return _told("alarm", [], which, now, french)
        if len(chosen) > 1:
            raise RemindersError(_which(chosen, french))
        if length is None and target.clock is None:
            raise RemindersError("Pour quelle heure ?" if french else "For what time?")
        before = _moment_of(chosen[0], now)
        if length is not None:
            after = before + dt.timedelta(seconds=-length[1] if wanted.earlier else length[1])
        else:
            hour, minute, settled = target.clock or (0, 0, True)
            if not settled and hour < 12 <= before.hour:
                hour += 12
            after = dt.datetime.combine(target.day or before.date(), dt.time(hour, minute))
        local = now.replace(tzinfo=None)
        if after <= local and target.day is None and length is None:
            after += dt.timedelta(days=1)
        if after <= local:
            raise RemindersError("Cette heure est déjà passée." if french else "That time has already passed.")
        self._change(replace(chosen[0], at=after.isoformat(timespec="seconds"), ends=None))
        day, clock = spoken_day(after.date(), now.date(), french), format_clock(after, french)
        if chosen[0].every:
            day = spoken_every(chosen[0].every, french)
        return f"Réveil déplacé : {day} à {clock}." if french else f"Alarm moved to {day} at {clock}."

    def _answer_alert(self, said: str, now: dt.datetime, french: bool, alerting: Item) -> str | None:
        """Understand "done" and "five more minutes" said right after an alert."""
        if _DONE.fullmatch(said):
            self.forget(alerting.id)
            return "D'accord." if french else "Okay."
        seconds = SNOOZE_S if _LATER.fullmatch(said) else None
        if seconds is None and (split := split_duration(re.sub(r"\b(?:more|de plus|encore)\b", " ", said))):
            before, length, after = split
            if length <= 3600 and not after and _AFTER_A_WHILE.match(before):
                seconds = length
        if seconds is None:
            return None
        self.forget(alerting.id)
        self._add(replace(alerting, id=uuid.uuid4().hex[:8], ends=now.timestamp() + seconds, at="", told=False))
        spoken = spoken_duration(seconds, french)
        return f"D'accord, encore {spoken}." if french else f"Okay, {spoken} more."

    def _waiting(self, kind: str, now: dt.datetime) -> list[Item]:
        """Return the items of ``kind`` that were not told yet, the next one first."""
        return sorted((i for i in self.load() if i.kind == kind and not i.told), key=lambda i: i.left(now))

    def _one_timer(self, words: str, now: dt.datetime, french: bool, *, paused: bool | None = None) -> Item | None:
        """Return the running timer that ``words`` name, or the only one; ask if it could be several."""
        timers = [i for i in self._waiting("timer", now) if paused is None or (i.rest is not None) == paused]
        wanted = {w for w in words.split() if w not in _ADD_NOISE and w not in {"one", "celui", "running"}}
        if wanted:
            timers = [i for i in timers if wanted <= set(fold(i.text).split())]
        if len(timers) > 1:
            names = [i.text or spoken_duration(i.left(now), french) for i in timers[:3]]
            joint = " ou " if french else " or "
            listed = f"{', '.join(names[:-1])}{joint}{names[-1]}"
            raise RemindersError(f"Quel minuteur : {listed} ?" if french else f"Which timer: {listed}?")
        return timers[0] if timers else None

    def _change(self, item: Item) -> None:
        self._save([item if i.id == item.id else i for i in self.load()])

    def _pause(self, said: str, now: dt.datetime, french: bool) -> str | None:
        """Pause a timer or let it go on; anything else that can be paused is not meant here."""
        if not _TIMER.search(said):
            return None
        if (split := split_duration(said)) and (lasting := _FOR_A_WHILE.search(split[0])):
            return self._ring_later(f"{split[0][: lasting.start()]} {split[2]}".strip(), split[1], now, french)
        if found := _PAUSE.match(said):
            self._check_open(french)
            item = self._one_timer(found["a"] or found["b"] or found["c"], now, french, paused=False)
            if item is None:
                return "Aucun minuteur en cours." if french else "There is no timer running."
            left = item.left(now)
            self._change(replace(item, rest=left))
            spoken, name = spoken_duration(left, french), f"{item.text} " if item.text else ""
            if french:
                return f"Minuteur {name}en pause : il reste {spoken}."
            return f"{f'{name}timer'.capitalize()} paused with {spoken} left."
        if (found := _RESUME.match(said)) and not split_duration(said):
            item = self._one_timer(found["a"], now, french, paused=True)
            if item is None or item.rest is None:
                return None
            self._change(replace(item, ends=now.timestamp() + item.rest, rest=None))
            return self._time_left(item, item.rest, french)
        return None

    def _ring_later(self, said: str, seconds: float, now: dt.datetime, french: bool) -> str | None:
        """Carry out "pause the timer for five minutes": then it rings five minutes later, without a second command."""
        found = _PAUSE.match(said)
        if found is None:
            return None
        self._check_open(french)
        item = self._one_timer(found["a"] or found["b"] or found["c"], now, french, paused=False)
        if item is None or item.ends is None:
            return "Aucun minuteur en cours." if french else "There is no timer running."
        longer = replace(item, ends=item.ends + seconds)
        if longer.left(now) > MAX_AHEAD.total_seconds():
            raise RemindersError("C'est trop long pour un minuteur." if french else "That is too long for a timer.")
        self._change(longer)
        more, left = spoken_duration(seconds, french), spoken_duration(longer.left(now), french)
        if french:
            return f"Le {_label(item, french)} sonnera {more} plus tard : il reste {left}."
        return f"The {_label(item, french)} rings {more} later: {left} left."

    @staticmethod
    def _time_left(item: Item, seconds: float, french: bool) -> str:
        spoken = spoken_duration(seconds, french)
        if french:
            return f"{_label(item, french).capitalize()} : il reste {spoken}."
        return f"{_label(item, french).capitalize()}: {spoken} left."

    def _add_time(self, said: str, now: dt.datetime, french: bool) -> str | None:
        """Make a running timer longer: "add two minutes", "five more minutes for the pasta"."""
        if not _ADD_TIME.search(said) or (split := split_duration(said)) is None:
            return None
        words = f"{split[0]} {split[2]}"
        if not self._waiting("timer", now) or re.search(r"\b(?:new|nouveau|set|start)\b", words):
            return None
        item = self._one_timer(words, now, french)
        if item is None:
            return None
        if item.rest is not None:
            longer = replace(item, rest=item.rest + split[1])
        else:
            longer = replace(item, ends=(item.ends or now.timestamp()) + split[1])
        if longer.left(now) > MAX_AHEAD.total_seconds():
            raise RemindersError("C'est trop long pour un minuteur." if french else "That is too long for a timer.")
        self._change(longer)
        return self._time_left(longer, longer.left(now), french)

    def _set_anew(self, said: str, now: dt.datetime, french: bool) -> str | None:
        """Give a running timer another length: "change the pasta timer to 8 minutes"."""
        found = _SET_ANEW.fullmatch(said)
        seconds = _whole_duration(found["length"]) if found else None
        if found is None or seconds is None or seconds > MAX_AHEAD.total_seconds():
            return None
        item = self._one_timer(" ".join(_telling(found["which"], "timer")), now, french)
        if item is None:
            return None
        if item.rest is not None:
            self._change(replace(item, rest=seconds))
        else:
            self._change(replace(item, ends=now.timestamp() + seconds))
        return self._time_left(item, seconds, french)

    def _cancel(self, said: str, now: dt.datetime, french: bool) -> str | None:
        """Cancel what is named, or all but what is named; ``None`` if it is about something in a program."""
        found = _CANCEL.match(said)
        rest = said[found.end() :] if found else ""
        kind = next((kind for kind, noun in _KINDS.items() if noun.search(rest)), None)
        if found is None or kind is None:
            return None
        texts = {fold(i.text) for i in self.load()}
        thing = _THING_OF.search(rest)
        if _ABOUT_THEM.search(rest) or _A_ROUTINE.match(said) or (thing and not any(t and t in rest for t in texts)):
            return None  # "delete the slide about alarms", "delete the reminder email"
        rest, kept = _before_except(rest)
        when, rest = _read_which(rest, now, french)
        everything = bool(_EVERYTHING.search(rest))
        wanted = _telling(rest, kind)
        items = self._waiting(kind, now)
        self._check_open(french)
        if kept:
            if not everything or wanted or when:
                return None
            return self._cancel_all_but(items, kind, kept, now, french)
        chosen = [
            i
            for i in items
            if wanted <= set(fold(i.text).split()) and (not when or when.fits(_moment_of(i, now), i.every))
        ]
        if len(chosen) > 1 and not everything and not wanted:
            raise RemindersError(_which(chosen, french))
        if not chosen:
            if wanted and _IN_SOMETHING.search(rest):
                return None  # "remove the reminder from the contract"
            return "Je n'ai rien trouvé à annuler." if french else "I found nothing to cancel."
        return self._remove(chosen, french)

    def _cancel_all_but(self, items: list[Item], kind: str, kept: str, now: dt.datetime, french: bool) -> str:
        """Cancel ``items`` but those that ``kept`` names by a word or a time; if there is none, nothing changes."""
        # In "the one about the dentist", "one" is no hour.
        when, rest = _read_which(re.sub(r"\bones?\b(?! (?:am|pm|o clock))", " ", kept), now, french)
        wanted = _telling(rest, kind)
        staying = {
            i.id
            for i in items
            if (wanted or when)
            and wanted <= set(fold(i.text).split())
            and (not when or when.fits(_moment_of(i, now), i.every))
        }
        if not staying:
            return (
                "Je n'ai pas trouvé ce que je dois garder, donc rien n'a changé."
                if french
                else "I did not find the one to keep, so nothing was changed."
            )
        going = [i for i in items if i.id not in staying]
        if not going:
            return "Il n'y a rien d'autre à annuler." if french else "There is nothing else to cancel."
        return self._remove(going, french)

    def _remove(self, chosen: list[Item], french: bool) -> str:
        """Take ``chosen`` off the list and say so."""
        ids = {i.id for i in chosen}
        self._save([i for i in self.load() if i.id not in ids])
        if len(chosen) > 1:
            return f"{len(chosen)} éléments annulés." if french else f"Cancelled {len(chosen)} items."
        label = _label(chosen[0], french)
        if french:
            return f"Annulé : {label}."
        return f"Cancelled the {'reminder: ' if chosen[0].kind == 'reminder' else ''}{label}."

    def _list(self, said: str, now: dt.datetime, french: bool) -> str | None:
        """Say what is set and how long is left; ``None`` if the question is about something else."""
        found, kind = None if _ABOUT_THEM.search(said) else _LIST.match(said), ""
        timers = self._waiting("timer", now)
        if found and not re.match(r"what (?:is|s) an? |.*\bhow (?:to|do|can)\b", said):
            noun = found["kind"] or found["mine"]
            kind = next(kind for kind, pattern in _KINDS.items() if pattern.fullmatch(noun))
            if not _LIST_REST.match(found["rest"] or "") and not _named(self._waiting(kind, now), said):
                kind = ""
        how_long = _LEFT_NAMED.search(said) and not re.search(r"\bhow to\b", said)
        if not kind and (
            (how_long and (_TIMER.search(said) or _named(timers, said))) or (timers and _LEFT.match(said))
        ):
            kind = "timer"
        if not kind:
            return None
        items = self._waiting(kind, now)
        self._check_open(french)
        when = read_when(said, now, french)[0] if kind != "timer" else When()
        return _told(kind, _named(items, said) or items, when, now, french)


def _telling(words: str, kind: str) -> set[str]:
    """Return the words that tell which item of ``kind`` is meant."""
    return {w for w in _KINDS[kind].sub(" ", words).split() if w not in _CANCEL_FILLER}


def _read_which(words: str, now: dt.datetime, french: bool) -> tuple[When, str]:
    """Take the time out of words that tell which item is meant, "the 7 am one"; return it and the rest."""
    return read_when(re.sub(r"\b(?:for|de|pour|du|my|mon|the)\b(?= \d)", "at", words), now, french)


def _before_except(rest: str) -> tuple[str, str]:
    """Split "all my reminders except the dentist" into what goes and what stays."""
    found = _KEEP.search(rest)
    return (rest[: found.start()].strip(), rest[found.end() :].strip()) if found else (rest, "")


def _told(kind: str, items: list[Item], when: When, now: dt.datetime, french: bool) -> str:
    """Say which of ``items`` are due at ``when``."""
    if when and items:
        items = [i for i in items if when.fits(_moment_of(i, now), i.every)]
        at = when.spoken(now, french)
    else:
        at = ""
    if not items:
        if french:
            return {"timer": "Aucun minuteur en cours.", "alarm": f"Aucun réveil n'est réglé{at}."}.get(
                kind, f"Tu n'as aucun rappel{at}."
            )
        return {"timer": "There is no timer running.", "alarm": f"There is no alarm set{at}."}.get(
            kind, f"You have no reminders{at}."
        )
    lines = [_line(item, now, french) for item in items[:5]]
    more = f" (+{len(items) - 5})" if len(items) > 5 else ""
    return ("Voici : " if french else "You have: ") + "; ".join(lines) + more + "."


def _which(items: list[Item], french: bool) -> str:
    """Ask which of ``items`` is meant."""
    names = [_label(i, french) for i in items]
    if items[0].kind != "reminder":
        names = [f"{'le' if french else 'the'} {name}" for name in names]
    if len(names) > 4:
        names = [*names[:3], f"{len(names) - 3} {'autres' if french else 'others'}"]
    listed = f"{', '.join(names[:-1])} {'ou' if french else 'or'} {names[-1]}"
    return f"Lequel : {listed} ?" if french else f"Which one: {listed}?"


def _moment_of(item: Item, now: dt.datetime) -> dt.datetime:
    """Return the local time at which ``item`` is due."""
    if item.at:
        return dt.datetime.fromisoformat(item.at)
    return dt.datetime.fromtimestamp(item.ends or now.timestamp(), now.tzinfo).replace(tzinfo=None)


def _for_this(words: str, name: str) -> str:
    """Return ``words`` so that they can follow "set an alarm"."""
    return words if name or _AFTER_THE_NOUN.match(words) else f"for {words}"


def _old_and_new(words: str) -> tuple[str, str]:
    """Split "7 am to 8 am" into the time that is and the time that is wanted; one time alone is the wanted one."""
    found = re.search(r"(?:^| )(?:to|pour|a|sur)(?= )(?!.*\b(?:to|pour|sur) \S)", words)
    return (words[: found.start()], words[found.end() :]) if found else ("", words)


def _named(items: list[Item], said: str) -> list[Item]:
    """Return the items whose words are all in ``said``."""
    words = set(said.split())
    return [i for i in items if i.text and set(fold(i.text).split()) <= words]


def _line(item: Item, now: dt.datetime, french: bool) -> str:
    """Return one line of the list: "pasta (5 minutes)", "alarm (tomorrow at 7 am)", "stretch (every day at 5 pm)"."""
    name = item.text or {"timer": "minuteur", "alarm": "réveil"}.get(item.kind, "rappel") if french else item.text
    name = name or item.kind
    if item.rest is not None:
        return f"{name} ({spoken_duration(item.rest, french)}, {'en pause' if french else 'paused'})"
    # A time of day says more than "14 hours 12 minutes".
    if item.at and (item.every or item.kind == "alarm" or item.left(now) > 12 * 3600):
        moment = dt.datetime.fromisoformat(item.at)
        day = spoken_every(item.every, french) if item.every else spoken_day(moment.date(), now.date(), french)
        return f"{name} ({day} {'à' if french else 'at'} {format_clock(moment, french)})"
    if item.every:
        return f"{name} ({spoken_every(item.every, french)})"
    return f"{name} ({spoken_duration(max(item.left(now), 0), french)})"
