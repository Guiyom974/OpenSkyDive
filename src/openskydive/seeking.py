"""Understands "where did I put the insurance letter?" and says where on this computer something is, without a model.

:func:`understand` turns such a question into the same :class:`openskydive.places.Wish` as "open ...", so the names are
compared in the same way; :func:`whereabouts` puts a path into words. The file is shown in its folder and not opened.

Many things are looked for that are no files: buttons, words on a page, cities, keys. So a question counts only if it
says "my", names a kind of thing or a place on the computer, asks where something was put, or is about "the" paper of
some kind ("the invoice from March"). The last may still be something in a program, so not finding it is no answer.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from openskydive import places, shell
from openskydive.places import Place, Wish, fold

_POLITE = (
    r"(?:(?:please|can you|could you|help me|i can't|i cannot|tu peux|peux[- ]tu|est[- ]ce que tu peux) ?(?:to )?)*"
)
# "Where did I put ..." is always about a thing of one's own.
_PUT = (
    r"(?:where did i (?:put|save|leave|store|keep|file)|where(?: have|'ve) i (?:put|saved|left|stored)|"
    r"ou (?:est[- ]ce que )?j'ai (?:mis|range|enregistre|sauvegarde|pose|laisse)|ou ai[- ]je (?:mis|range|enregistre|"
    r"laisse))"
)
_FIND = (
    r"(?:find|locate|look for|search for|do you know where|where(?:'s| is| are)|"
    r"(?:re)?trouve[rz]?(?:[- ]moi)?|cherche[rz]?(?:[- ]moi)?|localise[rz]?|(?:il est |elle est |ils sont |"
    r"elles sont )?ou"
    r"(?: est| sont| se trouvent?)?)"
)
_QUESTION = re.compile(rf"{_POLITE}(?:(?P<put>{_PUT})|{_FIND}) (?P<what>.+?)(?: (?:is|are|again|deja))?")
_OPEN_IT = re.compile(r"[ ?.!,;]+(?:(?:and|et|then|puis) )?(?:open (?:it|them)|ouvre[- ](?:le|la|les|moi [cç]a))$")
_HERE = re.compile(
    r" (?:(?:some ?where )?(?:on|in|dans|sur) (?:(?:my|this|the|mon|ma|mes|cet|cette|le|la|les|l') ?)?"
    r"(?:computer|pc|laptop|documents?|downloads?|desktop|files|folders|drive|disk|ordinateur|ordi|telechargements|"
    r"bureau|fichiers|dossiers|disque)(?: folder)?)$"
)
_OWN = re.compile(r"(?:my|our|mon|ma|mes|notre|nos) ")
# Papers by nature: "the invoice from March" is a file unless nothing here is called so, "the invoice number" is none.
_PAPER = re.compile(
    r"(?:the |la |le |les |l')(?:[\w-]+ ){0,2}(?:invoices?|receipts?|contracts?|lease|letters?|cv|resume|reports?|"
    r"presentations?|slides|spreadsheets?|budgets?|quotes?|payslips?|statements?|certificates?|essays?|thesis|recordings?|"
    r"photos?|pictures?|scans?|pdfs?|factures?|recus?|contrats?|bail|lettres?|rapports?|diapos?|tableurs?|devis|"
    r"releves?|attestations?|certificats?|memoire|enregistrements?)"
    r"(?: (?:from|for|of|to|with|by|named|called|de|du|des|pour|avec|nommee?|appelee?) .+| d'.+| \d{4})?"
)
# Things of one's own that are no files, and places in a program or a text.
_NO_FILE = re.compile(
    r"\b(?:phone|keys?|wallet|glasses|car|mouse|pointer|cursor|location|friends?|orders?|way|seat|flight|nearest|"
    r"closest|"
    r"about|mentions?|talks?|says|contains?|containing|parle|contient|concernant|word|text|line|error|difference|button|icons?|and|out|on|in|telephone|cles?|lunettes|voiture|souris|curseur|mot|"
    r"bouton|commandes?|amis?|et|sur|dans)\b"
)
_IN_FRONT = re.compile(r"\b(?:this|that|ce|cette|cet) (?!computer|pc|laptop|ordinateur|ordi)")
_PARKED = re.compile(r"\b(?:park(?:ed)?|gare)\b")

_ROOTS = (
    ("documents", "in Documents", "dans Documents", "Documents"),
    ("downloads", "in Downloads", "dans Téléchargements", "Téléchargements"),
    ("pictures", "in Pictures", "dans Images", "Images"),
    ("music", "in Music", "dans Musique", "Musique"),
    ("videos", "in Videos", "dans Vidéos", "Vidéos"),
)


@dataclass(frozen=True)
class Sought:
    """Something that is looked for."""

    wish: Wish
    # The name as it was said, for "I found nothing called ...".
    name: str
    # Whether it must be a thing on this computer, so that not finding it is an answer.
    surely_here: bool
    # "Where's my taxes folder? Open it."
    opens: bool = False


def understand(text: str) -> Sought | None:
    """Return what ``text`` looks for on this computer, or ``None`` if it is about something else."""
    low = fold(re.sub(r"[\"“”«»]", " ", text)).strip(" .!?;:")
    opens = _OPEN_IT.search(low) is not None
    low = _OPEN_IT.sub("", low).strip(" .!?;:,")
    found = _QUESTION.fullmatch(low)
    if found is None or _PARKED.search(low):
        return None
    what = found["what"]
    here = _HERE.search(what) is not None
    name = _HERE.sub("", what)
    own = _OWN.match(name) is not None
    wish = places.understand(f"open {what}")
    if wish is None or wish.inside or _NO_FILE.search(name) or _IN_FRONT.search(what):
        return None
    surely_here = bool(found["put"]) or here or wish.named_kind
    if not (surely_here or own or _PAPER.fullmatch(name)):
        return None
    called = places.core_of(name) or name
    french = wish.french or re.search(r"\b(?:ou|mon|ma|mes|trouve|cherche|j'ai)\b", low) is not None
    # "In my downloads" says where to look, and is no part of the name.
    said = tuple(dict.fromkeys((called, name)))
    return Sought(Wish(said, wish.kinds, wish.on_desktop, french=french), called, surely_here, opens)


def whereabouts(place: Place, *, french: bool) -> str:
    """Return where ``place`` is, in words: "in the folder Work in Documents"."""
    parent = Path(place.target).parent
    for desktop in shell.desktops():
        if parent == desktop:
            return "sur le bureau" if french else "on the desktop"
        if desktop in parent.parents:
            return (
                f"dans le dossier {parent.name} du bureau" if french else f"in the folder {parent.name} on the desktop"
            )
    for key, english, dans, nom in _ROOTS:
        root = shell.folder_of(key)
        if root is None:
            continue
        if parent == root:
            return dans if french else english
        if root in parent.parents:
            return f"dans le dossier {parent.name} de {nom}" if french else f"in the folder {parent.name} {english}"
    pure = PureWindowsPath(place.target)
    letter = pure.drive.rstrip(":").upper()
    if not pure.parent.name:
        return f"sur le disque {letter}" if french else f"on drive {letter}"
    if french:
        return f"dans le dossier {pure.parent.name} sur le disque {letter}"
    return f"in the folder {pure.parent.name} on drive {letter}"
