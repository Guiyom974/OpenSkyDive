"""Language packs: commands, corrections and safety words in French on top of the English the code understands (CR10).

English is the main language: the fast paths (:mod:`quick`, :mod:`routines`, :mod:`macro_words`, :mod:`lookout`,
:mod:`schedule`, :mod:`steering`) are written for it. A pack of another language holds rules that turn a whole command
in that language into its English twin ("fais défiler vers le bas" becomes "scroll down"), so the same code, policy
and checks handle it. Names, numbers and texts inside a command are kept as said; number words become digits. A
request that no rule matches is left as it is and goes to the models, which understand French.

Entry points: :func:`to_english` for a request, :func:`words_for` for the stop/yes/no/cancel and correction words,
:func:`risk_words`, :func:`risk_parts`, :func:`quit_words`, :func:`unsaved_marks` and :func:`secret_parts` for the
policy, :func:`reply` for the short fixed answers, :func:`fold` to compare names without accents, and
:func:`read_number`.

Packs live in ``lang/<code>.json`` inside the package: they ship with the app and are not user data. A pack without
words for stop, yes, no and cancel is not loaded, because those must work without a model in every language. Risk words
can only make the policy ask more, never less, and secret phrases can only keep more out of the files, so they are used
even before a native speaker has reviewed them (``reviewed`` says whether one has).
"""

from __future__ import annotations

import functools
import json
import logging
import re
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

log = logging.getLogger(__name__)

PACKS_DIR = Path(__file__).with_name("lang")
# English first: the code's own language. The others are tried in this order.
MAIN = ("en", "fr")
MAX_REQUEST = 2000
# How deep a rule may hand part of a command to the rules again, as in "non, ouvre Paint".
MAX_DEPTH = 3

WordKind = Literal["stop", "yes", "no", "cancel", "takes_back"]
RiskKind = Literal["send", "destroy"]


class LanguageError(ValueError):
    """A language pack is missing or broken."""


class Rule(BaseModel):
    """One command: ``say`` is a pattern of the pack's language, ``mean`` the English it stands for."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    say: str = Field(min_length=1, max_length=600)
    mean: str = Field(min_length=1, max_length=200)


class Risk(BaseModel):
    """Words on buttons that send something out or cannot be undone, as whole words or as parts of a name.

    ``quit`` names menu items that end a whole app, such as "Quit"; ``unsaved_parts`` are what a window title says when
    it holds unsaved work, such as "modified" (CR22). ``secret_parts`` are phrases that mark a secret, such as "mot de
    passe": a request or text holding one is never stored (CR18).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    send: tuple[str, ...] = ()
    destroy: tuple[str, ...] = ()
    send_parts: tuple[str, ...] = ()
    destroy_parts: tuple[str, ...] = ()
    quit: tuple[str, ...] = ()
    unsaved_parts: tuple[str, ...] = ()
    secret_parts: tuple[str, ...] = ()


class Pack(BaseModel):
    """Everything a language adds. See ``lang/fr.json`` for an example."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(pattern=r"^[a-z]{2}$")
    name: str
    # Whether a native speaker has checked the risk words.
    reviewed: bool = False
    stop: tuple[str, ...] = Field(min_length=1)
    yes: tuple[str, ...] = Field(min_length=1)
    no: tuple[str, ...] = Field(min_length=1)
    cancel: tuple[str, ...] = Field(min_length=1)
    takes_back: tuple[str, ...] = ()
    polite: tuple[str, ...] = ()
    verbs: dict[str, str] = Field(default_factory=dict)
    numbers: dict[str, int] = Field(default_factory=dict)
    slots: dict[str, dict[str, str]] = Field(default_factory=dict)
    commands: tuple[Rule, ...] = ()
    arguments: tuple[Rule, ...] = ()
    risk: Risk = Risk()
    replies: dict[str, str] = Field(default_factory=dict)


@dataclass(frozen=True)
class Translation:
    """A request in English, and the language it was said in."""

    text: str
    code: str


# Letters that Unicode does not take apart, the way people type them without the key for them.
_PLAIN_LETTERS = str.maketrans(
    {"ł": "l", "Ł": "L", "ø": "o", "Ø": "O", "đ": "d", "Đ": "D", "ð": "d", "Ð": "D", "ı": "i", "ħ": "h", "Ħ": "H",
     "æ": "ae", "Æ": "Ae", "œ": "oe", "Œ": "Oe", "ß": "ss", "þ": "th", "Þ": "Th"}
)  # fmt: skip


def fold(text: str) -> str:
    """Return ``text`` without accents, so that "vérificateur" and "verificateur" compare equal, as "œuf" and "oeuf"."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))
    return plain if plain.isascii() else plain.translate(_PLAIN_LETTERS)


