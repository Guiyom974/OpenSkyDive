"""Compares names by how they sound, because the speech recogniser spells unusual names in many ways.

"Kdenlive" is written as "Caden Live", "KiCad" as "Kai CAD", and in French the end of the verb often runs into the
name: "Ouvre Ableton Live" becomes "Ouvrable ton live". Comparing letters therefore misses the very names that people
give to their own programs, folders and shortcuts. Here both texts become a short string of sounds first, and the name
is then looked for anywhere inside what was heard. The rules are coarse on purpose and serve English and French alike.

The sounds only ever choose among names that exist on this computer; nothing is made up from them.

Entry points: :func:`closeness` and :func:`sounds_of`.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from collections.abc import Collection

# Longer texts are no names; the comparison takes time in proportion to both lengths.
MAX_NAME, MAX_HEARD = 60, 160

_VOWELS = frozenset("aeiou")
# Spellings of one sound, longest first where one is part of another. "ch" is a k as often as not in names.
_SPELLINGS = (
    ("tion", "sion"), ("sch", "s"), ("tch", "j"), ("eau", "o"), ("ph", "f"), ("ch", "k"), ("sh", "s"), ("th", "t"),
    ("ck", "k"), ("gh", "g"), ("wh", "w"), ("qu", "k"), ("dg", "j"), ("au", "o"), ("ou", "u"), ("oo", "u"),
    ("ee", "i"), ("ea", "i"), ("ai", "e"), ("ay", "e"), ("ei", "e"), ("ey", "e"), ("ie", "i"), ("oi", "ua"),
    ("x", "ks"),
)  # fmt: skip
# What it costs to take one consonant for another, where that is less than for any two.
_NEAR = {
    frozenset(pair): cost
    for pair, cost in {
        "sz": 0.1, "fv": 0.25, "vw": 0.3, "kg": 0.35, "td": 0.35, "pb": 0.35, "gj": 0.35, "mn": 0.4, "sj": 0.5,
        "kj": 0.6, "vb": 0.6, "lr": 0.7, "fp": 0.7, "ks": 0.7, "kt": 0.8, "nl": 0.8,
    }.items()
}  # fmt: skip
# Vowels are what a recogniser mixes up most; a wrong digit is another name ("Tax 2025").
_VOWEL_FOR_VOWEL, _VOWEL_MISSING, _CONSONANT_MISSING, _DIGIT = 0.3, 0.35, 0.7, 1.5
# What was heard but is not explained by the name counts a little less than what the name has and nobody heard. The rest
# of a word that only begins like the name counts in full: "photoshop" is not "Photos".
_UNEXPLAINED, _WORD_GOES_ON = 0.6, 1.0
# Another number is another name, however long the rest is: "Tax 2025" and "Tax 2026".
_OTHER_NUMBER = 0.3
# A word that is free to be there still belongs to the name when the name covers this much of it.
_BELONGS = 0.7
# The errors of a very short name count as if it had this many sounds, else one vowel would rule it out.
_SHORTEST = 4


def _plain(text: str) -> str:
    """Return ``text`` in lower case and without accents."""
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).casefold()


@functools.lru_cache(maxsize=4096)
def _word_sounds(word: str) -> str:
    """Return the sounds of one plain word, one character each. Letters of other scripts stay as they are."""
    # The silent e at the end of "drive" or "live", but not the only vowel, as in "me".
    word = re.sub(r"(?<=[aeiouy])([^aeiouy\W\d]+)e$", r"\1", word)
    for spelling, sound in _SPELLINGS:
        word = word.replace(spelling, sound)
    word = re.sub(r"c(?=[eiy])", "s", word).replace("c", "k").replace("q", "k").replace("y", "i").replace("h", "")
    return re.sub(r"([^\d])\1+", r"\1", word)


@functools.lru_cache(maxsize=32768)
def _spoken(text: str) -> tuple[str, tuple[tuple[int, int, str], ...]]:
    """Return the sounds of ``text`` and, for each of its words, where it begins, where it ends and the word itself.

    A capital inside a word begins another one: "MuseScore" is said like "Muse Score".
    """
    said, parts = "", []
    for word in re.findall(r"[^\W_]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", text)):
        sound = _word_sounds(_plain(word))
        if said and sound and sound[0] == said[-1] and not sound[0].isdigit():
            # Two words that share a sound where they meet are said with one: "Blue Heron" and "Blueheron".
            sound = sound[1:]
        parts.append((len(said), len(said) + len(sound), _plain(word)))
        said += sound
    return said, tuple(parts)


def sounds_of(text: str) -> str:
    """Return the sounds of ``text``, one character each."""
    return _spoken(text)[0]


def _missing(sound: str) -> float:
    """Return what it costs when one of the two has ``sound`` and the other does not."""
    if sound.isdigit():
        return _DIGIT
    if sound in _VOWELS:
        return _VOWEL_MISSING
    # Letters of other scripts are not made into sounds, so there is no telling which of them are easily lost.
    return _CONSONANT_MISSING if sound.isascii() else 1.0


@functools.lru_cache(maxsize=4096)
def _instead(one: str, other: str) -> float:
    """Return what it costs to take the sound ``one`` for ``other``."""
    if one == other:
        return 0.0
    if one.isdigit() or other.isdigit():
        return _DIGIT
    if one in _VOWELS and other in _VOWELS:
        return _VOWEL_FOR_VOWEL
    if one in _VOWELS or other in _VOWELS:
        # The w of "win" and the y of "yes" are half vowels.
        return 0.5 if {one, other} & {"w", "j"} and {one, other} & {"u", "i"} else 1.0
    return _NEAR.get(frozenset((one, other)), 1.0)


def _locate(name: str, heard: str) -> tuple[float, int, int]:
    """Return what it costs to find ``name`` inside ``heard`` at its best place, and where that begins and ends."""
    costs, starts = [0.0] * (len(heard) + 1), list(range(len(heard) + 1))
    extra = [_missing(other) for other in heard]
    for sound in name:
        gone = _missing(sound)
        new_costs, new_starts = [costs[0] + gone], [starts[0]]
        for place, other in enumerate(heard, 1):
            best, start = costs[place - 1] + _instead(sound, other), starts[place - 1]
            if (without := costs[place] + gone) < best:
                best, start = without, starts[place]
            if (more := new_costs[place - 1] + extra[place - 1]) < best:
                best, start = more, new_starts[place - 1]
            new_costs.append(best)
            new_starts.append(start)
        costs, starts = new_costs, new_starts
    # The latest of equally good places: the verb comes first and the name after it.
    end = min(range(len(costs)), key=lambda i: (costs[i], -i))
    return costs[end], starts[end], end


def contains(name: str, heard: str) -> float:
    """Return how surely ``name`` was said somewhere in ``heard``, whatever else was said: 1 for the same sounds."""
    wanted, said = sounds_of(name[:MAX_NAME]), sounds_of(heard[:MAX_HEARD])
    if not wanted or not said:
        return 0.0
    return max(0.0, 1.0 - _locate(wanted, said)[0] / max(len(wanted), _SHORTEST))


def closeness(name: str, heard: str, free: Collection[str] = frozenset()) -> float:
    """Return how well ``name`` explains what was heard: 1 for the same sounds, 0 for nothing in common.

    Args:
        name: A name as it is written on this computer.
        heard: What the person said, as the recogniser wrote it.
        free: Words in lower case and without accents that may stand beside the name, such as "open" and "shortcut";
            any other word that the name does not explain makes it less likely.
    """
    wanted, _ = _spoken(name[:MAX_NAME])
    said, parts = _spoken(heard[:MAX_HEARD])
    if not wanted or not said:
        return 0.0
    cost, start, end = _locate(wanted, said)
    for first, last, word in parts:
        covered = max(0, min(last, end) - max(first, start))
        if word in free and covered < _BELONGS * (last - first):
            continue
        cost += sum(_UNEXPLAINED * _missing(said[i]) for i in range(first, min(last, start)))
        beyond = _WORD_GOES_ON if covered else _UNEXPLAINED
        cost += sum(beyond * _missing(said[i]) for i in range(max(first, end), last))
    numbers, heard_numbers = set(re.findall(r"\d+", name)), set(re.findall(r"\d+", heard))
    if numbers and heard_numbers and not numbers & heard_numbers:
        cost += _OTHER_NUMBER * len(wanted)
    return max(0.0, 1.0 - cost / max(len(wanted), _SHORTEST))
