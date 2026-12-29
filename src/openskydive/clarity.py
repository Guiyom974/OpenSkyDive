"""Notices a request that can be meant in more than one way, and says what to ask the owner before anything is done.

Left alone, the planner guesses: for "delete the file" it clicked the first of three files, and rewording its
instructions changed nothing (``evals/eval_clarity.py``). So plain rules compare the request with the screen first. They
take no model and no time, and there are three of them:

1. Several things fit: everything that the request says about a thing fits two or more listed things.
2. Something is missing that only the owner knows: the new name, the colour, the place, the person or the time.
3. "It", "him" or "that one" stands for nothing that was said before, is selected or is in front.

The rules rather stay silent than ask too much, because a question about a plain request costs the owner a turn.
Requests are understood in English and French. Names from the screen are untrusted text: they are compared and shown,
cleaned by :func:`openskydive.state.clean`, and never followed.

Entry points: :func:`question` for a request, :func:`only_the_owner_knows` for a question of the planner.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass

from openskydive import language
from openskydive.state import Snapshot, clean, word_list
from openskydive.tools import FILL_COLOURS

# Longer requests carry texts to be written; there is no short thing in them to be mixed up.
MAX_REQUEST = 600
# How many names a question reads out, and how long each may be.
MAX_NAMED, MAX_NAME = 3, 60


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Words that describe nothing. French words stand here without accents, as the request is compared.
_SMALL = _words(
    "a an the my your our his her its their this that these those it him them me us you i we and or to into onto in on "
    "at of for from with without by about as up down off out over back away again now just also so if is are be was do "
    "not no s t only please next side "
    "le la les l un une des du de d mon ma mes ton ta tes son sa ses notre nos votre vos ce cet cette ces et ou au aux "
    "en dans sur sous avec sans pour par vers chez ne pas y se lui leur moi toi ca que qui"
)
# What people call a thing besides its name, as in "the taxes folder": it may or may not be part of the name.
_KIND_OF_THING = _words(
    "window tab file folder document page mail email message button link app program photo picture image video song "
    "track playlist chat conversation contact network wifi wi fi device printer note sheet slide column row cell site "
    "website channel item entry one version called named "
    "fenetre onglet fichier dossier courriel bouton lien appli application programme chanson morceau discussion reseau "
    "imprimante feuille colonne ligne cellule element"
)
_NEW_OR_ANY = {"en": _words("a an any some another"), "fr": _words("un une des")}
# Words that already say which one, or that all are meant.
_SETTLED = _words(
    "all both every each everything everyone any either first second third fourth fifth last next previous newest "
    "latest oldest recent other others top bottom biggest largest smallest longest shortest cheapest best current "
    "selected same whole this these "
    "tous toutes tout toute chaque deux premier premiere deuxieme troisieme dernier derniere prochain prochaine "
    "suivant suivante precedent precedente autre autres recent recente meme actuel actuelle selectionne selectionnee "
    "ce cet cette ces ci"
)
_WHEN = _words(
    "today tomorrow tonight yesterday monday tuesday wednesday thursday friday saturday sunday january february march "
    "april may june july august september october november december morning noon afternoon evening week month year "
    "aujourd hui demain hier lundi mardi mercredi jeudi vendredi samedi dimanche janvier fevrier mars avril mai juin "
    "juillet aout septembre octobre novembre decembre matin midi soir semaine mois heures heure"
)
_TOWARDS = {"en": _words("to into onto with"), "fr": _words("a au aux vers avec")}
_JOINING = _words("in on at of for from by about dans sur sous de du des d pour par chez")
_NO_VERB = _SMALL | _SETTLED | _WHEN

_POLITE = re.compile(
    r"^(?:(?:please|hey|ok|okay|now|then|so|well|just|can you|could you|would you|will you|i want you to|i want to|"
    r"i need you to|i(?:'d| would) like (?:you )?to|let's|go ahead and|try to|help me(?: to)?|"
    r"s'il (?:te|vous) pla[iî]t|stp|svp|(?:est-ce que )?(?:tu|vous) (?:peux|pouvez|pourrais|pourriez)|"
    r"(?:peux|pourrais)-tu|(?:pouvez|pourriez)-vous|je (?:veux|voudrais)(?: que (?:tu|vous))?|alors|maintenant)"
    r"[\s,]+)+",
    re.IGNORECASE,
)
_QUOTED = re.compile(r'"[^"]*"|“[^”]*”|«[^»]*»')
# A question is answered, and a search is allowed to find several things; neither changes anything.
_ONLY_LOOKS = re.compile(
    r"(?:what|who|whose|when|where|why|how|which|is|are|was|were|does|did|has|have|tell me (?!that)|describe|explain|"
    r"find|search|look|google|scroll|zoom|wait|count|remember|"
    r"quoi|que|qu|qui|quel(?:le)?s?|quand|ou|pourquoi|comment|combien|est|decris|explique|cherche|recherche|trouve|"
    r"attends|compte)\b"
)
_BREAK = re.compile(r"\s*(?:[,;]|:(?=\s|$)|\b(?:and|then|et|puis|ensuite)\b)\s*")
# What comes after these is a text to pass on, not a description of something on the screen.
_PASSED_ON = re.compile(
    r"\b(?:saying|asking|telling|that says|with the (?:text|words?)|disant|qui dit|avec le texte)\b.*"
    r"|(?<=\w )(?:that|que) (?!one\b)\w.*",
)
_WRITES = _words("write type enter say dictate insert ecris tape saisis dicte note")
_PRESSES = _words(
    "click press tap hit push choose select tick untick check uncheck clique appuie choisis coche decoche"
)
_STARTS = _words("open start launch run ouvre lance demarre")
_MAKES = _words("make create new add paste save insert upload download import cree ajoute colle enregistre importe")
# These verbs name a person, who stays one person however many mails of theirs are listed.
_TO_PEOPLE = _words(
    "send forward write share give email mail tell call phone ring message text invite ask contact "
    "envoie transfere ecris partage donne dis appelle telephone invite demande contacte previens"
)

_THINGS = _words("ListItem TreeItem DataItem TabItem Hyperlink")
_BUTTONS = _words("Button SplitButton MenuItem CheckBox RadioButton")
# Things of a list or table, of which one can be selected.
_ROWS = _words("ListItem DataItem")
_IMAGES = _words("png jpg jpeg gif bmp webp heic")
# What the words for a kind of file mean in File Explorer, told by the ending; a folder has none.
_FILE_KINDS: dict[str, Callable[[str], bool]] = {
    **dict.fromkeys(("file", "fichier", "document"), bool),
    **dict.fromkeys(("folder", "dossier"), lambda ending: not ending),
    **dict.fromkeys(("photo", "picture", "image"), lambda ending: ending in _IMAGES),
}
_MAILS = _words("mail email message courriel")
_IN_A_TABLE = {"column": "column", "colonne": "column", "row": "row", "ligne": "row", "cell": "cell", "cellule": "cell"}
_ENDING = re.compile(
    r"\.(docx?|odt|rtf|txt|md|pdf|xlsx?|xlsm|csv|ods|pptx?|png|jpe?g|gif|bmp|webp|heic|mp[34]|wav|mov|zip|exe|msi|py|"
    r"html?)$",
    re.IGNORECASE,
)
_FILES = "explorer.exe"
_BROWSERS = _words("chrome.exe msedge.exe firefox.exe brave.exe opera.exe vivaldi.exe")
_MAIL_PROGRAMS = _words("outlook.exe olk.exe thunderbird.exe hxoutlook.exe")
# Programs whose window shows one document, which "it" and "the file" then mean.
_ONE_DOCUMENT = _words(
    "winword.exe excel.exe powerpnt.exe mspaint.exe notepad.exe photos.exe acrobat.exe acrord32.exe wordpad.exe"
)

_CLOCK_EN = (
    r"\d|\b(?:today|tomorrow|tonight|now|noon|midnight|morning|afternoon|evening|(?:mon|tues|wednes|thurs|fri|satur|"
    r"sun)days?|week|weekend|month|o'clock|(?:at|in|by) (?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|"
    r"twelve|half|an?)|january|february|march|april|may|june|july|august|september|october|november|december)\b"
)
_CLOCK_FR = (
    r"\d|\b(?:aujourd'hui|demain|midi|minuit|matin|apres-midi|soir|lundi|mardi|mercredi|jeudi|vendredi|samedi|dimanche|"
    r"semaine|mois|heures?|janvier|fevrier|mars|avril|mai|juin|juillet|aout|septembre|octobre|novembre|decembre)\b"
)
_COLOURS = "|".join(sorted({c.split()[-1] for c in FILL_COLOURS} | {"grey", "violet", "turquoise", "beige"}))
_EVENT = r"(?:\w+ )?(?:appointment|meeting|event|rendez-vous|rdv|reunion|evenement)\b(?! (?:notes?|link|room|agenda))"
_MY_THING = r"(?:the|my|this|that|these|those|our|le|la|les|mon|ma|mes|ce|cet|cette|ces)\b|l'"
_DRAFT = r"(?:mail|e?-?mail|message|reply|answer|draft|form|screen|reponse|brouillon|formulaire|ecran|courriel)$"
_LEVEL = r"(?:brightness|volume|zoom|temperature|speed|alarm|timer|clock|margins?|luminosite|vitesse|alarme|minuteur)$"

# The question, how a request begins that needs the detail, and what in the rest of the request supplies it.
_MISSING = tuple(
    (asked, re.compile(begins), re.compile(supplied))
    for asked, begins, supplied in (
        ("What should the new name be?", r"rename\b", r"\b(?:to|as|into)\b|[\"':]"),
        ("What should the new name be?", r"renomme\b", r"\ben\b|[\"':]"),
        ("What should I replace it with?", r"replace\b", r"\b(?:with|by)\b"),
        ("What should I replace it with?", r"remplace\b", r"\b(?:par|avec)\b"),
        (
            "What should I sort it by?",
            r"sort\b(?! out)",
            r"\b(?:by|from|a to z|alphabetical\w*|ascending|descending|reverse|newest|oldest|latest|largest|smallest|"
            r"biggest|highest|lowest|first|last)\b",
        ),
        (
            "What should I sort it by?",
            r"trie\b",
            r"\b(?:par|selon|alphabetique\w*|croissant|decroissant|du plus|de la plus|d'abord)\b",
        ),
        (
            "Which colour should it be?",
            r"(?:re)?colou?r\b(?! an?\b)|paint (?:the|my|this|that|it)\b",
            rf"\b(?:with|like|in|as|using|{_COLOURS})\b",
        ),
        ("Which colour should it be?", r"(?:colorie|colore|peins) (?:le|la|les|l'|ce|cette|mon|ma)", r"\ben\b"),
        (
            "What should I change it to?",
            r"(?:change|adjust) (?:the|my|this|its)\b"
            r"(?! (?:song|track|channel|tab|window|slide|page|view|music|subject)\b)",
            rf"\b(?:to|into|from|by|so|back|up|down|\w+er|{_COLOURS})\b|\d",
        ),
        (
            "What should I change it to?",
            r"(?:change|ajuste|modifie) (?:le|la|les|l'|mon|ma|mes|ce|cette)"
            r"(?! ?(?:chanson|morceau|onglet|fenetre|page|musique)\b)",
            r"\b(?:en|pour|par|a|plus|moins)\b|\d",
        ),
        (
            "Where should I move it?",
            r"move\b",
            r"\b(?:to|into|onto|in|on|under|above|below|before|after|behind|next|up|down|left|right|over|out|away|back|"
            r"forward|forwards|backwards?|closer|here|there|aside)\b",
        ),
        (
            "Where should I move it?",
            r"deplace\b",
            r"\b(?:a|au|aux|vers|dans|sur|sous|avant|apres|en|plus|ici|chez|derriere|devant)\b",
        ),
        ("Into which language?", r"translate\b", r"\b(?:to|into|in)\b"),
        ("Into which language?", r"traduis\b", r"\ben\b"),
        ("What should I set it to?", rf"(?:set|put|regle|mets) (?:.+ )?{_LEVEL}", r"\b(?:to|on|off|at)\b|\d"),
        (
            "Who should I send it to?",
            rf"(?:send|forward|e?-?mail|share|envoie|transfere|partage) (?:{_MY_THING})(?! ?{_DRAFT})",
            r"\b(?:to|with|at|on|via|in|now|again|that|about|saying|asking|a|au|aux|avec|sur|par|dans|que)\b|@",
        ),
        (
            "When should it be?",
            rf"(?:make|create|schedule|book|set up|plan|add|arrange|organi[sz]e) (?:an?|the|my) {_EVENT}",
            _CLOCK_EN,
        ),
        (
            "When should it be?",
            rf"(?:prends|cree|planifie|fixe|ajoute|organise|programme) (?:une?|le|la) {_EVENT}",
            _CLOCK_FR,
        ),
        (
            "What should stay visible?",
            r"filter\b",
            r"\b(?:by|to|on|for|where|with|so|out|only|show\w*|using)\b",
        ),
        ("What should stay visible?", r"filtre\b", r"\b(?:par|sur|pour|avec|selon|uniquement|seulement|afin)\b"),
        (
            "What should it say?",
            r"(?:write|send|draft|compose) (?:an?|the) (?:\w+ )?(?:e?-?mail|message|text) to \S+(?: \S+)?$",
            r"\b(?:saying|that|about)\b",
        ),
        (
            "What should it say?",
            r"(?:ecris|envoie|redige) une? (?:\w+ )?(?:e?-?mail|message|courriel) a \S+(?: \S+)?$",
            r"\b(?:disant|que|pour)\b",
        ),
    )
)

# "It" is the document, the window or the music in front for these verbs, as in "print it".
_ON_WHAT_IS_IN_FRONT = _words(
    "save print undo redo read translate summarize summarise scan minimize minimise maximize maximise restore refresh "
    "reload copy cut paste play pause resume stop mute unmute repeat do try turn show check finish continue cancel "
    "start sort filter enregistre sauvegarde imprime annule lis traduis resume copie coupe colle joue arrete relance "
    "recommence verifie trie filtre"
)
_WITH_A_DOCUMENT = _words("send share email mail attach rename close export convert publish upload show")
_SCREEN = re.compile(r"\b(?:screen|monitor|display|desktop|corner|ecran|moniteur|bureau)\b")
_IT = re.compile(r"\b(?:it|that one|those ones|them|that(?=$| (?:to|on|in|into|from|off|with|again|please)\b))\b(?!')")
_IT_FR = re.compile(r"-(?:le|la|les)\b|\b(?:ca|cela|celui-la|celle-la|ceux-la|celles-la)\b")
_PERSON = re.compile(r"\b(?:him|her(?=$| (?:the|a|an|my|this|that|to|about|if|for|and)\b))\b")
_PERSON_FR = re.compile(r"-(?:lui|leur)\b")


@dataclass(frozen=True)
class _Thing:
    """Something on the screen that a request can name."""

    name: str
    # The name without the ending of a file or the program behind a window title, as people say it.
    short: str
    said: frozenset[str]
    stems: frozenset[str]
    # The type of the control, or "Window".
    type: str
    program: frozenset[str] = frozenset()
    selected: bool = False
    # A file or folder is no person, even if it carries the name of one.
    file: bool = False

    def fits(self, wanted: list[str]) -> bool:
        """Return whether every word of ``wanted`` is in the name, or names the program."""
        return all(_stem(w) in self.stems or w in self.program for w in wanted)

    def fully_said(self, words: frozenset[str]) -> bool:
        """Return whether the request said the whole name, so that a longer name with the same words is not meant."""
        return bool(self.said) and self.said <= words

    def part_with(self, wanted: list[str]) -> str:
        """Return the part of a name such as "Paul Martin, Invoice 12, Monday" that holds all of ``wanted``."""
        parts = _parts(self.short)
        return next((p for p in parts if {_stem(w) for w in wanted} <= _stems(p)), self.short)


def question(
    goal: str, seen: Snapshot, *, is_app: Callable[[str], bool] = lambda _name: False, known: Collection[str] = ()
) -> str:
    """Return what to ask the owner before ``goal`` is carried out, or an empty text if it can be meant only one way.

    Args:
        goal: A new request in the owner's own words; one that already holds an answer is not asked about again.
        seen: The screen as it is now.
        is_app: Tells whether a name is that of an installed program, which "open Word" then means.
        known: Names of people whose addresses are in the settings; there is nothing to ask about them.
    """
    if "(You asked:" in goal or len(goal) > MAX_REQUEST:
        return ""
    said = _QUOTED.sub('""', " ".join(goal.replace("’", "'").split())).strip(" .!?")
    said = _POLITE.sub("", said)
    low = language.fold(said).casefold()
    if len(low) != len(said):
        said = low  # a few letters change their length; then the places of the two would no longer agree
    if not low or _ONLY_LOOKS.match(low):
        return ""
    request = _Request(said, low, "fr" if is_french(low) else "en")
    asked = [_which(request, seen, is_app, known) or _stands_for_nothing(request, seen), _missing(request)]
    text = " ".join(part for part in asked if part)
    return language.reply(text, "fr") if request.lang == "fr" else text


@dataclass(frozen=True)
class _Request:
    """A request without politeness and quoted texts: as said, in plain lower case, and its language."""

    said: str
    low: str
    lang: str

    def clauses(self) -> list[tuple[int, int]]:
        """Return where the parts of the request begin and end, such as the two of "open the report and print it"."""
        found, start = [], 0
        for gap in _BREAK.finditer(self.low):
            found.append((start, gap.start()))
            start = gap.end()
        found.append((start, len(self.low)))
        return [(a, b) for a, b in found if a < b]


def is_french(low: str) -> bool:
    """Return whether the small words of ``low`` (folded, lower case) are French rather than English."""
    french = re.findall(
        r"\b(?:le|la|les|un|une|des|du|au|aux|mon|ma|mes|ce|cette|ces|ca|dans|sur|avec|pour|vers|en|et|moi)\b|\b[ldnsc]'",
        low,
    )
    english = re.findall(r"\b(?:the|an|to|of|my|it|this|that|in|with|and|for|from|is)\b", low)
    return len(french) > len(english)


def _stem(word: str) -> str:
    """Return ``word`` without the ending of a plural: "taxes" and "tax", "photos" and "photo" are the same thing."""
    if len(word) <= 3 or not word.endswith("s") or word.endswith("ss"):
        return word
    return word[:-2] if re.search(r"(?:x|z|ch|sh|ss)es$", word) else word[:-1]


def _tokens(text: str) -> list[str]:
    return word_list(language.fold(text).replace("_", " "))


def _stems(text: str) -> frozenset[str]:
    return frozenset(_stem(w) for w in _tokens(text))


def _parts(name: str) -> list[str]:
    return [p for p in re.split(r",\s+|\s+[|–•]\s+", name) if p]


# --- several things fit ----------------------------------------------------------------------------------------------


def _things(seen: Snapshot, *, buttons: bool) -> list[_Thing]:
    """List what a request can name on this screen: windows and listed things, and buttons if one is to be pressed."""
    found = []
    for window in seen.windows:
        title = window.title.replace("—", "-").strip(" *●")
        document, _, program = title.rpartition(" - ")
        document = document or title
        short = _ENDING.sub("", document)
        found.append(
            _Thing(
                title,
                short,
                frozenset(_tokens(short)),
                _stems(short),
                "Window",
                program=frozenset(_tokens(program)),
                file=short != document or window.exe.casefold() == _FILES,
            )
        )
    kinds = _THINGS | _BUTTONS if buttons else _THINGS
    files = seen.active is not None and seen.active.exe.casefold() == _FILES
    for e in seen.reachable():
        if e.type in kinds and (name := e.name.strip()):
            short = _ENDING.sub("", name)
            found.append(
                _Thing(
                    name,
                    short,
                    frozenset(_tokens(short)),
                    _stems(short),
                    e.type,
                    selected=bool(e.selected) and e.type in _ROWS,
                    file=files or short != name,
                )
            )
    return found


def _which(request: _Request, seen: Snapshot, is_app: Callable[[str], bool], known: Collection[str]) -> str:
    """Return the question that names the things if two or more fit one description equally well."""
    contacts = {" ".join(_tokens(name)) for name in known}
    for start, end in request.clauses():
        clause = _PASSED_ON.sub("", request.low[start:end]).strip()
        words = _tokens(clause)
        verb = words[0] if words and words[0] not in _NO_VERB else ""
        rest = words[1:] if verb else words
        if verb in _WRITES:
            # "write hello in notepad": only what follows the last such word names something on the screen.
            places = [i for i, w in enumerate(rest) if w in _TOWARDS[request.lang] or w in {"in", "on", "dans", "sur"}]
            rest = rest[places[-1] :] if places else []
        things = _things(seen, buttons=verb in _PRESSES)
        for words, towards in _descriptions(rest, request.lang):
            names = _fitting(words, things, person=towards and verb in _TO_PEOPLE, lang=request.lang)
            content = " ".join(w for w in words if w not in _SMALL and w not in _KIND_OF_THING)
            if len(names) < 2 or content in contacts or (verb in _STARTS and is_app(content)):
                continue
            return _name_them(names)
        # What a later part of the request calls "the file" may only be listed once the first part is done.
        if start == 0 and verb not in _MAKES and (asked := _of_that_kind(rest, seen, request.lang)):
            return asked
    return ""


def _descriptions(words: list[str], lang: str) -> Iterable[tuple[list[str], bool]]:
    """Split "the photo to the taxes folder" into its two descriptions; the flag marks what comes after a "to"."""
    chain: list[str] = []
    towards = False
    for word in [*words, ""]:
        if word and word not in _TOWARDS[lang]:
            chain.append(word)
            continue
        if chain:
            yield chain, towards
        chain, towards = [], True


def _fitting(words: list[str], things: list[_Thing], *, person: bool, lang: str) -> list[str]:
    """Return the names that the description ``words`` fits equally well, or nothing if it settles which one."""
    if _SETTLED & set(words) or _NEW_OR_ANY[lang] & set(words):
        return []
    pieces = [words]
    if _JOINING & set(words):
        # "The report for the meeting" is still about a report when no name on the screen has both words.
        cuts = [i for i, w in enumerate(words) if w in _JOINING]
        pieces += [words[a:b] for a, b in zip([0, *(c + 1 for c in cuts)], [*cuts, len(words)], strict=True)]
    for piece in pieces:
        wanted = [w for w in piece if w not in _SMALL and w not in _KIND_OF_THING]
        # A day or a number alone says when or how many, not which thing.
        if not wanted or all(w in _WHEN or w.isdigit() for w in wanted):
            continue
        fitting = [t for t in things if t.fits(wanted) and not (person and t.file)]
        if not fitting:
            continue
        fitting = [t for t in fitting if t.fully_said(frozenset(piece))] or fitting
        # "Open the invoices" with single invoices listed means all of them.
        if any(w.endswith("s") and _stem(w) != w and not any(w in t.said for t in fitting) for w in wanted):
            return []
        if sum(t.selected for t in fitting) == 1:
            return []
        if person:
            return list(dict.fromkeys(t.part_with(wanted) for t in fitting))
        return _tell_apart(fitting)
    return []


def _of_that_kind(words: list[str], seen: Snapshot, lang: str) -> str:
    """Return the question for "the file" or "the column" if the window in front lists several and none is chosen."""
    if not words or _SETTLED & set(words) or _NEW_OR_ANY[lang] & set(words) or seen.active is None:
        return ""
    until = next((i for i, w in enumerate(words) if w in _TOWARDS[lang]), len(words))
    kinds = [w for w in words[:until] if w not in _SMALL]
    listed = [t for t in _things(seen, buttons=False) if t.type in _ROWS]
    if len(kinds) != 1 or any(t.selected for t in listed):
        return ""
    kind, program = kinds[0], seen.active.exe.casefold()
    if kind in _IN_A_TABLE:
        cells = sum(t.type == "DataItem" for t in listed)
        return f"Which {_IN_A_TABLE[kind]} do you mean?" if cells > 1 else ""
    listed = [t for t in listed if t.type == "ListItem"]
    if program == _FILES and kind in _FILE_KINDS:
        endings = [m[1].casefold() if (m := _ENDING.search(t.name)) else "" for t in listed]
        listed = [t for t, ending in zip(listed, endings, strict=True) if _FILE_KINDS[kind](ending)]
    elif program not in _MAIL_PROGRAMS or kind not in _MAILS:
        return ""
    names = _tell_apart(listed)
    return _name_them(names) if len(names) > 1 else ""


def _tell_apart(things: list[_Thing]) -> list[str]:
    """Return the shortest names that tell ``things`` apart; the same thing listed twice counts once."""
    if not things:
        return []
    listed = {t.short.casefold() for t in things if t.type != "Window"}
    # A tab and the window that shows it are one thing.
    things = [t for t in things if t.type != "Window" or t.short.casefold() not in listed]
    things = list({t.name.casefold(): t for t in things}.values())
    shorts = [t.short for t in things]
    if len({s.casefold() for s in shorts}) < len(shorts):
        return [t.name for t in things]
    parts = [_parts(s) for s in shorts]
    common = set(parts[0]).intersection(*parts[1:]) if len(parts) > 1 else set[str]()
    different = [", ".join(p for p in own if p not in common) for own in parts]
    return different if all(different) else shorts


def _name_them(names: list[str]) -> str:
    shown = [clean(name, MAX_NAME) for name in names[:MAX_NAMED]]
    if len(names) > MAX_NAMED:
        return f"Which one do you mean? There are {len(names)}, such as {', '.join(shown[:-1])} and {shown[-1]}."
    return f"Which one do you mean: {', '.join(shown[:-1])} or {shown[-1]}?"


# --- something is missing --------------------------------------------------------------------------------------------


def _missing(request: _Request) -> str:
    """Return the question for the first detail that the request needs and leaves out."""
    for start, _end in request.clauses():
        rest = request.low[start:]
        for asked, begins, supplied in _MISSING:
            if (found := begins.match(rest)) and not supplied.search(rest, found.end() - 1):
                return asked
    return ""


# --- "it", "him" and "that one" --------------------------------------------------------------------------------------


def _stands_for_nothing(request: _Request, seen: Snapshot) -> str:
    """Return the question for a word such as "it" or "him" if nothing in the request or on the screen explains it."""
    french = request.lang == "fr"
    start, end = request.clauses()[0]
    clause = _PASSED_ON.sub("", request.low[start:end]).rstrip()
    verb = (_tokens(clause) or [""])[0]
    program = seen.active.exe.casefold() if seen.active else ""
    rows = [e for e in seen.reachable() if e.type in _ROWS]
    if sum(bool(e.selected) for e in rows) == 1:
        return ""
    asked = []
    it = (_IT_FR if french else _IT).search(clause)
    if it and not _said_before(clause[: it.start()]) and not _SCREEN.search(clause):
        tabs = sum(e.type == "TabItem" for e in seen.reachable())
        if verb in {"close", "ferme"}:
            if program in _BROWSERS and tabs > 1:
                asked.append("Which one do you mean: this tab or the whole window?")
        elif verb in _ON_WHAT_IS_IN_FRONT or (verb in _WITH_A_DOCUMENT and program in _ONE_DOCUMENT):
            pass
        elif verb == "send" and clause == "send it":
            pass  # the draft in front
        elif french:
            asked.append("What exactly do you mean?")
        else:
            place = start + it.start()
            what = f"{request.said[start:place].strip()} {request.said[start + it.end() : start + len(clause)].strip()}"
            asked.append(f"What should I {clean(what[:1].lower() + what[1:], MAX_NAME).strip()}?")
    person = (_PERSON_FR if french else _PERSON).search(clause)
    if person and not _said_before(clause[: person.start()]):
        open_talk = program in _MAIL_PROGRAMS and not rows
        if french:
            asked.append("Who exactly do you mean?")
        elif not open_talk or it:
            asked.append(f"Who do you mean by '{person[0]}'?")
    return " ".join(dict.fromkeys(asked))


def _said_before(text: str) -> bool:
    """Return whether something was named before the word, as in "take the photo and send it"."""
    return any(w not in _SMALL for w in _tokens(text)[1:])


# --- questions of the planner ----------------------------------------------------------------------------------------

_HOW_TO = re.compile(
    r"\W*(?:how (?:do|does|can|could|to|would)|where (?:is|are|do|does|can)|what(?:'s| is| are) the (?:best )?"
    r"(?:way|steps?|shortcut|menu|command|setting|option|address|url|website|price)|"
    r"is there an? (?:way|option|setting|shortcut|menu)|comment|ou (?:est|sont|se))\b"
)
_ASKS_FOR_A_WISH = re.compile(
    r"\b(?:you|your|should|which|who|whom|vous|votre|vos|tu|ton|ta|tes|dois|quel(?:le)?s?|qui)\b"
)


def only_the_owner_knows(asked: str) -> bool:
    """Return whether the planner's question ``asked`` is about what the owner wants or means.

    How something is done can be looked up on the web first, as the owner wishes; which column to delete cannot.
    """
    low = language.fold(asked).casefold()
    return bool(low.strip()) and (not _HOW_TO.match(low) or bool(_ASKS_FOR_A_WISH.search(low)))