def as_said(text: str, folded_words: str) -> str:
    """Return ``folded_words`` the way they stand in ``text``, with their capitals, accents and signs.

    Words that were taken out between them stay out: "call Anna at 5 and Bob" without "at 5" is "call Anna and Bob".
    If they cannot be found again, ``folded_words`` comes back.
    """
    plain = text.replace("\u2019", "'")
    said = list(re.finditer(r"\w+", plain))
    known = [fold(word[0]).casefold() for word in said]
    out, last = "", -1
    for word in re.findall(r"\w+", folded_words):
        at = next((i for i in range(last + 1, len(known)) if known[i] == word), None)
        if at is None:
            return folded_words
        out += (plain[said[last].end() : said[at].start()] if at == last + 1 else " ") if out else ""
        out += said[at][0]
        last = at
    # The signs of "C++" and "C#" belong to the word.
    signs = re.match(r"[+#%°€$]*", plain[said[last].end() :]) if out else None
    return out + (signs[0] if signs else "")


def read_number(text: str, numbers: dict[str, int]) -> int | None:
    """Read a number from 1 to 9999 in digits, or up to 100 in the words of ``numbers``.

    Follows the French way of counting: "soixante-dix-sept" is 60 + 17, "quatre-vingt-douze" is 4 × 20 + 12, and
    "vingt et un" has an "et". Anything that is not one well-formed number gives ``None``.
    """
    text = text.strip().casefold()
    if re.fullmatch(r"\d{1,4}", text):
        return int(text) or None
    tokens = [t for t in re.split(r"[- ]+", text) if t and t != "et"]
    if not tokens or any(t not in numbers for t in tokens):
        return None
    parts: list[int] = []
    i = 0
    while i < len(tokens):
        if numbers[tokens[i]] == 4 and i + 1 < len(tokens) and tokens[i + 1].startswith("vingt"):
            parts.append(80)
            i += 2
        else:
            parts.append(numbers[tokens[i]])
            i += 1
    return _well_formed(parts)


def _well_formed(parts: list[int]) -> int | None:
    first, rest = parts[0], parts[1:]
    if not rest:
        return first if 1 <= first <= 100 else None
    if first == 10:
        return 10 + rest[0] if len(rest) == 1 and 7 <= rest[0] <= 9 else None
    if first not in {20, 30, 40, 50, 60, 70, 80, 90}:
        return None
    teens_allowed = first in {60, 80}
    if len(rest) == 1 and (1 <= rest[0] <= 9 or (teens_allowed and 10 <= rest[0] <= 16)):
        return first + rest[0]
    if len(rest) == 2 and teens_allowed and rest[0] == 10 and 7 <= rest[1] <= 9:
        return first + 10 + rest[1]
    return None


