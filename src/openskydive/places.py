"""Finds what "open ..." means among everything on this computer: apps, shortcuts, folders, drives, places and files.

People open things by the name they see, and do not care which kind of thing it is. So all of them are put in one list
(:func:`collect`), the request is taken apart (:func:`understand`), and the names are compared by their sound
(:func:`find`), because the speech recogniser spells unusual names in many ways. What is certain is opened at once; what
is only near is asked about (:func:`question`, :func:`choose`); for all else the planner looks for another way.

English and French are understood alike. Nothing here opens anything, and nothing said becomes a path: the answer is
always one of the things in the list.
"""

from __future__ import annotations

import functools
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from openskydive import language, shell, sounds
from openskydive.apps import App, spoken_names
from openskydive.macros import BLOCKED_TYPES
from openskydive.state import clean

Kind = Literal["app", "shortcut", "folder", "place", "drive", "program", "file"]

# Of things with the same name, the one that people mostly mean comes first.
_FIRST: tuple[Kind, ...] = ("app", "place", "shortcut", "drive", "folder", "program", "file")
# Sure enough to open without a question, near enough to ask about, and how far the next one must be behind.
SURE, NEAR, NEAR_WHEN_KIND_IS_SAID, MARGIN = 0.86, 0.72, 0.6, 0.08
# There are thousands of files, so one of them always sounds a little like what was said.
NEAR_FILE = 0.8
# A part of a name counts a little less than the whole.
_PART = 0.9
MAX_OFFERED = 3
MAX_REQUEST = 200

_POLITE = (
    r"(?:(?:hey|hi|ok|okay|please|now|so|just|can you|could you|would you|will you|i want you to|i want to|"
    r"i(?:'d| would) like (?:you )?to|i need (?:you )?to|go ahead and|let's|try to|help me(?: to)?|"
    r"peux[- ]tu|tu peux|est[- ]ce que tu peux|pourrais[- ]tu|tu pourrais|pouvez[- ]vous|pourriez[- ]vous|"
    r"je veux(?: que tu)?|je voudrais(?: que tu)?|j'aimerais(?: que tu)?|il faut(?: que tu)?|veuillez|allez|vas[- ]y|"
    r"s'il te plait|s'il vous plait|stp|svp|maintenant|bon|alors)[ ,]+(?:please |me )?)*"
)
_POLITE_END = re.compile(
    r"(?:[ ,]+(?:please|now|for me|thanks|thank you|again|right now|s'il te plait|s'il vous plait|stp|svp|merci|"
    r"pour moi|maintenant|tout de suite|if you can|will you))+$"
)
_STRONG = (
    r"(?:open(?: up)?|launch|fire up|execute|double[- ]?click(?: on)?|"
    r"ouvre[sz]?(?:[- ]moi)?|ouvrir|lance[sz]?(?:[- ]moi)?|lancer|execute[rsz]?|double[- ]?clique[rz]?(?: sur)?)"
)
# These also begin many requests that have nothing to do with opening something, so only a certain name counts.
_WEAK = (
    r"(?:start(?: up)?|run|load|bring up|pull up|go to|take me to|show me|show|"
    r"demarre[rsz]?|affiche[rsz]?(?:[- ]moi)?|montre[rsz]?(?:[- ]moi)?|va (?:dans|sur|a))"
)
_REQUEST = re.compile(rf"{_POLITE}(?:(?P<strong>{_STRONG})|(?P<weak>{_WEAK})) (?P<rest>.+)")
# "Ouvre Ableton Live" is heard as "Ouvrable ton live": the end of the verb runs into the name. The longer one first.
_GLUED = re.compile(rf"{_POLITE}(?P<all>(?:ouvr|open|lanc|launch|demarr)\w*(?: .+)?)")
_STEMS = ("ouvre", "ouvr", "open", "lance", "lanc", "launch", "demarre", "demarr")

_VERBS = (
    "open close write type click press turn play pause stop search find send tell read set make create go put show "
    "start launch run copy paste delete save print move add check take look switch mute unmute lock shut restart "
    "ouvre ferme ecris tape clique appuie mets joue arrete cherche trouve envoie dis lis cree va montre lance demarre "
    "copie colle supprime enregistre imprime deplace ajoute regarde prends baisse monte coupe verrouille eteins fais"
).split()
_THEN = re.compile(rf"(?:,| and| then| et| puis| ensuite)+ (?:then |puis |ensuite )?(?:{'|'.join(_VERBS)})\b")

