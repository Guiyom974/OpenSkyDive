"""Recognises the owner's contacts in what is about to reach a web site.

Entry points: :func:`names_any` for a question, which then goes nowhere, and :func:`names_one` for a search that the
owner orders, which is asked about first. The policy and
:mod:`openskydive.webrequests` use them.

Speech recognition writes names without their accents and special letters, so only plain letters are compared. A doubt
counts as a match: a question too many costs a word, a name too many cannot be taken back.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from openskydive.language import fold

# The small words inside a name, "Ana de la Cruz", which are in every other sentence too.
_PARTICLES = frozenset("de del da dos du des la le les van von der den ter the of and et y s d l".split())
# These are small words inside a name, "Bilal ben Omar", and names of their own at its start, "Ben Carter".
_AT_THE_START = frozenset("al bin ben di do el".split())
_TITLES = frozenset(
    "mr mister mrs ms miss dr doctor prof professor sir madam uncle aunt monsieur madame mademoiselle mme mlle docteur "
    "professeur maitre oncle tante".split()
)


def _plain(text: str) -> list[str]:
    return re.findall(r"\w+", fold(text.replace("\u2019", "'")).casefold())


def _parts(name: str) -> frozenset[str]:
    """Return the words of the contact ``name`` that stand for this person."""
    said = [word for word in _plain(name) if len(word) > 1]
    parts = {
        word
        for at, word in enumerate(said)
        if word not in _PARTICLES and word not in _TITLES and (at == 0 or word not in _AT_THE_START)
    }
    return frozenset(parts or said)


def names_any(about: str, contacts: Iterable[str]) -> bool:
    """Return whether ``about`` has any part of the name of somebody in ``contacts``."""
    said = set(_plain(about))
    return any(_parts(name) & said for name in contacts)


def names_one(about: str, contacts: Iterable[str]) -> bool:
    """Return whether ``about`` may name somebody in ``contacts``, and not surely a namesake.

    With "Claire Dubois" among them, "photos of Claire" may mean her; "Claire Danes films" does not. A contact that is
    saved with one name only may have any surname.
    """
    said = re.findall(r"\w+", about)
    plain = [" ".join(_plain(word)) for word in said]
    for name in contacts:
        parts = _parts(name)
        found = parts & set(plain)
        if len(found) > 1 or (found and len(parts) == 1):
            return True
        for at, word in enumerate(plain):
            beside = [i for i in (at - 1, at + 1) if 0 <= i < len(said)]
            if word in parts and not any(_is_another_name(said[i], plain[i], parts) for i in beside):
                return True
    return False


def _is_another_name(said: str, plain: str, parts: frozenset[str]) -> bool:
    """Return whether the word ``said`` beside a first name makes it somebody else's: "Claire" and then "Danes"."""
    small = plain in _PARTICLES or plain in _TITLES or len(plain) < 2
    return said[:1].isupper() and not small and plain not in parts