class _Compiled:
    """A pack with its patterns compiled."""

    def __init__(self, pack: Pack) -> None:
        self.pack = pack
        words = sorted(pack.numbers, key=len, reverse=True)
        word = "|".join(re.escape(w) for w in words) or "(?!)"
        # Whole words only: "premier" must not be the beginning of "premières".
        self._number = rf"(?:\d{{1,4}}|(?:{word})\b(?:[- ](?:et[- ])?(?:{word})\b)*)"
        polite = "|".join(re.escape(p) for p in sorted(pack.polite, key=len, reverse=True)) or "(?!)"
        self._before = re.compile(rf"^(?:(?:{polite})[ ,]+)+")
        self._after = re.compile(rf"(?:[ ,]+(?:{polite}))+$")
        self.commands = [(re.compile(self._expand(rule.say)), rule.mean) for rule in pack.commands]
        # Arguments are replaced inside the words as said, which keep their capitals (names, addresses).
        self.arguments = [(re.compile(self._expand(rule.say), re.IGNORECASE), rule.mean) for rule in pack.arguments]
        self.reply_templates = tuple(
            (self._compile_reply_template(pattern), translation)
            for pattern, translation in pack.replies.items()
            if "{" in pattern and "}" in pattern
        )
        # The longest first, so that a short one is not found inside a longer one.
        self.fixed_replies = sorted((said for said in pack.replies if "{" not in said), key=len, reverse=True)

    # Constrain placeholders used in joined notification replies so one template cannot span across items.
    # ``y`` is the exception: it is a trailing detail that must reach the end of the message (coding-agent notes).
    _REPLY_PLACEHOLDERS: dict[str, str] = {
        "n": r"\d+",
        "body": r'[^"]+',
        "app": r"(?:(?!, (?:just now|\d+ (?:min|h) ago)\.| has no text\.).)+?",
        "sender": r"(?:(?!, (?:just now|\d+ (?:min|h) ago)\.| has no text\.).)+?",
        "y": r".+",
    }

    @classmethod
    def _compile_reply_template(cls, template: str) -> re.Pattern[str]:
        parts = re.split(r"(\{[a-z_]+\})", template)
        regex = "".join(
            rf"(?P<{part[1:-1]}>{cls._REPLY_PLACEHOLDERS.get(part[1:-1], '.+?')})"
            if part.startswith("{") and part.endswith("}")
            else re.escape(part)
            for part in parts
        )
        # Up to a space or the end: a name such as "Lunch on Friday?, 09:12" goes on after its question mark.
        return re.compile(regex + r"(?= |\Z)")

    def _expand(self, pattern: str) -> str:
        """Turn the placeholders of a rule into named groups."""

        def group(found: re.Match[str]) -> str:
            name = found[1]
            if name in {"n", "m"}:
                return rf"(?P<{name}>{self._number})"
            if name == "d":
                return r"(?P<d>\d+(?:[.,]\d+)?)"
            if name in self.pack.slots:
                choices = sorted(self.pack.slots[name], key=len, reverse=True)
                return rf"(?P<{name}>{'|'.join(re.escape(c) for c in choices)})"
            if name in {"request", "tail"}:
                return rf"(?P<{name}>.+)"
            if name == "time":
                return r"(?P<time>\d{1,2}(?: ?(?:h|heures?)(?: ?\d{2})?|:\d{2})?)"
            return rf"(?P<{name}>.+?)"

        return re.sub(r"\{([a-z]+)\}", group, pattern)

    def english(self, text: str, depth: int = 0) -> str | None:
        """Return the English twin of the whole command ``text``, or ``None`` if no rule fits."""
        said, low = _tidy(text)
        if (polite := self._before.match(low)) is not None:
            said, low = said[polite.end() :], low[polite.end() :]
        if (polite := self._after.search(low)) is not None:
            said, low = said[: polite.start()], low[: polite.start()]
        first, _, rest = low.partition(" ")
        if verb := self.pack.verbs.get(first):
            low = f"{verb} {rest}".strip()
            said = f"{verb} {said.partition(' ')[2]}".strip()
        for pattern, meaning in self.commands:
            if (found := pattern.fullmatch(low)) and (filled := self._fill(meaning, found, said, depth)) is not None:
                return filled
        return None

    def _fill(self, meaning: str, found: re.Match[str], said: str, depth: int) -> str | None:
        """Put the parts of ``said`` into ``meaning``; ``None`` if a number does not read as one."""
        values: dict[str, str] = {}
        for name in found.groupdict():
            start, end = found.span(name)
            if start < 0:
                values[name] = ""
                continue
            part = said[start:end].strip(" ,")
            converted = self._convert(name, part, depth)
            if converted is None:
                return None
            values[name] = converted
        return re.sub(r"\{([a-z]+)\}", lambda m: values.get(m[1], ""), meaning).strip()

    def _convert(self, name: str, part: str, depth: int) -> str | None:
        if name in {"n", "m"}:
            value = read_number(part, self.pack.numbers)
            return None if value is None else str(value)
        if name == "d":
            return part.replace(",", ".")
        if name in self.pack.slots:
            return self.pack.slots[name].get(part.casefold())
        if name == "time":
            return _clock(part)
        if name == "request":
            return (self.english(part, depth + 1) if depth < MAX_DEPTH else None) or part
        if name == "tail":
            return self._arguments(part)
        return part

    def _arguments(self, tail: str) -> str:
        """Put the phrases after a macro's name into English: "pour les 15 premières lignes" and the like."""
        for pattern, meaning in self.arguments:

            def english(found: re.Match[str], meaning: str = meaning) -> str:
                return self._fill(meaning, found, found.string, MAX_DEPTH) or found[0]

            tail = pattern.sub(english, tail)
        return tail


def _tidy(text: str) -> tuple[str, str]:
    """Return ``text`` in one line without closing punctuation, and in lower case with the same length."""
    said = " ".join(text.replace("’", "'").split()).strip(" .!?;")
    low = said.lower()
    # Lowering keeps the length for all but a few letters (such as "İ"); then the lower case is used for both.
    return (said if len(low) == len(said) else low), low


def _clock(part: str) -> str | None:
    """Turn "9 h 30", "9h", "9 heures" or "9:30" into "9:30" or "9"."""
    found = re.fullmatch(r"(\d{1,2})(?: ?(?:h|heures?)(?: ?(\d{2}))?|:(\d{2}))?", part.strip())
    if found is None:
        return None
    minutes = found[2] or found[3]
    return f"{found[1]}:{minutes}" if minutes else found[1]


