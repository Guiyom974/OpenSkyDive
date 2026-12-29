"""Understands "create a folder called Recipes on my desktop", in English and French, without a model.

:func:`understand` gives the name with the capitals and accents that were said, and the place; :func:`problem` tells why
a name cannot be used. A request that wants more, such as moving files into the new folder, or a place inside a program,
such as a mailbox, is left to the planner by returning ``None``. :mod:`openskydive.everyday` makes the folder.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from openskydive import asides
from openskydive.language import as_said

MAX_NAME = 100
# What the places are called, by the key of :data:`openskydive.shell.FOLDERS`.
_PLACES = {
    "desktop": r"desktop|bureau",
    "documents": "documents",
    "downloads": "downloads|telechargements",
    "pictures": "pictures|photos|images",
    "music": "music|musique",
    "videos": "videos",
}
# How the place is named in an answer.
PLACE_NAMES = {
    "desktop": ("on the desktop", "sur le bureau"),
    "documents": ("in Documents", "dans Documents"),
    "downloads": ("in Downloads", "dans Téléchargements"),
    "pictures": ("in Pictures", "dans Images"),
    "music": ("in Music", "dans Musique"),
    "videos": ("in Videos", "dans Vidéos"),
}
_KNOWN = "|".join(_PLACES.values())
_THERE = (
    rf"(?:on|in|into|inside|under|sur|dans) (?:(?:my|the|mon|ma|mes|le|la|les) )?(?:(?P<known>{_KNOWN})"
    r"(?: folder)?|(?:folder|dossier) (?P<other>.+?)|(?P<other2>[^ ]+) folder)"
)
_MAKE = (
    r"(?:(?:create|make|add|set up|start|i need|i want)(?: me)?|cree(?:r|s)?(?: moi)?|fai(?:s|re)(?: moi)?|"
    r"ajoute(?:r)?)"
)
_NEW = r"(?:(?:a |an |another |un |une )?(?:new |brand new |empty |nouveau |autre )?)"
_FOLDER = r"(?:folder|directory|dossier|repertoire)"
_A_FOLDER = rf"(?:{_MAKE} {_NEW}|(?:a )?new |nouveau ){_FOLDER}"
_CALLED = (
    r"(?:called|named|titled|with the name|by the name of|for(?: my| the| our)?|appele|nomme|intitule|du nom de|"
    r"qui s appelle|pour(?: mes| les| mon| ma| nos)?)"
)
_THEN_OPEN = r"(?P<opens> (?:and|et|then|puis) (?:open|ouvre) (?:it|le|la))?"
_NAME = r"(?P<name>(?!(?:on|in|into|inside|sur|dans|for|pour|structure|here|ici|and|et)\b).+?)"
_REQUESTS = tuple(
    re.compile(pattern + _THEN_OPEN)
    for pattern in (
        # The place at the end is tried first, or it would become a part of the name.
        rf"{_A_FOLDER}(?: {_THERE})?",
        rf"{_A_FOLDER}(?: {_CALLED})? {_NAME} {_THERE}",
        rf"{_A_FOLDER}(?: {_THERE})?(?: {_CALLED})? {_NAME}",
        rf"{_MAKE} {_NEW}(?P<name>(?!(?:folder|directory|an?|another|new|empty|my|the|this|that)\b)\S.*?) "
        rf"(?:folder|directory)(?: {_THERE})?",
    )
)
# With these in the name, more was asked for than a folder.
_MORE = re.compile(
    r"\b(?:and|et|then|puis|,) (?:then )?(?:put|move|copy|open|send|save|add|call|name|rename|mets|deplace|copie|"
    r"ouvre|envoie|enregistre|ajoute|appelle|nomme|range)\b|"
    r"\b(?:in|into|inside|dans|on|sur) (?:my|the|this|that|mon|ma|mes|le|la|les|ce|cette)\b|"
    r"^(?:structure|here|ici|it|this|that)\b"
)
_IN_A_PROGRAM = re.compile(
    r"\b(?:mailbox|inbox|outlook|gmail|mail|e ?mails?|onedrive|google drive|dropbox|notion|teams|slack|boite|"
    r"messagerie|browser|bookmarks?|favou?rites|favoris|firefox|chrome|edge|here|ici|this|ce|cette)\b"
)
_FORBIDDEN = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])(?:\..*)?", re.IGNORECASE)


@dataclass(frozen=True)
class NewFolder:
    """A folder that is wanted."""

    # As it was said, with its capitals; empty if no name was given.
    name: str
    # A key of :data:`PLACE_NAMES`, the name of another folder in small letters, or empty if no place was named.
    place: str
    opens: bool = False
    french: bool = False


def understand(text: str) -> NewFolder | None:
    """Return the folder that ``text`` wants to be made, or ``None`` if it wants something else or more."""
    said = asides.bare(text).replace(",", "")
    for pattern in _REQUESTS:
        found = pattern.fullmatch(said)
        if found is None:
            continue
        named = found.groupdict()
        words = (named.get("name") or "").strip()
        known, other = named.get("known"), named.get("other") or named.get("other2") or ""
        if _MORE.search(words) or _IN_A_PROGRAM.search(f"{words} {other}"):
            return None
        place = next((key for key, names in _PLACES.items() if known and re.fullmatch(names, known)), other)
        name = as_said(text, words).strip(" \"'“”«»")
        french = re.search(r"\b(?:dossier|repertoire)\b", said) is not None
        if words and re.search(
            r"\b(?:for|pour)(?: my| the| our| mes| les| mon| ma| nos)? $", said[: found.start("name")]
        ):
            # "A folder for my recipes" gives no spelling of the name, so it gets a capital like any title.
            name = name[:1].upper() + name[1:]
        return NewFolder(name, place, bool(named.get("opens")), french)
    return None


def problem(name: str) -> str:
    """Return why Windows or common sense forbids ``name`` for a folder; nothing if it is fine."""
    if not name.strip(" ."):
        return "it is empty"
    if len(name) > MAX_NAME:
        return "it is too long"
    if _FORBIDDEN.search(name):
        return "it has a character that Windows does not allow"
    if name != name.strip(" ") or name.endswith("."):
        return "it begins or ends with a space or a dot"
    if _RESERVED.fullmatch(name.strip()):
        return "Windows keeps that name for itself"
    return ""