_KINDS: dict[str, tuple[Kind, ...]] = {
    **dict.fromkeys(("shortcut", "shortcuts", "icon", "raccourci", "icone"), ("shortcut", "app", "program")),
    **dict.fromkeys(
        ("app", "application", "program", "programme", "software", "game", "appli", "logiciel", "jeu"),
        ("app", "shortcut", "program"),
    ),
    **dict.fromkeys(("folder", "directory", "dossier", "repertoire"), ("folder", "place")),
    **dict.fromkeys(("drive", "disk", "disque", "lecteur"), ("drive",)),
    **dict.fromkeys(("file", "document", "fichier"), ("file", "program")),
}
_ON_DESKTOP = re.compile(
    r"\b(?:on|from|in|at|sur|depuis|dans|de|du) (?:(?:my|the|mon|le|l') ?)?(?:windows )?"
    r"(?:desktop|home screen|bureau)\b"
    r"|\bdesktop (?=(?:shortcut|icon|folder|file|app)\b)|\b(?:shortcut|icon|folder|file) (?:on )?(?:my )?desktop\b"
)
_CALLED = re.compile(
    r"\b(?:called|named|titled|labell?ed|which is called|that is called|that says|with the name|"
    r"qui s'appelle|appele|nomme|intitule|dont le nom est|du nom de)\b"
)
# Words that may stand beside a name without being part of it.
_FREE = frozenset(
    "the a an my our this that these those one of on in from at to for me please up is it its with and called named "
    "titled labeled labelled which says name desktop home screen windows there "
    "le la les l un une des du de d mon ma mes notre ce cet cette sur dans depuis au aux et qui s appelle appele nomme "
    "intitule dont nom est moi bureau".split()
) | frozenset(_KINDS)
_ARTICLES = frozenset("the a an my our this that le la les l un une mon ma mes notre ce cet cette please up".split())
# Things inside a program. Only a thing on the PC with exactly this name is meant then.
_INSIDE = frozenset(
    "tab tabs link links menu email emails mail mails message messages attachment page pages section window windows "
    "settings setting result results item items row column cell slide sheet dialog popup button option options chat "
    "conversation thread notification notifications video song playlist track article post comment profile account "
    "first second third fourth fifth last next previous new another other latest newest recent same "
    "recording timer stopwatch countdown download scan test tests project meeting call "
    "onglet onglets lien liens courriel courriels pieces piece jointe fenetre fenetres parametres reglages resultat "
    "resultats ligne colonne cellule diapositive feuille bouton conversation chanson morceau "
    "premier premiere deuxieme troisieme dernier derniere derniers prochain prochaine precedent precedente nouveau "
    "nouvel nouvelle autre recent recente minuteur chronometre enregistrement appel reunion".split()
)
_HOUSEKEEPING = frozenset("uninstall uninstaller readme help documentation website desinstaller aide".split())
_FRENCH = re.compile(
    r"\b(?:ouvre|ouvres|ouvrez|ouvrir|lance|lances|lancez|lancer|demarre|demarrer|affiche|montre|le|la|les|mon|ma|mes|"
    r"raccourci|dossier|bureau|fichier|disque|corbeille|sur|peux|sil|stp|du|des)\b"
)

_YES = frozenset("yes yeah yep yup sure ok okay right correct exactly oui ouais exact exactement voila si".split())
_NO = frozenset("no nope neither none nothing cancel not wrong stop non aucun aucune rien annule laisse pas ni".split())
_ORDINALS = {
    **dict.fromkeys(("first", "one", "1", "1st", "premier", "premiere", "un", "former"), 0),
    **dict.fromkeys(("second", "two", "2", "2nd", "deuxieme", "deux", "seconde", "latter"), 1),
    **dict.fromkeys(("third", "three", "3", "3rd", "troisieme", "trois"), 2),
}