def load(code: str, folder: Path = PACKS_DIR) -> Pack:
    """Read and check the pack ``code``.

    Raises:
        LanguageError: if it is missing, not JSON, misses stop/yes/no/cancel words, or has a broken pattern.
    """
    path = folder / f"{code}.json"
    try:
        pack = Pack.model_validate(json.loads(path.read_text(encoding="utf-8")))
        _Compiled(pack)
    except (OSError, json.JSONDecodeError, ValidationError, re.error) as exc:
        raise LanguageError(f"the language pack {code} cannot be used: {exc}") from exc
    if pack.code != code:
        raise LanguageError(f"the language pack {path.name} says it is {pack.code}")
    # Replies are compared word by word, so "d'accord" could never match; such entries would only look safe.
    replies = (*pack.stop, *pack.yes, *pack.no, *pack.cancel, *pack.takes_back)
    if odd := [w for w in replies if not re.fullmatch(r"\w+", w)]:
        raise LanguageError(f"the language pack {code} has replies that are not single words: {odd}")
    return pack


@functools.cache
def _loaded() -> tuple[_Compiled, ...]:
    found = []
    for code in MAIN:
        try:
            found.append(_Compiled(load(code)))
        except LanguageError as exc:
            # Without its pack a language is simply not understood by code; English still works.
            log.error("%s", exc)
    return tuple(found)


def packs() -> tuple[Pack, ...]:
    """Return the packs that loaded, English first."""
    return tuple(compiled.pack for compiled in _loaded())


def to_english(text: str) -> Translation | None:
    """Return the English twin of a command in another language, or ``None`` if it is English or no rule fits."""
    if not text.strip() or len(text) > MAX_REQUEST:
        return None
    for compiled in _loaded():
        if compiled.pack.code != "en" and (english := compiled.english(text)):
            return Translation(english, compiled.pack.code)
    return None


def words_for(kind: WordKind) -> frozenset[str]:
    """Return the words of all packs for ``kind``, in lower case."""
    return frozenset(w.casefold() for pack in packs() for w in getattr(pack, kind))


def risk_words(kind: RiskKind) -> frozenset[str]:
    """Return the risk words of all packs, as whole words."""
    return frozenset(w.casefold() for pack in packs() for w in getattr(pack.risk, kind))


def risk_parts(kind: RiskKind) -> tuple[str, ...]:
    """Return the risk phrases of all packs, which are looked for inside a name."""
    return tuple(p.casefold() for pack in packs() for p in getattr(pack.risk, f"{kind}_parts"))


def quit_words() -> frozenset[str]:
    """Return the words of all packs for menu items that end a whole app, as whole words."""
    return frozenset(w.casefold() for pack in packs() for w in pack.risk.quit)


def unsaved_marks() -> tuple[str, ...]:
    """Return what window titles say in all packs when they hold unsaved work, looked for inside a title."""
    return tuple(p.casefold() for pack in packs() for p in pack.risk.unsaved_parts)


def secret_parts() -> tuple[str, ...]:
    """Return the phrases of all packs that mark a secret, such as "mot de passe", in lower case."""
    return tuple(p.casefold() for pack in packs() for p in pack.risk.secret_parts)


def _translate_segments(message: str, compiled: _Compiled) -> str | None:
    """Translate ``message`` as one or more space-joined replies; ``None`` if anything is unmatched."""
    rest = message
    out: list[str] = []
    while rest:
        fixed = next((said for said in compiled.fixed_replies if f"{rest} ".startswith(f"{said} ")), None)
        if fixed is not None:
            out.append(compiled.pack.replies[fixed])
            rest = rest[len(fixed) + 1 :]
            continue
        found = next(((m, t) for pattern, t in compiled.reply_templates if (m := pattern.match(rest))), None)
        if found is None:
            return None
        match, template = found
        out.append(template.format(**match.groupdict()))
        rest = rest[match.end() + 1 :]
    return " ".join(out) if out else None


def reply(message: str, code: str) -> str:
    """Return one of the short fixed answers in the language ``code``; other texts stay as they are."""
    for compiled in _loaded():
        if compiled.pack.code != code:
            continue
        if message in compiled.pack.replies:
            return compiled.pack.replies[message]
        translated = _translate_segments(message, compiled)
        return translated if translated is not None else message
    return message


def numbers_of(code: str) -> Callable[[str], int | None]:
    """Return a reader of number words of the language ``code``."""
    words = next((pack.numbers for pack in packs() if pack.code == code), {})
    return lambda text: read_number(text, words)
