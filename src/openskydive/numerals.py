"""Turns spoken numbers in English and French into digits: "thirty five percent" becomes "35 percent".

:func:`in_digits` leaves every other word as it is. A single "one", "un" or "une" stays too, because it mostly is not a
number ("the one on the left", "un peu").
"""

from __future__ import annotations

import re

_ENGLISH = {
    word: value
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen "
        "seventeen eighteen nineteen".split()
    )
} | dict(zip("twenty thirty forty fourty fifty sixty seventy eighty ninety".split(),
             (20, 30, 40, 40, 50, 60, 70, 80, 90), strict=True))  # fmt: skip
_FRENCH = {
    word: value
    for value, word in enumerate(
        "zero un deux trois quatre cinq six sept huit neuf dix onze douze treize quatorze quinze seize".split()
    )
} | {"une": 1, "vingt": 20, "vingts": 20, "trente": 30, "quarante": 40, "cinquante": 50, "soixante": 60,
     "septante": 70, "huitante": 80, "octante": 80, "nonante": 90}  # fmt: skip
_ENGLISH_GROUPS = {"hundred": 100, "thousand": 1000, "million": 1_000_000}
_FRENCH_GROUPS = {"cent": 100, "cents": 100, "mille": 1000, "million": 1_000_000, "millions": 1_000_000}
_ALONE = frozenset({"one", "un", "une"})
_TOKEN = re.compile(r"[^\W\d_]+|\d+(?:[.,]\d+)*|\s+|.", re.DOTALL)


def in_digits(text: str) -> str:
    """Return ``text`` with its number words written as digits; ``text`` is expected in small letters."""
    tokens = [token for token in _TOKEN.findall(text)]
    out: list[str] = []
    index = 0
    while index < len(tokens):
        for words, groups, joint, point in (
            (_ENGLISH, _ENGLISH_GROUPS, "and", "point"),
            (_FRENCH, _FRENCH_GROUPS, "et", "virgule"),
        ):
            value, after = _read(tokens, index, words, groups, joint)
            if value is None:
                continue
            decimals, after = _decimals(tokens, after, words, point)
            out.append(f"{value}{decimals}")
            index = after
            break
        else:
            out.append(tokens[index])
            index += 1
    return "".join(out)


def _next_word(tokens: list[str], index: int) -> int:
    """Return where the next word is, over one space or hyphen."""
    after = index + 1
    return after + 1 if after < len(tokens) and (tokens[after].isspace() or tokens[after] == "-") else after


def _read(
    tokens: list[str], start: int, words: dict[str, int], groups: dict[str, int], joint: str
) -> tuple[int | None, int]:
    """Read one number in words from ``tokens[start]``; return it and where it ends."""
    total = part = 0
    last = 0  # the value of the word before, 0 after a group
    index, end, count = start, start, 0
    french = joint == "et"
    while index < len(tokens):
        word = tokens[index]
        if word in groups and (count or (french and groups[word] in {100, 1000})):
            size = groups[word]
            # "pour cent" is a percent sign, not a number.
            if not count and _before(tokens, index) == "pour":
                break
            if size == 100:
                if part >= 100 or (count and part == 0):
                    break
                part = max(part, 1) * 100
            else:
                if total and size >= 1000 and total % (size * 1000):
                    break
                total, part = total + max(part, 1) * size, 0
            last = 0
        elif word in words:
            value = words[word]
            if not _may_follow(part, last, value, french=french, first=count == 0 or last == 0):
                break
            part = part - 4 + 80 if french and last == 4 and value == 20 else part + value
            last = 80 if french and last == 4 and value == 20 else value
        elif word == joint and count and _joins(tokens, index, words, last, part, french=french):
            index = _next_word(tokens, index)
            continue
        else:
            break
        count, end = count + 1, index + 1
        index = _next_word(tokens, index)
    if count == 0 or (count == 1 and tokens[start] in _ALONE):
        return None, start
    return total + part, end


def _before(tokens: list[str], index: int) -> str:
    return next((token for token in reversed(tokens[:index]) if not token.isspace()), "")


def _may_follow(part: int, last: int, value: int, *, french: bool, first: bool) -> bool:
    """Return whether a word worth ``value`` continues the number read so far."""
    if first:
        return part % 100 == 0 and (value > 0 or part == 0)
    if french:
        if last == 4 and value == 20:
            return part % 100 == 4
        if last in {60, 80}:
            return 1 <= value <= 16
        if last == 10 and part % 100 in {10, 70, 90}:
            return 7 <= value <= 9
    return last in range(20, 100, 10) and 1 <= value <= 9


def _joins(tokens: list[str], index: int, words: dict[str, int], last: int, part: int, *, french: bool) -> bool:
    """Return whether "and" or "et" belongs to the number: "a hundred and five", "vingt et un"."""
    after = _next_word(tokens, index)
    following = words.get(tokens[after]) if after < len(tokens) else None
    if following is None:
        return False
    if french:
        return last in {20, 30, 40, 50, 60} and following in {1, 11}
    return last == 0 and part >= 100


def _decimals(tokens: list[str], end: int, words: dict[str, int], point: str) -> tuple[str, int]:
    """Read "point five" or "virgule cinq" after a number."""
    index = end + 1 if end < len(tokens) and tokens[end].isspace() else end
    if index >= len(tokens) or tokens[index] != point:
        return "", end
    digits, index = "", _next_word(tokens, index)
    while index < len(tokens) and (value := words.get(tokens[index])) is not None and value < 100:
        digits, end = digits + str(value), index + 1
        index = _next_word(tokens, index)
    return (f".{digits}", end) if digits else ("", end)