# What people call the user's folders and the places of Windows, in both languages.
_FOLDER_NAMES = {
    "desktop": ("Desktop", "bureau", "desktop folder"),
    "documents": ("Documents", "my documents", "mes documents"),
    "downloads": ("Downloads", "telechargements", "my downloads", "mes telechargements"),
    "pictures": ("Pictures", "images", "my pictures", "mes images", "photos"),
    "music": ("Music", "musique", "ma musique", "my music"),
    "videos": ("Videos", "mes videos", "my videos", "films"),
    "screenshots": ("Screenshots", "captures d'ecran", "captures", "screen captures"),
    "home": ("Home folder", "user folder", "my files", "dossier personnel", "mes fichiers"),
}
_PLACE_NAMES = {
    "this pc": ("This PC", "my computer", "my pc", "ce pc", "mon ordinateur", "poste de travail", "my drives"),
    "recycle bin": ("Recycle Bin", "trash", "trash can", "bin", "recycling bin", "corbeille", "poubelle"),
    "network": ("Network", "network places", "reseau"),
    "control panel": ("Control Panel", "panneau de configuration"),
    "printers": ("Printers", "devices and printers", "imprimantes"),
}


@dataclass(frozen=True)
class Place:
    """One thing on this computer that can be opened."""

    name: str
    kind: Kind
    # An app's identifier, a full path, or a name in shell.PLACES.
    target: str
    # Other names people use for it, in lower case and without accents.
    also: tuple[str, ...] = ()
    # The folder it is in, to tell two things of one name apart.
    where: str = ""
    on_desktop: bool = False
    # Whether Windows made it, such as the Downloads folder or the Recycle Bin.
    windows: bool = False


@dataclass(frozen=True)
class Wish:
    """What a request to open something says about it."""

    # The words after the verb. There are several readings when the verb ran into the name.
    said: tuple[str, ...]
    kinds: tuple[Kind, ...] = ()
    on_desktop: bool = False
    # Whether the verb always means opening something, unlike "start" or "show me".
    clear_verb: bool = True
    # Whether the words name something inside a program, such as a tab.
    inside: bool = False
    french: bool = False

    @property
    def named_kind(self) -> bool:
        """Whether the request itself says that it is about something on this computer, such as a shortcut."""
        return bool(self.kinds) or self.on_desktop


@dataclass(frozen=True)
class Match:
    """What was found: one certain thing, or what it might be, or neither."""

    sure: Place | None = None
    maybe: tuple[Place, ...] = field(default=())

    @property
    def near_names(self) -> str:
        """The names of what might be meant, for the planner; empty if there is nothing near."""
        return ", ".join(clean(place.name, 60) for place in self.maybe)


def fold(text: str) -> str:
    """Return ``text`` in lower case, without accents, with plain apostrophes and single spaces."""
    text = text.replace("’", "'").replace("‘", "'")
    return " ".join(language.fold(text).casefold().split())


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text)


def core_of(said: str) -> str:
    """Return the words of ``said`` that say something about the name, without articles and words such as "folder"."""
    return " ".join(w for w in _words(fold(said)) if w not in _FREE)


def is_exact(name: str, place: Place) -> bool:
    """Return whether ``name`` is one of the names of ``place``, apart from capitals, accents and signs."""
    said = _words(fold(name))
    return bool(said) and any(_words(fold(label)) == said for label in _labels(place))


def says_exactly(wish: Wish, place: Place) -> bool:
    """Return whether ``wish`` has one of the names of ``place``, apart from capitals, accents and signs."""
    return any(is_exact(said, place) or is_exact(core_of(said), place) for said in wish.said)


def understand(text: str) -> Wish | None:
    """Return what ``text`` asks to open, or ``None`` if it asks for something else or for more than that."""
    low = fold(re.sub(r"[\"“”«»()\[\]]", " ", text)).strip(" .!?;:")
    if not low or len(low) > MAX_REQUEST or _THEN.search(low):
        return None
    low = _POLITE_END.sub("", low)
    found = _REQUEST.fullmatch(low)
    if found:
        rest, clear = found["rest"], found["strong"] is not None
        readings: tuple[str, ...] = (rest,)
    elif glued := _GLUED.fullmatch(low):
        rest, clear = glued["all"], True
        first, _, more = rest.partition(" ")
        readings = tuple(f"{first[len(stem) :]} {more}".strip() for stem in _STEMS if first.startswith(stem))
        readings = tuple(r for r in readings if r)
        if not readings:
            return None
    else:
        return None
    if re.fullmatch(r"(?:the |le )?(?:desktop|bureau)", rest) and not clear:
        return None  # "show the desktop" hides the windows, which is another command
    on_desktop = _ON_DESKTOP.search(rest) is not None
    said = _words(_CALLED.sub(" ", rest))
    kinds = tuple(dict.fromkeys(kind for word in said for kind in _KINDS.get(word, ())))
    # "Open drive D" and "the D drive" have a name of one letter; other single letters say nothing.
    if all(word in _FREE for word in said) and not re.search(r"\b(?:desktop|bureau|drive|disque|lecteur)\b", rest):
        return None
    return Wish(
        readings,
        kinds,
        on_desktop,
        clear_verb=clear,
        inside=bool(set(said) & _INSIDE),
        french=_FRENCH.search(low) is not None,
    )


# --- everything that can be opened -----------------------------------------------------------------------------------


def collect(apps: Iterable[App]) -> list[Place]:
    """Return the ``apps`` of the Windows app list and what else can be opened, except the files and folders below.

    The desktop is read anew each time, because that is where people put what they are about to ask for.
    """
    found = [Place(app.name, "app", app.target, also=spoken_names(app.name)) for app in apps]
    for key, (name, *others) in _FOLDER_NAMES.items():
        if folder := shell.folder_of(key):
            names = tuple(dict.fromkeys([*others, fold(folder.name)]))
            found.append(Place(name, "folder", str(folder), also=names, windows=True))
    found += [Place(n[0], "place", key, also=tuple(n[1:]), windows=True) for key, n in _PLACE_NAMES.items()]
    for drive in shell.drives():
        letter = drive.root[0].casefold()
        also = [f"{letter} drive", f"drive {letter}", f"disque {letter}", f"lecteur {letter}", f"disk {letter}"]
        if drive.label:
            also += [fold(drive.label), f"{fold(drive.label)} drive"]
        name = f"{drive.label} ({drive.root[:2]})" if drive.label else drive.root[:2]
        found.append(Place(name, "drive", drive.root, also=tuple(also), windows=True))
    return found + [_on_desktop(entry) for entry in shell.entries(shell.desktops())]


def _on_desktop(entry: shell.Entry) -> Place:
    path, ending = entry.path, entry.path.suffix.casefold()
    if entry.folder:
        return Place(path.name, "folder", str(path), where=path.parent.name, on_desktop=True)
    if ending in {".lnk", ".url", ".appref-ms"}:
        # Explorer shows shortcuts without their ending, and "- Shortcut" is what it adds to the name itself.
        name = re.sub(r" ?- (?:shortcut|raccourci)$", "", path.stem, flags=re.IGNORECASE)
        return Place(name, "shortcut", str(path), on_desktop=True)
    kind: Kind = "program" if ending.lstrip(".") in BLOCKED_TYPES else "file"
    return Place(path.name, kind, str(path), where=path.parent.name, on_desktop=True)


def of_folders(paths: Iterable[Path]) -> list[Place]:
    """Return the folders at ``paths`` as things that can be opened."""
    return [Place(path.name, "folder", str(path), where=path.parent.name or path.anchor) for path in paths]


def of_files(paths: Iterable[Path]) -> list[Place]:
    """Return the files at ``paths`` as things that can be opened."""
    return [Place(path.name, "file", str(path), where=path.parent.name) for path in paths]


# --- finding ---------------------------------------------------------------------------------------------------------


@functools.lru_cache(maxsize=32768)
def _labels(place: Place) -> tuple[str, ...]:
    """Return the names by which ``place`` can be called."""
    names = [place.name, *place.also]
    if place.kind in {"file", "program"} and "." in place.name:
        names.insert(0, place.name.rpartition(".")[0])
    return tuple(dict.fromkeys(names))


# Consonants that are easily taken for one another count as the same here.
_CLASSES = str.maketrans("gdbvznjw", "ktpfsmsu", "aeiou")


@functools.lru_cache(maxsize=32768)
def _skeleton(text: str) -> Counter[str]:
    """Return how often each class of consonants and each digit is in ``text``."""
    return Counter(sounds.sounds_of(text).translate(_CLASSES))


def _is_hopeless(wanted: Counter[str], there: Counter[str]) -> bool:
    """Return whether more than half of the consonants in ``wanted`` are missing. Saves most of the comparisons."""
    return 2 * (wanted - there).total() > wanted.total()


@functools.lru_cache(maxsize=32768)
def _telling(label: str) -> str:
    """Return ``label`` without words such as "folder", as it is written."""
    return " ".join(word for word in _words(label) if fold(word) not in _FREE)


@functools.lru_cache(maxsize=32768)
def _plain_words(label: str) -> tuple[str, ...]:
    return tuple(_words(fold(label)))


def _score(place: Place, said: str, core: list[str], skeleton: Counter[str]) -> float:
    """Return how well ``place`` fits: above 1 for its exact name, 1 for the same sounds, less for what is only near.

    Args:
        place: What may be meant.
        said: The words after the verb.
        core: Those of them that say something about the name.
        skeleton: The consonants of ``said``, to leave out quickly what has nothing in common with it.
    """
    best = 0.0
    spoken, all_said = " ".join(core), _words(said)
    bare = [word for word in all_said if word not in _ARTICLES]
    for label in _labels(place):
        words = _plain_words(label)
        if list(words) in (core, all_said, bare):
            return 1.1
        # "User folder" sounds like every folder, so such words do not count here; without them "D drive" says nothing.
        telling = _telling(label)
        if not telling:
            continue
        there = _skeleton(telling)
        if not _is_hopeless(there, skeleton):
            best = max(best, sounds.closeness(telling, said, _FREE))
        if len(core) > 1 and set(core) <= set(words):
            # "The March invoice" for "Invoice March": the same words in another order, or with others between them.
            best = max(best, 1.0 if set(core) == set(words) else _PART)
        if len(spoken) == 2 and spoken in words:
            # "CV" for "CV 2026": two letters sound like too much, so they must be a word of the name as they are.
            best = max(best, _PART)
        if (
            core
            and len(words) > 1
            and len(spoken) > 2
            and best < _PART
            and not _is_hopeless(_skeleton(spoken), there)
            and _PART * sounds.contains(spoken, telling) >= NEAR_WHEN_KIND_IS_SAID
        ):
            # "Resolve" for "DaVinci Resolve": the words must be whole words of the name, side by side.
            runs = (
                " ".join(words[i:j])
                for i in range(len(words))
                for j in range(i + 1, min(len(words), i + len(core) + 1) + 1)
                if j - i < len(words)
            )
            best = max(best, max(_PART * sounds.closeness(run, spoken) for run in runs))
    return best


def find(wish: Wish, everything: Sequence[Place]) -> Match:
    """Return what ``wish`` means among ``everything``."""
    if not wish.named_kind:
        return _find(wish, everything)
    # What the request says about the kind decides first. People also call a program a shortcut and the other way
    # around, so when nothing of that kind fits for certain, all else is looked at too.
    narrow = [
        p for p in everything if (p.on_desktop or not wish.on_desktop) and (p.kind in wish.kinds or not wish.kinds)
    ]
    if (match := _find(wish, narrow, NEAR_WHEN_KIND_IS_SAID)).sure:
        return match
    wide = _find(wish, everything)
    return wide if wide.sure or not match.maybe else match


def _find(wish: Wish, pool: Sequence[Place], near: float = NEAR) -> Match:
    """Return what ``wish`` means among ``pool``; what fits at least as well as ``near`` is worth a question."""
    ranked: dict[tuple[str, str], tuple[float, Place]] = {}
    for reading in wish.said:
        said = _words(_CALLED.sub(" ", _ON_DESKTOP.sub(" ", reading) if wish.on_desktop else reading))
        core = [w for w in said if w not in _FREE] or said
        text = " ".join(said)
        skeleton = _skeleton(text[: sounds.MAX_HEARD])
        scores: dict[tuple[str, ...], float] = {}
        for place in pool:
            # Many files and folders share a name.
            labels = _labels(place)
            if labels not in scores:
                scores[labels] = _score(place, text, core, skeleton)
            score = scores[labels]
            if score < (NEAR_FILE if place.kind == "file" and not wish.kinds else near):
                continue
            if set(_words(fold(place.name))) & _HOUSEKEEPING - set(said):
                continue
            # Two folders of one name are two things; a program and its shortcut are one.
            key = (fold(place.name), place.target if place.kind in {"folder", "file"} else "")
            if key not in ranked or (score, -_FIRST.index(place.kind)) > (
                ranked[key][0], -_FIRST.index(ranked[key][1].kind)
            ):  # fmt: skip
                ranked[key] = (score, place)
    order = sorted(
        ranked.values(),
        key=lambda s: (-s[0], _FIRST.index(s[1].kind), -len(s[1].name), len(Path(s[1].target).parts)),
    )
    if not order:
        return Match()
    top, best = order[0]
    if wish.inside and top <= 1:
        return Match()
    if top >= SURE and not any(_rivals(best, top, other, score) for score, other in order[1:]):
        # "Start" and "show me" begin other requests as well, so only a name that was really said counts after them.
        if wish.clear_verb or wish.named_kind or top >= 1 or best.windows:
            return Match(sure=best)
        return Match()
    if not wish.clear_verb and not wish.named_kind:
        return Match()
    return Match(maybe=tuple(p for score, p in order if score >= max(near, top - 0.2))[:MAX_OFFERED])


def _is_at_the_top(place: Place) -> bool:
    return place.on_desktop or place.windows or len(Path(place.target).parts) == 2


def _rivals(best: Place, top: float, other: Place, score: float) -> bool:
    """Return whether ``other`` could be meant just as well as ``best``."""
    if fold(best.name) == fold(other.name):
        if _FIRST.index(best.kind) != _FIRST.index(other.kind):
            return False
        # Of folders with one name, people mean the one at the top of a drive or of their own folders.
        if best.kind == "folder" and _is_at_the_top(best) and not _is_at_the_top(other):
            return False
    if top > 1 or score > 1:
        return top > 1 and score > 1 and best.kind == other.kind
    return score > top - MARGIN


# --- asking ----------------------------------------------------------------------------------------------------------


def question(offered: Sequence[Place], *, french: bool) -> str:
    """Return the question which of ``offered`` is meant."""
    names = [place.name for place in offered]
    labels = [
        f"{p.name} {'dans' if french else 'in'} {p.where}" if p.where and names.count(p.name) > 1 else p.name
        for p in offered
    ]
    if len(labels) == 1:
        return f"Tu veux dire {labels[0]} ?" if french else f"Did you mean {labels[0]}?"
    listed = f"{', '.join(labels[:-1])} {'ou' if french else 'or'} {labels[-1]}"
    return f"Lequel : {listed} ?" if french else f"Which one: {listed}?"


def choose(answer: str, offered: Sequence[Place]) -> Place | None:
    """Return which of ``offered`` the person's ``answer`` picks, or ``None`` if it picks none of them for certain."""
    said = _words(fold(answer))
    if not said or not offered:
        return None
    by_name = [p for p in offered if any(_words(fold(label)) == said for label in _labels(p))]
    if len(by_name) == 1:
        return by_name[0]
    if set(said) & _NO:
        return None
    if set(said) & _YES and len(offered) == 1:
        return offered[0]
    # What tells the offered names apart is what people answer with: "2026" for "Budget 2026".
    telling = [p for p in offered if _own_words(p, offered) & set(said)]
    if len(telling) == 1:
        return telling[0]
    numbers = {_ORDINALS[word] for word in said if word in _ORDINALS}
    if len(numbers) == 2 and said[-1] in {"one", "un"}:
        numbers.discard(0)  # "the second one"
    if len(numbers) == 1 and len(said) <= 4 and (number := numbers.pop()) < len(offered):
        return offered[number]
    scored = sorted(
        ((max(sounds.closeness(label, answer, _FREE) for label in _labels(p)), i) for i, p in enumerate(offered)),
        reverse=True,
    )
    if scored[0][0] >= NEAR and (len(scored) == 1 or scored[0][0] - scored[1][0] >= MARGIN):
        return offered[scored[0][1]]
    return None


def _own_words(place: Place, offered: Sequence[Place]) -> set[str]:
    """Return the words of ``place`` and its folder that none of the others has."""
    others = {w for p in offered if p is not place for w in _words(fold(f"{p.name} {p.where}"))}
    return set(_words(fold(f"{place.name} {place.where}"))) - others - _FREE
